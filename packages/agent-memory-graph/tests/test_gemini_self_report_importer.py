from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_memory_graph.db import connect, initialize_db, search_raw_events
from agent_memory_graph.importers.gemini_self_report import GeminiSelfReportOptions, import_gemini_self_report
from agent_memory_graph.services.importance import decide_importance, rank_events


class GeminiSelfReportImporterTests(unittest.TestCase):
    def test_imports_self_report_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "gemini-self-report-source-d.json"
            capture.write_text(
                json.dumps(
                    {
                        "account": "source-d",
                        "status": "captured",
                        "url": "https://gemini.google.com/app/abc",
                        "captured_at": "2026-06-28T00:00:00Z",
                        "profile_path": "profiles/source-d",
                        "prompt": "請整理你對我的記憶",
                        "response_text": "我記得你在建立 AgentMemoryGraph，並偏好繁體中文與本機優先流程。",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            db_path = root / "memory.sqlite3"
            initialize_db(db_path)

            with connect(db_path) as conn:
                result = import_gemini_self_report(conn, [capture], GeminiSelfReportOptions())
                rank_events(conn, only_unranked=True)
                results = search_raw_events(conn, "AgentMemoryGraph", limit=10)

            self.assertEqual(result.inserted, 1)
            self.assertEqual(result.failed, 0)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["source_name"], "gemini_self_report_source-d")
            self.assertEqual(results[0]["importance_tier"], "core")

    def test_self_report_importance_is_core(self) -> None:
        decision = decide_importance(
            {
                "source_name": "gemini_self_report_source-a",
                "event_type": "self_report_memory",
                "title": "Gemini self-report memory source-a",
                "content": "Gemini says it remembers AgentMemoryGraph.",
                "source_ref": "capture.json",
                "metadata_json": "{}",
            }
        )
        self.assertEqual(decision.tier, "core")


if __name__ == "__main__":
    unittest.main()
