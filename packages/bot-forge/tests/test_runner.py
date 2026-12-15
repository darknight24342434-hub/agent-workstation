from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cronlite
import forge
import routine_runner as runner
import runner_config
import stateops

REAL_SUBMIT = runner.submit
NOW = datetime(2026, 10, 15, 8, 32, tzinfo=cronlite.get_zone("Asia/Taipei"))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    bots = tmp_path / "bots"
    bots.mkdir()
    calls = []
    def fake(bot, prompt, routine, *, root):
        calls.append((bot, prompt, routine))
        return dict(job_id="job_fake_%d" % len(calls))
    monkeypatch.setattr(runner, "submit", fake)
    return bots, calls


def routine(env, bot="writer", rid="audit", **params):
    data = dict(id=rid, prompt="Inspect", schedule="32 8 * * 1-5",
                enabled=True, runs=[], last_slot=None)
    data.update(params)
    return write(env[0] / bot / "routines" / rid / "automation.json", data)


def scan(env, when=NOW, **kw):
    return runner.scan(bots=env[0], now=when, **kw)


def test_due_not_due_disabled_and_three_bots(env):
    a = routine(env)
    routine(env, bot="auditor")
    routine(env, bot="scout")
    routine(env, rid="disabled", enabled=False)
    routine(env, rid="later", schedule="33 8 * * *")
    assert scan(env)["fired"] == 3
    assert len(env[1]) == 3
    data = read(a)
    assert data["last_slot"] == "20261015T0832"
    assert data["runs"][-1]["run_id"] == "writer/audit/20261015T0832"
    assert data["runs"][-1]["job_id"].startswith("job_fake_")


def test_same_slot_and_backwards_clock_never_repeat(env):
    routine(env)
    assert scan(env)["fired"] == 1
    assert scan(env)["fired"] == 0
    assert scan(env, NOW - timedelta(days=1))["fired"] == 0


def test_half_open_scan_window(env):
    routine(env)
    write(env[0] / "_runner_state.json", {"last_scan_at": (NOW - timedelta(minutes=5)).isoformat()})
    assert scan(env)["fired"] == 0
    assert scan(env, NOW + timedelta(minutes=5))["fired"] == 1


def test_restart_does_not_backfill_and_explicit_catchup(env):
    routine(env)
    write(env[0] / "_runner_state.json", {"last_scan_at": (NOW - timedelta(hours=1)).isoformat()})
    assert scan(env, NOW + timedelta(minutes=10))["fired"] == 0
    assert scan(env, NOW + timedelta(minutes=10), catch_up=15)["fired"] == 1


def test_first_scan_only_current_minute(env):
    routine(env)
    assert scan(env, NOW + timedelta(minutes=1))["fired"] == 0


def test_minimum_five_minutes(env):
    path = routine(env, schedule="* * * * *")
    assert scan(env)["fired"] == 1
    assert scan(env, NOW + timedelta(minutes=4))["fired"] == 0
    assert scan(env, NOW + timedelta(minutes=5))["fired"] == 1
    assert len(read(path)["runs"]) == 2


def test_lock_skips_and_expired_lock_reclaimed(env):
    path = routine(env)
    lock = write(path.parents[1] / ".lock", dict(pid=99999, time=time.time()))
    assert scan(env)["fired"] == 0
    assert read(path)["runs"][-1]["status"] == "skipped_lock"
    assert lock.exists()
    write(lock, dict(pid=99999, time=time.time() - 7201))
    assert scan(env)["fired"] == 1
    assert not lock.exists()


def test_run_history_limit(env):
    path = routine(env, runs=[dict(at=str(i), status="skipped_lock") for i in range(25)])
    assert scan(env)["fired"] == 1
    assert len(read(path)["runs"]) == 20
    assert read(path)["runs"][0]["at"] == "6"


def test_cap_50_and_warning(env, capsys):
    for i in range(51):
        routine(env, rid="r%02d" % i)
    result = scan(env)
    assert result["checked"] == result["fired"] == 50
    assert "routine limit=50 found=51" in capsys.readouterr().out


