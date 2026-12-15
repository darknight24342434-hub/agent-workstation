from __future__ import annotations

import unittest

from agent_memory_graph.importers.hermes import truncate_content


class HermesImporterTests(unittest.TestCase):
    def test_truncate_redacts_secret(self) -> None:
        text = truncate_content("api_key=secret-value", 100)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn("secret-value", text)


if __name__ == "__main__":
    unittest.main()
