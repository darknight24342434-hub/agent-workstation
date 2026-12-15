from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_memory_graph.db import connect, get_raw_event, insert_raw_record, search_raw_events
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.importers.files import content_hash
from agent_memory_graph.redaction import redact_text


TOKEN_ENV = "AGENT_MEMORY_TOKEN"
MAX_BODY_BYTES = 1_000_000
MAX_CONTENT_CHARS = 100_000
MAX_TITLE_CHARS = 500
SCOPES = {"all", "important", "core", "supporting", "archive"}
SECRET_PROBE = re.compile(
    r"(?i)(?:api[_-]?key\s*[:=]\s*)[^\s\"']+|"
    r"(?:access[_-]?token\s*[:=]\s*)[^\s\"']+|"
    r"(?:refresh[_-]?token\s*[:=]\s*)[^\s\"']+|"
    r"(?:password\s*[:=]\s*)[^\s\"']+|"
    r"(?:cookie\s*[:=]\s*)[^\n]+|s" r"k-[A-Za-z0-9_-]{16,}"
)


class AccessError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _required_text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise AccessError(400, f"{field} must be text")
    value = value.strip()
    if not value or len(value) > limit:
        raise AccessError(400, f"{field} must contain 1 to {limit} characters")
    return value


def _memory_result(row: dict[str, Any]) -> dict[str, Any]:
    try:
        metadata = json.loads(row.get("metadata_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        metadata = {}
    return {
        "id": int(row["id"]),
        "title": row["title"],
        "content": row["content"],
        "source_ref": row["source_ref"],
        "source_name": row["source_name"],
        "source_type": row["source_type"],
        "metadata": metadata if isinstance(metadata, dict) else {},
        "content_hash": row["content_hash"],
        "imported_at": row["imported_at"],
        "importance_tier": row.get("importance_tier"),
        "importance_score": row.get("importance_score"),
    }


def memory_search(db_path: Path, args: dict[str, Any]) -> dict[str, Any]:
    query = _required_text(args.get("query"), "query", 500)
    limit = args.get("limit", 10)
    scope = args.get("scope", "all")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 25:
        raise AccessError(400, "limit must be an integer from 1 to 25")
    if scope not in SCOPES:
        raise AccessError(400, "unsupported scope")
    with connect(db_path) as conn:
        results = search_raw_events(conn, query, limit=limit, scope=scope)
    return {"query": query, "scope": scope, "count": len(results), "items": results}


def memory_read(db_path: Path, args: dict[str, Any]) -> dict[str, Any]:
    event_id = args.get("id")
    if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id < 1:
        raise AccessError(400, "id must be a positive integer")
    with connect(db_path) as conn:
        event = get_raw_event(conn, event_id)
    if event is None:
        raise AccessError(404, "memory entry not found")
    return _memory_result(event)


def _request_hash(operation: str, envelope: dict[str, Any]) -> str:
    canonical = json.dumps({"version": 2, "operation": operation, "request": envelope}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def redact_access_text(text: str) -> str:
    """Also cover bearer/session and quoted JSON credentials at this boundary."""
    result = redact_text(text)
    result = re.sub(r"(?i)(\b(?:authorization\s*[:=]\s*)?bearer\s+)[^\s,;\"']+", r"\1[REDACTED]", result)
    return re.sub(
        r'''(?i)((?:["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|cookie|session(?:[_-]?(?:id|token))?|token|secret)["']?)\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)''',
        lambda match: match.group(1) + "[REDACTED]", result,
    )


def _safe_metadata(value: Any) -> Any:
    if isinstance(value, str):
        return redact_access_text(value)
    if isinstance(value, dict):
        return {redact_access_text(str(key)): _safe_metadata(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_metadata(item) for item in value]
    return value


def _key_digest(key: str) -> str:
    # Never persist caller-supplied idempotency text: it can contain credentials.
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _write_record(db_path: Path, record: RawRecord) -> dict[str, Any]:
    with connect(db_path) as conn:
        # Cover the key lookup and insert with a cross-process SQLite write lease.
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT raw_events.id, raw_events.content_hash, raw_events.metadata_json "
            "FROM raw_events JOIN sources ON sources.id = raw_events.source_id "
            "WHERE sources.name = ? AND raw_events.external_id = ?",
            (record.source_name, record.external_id),
        ).fetchone()
        if previous is not None:
            metadata = json.loads(previous["metadata_json"])
            if metadata.get("request_hash") != record.metadata["request_hash"]:
                raise AccessError(409, "idempotency key already exists with a different request envelope")
            return {"id": int(previous["id"]), "content_hash": previous["content_hash"], "created": False}
        inserted = insert_raw_record(conn, record)
        row = conn.execute(
            "SELECT id, content_hash FROM raw_events WHERE source_id = "
            "(SELECT id FROM sources WHERE name = ?) AND external_id = ?",
            (record.source_name, record.external_id),
        ).fetchone()
        if row is None:
            raise AccessError(500, "write could not be read back")
        if row["content_hash"] != content_hash(record.content):
            raise AccessError(409, "idempotency key already exists with different content")
        return {"id": int(row["id"]), "content_hash": row["content_hash"], "created": inserted}


def memory_submit(db_path: Path, args: dict[str, Any]) -> dict[str, Any]:
    title = _required_text(args.get("title"), "title", MAX_TITLE_CHARS)
    content = _required_text(args.get("content"), "content", MAX_CONTENT_CHARS)
    author = _required_text(args.get("author"), "author", 160)
    host = _required_text(args.get("host"), "host", 160)
    project = _required_text(args.get("project"), "project", 300)
    source_ref = _required_text(args.get("source_ref"), "source_ref", 1000)
    verification = args.get("verification", "observation")
    if verification not in {"observation", "inference", "verified_decision"}:
        raise AccessError(400, "verification must be observation, inference, or verified_decision")
    idempotency_key = _required_text(args.get("idempotency_key"), "idempotency_key", 160)
    envelope = dict(title=title, content=content, author=author, host=host, project=project,
                    source_ref=source_ref, verification=verification, idempotency_key=idempotency_key)
    digest = _key_digest(idempotency_key)
    redacted = any(redact_access_text(value) != value for value in envelope.values())
    clean_title = redact_access_text(title)
    clean_content = redact_access_text(content)
    clean_source_ref = redact_access_text(source_ref)
    record = RawRecord(
        # The legacy schema deduplicates content within one source. A source per
        # request key preserves separate same-text submissions and their provenance.
        source_name="shared-memory-api:" + digest,
        source_type="agent_submission",
        event_type="memory_submission",
        title=clean_title,
        content=clean_content,
        source_ref=clean_source_ref,
        external_id=digest,
        metadata=_safe_metadata({
            "author": author,
            "host": host,
            "project": project,
            "verification": verification,
            "version": "1",
            "redacted": redacted,
            "request_hash": _request_hash("memory.submit", envelope),
            "request_version": 2,
        }),
    )
    return {**_write_record(db_path, record), "redacted": redacted}


def memory_propose_update(db_path: Path, args: dict[str, Any]) -> dict[str, Any]:
    target_id = args.get("target_id")
    if not isinstance(target_id, int) or isinstance(target_id, bool) or target_id < 1:
        raise AccessError(400, "target_id must be a positive integer")
    expected_hash = _required_text(args.get("expected_content_hash"), "expected_content_hash", 64)
    if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        raise AccessError(400, "expected_content_hash must be a lowercase SHA-256 digest")
    with connect(db_path) as conn:
        existing = get_raw_event(conn, target_id)
    if existing is None:
        raise AccessError(404, "target memory entry not found")
    if existing["content_hash"] != expected_hash:
        raise AccessError(409, "target changed; read it again before proposing an update")

    title = _required_text(args.get("title", existing["title"]), "title", MAX_TITLE_CHARS)
    content = _required_text(args.get("content"), "content", MAX_CONTENT_CHARS)
    author = _required_text(args.get("author"), "author", 160)
    host = _required_text(args.get("host"), "host", 160)
    project = _required_text(args.get("project"), "project", 300)
    source_ref = _required_text(args.get("source_ref"), "source_ref", 1000)
    idempotency_key = _required_text(args.get("idempotency_key"), "idempotency_key", 160)
    envelope = dict(target_id=target_id, expected_content_hash=expected_hash, title=title, content=content,
                    author=author, host=host, project=project, source_ref=source_ref, idempotency_key=idempotency_key)
    digest = _key_digest(idempotency_key)
    redacted = any(redact_access_text(value) != value for value in envelope.values() if isinstance(value, str))
    record = RawRecord(
        source_name="shared-memory-api:" + digest,
        source_type="agent_submission",
        event_type="memory_update_proposal",
        title=f"Update proposal for memory {target_id}: {redact_access_text(title)}",
        content=redact_access_text(content),
        source_ref=redact_access_text(source_ref),
        external_id=digest,
        metadata=_safe_metadata({
            "author": author,
            "host": host,
            "project": project,
            "verification": "inference",
            "version": "1",
            "target_event_id": target_id,
            "expected_content_hash": expected_hash,
            "redacted": redacted,
            "request_hash": _request_hash("memory.propose_update", envelope),
            "request_version": 2,
        }),
    )
    return {**_write_record(db_path, record), "target_id": target_id, "redacted": redacted, "applied": False}


def _dispatch(db_path: Path, method: str, args: dict[str, Any]) -> dict[str, Any]:
    if method == "memory.search":
        return memory_search(db_path, args)
    if method == "memory.read":
        return memory_read(db_path, args)
    if method == "memory.submit":
        return memory_submit(db_path, args)
    if method == "memory.propose_update":
        return memory_propose_update(db_path, args)
    raise AccessError(404, "method not found")


def make_http_server(db_path: Path, token: str, host: str = "127.0.0.1", port: int = 8760) -> ThreadingHTTPServer:
    if not token:
        raise ValueError(f"{TOKEN_ENV} is required")
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("network binding is disabled in this pilot; use a loopback address")

    class Handler(BaseHTTPRequestHandler):
        server_version = "AgentMemoryGraphAccess/1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Avoid recording query text, content, or authorization headers in logs.
            sys.stderr.write(f"memory-access {self.command} {self.path.split('?')[0]}\n")

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if urlsplit(self.path).path == "/health":
                self._send_json(200, {"ok": True, "service": "agent-memory-graph", "transport": "http", "scope": "loopback"})
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {token}"):
                self._send_json(401, {"error": "unauthorized"})
                return
            try:
                length_text = self.headers.get("Content-Length", "")
                if not length_text.isdigit():
                    raise AccessError(411, "content length required")
                length = int(length_text)
                if length > MAX_BODY_BYTES:
                    raise AccessError(413, "request body too large")
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise AccessError(400, "JSON object required")
                route = urlsplit(self.path).path
                routes = {
                    "/v1/memory/search": "memory.search",
                    "/v1/memory/read": "memory.read",
                    "/v1/memory/submit": "memory.submit",
                    "/v1/memory/propose-update": "memory.propose_update",
                }
                method = routes.get(route)
                if method is None:
                    raise AccessError(404, "not found")
                result = _dispatch(db_path, method, payload)
                self._send_json(200, {"result": result})
            except AccessError as exc:
                self._send_json(exc.status, {"error": str(exc)})
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"error": "invalid JSON"})
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"memory-access internal error: {type(exc).__name__}\n")
                self._send_json(500, {"error": "internal error"})

        def do_PUT(self) -> None:
            self._send_json(405, {"error": "method not allowed"})

        def do_DELETE(self) -> None:
            self._send_json(405, {"error": "method not allowed"})

    return ThreadingHTTPServer((host, port), Handler)


