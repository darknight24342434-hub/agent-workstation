from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_memory_graph.importers.gemini import GeminiImportOptions, account_from_path, iter_gemini_files


class GeminiImporterTests(unittest.TestCase):
    def test_account_from_path(self) -> None:
        self.assertEqual(account_from_path(Path("outputs/source-c/result_manifest.json")), "source-c")
        self.assertIsNone(account_from_path(Path("outputs/no-account/result_manifest.json")))

    def test_iter_skips_profiles_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "outputs" / "source-a"
            target.mkdir(parents=True)
            profile = root / "profiles" / "source-a"
            profile.mkdir(parents=True)
            (target / "run_manifest.json").write_text("{}", encoding="utf-8")
            (profile / "profile_manifest.json").write_text("{}", encoding="utf-8")

            files = iter_gemini_files(root, GeminiImportOptions())

            self.assertEqual(len(files), 1)
            self.assertIn("outputs", str(files[0]))

    def test_iter_skips_flattened_profile_copy_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copied_profile = root / "UsersExample.codexgemini-video-factoryprofilessource-e"
            copied_profile.mkdir()
            (copied_profile / "manifest.json").write_text("{}", encoding="utf-8")

            files = iter_gemini_files(root, GeminiImportOptions())

            self.assertEqual(files, [])


if __name__ == "__main__":
    unittest.main()
