from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events
from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.services.importance import decide_importance, rank_events


class ImportanceTests(unittest.TestCase):
    def test_codex_thread_summary_is_archive(self) -> None:
        decision = decide_importance(
            {
                "source_name": "codex",
                "event_type": "conversation",
                "title": "Thread title",
                "content": "Codex thread summary",
                "source_ref": "codex://thread/1",
                "metadata_json": "{}",
            }
        )
        self.assertEqual(decision.tier, "archive")

    def test_hermes_session_summary_is_archive(self) -> None:
        decision = decide_importance(
            {
                "source_name": "hermes_source",
                "event_type": "conversation",
                "title": "Hermes session",
                "content": "Hermes session summary",
                "source_ref": "hermes://session/1",
                "metadata_json": "{}",
            }
        )
        self.assertEqual(decision.tier, "archive")

    def test_user_instruction_is_core(self) -> None:
        decision = decide_importance(
            {
                "source_name": "codex",
                "event_type": "message",
                "title": "User task",
                "content": "請接續 Gemini 影片任務",
                "source_ref": "codex://message/1",
                "metadata_json": '{"role":"user"}',
            }
        )
        self.assertEqual(decision.tier, "core")

    def test_error_log_is_supporting(self) -> None:
        decision = decide_importance(
            {
                "source_name": "gemini_factory",
                "event_type": "artifact_log",
                "title": "retry log",
                "content": "timeout retry failed because quota limit",
                "source_ref": "run.log",
                "metadata_json": "{}",
            }
        )
        self.assertEqual(decision.tier, "supporting")

    def test_claude_memory_is_core(self) -> None:
        decision = decide_importance(
            {
                "source_name": "claude",
                "event_type": "file",
                "title": "MEMORY.md",
                "content": "Durable project memory",
                "source_ref": "home/user/.claude/projects/example/memory/MEMORY.md",
                "metadata_json": "{}",
            }
        )
        self.assertEqual(decision.tier, "core")

    def test_ranked_search_defaults_to_important(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "memory.sqlite3"
            initialize_db(db_path)
            with connect(db_path) as conn:
                insert_raw_record(
                    conn,
                    RawRecord(
                        source_name="codex",
                        source_type="codex_state",
                        event_type="conversation",
                        title="Hermes Gemini thread",
                        content="Codex thread: Hermes Gemini project",
                        source_ref="codex://thread/1",
                        external_id="thread-1",
                    ),
                )
                insert_raw_record(
                    conn,
                    RawRecord(
                        source_name="codex",
                        source_type="codex_rollout",
                        event_type="message",
                        title="Hermes Gemini user",
                        content="Continue the Hermes Gemini project task",
                        source_ref="codex://message/1",
                        external_id="message-1",
                        metadata={"role": "user"},
                    ),
                )
                rank_events(conn, batch_size=10)
                important = search_raw_events(conn, "Hermes Gemini", limit=10)
                all_results = search_raw_events(conn, "Hermes Gemini", limit=10, scope="all")

            self.assertEqual(len(important), 1)
            self.assertIn("user", important[0]["title"])
            self.assertEqual(len(all_results), 2)


if __name__ == "__main__":
    unittest.main()
