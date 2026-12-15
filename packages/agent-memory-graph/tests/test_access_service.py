from __future__ import annotations

import io
import hashlib
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agent_memory_graph.access_service import (
    AccessError,
    make_http_server,
    memory_propose_update,
    memory_read,
    memory_search,
    memory_submit,
    run_stdio,
)
from agent_memory_graph.db import connect, initialize_db


class AccessServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "memory.sqlite3"
        initialize_db(self.db)
        self.entry = {
            "title": "Pilot memory",
            "content": "The two-node pilot submits, searches, and reads memory.",
            "author": "codex",
            "host": "host-alpha",
            "project": "Project.AgentMemoryGraph",
            "source_ref": "job://pilot/1",
            "verification": "verified_decision",
            "idempotency_key": "pilot-submit-1",
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_submit_search_read_and_idempotency(self) -> None:
        first = memory_submit(self.db, self.entry)
        repeated = memory_submit(self.db, self.entry)
        self.assertTrue(first["created"])
        self.assertFalse(repeated["created"])
        self.assertEqual(first["id"], repeated["id"])
        result = memory_search(self.db, {"query": "two-node pilot", "scope": "all"})
        self.assertEqual(result["count"], 1)
        read = memory_read(self.db, {"id": first["id"]})
        self.assertEqual(read["content"], self.entry["content"])
        self.assertEqual(read["metadata"]["verification"], "verified_decision")

    def test_conflicting_idempotency_key_is_rejected(self) -> None:
        memory_submit(self.db, self.entry)
        changed = {**self.entry, "content": "different content"}
        with self.assertRaises(AccessError) as caught:
            memory_submit(self.db, changed)
        self.assertEqual(caught.exception.status, 409)

    def test_same_content_with_new_key_preserves_separate_provenance(self) -> None:
        first = memory_submit(self.db, self.entry)
        repeated = memory_submit(self.db, {**self.entry, "host": "host-b", "project": "another-project", "idempotency_key": "pilot-submit-2"})
        self.assertNotEqual(first["id"], repeated["id"])
        self.assertTrue(repeated["created"])
        self.assertEqual(memory_read(self.db, {"id": repeated["id"]})["metadata"]["host"], "host-b")
        self.assertEqual(memory_search(self.db, {"query": "two-node pilot"})["count"], 2)

    def test_same_key_different_metadata_or_operation_conflicts(self) -> None:
        created = memory_submit(self.db, self.entry)
        for changes in ({"author": "other"}, {"host": "host-b"}, {"project": "another"}, {"title": "changed"}, {"source_ref": "job://other"}, {"verification": "observation"}):
            with self.subTest(changes=changes), self.assertRaises(AccessError) as caught:
                memory_submit(self.db, {**self.entry, **changes})
            self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(AccessError) as caught:
            memory_propose_update(self.db, {**self.entry, "target_id": created["id"], "expected_content_hash": created["content_hash"]})
        self.assertEqual(caught.exception.status, 409)

    def test_update_key_is_bound_to_target_and_full_envelope(self) -> None:
        first = memory_submit(self.db, self.entry)
        second = memory_submit(self.db, {**self.entry, "content": "second source", "idempotency_key": "target-2"})
        proposal = {**self.entry, "content": "same proposed content", "target_id": first["id"], "expected_content_hash": first["content_hash"], "idempotency_key": "proposal"}
        accepted = memory_propose_update(self.db, proposal)
        replay = memory_propose_update(self.db, proposal)
        self.assertEqual(accepted["id"], replay["id"])
        self.assertFalse(replay["created"])
        with self.assertRaises(AccessError) as caught:
            memory_propose_update(self.db, {**proposal, "target_id": second["id"], "expected_content_hash": second["content_hash"]})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(memory_read(self.db, {"id": accepted["id"]})["metadata"]["target_event_id"], first["id"])

    def test_all_metadata_and_external_key_are_redacted_or_hashed(self) -> None:
        marker = "s" "k-FAKEfixtureSecret000000000000"
        payload = {**self.entry, "author": "api_key=" + marker, "host": "password=" + marker,
                   "project": "access_token=" + marker, "idempotency_key": "cookie=" + marker}
        result = memory_submit(self.db, payload)
        read = memory_read(self.db, {"id": result["id"]})
        self.assertTrue(result["redacted"])
        self.assertNotIn(marker, json.dumps(read))
        self.assertEqual(len(read["metadata"]["request_hash"]), 64)
        with connect(self.db) as conn:
            row = conn.execute("SELECT external_id FROM raw_events WHERE id=?", (result["id"],)).fetchone()
        self.assertEqual(row["external_id"], hashlib.sha256(payload["idempotency_key"].encode()).hexdigest())
        proposal = memory_propose_update(self.db, {**payload, "idempotency_key": "password=" + marker,
                                                    "target_id": result["id"], "expected_content_hash": result["content_hash"]})
        self.assertNotIn(marker, json.dumps(memory_read(self.db, {"id": proposal["id"]})))

    def test_concurrent_identical_key_has_one_append(self) -> None:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: memory_submit(self.db, self.entry), range(8)))
        self.assertEqual(sum(result["created"] for result in results), 1)
        self.assertEqual(len({result["id"] for result in results}), 1)

    def test_bearer_session_and_quoted_credentials_are_redacted(self) -> None:
        examples = ('Authorization: Bearer FAKEfixtureJWT.payload.signature', 'session_id=FAKEfixtureSession', '"password": "FAKEfixture password with spaces"')
        for number, text in enumerate(examples):
            with self.subTest(text=text):
                result = memory_submit(self.db, {**self.entry, "content": text, "author": text, "idempotency_key": "secret-format-" + str(number)})
                read = memory_read(self.db, {"id": result["id"]})
                self.assertNotIn("FAKEfixture", json.dumps(read))
                self.assertTrue(result["redacted"])

    def test_secrets_are_redacted_before_storage(self) -> None:
        payload = {**self.entry, "idempotency_key": "redaction-1", "content": "keep text; api_key=s" "k-abcdefghijklmnop123456"}
        result = memory_submit(self.db, payload)
        read = memory_read(self.db, {"id": result["id"]})
        self.assertTrue(result["redacted"])
        self.assertIn("[REDACTED]", read["content"])
        self.assertNotIn("s" "k-abcdefghijklmnop123456", read["content"])

    def test_update_is_append_only_and_checks_hash(self) -> None:
        created = memory_submit(self.db, self.entry)
        original = memory_read(self.db, {"id": created["id"]})
        proposal = memory_propose_update(self.db, {
            "target_id": created["id"],
            "expected_content_hash": original["content_hash"],
            "title": "Pilot memory update",
            "content": "Proposed detail; original is unchanged.",
            "author": "codex",
            "host": "host-alpha",
            "project": "Project.AgentMemoryGraph",
            "source_ref": "job://pilot/2",
            "idempotency_key": "pilot-update-1",
        })
        self.assertFalse(proposal["applied"])
        unchanged = memory_read(self.db, {"id": created["id"]})
        self.assertEqual(unchanged["content"], self.entry["content"])
        with connect(self.db) as conn:
            proposal_event = conn.execute("SELECT event_type FROM raw_events WHERE id = ?", (proposal["id"],)).fetchone()
        self.assertEqual(proposal_event["event_type"], "memory_update_proposal")
        with self.assertRaises(AccessError) as caught:
            memory_propose_update(self.db, {
                "target_id": created["id"],
                "expected_content_hash": "0" * 64,
                "content": "stale proposal",
                "author": "codex",
                "host": "host-alpha",
                "project": "Project.AgentMemoryGraph",
                "source_ref": "job://pilot/3",
                "idempotency_key": "pilot-update-stale",
            })
        self.assertEqual(caught.exception.status, 409)

    def test_http_requires_bearer_and_serves_health(self) -> None:
        server = make_http_server(self.db, "test-token", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=3) as response:
                self.assertEqual(json.loads(response.read())["ok"], True)
            body = json.dumps(self.entry).encode("utf-8")
            request = urllib.request.Request(f"{base}/v1/memory/submit", data=body, headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(request, timeout=3)
            except urllib.error.HTTPError as error:
                self.assertEqual(error.code, 401)
                error.close()
            else:
                self.fail("unauthenticated submit unexpectedly succeeded")
            request.add_header("Authorization", "Bearer test-token")
            with urllib.request.urlopen(request, timeout=3) as response:
                self.assertEqual(response.status, 200)
                submitted = json.loads(response.read())["result"]
                self.assertTrue(submitted["created"])
            search_body = json.dumps({"query": "two-node pilot", "scope": "all"}).encode("utf-8")
            search_request = urllib.request.Request(f"{base}/v1/memory/search", data=search_body, headers={
                "Content-Type": "application/json", "Authorization": "Bearer test-token"
            })
            with urllib.request.urlopen(search_request, timeout=3) as response:
                self.assertEqual(json.loads(response.read())["result"]["count"], 1)
            read_body = json.dumps({"id": submitted["id"]}).encode("utf-8")
            read_request = urllib.request.Request(f"{base}/v1/memory/read", data=read_body, headers={
                "Content-Type": "application/json", "Authorization": "Bearer test-token"
            })
            with urllib.request.urlopen(read_request, timeout=3) as response:
                self.assertEqual(json.loads(response.read())["result"]["content"], self.entry["content"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_mcp_stdio_initializes_and_lists_tools(self) -> None:
        source = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        ]) + "\n"
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(source)), patch("sys.stdout", output):
            run_stdio(self.db)
        messages = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(messages[0]["result"]["serverInfo"]["name"], "agent-memory-graph")
        self.assertEqual({tool["name"] for tool in messages[1]["result"]["tools"]}, {
            "memory.search", "memory.read", "memory.submit", "memory.propose_update"
        })


if __name__ == "__main__":
    unittest.main()