def test_unanswered_counts_finished_only_no_pause_phase1(env, capsys):
    result = env[0].parent / "result.md"
    result.write_text("Done", encoding="utf-8")
    history = [dict(status="submitted", job_id="job_%d" % i, result_path=str(result), read_at=None)
               for i in range(5)]
    history.append(dict(status="submitted", job_id="pending", result_path=str(result.with_name("missing.md"))))
    path = routine(env, runs=history)
    assert scan(env)["fired"] == 1
    record = read(path)
    assert record["enabled"] is True and record["unanswered_streak"] == 5
    assert "pause=false" in capsys.readouterr().out
    record["runs"][4]["read_at"] = NOW.isoformat()
    assert runner.unanswered(record, env[0].parent) == 0


def test_read_at_job_ref_resets_streak(env):
    result = env[0].parent / "result.md"
    result.write_text("Done", encoding="utf-8")
    tid = "task_20261015_083200_writer"
    write(env[0].parent / "tasks" / tid / "job_ref.json", dict(read_at=NOW.isoformat()))
    rec = dict(runs=[dict(status="submitted", result_path=str(result)),
                    dict(status="submitted", result_path=str(result), task_id=tid)])
    assert runner.unanswered(rec, env[0].parent) == 0


def test_trigger_skipped(env):
    path = routine(env, trigger={"type": "message"})
    assert scan(env)["fired"] == 0
    assert read(path)["runs"][-1]["status"] == "skipped_trigger"


def test_invalid_cron_isolated_from_other_bots(env):
    routine(env, schedule="0 0 L * *")
    routine(env, bot="scout")
    result = scan(env)
    assert result["fired"] == 1 and result["errors"] == 1


def test_dry_run_is_read_only(env):
    routine(env)
    before = {str(p): p.read_bytes() for p in env[0].rglob("*") if p.is_file()}
    assert scan(env, dry_run=True)["fired"] == 1
    after = {str(p): p.read_bytes() for p in env[0].rglob("*") if p.is_file()}
    assert after == before and not env[1]


def test_submit_failure_claim_not_retried(env, monkeypatch):
    path = routine(env)
    def failure(*args, **kw):
        raise TimeoutError("unknown external acceptance")
    monkeypatch.setattr(runner, "submit", failure)
    outcome = scan(env)
    assert outcome["fired"] == 0 and outcome["errors"] == 1
    record = read(path)
    assert record["runs"][-1]["status"] == "failed"
    assert record["runs"][-1]["needs_reconciliation"]
    assert scan(env)["fired"] == 0


def test_crash_after_claim_does_not_resubmit(env, monkeypatch):
    path = routine(env)
    def crash(*args, **kw):
        raise KeyboardInterrupt()
    monkeypatch.setattr(runner, "submit", crash)
    with pytest.raises(KeyboardInterrupt):
        scan(env)
    assert read(path)["runs"][-1]["status"] == "unknown"
    assert scan(env)["fired"] == 0


def test_epoch_seconds_buckets(env):
    routine(env, schedule="@every 90s")
    assert scan(env)["fired"] == 0
    assert scan(env, NOW + timedelta(minutes=2))["fired"] == 1
    assert scan(env, NOW + timedelta(minutes=7))["fired"] == 1


def test_cron_tz_id_uses_runner_timezone(env):
    path = routine(env, schedule="CRON_TZ=UTC 32 0 * * *")
    assert scan(env)["fired"] == 1
    assert read(path)["last_slot"] == "20261015T0832"


def test_configurable_scan_interval(env):
    routine(env)
    write(env[0] / "_runner_config.json", dict(scan_interval_minutes=10))
    write(env[0] / "_runner_state.json", {"last_scan_at": NOW.isoformat()})
    assert scan(env, NOW + timedelta(minutes=9))["fired"] == 1


def test_creation_uses_configured_hours_timezone(env, monkeypatch):
    monkeypatch.setattr(forge, "BOTS", env[0])
    monkeypatch.setattr(forge, "CEO_LOG", env[0].parent / "ceo_log.jsonl")
    forge.cmd_create(SimpleNamespace(id="writer", name="Writer", role="Inspect", engine="codex", model=None))
    write(env[0] / "_runner_config.json", dict(workday_start="10:00", workday_end="16:00", timezone="UTC"))
    params = dict(object_id="created", name="Created", prompt="Inspect")
    forge.operation("writer", "routine", "create", params,
                    lambda tx: stateops.routine(forge, tx, "writer", {}, "create", params))
    data = read(env[0] / "writer" / "routines" / "created" / "automation.json")
    assert data["schedule"].split()[1] == "10-16"
    assert data["timezone"] == "UTC" and data["enabled"] is False
    assert stateops.cron(None, 32).split()[1] == "9-18"


