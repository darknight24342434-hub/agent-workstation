"""W8 offline CLI and prompt coverage, including sequential artifact retention."""
import argparse
import hashlib
import json
import re
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import forge
import protected_compare


@pytest.fixture
def baseline(tmp_path):
    protected = tmp_path / "protected.txt"
    protected.write_bytes(b"unchanged")
    before = tmp_path / "tasks/task_20261015_045220_auditor/protected_before.json"
    protected_compare.write_baseline([protected], before)
    return before


def cli(monkeypatch, before, out, *extra):
    # Execute the actual __main__ entrypoint in process: no child or network I/O.
    monkeypatch.setattr(sys, "argv", ["protected_compare.py", "--before", str(before),
                                    "--out", str(out), *extra])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(Path(protected_compare.__file__)), run_name="__main__")
    return stopped.value.code


def test_assign_body_unique_names_and_sequential_artifacts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(forge, "memory_context", lambda bot_id: "offline memory")
    a = SimpleNamespace(task="offline task", from_routine=None)
    b = dict(id="auditor", name="Auditor", role="check", engine="codex", model="gpt-6-astra")
    workdir = tmp_path / "uploads"
    protected = tmp_path / "protected.txt"
    protected.write_bytes(b"stable")
    task_ids = ["task_20261015_045220_auditor", "task_20261015_052207_auditor"]
    outputs = []
    for task_id in task_ids:
        before = tmp_path / "tasks" / task_id / "protected_before.json"
        protected_compare.write_baseline([protected], before)
        prompt = forge.assign_body(a, b, workdir, [], before, tmp_path / "python.exe")["task"]
        match = re.search(r"--out-name (\S+)", prompt)
        assert match
        name = match.group(1)
        assert name == "protected_after_" + task_id + ".json"
        assert prompt.count(name) == 2  # command and required artifact line
        assert str(before) in prompt
        assert "protected_after.json" not in prompt
        assert cli(monkeypatch, before, workdir, "--out-name", name) == 0
        output = workdir / name
        assert json.loads(output.read_bytes())["baseline"] == str(before.absolute())
        outputs.append((output, hashlib.sha256(output.read_bytes()).hexdigest()))
    assert outputs[0][0] != outputs[1][0]
    assert {p.name for p in workdir.iterdir()} == {p.name for p, _ in outputs}
    assert all(hashlib.sha256(path.read_bytes()).hexdigest() == sha for path, sha in outputs)
    assert capsys.readouterr().out == "PROTECTED_DIFF: 0\n" * 2


@pytest.mark.parametrize("name", [None, "protected_after_task_20261015_045220_auditor.json", "report with spaces.json"])
def test_cli_custom_and_default_output(baseline, tmp_path, monkeypatch, capsys, name):
    out = tmp_path / "output"
    extra = [] if name is None else ["--out-name", name]
    assert cli(monkeypatch, baseline, out, *extra) == 0
    assert {p.name for p in out.iterdir()} == {name or "protected_after.json"}
    assert json.loads(next(out.iterdir()).read_bytes())["different_files"] == 0
    assert capsys.readouterr().out == "PROTECTED_DIFF: 0\n"


@pytest.mark.parametrize("name", ["../escape.json", r"..\escape.json", "nested/file.json",
                                  r"nested\file.json", "/absolute.json", r"C:\absolute.json",
                                  "C:stream.json", "report.txt", "report.json.txt", "", ".json"])
@pytest.mark.parametrize("existing_out", [False, True])
def test_cli_invalid_names_write_nothing(baseline, tmp_path, monkeypatch, capsys, name, existing_out):
    out = tmp_path / "output"
    if existing_out:
        out.mkdir()
        (out / "sentinel.txt").write_bytes(b"preserve")
    snapshot = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert cli(monkeypatch, baseline, out, "--out-name", name) == 2
    assert "output name must be a plain filename ending in .json" in capsys.readouterr().err
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == snapshot
    assert out.exists() == existing_out


@pytest.mark.parametrize("collision", ["baseline", "protected"])
def test_custom_output_collision_preserves_input(baseline, tmp_path, collision):
    target = baseline if collision == "baseline" else tmp_path / "protected.json"
    if collision == "protected":
        target.write_bytes(b"protected data")
        protected_compare.write_baseline([target], baseline)
    original = target.read_bytes()
    with pytest.raises(ValueError, match="PROTECTED_OUTPUT_COLLISION"):
        protected_compare.compare(baseline, target.parent, target.name)
    assert target.read_bytes() == original


def test_custom_output_retains_difference_exit_code(baseline, tmp_path, monkeypatch, capsys):
    (tmp_path / "protected.txt").write_bytes(b"changed")
    out = tmp_path / "output"
    assert cli(monkeypatch, baseline, out, "--out-name", "changed.json") == 1
    assert json.loads((out / "changed.json").read_bytes())["different_files"] == 1
    assert capsys.readouterr().out == "PROTECTED_DIFF: 1\n"


def test_direct_compare_rejects_path_before_baseline_read(tmp_path):
    with pytest.raises(argparse.ArgumentTypeError, match="plain filename"):
        protected_compare.compare(tmp_path / "missing.json", tmp_path / "output", "../escape.json")
    assert list(tmp_path.iterdir()) == []
