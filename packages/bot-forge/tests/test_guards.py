"""W7 executable guards for historical incidents; all mutations use tmp_path."""
import ast
import configparser
import json
import os
from pathlib import Path
import shlex
import subprocess
from types import SimpleNamespace as NS

import pytest
import forge
import fusion_client
import routine_runner as runner
import statestore
import toolpath

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("path", [
    ROOT / "forge.py", ROOT / "routine_runner.py", ROOT / "fusion_client.py",
    ROOT / "talkbox/talk.py",
])
def test_subprocess_calls_always_supply_stdin(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules = {"subprocess"}
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(n.asname or n.name for n in node.names if n.name == "subprocess")
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            aliases.update({n.asname or n.name: n.name for n in node.names})
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        direct = isinstance(f, ast.Name) and aliases.get(f.id) in {"run", "Popen"}
        attribute = (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                     and f.value.id in modules and f.attr in {"run", "Popen"})
        if direct or attribute:
            calls.append(node)
            assert any(k.arg == "stdin" for k in node.keywords), (path.name, node.lineno)
    if path.name != "fusion_client.py":
        assert calls, "guard must inspect real call sites"


@pytest.mark.parametrize("nested", [False, True])
def test_claude_resolves_highest_semantic_version(tmp_path, monkeypatch, nested):
    versions = []
    for version in ["2.9.9", "2.10.1"]:
        directory = tmp_path / version
        if nested:
            directory /= "abc123"
        directory.mkdir(parents=True)
        exe = directory / "claude.exe"
        exe.write_bytes(b"stub")
        versions.append(exe)
    os.utime(versions[0], (2000000000, 2000000000))
    os.utime(versions[1], (1000000000, 1000000000))
    registry = tmp_path / "tools.json"
    registry.write_bytes(json.dumps({"tools": {"claude": {
        "search": [str(tmp_path / ("*/*/claude.exe" if nested else "*/claude.exe"))],
        "pick": "version"}}}).encode("utf-8"))
    monkeypatch.setattr(toolpath, "TOOLPATHS", registry)
    assert toolpath.resolve("claude") == versions[1]


@pytest.mark.parametrize("sender,history,expected_close", [
    ("writer", True, False), ("auditor", False, False), ("auditor", True, True),
])
def test_close_only_for_closer_after_first_reply(w7_dialogue, fake_engine, monkeypatch,
                                                 sender, history, expected_close):
    talk, directory = w7_dialogue
    def send(who):
        assert talk.cmd_send(NS(thread="w7", sender=who, text="evidence", file=None,
                                as_observer=False)) == 0
    if sender == "writer":
        send("writer")
        send("auditor")
    else:
        send("writer")
        if history:
            send("auditor")
            send("writer")
    fake_engine.text = "stub evidence\n[CLOSE]"
    monkeypatch.setitem(talk.ENGINES, "codex", fake_engine)
    original_guard = talk.guard
    guard_calls = []
    def guard(*args, **kwargs):
        guard_calls.append(1)
        if len(guard_calls) > 2:
            return False, "test turn complete"
        return original_guard(*args, **kwargs)
    monkeypatch.setattr(talk, "guard", guard)
    monkeypatch.setattr(talk.time, "sleep", lambda seconds: None)
    assert talk.cmd_run(NS(thread="w7", sender=sender, engine="codex",
                           model="gpt-6-astra", wait=1)) == 0
    assert len(fake_engine.calls) == 1
    body = talk.messages("w7")[-1]["_body"]
    assert "stub evidence" in body
    assert talk.messages("w7")[-1]["from"] == sender
    assert ("[CLOSE]" in body) is expected_close
    assert (directory / "_CLOSED").exists() is expected_close


def test_claude_read_tools_and_all_read_dirs(w7_dialogue, tmp_path, monkeypatch):
    talk, _ = w7_dialogue
    captured = {}
    def fake_run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return NS(returncode=0, stdout=b"stub evidence", stderr=b"")
    monkeypatch.setattr(talk.toolpath, "resolve", lambda name: tmp_path / "claude.exe")
    monkeypatch.setattr(talk.subprocess, "run", fake_run)
    dirs = [tmp_path / "first", tmp_path / "folder with spaces"]
    assert talk.run_claude("inspect", "haiku", tmp_path, dirs) == "stub evidence"
    command = captured["command"]
    start = command.index("--allowedTools")
    assert command[start:start + 4] == ["--allowedTools", "Read", "Grep", "Glob"]
    assert [command[i + 1] for i, x in enumerate(command) if x == "--add-dir"] == list(map(str, dirs))
    assert captured["stdin"] == subprocess.DEVNULL


def test_pytest_real_submit_is_explicitly_rejected(monkeypatch):
    calls = []
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "w7-guard")
    monkeypatch.delenv("FAKE_BASE", raising=False)
    monkeypatch.setattr(fusion_client, "_open", lambda *a, **k: calls.append(a))
    with pytest.raises(fusion_client.FusionError, match="TEST_REAL_SUBMIT_FORBIDDEN"):
        fusion_client.submit({"task": "must never submit"})
    assert calls == []


