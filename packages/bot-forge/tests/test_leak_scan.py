"""Synthetic, in-process release-gate tests; never invoke network or model CLIs."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

_SPEC = importlib.util.spec_from_file_location("app_p0_leak_scan", Path(__file__).resolve().parents[1] / "scripts" / "leak_scan.py")
leak = importlib.util.module_from_spec(_SPEC)
# The scanner looks for the original workspace drive path; samples are assembled at runtime so this
# file itself never carries the literal path.
WS = "F:" + "\\" + "AI"
sys.modules[_SPEC.name] = leak
_SPEC.loader.exec_module(leak)


def _new_temp():
    parent = Path(os.environ.get("LEAK_SCAN_TEST_TMP") or tempfile.gettempdir())
    base = parent / ("mybots_leak_test_" + uuid.uuid4().hex)
    base.mkdir()
    return base


def _cleanup_temp(base):
    assert base.name.startswith("mybots_leak_test_")
    for current, dirs, names in os.walk(base, topdown=False, followlinks=False):
        for name in names:
            (Path(current) / name).unlink()
        for name in dirs:
            path = Path(current) / name
            assert not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()
            path.rmdir()
    base.rmdir()


# Preserve all repository conftest offline barriers, replacing only tmp_path's
# Windows 0700 directory creation for this test module. Standalone unittest works
# without pytest installed, too.
try:
    import pytest
except ImportError:
    pass
else:
    @pytest.fixture
    def tmp_path():
        base = _new_temp()
        try:
            yield base
        finally:
            _cleanup_temp(base)


class LeakScanTests(unittest.TestCase):
    def setUp(self):
        # Python 3.14 mkdtemp's Windows mode=0700 ACL is inaccessible to this
        # managed sandbox. Create an owned random temporary directory normally.
        self.base = _new_temp()
        self.addCleanup(_cleanup_temp, self.base)
        self.root = self.base / "release"
        self.root.mkdir()
        self.addCleanup(patch.stopall)
        patch.dict(os.environ).start()
        os.environ.pop("LEAK_SCAN_CONFIG", None)

    def write(self, text, name="sample.txt", encoding="utf-8"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding=encoding)
        return path

    def jsonfile(self, value, name="allow.json"):
        path = self.base / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = leak.main([str(self.root), *map(str, args)])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_every_generic_category_and_location(self):
        cases = {
            "email": "fake.owner@example.invalid",
            "private_ip": "10.10.12.34",
            "workspace_path": WS.replace("\\", "/") + "/example",
            "machine": "local-box",
            "token_sk": "s\x6b-" + "fakeONLY1234567890",
            "token_github": "gh\x70_" + "fAkE1234" * 5,
            "token_slack": "xoxb-" + "12345678-FAKE1234567890",
            "token_aws": "AKIA" + "FAKE0123456789AB",
            "token_hex": "0123456789abcdef" * 4,
            "token_base64": "QWJjREVGR2hpSktMTW5PUHFSc1RVdndYeVowMTIzNDU2Nzg5+/==",
        }
        for category, content in cases.items():
            with self.subTest(category=category):
                self.write("ordinary line\n" + content + "\n")
                code, out, _ = self.cli()
                self.assertEqual(code, 1)
                self.assertIn("sample.txt:2:" + category, out)
                self.assertNotIn(content, out)

    def test_ip_ranges_and_edges(self):
        for ip in ("10.10.0.0", "10.10.255.255", "10.0.0.0", "10.255.255.255", "100.64.0.1", "10.1.2.3"):
            with self.subTest(ip=ip):
                self.assertIn("private_ip", leak.line_categories(ip))
        for ip in ("192.0.2.1", "198.51.100.7", "192.169.0.1", "11.0.0.1", "10.10.999.1", "127.0.0.1", "8.8.8.8", "110.0.0.1"):
            with self.subTest(ip=ip):
                self.assertNotIn("private_ip", leak.line_categories(ip))

    def test_all_machine_names_and_case(self):
        for machine in ("local-box", "remote-box", "PCS", "shared-box", "MacBook", "LOCAL-BOX", "MacBook-Pro", "MyMacBook-Pro"):
            with self.subTest(machine=machine):
                self.assertIn("machine", leak.line_categories(machine))
        for text in ("local-box23", "Alocal-box", "PCS2"):
            self.assertNotIn("machine", leak.line_categories(text))

    def test_path_spellings_and_boundaries(self):
        for text in (WS + "\\data", WS, '"' + WS.replace("\\", "\\\\") + '\\\\data"', WS.lower(), WS + "\\"):
            self.assertIn("workspace_path", leak.line_categories(text))
        for text in (WS + "Models", "A" + WS, WS + "X", "G:/AI"):
            self.assertNotIn("workspace_path", leak.line_categories(text))

    def test_external_literal_prefix_config_and_no_secret_output(self):
        self.write("person.fake+lab42_suffix\n")
        self.assertEqual(self.cli()[0], 0)
        config = self.jsonfile({"account_prefixes": ["PERSON.FAKE+LAB42"]}, "private.json")
        code, out, err = self.cli("--config", config)
        self.assertEqual(code, 1)
        self.assertIn("sample.txt:1:account_prefix", out)
        self.assertNotIn("person.fake+lab42", out + err)

    def test_default_and_env_private_config(self):
        self.write("fake-owner-account")
        self.jsonfile({"account_prefixes": ["fake-owner"]}, "leak_scan.private.json")
        self.assertEqual(self.cli()[0], 1)
        custom = self.jsonfile({"account_prefixes": ["different-owner"]}, "custom.json")
        os.environ["LEAK_SCAN_CONFIG"] = str(custom)
        self.assertEqual(self.cli()[0], 0)

    def test_private_config_inside_release_is_rejected(self):
        config = self.write('{"account_prefixes":["fake-owner"]}', "private.json")
        self.assertEqual(self.cli("--config", config)[0], 2)

    def test_explicit_missing_and_bad_config_block(self):
        self.assertEqual(self.cli("--config", self.base / "missing.json")[0], 2)
        for value in ({}, {"account_prefixes": "bad"}, {"account_prefixes": [""]}, {"account_prefixes": [7]}):
            config = self.jsonfile(value)
            self.assertEqual(self.cli("--config", config)[0], 2)

    def test_allow_is_scoped_by_path_line_category(self):
        self.write("fake@example.invalid\nlocal-box\nfake@example.invalid\n", "docs/example.md")
        self.write("fake@example.invalid", "other.md")
        allow = self.jsonfile({"rules": [{"path": "docs/*.md", "line": 1, "category": "email", "reason": "synthetic"}]})
        report = leak.scan(self.root, allow=allow)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual(len(report.allowed), 1)
        self.assertEqual(len(report.findings), 3)

    def test_fully_allowed_returns_zero(self):
        self.write("fake@example.invalid")
        allow = self.jsonfile({"rules": [{"path": "sample.txt", "category": "email", "reason": "synthetic"}]})
        self.assertEqual(self.cli("--allow", allow)[0], 0)

    def test_bad_allow_fails_closed(self):
        valid = dict(path="sample.txt", category="email", reason="synthetic")
        values = [{}, {"rules": [dict(valid, category="*")]}, {"rules": [dict(valid, path="../*")]},
                  {"rules": [dict(valid, line=True)]}, {"rules": [dict(valid, reason="")]}, {"rules": [None]}]
        for value in values:
            self.assertEqual(self.cli("--allow", self.jsonfile(value))[0], 2)
        self.assertEqual(self.cli("--allow", self.base / "missing")[0], 2)

    def test_clean_and_empty_return_zero(self):
        self.assertEqual(self.cli()[0], 0)
        self.write("A portable application with neutral sample text.\n")
        self.assertEqual(self.cli()[0], 0)

    def test_hidden_nested_unknown_extension_is_scanned(self):
        self.write("fake@example.invalid", ".hidden/deep/.env")
        code, out, _ = self.cli()
        self.assertEqual(code, 1)
        self.assertIn(".hidden/deep/.env:1:email", out)

    def test_encodings_and_binary(self):
        for index, encoding in enumerate(("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32")):
            self.write("fake@example.invalid\n", f"encoded{index}.txt", encoding)
        (self.root / "image.bin").write_bytes(b"\x89PNG\x00\x01\x02\x03" * 32)
        report = leak.scan(self.root)
        self.assertEqual(len(report.findings), 5)
        self.assertEqual(report.binary, 1)

    def test_long_urlsafe_base64_and_multiple_rules_on_line(self):
        categories = leak.line_categories("AbCdEf_0123456789-" * 4 + " remote-box fake@example.invalid")
        self.assertTrue({"token_base64", "machine", "email"} <= categories)

    def test_duplicate_same_category_per_line_is_one_location(self):
        self.write("first@example.invalid second@example.invalid")
        self.assertEqual(len(leak.scan(self.root).findings), 1)

    def test_unreadable_file_blocks_without_echoing_exception(self):
        self.write("clean")
        original = Path.open
        def opened(path, *args, **kwargs):
            if path.name == "sample.txt":
                raise PermissionError("private-credential-must-not-be-printed")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", opened):
            code, out, err = self.cli()
        self.assertEqual(code, 2)
        self.assertNotIn("private-credential", out + err)

    def test_links_block_without_reading_target(self):
        self.write("clean", "pointer.txt")
        original = leak._linked
        with patch.object(leak, "_linked", lambda p: p.name == "pointer.txt" or original(p)):
            report = leak.scan(self.root)
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(report.files, 0)

    def test_missing_root_is_error(self):
        self.assertEqual(leak.scan(self.base / "missing").exit_code, 2)

    def test_linked_directory_and_walk_error_block(self):
        (self.root / "pointer").mkdir()
        original = leak._linked
        with patch.object(leak, "_linked", lambda p: p.name == "pointer" or original(p)):
            self.assertEqual(leak.scan(self.root).exit_code, 2)
        def failed_walk(root, **kwargs):
            kwargs["onerror"](PermissionError("must-not-echo"))
            return iter(())
        with patch.object(leak.os, "walk", failed_walk):
            code, out, err = self.cli()
        self.assertEqual(code, 2)
        self.assertNotIn("must-not-echo", out + err)

    def test_parallel_and_serial_have_identical_results(self):
        for index in range(24):
            self.write("fake@example.invalid\nremote-box\n", f"nested/{index}.txt")
        serial = leak.scan(self.root, workers=1)
        parallel = leak.scan(self.root, workers=8)
        self.assertEqual(serial, parallel)
        self.assertEqual(len(parallel.findings), 48)

    def test_invalid_worker_counts_fail_closed(self):
        for value in (0, 33, True):
            self.assertEqual(leak.scan(self.root, workers=value).exit_code, 2)


if __name__ == "__main__":
    unittest.main()
