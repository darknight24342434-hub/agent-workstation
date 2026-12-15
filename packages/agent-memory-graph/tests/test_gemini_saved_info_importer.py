from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_memory_graph.db import connect, initialize_db, search_raw_events
from agent_memory_graph.importers.gemini_saved_info import GeminiSavedInfoOptions, import_gemini_saved_info
from agent_memory_graph.services.importance import rank_events


class GeminiSavedInfoImporterTests(unittest.TestCase):
    def test_imports_browser_capture_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "gemini-saved-info-source-b.json"
            capture.write_text(
                json.dumps(
                    {
                        "account": "source-b",
                        "status": "captured_saved_info_page",
                        "url": "https://gemini.google.com/saved-info",
                        "title": "Saved info",
                        "captured_at": "2026-06-28T00:00:00Z",
                        "profile_path": "profiles/source-b",
                        "page_text": "Saved info",
                        "items": [
                            {"text": "使用者偏好使用繁體中文。"},
                            {"text": "Use local-first memory graph for agent handoff."},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            db_path = root / "memory.sqlite3"
            initialize_db(db_path)

            with connect(db_path) as conn:
                result = import_gemini_saved_info(conn, [capture], GeminiSavedInfoOptions())
                rank_events(conn, only_unranked=True)
                results = search_raw_events(conn, "繁體中文", limit=10)

            self.assertEqual(result.inserted, 3)
            self.assertEqual(result.failed, 0)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["source_name"], "gemini_web_source-b")
            self.assertEqual(results[0]["importance_tier"], "core")


if __name__ == "__main__":
    unittest.main()
