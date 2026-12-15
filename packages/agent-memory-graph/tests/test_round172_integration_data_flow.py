from __future__ import annotations

from pathlib import Path

import pytest

from agent_memory_graph.db import connect, get_raw_event, initialize_db, insert_raw_record
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.paths import default_db_path


@pytest.mark.xfail(
    reason="default_db_path is derived from Path.cwd(), so scheduled/shortcut CLI runs can write to the wrong data directory",
    strict=True,
)
def test_default_database_path_is_project_root_stable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)

    assert default_db_path() == Path(__file__).resolve().parents[1] / "data" / "db" / "memory.sqlite3"


@pytest.mark.xfail(
    reason="get_or_create_source keys only by name and silently reuses a source with a conflicting source_type",
    strict=True,
)
def test_source_identity_rejects_or_preserves_source_type_contract(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        insert_raw_record(
            conn,
            RawRecord(
                source_name="shared-source",
                source_type="type_a",
                event_type="file",
                title="first",
                content="first content",
                source_ref="unit://first",
                external_id="first",
            ),
        )
        insert_raw_record(
            conn,
            RawRecord(
                source_name="shared-source",
                source_type="type_b",
                event_type="message",
                title="second",
                content="second content",
                source_ref="unit://second",
                external_id="second",
            ),
        )
        second = get_raw_event(conn, 2)

    assert second is not None
    assert second["source_type"] == "type_b"
