# -*- coding: utf-8 -*-
"""PM hostile tests for WU8a (teamrun). Copied into a throwaway copy of the project tests folder and run there.

Reuses the executor fake 8791 (Env) so no network, no 8791, no real bots, tasks or runs are touched.
Each test prints a PM_FINDING line when it documents behaviour that differs from the work order.
"""
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import forge_json
import teamrun
from test_wu8a_teamrun import (Env, block, chief_plan, env, item, start_team, team_plan, verb)  # noqa: F401


def finding(text):
    print("PM_FINDING: " + text)


def tree_total(rid):
    run = teamrun.load_run(forge, rid)
    total = run["dispatched"]
    for s in run["steps"]:
        if s.get("child_run"):
            total += tree_total(s["child_run"])
    return total


# ---------------------------------------------------------------- 1. spend cap counts child runs?
def test_pm_cap_is_per_run_tree(env):
    """Work order: each run (including child runs) has a total cap. Measure the tree total of a big chief run."""
    rows = [{"id": "a%d" % n, "to": "team:video", "brief": "剪片 %d" % n, "depends_on": []} for n in range(1, 5)]
    env.plans["chief"] = [chief_plan(rows)]
    eight = [item("i%d" % n, ["footage", "subtitle", "highlight"][n % 3]) for n in range(1, 9)]
    env.plans["editor"] = [team_plan(eight) for _ in range(4)]
    run = teamrun.start(forge, "chief", "大需求", analyze=False)
    rid = run["run_id"]
    for _ in range(400):
        env.cycle()
        if teamrun.load_run(forge, rid)["status"] != "running":
            break
    total = tree_total(rid)
    status = teamrun.load_run(forge, rid)["status"]
    print("PM_INFO: chief tree total dispatched=%d status=%s MAX_TASKS=%d" % (total, status, teamrun.MAX_TASKS))
    if total > teamrun.MAX_TASKS:
        finding("cap is per run, not per tree: one chief run dispatched %d tasks in total (cap %d)" % (total, teamrun.MAX_TASKS))
    assert total <= teamrun.MAX_TASKS, "tree total %d exceeds cap %d" % (total, teamrun.MAX_TASKS)


# ---------------------------------------------------------------- 2. operator pause on parent stops children?
def test_pm_pause_parent_stops_child_dispatch(env):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "team:video", "brief": "剪片", "depends_on": []}])]
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle", ["i1"])])]
    run = teamrun.start(forge, "chief", "需求", analyze=False)
    rid = run["run_id"]
    child = None
    for _ in range(40):
        env.cycle()
        a1 = teamrun.step_by_id(teamrun.load_run(forge, rid), "a1")
        if a1 and a1.get("child_run"):
            child = a1["child_run"]
            break
    assert child
    teamrun.control(forge, rid, "pause")
    before = len(env.calls)
    for _ in range(10):
        env.cycle()
    child_calls = [c for c in env.calls[before:] if c.audit_extra["run_id"] == child]
    if child_calls:
        finding("operator pause on chief run does not stop its child team run: %d new child tasks after pause" % len(child_calls))
    assert not child_calls, "child dispatched %d tasks while parent paused by operator" % len(child_calls)


