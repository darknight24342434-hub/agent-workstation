"""WO1 (2026-10-19) offline tests: the Orca-style agent protocol copied into the MyBots back end.

dispatch / worker-done / ask / reply / instruct / gate-create / gate-resolve / status --json / request-show, the result
contract v2 (closure block), attempts[], --retry-request idempotency, nextSteps on refusals and timeline.jsonl.
No network, no 8791: forge.cmd_assign is the fake from test_wu8a_teamrun.Env (task folder, job_ref, progress file).
"""
import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import forge_json
import protocol
import teamrun
from test_wu8a_teamrun import Env, chief_plan, item, start_team, step, team_plan, verb  # noqa: F401

EVENT_KEYS = {"v", "seq", "ts", "event_id", "type", "root_run_id", "run_id", "step_id", "attempt_id", "task_id",
              "job_id", "actor", "to", "title", "text", "data", "retry_request"}


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    return Env(tmp_path, monkeypatch)


def cli(monkeypatch, *argv):
    """forge.py <argv> as the bot would run it: exactly one JSON document on stdout."""
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="")
    monkeypatch.setattr(sys, "argv", ["forge.py"] + [str(x) for x in argv])
    saved = sys.stdout
    sys.stdout = out
    try:
        try:
            code = forge.main()
        except SystemExit as exc:
            code = exc.code
    finally:
        sys.stdout = saved
    out.flush()
    raw = out.buffer.getvalue()
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1, raw[:300]
    value = json.loads(raw.decode("utf-8"))
    if code != 0:
        assert value["ok"] is False and isinstance(value["nextSteps"], list) and value["nextSteps"], value
        assert all(isinstance(x, str) and x for x in value["nextSteps"])
    return code, value


def dispatch_one(env, monkeypatch, bot="footage", task="做一份測試成果"):
    code, v = cli(monkeypatch, "dispatch", bot, "--task", task)
    assert code == 0 and v["ok"] and v["state"] == "accepted", v
    return v


def artifact(env, name="成果.md", text="成果內容"):
    path = env.tmp / "art" / name
    path.write_bytes(text.encode("utf-8"))
    return path


def timeline(run_id=None, task_id=None):
    path = protocol.timeline_file(forge, run_id=run_id, task_id=task_id)
    return [json.loads(x) for x in path.read_bytes().decode("utf-8").splitlines()] if path.exists() else []


def advance_to_items(env, run_id):
    for _ in range(6):
        env.cycle()
        if teamrun.load_run(forge, run_id)["items"] is not None:
            return teamrun.load_run(forge, run_id)
    pytest.fail("plan never parsed")


