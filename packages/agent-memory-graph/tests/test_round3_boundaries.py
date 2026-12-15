from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.importers.codex import parse_rollout_items
from agent_memory_graph.importers.files import should_skip_path
from agent_memory_graph.importers.gemini_saved_info import import_gemini_saved_info
from agent_memory_graph.importers.gemini_self_report import import_gemini_self_report
from agent_memory_graph.importers.gemini_takeout import GeminiTakeoutOptions, import_gemini_takeout


def test_search_bad_fts_syntax_falls_back_to_like_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "memory.sqlite3"
        initialize_db(db_path)
        with connect(db_path) as conn:
            insert_raw_record(
                conn,
                RawRecord(
                    source_name="local",
                    source_type="unit",
                    event_type="file",
                    title="literal punctuation",
                    content='Look for an exact "quoted phrase" with punctuation.',
                    source_ref="unit://punctuation",
                    external_id="punctuation",
                ),
            )

            results = search_raw_events(conn, '"quoted phrase"', limit=5, scope="all")

    assert len(results) == 1
    assert results[0]["title"] == "literal punctuation"


def test_codex_rollout_parser_collects_json_errors_and_deduplicates_content() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rollout = Path(tmp) / "rollout.jsonl"
        message = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "same assistant payload"}],
            },
        }
        rollout.write_text(
            "\n".join(
                [
                    json.dumps(message),
                    "{not valid json",
                    json.dumps(message),
                ]
            ),
            encoding="utf-8",
        )

        items, errors = parse_rollout_items(rollout, max_items=10, max_chars=200)

    assert len(items) == 1
    assert items[0].content == "same assistant payload"
    assert len(errors) == 1
    assert "Expecting property name" in errors[0]


def test_gemini_importers_return_failed_result_for_missing_path() -> None:
    missing = Path("Z:/definitely/not/here/gemini-capture.json")

    saved = import_gemini_saved_info(None, [missing])  # type: ignore[arg-type]
    self_report = import_gemini_self_report(None, [missing])  # type: ignore[arg-type]

    assert saved.inserted == 0
    assert saved.failed == 1
    assert "FileNotFoundError" in saved.errors[0]
    assert self_report.inserted == 0
    assert self_report.failed == 1
    assert "FileNotFoundError" in self_report.errors[0]


def test_gemini_takeout_counts_invalid_json_entry_as_failed_without_aborting() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        takeout = root / "Takeout" / "My Activity" / "Gemini Apps"
        takeout.mkdir(parents=True)
        (takeout / "bad.json").write_text("{bad json", encoding="utf-8")
        (takeout / "good.txt").write_text("Prompt about Gemini retry timeout", encoding="utf-8")
        db_path = root / "memory.sqlite3"
        initialize_db(db_path)

        with connect(db_path) as conn:
            result = import_gemini_takeout(conn, [root / "Takeout"], "source-a", GeminiTakeoutOptions())

    assert result.inserted == 1
    assert result.failed == 1
    assert "JSONDecodeError" in result.errors[0]


@pytest.mark.xfail(reason="skip-path matching is partly case-sensitive, so lower-case browser profile dirs can leak through", strict=True)
def test_should_skip_path_is_case_insensitive_for_profile_storage_dirs() -> None:
    assert should_skip_path(Path("default") / "code cache" / "cached-token.txt")
