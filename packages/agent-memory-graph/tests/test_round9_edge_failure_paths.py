from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.importers.codex import parse_rollout_items
from agent_memory_graph.importers.gemini_takeout import import_gemini_takeout


def test_search_rejects_unknown_scope_before_running_query(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        with pytest.raises(ValueError, match="Unsupported search scope"):
            search_raw_events(conn, "anything", scope="not-a-scope")


def test_search_zero_limit_returns_no_rows_without_error(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        inserted = insert_raw_record(
            conn,
            RawRecord(
                source_name="round9",
                source_type="unit",
                event_type="message",
                title="round9 zero limit",
                content="round9 searchable payload",
                source_ref="unit://round9/zero-limit",
                external_id="round9-zero-limit",
            ),
        )

        assert inserted is True
        assert search_raw_events(conn, "round9 searchable payload", limit=0, scope="all") == []


def test_insert_raw_record_skips_duplicate_content_hash_even_with_new_external_id(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    first = RawRecord(
        source_name="round9-duplicates",
        source_type="unit",
        event_type="message",
        title="first title",
        content="same content should dedupe",
        source_ref="unit://round9/first",
        external_id="first-external-id",
    )
    second = RawRecord(
        source_name="round9-duplicates",
        source_type="unit",
        event_type="message",
        title="second title",
        content="same content should dedupe",
        source_ref="unit://round9/second",
        external_id="second-external-id",
    )

    with connect(db_path) as conn:
        assert insert_raw_record(conn, first) is True
        assert insert_raw_record(conn, second) is False
        count = conn.execute("SELECT COUNT(*) AS count FROM raw_events").fetchone()["count"]

    assert count == 1


def test_raw_events_fts_tracks_updates_and_deletes(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        assert insert_raw_record(
            conn,
            RawRecord(
                source_name="round9-fts",
                source_type="unit",
                event_type="message",
                title="old title",
                content="oldtoken only",
                source_ref="unit://round9/fts",
                external_id="round9-fts",
            ),
        )
        event_id = conn.execute("SELECT id FROM raw_events").fetchone()["id"]

        conn.execute("UPDATE raw_events SET content = ? WHERE id = ?", ("newtoken only", event_id))
        assert search_raw_events(conn, "newtoken", scope="all")
        assert search_raw_events(conn, "oldtoken", scope="all") == []

        conn.execute("DELETE FROM raw_events WHERE id = ?", (event_id,))
        assert search_raw_events(conn, "newtoken", scope="all") == []


def test_codex_rollout_parser_ignores_blank_unknown_and_bad_payload_lines(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
        "\n".join(
            [
                "",
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "system", "content": "skip"}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": []}}),
                json.dumps({"type": "response_item", "payload": "not-a-dict"}),
                json.dumps(
                    {
                        "type": "event_msg",
                        "timestamp": "2026-07-03T00:00:00Z",
                        "payload": {"type": "user_message", "message": "keep this user message"},
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )

    items, errors = parse_rollout_items(rollout, max_items=10, max_chars=1000)

    assert errors == []
    assert len(items) == 1
    assert items[0].role == "user"
    assert items[0].content == "keep this user message"


def test_gemini_takeout_imports_utf16_text_and_ignores_unrelated_entries(tmp_path: Path) -> None:
    archive_path = tmp_path / "takeout-source-a.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "Takeout/Gemini Apps/utf16.txt",
            "Gemini UTF16 boundary payload".encode("utf-16"),
        )
        archive.writestr("Takeout/Mail/unrelated.txt", b"Gemini keyword in unrelated product should not import")

    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)
    with connect(db_path) as conn:
        result = import_gemini_takeout(conn, [archive_path], account="source-a")
        rows = conn.execute("SELECT title, content FROM raw_events").fetchall()

    assert result.inserted == 1
    assert result.failed == 0
    assert len(rows) == 1
    assert rows[0]["title"] == "utf16.txt"
    assert "Gemini UTF16 boundary payload" in rows[0]["content"]


def test_gemini_takeout_bad_zip_is_reported_as_failed_without_db_writes(tmp_path: Path) -> None:
    archive_path = tmp_path / "broken-source-a.zip"
    archive_path.write_bytes(b"not a zip file")
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        result = import_gemini_takeout(conn, [archive_path], account="source-a")
        count = conn.execute("SELECT COUNT(*) AS count FROM raw_events").fetchone()["count"]

    assert result.inserted == 0
    assert result.failed == 1
    assert count == 0
    assert "BadZipFile" in result.errors[0]


def test_connection_context_manager_closes_after_exception(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with pytest.raises(RuntimeError):
        with connect(db_path) as conn:
            conn.execute("SELECT 1")
            raise RuntimeError("force close path")

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")
