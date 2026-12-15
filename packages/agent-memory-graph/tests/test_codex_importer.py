from __future__ import annotations

import unittest

from agent_memory_graph.importers.codex import extract_content_item


class CodexImporterTests(unittest.TestCase):
    def test_extracts_response_message_text(self) -> None:
        item = extract_content_item(
            7,
            {
                "timestamp": "2026-06-27T00:00:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hello"}],
                },
            },
            max_chars=100,
        )
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item.role, "assistant")
        self.assertEqual(item.content, "hello")

    def test_redacts_tool_arguments(self) -> None:
        item = extract_content_item(
            9,
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "arguments": "api_key=secret-value",
                },
            },
            max_chars=100,
        )
        self.assertIsNotNone(item)
        assert item is not None
        self.assertIn("[REDACTED]", item.content)
        self.assertNotIn("secret-value", item.content)


if __name__ == "__main__":
    unittest.main()