# ---------------------------------------------------------------- 3. retry of a failed team step leaves the old child
def test_pm_retry_team_step_orphans_old_child(env):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "team:video", "brief": "剪片", "depends_on": []}])]
    env.plans["editor"] = ["沒有 json", "還是沒有", team_plan([item("i1", "footage")])]
    run = teamrun.start(forge, "chief", "需求", analyze=False)
    rid = run["run_id"]
    for _ in range(60):
        env.cycle()
        if teamrun.load_run(forge, rid)["status"] == "paused":
            break
    cur = teamrun.load_run(forge, rid)
    a1 = teamrun.step_by_id(cur, "a1")
    print("PM_INFO: parent status=%s reason=%s a1=%s" % (cur["status"], cur["pause_reason"], a1["status"]))
    assert cur["status"] == "paused"
    if a1["status"] != "failed":
        try:
            teamrun.control(forge, rid, "retry", step_id="a1")
            finding("retry accepted on a non-failed team step")
        except forge_json.Reject as exc:
            print("PM_INFO: parent retry a1 refused (%s); operator must retry inside child run" % exc.code)
        return
    old_child = a1["child_run"]
    teamrun.control(forge, rid, "retry", step_id="a1")
    for _ in range(10):
        env.cycle()
    a1 = teamrun.step_by_id(teamrun.load_run(forge, rid), "a1")
    if a1["child_run"] != old_child and teamrun.load_run(forge, old_child)["status"] == "paused":
        finding("retry of failed team step leaves old child run %s paused forever in runs list" % old_child)


# ---------------------------------------------------------------- 4. hostile team plans
HOSTILE_PLANS = [
    ("path bot", {"items": [item("i1", "../footage")], "integrate": "x"}),
    ("other team bot", {"items": [item("i1", "penman")], "integrate": "x"}),
    ("chief as member", {"items": [item("i1", "chief")], "integrate": "x"}),
    ("unicode id", {"items": [item("\uff491", "footage")], "integrate": "x"}),
    ("id with slash", {"items": [item("i/1", "footage")], "integrate": "x"}),
    ("reserved id", {"items": [item("integrate", "footage")], "integrate": "x"}),
    ("add id", {"items": [item("add1", "footage")], "integrate": "x"}),
    ("dup id", {"items": [item("i1", "footage"), item("i1", "subtitle")], "integrate": "x"}),
    ("deps string", {"items": [dict(item("i1", "footage"), depends_on="i0")], "integrate": "x"}),
    ("self dep", {"items": [item("i1", "footage", ["i1"])], "integrate": "x"}),
    ("missing dep", {"items": [item("i1", "footage", ["zz"])], "integrate": "x"}),
    ("task not str", {"items": [dict(item("i1", "footage"), task=["x"])], "integrate": "x"}),
    ("integrate missing", {"items": [item("i1", "footage")]}),
    ("items dict", {"items": {"i1": item("i1", "footage")}, "integrate": "x"}),
    ("nine items", {"items": [item("i%d" % n, "footage") for n in range(9)], "integrate": "x"}),
    ("bot null", {"items": [dict(item("i1", "footage"), bot=None)], "integrate": "x"}),
    ("bot list", {"items": [dict(item("i1", "footage"), bot=["footage"])], "integrate": "x"}),
]


@pytest.mark.parametrize("label,obj", HOSTILE_PLANS, ids=[h[0] for h in HOSTILE_PLANS])
def test_pm_hostile_team_plan_rejected(label, obj):
    allowed = ["editor", "footage", "subtitle", "highlight", "auditor", "scout"]
    raw = teamrun.last_json_block(block(obj))
    try:
        items, note, errors = teamrun.validate_team_plan(raw, allowed)
    except Exception as exc:
        finding("validate_team_plan crashed on %s: %s %s" % (label, type(exc).__name__, exc))
        raise
    assert errors and items == [], (label, items, errors)


def test_pm_last_block_wins_and_fake_fence_in_string():
    good = {"items": [item("i1", "footage")], "integrate": "x"}
    evil = {"items": [item("i1", "penman")], "integrate": "x"}
    text = block(good) + "\n後記：\n```json\n" + json.dumps(evil, ensure_ascii=False) + "\n```\n"
    items, _, errors = teamrun.validate_team_plan(teamrun.last_json_block(text), ["footage", "auditor"])
    assert errors, "last block (penman, not allowed) must be the one judged"
    sneaky = {"items": [item("i1", "footage", task="看這段 ```json {} ``` 再做")], "integrate": "x"}
    raw = teamrun.last_json_block(block(sneaky))
    items, _, errors = teamrun.validate_team_plan(raw, ["footage"])
    print("PM_INFO: fence-in-string result items=%d errors=%s" % (len(items), errors[:1]))
    assert (items and items[0]["bot"] == "footage") or errors


