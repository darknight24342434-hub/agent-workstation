# -*- coding: utf-8 -*-
"""WU8a-fix offline tests: tree cap, pause propagation, broken run isolation, request cap, single-task gate,
cross-team add, plan block parsing, child run control. Same fake 8791 as test_wu8a_teamrun."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import forge_json
import teamrun
from test_wu8a_teamrun import (Env, block, chief_plan, env, item, start_team, step, team_plan, verb)  # noqa: F401


def make_tree(env, depth_children=1):
    """Root chief run with team steps pointing at child team runs, built by hand (no jobs needed)."""
    root = teamrun.create_run(forge, "chief", "大需求", analyze=False)
    root["items"] = [{"id": "a1"}]
    root["steps"][0]["status"] = "qc_pass"
    kids = []
    for n in range(depth_children):
        sid = "a%d" % (n + 1)
        child = teamrun.create_run(forge, "team", "子需求", team="video",
                                   parent=dict(run_id=root["run_id"], step=sid))
        root["steps"].append(teamrun.new_step(sid, "team", None, [], brief="b", team="video"))
        root["steps"][-1].update(status="dispatched", child_run=child["run_id"])
        kids.append(child)
    root["steps"].append(teamrun.new_step("integrate", "integrate", "chief", [k["parent"]["step"] for k in kids]))
    teamrun.save_run(forge, root)
    return root, kids


def audit_lines():
    raw = Path(forge.CEO_LOG).read_bytes().decode("utf-8")
    return [json.loads(x) for x in raw.splitlines() if x.strip()]


# ------------------------------------------------------------------ 1. tree cap 15
def test_max_tasks_is_15_and_run_start_reports_it(env):
    assert teamrun.MAX_TASKS == 15
    code, out = verb(["run-start", "--stdin"], {"kind": "team", "team": "video", "request": "x", "confirm": "RUN"})
    assert code == 0 and out["max_tasks"] == 15


def test_tree_cap_counts_root_and_descendants_and_pauses_whole_tree(env):
    root, (child,) = make_tree(env)
    for rid, n in ((root["run_id"], 8), (child["run_id"], 7)):
        cur = teamrun.load_run(forge, rid)
        cur["dispatched"] = n
        teamrun.save_run(forge, cur)
    teamrun.tick(forge)
    assert env.calls == []
    for rid in (root["run_id"], child["run_id"]):
        cur = teamrun.load_run(forge, rid)
        assert cur["status"] == "paused" and "達上限" in cur["pause_reason"], (rid, cur["status"])


def test_tree_below_cap_still_dispatches(env):
    root, (child,) = make_tree(env)
    cur = teamrun.load_run(forge, root["run_id"])
    cur["dispatched"] = 14
    teamrun.save_run(forge, cur)
    teamrun.tick(forge)
    assert len(env.calls) == 1 and env.calls[0].audit_extra["run_id"] == child["run_id"]


# ------------------------------------------------------------------ 2. pause propagation
def test_pause_root_pauses_descendants_with_reason_and_resume_only_releases_those(env):
    root, kids = make_tree(env, 2)
    own = teamrun.load_run(forge, kids[1]["run_id"])
    own.update(status="paused", pause_reason="步驟 i1 失敗（job_id 無）：x", pause_kind="auto")
    teamrun.save_run(forge, own)
    teamrun.control(forge, root["run_id"], "pause")
    k0 = teamrun.load_run(forge, kids[0]["run_id"])
    k1 = teamrun.load_run(forge, kids[1]["run_id"])
    assert k0["status"] == "paused" and k0["pause_reason"] == "上層暫停"
    assert k1["pause_reason"].startswith("步驟 i1 失敗")          # own pause is not overwritten
    teamrun.control(forge, root["run_id"], "resume")
    assert teamrun.load_run(forge, root["run_id"])["status"] == "running"
    assert teamrun.load_run(forge, kids[0]["run_id"])["status"] == "running"
    assert teamrun.load_run(forge, kids[1]["run_id"])["status"] == "paused"


def test_pause_reaches_grandchildren(env):
    root, (child,) = make_tree(env)
    grand = teamrun.create_run(forge, "team", "孫", team="writing", parent=dict(run_id=child["run_id"], step="x"))
    cur = teamrun.load_run(forge, child["run_id"])
    cur["steps"].append(teamrun.new_step("x", "team", None, [], brief="b", team="writing"))
    cur["steps"][-1].update(status="dispatched", child_run=grand["run_id"])
    teamrun.save_run(forge, cur)
    teamrun.control(forge, root["run_id"], "pause")
    assert teamrun.load_run(forge, grand["run_id"])["pause_reason"] == "上層暫停"
    teamrun.control(forge, root["run_id"], "resume")
    assert teamrun.load_run(forge, grand["run_id"])["status"] == "running"


def test_advance_checks_every_ancestor_before_dispatch(env):
    root, (child,) = make_tree(env)
    cur = teamrun.load_run(forge, root["run_id"])        # paused by an auto reason: children are not marked
    cur.update(status="paused", pause_reason="達上限：測試", pause_kind="auto")
    teamrun.save_run(forge, cur)
    for _ in range(3):
        teamrun.tick(forge)
    assert env.calls == []
    assert teamrun.load_run(forge, child["run_id"])["steps"][0]["status"] == "pending"


# ------------------------------------------------------------------ 3. broken run isolation
def test_corrupt_run_is_marked_error_others_advance_tick_does_not_raise(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    bad = teamrun.create_run(forge, "team", "壞的", team="video")
    path = teamrun.run_file(forge, bad["run_id"])
    path.write_bytes(b"{ not json")
    good = start_team(env)
    report = teamrun.tick(forge)
    assert len(report["dispatched"]) == 1 and env.calls[0].audit_extra["run_id"] == good["run_id"]
    assert path.read_bytes() == b"{ not json"            # the evidence is left alone
    rows = {r["run_id"]: r for r in teamrun.list_runs(forge)}
    assert rows[bad["run_id"]]["status"] == "error"
    assert bad["run_id"] in rows[bad["run_id"]]["pause_reason"] and "run.json" in rows[bad["run_id"]]["pause_reason"]


def test_statestore_error_in_one_run_does_not_raise(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    bad = teamrun.create_run(forge, "team", "壞的", team="video")
    start_team(env)
    real = teamrun.load_run

    def flaky(f, rid):
        if rid == bad["run_id"]:
            raise teamrun.statestore.StateError("UNSAFE_PATH: link/reparse point: x")
        return real(f, rid)
    monkeypatch.setattr(teamrun, "load_run", flaky)
    report = teamrun.tick(forge)
    assert report["errors"] == [] and len(report["dispatched"]) == 1
    assert teamrun.load_all(forge)[0]["status"] == "error"


def test_save_failure_of_one_run_does_not_stop_tick(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    first = start_team(env)
    start_team(env)
    real = teamrun.save_run

    def flaky(f, run):
        if run["run_id"] == first["run_id"]:
            raise OSError("disk says no")
        return real(f, run)
    monkeypatch.setattr(teamrun, "save_run", flaky)
    report = teamrun.tick(forge)
    assert any(first["run_id"] in e for e in report["errors"])
    assert report["runs"] == 2


# ------------------------------------------------------------------ 4. request cap
def test_run_start_request_limit_is_8000(env):
    ok = {"kind": "team", "team": "video", "confirm": "RUN"}
    code, out = verb(["run-start", "--stdin"], dict(ok, request="字" * 8000))
    assert code == 0 and out["ok"]
    code, out = verb(["run-start", "--stdin"], dict(ok, request="字" * 8001))
    assert code != 0 and out["ok"] is False and out["code"] == "BAD_ARG"


# ------------------------------------------------------------------ 5. single-task gate
def put_progress(env, name, **fields):
    value = {"job_id": name, "status": "進行中", "finished_at": None, "pid": None}
    value.update(fields)
    path = env.jobs_dir / (name + ".progress.json")
    path.write_bytes(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    return path


def test_gate_old_running_file_still_blocks(env):
    path = put_progress(env, "job_20250101_000000", pid=4321)
    past = path.stat().st_mtime - 400 * 3600
    os.utime(path, (past, past))
    assert teamrun.gate_busy() == "job_20250101_000000"
    assert not hasattr(teamrun, "GATE_STALE_HOURS")


@pytest.mark.parametrize("fields,busy", [
    (dict(status="進行中", finished_at=None, pid=None), True),
    (dict(status="進行中", finished_at="2026-10-15T07:22:08Z", pid=None), True),  # CEO 2026-10-15 9-11: running always blocks
    (dict(status="進行中", finished_at="2026-10-15T07:22:08Z", pid=999), True),
    (dict(status="進行中", finished_at="", pid=""), True),
    (dict(status="驗收中", finished_at="2026-10-15T07:22:08Z", pid=None), True),
    (dict(status="完成", qc_status="FAIL 重做中", finished_at="2026-10-15T07:22:08Z", pid=None), True),
    (dict(status="完成", qc_status="PASS", finished_at="2026-10-15T07:22:08Z", pid=None), False),
    (dict(status="失敗", finished_at="2026-10-15T07:22:08Z", pid=None), False),
])
def test_gate_judgement_table(env, fields, busy):
    put_progress(env, "job_20261015_000001", **fields)
    assert (teamrun.gate_busy() is not None) is busy, fields


def test_decisions_has_r13_fix_section_appended():
    text = (Path(forge.__file__).resolve().parent / "DECISIONS.md").read_bytes().decode("utf-8")
    assert "R13 修正" in text
    tail = text.split("R13 修正", 1)[1]
    assert "finished_at" in tail and "pid" in tail
    assert "超過 12 小時沒動視為死掉的殘檔" in text      # the original sentence is kept (append only)


# ------------------------------------------------------------------ 6. cross-team add
def test_add_outside_roster_marks_cross_team_in_step_and_audit(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    env.cycle()
    env.cycle()
    out = teamrun.control(forge, rid, "add", to="bot:penman", brief="跨隊加派")
    assert out["cross_team"] is True and step(rid, out["step"])["cross_team"] is True
    last = [a for a in audit_lines() if a.get("action") == "run-control"][-1]
    assert last["cross_team"] is True
    out2 = teamrun.control(forge, rid, "add", to="bot:subtitle", brief="隊內加派")
    assert out2["cross_team"] is False and step(rid, out2["step"])["cross_team"] is False
    assert [a for a in audit_lines() if a.get("action") == "run-control"][-1]["cross_team"] is False


def test_queued_add_before_plan_keeps_cross_team_flag(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    out = teamrun.control(forge, rid, "add", to="bot:penman", brief="先排隊")
    assert out["queued"] is True and out["cross_team"] is True
    env.run_until(rid, "done")
    added = [s for s in teamrun.load_run(forge, rid)["steps"] if s.get("added")]
    assert added and added[0]["cross_team"] is True


# ------------------------------------------------------------------ 7. plan block parsing
def test_last_block_keeps_backticks_inside_strings():
    obj = {"items": [item("i1", "footage", task="看這段 ```json {} ``` 再做")], "integrate": "x"}
    raw = teamrun.last_json_block(block(obj))
    items, _, errors = teamrun.validate_team_plan(raw, ["footage"])
    assert errors == [] and items[0]["task"] == "看這段 ```json {} ``` 再做"


def test_last_block_pretty_printed_with_fences_in_strings():
    obj = {"items": [item("i1", "footage", task="```\n不是結尾\n```")], "integrate": "x"}
    text = "說明\n```json\n" + json.dumps(obj, ensure_ascii=False, indent=2) + "\n```\n"
    items, _, errors = teamrun.validate_team_plan(teamrun.last_json_block(text), ["footage"])
    assert errors == [] and items[0]["task"].startswith("```")


def test_last_complete_block_wins_and_unterminated_tail_is_ignored():
    first = block({"items": [item("i1", "footage")], "integrate": "舊"})
    second = block({"items": [item("i2", "subtitle")], "integrate": "新"})
    assert json.loads(teamrun.last_json_block(first + second))["integrate"] == "新"
    tail = first + "\n```json\n{\"items\": [  <- 寫到一半\n"
    assert json.loads(teamrun.last_json_block(tail))["integrate"] == "舊"
    assert teamrun.last_json_block("沒有") is None


def test_unparsable_plan_goes_to_fix_flow_only_then(env):
    env.plans["editor"] = ["```json\n{壞\n```", team_plan([item("i1", "footage", task="含 ``` 反引號")])]
    run = start_team(env)
    env.run_until(run["run_id"], "done")
    assert [j.step_id for j in env.jobs.values()][:2] == ["plan", "plan2"]
    env.plans["editor"] = [team_plan([item("i1", "footage", task="含 ``` 反引號")])]
    run2 = start_team(env)
    env.run_until(run2["run_id"], "done")
    steps2 = [s["id"] for s in teamrun.load_run(forge, run2["run_id"])["steps"]]
    assert "plan2" not in steps2


# ------------------------------------------------------------------ 8. child run control
def chief_with_child(env):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "team:video", "brief": "剪片", "depends_on": []}])]
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = teamrun.start(forge, "chief", "需求", analyze=False)
    rid = run["run_id"]
    for _ in range(40):
        env.cycle()
        a1 = step(rid, "a1")
        if a1 and a1.get("child_run"):
            return rid, a1["child_run"]
    pytest.fail("no child run")


def test_run_view_child_node_has_run_id_and_parent_step_has_child_run_id(env):
    rid, child = chief_with_child(env)
    code, out = verb(["run", "--stdin"], {"run_id": rid})
    assert code == 0
    a1 = [s for s in out["run"]["steps"] if s["id"] == "a1"][0]
    assert a1["child_run_id"] == child and a1["child"]["run_id"] == child
    plain = [s for s in out["run"]["steps"] if s["id"] == "plan"][0]
    assert plain["child_run_id"] is None


def test_run_control_on_child_run_id_takes_effect_directly(env):
    rid, child = chief_with_child(env)
    code, out = verb(["run-control", "--stdin"], {"run_id": child, "action": "pause"})
    assert code == 0 and out["status"] == "paused" and out["run_id"] == child
    assert teamrun.load_run(forge, rid)["status"] == "running"      # parent untouched by a child pause
    before = len(env.calls)
    for _ in range(5):
        env.cycle()
    assert [c for c in env.calls[before:] if c.audit_extra["run_id"] == child] == []
    code, out = verb(["run-control", "--stdin"], {"run_id": child, "action": "resume"})
    assert code == 0 and out["status"] == "running"
    env.run_until(rid, "done")


def test_tree_cap_raised_on_root_lets_tree_pass_15_and_stops_at_new_cap(env):
    # The cap can be raised for one tree (root max_tasks); other trees keep 15
    root, (child,) = make_tree(env)
    cur = teamrun.load_run(forge, root["run_id"])
    cur["max_tasks"] = 20
    cur["dispatched"] = 8
    teamrun.save_run(forge, cur)
    kid = teamrun.load_run(forge, child["run_id"])
    kid["dispatched"] = 7
    teamrun.save_run(forge, kid)
    teamrun.tick(forge)
    assert env.calls, "tree at 15 with cap 20 must still dispatch"
    for rid in (root["run_id"], child["run_id"]):
        assert "達上限" not in (teamrun.load_run(forge, rid).get("pause_reason") or "")


def test_tree_cap_raised_on_root_still_stops_at_new_cap(env):
    root, (child,) = make_tree(env)
    cur = teamrun.load_run(forge, root["run_id"])
    cur["max_tasks"] = 20
    cur["dispatched"] = 13
    teamrun.save_run(forge, cur)
    kid = teamrun.load_run(forge, child["run_id"])
    kid["dispatched"] = 7
    teamrun.save_run(forge, kid)
    teamrun.tick(forge)
    assert env.calls == []
    cur = teamrun.load_run(forge, root["run_id"])
    assert cur["status"] == "paused" and "上限 20" in cur["pause_reason"]


def test_tree_cap_uses_stored_limit(env):
    root, _ = make_tree(env)
    cur = teamrun.load_run(forge, root["run_id"])
    cur["max_tasks"] = 3
    assert teamrun.tree_cap(forge, {}, cur) == 3
