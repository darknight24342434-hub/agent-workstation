from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db, search_raw_events
from agent_memory_graph.importers.codex import import_recent_codex_threads


@pytest.mark.xfail(reason="Codex rollout_path is trusted without constraining it to an allowed Codex state root", strict=True)
def test_codex_importer_rejects_rollout_path_outside_state_root() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        outside = root / "outside-project.jsonl"
        outside.write_text(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "outside rollout sentinel"}],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        state_db = root / "state.sqlite3"
        with sqlite3.connect(state_db) as conn:
            conn.execute(
                """
                CREATE TABLE threads (
                    id TEXT,
                    title TEXT,
                    cwd TEXT,
                    source TEXT,
                    model_provider TEXT,
                    rollout_path TEXT,
                    created_at INTEGER,
                    updated_at INTEGER,
                    tokens_used INTEGER,
                    has_user_event INTEGER
                )
                """
            )
            conn.execute(
                """
                INSERT INTO threads(
                    id, title, cwd, source, model_provider, rollout_path,
                    created_at, updated_at, tokens_used, has_user_event
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("thread-1", "Untrusted path", str(root), "codex", "openai", str(outside), 1, 2, 0, 1),
            )

        target_db = root / "memory.sqlite3"
        initialize_db(target_db)
        with connect(target_db) as conn:
            result = import_recent_codex_threads(conn, state_db, limit=1, messages_per_thread=10)
            results = search_raw_events(conn, "outside rollout sentinel", limit=10, scope="all")

        assert result.failed == 0
        assert results == []
