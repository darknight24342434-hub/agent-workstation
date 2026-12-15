from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_memory_graph.services.discovery import classify_path, discover_sources, render_inventory_markdown


class DiscoveryTests(unittest.TestCase):
    def test_classifies_known_source_path(self) -> None:
        self.assertEqual(classify_path(Path("workspace/hermes-agent/logs")), "hermes")
        self.assertEqual(classify_path(Path("workspace/Claude/projects")), "claude")

    def test_discovers_keyword_candidate_without_secret_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes = root / "hermes-agent"
            hermes.mkdir()
            (hermes / ".env").write_text("TOKEN=secret", encoding="utf-8")
            (hermes / "run.log").write_text("hello", encoding="utf-8")

            candidates = discover_sources(
                root,
                extra_roots=[root],
                max_files_per_candidate=10,
                include_known=False,
            )
            report = render_inventory_markdown(candidates)

            self.assertIn("hermes", report)
            self.assertIn("Sensitive-looking filenames: 1", report)
            self.assertNotIn("TOKEN=secret", report)


if __name__ == "__main__":
    unittest.main()
