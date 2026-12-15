from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.importers.files import build_file_record, should_skip_path
from agent_memory_graph.services.context import build_context_bundle, write_context_bundle
from agent_memory_graph.services.discovery import find_keyword_candidates, summarize_path


def test_context_bundle_omits_result_when_event_disappears_between_search_and_fetch(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        assert insert_raw_record(
            conn,
            RawRecord(
                source_name="round171",
                source_type="unit",
                event_type="message",
                title="vanishing event",
                content="round171 vanishing search token",
                source_ref="unit://round171/vanishing",
                external_id="round171-vanishing",
            ),
        )
        event_id = conn.execute("SELECT id FROM raw_events").fetchone()["id"]
        original_get_raw_event = build_context_bundle.__globals__["get_raw_event"]

        def deleting_get_raw_event(inner_conn: sqlite3.Connection, requested_id: int):
            inner_conn.execute("DELETE FROM raw_events WHERE id = ?", (event_id,))
            return original_get_raw_event(inner_conn, requested_id)

        build_context_bundle.__globals__["get_raw_event"] = deleting_get_raw_event
        try:
            bundle = build_context_bundle(conn, "round171 vanishing", limit=1, scope="all")
        finally:
            build_context_bundle.__globals__["get_raw_event"] = original_get_raw_event

    assert "- Result count: 1" in bundle
    assert "## 1. vanishing event" not in bundle
    assert "```text" not in bundle


def test_write_context_bundle_sanitizes_empty_or_symbol_only_query(tmp_path: Path) -> None:
    written = write_context_bundle(tmp_path, " /// ??? ", "bundle body")

    assert written.parent == tmp_path
    assert written.name.startswith("context-")
    assert written.name.endswith("-context.md")
    assert written.read_text(encoding="utf-8") == "bundle body"


def test_build_file_record_reads_utf8_sig_redacts_secret_and_preserves_metadata(tmp_path: Path) -> None:
    source = tmp_path / "capture.md"
    source.write_text("\ufeffapi_key = s" "k-1234567890abcdef\nnormal line", encoding="utf-8")

    record = build_file_record(source, "round171-files")

    assert record.title == "capture.md"
    assert record.source_name == "round171-files"
    assert record.source_type == "local_file"
    assert record.event_type == "file"
    assert "s" "k-1234567890abcdef" not in record.content
    assert "api_key = [REDACTED]" in record.content
    assert record.metadata["extension"] == ".md"
    assert record.metadata["size_bytes"] == source.stat().st_size
    assert record.external_id is not None
    assert str(source.resolve()) in record.external_id


def test_search_cjk_query_falls_back_to_like_when_fts_match_is_empty(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        assert insert_raw_record(
            conn,
            RawRecord(
                source_name="round171-cjk",
                source_type="unit",
                event_type="message",
                title="中文邊界",
                content="這段內容包含Sample Agent記憶與任務上下文",
                source_ref="unit://round171/cjk",
                external_id="round171-cjk",
            ),
        )
        rows = search_raw_events(conn, "Sample Agent記憶", limit=5, scope="all")

    assert len(rows) == 1
    assert rows[0]["title"] == "中文邊界"
    assert "Sample Agent" in rows[0]["snippet"]


def test_summarize_path_respects_max_files_and_marks_truncated(tmp_path: Path) -> None:
    root = tmp_path / "many"
    root.mkdir()
    for index in range(3):
        (root / f"sample-{index}.md").write_text(f"payload {index}", encoding="utf-8")

    file_count, text_count, total_bytes, sensitive_count, samples, truncated, warnings = summarize_path(root, max_files=2)

    assert file_count == 2
    assert text_count == 2
    assert total_bytes > 0
    assert sensitive_count == 0
    assert len(samples) == 2
    assert truncated is True
    assert warnings == []


def test_find_keyword_candidates_ignores_missing_roots_and_skip_directories(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    skipped = root / "node_modules" / "gemini-cache"
    skipped.mkdir(parents=True)
    kept = root / "codex-logs"
    kept.mkdir()

    candidates = find_keyword_candidates([tmp_path / "missing", root], max_depth=3)

    assert [candidate.path for candidate in candidates] == [kept]
    assert candidates[0].category == "codex"


@pytest.mark.parametrize(
    "path",
    [
        Path("profiles") / "source-a" / "history.md",
        Path("Default") / "Local Storage" / "state.json",
        Path("safe") / "profile-cache" / "notes.txt",
        Path("safe") / "Cache" / "blob.log",
    ],
)
def test_should_skip_path_rejects_browser_profile_and_cache_boundaries(path: Path) -> None:
    assert should_skip_path(path) is True
