# -*- coding: utf-8 -*-
"""WU8a-fix2 offline tests: gate_busy judging order (qc_status, then status, then final states), broken run
folder error records, and the long-block warning. Same fake 8791 as test_wu8a_teamrun."""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import statestore
import teamrun
from test_wu8a_teamrun import Env, env, item, start_team, team_plan  # noqa: F401

FIN = "2026-08-03T01:39:55Z"


def put(env, name, **fields):
    value = {"job_id": name}
    value.update(fields)
    (env.jobs_dir / (name + ".progress.json")).write_bytes(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    return name


def busy(env):
    return teamrun.gate_busy()


# ------------------------------------------------------------------ 1. judging order
def test_real_aug_finished_complete_with_stale_pid_is_not_busy(env):
    put(env, "job_20260803_013955", status="完成", finished_at=FIN, pid=45308)
    assert busy(env) is None


def test_real_aug_finished_stopped_with_stale_pid_is_not_busy(env):
    put(env, "job_20260803_014406", status="停止", finished_at=FIN, pid=43872)
    assert busy(env) is None


def test_complete_with_qc_checking_is_busy_even_without_pid(env):
    put(env, "job_20261015_000001", status="完成", qc_status="驗收中", finished_at=FIN, pid=None)
    assert busy(env) == "job_20261015_000001"


def test_complete_with_qc_checking_is_busy_pid_irrelevant(env):
    put(env, "job_20261015_000002", status="完成", qc_status="驗收中", finished_at=FIN, pid=12345)
    assert busy(env) == "job_20261015_000002"


def test_complete_with_both_checks_failed_is_not_busy(env):
    put(env, "job_20261015_000003", status="完成", qc_status="兩驗不過", finished_at=FIN, pid=777)
    assert busy(env) is None


def test_qc_redo_is_busy(env):
    put(env, "job_20261015_000004", status="完成", qc_status="FAIL 重做中", finished_at=FIN, pid=None)
    assert busy(env) == "job_20261015_000004"


def test_running_with_live_pid_is_busy(env, monkeypatch):
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: True)
    put(env, "job_20261015_000005", status="進行中", finished_at=None, pid=4321)
    assert busy(env) == "job_20261015_000005"


def test_running_with_dead_pid_is_orphan_still_busy_and_flagged(env, monkeypatch):
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: False)
    put(env, "job_20261015_000006", status="進行中", finished_at=None, pid=4321)
    found = teamrun.gate_check()
    assert found == ("job_20261015_000006", True)
    assert busy(env) == "job_20261015_000006"


def test_running_with_live_pid_is_not_flagged_orphan(env, monkeypatch):
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: True)
    put(env, "job_20261015_000007", status="進行中", finished_at=None, pid=4321)
    assert teamrun.gate_check() == ("job_20261015_000007", False)


def test_running_with_finished_at_and_empty_pid_is_still_busy(env):
    # PM patch 2026-10-15 (CEO ruling): running always blocks, even when finished_at is already written
    put(env, "job_20261015_000012", status="進行中", finished_at=FIN, pid=None)
    assert busy(env) == "job_20261015_000012"


def test_running_with_finished_at_and_pid_is_busy_not_orphan(env):
    put(env, "job_20261015_000013", status="進行中", finished_at=FIN, pid=999999)
    assert teamrun.gate_check() == ("job_20261015_000013", False)


def test_checking_status_is_busy(env):
    put(env, "job_20261015_000008", status="驗收中", finished_at=None, pid=None)
    assert busy(env) == "job_20261015_000008"


@pytest.mark.parametrize("status", ["完成", "失敗", "停止", "兩驗不過", "PASS"])
def test_final_states_with_finished_at_never_block_whatever_the_pid(env, status):
    put(env, "job_20261015_000009", status=status, finished_at=FIN, pid=999999)
    assert busy(env) is None


