from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events
from agent_memory_graph.importers.base import RawRecord


@pytest.mark.xfail(
    reason="newly imported raw_events are invisible to default important-scope search until event_importance is populated",
    strict=True,
)
def test_imported_record_is_visible_to_default_search_without_manual_ranking() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "memory.sqlite3"
        initialize_db(db_path)

        with connect(db_path) as conn:
            inserted = insert_raw_record(
                conn,
                RawRecord(
                    source_name="codex",
                    source_type="codex_rollout",
                    event_type="message",
                    title="Round4 default search contract",
                    content="UniqueRound4Sentinel user instruction should be findable after import.",
                    source_ref="unit://round4/default-search-contract",
                    external_id="round4-default-search-contract",
                    metadata={"role": "user"},
                ),
            )
            results = search_raw_events(conn, "UniqueRound4Sentinel", limit=5)

    assert inserted is True
    assert len(results) == 1