# ===================================================================== dispatch (= assign)
def test_dispatch_is_assign_with_json_receipt_and_attempt(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    assert v["task_id"].endswith("_footage") and v["job_id"] and v["attempt_id"] == v["task_id"]
    assert v["retry_of"] is None and len(env.calls) == 1 and env.calls[0].task == "做一份測試成果"
    assert env.calls[0].audit_extra == {"source": "cli-dispatch"}
    code, bad = cli(monkeypatch, "dispatch", "--task", "x")
    assert code == 2 and bad["code"] == "BAD_ARG" and len(env.calls) == 1


def test_dispatch_retry_request_replays_without_a_second_job(env, monkeypatch):
    code, first = cli(monkeypatch, "dispatch", "footage", "--task", "做事", "--retry-request", "d-1")
    assert code == 0
    code, again = cli(monkeypatch, "dispatch", "footage", "--task", "做事", "--retry-request", "d-1")
    assert code == 0 and again["replayed"] is True and again["task_id"] == first["task_id"] and len(env.calls) == 1
    code, clash = cli(monkeypatch, "dispatch", "footage", "--task", "別的事", "--retry-request", "d-1")
    assert code == 2 and clash["code"] == "RETRY_REQUEST_CONFLICT" and len(env.calls) == 1
    code, shown = cli(monkeypatch, "request-show", "--retry-request", "d-1")
    assert code == 0 and shown["state"] == "completed" and shown["result"]["task_id"] == first["task_id"]
    code, absent = cli(monkeypatch, "request-show", "--retry-request", "never-sent")
    assert code == 0 and absent["state"] == "absent" and "不代表沒發生" in absent["note"]


def test_dispatch_pending_request_is_never_replayed_blind(env, monkeypatch):
    path = protocol.request_path(forge, "d-lost")
    path.parent.mkdir(parents=True, exist_ok=True)
    args = dict(bot="footage", task="做事", attach=[], retry_of=None, step_limit=60, token_limit=600000)
    path.write_bytes(json.dumps(dict(retry_request="d-lost", verb="dispatch", digest=protocol.digest(args),
                                     state="pending")).encode("utf-8"))
    code, v = cli(monkeypatch, "dispatch", "footage", "--task", "做事", "--retry-request", "d-lost")
    assert code == 2 and v["code"] == "OPERATION_UNKNOWN" and not env.calls
    assert any("request-show --retry-request d-lost" in x for x in v["nextSteps"])


def test_dispatch_retry_of_must_name_a_failed_attempt(env, monkeypatch):
    first = dispatch_one(env, monkeypatch)
    code, v = cli(monkeypatch, "dispatch", "footage", "--task", "再做", "--retry-of", first["task_id"])
    assert code == 2 and v["code"] == "TASK_NOT_STARTABLE" and v["data"]["retryOf"] == first["task_id"]
    env.finish(first["job_id"], outcome="failed")
    code, v = cli(monkeypatch, "dispatch", "footage", "--task", "再做", "--retry-of", first["task_id"])
    assert code == 0 and v["retry_of"] == first["task_id"] and env.calls[-1].retry_of == first["task_id"]
    code, v = cli(monkeypatch, "dispatch", "footage", "--task", "x", "--retry-of", "task_20261015_089999_footage")
    assert code == 2 and v["code"] == "NOT_FOUND"


# ===================================================================== worker-done and the result contract
def test_worker_done_writes_body_and_closure_once(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, art = v["task_id"], artifact(env)
    body = env.tmp / "body.md"
    body.write_bytes("成果正文\n驗證：讀回一致\n".encode("utf-8"))
    argv = ["worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "寫了成果檔",
            "--summary-found", "沒有問題", "--summary-left", "無", "--artifacts", art, "--body", body,
            "--retry-request", tid + "-done"]
    code, done = cli(monkeypatch, *argv)
    assert code == 0 and done["outcome"] == "succeeded" and done["result_written"] and done["result_sha256"]
    result = Path(done["result_path"])
    text = result.read_bytes().decode("utf-8")
    assert text.startswith("成果正文\n驗證：讀回一致\n") and protocol.CLOSURE_HEADER in text
    assert "結案紀錄：" + str(forge.TASKS / tid / "worker_done.json") in text
    entries, issue = forge.artifact_manifest(text, result)
    record = json.loads((forge.TASKS / tid / "worker_done.json").read_bytes())
    evidence = record["evidence"]
    assert issue is None and entries == [protocol.artifact_record(str(art)), evidence]
    assert Path(evidence["path"]).parent == forge.BOTS / "footage" / "uploads"  # where the QC framework can read it
    assert "協定紀錄：" + evidence["path"] in text and forge.verify_artifacts(entries)
    snap = json.loads(Path(evidence["path"]).read_bytes())
    copy = snap["product_copies"][0]  # product outside the work dir: copied for QC with its hash
    assert copy["text"] == "成果內容" and copy["inside_work_dir"] is False and copy["sha256"] == entries[0]["sha256"]
    assert snap["worker_done"]["outcome"] == "succeeded" and snap["body"]["sha256"] == hashlib.sha256(body.read_bytes()).hexdigest()
    checked = protocol.check_closure(text, "claude", record)
    assert checked["ok"], checked["problems"]
    # once only: a second report is refused, the same retry-request replays the receipt
    code, again = cli(monkeypatch, *argv)
    assert code == 0 and again["replayed"] is True
    code, twice = cli(monkeypatch, *argv[:-2])
    assert code == 2 and twice["code"] == "WORKER_DONE_ALREADY_SENT" and twice["task_id"] == tid
    assert any("status --json --task %s" % tid in x for x in twice["nextSteps"])
    assert result.read_bytes().decode("utf-8") == text  # nothing appended twice
    events = [e for e in timeline(task_id=tid) if e["type"] == "worker_done"]
    assert len(events) == 1 and events[0]["data"]["outcome"] == "succeeded" and set(events[0]) == EVENT_KEYS
    assert any(r.get("action") == "worker-done" for r in map(json.loads, forge.CEO_LOG.read_text("utf-8").splitlines()))


def test_qc_redo_allows_one_revision_per_round_and_checkpoints_leave_a_trace(env, monkeypatch):
    v = dispatch_one(env, monkeypatch)
    tid, jid, art = v["task_id"], v["job_id"], artifact(env)
    code, s = cli(monkeypatch, "status", "--json", "--task", tid, "--checkpoint", "結案前")
    assert code == 0 and s["task"]["task_id"] == tid
    body = env.tmp / "body.md"
    body.write_bytes("第一版正文\n".encode("utf-8"))
    base = ["worker-done", "--task", tid, "--outcome", "succeeded", "--summary-changed", "寫了檔", "--summary-found",
            "無", "--summary-left", "無", "--artifacts", art, "--body", body]
    assert cli(monkeypatch, *base, "--retry-request", tid + "-done")[0] == 0
    env.write_progress(jid, status="完成", qc_status="FAIL 重做中", qc_round=1)
    body.write_bytes("第二版正文（照品管意見補證）\n".encode("utf-8"))
    code, r2 = cli(monkeypatch, *base[:8], "補了證據", *base[9:], "--retry-request", tid + "-done-r2")
    assert code == 0 and r2["revision"] == 2 and r2["evidence"]["path"].endswith("_r2.json")
    code, r3 = cli(monkeypatch, *base, "--retry-request", tid + "-done-r3")  # same QC round: no second revision
    assert code == 2 and r3["code"] == "WORKER_DONE_ALREADY_SENT"
    text = Path(r2["result_path"]).read_bytes().decode("utf-8")
    assert text.startswith("第二版正文") and text.count(protocol.CLOSURE_HEADER) == 1
    record = json.loads((forge.TASKS / tid / "worker_done.json").read_bytes())
    assert record["revision"] == 2 and record["qc_round"] == 1 and record["previous"][0]["summary"]["changed"] == "寫了檔"
    assert protocol.check_closure(text, "claude", record)["ok"]
    kinds = [e["type"] for e in timeline(task_id=tid)]
    assert kinds == ["checkpoint", "worker_done", "worker_done"]
    snap = json.loads(Path(r2["evidence"]["path"]).read_bytes())
    assert [e["type"] for e in snap["timeline"]] == ["checkpoint", "worker_done"]  # evidence carries the checks
    receipt = json.loads(Path(r2["evidence"]["path"]).with_name("_protocol_receipt_%s_r2.json" % tid).read_bytes())
    assert receipt["ok"] is True and receipt["result_sha256_readback"] == r2["result_sha256"]
    assert receipt["result_sha256_readback"] == hashlib.sha256(Path(r2["result_path"]).read_bytes()).hexdigest()


def test_worker_done_refusals_write_nothing(env, monkeypatch):
    tid = dispatch_one(env, monkeypatch)["task_id"]
    base = ["worker-done", "--task", tid, "--summary-changed", "a", "--summary-found", "b", "--summary-left", "c"]
    code, v = cli(monkeypatch, *base, "--outcome", "succeeded")
    assert code == 2 and v["code"] == "ARTIFACTS_REQUIRED"
    code, v = cli(monkeypatch, *base, "--outcome", "succeeded", "--artifacts", env.tmp / "art" / "nope.md")
    assert code == 2 and v["code"] == "ARTIFACT_MISSING"
    code, v = cli(monkeypatch, *base, "--outcome", "succeeded", "--artifacts", "relative.md")
    assert code == 2 and v["code"] == "BAD_ARG"
    art = artifact(env)
    result = Path(protocol.task_ref(forge.TASKS / tid)["result_path"])
    result.write_bytes(("正文\n檔案：%s｜1｜%s\n" % (art, "0" * 64)).encode("utf-8"))
    code, v = cli(monkeypatch, *base, "--outcome", "succeeded", "--artifacts", art)
    assert code == 2 and v["code"] == "ARTIFACT_MISMATCH"
    code, v = cli(monkeypatch, *base, "--outcome", "maybe")
    assert code == 2 and v["code"] == "BAD_ARG"
    assert not (forge.TASKS / tid / "worker_done.json").exists()
    code, v = cli(monkeypatch, *base, "--outcome", "failed")  # failed needs no artifact
    assert code == 0 and v["outcome"] == "failed"


def test_self_reported_failure_fails_the_step_even_after_qc_pass(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    advance_to_items(env, rid)
    env.cycle()  # i1 dispatched
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    ref = protocol.task_ref(forge.TASKS / job.task_id)
    assert ref.get("run_id") is None  # the fake assign does not store protocol fields; link it like cmd_assign does
    ref.update(run_id=rid, step_id="i1", attempt_id="i1-a1")
    (forge.TASKS / job.task_id / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
    scratch = env.tmp / "scratch_result.md"
    code, v = cli(monkeypatch, "worker-done", "--task", job.task_id, "--outcome", "failed", "--summary-changed", "半成品",
                  "--summary-found", "素材不夠", "--summary-left", "缺兩段素材", "--result", scratch)
    assert code == 0
    env.finish(job.job_id)  # QC PASS on the result file
    teamrun.tick(forge)  # refresh marks the step failed, then the same advance pauses the run (failure stops)
    cur = teamrun.load_run(forge, rid)
    st = teamrun.step_by_id(cur, "i1")
    assert st["status"] == "failed" and "WORKER_REPORTED_FAILED" in st["error"]
    assert cur["status"] == "paused" and "WORKER_REPORTED_FAILED" in cur["pause_reason"]
    att = teamrun.step_by_id(cur, "i1")["attempts"][-1]
    assert att["outcome"] == "failed" and att["closure_outcome"] == "failed" and att["closure_source"] == "worker_done"
    row, detail, _ = forge_json.judge(forge, job.task_id)
    assert row["state"] == "failed" and detail["closure_error"] == "WORKER_REPORTED_FAILED"
    kinds = [e["type"] for e in timeline(run_id=rid)]
    assert "worker_done" in kinds and "step_failed" in kinds and "run_paused" in kinds


# ===================================================================== ask / reply / instruct
def test_ask_reply_resume_and_status(env, monkeypatch):
    tid = dispatch_one(env, monkeypatch)["task_id"]
    code, q = cli(monkeypatch, "ask", "--task", tid, "--question", "要剪 30 秒還是 60 秒？", "--options", "30", "60",
                  "--wait", "0")
    assert code == 0 and q == dict(ok=True, task_id=tid, question_id="q1", status="pending", answer=None)
    code, s = cli(monkeypatch, "status", "--json", "--task", tid)
    assert code == 0 and s["task"]["status"] == "waiting" and s["task"]["pending_questions"] == ["q1"]
    code, r = cli(monkeypatch, "reply", "--task", tid, "--question", "q1", "--answer", "30 秒", "--by", "boss")
    assert code == 0 and r["status"] == "answered"
    code, again = cli(monkeypatch, "reply", "--task", tid, "--question", "q1", "--answer", "60 秒")
    assert code == 2 and again["code"] == "ALREADY_ANSWERED"
    code, a = cli(monkeypatch, "ask", "--task", tid, "--resume", "q1", "--wait", "0")
    assert code == 0 and a["status"] == "answered" and a["answer"] == "30 秒" and a["by"] == "boss"
    code, s = cli(monkeypatch, "status", "--json", "--task", tid)
    assert s["task"]["status"] == "dispatched" and s["task"]["pending_questions"] == []
    code, i = cli(monkeypatch, "instruct", "--task", tid, "--text", "片頭加上活動名稱", "--by", "ceo")
    assert code == 0 and i["instruction_id"] == "i1"
    code, s = cli(monkeypatch, "status", "--json", "--task", tid, "--since", "0")
    assert [x["text"] for x in s["task"]["instructions"]] == ["片頭加上活動名稱"]
    code, s = cli(monkeypatch, "status", "--json", "--task", tid, "--since", "1")
    assert s["task"]["instructions"] == [] and s["task"]["instructions_total"] == 1
    kinds = [e["type"] for e in timeline(task_id=tid)]
    assert kinds == ["question", "reply", "instruct"]
    code, v = cli(monkeypatch, "reply", "--task", tid, "--question", "q9", "--answer", "x")
    assert code == 2 and v["code"] == "NOT_FOUND"


def test_ask_timeout_keeps_the_question_and_resumes_with_the_same_request(env, monkeypatch):
    tid = dispatch_one(env, monkeypatch)["task_id"]
    clock = iter(range(0, 10000, 3))
    kw = dict(wait=5, retry_request="t-q1", sleep=lambda s: None, clock=lambda: next(clock))
    with pytest.raises(forge_json.Reject) as exc:
        protocol.ask(forge, tid, "能用舊素材嗎？", **kw)
    assert exc.value.code == "ASK_TIMEOUT" and exc.value.extra["question_id"] == "q1"
    assert protocol.request_show(forge, "t-q1")["state"] == "pending"  # asked, not answered yet: resumable
    with pytest.raises(forge_json.Reject):
        protocol.ask(forge, tid, "能用舊素材嗎？", **kw)
    assert len(protocol.protocol_state(forge.TASKS / tid)["questions"]) == 1  # resumed, never a duplicate question
    protocol.reply(forge, tid, "q1", "可以", by="ceo")
    got = protocol.ask(forge, tid, "能用舊素材嗎？", **kw)
    assert got["answer"] == "可以" and got["by"] == "ceo"
    assert protocol.ask(forge, tid, "能用舊素材嗎？", **kw)["replayed"] is True
    assert len([e for e in timeline(task_id=tid) if e["type"] == "question"]) == 1


def test_waiting_shows_on_the_run_step(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    job = [j for j in env.jobs.values() if j.step_id == "i1"][0]
    protocol.ask(forge, job.task_id, "要不要配樂？", wait=0)
    code, s = cli(monkeypatch, "status", "--json", "--run", rid)
    i1 = [x for x in s["run"]["steps"] if x["id"] == "i1"][0]
    assert i1["status"] == "waiting" and i1["raw_status"] == "dispatched" and i1["pending_questions"][0]["question_id"] == "q1"
    assert [x["status"] for x in s["run"]["steps"] if x["id"] == "integrate"] == ["pending"]


# ===================================================================== decision gates
def test_gate_blocks_downstream_until_approved(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle", ["i1"])])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    code, v = cli(monkeypatch, "gate-create", "--run", rid, "--question", "粗剪通過才上字幕？", "--before", "i2",
                  "--options", "可", "不可", "--retry-request", "g-1")
    assert code == 0 and v["gate"] == "g1" and v["before"] == ["i2"] and v["status"] == "waiting"
    code, again = cli(monkeypatch, "gate-create", "--run", rid, "--question", "粗剪通過才上字幕？", "--before", "i2",
                      "--options", "可", "不可", "--retry-request", "g-1")
    assert code == 0 and again["replayed"] is True and [s["id"] for s in teamrun.load_run(forge, rid)["steps"]].count("g1") == 1
    for _ in range(6):
        env.cycle()
    assert step(rid, "i1")["status"] == "qc_pass" and step(rid, "i2")["status"] == "pending"
    assert not [j for j in env.jobs.values() if j.step_id == "i2"]
    view = teamrun.protocol_view(forge, rid)
    by_id = {x["id"]: x for x in view["steps"]}
    assert by_id["g1"]["status"] == "waiting" and by_id["g1"]["gate"]["question"] == "粗剪通過才上字幕？"
    assert by_id["i2"]["status"] == "blocked" and by_id["i2"]["unmet"] == ["g1"]
    code, r = cli(monkeypatch, "gate-resolve", "--run", rid, "--gate", "g1", "--decision", "approve", "--answer", "可")
    assert code == 0 and r["status"] == "qc_pass"
    code, twice = cli(monkeypatch, "gate-resolve", "--run", rid, "--gate", "g1", "--decision", "reject")
    assert code == 2 and twice["code"] == "GATE_ALREADY_RESOLVED"
    done = env.run_until(rid, "done")
    assert [j.step_id for j in env.jobs.values()] == ["plan", "i1", "i2", "integrate"]
    assert done["dispatched"] == 4  # a gate is never a dispatched task
    kinds = [e["type"] for e in timeline(run_id=rid)]
    assert kinds.index("gate_created") < kinds.index("gate_resolved") < kinds.index("run_done")


def test_rejected_gate_pauses_and_can_be_reopened_once(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    teamrun.gate_create(forge, rid, "可以開始嗎？", before=["i1"])
    teamrun.gate_resolve(forge, rid, "g1", "reject", answer="先等素材")
    teamrun.tick(forge)
    cur = teamrun.load_run(forge, rid)
    assert cur["status"] == "paused" and "g1" in cur["pause_reason"] and "先等素材" in cur["pause_reason"]
    out = teamrun.control(forge, rid, "retry", step_id="g1")
    assert out["status"] == "running" and step(rid, "g1")["status"] == "waiting"
    assert step(rid, "g1")["history"][0]["resolution"]["decision"] == "reject"
    teamrun.gate_resolve(forge, rid, "g1", "approve")
    assert env.run_until(rid, "done")["dispatched"] == 3
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.gate_resolve(forge, rid, "g1", "approve")
    assert exc.value.code == "BAD_STATE"


def test_gate_create_refusals(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    code, v = cli(monkeypatch, "gate-create", "--run", rid, "--question", "太早了")
    assert code == 2 and v["code"] == "NO_DOWNSTREAM" and any("status --json --run %s" % rid in x for x in v["nextSteps"])
    advance_to_items(env, rid)
    env.cycle()  # i1 dispatched
    code, v = cli(monkeypatch, "gate-create", "--run", rid, "--question", "q", "--before", "i1")
    assert code == 2 and v["code"] == "BAD_STATE"
    code, v = cli(monkeypatch, "gate-create", "--run", rid, "--question", "q", "--before", "zz")
    assert code == 2 and v["code"] == "BAD_ARG"
    code, v = cli(monkeypatch, "gate-create", "--run", rid, "--question", "q", "--id", "x1")
    assert code == 2 and v["code"] == "BAD_ARG"
    code, v = cli(monkeypatch, "gate-create", "--run", rid, "--question", "q")  # defaults to integrate
    assert code == 0 and v["before"] == ["integrate"]
    code, v = cli(monkeypatch, "gate-resolve", "--run", rid, "--gate", "i1", "--decision", "approve")
    assert code == 2 and v["code"] == "NOT_FOUND"


def test_planner_can_write_gates_in_the_plan(env, monkeypatch):
    plan = json.loads(teamrun.last_json_block(team_plan([item("i1", "footage"), item("i2", "subtitle")])))
    plan["gates"] = [{"question": "i2 要等Operator看過 i1 嗎？", "before": ["i2"], "options": ["要", "不用"]}]
    env.plans["editor"] = ["排單\n```json\n" + json.dumps(plan, ensure_ascii=False) + "\n```\n"]
    rid = start_team(env)["run_id"]
    cur = advance_to_items(env, rid)
    g = teamrun.step_by_id(cur, "g1")
    assert g["type"] == "gate" and g["status"] == "waiting" and g["options"] == ["要", "不用"] and g["created_by"] == "editor"
    assert "g1" in teamrun.step_by_id(cur, "i2")["depends_on"]
    assert "gates" in env.calls[0].task and "gate-resolve" in env.calls[0].task  # PLAN_FORMAT teaches it
    bad = dict(plan, gates=[{"question": "x", "before": ["nope"]}])
    gates, errors = teamrun.validate_plan_gates(json.dumps(bad), ["i1", "i2"])
    assert not gates and any("before" in e for e in errors)
    too_many = dict(plan, gates=[{"question": "x", "before": ["i1"]}] * 4)
    assert teamrun.validate_plan_gates(json.dumps(too_many), ["i1", "i2"])[1]


# ===================================================================== attempts
def test_retry_adds_a_new_attempt_and_keeps_the_old_one(env, monkeypatch):
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    env.cycle()
    jid = [j for j in env.jobs.values() if j.step_id == "i1"][0].job_id
    env.finish(jid, outcome="fail2")
    teamrun.tick(forge)
    code, v = cli(monkeypatch, "dispatch", "--run", rid, "--step", "i1", "--retry-of", "i1-a9")
    assert code == 2 and v["code"] == "TASK_NOT_STARTABLE" and v["data"]["lastAttempt"] == "i1-a1"
    code, v = cli(monkeypatch, "dispatch", "--run", rid, "--step", "i2")
    assert code == 2 and v["code"] == "TASK_NOT_STARTABLE" and v["data"]["status"] == "pending"
    code, v = cli(monkeypatch, "dispatch", "--run", rid, "--step", "i1", "--retry-of", "i1-a1", "--retry-request", "rq")
    assert code == 0 and v["queued"] and v["retry_of"] == "i1-a1"
    teamrun.tick(forge)
    st = step(rid, "i1")
    assert [a["attempt_id"] for a in st["attempts"]] == ["i1-a1", "i1-a2"]
    assert st["attempts"][0]["outcome"] == "failed" and st["attempts"][0]["job_id"] == jid
    assert st["attempts"][1]["retry_of"] == "i1-a1" and st["attempts"][1]["outcome"] == "running"
    assert st["history"][0]["job_id"] == jid and st["retries"] == 1  # the old fields are still written
    assert env.calls[-1].attempt_id == "i1-a2" and env.calls[-1].retry_of == "i1-a1"
    code, s = cli(monkeypatch, "status", "--json", "--run", rid)
    i1 = [x for x in s["run"]["steps"] if x["id"] == "i1"][0]
    assert i1["status"] == "dispatched" and i1["current_attempt"] == "i1-a2" and len(i1["attempts"]) == 2


def test_legacy_step_without_attempts_is_rebuilt_read_only(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    env.cycle()
    path = teamrun.run_file(forge, rid)
    run = json.loads(path.read_bytes())
    for st in run["steps"]:
        st.pop("attempts")
    run["steps"][0]["history"] = [dict(task_id="task_20261015_070000_editor", job_id="job_x", error="舊錯")]
    raw = json.dumps(run, ensure_ascii=False).encode("utf-8")
    path.write_bytes(raw)
    view = teamrun.protocol_view(forge, rid)
    atts = view["steps"][0]["attempts"]
    assert [a["attempt_id"] for a in atts] == ["plan-a1", "plan-a2"] and atts[1]["retry_of"] == "plan-a1"
    assert all(a["legacy"] for a in atts) and path.read_bytes() == raw  # read-only


# ===================================================================== timeline
def test_timeline_is_one_ordered_thread_per_task_tree(env, monkeypatch):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "team:video", "brief": "剪片", "depends_on": []},
                                      {"id": "a2", "to": "bot:scout", "brief": "查資料", "depends_on": []}])]
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = teamrun.start(forge, "chief", "Operator：做一支短片", analyze=False, audit=dict(source="web"))
    rid = run["run_id"]
    env.run_until(rid, "done", limit=120)
    events = timeline(run_id=rid)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert all(set(e) == EVENT_KEYS and e["root_run_id"] == rid and e["v"] == 1 for e in events)
    assert events[0]["type"] == "run_start" and events[0]["actor"] == {"kind": "boss", "id": "web"}
    assert events[0]["to"] == {"kind": "chief", "id": "chief"} and events[0]["text"] == "Operator：做一支短片"
    kinds = [e["type"] for e in events]
    for needed in ("instruction", "plan", "child_run", "step_completed", "run_done"):
        assert needed in kinds, (needed, kinds)
    child = teamrun.load_run(forge, teamrun.step_by_id(teamrun.load_run(forge, rid), "a1")["child_run"])
    assert child["root_run_id"] == rid
    assert not protocol.timeline_file(forge, task_id="x").exists()
    assert not (teamrun.runs_dir(forge) / child["run_id"] / "timeline.jsonl").exists()
    child_events = [e for e in events if e["run_id"] == child["run_id"]]
    assert child_events and child_events[0]["type"] == "instruction" and child_events[0]["to"]["id"] == "editor"
    plan_ev = [e for e in events if e["type"] == "plan" and e["run_id"] == rid][0]
    assert plan_ev["actor"]["kind"] == "chief" and plan_ev["text"] == "排單說明"
    assert [x["id"] for x in plan_ev["data"]["items"]] == ["a1", "a2"]
    member = [e for e in events if e["type"] == "instruction" and e["step_id"] == "i1"][0]
    assert member["actor"] == {"kind": "pm", "id": "editor"} and member["to"] == {"kind": "bot", "id": "footage"}
    assert member["attempt_id"] == "i1-a1" and member["task_id"] and member["job_id"]
    code, tl = verb(["timeline", "--run", child["run_id"], "--since", "3"])
    assert code == 0 and tl["root_run_id"] == rid and all(e["seq"] > 3 for e in tl["events"])


# ===================================================================== json verbs and nextSteps
def test_json_protocol_verbs_with_retry_request(env, monkeypatch):
    single = dispatch_one(env, monkeypatch)
    tid = single["task_id"]
    protocol.ask(forge, tid, "主題色？", wait=0)
    payload = dict(task_id=tid, question_id="q1", answer="藍色", retry_request="web-r1")
    code, v = verb(["reply", "--stdin"], payload)
    assert code == 0 and v["status"] == "answered" and v["audit_id"].startswith("web_")
    code, again = verb(["reply", "--stdin"], payload)
    assert code == 0 and again["replayed"] is True and again["audit_id"] == v["audit_id"]
    code, s = verb(["status", "--stdin"], dict(task_id=tid))
    assert code == 0 and s["task"]["questions"][0]["resolution"]["answer"] == "藍色"
    code, s = verb(["status", "--stdin"], {})
    assert code == 0 and [t["task_id"] for t in s["tasks"]] == [tid] and s["runs"] == []
    code, bad = verb(["status", "--stdin"], dict(task_id=tid, run_id="run_20261015_080000_abcdef"))
    assert code == 2 and bad["code"] == "BAD_ARG" and bad["nextSteps"]
    code, ins = verb(["instruct", "--stdin"], dict(task_id=tid, text="加字幕"))
    assert code == 0 and ins["instruction_id"] == "i1"
    code, tl = verb(["timeline", "--stdin"], dict(task_id=tid))
    assert code == 0 and [e["type"] for e in tl["events"]] == ["question", "reply", "instruct"]
    code, rs = verb(["request-show", "--stdin"], dict(retry_request="web-r1"))
    assert code == 0 and rs["state"] == "completed"
    env.finish(single["job_id"], "單發任務完成\n")  # frees the single-task gate for the team run below
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    rid = start_team(env)["run_id"]
    advance_to_items(env, rid)
    code, g = verb(["gate-create", "--stdin"], dict(run_id=rid, question="先給我看？", before=["i1"]))
    assert code == 0 and g["gate"] == "g1"
    code, r = verb(["gate-resolve", "--stdin"], dict(run_id=rid, gate="g1", decision="approve", by="boss"))
    assert code == 0 and r["status"] == "qc_pass"
    code, r = verb(["gate-resolve", "--stdin"], dict(run_id=rid, gate="g1", decision="maybe"))
    assert code == 2 and r["code"] == "BAD_ARG"


def test_every_refusal_carries_next_steps(env, monkeypatch):
    for argv, payload in ((["run", "run_bad"], None), (["task", "nope"], None), (["bots", "--zzz"], None),
                          (["run-start", "--stdin"], dict(kind="team", request="x")),
                          (["gate-resolve", "--stdin"], dict(run_id="run_20261015_080000_abcdef", gate="g1",
                                                             decision="approve"))):
        code, v = verb(argv, payload)
        assert code == 2 and v["ok"] is False and v["nextSteps"] and all(isinstance(x, str) for x in v["nextSteps"]), v
    assert forge_json.next_steps(forge, "SOMETHING_NEW", {}) == [
        x.format(cli=protocol.cli_prefix(forge)) for x in forge_json.GENERIC_NEXT]
    steps = forge_json.next_steps(forge, "WORKER_DONE_ALREADY_SENT", dict(task_id="task_x"))
    assert "status --json --task task_x" in steps[0] and "forge.py" in steps[0]
    assert "<question_id>" in forge_json.next_steps(forge, "ASK_TIMEOUT", dict(task_id="t"))[0]


# ===================================================================== closure parser (contract v2, P8)
def test_closure_parser_rules():
    good = ("正文\n檔案：C:\\a.md｜1｜" + "a" * 64 + "\n\n" + protocol.CLOSURE_HEADER + "\n結果：succeeded\n"
            "摘要-改了什麼：x\n摘要-發現什麼：y\n摘要-還剩什麼：無\n產物：C:\\a.md\n報告：無\n")
    p = protocol.parse_closure(good)
    assert p["found"] and p["outcome"] == "succeeded" and not p["problems"] and p["report"] is None
    assert protocol.check_closure(good, "engine-loop:gemini-4-argon-low")["ok"]  # agy: no 結案紀錄 needed
    assert "缺 結案紀錄" in " ".join(protocol.check_closure(good, "claude")["problems"])
    assert protocol.parse_closure("沒有區塊")["problems"] and not protocol.parse_closure("x")["found"]
    two = good + "結果：failed\n"
    assert any("剛好一行" in x for x in protocol.parse_closure(two)["problems"])
    orphan = good.replace("產物：C:\\a.md", "產物：C:\\b.md")
    assert any("對應的「檔案：」行" in x for x in protocol.parse_closure(orphan)["problems"])
    no_product = good.replace("產物：C:\\a.md\n", "")
    assert any("至少要一行" in x for x in protocol.parse_closure(no_product)["problems"])
    failed = no_product.replace("結果：succeeded", "結果：failed")
    assert not protocol.parse_closure(failed)["problems"]
    record = dict(outcome="succeeded", summary=dict(changed="x", found="y", left="無"), artifacts=[dict(path="C:\\a.md", bytes=1, sha256="a" * 64)])
    with_record = good + "結案紀錄：C:\\tasks\\t\\worker_done.json\n"
    assert protocol.check_closure(with_record, "codex", record)["ok"]
    assert not protocol.check_closure(with_record, "codex", dict(record, outcome="failed"))["ok"]