def test_qc_status_wins_over_status(env):
    put(env, "job_20261015_000010", status="停止", qc_status="驗收中", finished_at=FIN, pid=None)
    assert busy(env) == "job_20261015_000010"


def test_stale_finished_job_does_not_mask_a_later_busy_one(env):
    put(env, "job_20260803_013955", status="完成", finished_at=FIN, pid=45308)
    put(env, "job_20261015_000011", status="完成", qc_status="驗收中", finished_at=FIN)
    assert busy(env) == "job_20261015_000011"


# ------------------------------------------------------------------ 2. broken run folders are recorded
def runs_root(env):
    return teamrun.runs_dir(forge)


def read_errors(env):
    path = runs_root(env) / "_errors.json"
    return json.loads(path.read_bytes().decode("utf-8")) if path.is_file() else []


def make_bad_json_run(env):
    run = teamrun.create_run(forge, "team", "壞掉的", team="video")
    path = runs_root(env) / run["run_id"] / "run.json"
    path.write_bytes(b"{ not json")
    return run["run_id"]


def test_corrupt_run_json_is_recorded_in_errors_file_and_tick_log(env):
    rid = make_bad_json_run(env)
    report = teamrun.tick(forge)
    assert any(rid in x for x in report["broken"])
    errors = read_errors(env)
    assert len(errors) == 1 and errors[0]["run_id"] == rid
    assert errors[0]["path"].endswith("run.json") or rid in errors[0]["path"]
    assert errors[0]["reason"] and errors[0]["time"]
    log = (runs_root(env) / "_tick.log").read_bytes().decode("utf-8")
    assert rid in log and "壞夾" in log


def test_errors_file_is_append_only_and_not_duplicated_each_tick(env):
    rid = make_bad_json_run(env)
    teamrun.tick(forge)
    teamrun.tick(forge)
    teamrun.tick(forge)
    assert [e["run_id"] for e in read_errors(env)] == [rid]
    second = make_bad_json_run(env)
    teamrun.tick(forge)
    assert [e["run_id"] for e in read_errors(env)] == [rid, second]
    assert read_errors(env)[0]["run_id"] == rid


def test_link_run_is_recorded_and_nothing_is_written_behind_it(env, monkeypatch):
    run = teamrun.create_run(forge, "team", "連結夾", team="video")
    rid = run["run_id"]
    folder = runs_root(env) / rid
    before = sorted((p.name, p.read_bytes()) for p in folder.iterdir())
    real = teamrun.run_file

    def linked(f, run_id):
        if run_id == rid:
            raise statestore.StateError("UNSAFE_PATH: link/reparse point: " + str(folder))
        return real(f, run_id)
    monkeypatch.setattr(teamrun, "run_file", linked)
    report = teamrun.tick(forge)
    assert any(rid in x for x in report["broken"])
    errors = read_errors(env)
    assert [e["run_id"] for e in errors] == [rid] and "連結" in errors[0]["reason"]
    assert sorted((p.name, p.read_bytes()) for p in folder.iterdir()) == before
    assert (runs_root(env) / "_errors.json").parent == runs_root(env)