def test_pm_oversize_and_deep_json():
    big = {"items": [item("i1", "footage", task="字" * 1990)], "integrate": "x" * 7000}
    raw = teamrun.last_json_block(block(big))
    _, _, errors = teamrun.validate_team_plan(raw, ["footage"])
    assert errors and "超過" in errors[0]
    deep = "[" * 3999 + "]" * 3999
    try:
        _, _, errors = teamrun.validate_team_plan(deep, ["footage"])
    except RecursionError:
        finding("deeply nested plan JSON raises RecursionError (tick would pause the run as internal error)")
        raise
    assert errors


# ---------------------------------------------------------------- 5. hostile verbs
BAD_RUN_IDS = ["../x", "run_20261015_000000_zzzzzz", "run_20261015_000000_abcdef/../../x", "C:\\Windows",
               "run_20261015_000000_ABCDEF", "", "run_20261015_000000_abcdef\n"]


@pytest.mark.parametrize("rid", BAD_RUN_IDS)
def test_pm_bad_run_id_rejected(env, rid):
    code, out = verb(["run", "--stdin"], {"run_id": rid})
    assert code != 0 and out.get("ok") is False and out.get("code") in ("BAD_ID", "BAD_ARG", "NOT_FOUND"), out
    code, out = verb(["run-control", "--stdin"], {"run_id": rid, "action": "pause"})
    assert code != 0 and out.get("ok") is False, out


def test_pm_run_dir_junction_refused(env, tmp_path):
    import _winapi
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    real = teamrun.runs_dir(forge) / rid
    outside = tmp_path / "outside_run"
    real.rename(outside)
    _winapi.CreateJunction(str(outside), str(real))
    try:
        code, out = verb(["run", "--stdin"], {"run_id": rid})
        print("PM_INFO: junction run verb code=%s out=%s" % (code, json.dumps(out, ensure_ascii=False)[:160]))
        before = (outside / "run.json").read_bytes()
        teamrun.tick(forge)
        after = (outside / "run.json").read_bytes()
    finally:
        os.rmdir(str(real))
    assert not (code == 0 and out.get("ok")), "run verb followed a junction"
    assert before == after, "tick wrote through a junction"


@pytest.mark.parametrize("payload,why", [
    ({"kind": "team", "team": "video", "request": "a\x00b", "confirm": "RUN"}, "NUL"),
    ({"kind": "team", "team": "video", "request": "x" * 4001, "confirm": "RUN"}, "too long"),
    ({"kind": "team", "team": "video", "request": "", "confirm": "RUN"}, "empty"),
    ({"kind": "team", "team": "../video", "request": "x", "confirm": "RUN"}, "path team"),
    ({"kind": "chief", "request": "x", "require": ["bot:chief"], "confirm": "RUN"}, "require chief"),
    ({"kind": "chief", "request": "x", "require": ["team:../x"], "confirm": "RUN"}, "require path"),
    ({"kind": "chief", "request": "x", "require": "team:video", "confirm": "RUN"}, "require str"),
    ({"kind": "chief", "request": "x", "confirm": "run"}, "confirm case"),
    ({"kind": "chief", "request": "x", "confirm": "RUN", "extra": 1}, "unknown key"),
    ({"kind": "boss", "request": "x", "confirm": "RUN"}, "bad kind"),
    ({"kind": "team", "team": "video", "request": "x", "confirm": "RUN", "attach": ["C:\\Windows\\win.ini"]}, "attach outside"),
    ({"kind": "team", "team": "video", "request": "x", "confirm": "RUN", "attach": ["..\\..\\teams.json"]}, "attach traversal"),
])
def test_pm_hostile_run_start_rejected_and_nothing_created(env, payload, why):
    root = teamrun.runs_dir(forge)
    before = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
    code, out = verb(["run-start", "--stdin"], payload)
    after = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
    assert code != 0 and out.get("ok") is False, (why, out)
    assert [n for n in after if n.startswith("run_")] == [n for n in before if n.startswith("run_")], why
    assert "\x00" not in json.dumps(out)


