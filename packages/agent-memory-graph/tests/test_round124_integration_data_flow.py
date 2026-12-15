from __future__ import annotations

from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db


@pytest.mark.xfail(
    reason="main SQLite connections use the default DELETE journal instead of WAL for reader/writer concurrency",
    strict=True,
)
def test_sqlite_connection_enables_wal_for_concurrent_import_and_search(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.sqlite3"
    initialize_db(db_path)

    with connect(db_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]

    assert journal_mode.lower() == "wal"