def test_good_runs_still_advance_next_to_a_broken_one(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    make_bad_json_run(env)
    run = start_team(env)
    report = teamrun.tick(forge)
    assert len(report["dispatched"]) == 1 and report["broken"]
    assert teamrun.load_run(forge, run["run_id"])["status"] == "running"


# ------------------------------------------------------------------ 3. long block warning
class Clock:
    def __init__(self, monkeypatch, start):
        self.t = start
        monkeypatch.setattr(forge, "now", lambda: self.t)

    def move(self, **kw):
        self.t = self.t + timedelta(**kw)


def tick_lines(env):
    path = runs_root(env) / "_tick.log"
    if not path.is_file():
        return []
    return [x for x in path.read_bytes().decode("utf-8").splitlines() if "擋單警告" in x]


def gate_audits():
    raw = Path(forge.CEO_LOG).read_bytes().decode("utf-8") if Path(forge.CEO_LOG).exists() else ""
    return [json.loads(x) for x in raw.splitlines() if x.strip() and "run-gate-warn" in x]


def setup_blocked(env, monkeypatch, name="job_20261015_000020"):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    clock = Clock(monkeypatch, datetime(2026, 10, 15, 8, 0, 0).astimezone())
    start_team(env)
    put(env, name, status="完成", qc_status="驗收中", finished_at=FIN, pid=None)
    return clock


def test_no_warning_before_two_hours(env, monkeypatch):
    clock = setup_blocked(env, monkeypatch)
    teamrun.tick(forge)
    clock.move(hours=1, minutes=59)
    teamrun.tick(forge)
    assert tick_lines(env) == [] and gate_audits() == []


def test_warning_after_two_hours_with_job_id_duration_and_advice(env, monkeypatch):
    clock = setup_blocked(env, monkeypatch)
    teamrun.tick(forge)
    clock.move(hours=2, minutes=1)
    teamrun.tick(forge)
    lines = tick_lines(env)
    assert len(lines) == 1
    assert "job_20261015_000020" in lines[0] and "8791" in lines[0] and "停止" in lines[0]
    assert "2" in lines[0] and "小時" in lines[0]
    audits = gate_audits()
    assert len(audits) == 1 and audits[0]["job_id"] == "job_20261015_000020"


def test_warning_at_most_once_per_hour(env, monkeypatch):
    clock = setup_blocked(env, monkeypatch)
    teamrun.tick(forge)
    clock.move(hours=2, minutes=1)
    teamrun.tick(forge)
    clock.move(minutes=30)
    teamrun.tick(forge)
    assert len(tick_lines(env)) == 1
    clock.move(minutes=31)
    teamrun.tick(forge)
    assert len(tick_lines(env)) == 2 and len(gate_audits()) == 2


def test_blocking_job_change_restarts_the_clock(env, monkeypatch):
    clock = setup_blocked(env, monkeypatch)
    teamrun.tick(forge)
    clock.move(hours=3)
    (env.jobs_dir / "job_20261015_000020.progress.json").unlink()
    put(env, "job_20261015_000021", status="完成", qc_status="驗收中", finished_at=FIN, pid=None)
    teamrun.tick(forge)
    assert tick_lines(env) == []
    state = json.loads((runs_root(env) / "_gate_state.json").read_bytes().decode("utf-8"))
    assert state["job_id"] == "job_20261015_000021"
    clock.move(hours=1)
    teamrun.tick(forge)
    assert tick_lines(env) == []


def test_free_gate_clears_the_state(env, monkeypatch):
    clock = setup_blocked(env, monkeypatch)
    teamrun.tick(forge)
    clock.move(hours=3)
    (env.jobs_dir / "job_20261015_000020.progress.json").unlink()
    teamrun.tick(forge)
    state_path = runs_root(env) / "_gate_state.json"
    state = json.loads(state_path.read_bytes().decode("utf-8")) if state_path.is_file() else {}
    assert not state.get("job_id")


def test_orphan_warning_mentions_orphan(env, monkeypatch):
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: False)
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    clock = Clock(monkeypatch, datetime(2026, 10, 15, 8, 0, 0).astimezone())
    start_team(env)
    put(env, "job_20261015_000030", status="進行中", finished_at=None, pid=555)
    teamrun.tick(forge)
    clock.move(hours=2, minutes=5)
    teamrun.tick(forge)
    lines = tick_lines(env)
    assert len(lines) == 1 and "孤兒" in lines[0]


def test_decisions_has_r13_fix2_section():
    text = (Path(forge.__file__).resolve().parent / "DECISIONS.md").read_bytes().decode("utf-8")
    assert "R13 修正 2" in text
    tail = text.split("R13 修正 2", 1)[1]
    for word in ("qc_status", "_errors.json", "_gate_state.json", "2 小時"):
        assert word in tail