def test_test_sources_do_not_embed_real_submit_endpoint():
    blocked = "127.0.0.1" + ":" + str(8791)
    # tests/fixtures holds frozen copies of earlier runtime modules (regression baselines), not test code
    paths = [p for p in (ROOT / "tests").rglob("*.py") if "fixtures" not in p.relative_to(ROOT / "tests").parts]
    assert paths
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert blocked not in node.value, (path, node.lineno)


@pytest.mark.parametrize("name", ["forge.py", "routine_runner.py"])
def test_runtime_sources_contain_no_recursive_delete(name):
    source = (ROOT / name).read_text(encoding="utf-8").lower()
    for forbidden in ["rm -rf", "remove-item -recurse", "shutil.rmtree"]:
        assert forbidden not in source


def test_pytest_configuration_never_shows_locals(pytestconfig):
    assert not pytestconfig.getoption("showlocals")
    flags = list(pytestconfig.getini("addopts")) + shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))
    for name in ["pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg"]:
        path = ROOT / name
        if path.exists():
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(path, encoding="utf-8")
            for section in parser.sections():
                flags += shlex.split(parser.get(section, "addopts", fallback=""))
    path = ROOT / "pyproject.toml"
    if path.exists():
        import tomllib
        opts = tomllib.loads(path.read_text(encoding="utf-8")).get("tool", {}).get("pytest", {}).get("ini_options", {}).get("addopts", [])
        flags += shlex.split(opts) if isinstance(opts, str) else opts
    launcher = (ROOT / "run_tests.ps1").read_text(encoding="utf-8")
    flags += shlex.split(launcher)
    assert not any(x == "-l" or x.startswith("--showlocals") for x in flags)
    assert "--tb=short" in launcher
    assert "--basetemp artifacts" in launcher
    assert "Resolve-ToolPath -Name python" in launcher


@pytest.mark.parametrize("stdout,stderr", [
    ("ENGINE_UNSUPPORTED_ON_8791", ""), ("X" * 700 + "stdout-tail", "Y" * 700 + "stderr-tail"),
])
def test_runner_failure_preserves_both_output_tails(temporary_routine, fixed_now, monkeypatch,
                                                   stdout, stderr):
    bots, path = temporary_routine
    monkeypatch.setattr(runner.toolpath, "resolve", lambda name: bots.parent / "python.exe")
    monkeypatch.setattr(runner.subprocess, "run",
                        lambda *a, **k: NS(returncode=2, stdout=stdout, stderr=stderr))
    assert runner.scan(bots=bots, now=fixed_now)["errors"] == 1
    row = runner.read_json(path)["runs"][-1]
    assert row["status"] == "failed" and row["needs_reconciliation"] is True
    assert row["job_id"] is None
    assert row["error"] == "ASSIGN_FAILED: " + stdout[-500:] + "\n" + stderr[-500:]
    if not stderr:
        assert "ENGINE_UNSUPPORTED_ON_8791" in row["error"]


def test_interrupt_after_submit_before_receipt_write_does_not_resubmit(
        temporary_routine, fixed_now, fake_fusion, monkeypatch):
    bots, path = temporary_routine
    monkeypatch.setattr(runner, "submit", lambda *a, **k: fake_fusion.submit({"task": "stub"}))
    real_write = runner.write_json
    def interrupted_write(target, record):
        if target == path and any(row["status"] == "submitted" for row in record.get("runs", [])):
            raise KeyboardInterrupt("injected after accepted submit before receipt persistence")
        real_write(target, record)
    monkeypatch.setattr(runner, "write_json", interrupted_write)
    with pytest.raises(KeyboardInterrupt):
        runner.scan(bots=bots, now=fixed_now)
    assert len(fake_fusion.calls) == 1
    persisted = runner.read_json(path)
    assert persisted["last_slot"] == fixed_now.strftime("%Y%m%dT%H%M")
    assert len(persisted["runs"]) == 1
    assert persisted["runs"][0]["status"] == "unknown"
    assert persisted["runs"][0]["job_id"] is None
    monkeypatch.setattr(runner, "write_json", real_write)
    assert runner.scan(bots=bots, now=fixed_now)["fired"] == 0
    assert len(fake_fusion.calls) == 1


def test_state_operation_op_key_replay_is_deduplicated(temp_bot, fixed_now, monkeypatch):
    monkeypatch.setattr(statestore.time, "time", lambda: fixed_now.timestamp())
    assert forge.remember("w7bot", "offline fact")
    path = temp_bot / "memory/log.md"
    before = path.read_bytes()
    assert not forge.remember("w7bot", "offline fact")
    rows = statestore.records(forge.CEO_LOG)
    assert rows[-2]["op_key"] == rows[-1]["op_key"]
    assert rows[-1]["result"] == "DUP_OP"
    assert path.read_bytes() == before


def test_default_report_root_uses_records():
    tree = ast.parse((ROOT / "forge.py").read_text(encoding="utf-8"))
    assignments = [n for n in tree.body if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "LIVE_ROOT" for t in n.targets)]
    assert len(assignments) == 1
    value = assignments[0].value
    assert isinstance(value, ast.Call)
    assert "BOTFORGE_REPORTS_DIR" in ast.unparse(value)
