from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.importers.codex import truncate_content as truncate_codex_content
from agent_memory_graph.importers.gemini_takeout import truncate_content as truncate_takeout_content


def _insert_search_fixture(conn) -> None:
    for index in range(2):
        insert_raw_record(
            conn,
            RawRecord(
                source_name="round7",
                source_type="unit",
                event_type="message",
                title=f"round7 limit fixture {index}",
                content="round7 negative limit sentinel",
                source_ref=f"unit://round7/{index}",
                external_id=f"round7-negative-limit-{index}",
            ),
        )


@pytest.mark.xfail(reason="search_raw_events accepts negative limits; SQLite LIMIT -1 disables the cap", strict=True)
def test_search_rejects_negative_limit_instead_of_returning_unbounded_results() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "memory.sqlite3"
        initialize_db(db_path)
        with connect(db_path) as conn:
            _insert_search_fixture(conn)

            with pytest.raises(ValueError):
                search_raw_events(conn, "round7 negative limit sentinel", limit=-1, scope="all")


@pytest.mark.xfail(reason="truncate helpers accept non-positive max_chars and produce misleading truncated output", strict=True)
def test_truncate_helpers_reject_non_positive_max_chars() -> None:
    with pytest.raises(ValueError):
        truncate_codex_content("abcdef", 0)

    with pytest.raises(ValueError):
        truncate_takeout_content("abcdef", -1)
