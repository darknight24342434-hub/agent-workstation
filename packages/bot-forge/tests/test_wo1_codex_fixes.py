"""WO1: regression tests for the Codex cross-model review, round 1 (artifacts/WO1_protocol_20261019/驗收_Codex.md).
Each test names the finding number it pins down. Offline (fake 8791 from test_wu8a_teamrun.Env)."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import forge_json
import protocol
import statestore
import teamrun
from test_wo1_protocol import advance_to_items, artifact, cli, dispatch_one, env, timeline  # noqa: F401
from test_wu8a_teamrun import item, start_team, step, team_plan, verb


def test_f2_plan_gate_ids_never_collide_with_an_earlier_gate(env, monkeypatch):
    plan = json.loads(teamrun.last_json_block(team_plan([item("i1", "footage"), item("i2", "subtitle")])))
    plan["gates"] = [{"question": "i2 要等嗎？", "before": ["i2"]}]
    env.plans["editor"] = ["排單\n```json\n" + json.dumps(plan, ensure_ascii=False) + "\n```\n"]
    rid = start_team(env)["run_id"]
    teamrun.gate_create(forge, rid, "先確認才排單？", before=["plan"])
    teamrun.gate_resolve(forge, rid, "g1", "approve")
    cur = advance_to_items(env, rid)
    ids = [s["id"] for s in cur["steps"]]
    assert len(ids) == len(set(ids)) and "g2" in ids
    assert teamrun.step_by_id(cur, "g2")["status"] == "waiting" and "g2" in teamrun.step_by_id(cur, "i2")["depends_on"]
    for _ in range(5):
        env.cycle()
    assert not [j for j in env.jobs.values() if j.step_id == "i2"]  # the new gate really holds i2


def test_f2_plan_item_reusing_an_existing_step_id_is_sent_back(env):
    env.plans["editor"] = [team_plan([item("g1", "footage")]), team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    teamrun.gate_create(forge, rid, "先確認？", before=["plan"])
    teamrun.gate_resolve(forge, rid, "g1", "approve")
    cur = advance_to_items(env, rid)
    assert teamrun.step_by_id(cur, "plan2") is not None and "g1" in teamrun.step_by_id(cur, "plan2")["fix_errors"][0]


def test_f3_a_run_task_is_never_retried_as_a_single_task(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    ref = protocol.task_ref(forge.TASKS / job.task_id)
    ref.update(run_id=rid, step_id="i1")
    (forge.TASKS / job.task_id / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
    env.finish(job.job_id, outcome="failed")
    n = len(env.calls)
    code, v = cli(monkeypatch, "dispatch", "footage", "--task", "再做", "--retry-of", job.task_id)
    assert code == 2 and v["code"] == "RUN_TASK_USE_RUN_RETRY" and len(env.calls) == n
    assert any("dispatch --run %s --step i1" % rid in x for x in v["nextSteps"])


def test_f4_interrupted_requests_never_run_twice(env, monkeypatch):
    tid = dispatch_one(env, monkeypatch)["task_id"]
    # an instruct that took effect but lost its receipt (ledger left pending) finds its own instruction
    assert protocol.instruct(forge, tid, "加片尾", retry_request="i-1")["instruction_id"] == "i1"
    path = protocol.request_path(forge, "i-1")
    rec = json.loads(path.read_bytes())
    rec.update(state="pending", result=None)
    path.write_bytes(json.dumps(rec).encode("utf-8"))
    again = protocol.instruct(forge, tid, "加片尾", retry_request="i-1")
    assert again["instruction_id"] == "i1" and len(protocol.protocol_state(forge.TASKS / tid)["instructions"]) == 1
    # a generic json write verb with a pending request refuses instead of running again
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    env.finish(list(env.jobs)[0], "單發完成\n")
    rid = start_team(env)["run_id"]
    payload = dict(run_id=rid, action="pause", retry_request="rc-1")
    args = {k: v for k, v in payload.items() if k != "retry_request"}
    p = protocol.request_path(forge, "rc-1")
    p.write_bytes(json.dumps(dict(retry_request="rc-1", verb="json:run-control", digest=protocol.digest(args),
                                  state="pending")).encode("utf-8"))
    code, v = verb(["run-control", "--stdin"], payload)
    assert code == 2 and v["code"] == "OPERATION_UNKNOWN" and teamrun.load_run(forge, rid)["status"] == "running"
    # gate-create interrupted after the gate landed: same request returns that gate, never a second one
    advance_to_items(env, rid)
    first = teamrun.gate_create(forge, rid, "q", before=["i1"], retry_request="g-req")
    second = teamrun.gate_create(forge, rid, "q", before=["i1"], retry_request="g-req")
    assert first["gate"] == second["gate"] == "g1" and [s["type"] for s in teamrun.load_run(forge, rid)["steps"]].count("gate") == 1


def test_f5_f12_worker_done_recovery_keeps_the_body_and_replay_needs_no_draft(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    body = env.tmp / "body.md"
    body.write_bytes("正文要留著\n".encode("utf-8"))
    real = protocol.write_result
    calls = []

    def crash_once(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("模擬：寫結果檔前中斷")
        return real(*a, **kw)
    monkeypatch.setattr(protocol, "write_result", crash_once)
    argv = ["worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "a", "--summary-found", "b",
            "--summary-left", "c", "--artifacts", art, "--body", body, "--retry-request", "wd-1"]
    code, first = cli(monkeypatch, *argv)
    assert code == 2 and (forge.TASKS / tid / "worker_done_pending.json").exists()
    code, second = cli(monkeypatch, *argv)
    assert code == 0, second
    text = Path(second["result_path"]).read_bytes().decode("utf-8")
    assert text.startswith("正文要留著\n") and protocol.CLOSURE_HEADER in text
    body.unlink()  # the draft is cleaned up; a replay still returns the receipt
    code, third = cli(monkeypatch, *argv)
    assert code == 0 and third["replayed"] is True


def test_f6_unverified_submit_without_a_task_folder_is_proven_not_received(env, monkeypatch):
    def lost(ns):  # no task folder, nothing in 8791: the submit never happened
        print("TASK_ID: task_20261015_080077_editor")
        print("UNVERIFIED_SUBMIT：請看 8791 執行台")
        raise SystemExit(2)
    monkeypatch.setattr(forge, "cmd_assign", lost)
    rid = start_team(env)["run_id"]
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "dispatched" and st["attempts"][0]["outcome"] == "submitting"  # never "unknown"
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.control(forge, rid, "retry", step_id="plan")
    assert exc.value.code == "BAD_STATE"  # still out, cannot be retried
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "failed" and "NOT_RECEIVED_BY_8791" in st["error"] and st["attempts"][0]["outcome"] == "failed"
    code, v = verb(["run-control", "--stdin"], dict(run_id=rid, action="retry", step="plan"))
    assert code == 0 and step(rid, "plan")["status"] == "pending"  # proven absent: no confirm needed


def test_f7_failed_closure_on_an_ended_job_fails_even_while_qc_runs(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, jid = v["task_id"], v["job_id"]
    cli(monkeypatch, "worker-done", "--task", tid, "--outcome", "failed", "--summary-changed", "a", "--summary-found",
        "b", "--summary-left", "還沒做完")
    assert forge_json.judge(forge, tid)[0]["state"] == "accepted"  # still running: not judged yet
    env.write_progress(jid, status="完成", qc_status="驗收中", completion_file_seen=True, result_bytes=10)
    row, detail, _ = forge_json.judge(forge, tid)
    assert row["state"] == "failed" and detail["closure_error"] == "WORKER_REPORTED_FAILED"


def test_f8_status_json_creates_no_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(forge, "BOTS", tmp_path / "nobots")
    monkeypatch.setattr(forge, "TASKS", tmp_path / "notasks")
    code, v = cli(monkeypatch, "status", "--json")
    assert code == 0 and v["runs"] == [] and v["tasks"] == []
    code, v = cli(monkeypatch, "request-show", "--retry-request", "x")
    assert code == 0 and v["state"] == "absent"
    assert not (tmp_path / "nobots").exists() and not (tmp_path / "notasks").exists()


def test_f9_ask_wait0_then_answer_is_read_fresh(env, monkeypatch):
    tid = dispatch_one(env, monkeypatch)["task_id"]
    first = protocol.ask(forge, tid, "顏色？", wait=0, retry_request="a-1")
    assert first["status"] == "pending" and protocol.request_show(forge, "a-1")["state"] == "pending"
    protocol.reply(forge, tid, "q1", "紅")
    later = protocol.ask(forge, tid, "顏色？", wait=60, retry_request="a-1")
    assert later["answer"] == "紅" and protocol.request_show(forge, "a-1")["state"] == "completed"


def test_f10_task_timeline_filters_before_the_limit(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    ref = protocol.task_ref(forge.TASKS / job.task_id)
    ref.update(run_id=rid, step_id="i1")
    (forge.TASKS / job.task_id / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
    for n in range(6):  # noise from other steps of the same tree
        protocol.append_event(forge, "instruct", run_id=rid, task_id="task_other", title="雜訊 %d" % n)
    protocol.instruct(forge, job.task_id, "給 i1 的話")
    code, v = verb(["timeline", "--task", job.task_id, "--limit", "1"])
    assert code == 0 and [e["type"] for e in v["events"]] == ["instruction"]
    code, v = verb(["timeline", "--task", job.task_id, "--since", str(v["events"][0]["seq"])])
    assert [e["text"] for e in v["events"]] == ["給 i1 的話"]


def test_f11_readback_mismatch_is_operation_unknown(env, monkeypatch):
    tid = dispatch_one(env, monkeypatch)["task_id"]

    def bad(path, data):
        raise statestore.StateError("READBACK_MISMATCH: %s" % path)
    monkeypatch.setattr(statestore, "atomic_write", bad)
    code, v = cli(monkeypatch, "instruct", "--task", tid, "--text", "x", "--retry-request", "rb-1")
    assert code == 2 and v["code"] == "OPERATION_UNKNOWN"
    assert any("request-show --retry-request rb-1" in x for x in v["nextSteps"])


def test_f13_closure_record_line_must_name_this_tasks_record(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    cli(monkeypatch, "worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "a",
        "--summary-found", "b", "--summary-left", "c", "--artifacts", art)
    result = Path(protocol.task_ref(forge.TASKS / tid)["result_path"])
    text = result.read_bytes().decode("utf-8")
    record = json.loads((forge.TASKS / tid / "worker_done.json").read_bytes())
    real = forge.TASKS / tid / "worker_done.json"
    assert protocol.check_closure(text, "claude", record, real)["ok"]
    wrong = text.replace("結案紀錄：" + str(real), "結案紀錄：C:\\elsewhere\\worker_done.json")
    assert any("不是本任務" in x for x in protocol.check_closure(wrong, "claude", record, real)["problems"])


def test_f14_pending_step_of_a_paused_run_is_blocked(env):
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle", ["i1"])])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    teamrun.control(forge, rid, "pause")
    by_id = {s["id"]: s["status"] for s in teamrun.protocol_view(forge, rid)["steps"]}
    assert by_id["i1"] == "dispatched" and by_id["i2"] == "blocked" and by_id["integrate"] == "blocked"


def test_f15_question_numbers_have_no_cap():
    assert protocol.QID_RE.fullmatch("q10000") and not protocol.QID_RE.fullmatch("q0")


# ===================================================================== Codex round 2 (驗收_Codex.md 第 2 輪)
def test_r2_1_legacy_run_task_without_run_id_is_found_from_the_runs(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    assert protocol.task_ref(forge.TASKS / job.task_id).get("run_id") is None  # like a job_ref written before WO1
    env.finish(job.job_id, outcome="failed")
    n = len(env.calls)
    code, v = cli(monkeypatch, "dispatch", "footage", "--task", "再做", "--retry-of", job.task_id)
    assert code == 2 and v["code"] == "RUN_TASK_USE_RUN_RETRY" and v["run_id"] == rid and len(env.calls) == n


def test_r2_2_replay_never_vouches_for_a_broken_result(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    argv = ["worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "a", "--summary-found", "b",
            "--summary-left", "c", "--artifacts", art, "--retry-request", "wd-x"]
    code, done = cli(monkeypatch, *argv)
    assert code == 0
    result = Path(done["result_path"])
    text = result.read_bytes().decode("utf-8")
    result.write_bytes(text.replace("摘要-還剩什麼：c\n", "").encode("utf-8"))  # block damaged after the fact
    path = protocol.request_path(forge, "wd-x")
    rec = json.loads(path.read_bytes())
    rec.update(state="pending")
    path.write_bytes(json.dumps(rec).encode("utf-8"))  # as if the receipt never got recorded
    code, again = cli(monkeypatch, *argv)
    assert code == 2 and again["code"] == "OPERATION_UNKNOWN"


def test_r2_3_json_recovery_settles_with_an_audit_row(env, monkeypatch):
    tid = dispatch_one(env, monkeypatch)["task_id"]
    payload = dict(task_id=tid, text="補一句", retry_request="ji-1")
    code, first = verb(["instruct", "--stdin"], payload)
    assert code == 0
    path = protocol.request_path(forge, "ji-1")
    rec = json.loads(path.read_bytes())
    rec.update(state="pending", result=None)
    path.write_bytes(json.dumps(rec).encode("utf-8"))
    code, again = verb(["instruct", "--stdin"], payload)
    assert code == 0 and again["instruction_id"] == "i1" and again["audit_id"] != first["audit_id"]
    assert len(protocol.protocol_state(forge.TASKS / tid)["instructions"]) == 1


def test_r2_4_an_old_rounds_gate_request_never_decides_the_reopened_gate(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    teamrun.gate_create(forge, rid, "可以開始？", before=["i1"])
    teamrun.gate_resolve(forge, rid, "g1", "reject", retry_request="gr-old")
    teamrun.control(forge, rid, "retry", step_id="g1")
    out = teamrun.gate_resolve(forge, rid, "g1", "reject", retry_request="gr-old")
    assert out["superseded"] is True and step(rid, "g1")["status"] == "waiting"


def test_r2_5_json_gate_readback_mismatch_is_operation_unknown(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)

    def bad(path, data):
        raise statestore.StateError("READBACK_MISMATCH: %s" % path)
    monkeypatch.setattr(statestore, "atomic_write", bad)
    code, v = verb(["gate-create", "--stdin"], dict(run_id=rid, question="q", before=["i1"], retry_request="gc-rb"))
    assert code == 2 and v["code"] == "OPERATION_UNKNOWN" and v["retry_request"] == "gc-rb"


def test_r2_6_7_snapshot_filters_by_task_and_recovery_writes_the_receipt(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    ref = protocol.task_ref(forge.TASKS / job.task_id)
    ref.update(run_id=rid, step_id="i1")
    (forge.TASKS / job.task_id / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
    for n in range(30):
        protocol.append_event(forge, "instruct", run_id=rid, task_id="task_other", title="雜訊 %d" % n)
    cli(monkeypatch, "status", "--json", "--task", job.task_id, "--checkpoint", "結案前")
    art = artifact(env)
    real = protocol.write_receipt
    monkeypatch.setattr(protocol, "write_receipt", lambda *a, **k: (_ for _ in ()).throw(OSError("中斷")))
    argv = ["worker-done", "--task", job.task_id, "--outcome", "succeeded", "--summary-changed", "a",
            "--summary-found", "b", "--summary-left", "c", "--artifacts", art, "--retry-request", "wd-rc"]
    assert cli(monkeypatch, *argv)[0] == 2
    monkeypatch.setattr(protocol, "write_receipt", real)
    code, v = cli(monkeypatch, *argv)
    assert code == 0, v
    receipt = protocol.receipt_path(json.loads((forge.TASKS / job.task_id / "worker_done.json").read_bytes()))
    assert receipt.is_file() and json.loads(receipt.read_bytes())["result_sha256_readback"] == v["result_sha256"]
    text = Path(v["result_path"]).read_bytes().decode("utf-8")
    assert "結案收據：" + str(receipt) in text
    snap = json.loads(Path(v["evidence"]["path"]).read_bytes())
    assert [e["type"] for e in snap["timeline"]] == ["instruction", "checkpoint"]


# ===================================================================== Codex round 3 (驗收_Codex.md 第 3 輪)
def test_r3_1_readback_mismatch_in_run_control_add_is_unknown_and_never_redone(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    real = statestore.atomic_write

    def landed_but_unverified(path, data):  # only run.json: the write lands, the read-back check fails
        real(path, data)
        if Path(path).name == "run.json":
            raise statestore.StateError("READBACK_MISMATCH: %s" % path)
    monkeypatch.setattr(statestore, "atomic_write", landed_but_unverified)
    payload = dict(run_id=rid, action="add", to="bot:scout", brief="補查", retry_request="add-1")
    code, v = verb(["run-control", "--stdin"], payload)
    assert code == 2 and v["code"] == "OPERATION_UNKNOWN"
    monkeypatch.setattr(statestore, "atomic_write", real)
    code, v = verb(["run-control", "--stdin"], payload)
    assert code == 2 and v["code"] == "OPERATION_UNKNOWN"
    adds = [s["id"] for s in teamrun.load_run(forge, rid)["steps"] if s["id"].startswith("add")]
    assert adds == ["add1"]  # applied once, never twice


def lost_answer_assign(env, delay_job=False, age_minutes=0):
    """A cmd_assign stand-in that did submit (task folder, job_ref with a submit request id, maybe the 8791 job file)
    but whose answer was lost."""
    def fake(ns):
        n = len(env.calls) + 1
        env.calls.append(ns)
        tid, jid = "task_20261015_09%04d_%s" % (n, ns.bot), "job_20261015_09%04d" % n
        d = forge.TASKS / tid
        d.mkdir(parents=True)
        (d / "task.md").write_bytes((ns.task + "\n").encode("utf-8"))
        srid = "sr_test_%04d" % n
        submitted = (forge.now() - __import__("datetime").timedelta(minutes=age_minutes)).isoformat(timespec="seconds")
        ref = dict(task_id=tid, bot_id=ns.bot, job_id=None, result_path=None, state="unknown", error="UNVERIFIED_SUBMIT",
                   mode="8791", executor="claude", model="sonnet", protocol=2, run_id=ns.run_id, step_id=ns.step_id,
                   attempt_id=ns.attempt_id, submit_request_id=srid, submit_state="submitting", submitted_at=submitted)
        (d / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
        if not delay_job:
            env.write_progress(jid, status="進行中", qc_status="未啟動")
            (env.jobs_dir / (jid + ".job.json")).write_bytes(json.dumps(dict(
                job_id=jid, conclusion="BotForge assign：bot X 執行；來源 manual；送單請求 " + srid,
                result_path=str(env.jobs_dir / (jid + ".result.md")))).encode("utf-8"))
        raise statestore.StateError("READBACK_MISMATCH: job_ref.json")  # the answer is lost after the POST
    return fake


def test_r3_2_lost_submit_answer_is_reconciled_from_the_8791_job_file(env, monkeypatch):
    monkeypatch.setattr(forge, "cmd_assign", lost_answer_assign(env))
    rid = start_team(env)["run_id"]
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "dispatched" and st["task_id"] and st["job_id"] is None
    assert st["attempts"][0]["outcome"] == "submitting" and st["attempts"][0]["task_id"] == st["task_id"]
    teamrun.tick(forge)  # next tick: found by the submit request id
    st = step(rid, "plan")
    assert st["job_id"] == "job_20261015_090001" and st["attempts"][0]["job_id"] == st["job_id"]
    assert st["attempts"][0]["outcome"] == "running" and not st.get("submitting")
    ref = protocol.task_ref(forge.TASKS / st["task_id"])
    assert ref["job_id"] == st["job_id"] and ref["submit_state"] == "reconciled"
    assert "submit_reconciled" in [e["type"] for e in timeline(run_id=rid)]


def test_r3_2b_reconcile_waits_inside_the_window_then_proves_not_received(env, monkeypatch):
    monkeypatch.setattr(forge, "cmd_assign", lost_answer_assign(env, delay_job=True))
    rid = start_team(env)["run_id"]
    teamrun.tick(forge)
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "dispatched" and st["attempts"][0]["outcome"] == "submitting"  # inside 15 minutes: wait
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.control(forge, rid, "retry", step_id="plan")
    assert exc.value.code == "BAD_STATE"
    ref_path = forge.TASKS / st["task_id"] / "job_ref.json"
    ref = json.loads(ref_path.read_bytes())
    ref["submitted_at"] = (forge.now() - __import__("datetime").timedelta(minutes=16)).isoformat(timespec="seconds")
    ref_path.write_bytes(json.dumps(ref).encode("utf-8"))
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "failed" and "NOT_RECEIVED_BY_8791" in st["error"]
    assert json.loads(ref_path.read_bytes())["submit_state"] == "not_received"


def test_r3_2c_task_status_reconciles_a_single_task(env, monkeypatch):
    fake = lost_answer_assign(env)
    ns = __import__("types").SimpleNamespace(bot="footage", task="做事", run_id=None, step_id=None, attempt_id=None)
    with pytest.raises(statestore.StateError):
        fake(ns)
    tid = "task_20261015_090001_footage"
    assert protocol.task_ref(forge.TASKS / tid)["job_id"] is None
    ref = forge.reconcile_submit(tid, write=False)
    assert ref["job_id"] == "job_20261015_090001" and protocol.task_ref(forge.TASKS / tid)["job_id"] is None  # read-only
    forge.reconcile_submit(tid)
    assert protocol.task_ref(forge.TASKS / tid)["job_id"] == "job_20261015_090001"


def test_r3_3_numbers_on_file_and_product_lines_must_match_the_record(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    cli(monkeypatch, "worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "a",
        "--summary-found", "b", "--summary-left", "c", "--artifacts", art)
    real = forge.TASKS / tid / "worker_done.json"
    record = json.loads(real.read_bytes())
    text = Path(record["result_path"]).read_bytes().decode("utf-8")
    assert "產物：%s｜%d｜%s" % (art, art.stat().st_size, record["artifacts"][0]["sha256"]) in text
    assert protocol.check_closure(text, "claude", record, real)["ok"]
    bad = text.replace(record["artifacts"][0]["sha256"], "0" * 64)
    problems = protocol.check_closure(bad, "claude", record, real)["problems"]
    assert any("檔案：" in x for x in problems) and any("產物：" in x for x in problems)


def test_r3_4_gate_resolve_receipt_recovers_after_the_run_is_done(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    teamrun.gate_create(forge, rid, "放行？", before=["i1"])
    teamrun.gate_resolve(forge, rid, "g1", "approve", retry_request="gr-done")
    env.run_until(rid, "done")
    out = teamrun.gate_resolve(forge, rid, "g1", "approve", retry_request="gr-done")
    assert out["decision"] == "approve" and out["status"] == "qc_pass"
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.gate_resolve(forge, rid, "g1", "approve", retry_request="other")
    assert exc.value.code == "BAD_STATE"


def test_r3_5_sibling_folder_with_the_same_prefix_is_outside_the_work_dir(tmp_path):
    work = tmp_path / "uploads"
    other = tmp_path / "uploads_other"
    work.mkdir()
    other.mkdir()
    (other / "p.txt").write_bytes("外面的成品".encode("utf-8"))
    (work / "q.txt").write_bytes(b"inside")
    out = protocol.product_copy(str(other / "p.txt"), work)
    assert out["inside_work_dir"] is False and out["text"] == "外面的成品"
    assert protocol.product_copy(str(work / "q.txt"), work)["inside_work_dir"] is True


# ===================================================================== Codex round 4
def test_r4_1_write_failure_after_the_change_never_redoes_it(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    real = statestore.atomic_write

    def landed_then_locked(path, data):
        real(path, data)
        if Path(path).name == "run.json":
            raise PermissionError("讀回時被別的程式鎖住")
    monkeypatch.setattr(statestore, "atomic_write", landed_then_locked)
    payload = dict(run_id=rid, action="add", to="bot:scout", brief="補查", retry_request="add-2")
    code, v = verb(["run-control", "--stdin"], payload)
    assert code == 2
    monkeypatch.setattr(statestore, "atomic_write", real)
    code, v = verb(["run-control", "--stdin"], payload)
    assert code == 2 and v["code"] == "OPERATION_UNKNOWN"
    assert [s["id"] for s in teamrun.load_run(forge, rid)["steps"] if s["id"].startswith("add")] == ["add1"]


def test_r4_2_broken_numbers_on_a_product_line_are_a_problem():
    text = ("檔案：C:\\a.md｜1｜" + "a" * 64 + "\n" + protocol.CLOSURE_HEADER + "\n結果：succeeded\n摘要-改了什麼：x\n"
            "摘要-發現什麼：y\n摘要-還剩什麼：無\n產物：C:\\a.md｜NaN｜BROKEN\n報告：無\n")
    assert any("格式不對" in x for x in protocol.parse_closure(text)["problems"])


def test_r4_3_replay_without_body_checks_evidence_and_body(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    body = env.tmp / "body.md"
    body.write_bytes("原本的正文\n".encode("utf-8"))
    argv = ["worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "a", "--summary-found", "b",
            "--summary-left", "c", "--artifacts", art, "--body", body, "--retry-request", "wd-r4"]
    code, done = cli(monkeypatch, *argv)
    assert code == 0
    record = json.loads((forge.TASKS / tid / "worker_done.json").read_bytes())
    result = Path(done["result_path"])
    result.write_bytes(result.read_bytes().replace("原本的正文".encode("utf-8"), "被改掉的正文".encode("utf-8")))
    with pytest.raises(forge_json.Reject) as exc:
        protocol.write_result(str(result), record, forge.TASKS / tid / "worker_done.json", None)
    assert exc.value.code == "OPERATION_UNKNOWN" and "正文" in exc.value.message
    result.write_bytes(result.read_bytes().replace("被改掉的正文".encode("utf-8"), "原本的正文".encode("utf-8")))
    protocol.write_result(str(result), record, forge.TASKS / tid / "worker_done.json", None)  # intact again: fine
    Path(record["evidence"]["path"]).unlink()
    with pytest.raises(forge_json.Reject) as exc:
        protocol.write_result(str(result), record, forge.TASKS / tid / "worker_done.json", None)
    assert "協定紀錄檔" in exc.value.message


# ===================================================================== 人工判通過 (run-control action=approve, board ②)
def test_manual_pass_lets_a_failed_step_continue_with_a_recorded_reason(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    env.finish(job.job_id, "成果在這\n", outcome="fail2")  # QC: 兩驗不過, the result file exists
    teamrun.tick(forge)
    assert teamrun.load_run(forge, rid)["status"] == "paused"
    code, v = verb(["run-control", "--stdin"], dict(run_id=rid, action="approve", step="i1"))
    assert code == 2 and v["code"] == "BAD_ARG"  # a reason is required
    code, v = verb(["run-control", "--stdin"], dict(run_id=rid, action="approve", step="integrate", brief="x"))
    assert code == 2 and v["code"] == "BAD_STATE"  # only failed steps
    code, v = verb(["run-control", "--stdin"], dict(run_id=rid, action="approve", step="i1", brief="Operator看過成品可用"))
    assert code == 0 and v["status"] == "running"
    st = step(rid, "i1")
    assert st["status"] == "qc_pass" and st["manual_pass"]["reason"] == "Operator看過成品可用"
    assert st["manual_pass"]["by"] == "web" and "兩驗不過" in st["manual_pass"]["previous_error"]
    assert st["attempts"][-1]["manual_pass"] is True and st["result_path"] == str(job.result)
    done = env.run_until(rid, "done")
    integ = [j for j in env.jobs.values() if j.step_id == "integrate"][0]
    assert any(n.endswith("_i1_result.md") for n in integ.attach_texts) and done["status"] == "done"
    ev = [e for e in timeline(run_id=rid) if e["type"] == "run_control" and e["data"].get("action") == "approve"]
    assert ev and "人工判通過" in ev[0]["title"]


# ===================================================================== agent-launch / agent-list (看板「開 agent 格」)
def test_agent_launch_builds_a_noninteractive_command_and_starts_hidden(env, monkeypatch):
    import agents
    started = []

    class Proc:
        pid = 4242

    def fake_popen(argv, **kw):
        started.append((argv, kw))
        return Proc()
    monkeypatch.setattr(agents, "Popen", fake_popen)
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: pid == 4242)
    # the fake pid must not be looked up on the host: _process_started asks Windows for the real creation time of
    # pid 4242 (a real process on this machine, created long after the frozen test clock), and the reused-pid guard
    # would then rightly reject our own record. Same stub as test_r11_agent_records_and_states below.
    monkeypatch.setattr(agents, "_process_started", lambda pid: None)
    # tool registry stand-in: the host need not have claude/codex/pythonw/hiddenrun installed
    import toolpath
    fake_bin = env.tmp / "bin"
    monkeypatch.setattr(toolpath, "resolve",
                        lambda name: fake_bin / ({"hiddenrun": "hiddenrun.pyw"}.get(name) or name + ".exe"))
    ask = env.tmp / "router" / "ask.py"  # stand-in for the external LLM router entry used by engine:<model>
    ask.parent.mkdir(parents=True, exist_ok=True)
    ask.write_bytes(b"")
    monkeypatch.setenv("BOTFORGE_LLM_ROUTER_ASK", str(ask))
    code, v = cli(monkeypatch, "agent-launch", "--bot", "footage")
    assert code == 2 and v["code"] == "PROMPT_REQUIRED" and any("--prompt" in x for x in v["nextSteps"])
    code, v = cli(monkeypatch, "agent-launch", "--bot", "footage", "--prompt", "列出工作目錄的檔案")
    assert code == 0 and v["started"] is False and not started
    argv = v["launch_cmd"]
    assert argv[0].lower().endswith("claude.exe") and argv[1:3] == ["-p", "列出工作目錄的檔案"]
    assert "--dangerously-skip-permissions" in argv and v["workdir"] == str(forge.BOTS / "footage" / "uploads")
    assert v["pane_key"].startswith("pane_") and v["log_path"].endswith("agent.log")
    rec = json.loads((forge.TASKS / v["task_id"] / "agent.json").read_bytes())
    assert rec["kind"] == "agent" and rec["env"]["MYBOTS_PANE_KEY"] == v["pane_key"]
    pfile = env.tmp / "prompt.txt"
    pfile.write_bytes("從檔案來的任務".encode("utf-8"))
    # the test clock is frozen: one task folder per bot per second, so use other bots
    code, v2 = verb(["agent-launch", "--stdin"], dict(bot="subtitle", engine="codex", model="gpt-6.1-sol",
                                                      prompt="@" + str(pfile), start=True))
    assert code == 0 and v2["started"] is True and v2["runner_pid"] == 4242 and v2["audit_id"]
    runner, kw = started[0]
    assert runner[0].lower().endswith("pythonw.exe") and runner[1] == "-I" and runner[2].lower().endswith("hiddenrun.pyw")
    assert runner[4].endswith("agents.py") and runner[5:] == ["run", str(forge.TASKS / v2["task_id"])]
    assert kw["creationflags"] & agents.CREATE_NO_WINDOW and not kw["creationflags"] & 0x00000010  # no new console
    assert kw["env"]["MYBOTS_PANE_KEY"] == v2["pane_key"] and kw["env"]["MYBOTS_BOT"] == "subtitle"
    assert v2["launch_cmd"][1] == "exec" and v2["launch_cmd"][-1] == "從檔案來的任務"
    code, v3 = verb(["agent-launch", "--stdin"], dict(bot="highlight", engine="engine:pcs_local", prompt="hi"))
    assert code == 0 and v3["launch_cmd"][1].endswith("ask.py") and v3["engine"] == "engine:pcs_local"
    code, listed = cli(monkeypatch, "agent-list")
    by_key = {a["pane_key"]: a for a in listed["agents"]}
    assert by_key[v2["pane_key"]]["alive"] is True and by_key[v2["pane_key"]]["state"] == "running"
    assert by_key[v["pane_key"]]["state"] == "not_started"
    code, bad = cli(monkeypatch, "agent-launch", "--bot", "editor", "--prompt", "x", "--model", "claude-fable-5-1")
    assert code == 2 and bad["code"] == "BAD_ARG"


def test_agent_list_refuses_a_pid_that_was_reused_after_our_own_start_stamp(env, monkeypatch):
    """The reused-pid guard stays: a pid created after our stamp is not ours (host lookup is real here)."""
    import agents
    code, v = cli(monkeypatch, "agent-launch", "--bot", "footage", "--prompt", "做一件事")
    d = forge.TASKS / v["task_id"]
    rec = json.loads((d / "agent.json").read_bytes())
    rec.update(started=True, runner_pid=4242, started_at="2026-10-15T08:32:00+08:00")
    (d / "agent.json").write_bytes(json.dumps(rec).encode("utf-8"))
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(agents, "_process_started", lambda pid: datetime(2026, 11, 13, 5, 12, 1, tzinfo=timezone.utc))
    code, listed = cli(monkeypatch, "agent-list")
    a = [x for x in listed["agents"] if x["pane_key"] == v["pane_key"]][0]
    assert a["runner_alive"] is False and a["alive"] is False and a["state"] == "lost"
    monkeypatch.setattr(agents, "_process_started", lambda pid: datetime(2026, 10, 15, 0, 30, tzinfo=timezone.utc))
    code, listed = cli(monkeypatch, "agent-list")
    a = [x for x in listed["agents"] if x["pane_key"] == v["pane_key"]][0]
    assert a["runner_alive"] is True and a["alive"] is True and a["state"] == "running"


def test_agent_runner_logs_output_and_records_the_exit_code(env, monkeypatch):
    import agents
    code, v = cli(monkeypatch, "agent-launch", "--bot", "footage", "--prompt", "做一件事")
    d = forge.TASKS / v["task_id"]

    class Child:
        pid = 777

        def __init__(self, argv, stdout=None, creationflags=0, **kw):
            assert creationflags & agents.CREATE_NO_WINDOW
            stdout.write("引擎輸出一行\n".encode("utf-8"))

        def wait(self):
            return 3
    assert agents.run_agent(str(d), popen=Child) == 3
    rec = json.loads((d / "agent.json").read_bytes())
    assert rec["pid"] == 777 and rec["exit_code"] == 3 and rec["ended_at"]
    log = (d / "agent.log").read_bytes().decode("utf-8")
    assert "引擎輸出一行" in log and "exit 3" in log
    code, listed = cli(monkeypatch, "agent-list")
    assert [a["state"] for a in listed["agents"] if a["pane_key"] == v["pane_key"]] == ["exited"]


# ===================================================================== Codex round 5
def test_r5_1_permission_error_after_an_accepted_submit_keeps_the_job(env, monkeypatch):
    real_fake = env.fake_assign

    def accepted_then_locked(ns):
        real_fake(ns)
        tid = sorted(p.name for p in forge.TASKS.iterdir())[-1]
        ref_path = forge.TASKS / tid / "job_ref.json"
        ref = json.loads(ref_path.read_bytes())
        ref.update(run_id=ns.run_id, attempt_id=ns.attempt_id, submit_state="accepted")
        ref_path.write_bytes(json.dumps(ref).encode("utf-8"))
        raise PermissionError("讀回時被鎖住")
    monkeypatch.setattr(forge, "cmd_assign", accepted_then_locked)
    rid = start_team(env)["run_id"]
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "dispatched" and st["job_id"] == "job_20261015_080001"
    assert st["attempts"][0]["outcome"] == "running" and st["attempts"][0]["job_id"] == st["job_id"]
    with pytest.raises(forge_json.Reject):
        teamrun.control(forge, rid, "retry", step_id="plan")  # the job is out: no blind re-dispatch


def test_r5_2_a_failed_or_partial_look_never_concludes_not_received(env, monkeypatch):
    monkeypatch.setattr(forge, "cmd_assign", lost_answer_assign(env, delay_job=True, age_minutes=20))
    rid = start_team(env)["run_id"]
    teamrun.tick(forge)
    (env.jobs_dir / "job_20261015_083000.job.json").write_bytes(b"{broken")  # unreadable job file in range
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "dispatched" and st["attempts"][0]["outcome"] == "submitting"
    ref_path = forge.TASKS / st["task_id"] / "job_ref.json"
    good = ref_path.read_bytes()
    ref_path.write_bytes(b"{not json")  # job_ref unreadable for a moment
    teamrun.tick(forge)
    assert step(rid, "plan")["status"] == "dispatched"
    ref_path.write_bytes(good)
    (env.jobs_dir / "job_20261015_083000.job.json").write_bytes(b"{}")
    teamrun.tick(forge)  # complete look, past the window, nothing found: now it is proven
    assert step(rid, "plan")["status"] == "failed" and "NOT_RECEIVED_BY_8791" in step(rid, "plan")["error"]


def test_r5_3_replay_without_body_on_the_first_closure_still_checks_the_body(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    result = Path(protocol.task_ref(forge.TASKS / tid)["result_path"])
    result.write_bytes("既有正文\n".encode("utf-8"))
    code, done = cli(monkeypatch, "worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "a",
                     "--summary-found", "b", "--summary-left", "c", "--artifacts", art, "--retry-request", "wd-nb")
    assert code == 0
    record = json.loads((forge.TASKS / tid / "worker_done.json").read_bytes())
    assert record["evidence_body"]["from_body"] is False and record["evidence_body"]["core_sha256"]
    protocol.write_result(str(result), record, forge.TASKS / tid / "worker_done.json", None)  # intact: fine
    result.write_bytes(result.read_bytes().replace("既有正文".encode("utf-8"), "改壞的正文".encode("utf-8")))
    with pytest.raises(forge_json.Reject) as exc:
        protocol.write_result(str(result), record, forge.TASKS / tid / "worker_done.json", None)
    assert exc.value.code == "OPERATION_UNKNOWN"


def test_r5_4_manual_pass_and_done_need_a_readable_result(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    env.finish(job.job_id, outcome="failed")  # no result file was written
    teamrun.tick(forge)
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.control(forge, rid, "approve", step_id="i1", brief="看過了")
    assert exc.value.code == "BAD_STATE" and "結果檔" in exc.value.message
    teamrun.control(forge, rid, "skip", step_id="i1")
    path = teamrun.run_file(forge, rid)
    run = json.loads(path.read_bytes())
    integ = [st for st in run["steps"] if st["id"] == "integrate"][0]
    integ.update(status="qc_pass", result_path=str(env.tmp / "art" / "never_written.md"))  # passed, file gone
    path.write_bytes(json.dumps(run, ensure_ascii=False).encode("utf-8"))
    teamrun.tick(forge)
    cur = teamrun.load_run(forge, rid)
    assert cur["status"] == "paused" and "最終成果讀不到" in cur["pause_reason"]


# ===================================================================== Codex round 6
def test_r6_1_unreadable_ref_after_submit_is_matched_by_the_attempts_own_request_id(env, monkeypatch):
    seen = {}

    def accepted_ref_unreadable(ns):
        d = forge.TASKS / ns.task_id  # teamrun named the task before the call
        d.mkdir(parents=True)
        (d / "job_ref.json").write_bytes(b"{locked")  # exists, cannot be read
        jid = "job_20261015_083300"
        (env.jobs_dir / (jid + ".job.json")).write_bytes(json.dumps(dict(
            job_id=jid, conclusion="BotForge assign；送單請求 " + ns.submit_request_id)).encode("utf-8"))
        env.write_progress(jid, status="進行中", qc_status="未啟動")
        seen["srid"] = ns.submit_request_id
        raise PermissionError("讀回被拒")
    monkeypatch.setattr(forge, "cmd_assign", accepted_ref_unreadable)
    rid = start_team(env)["run_id"]
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "dispatched" and st["attempts"][0]["outcome"] == "submitting"
    assert st["attempts"][0]["submit_request_id"] == seen["srid"] and st["task_id"] == st["attempts"][0]["planned_task_id"]
    with pytest.raises(forge_json.Reject):
        teamrun.control(forge, rid, "retry", step_id="plan")
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["job_id"] == "job_20261015_083300" and st["attempts"][0]["outcome"] == "running"


def test_r6_2_first_write_recovery_checks_the_body_even_without_a_marker(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    result = Path(protocol.task_ref(forge.TASKS / tid)["result_path"])
    result.write_bytes("原始正文\n".encode("utf-8"))
    real = protocol.write_result
    calls = []

    def crash_first(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("寫結案區塊前中斷")
        return real(*a, **kw)
    monkeypatch.setattr(protocol, "write_result", crash_first)
    argv = ["worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "a", "--summary-found", "b",
            "--summary-left", "c", "--artifacts", art, "--retry-request", "wd-r6"]
    assert cli(monkeypatch, *argv)[0] == 2
    result.write_bytes("被換掉的正文\n".encode("utf-8"))
    code, v2 = cli(monkeypatch, *argv)
    assert code == 2 and v2["code"] == "OPERATION_UNKNOWN"
    assert protocol.CLOSURE_HEADER not in result.read_bytes().decode("utf-8")  # no block, no receipt for it


def test_r6_3_a_result_that_stats_but_does_not_read_is_not_readable(env, monkeypatch, tmp_path):
    target = tmp_path / "result.md"
    target.write_bytes(b"x")
    real = Path.read_bytes

    def refuse(self):
        if self == target:
            raise PermissionError("拒絕讀取")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert target.is_file() and teamrun.readable(target) is False


# ===================================================================== Codex round 7: write-ahead before the POST
def test_r7_attempt_and_count_are_on_disk_before_cmd_assign_runs(env, monkeypatch):
    seen = {}
    real = env.fake_assign

    def look_then_crash(ns):
        on_disk = json.loads(teamrun.run_file(forge, ns.run_id).read_bytes())
        st = [x for x in on_disk["steps"] if x["id"] == ns.step_id][0]
        seen.update(dispatched=on_disk["dispatched"], attempts=st["attempts"], status=st["status"])
        real(ns)
        raise KeyboardInterrupt("推進器在 8791 受理後被砍")
    monkeypatch.setattr(forge, "cmd_assign", look_then_crash)
    rid = start_team(env)["run_id"]
    with pytest.raises(KeyboardInterrupt):
        teamrun.tick(forge)
    assert seen["dispatched"] == 1 and seen["status"] == "dispatched"
    assert seen["attempts"][0]["outcome"] == "submitting" and seen["attempts"][0]["submit_request_id"]
    monkeypatch.setattr(forge, "cmd_assign", real)
    teamrun.tick(forge)  # restart: the saved attempt is reconciled, never re-sent with a new request
    cur = teamrun.load_run(forge, rid)
    assert cur["dispatched"] == 1 and len(teamrun.step_by_id(cur, "plan")["attempts"]) == 1
    assert len(env.calls) == 1


# ===================================================================== Codex round 8
def test_r8_interrupt_before_the_submit_intent_is_not_received_and_retryable(env, monkeypatch):
    def stopped_before_post(ns):
        d = forge.TASKS / ns.task_id
        d.mkdir(parents=True)
        ref = dict(task_id=ns.task_id, bot_id=ns.bot, job_id=None, state="failed", run_id=ns.run_id,
                   step_id=ns.step_id, attempt_id=ns.attempt_id, submit_request_id=ns.submit_request_id,
                   submitted_at=None)  # no submit_state: the POST never happened
        (d / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
        raise KeyboardInterrupt("砍在受保護基線那一步")
    monkeypatch.setattr(forge, "cmd_assign", stopped_before_post)
    rid = start_team(env)["run_id"]
    with pytest.raises(KeyboardInterrupt):
        teamrun.tick(forge)
    monkeypatch.setattr(forge, "cmd_assign", env.fake_assign)
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "failed" and "NOT_RECEIVED_BY_8791" in st["error"]
    code, v = verb(["run-control", "--stdin"], dict(run_id=rid, action="retry", step="plan"))
    assert code == 0 and step(rid, "plan")["status"] == "pending"


def test_r8_intent_without_time_uses_the_attempt_time(env):
    import datetime as dt
    tid = "task_20261015_083000_footage"
    d = forge.TASKS / tid
    d.mkdir(parents=True)
    ref = dict(task_id=tid, bot_id="footage", job_id=None, submit_request_id="sr_x", submit_state="submitting",
               submitted_at=None)
    (d / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
    assert forge.reconcile_submit(tid)["submit_state"] == "submitting"  # no time at all: keep waiting
    old = (forge.now() - dt.timedelta(minutes=20)).isoformat(timespec="seconds")
    assert forge.reconcile_submit(tid, fallback_since=old)["submit_state"] == "not_received"


# ===================================================================== Codex round 9
def test_r9_1_folder_without_its_first_receipt_is_not_received(env, monkeypatch):
    def stopped_after_mkdir(ns):
        (forge.TASKS / ns.task_id).mkdir(parents=True)  # no job_ref.json yet
        raise KeyboardInterrupt("砍在第一次寫收據之前")
    monkeypatch.setattr(forge, "cmd_assign", stopped_after_mkdir)
    rid = start_team(env)["run_id"]
    with pytest.raises(KeyboardInterrupt):
        teamrun.tick(forge)
    monkeypatch.setattr(forge, "cmd_assign", env.fake_assign)
    teamrun.tick(forge)
    st = step(rid, "plan")
    assert st["status"] == "failed" and "NOT_RECEIVED_BY_8791" in st["error"]


def test_r9_2_a_persisted_409_refusal_undoes_the_reservation_after_a_crash(env, monkeypatch):
    def refused_then_crash(ns):
        d = forge.TASKS / ns.task_id
        d.mkdir(parents=True)
        ref = dict(task_id=ns.task_id, bot_id=ns.bot, job_id=None, state="failed", error="FUSION_HTTP_ERROR",
                   run_id=ns.run_id, step_id=ns.step_id, attempt_id=ns.attempt_id,
                   submit_request_id=ns.submit_request_id, submit_state="refused", submit_http_status=409,
                   submitted_at=forge.now().isoformat(timespec="seconds"))
        (d / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
        raise KeyboardInterrupt("8791 回 409 之後被砍")
    monkeypatch.setattr(forge, "cmd_assign", refused_then_crash)
    rid = start_team(env)["run_id"]
    with pytest.raises(KeyboardInterrupt):
        teamrun.tick(forge)
    monkeypatch.setattr(forge, "cmd_assign", env.fake_assign)
    teamrun.tick(forge)  # recovery: reservation undone, step pending again
    cur = teamrun.load_run(forge, rid)
    st = teamrun.step_by_id(cur, "plan")
    assert cur["dispatched"] in (0, 1) and st["status"] in ("pending", "dispatched")
    teamrun.tick(forge)
    cur = teamrun.load_run(forge, rid)
    st = teamrun.step_by_id(cur, "plan")
    assert st["status"] == "dispatched" and cur["dispatched"] == 1 and len(st["attempts"]) == 1 and len(env.calls) == 1


def test_r9_2b_other_persisted_refusals_fail_the_step_and_allow_retry(env, monkeypatch):
    def refused_400(ns):
        d = forge.TASKS / ns.task_id
        d.mkdir(parents=True)
        ref = dict(task_id=ns.task_id, bot_id=ns.bot, job_id=None, state="failed", error="FUSION_HTTP_ERROR",
                   run_id=ns.run_id, step_id=ns.step_id, attempt_id=ns.attempt_id,
                   submit_request_id=ns.submit_request_id, submit_state="refused", submit_http_status=400,
                   submitted_at=forge.now().isoformat(timespec="seconds"))
        (d / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
        raise KeyboardInterrupt("400 之後被砍")
    monkeypatch.setattr(forge, "cmd_assign", refused_400)
    rid = start_team(env)["run_id"]
    with pytest.raises(KeyboardInterrupt):
        teamrun.tick(forge)
    monkeypatch.setattr(forge, "cmd_assign", env.fake_assign)
    teamrun.tick(forge)
    assert step(rid, "plan")["status"] == "failed" and "拒收" in step(rid, "plan")["error"]
    code, v = verb(["run-control", "--stdin"], dict(run_id=rid, action="retry", step="plan"))
    assert code == 0


# ===================================================================== Codex round 11 (agent-launch)
def test_r11_agent_records_and_states(env, monkeypatch, tmp_path):
    import agents
    code, v = cli(monkeypatch, "agent-launch", "--bot", "footage", "--prompt", "做一件事")
    d = forge.TASKS / v["task_id"]
    good = (d / "agent.json").read_bytes()
    # a record that cannot be read is never replaced by an empty one
    (d / "agent.json").write_bytes(b"{broken")
    monkeypatch.setattr(agents.time, "sleep", lambda s: None)
    with pytest.raises(statestore.StateError):
        agents._merge(d / "agent.json", dict(pid=1))
    assert (d / "agent.json").read_bytes() == b"{broken"
    agents._record(d, dict(exit_code=5, ended_at="2026-10-15T08:40:00+08:00"))  # runner falls back to the side file
    (d / "agent.json").write_bytes(good)
    rec = json.loads(good)
    rec.update(started=True, runner_pid=999999, pid=999998)
    (d / "agent.json").write_bytes(json.dumps(rec).encode("utf-8"))
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: True)  # pids look alive (reused) ...
    code, listed = cli(monkeypatch, "agent-list")
    a = [x for x in listed["agents"] if x["pane_key"] == v["pane_key"]][0]
    assert a["state"] == "exited" and a["exit_code"] == 5  # ... but the finished record wins
    (d / "agent.exit.json").unlink()
    monkeypatch.setattr(statestore, "pid_alive", lambda pid: pid == 999998)  # runner gone, engine alive
    monkeypatch.setattr(agents, "_process_started", lambda pid: None)
    code, listed = cli(monkeypatch, "agent-list")
    a = [x for x in listed["agents"] if x["pane_key"] == v["pane_key"]][0]
    assert a["state"] == "lost" and a["engine_alive"] is True and a["runner_alive"] is False


def test_r11_agent_list_scans_everything_and_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(forge, "BOTS", tmp_path / "nobots")
    monkeypatch.setattr(forge, "TASKS", tmp_path / "notasks")
    code, v = cli(monkeypatch, "agent-list")
    assert code == 0 and v["agents"] == [] and not (tmp_path / "nobots").exists() and not (tmp_path / "notasks").exists()


def test_r12_runner_registers_itself_and_never_stops_supervising(env, monkeypatch):
    import agents
    code, v = cli(monkeypatch, "agent-launch", "--bot", "footage", "--prompt", "做一件事")  # launcher never started it
    d = forge.TASKS / v["task_id"]
    waited = []

    class Child:
        pid = 778

        def __init__(self, argv, stdout=None, **kw):
            pass

        def wait(self):
            waited.append(1)
            return 0
    real_merge = agents._merge
    calls = []

    def flaky_merge(path, fields, tries=5):
        calls.append(fields)
        if "pid" in fields:
            raise statestore.StateError("AGENT_RECORD_UNWRITABLE")
        return real_merge(path, fields, tries)
    monkeypatch.setattr(agents, "_merge", flaky_merge)
    real_write = Path.write_bytes

    def no_side(self, data):
        if self.name == "agent.exit.json":
            raise PermissionError("旁檔也寫不進去")
        return real_write(self, data)
    monkeypatch.setattr(Path, "write_bytes", no_side)
    assert agents.run_agent(str(d), popen=Child) == 0 and waited == [1]  # kept supervising, exit recorded
    rec = json.loads((d / "agent.json").read_bytes())
    assert rec["started"] is True and rec["runner_pid"] and rec["exit_code"] == 0
    assert "engine pid 778" in (d / "agent.log").read_bytes().decode("utf-8")
