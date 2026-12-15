"""W10 offline regressions: local rejection, quiet idle scans, no backfill."""
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

import forge
import fusion_client
import routine_runner as runner


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value).encode("utf-8")
    path.write_bytes(raw)
    assert path.read_bytes() == raw


def fingerprint(path):
    if not path.exists():
        return None
    return path.read_bytes(), path.stat().st_mtime_ns


def tree(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def fake_subprocess(monkeypatch, tmp_path):
    calls = []
    response = NS(returncode=0, stdout="FORGE_ASSIGN_JSON: " + json.dumps(
        {"job_id": "job_20261015_083200", "task_id": "task_20261015_083200_writer"}), stderr="")
    monkeypatch.setattr(runner.toolpath, "resolve", lambda name: tmp_path / "registered-python.exe")

    def run(args, **kwargs):
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert Path(kwargs["cwd"]) == tmp_path
        calls.append(args)
        return response

    monkeypatch.setattr(runner.subprocess, "run", run)
    return response, calls


@pytest.mark.parametrize("stdout,stderr", [
    ("ENGINE_UNSUPPORTED_ON_8791:agy", ""),
    ("ENGINE_UNSUPPORTED_ON_8791:agy\n" + "x" * 700, "y" * 700 + "stderr-tail\n"),
])
def test_rejected_run_keeps_reason_without_reconciliation_or_retry(
        temporary_routine, fixed_now, fake_subprocess, capsys, stdout, stderr):
    bots, path = temporary_routine
    response, calls = fake_subprocess
    response.returncode, response.stdout, response.stderr = 3, stdout, stderr
    assert runner.scan(bots=bots, now=fixed_now) == dict(checked=1, fired=0, errors=1)
    record = runner.read_json(path)
    row = record["runs"][-1]
    assert row["status"] == "failed" and row["job_id"] is None
    assert row["needs_reconciliation"] is False
    assert row["error"] == stdout + "\n" + stderr[-500:]
    assert "ENGINE_UNSUPPORTED_ON_8791:agy" in row["error"]
    assert record["last_slot"] == "20261015T0832"
    assert "ASSIGN_REJECTED" in capsys.readouterr().out
    assert "ASSIGN_NEEDS_RECONCILIATION" not in (bots / "_runner.log").read_text(encoding="utf-8")
    assert runner.scan(bots=bots, now=fixed_now)["fired"] == 0
    assert runner.scan(bots=bots, now=fixed_now + timedelta(minutes=5))["fired"] == 0
    assert len(calls) == len(runner.read_json(path)["runs"]) == 1


@pytest.mark.parametrize("case", ["exit2", "timeout", "missing_receipt", "malformed_receipt"])
def test_unknown_outcome_still_needs_reconciliation(
        temporary_routine, fixed_now, fake_subprocess, monkeypatch, case):
    bots, path = temporary_routine
    response, calls = fake_subprocess
    if case == "exit2":
        response.returncode, response.stdout = 2, "ENGINE_UNSUPPORTED_ON_8791:agy"
    elif case == "timeout":
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired("fake-assign", 6600)
        monkeypatch.setattr(runner.subprocess, "run", timeout)
    else:
        response.stdout = "missing" if case == "missing_receipt" else "FORGE_ASSIGN_JSON: invalid"
    assert runner.scan(bots=bots, now=fixed_now)["errors"] == 1
    row = runner.read_json(path)["runs"][-1]
    assert row["status"] == "failed" and row["job_id"] is None
    assert row["needs_reconciliation"] is True
    assert "ASSIGN_NEEDS_RECONCILIATION" in (bots / "_runner.log").read_text(encoding="utf-8")
    assert runner.scan(bots=bots, now=fixed_now)["fired"] == 0


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("count", [0, 1, 3])
def test_three_idle_scans_preserve_bytes_mtime_and_absence(tmp_path, fixed_now, capsys, existing, count):
    bots = tmp_path / "bots"
    bots.mkdir()
    for i in range(count):
        write(bots / f"writer/routines/r{i}/automation.json", {"enabled": False})
    state, log = bots / "_runner_state.json", bots / "_runner.log"
    if existing:
        write(state, {"last_scan_at": (fixed_now - timedelta(days=1)).isoformat()})
        log.write_bytes(b"existing-log\n")
        for p in (state, log):
            os.utime(p, ns=(1_000_000_000, 1_000_000_000))
    before = fingerprint(state), fingerprint(log)
    for i in range(3):
        assert runner.scan(bots=bots, now=fixed_now + timedelta(minutes=5*i)) == dict(
            checked=count, fired=0, errors=0)
        assert (fingerprint(state), fingerprint(log)) == before
    assert capsys.readouterr().out.count("SCAN ") == 3


@pytest.mark.parametrize("existing", [False, True])
def test_enabled_not_due_advances_state_without_log(temporary_routine, fixed_now, existing):
    bots, path = temporary_routine
    record = runner.read_json(path)
    record["schedule"] = "0 12 * * *"
    write(path, record)
    state, log = bots / "_runner_state.json", bots / "_runner.log"
    if existing:
        write(state, {"last_scan_at": (fixed_now - timedelta(minutes=5)).isoformat()})
        log.write_bytes(b"existing-log\n")
        os.utime(state, ns=(1_000_000_000, 1_000_000_000))
    previous_state, previous_log = fingerprint(state), fingerprint(log)
    assert runner.scan(bots=bots, now=fixed_now) == dict(checked=1, fired=0, errors=0)
    assert fingerprint(state) != previous_state
    assert runner.read_json(state)["last_scan_at"] == fixed_now.astimezone(runner.UTC).isoformat()
    assert fingerprint(log) == previous_log
    assert runner.read_json(path)["runs"] == []


def test_due_scan_logs_submission_and_persists_receipt(temporary_routine, fixed_now, fake_subprocess):
    bots, path = temporary_routine
    log = bots / "_runner.log"
    log.write_bytes(b"existing-log\n")
    assert runner.scan(bots=bots, now=fixed_now) == dict(checked=1, fired=1, errors=0)
    assert log.read_bytes().startswith(b"existing-log\nSUBMITTED writer/w7/20261015T0832\n")
    assert b"SCAN " not in log.read_bytes()
    row = runner.read_json(path)["runs"][-1]
    assert row["status"] == "submitted" and row["job_id"] == "job_20261015_083200"
    assert row["run_id"] == "writer/w7/20261015T0832"
    assert len(fake_subprocess[1]) == 1


@pytest.mark.parametrize("event", ["trigger", "lock", "bad_json"])
def test_skips_and_errors_still_log(temporary_routine, fixed_now, event):
    import time
    bots, path = temporary_routine
    expected = "ERROR" if event == "bad_json" else "skipped_" + event
    if event == "bad_json":
        path.write_bytes(b"invalid")
    elif event == "trigger":
        write(path, runner.read_json(path) | {"trigger": {"type": "message"}})
    else:
        write(path.parents[1] / ".lock", {"pid": 99999, "time": time.time()})
    result = runner.scan(bots=bots, now=fixed_now)
    assert result["fired"] == 0 and result["errors"] == (event == "bad_json")
    assert expected in (bots / "_runner.log").read_text(encoding="utf-8")
    assert (bots / "_runner_state.json").exists()


def test_stale_state_uses_current_minute_without_backfill(temporary_routine, fixed_now, fake_subprocess):
    bots, path = temporary_routine
    write(bots / "_runner_state.json", {"last_scan_at": (fixed_now - timedelta(hours=1)).isoformat()})
    assert runner.scan(bots=bots, now=fixed_now + timedelta(minutes=1))["fired"] == 0
    assert not fake_subprocess[1] and runner.read_json(path)["runs"] == []
    # An expired state still permits a slot due in the current minute.
    write(bots / "_runner_state.json", {"last_scan_at": (fixed_now - timedelta(hours=1)).isoformat()})
    assert runner.scan(bots=bots, now=fixed_now)["fired"] == 1
    assert runner.read_json(path)["last_slot"] == "20261015T0832"


@pytest.mark.parametrize("case,reason", [
    ("engine", "ENGINE_UNSUPPORTED_ON_8791:hermes"), ("box", "BOX_UNSUPPORTED"),
    ("tool", "TOOL_UNAVAILABLE"), ("model", "MODEL_UNSUPPORTED"),
    ("routine", "BAD_ROUTINE_ID"), ("empty", "EMPTY_TASK"),
    ("limit", "BAD_LIMIT"), ("attachment", "ATTACH_NOT_FILE"),
    ("workdir", "WORKDIR_MISSING"), ("local_routine", "LOCAL_ROUTINE_FORBIDDEN"),
    ("missing_bot", "NO_SUCH_BOT"),
])
def test_assign_cli_rejects_before_files_or_fusion(temp_bot, tmp_path, monkeypatch, capsys, case, reason):
    profile = temp_bot / "profile.json"
    data = runner.read_json(profile)
    argv = ["forge.py", "assign", "w7bot", "--task", "offline"]
    if case == "engine":  # 2026-10-19: agy is dispatchable now; an unknown engine still fails closed
        data["engine"] = "hermes"
    elif case == "box":
        data["box"] = "PCS"
    elif case == "model":
        data["model"] = "invalid"
    elif case == "routine":
        argv += ["--from-routine", "../escape"]
    elif case == "empty":
        argv[-1] = " "
    elif case == "limit":
        argv += ["--step-limit", "0"]
    elif case == "attachment":
        argv += ["--attach", str(tmp_path / "missing.txt")]
    elif case == "workdir":
        (temp_bot / "uploads").rename(temp_bot / "uploads_saved")
    elif case == "local_routine":
        argv += ["--local", "--from-routine", "daily"]
    elif case == "missing_bot":
        argv[2] = "missing"
    write(profile, data)
    calls = []
    monkeypatch.setattr(fusion_client, "BASE", "http://example.invalid:8791")

    def endpoint(*args, **kwargs):
        calls.append(1)
        pytest.fail("unexpected fusion_client call")

    for name in ("health", "validate", "submit", "session_token", "_open"):
        monkeypatch.setattr(fusion_client, name, endpoint)

    def resolve(name):
        if case == "tool":
            raise forge.toolpath.ToolNotFound("synthetic missing tool")
        return tmp_path / (name + ".exe")

    monkeypatch.setattr(forge.toolpath, "resolve", resolve)
    monkeypatch.setattr(sys, "argv", argv)
    before = tree(tmp_path)
    tasks_existed = forge.TASKS.exists()
    capsys.readouterr()
    with pytest.raises(SystemExit) as caught:
        forge.main()
    assert caught.value.code == 3
    first = capsys.readouterr().out.splitlines()[0]
    assert first == reason if case == "engine" else first.startswith(reason)
    assert calls == []
    assert tree(tmp_path) == before
    assert forge.TASKS.exists() == tasks_existed
    assert not list(forge.TASKS.glob("*"))
