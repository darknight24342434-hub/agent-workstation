import json
import tempfile
import unittest
from pathlib import Path

from llmt import blind


class TestBlind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def sample(self):
        return {"name": "generic-eval", "title": "Private Evaluation Label", "base": "main",
                "lora": [{"name": "adapter-secret", "alias": "model-a"}],
                "questions": [{"id": 1, "type": "general", "prompt": "Explain a simple idea.", "seed": 7}],
                "mask": ["PRIVATE-TAG"]}

    def test_groups_are_neutral(self):
        self.assertEqual(blind.groups_of(self.sample()), ["base", "model-a"])

    def test_chat_and_raw_requests(self):
        b = self.sample()
        path, req = blind.request_for(b, b["questions"][0])
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(req["messages"][0]["content"], "Explain a simple idea.")
        b["format"] = "raw"
        path, req = blind.request_for(b, b["questions"][0])
        self.assertEqual(path, "/completion")
        self.assertEqual(req["prompt"], "Explain a simple idea.")

    def test_build_masks_private_tag_and_hides_model_names(self):
        b = self.sample()
        outputs = {"base_1": {"text": "A PRIVATE-TAG answer", "tokens": 4},
                   "model-a_1": {"text": "A generic answer", "tokens": 4}}
        source = self.root / "outputs.json"
        source.write_text(json.dumps(outputs), encoding="utf-8")
        out = blind.build(b, source, self.root / "evaluation")
        page = (out / "blind.html").read_text(encoding="utf-8")
        key = json.loads((out / "key.json").read_text(encoding="utf-8"))
        self.assertNotIn("adapter-secret", page)
        self.assertNotIn("PRIVATE-TAG", page)
        self.assertEqual(key["masked"]["base_1"], 1)
        self.assertTrue((out / "rate.html").is_file())

    def test_build_rejects_incomplete_outputs(self):
        source = self.root / "outputs.json"
        source.write_text("{}", encoding="utf-8")
        with self.assertRaises(SystemExit):
            blind.build(self.sample(), source, self.root / "out")

    def test_page_id_is_stable_and_neutral(self):
        self.assertEqual(blind.page_id("generic-eval"), blind.page_id("generic-eval"))
        self.assertTrue(blind.page_id("generic-eval").startswith("B-"))


if __name__ == "__main__":
    unittest.main()
