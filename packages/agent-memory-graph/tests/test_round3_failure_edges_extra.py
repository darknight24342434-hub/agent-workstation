from __future__ import annotations

import json
from pathlib import Path

from agent_memory_graph.db import connect, initialize_db, insert_raw_record
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.importers.gemini import GeminiImportOptions, import_gemini_factory_roots
from agent_memory_graph.importers.gemini_saved_info import import_gemini_saved_info
from agent_memory_graph.importers.gemini_self_report import import_gemini_self_report
from agent_memory_graph.services.context import build_context_bundle


def test_saved_info_import_continues_after_invalid_capture_without_partial_bad_write(tmp_path: Path) -> None:
    valid = tmp_path / "gemini-saved-info-source-a.json"
    invalid = tmp_path / "gemini-saved-info-source-b.json"
    valid.write_text(
        json.dumps(
            {
                "account": "source-a",
                "captured_at": "2026-07-03T00:00:00Z",
                "items": [{"text": "durable saved info item"}],
            }
        ),
        encoding="utf-8",
    )
    invalid.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        result = import_gemini_saved_info(conn, [tmp_path])
        rows = conn.execute("SELECT title, content FROM raw_events ORDER BY id").fetchall()

    assert result.inserted == 1
    assert result.failed == 1
    assert "ValueError" in result.errors[0]
    assert len(rows) == 1
    assert rows[0]["title"] == "Gemini Saved info source-a #1"
    assert rows[0]["content"] == "durable saved info item"


def test_self_report_import_skips_duplicate_capture_path_without_second_insert(tmp_path: Path) -> None:
    capture = tmp_path / "gemini-self-report-source-c.json"
    capture.write_text(
        json.dumps(
            {
                "account": "source-c",
                "status": "ok",
                "prompt": "summarize memory",
                "response_text": "self report payload",
            }
        ),
        encoding="utf-8",
    )
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        result = import_gemini_self_report(conn, [capture, capture])
        count = conn.execute("SELECT COUNT(*) AS count FROM raw_events").fetchone()["count"]

    assert result.inserted == 1
    assert result.skipped == 1
    assert result.failed == 0
    assert count == 1


def test_context_bundle_truncates_long_event_content_at_export_boundary(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)
    long_content = "needle " + ("A" * 4100) + " tail-should-not-appear"

    with connect(db_path) as conn:
        assert insert_raw_record(
            conn,
            RawRecord(
                source_name="round3-extra",
                source_type="unit",
                event_type="message",
                title="long context event",
                content=long_content,
                source_ref="unit://round3-extra/context",
                external_id="round3-extra-context",
            ),
        )
        bundle = build_context_bundle(conn, "needle", limit=1, scope="all")

    assert "- Result count: 1" in bundle
    assert "...[truncated]" in bundle
    assert "tail-should-not-appear" not in bundle


def test_gemini_factory_missing_root_reports_error_without_failed_count_or_db_write(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)
    missing_root = tmp_path / "missing-gemini-root"

    with connect(db_path) as conn:
        result = import_gemini_factory_roots(conn, [missing_root], GeminiImportOptions())
        count = conn.execute("SELECT COUNT(*) AS count FROM raw_events").fetchone()["count"]

    assert result.inserted == 0
    assert result.skipped == 0
    assert result.failed == 0
    assert count == 0
    assert result.errors == [f"Missing root: {missing_root}"]