def test_subprocess_contract_uses_toolpath_and_devnull(env, monkeypatch):
    captured = {}
    monkeypatch.setattr(runner.toolpath, "resolve", lambda name: Path("registered-python.exe"))
    def fake(args, **kwargs):
        captured.update(args=args, **kwargs)
        return SimpleNamespace(returncode=0, stdout="FORGE_ASSIGN_JSON: " + json.dumps(
            dict(job_id="job_fake", task_id="task_fake")), stderr="")
    monkeypatch.setattr(runner.subprocess, "run", fake)
    result = REAL_SUBMIT("writer", "Inspect", "audit", root=env[0].parent)
    assert result["job_id"] == "job_fake"
    assert captured["stdin"] == runner.subprocess.DEVNULL
    assert captured["args"][-2:] == ["--from-routine", "audit"]
    assert captured["args"][0] == "registered-python.exe"


def test_cli_receipt_with_fake_fusion(env, monkeypatch, capsys):
    monkeypatch.setattr(forge, "BOTS", env[0])
    monkeypatch.setattr(forge, "TASKS", env[0].parent / "tasks")
    monkeypatch.setattr(forge, "CEO_LOG", env[0].parent / "ceo_log.jsonl")
    monkeypatch.setattr(forge.toolpath, "resolve", lambda name: Path("registered-" + name + ".exe"))
    monkeypatch.setattr(forge.fusion_client, "health", lambda: {"ok": True})
    monkeypatch.setattr(forge.fusion_client, "validate", lambda body: {"ok": True})
    result_path = str(env[0].parent / "job_fake.result.md")
    monkeypatch.setattr(forge.fusion_client, "submit", lambda body:
                        {"job_id": "job_20261015_120000", "result_path": result_path})
    forge.cmd_create(SimpleNamespace(id="writer", name="Writer", role="Inspect", engine="codex", model=None))
    monkeypatch.setattr(sys, "argv", ["forge.py", "assign", "writer", "--task", "Inspect", "--from-routine", "audit"])
    assert forge.main() == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("FORGE_ASSIGN_JSON: "))
    receipt = json.loads(line.removeprefix("FORGE_ASSIGN_JSON: "))
    assert receipt["job_id"] == "job_20261015_120000" and receipt["from_routine"] == "audit"
    assert receipt["result_path"] == result_path and receipt["state"] == "accepted"
    assert not Path(receipt["result_path"]).exists()


@pytest.mark.parametrize("config", [
    {"scan_interval_minutes": 0}, {"scan_interval_minutes": True},
    {"workday_start": "25:00"}, {"workday_start": "19:00", "workday_end": "18:00"},
])
def test_config_invalid(env, config):
    write(env[0] / "_runner_config.json", config)
    with pytest.raises(ValueError, match="RUNNER_CONFIG"):
        scan(env)


def test_bad_history_isolated(env):
    routine(env, runs=[None])
    routine(env, bot="scout")
    result = scan(env)
    assert result["errors"] == 1 and result["fired"] == 1


def test_second_scanner_during_submit_cannot_duplicate(env, monkeypatch):
    routine(env)
    calls = []
    def nested(*args, **kwargs):
        calls.append(1)
        assert scan(env)["fired"] == 0
        return {"job_id": "job_single"}
    monkeypatch.setattr(runner, "submit", nested)
    assert scan(env)["fired"] == 1
    assert len(calls) == 1


def test_non_hour_workday_bounds(env):
    config = dict(runner_config.DEFAULTS, workday_start="09:30", workday_end="18:15")
    assert runner_config.default_hours(config, 20) == "10-17"
    assert runner_config.default_hours(config, 45) == "9-17"
    assert runner_config.default_hours(config, 10) == "10-18"
