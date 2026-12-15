from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from agent_memory_graph.db import connect, initialize_db, search_raw_events
from agent_memory_graph.importers.gemini_takeout import GeminiTakeoutOptions, import_gemini_takeout
from agent_memory_graph.services.importance import decide_importance, rank_events


class GeminiTakeoutImporterTests(unittest.TestCase):
    def test_imports_my_activity_json_items_from_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            takeout = root / "Takeout"
            target = takeout / "My Activity" / "Gemini Apps"
            target.mkdir(parents=True)
            (target / "MyActivity.json").write_text(
                json.dumps(
                    [
                        {
                            "header": "Gemini Apps",
                            "title": "Asked Gemini about Hermes source-e quota",
                            "time": "2026-06-01T12:00:00Z",
                            "products": ["Gemini Apps"],
                            "details": [{"name": "Prompt", "text": "retry source-e after quota timeout"}],
                        },
                        {
                            "header": "Gemini Apps",
                            "title": "Asked Gemini about Codex memory graph",
                            "time": "2026-06-01T13:00:00Z",
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            db_path = root / "memory.sqlite3"
            initialize_db(db_path)

            with connect(db_path) as conn:
                result = import_gemini_takeout(conn, [takeout], "source-e", GeminiTakeoutOptions())
                rank_events(conn, only_unranked=True)
                results = search_raw_events(conn, "source-e quota", limit=10)

            self.assertEqual(result.inserted, 2)
            self.assertEqual(result.skipped, 0)
            self.assertEqual(result.failed, 0)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["source_name"], "gemini_web_source-e")
            self.assertEqual(results[0]["importance_tier"], "supporting")

    def test_imports_relevant_json_from_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zip_path = root / "takeout-source-a.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr(
                    "Takeout/My Activity/Gemini Apps/MyActivity.json",
                    json.dumps(
                        [
                            {
                                "header": "Gemini Apps",
                                "title": "Asked Gemini to draft a handoff",
                                "time": "2026-06-02T01:00:00Z",
                            }
                        ]
                    ),
                )
                archive.writestr("Takeout/Chrome/History.json", "[]")
            db_path = root / "memory.sqlite3"
            initialize_db(db_path)

            with connect(db_path) as conn:
                result = import_gemini_takeout(conn, [zip_path], "source-a", GeminiTakeoutOptions())
                result_again = import_gemini_takeout(conn, [zip_path], "source-a", GeminiTakeoutOptions())

            self.assertEqual(result.inserted, 1)
            self.assertEqual(result_again.inserted, 0)
            self.assertEqual(result_again.skipped, 1)

    def test_gemini_saved_info_is_core(self) -> None:
        decision = decide_importance(
            {
                "source_name": "gemini_web_source-c",
                "event_type": "saved_info",
                "title": "Saved info",
                "content": "User prefers Traditional Chinese and local-first workflows.",
                "source_ref": "gemini://saved-info/source-c",
                "metadata_json": "{}",
            }
        )
        self.assertEqual(decision.tier, "core")


if __name__ == "__main__":
    unittest.main()
