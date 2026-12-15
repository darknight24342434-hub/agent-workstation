from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events, stats
from agent_memory_graph.importers.base import RawRecord


class DbTests(unittest.TestCase):
    def test_insert_and_search_raw_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "memory.sqlite3"
            initialize_db(db_path)
            record = RawRecord(
                source_name="test",
                source_type="unit",
                event_type="message",
                title="Hermes Agent task",
                content="Gemini factory failed because quota was exhausted.",
                source_ref="unit://event/1",
                external_id="event-1",
            )
            with connect(db_path) as conn:
                self.assertTrue(insert_raw_record(conn, record))
                self.assertFalse(insert_raw_record(conn, record))
                results = search_raw_events(conn, "Gemini quota", limit=5, scope="all")
                counts = stats(conn)
            self.assertEqual(len(results), 1)
            self.assertEqual(counts["sources"], 1)
            self.assertEqual(counts["raw_events"], 1)
            self.assertEqual(counts["event_importance"], 0)


if __name__ == "__main__":
    unittest.main()