@pytest.mark.parametrize("payload,why", [
    ({"action": "add", "to": "bot:chief", "brief": "x"}, "add chief"),
    ({"action": "add", "to": "team:../x", "brief": "x"}, "add path team"),
    ({"action": "add", "to": "bot:", "brief": "x"}, "add empty bot"),
    ({"action": "add", "to": "bot:footage", "brief": "x" * 4001}, "add long brief"),
    ({"action": "add", "to": "bot:footage", "brief": "a\x00b"}, "add NUL"),
    ({"action": "retry", "step": "plan"}, "retry running plan"),
    ({"action": "skip", "step": "plan"}, "skip plan"),
    ({"action": "skip", "step": "../x"}, "skip bad step"),
    ({"action": "delete"}, "unknown action"),
])
def test_pm_hostile_run_control_rejected(env, payload, why):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    env.cycle()
    snap = teamrun.run_file(forge, rid).read_bytes()
    code, out = verb(["run-control", "--stdin"], dict(payload, run_id=rid))
    assert code != 0 and out.get("ok") is False, (why, out)
    after = json.loads(teamrun.run_file(forge, rid).read_bytes())
    prev = json.loads(snap)
    after.pop("updated_at", None)
    prev.pop("updated_at", None)
    assert after == prev, why


def test_pm_hostile_text_in_runs_output_is_plain(env):
    evil = "<script>alert(1)</script>\u202e\ufeff```json"
    code, out = verb(["run-start", "--stdin"], {"kind": "team", "team": "video", "request": evil, "confirm": "RUN"})
    print("PM_INFO: hostile request run-start code=%s ok=%s code=%s" % (code, out.get("ok"), out.get("code")))
    if code == 0:
        code, out = verb(["runs"])
        assert code == 0 and out["runs"][0]["request"].startswith("<script>")


def test_pm_team_add_bot_outside_team_roster(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    env.cycle()
    env.cycle()
    try:
        teamrun.control(forge, rid, "add", to="bot:penman", brief="跨隊加派")
        finding("team run accepts add of bot outside team roster (penman into video) - by design? operator override")
    except forge_json.Reject as exc:
        print("PM_INFO: team add outside roster refused %s" % exc.code)


# ---------------------------------------------------------------- 6. gate and lock
def test_pm_gate_blocks_on_fail_redo_and_running_but_not_on_done(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    start_team(env)
    env.write_progress("job_x1", status="完成", qc_status="FAIL 重做中")
    teamrun.tick(forge)
    assert env.calls == []
    env.write_progress("job_x1", status="完成", qc_status="PASS")
    env.write_progress("job_x2", status="進行中")
    teamrun.tick(forge)
    assert env.calls == []
    env.write_progress("job_x2", status="失敗")
    teamrun.tick(forge)
    assert len(env.calls) == 1


def test_pm_control_during_tick_waits_not_lost(env):
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle")])]
    run = start_team(env)
    rid = run["run_id"]
    env.delay = 0.6
    errs = []

    def t1():
        try:
            teamrun.tick(forge)
        except Exception as exc:  # pragma: no cover
            errs.append(exc)

    th = threading.Thread(target=t1)
    th.start()
    time.sleep(0.2)
    teamrun.control(forge, rid, "pause")
    th.join()
    env.delay = 0
    cur = teamrun.load_run(forge, rid)
    assert not errs and cur["status"] == "paused" and cur["pause_kind"] == "boss", cur["status"]
    assert cur["steps"][0]["status"] == "dispatched", "tick result lost under concurrent control"