MCP_TOOLS = [
    {
        "name": "memory.search",
        "description": "Search shared memory entries. Defaults to the full archive so new unranked submissions are visible.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 25}, "scope": {"type": "string", "enum": sorted(SCOPES)}}, "required": ["query"]},
    },
    {"name": "memory.read", "description": "Read one memory entry by ID.", "inputSchema": {"type": "object", "properties": {"id": {"type": "integer", "minimum": 1}}, "required": ["id"]}},
    {"name": "memory.submit", "description": "Append a sourced memory entry; repeated idempotency keys are safe and conflicting payloads are rejected.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "content": {"type": "string"}, "author": {"type": "string"}, "host": {"type": "string"}, "project": {"type": "string"}, "source_ref": {"type": "string"}, "verification": {"type": "string", "enum": ["observation", "inference", "verified_decision"]}, "idempotency_key": {"type": "string"}}, "required": ["title", "content", "author", "host", "project", "source_ref", "idempotency_key"]}},
    {"name": "memory.propose_update", "description": "Append an update proposal only when the target SHA-256 still matches; the existing entry is never overwritten.", "inputSchema": {"type": "object", "properties": {"target_id": {"type": "integer", "minimum": 1}, "expected_content_hash": {"type": "string"}, "title": {"type": "string"}, "content": {"type": "string"}, "author": {"type": "string"}, "host": {"type": "string"}, "project": {"type": "string"}, "source_ref": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["target_id", "expected_content_hash", "content", "author", "host", "project", "source_ref", "idempotency_key"]}},
]


def _mcp_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def run_stdio(db_path: Path) -> None:
    for line in sys.stdin:
        request: Any = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                continue
            request_id = request.get("id")
            method = request.get("method")
            params = request.get("params") or {}
            if request_id is None:
                continue
            if method == "initialize":
                result = {"protocolVersion": params.get("protocolVersion", "2025-03-26"), "capabilities": {"tools": {}}, "serverInfo": {"name": "agent-memory-graph", "version": "1.0.0"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": MCP_TOOLS}
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                if not isinstance(args, dict):
                    raise AccessError(400, "tool arguments must be an object")
                value = _dispatch(db_path, str(name), args)
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "isError": False}
            else:
                print(json.dumps(_mcp_error(request_id, -32601, "method not found")), flush=True)
                continue
            print(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}, ensure_ascii=False), flush=True)
        except AccessError as exc:
            print(json.dumps({"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None, "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True}}, ensure_ascii=False), flush=True)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps(_mcp_error(request.get("id") if isinstance(request, dict) else None, -32603, type(exc).__name__)), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Local-first shared memory MCP / HTTP access service")
    parser.add_argument("--db", type=Path, required=True, help="SQLite database path; never defaults to the production memory database")
    parser.add_argument("--transport", choices=["http", "stdio"], default="http")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8760)
    args = parser.parse_args()
    if args.transport == "stdio":
        run_stdio(args.db)
        return 0
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        parser.error(f"{TOKEN_ENV} must be set for HTTP transport")
    server = make_http_server(args.db, token, args.host, args.port)
    print(f"AgentMemoryGraph HTTP listening on {args.host}:{args.port} (loopback only)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
