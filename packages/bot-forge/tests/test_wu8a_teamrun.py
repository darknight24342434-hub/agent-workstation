"""WU8a offline tests: teamrun state machine, plan validation, single-task gate, limits, verbs.

No network, no 8791, no real bots or tasks: cmd_assign is replaced by a fake that writes a task folder,
a job_ref and a progress file under tmp_path; jobs are finished by writing result, receipt and progress
files so the real forge_json.judge reads them (the same judgement the task verb uses).
"""
import hashlib
import io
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
import fusion_client as client
import teamrun

HERE = Path(forge.__file__).resolve().parent
BOT_IDS = ["chief", "editor", "footage", "subtitle", "highlight", "chiefeditor", "planner", "penman",
           "auditor", "scout", "analyst"]
TEAMS = {
    "version": 1, "chief": "chief", "shared_qa": ["auditor", "scout"],
    "teams": [
        {"id": "video", "name": "影音剪輯隊", "pm": "editor", "members": ["footage", "subtitle", "highlight"],
         "optional": [], "scope": "影片剪輯"},
        {"id": "writing", "name": "文章寫作隊", "pm": "chiefeditor", "members": ["planner", "penman"],
         "optional": ["analyst"], "scope": "文章"},
    ]}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def block(obj):
    return "排單說明\n```json\n" + json.dumps(obj, ensure_ascii=False) + "\n```\n"


def item(i, bot, deps=(), task=None):
    return {"id": i, "bot": bot, "task": task or ("做 " + i), "deliverable": "交付 " + i,
            "acceptance": "驗收 " + i, "depends_on": list(deps)}


def team_plan(items):
    return block({"items": items, "integrate": "合成一份最終交付"})


def chief_plan(rows):
    return block({"assignments": rows, "integrate": "整合各方成果"})


class Job:
    def __init__(self, job_id, task_id, ns, result):
        self.job_id, self.task_id, self.ns, self.result = job_id, task_id, ns, result
        self.finished = False
        self.attach_texts = {Path(p).name: Path(p).read_bytes().decode("utf-8") for p in ns.attach}

    @property
    def step_id(self):
        return self.ns.audit_extra["step_id"]

    @property
    def run_id(self):
        return self.ns.audit_extra["run_id"]


_BOT_SETUP_CACHE = {}


def fixture_bots():
    """Build identical isolated setup bytes without repeating durable create transactions.

    The first instance still uses real create_bot. Only clean fixture roots with
    identical ids, clock, actor and creation function can reuse that snapshot.
    Product creation tests continue exercising create_bot directly.
    """
    clean = not forge.BOTS.exists() and not forge.CEO_LOG.exists()
    key = (tuple(BOT_IDS), forge.now().isoformat(timespec="seconds"), forge.today(),
           os.environ.get("FORGE_CEO", "ceo"), id(forge.create_bot), forge.ROUTINES_README)
    cached = _BOT_SETUP_CACHE.get(key) if clean else None
    if cached is None:
        for bid in BOT_IDS:
            forge.create_bot(bid, bid.upper(), "角色 " + bid, "claude", "sonnet")
        if clean:
            _BOT_SETUP_CACHE[key] = (
                [p.relative_to(forge.BOTS) for p in forge.BOTS.rglob("*") if p.is_dir()],
                {p.relative_to(forge.BOTS): p.read_bytes() for p in forge.BOTS.rglob("*") if p.is_file()},
                forge.CEO_LOG.read_bytes())
        return
    dirs, files, audit = cached
    forge.BOTS.mkdir(parents=True)
    for relative in dirs:
        (forge.BOTS / relative).mkdir(parents=True, exist_ok=True)
    for relative, raw in files.items():
        path = forge.BOTS / relative
        path.write_bytes(raw)
        assert path.read_bytes() == raw, path
    forge.CEO_LOG.parent.mkdir(parents=True, exist_ok=True)
    forge.CEO_LOG.write_bytes(audit)
    assert forge.CEO_LOG.read_bytes() == audit
    forge.render_index()  # regenerate paths for this root, never reuse another root's HTML


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.n, self.jobs, self.calls = tmp_path, 0, {}, []
        self.plans = {}  # bot id -> list of plan result texts, consumed in dispatch order
        self.delay = 0.0
        self.lock = threading.Lock()
        self.jobs_dir = tmp_path / "jobs"
        self.jobs_dir.mkdir()
        (tmp_path / "art").mkdir()
        monkeypatch.setattr(client, "JOBS", self.jobs_dir)
        monkeypatch.setattr(forge, "cmd_assign", self.fake_assign)
        (tmp_path / "teams.json").write_bytes(json.dumps(TEAMS, ensure_ascii=False).encode("utf-8"))
        fixture_bots()

    # -- fake 8791 ------------------------------------------------------
    def fake_assign(self, ns):
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            self.n += 1
            n = self.n
        tid, jid = "task_20261015_08%04d_%s" % (n, ns.bot), "job_20261015_08%04d" % n
        for p in ns.attach:
            assert Path(p).is_file(), p
            assert Path(p).parent == forge.BOTS / ns.bot / "uploads", p
        d = forge.TASKS / tid
        d.mkdir(parents=True)
        (d / "task.md").write_bytes((ns.task + "\n").encode("utf-8"))
        result = self.jobs_dir / (jid + ".result.md")
        ref = dict(task_id=tid, bot_id=ns.bot, job_id=jid, result_path=str(result), job_path=None,
                   state="accepted", mode="8791", executor="claude", model="sonnet")
        (d / "job_ref.json").write_bytes(json.dumps(ref).encode("utf-8"))
        self.write_progress(jid, status="進行中", qc_status="未啟動")
        self.jobs[jid] = Job(jid, tid, ns, result)
        self.calls.append(ns)
        print("FORGE_ASSIGN_JSON: " + json.dumps(ref))
        return 0

    def write_progress(self, jid, **fields):
        value = dict(job_id=jid, status="進行中", qc_status="未啟動", qc_round=0)
        value.update(fields)
        (self.jobs_dir / (jid + ".progress.json")).write_bytes(json.dumps(value, ensure_ascii=False).encode("utf-8"))

    # -- finishing jobs -------------------------------------------------
    def finish(self, jid, text=None, outcome="pass"):
        job = self.jobs[jid]
        job.finished = True
        if outcome == "failed":
            self.write_progress(jid, status="失敗", qc_status="未啟動")
            return
        art = self.tmp / "art" / (jid + ".txt")
        art.write_bytes(("artifact " + jid).encode("utf-8"))
        body = (text if text is not None else "完成 %s\n" % job.step_id)
        raw = (body + "\n檔案：%s｜%d｜%s\n" % (art, art.stat().st_size, sha(art.read_bytes()))).encode("utf-8")
        job.result.write_bytes(raw)
        if outcome == "fail2":
            self.write_progress(jid, status="完成", qc_status="兩驗不過", qc_verdict="FAIL",
                                completion_file_seen=True, result_bytes=len(raw))
            return
        if outcome == "redo":
            self.write_progress(jid, status="完成", qc_status="FAIL 重做中", qc_verdict="FAIL",
                                completion_file_seen=True, result_bytes=len(raw))
            return
        receipt = dict(job_id=jid, verdict="PASS", readonly_ok=True, round=1, qc="deepseek",
                       executor="claude", executor_family="Anthropic", qc_family="DeepSeek")
        rpath = self.tmp / "art" / (jid + ".receipt.json")
        rraw = json.dumps(receipt).encode("utf-8")
        rpath.write_bytes(rraw)
        self.write_progress(jid, status="完成", qc_status="PASS", qc_verdict="PASS", qc_readonly_ok=True,
                            qc_verified_at="2026-10-15T08:30:00+08:00", qc_reviewer="deepseek",
                            qc_result_sha256=sha(raw), qc_receipt_path=str(rpath),
                            qc_receipt_sha256=sha(rraw), qc_round=1, completion_file_seen=True,
                            result_bytes=len(raw))

    def respond(self, job):
        if job.step_id in ("plan", "plan2"):
            queue = self.plans.get(job.ns.bot) or []
            assert queue, "no plan queued for " + job.ns.bot
            return queue.pop(0)
        return "成果 %s／%s\n" % (job.run_id, job.step_id)

    def finish_running(self):
        for job in list(self.jobs.values()):
            if not job.finished:
                self.finish(job.job_id, self.respond(job))

    def cycle(self):
        self.finish_running()
        return teamrun.tick(forge)

    def run_until(self, run_id, status, limit=80):
        for _ in range(limit):
            self.cycle()
            if teamrun.load_run(forge, run_id)["status"] == status:
                return teamrun.load_run(forge, run_id)
        pytest.fail("run %s never reached %s: %s" % (run_id, status, teamrun.load_run(forge, run_id)["pause_reason"]))


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    return Env(tmp_path, monkeypatch)


def start_team(env, team="video", request="做一支活動短片", **kw):
    return teamrun.start(forge, "team", request, team=team, **kw)


def step(run_id, sid):
    return teamrun.step_by_id(teamrun.load_run(forge, run_id), sid)


def sources_of(job):
    return sorted(job.attach_texts)


class Stdin:
    def __init__(self, raw):
        self.buffer = io.BytesIO(raw)


def verb(argv, payload=None):
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="")
    saved_out, saved_in = sys.stdout, sys.stdin
    sys.stdout = out
    if payload is not None:
        sys.stdin = Stdin(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    try:
        try:
            code = forge_json.main(list(argv), forge)
        except SystemExit as exc:
            code = exc.code
    finally:
        sys.stdout, sys.stdin = saved_out, saved_in
    out.flush()
    raw = out.buffer.getvalue()
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1, raw[:200]
    return code, json.loads(raw.decode("utf-8"))


# ===================================================================== team run
def test_team_run_full_flow_plan_three_items_integrate_done(env):
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle", ["i1"]),
                                      item("i3", "highlight", ["i1", "i2"])])]
    run = start_team(env)
    done = env.run_until(run["run_id"], "done")
    order = [(j.step_id, j.ns.bot) for j in env.jobs.values()]
    assert order == [("plan", "editor"), ("i1", "footage"), ("i2", "subtitle"), ("i3", "highlight"),
                     ("integrate", "editor")]
    assert done["dispatched"] == 5 and done["max_tasks"] == 15
    assert done["final_result"] == str(env.jobs["job_20261015_080005"].result)
    jobs = list(env.jobs.values())
    # i2 got i1 result, i3 got i1 and i2, integrate got all three item results
    assert sources_of(jobs[2]) and all(n.endswith("_i1_result.md") for n in sources_of(jobs[2]))
    assert len(jobs[3].attach_texts) == 2
    assert len(jobs[4].attach_texts) == 3
    first = sources_of(jobs[2])[0]
    assert "成果 %s／i1" % run["run_id"] in jobs[2].attach_texts[first]
    assert (forge.BOTS / "subtitle" / "uploads" / ("%s_i1_result.md" % run["run_id"])).is_file()
    # tasks carry the request and the item fields
    assert "做一支活動短片" in jobs[1].ns.task and "做 i1" in jobs[1].ns.task and "驗收 i1" in jobs[1].ns.task


def test_dispatch_audit_records_source_run_run_id_step_id(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    env.run_until(run["run_id"], "done")
    for call in env.calls:
        assert call.audit_extra["source"] == "run" and call.audit_extra["run_id"] == run["run_id"]
    assert [c.audit_extra["step_id"] for c in env.calls] == ["plan", "i1", "integrate"]
    assert not hasattr(env.calls[0], "local") or env.calls[0].local is False
    assert env.calls[0].from_routine is None and env.calls[0].step_limit == 60 and env.calls[0].token_limit == 600000


def test_plan_gets_user_attach_and_preface_with_roster(env):
    up = forge.BOTS / "editor" / "uploads" / "brief.txt"
    up.write_bytes("需求補充".encode("utf-8"))
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env, attach=[str(up)])
    env.cycle()
    plan_call = env.calls[0]
    assert plan_call.attach == [str(up)]
    assert "```json" in plan_call.task and "footage" in plan_call.task and "最多 8 項" in plan_call.task
    assert "auditor" in plan_call.task and "penman" not in plan_call.task  # shared_qa yes, other team no


def test_bad_plan_is_fixed_once_then_continues(env):
    env.plans["editor"] = ["沒有 json 區塊", team_plan([item("i1", "footage")])]
    run = start_team(env)
    env.run_until(run["run_id"], "done")
    steps = [(j.step_id, j.ns.bot) for j in env.jobs.values()]
    assert steps[:2] == [("plan", "editor"), ("plan2", "editor")]
    fix = env.calls[1]
    assert "修正分工單" in fix.task and "沒有 ```json 區塊" in fix.task
    assert len(fix.attach) == 1 and fix.attach[0].endswith("_plan_result.md")


def test_bad_plan_twice_pauses_with_reason_and_retry_allowed_once(env):
    env.plans["editor"] = ["壞1", "壞2", team_plan([item("i1", "footage")])]
    run = start_team(env)
    for _ in range(12):
        env.cycle()
        cur = teamrun.load_run(forge, run["run_id"])
        if cur["status"] == "paused":
            break
    assert cur["status"] == "paused" and "plan2" in cur["pause_reason"] and "仍不合格" in cur["pause_reason"]
    assert [s["id"] for s in cur["steps"]] == ["plan", "plan2"]
    teamrun.control(forge, run["run_id"], "retry", step_id="plan2")
    env.run_until(run["run_id"], "done")
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.control(forge, run["run_id"], "retry", step_id="plan2")
    assert exc.value.code == "BAD_STATE"


PLAN_CASES = [
    ("no block", "沒有", "沒有 ```json"),
    ("bad json", "```json\n{oops\n```", "不是合法 JSON"),
    ("not object", "```json\n[1]\n```", "JSON 物件"),
    ("empty items", block({"items": [], "integrate": "x"}), "非空陣列"),
    ("too many", block({"items": [item("i%d" % n, "footage") for n in range(9)], "integrate": "x"}), "最多 8 項"),
    ("foreign bot", block({"items": [item("i1", "penman")], "integrate": "x"}), "不在本隊可用名單"),
    ("cycle", block({"items": [item("i1", "footage", ["i2"]), item("i2", "subtitle", ["i1"])], "integrate": "x"}), "有環"),
    ("self dep", block({"items": [item("i1", "footage", ["i1"])], "integrate": "x"}), "依賴自己"),
    ("unknown dep", block({"items": [item("i1", "footage", ["zz"])], "integrate": "x"}), "不存在的 id"),
    ("dup id", block({"items": [item("i1", "footage"), item("i1", "subtitle")], "integrate": "x"}), "id 重複"),
    ("bad id", block({"items": [item("i-1", "footage")], "integrate": "x"}), "不合格式"),
    ("reserved id", block({"items": [item("integrate", "footage")], "integrate": "x"}), "保留字"),
    ("no integrate", block({"items": [item("i1", "footage")]}), "integrate"),
    ("missing field", block({"items": [{"id": "i1", "bot": "footage", "task": "t"}], "integrate": "x"}), "deliverable"),
    ("too long", block({"items": [dict(item("i1", "footage"), task="字" * 2000, deliverable="字" * 2000,
                                       acceptance="字" * 2000)] * 1, "integrate": "字" * 3000}), "超過"),
]


@pytest.mark.parametrize("label,text,needle", PLAN_CASES, ids=[c[0] for c in PLAN_CASES])
def test_validate_team_plan_rejects(label, text, needle):
    items, note, errors = teamrun.validate_team_plan(teamrun.last_json_block(text), ["footage", "subtitle", "editor"])
    assert errors and not items, label
    assert any(needle in e for e in errors), (label, errors)


def test_validate_team_plan_accepts_and_uses_last_block_and_sorts_dependencies():
    text = block({"items": [item("z", "footage")], "integrate": "舊的"}) + "\n更正：\n" + \
        team_plan([item("b", "subtitle", ["a"]), item("a", "footage")])
    items, note, errors = teamrun.validate_team_plan(teamrun.last_json_block(text), ["footage", "subtitle"])
    assert errors == [] and [i["id"] for i in items] == ["a", "b"] and note == "合成一份最終交付"


def test_gate_busy_blocks_dispatch_then_releases(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    foreign = env.jobs_dir / "job_20260101_000000.progress.json"
    foreign.write_bytes(json.dumps({"job_id": "job_20260101_000000", "status": "進行中"}).encode("utf-8"))
    report = teamrun.tick(forge)
    assert env.calls == [] and report["dispatched"] == [] and any("單工閘" in b for b in report["blocked"])
    foreign.write_bytes(json.dumps({"job_id": "job_20260101_000000", "status": "完成",
                                    "qc_status": "FAIL 重做中"}).encode("utf-8"))
    assert teamrun.tick(forge)["dispatched"] == [] and env.calls == []
    foreign.write_bytes(json.dumps({"job_id": "job_20260101_000000", "status": "完成", "qc_status": "PASS"}).encode("utf-8"))
    assert len(teamrun.tick(forge)["dispatched"]) == 1 and len(env.calls) == 1


def test_gate_does_not_ignore_old_progress_files(env):
    import os
    old = env.jobs_dir / "job_20250101_000000.progress.json"
    old.write_bytes(json.dumps({"job_id": "job_20250101_000000", "status": "進行中"}).encode("utf-8"))
    past = time.time() - 400 * 3600
    os.utime(old, (past, past))
    assert teamrun.gate_busy() == "job_20250101_000000"      # age never frees the gate (WU8a-fix, R13 correction)


def test_at_most_one_new_task_per_tick_across_runs(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    env.plans["chiefeditor"] = [team_plan([item("i1", "planner")])]
    a, b = start_team(env), start_team(env, team="writing")
    report = teamrun.tick(forge)
    assert len(report["dispatched"]) == 1 and len(env.calls) == 1
    assert env.calls[0].audit_extra["run_id"] == a["run_id"]  # oldest run goes first
    assert teamrun.load_run(forge, b["run_id"])["steps"][0]["status"] == "pending"


def test_dispatch_limit_pauses_run(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    cur = teamrun.load_run(forge, run["run_id"])
    cur["dispatched"] = 15
    teamrun.save_run(forge, cur)
    teamrun.tick(forge)
    cur = teamrun.load_run(forge, run["run_id"])
    assert cur["status"] == "paused" and "達上限" in cur["pause_reason"] and env.calls == []
    assert teamrun.MAX_TASKS == 15


def test_step_failure_pauses_run_with_step_and_job_id(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    env.cycle()                      # plan dispatched
    env.cycle()                      # plan done, parsed
    env.cycle()                      # i1 dispatched
    jid = [j for j in env.jobs.values() if j.step_id == "i1"][0].job_id
    env.finish(jid, outcome="fail2")
    teamrun.tick(forge)
    cur = teamrun.load_run(forge, run["run_id"])
    assert cur["status"] == "paused"
    assert "i1" in cur["pause_reason"] and jid in cur["pause_reason"] and "兩驗不過" in cur["pause_reason"]


def test_qc_redo_in_flight_is_not_a_failure_and_holds_the_gate(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    env.cycle(); env.cycle(); env.cycle()
    jid = [j for j in env.jobs.values() if j.step_id == "i1"][0].job_id
    env.finish(jid, outcome="redo")
    report = teamrun.tick(forge)
    assert teamrun.load_run(forge, run["run_id"])["status"] == "running" and not report["paused"]
    assert step(run["run_id"], "i1")["status"] == "dispatched"
    assert teamrun.gate_busy() == jid


def test_failed_status_job_also_pauses(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    env.cycle()
    jid = list(env.jobs)[0]
    env.finish(jid, outcome="failed")
    teamrun.tick(forge)
    assert teamrun.load_run(forge, run["run_id"])["status"] == "paused"


def test_submit_rejection_marks_step_failed_and_pauses(env, monkeypatch):
    def reject(ns):
        print("TASK_ID: task_20261015_080099_footage")
        raise SystemExit(3)
    monkeypatch.setattr(forge, "cmd_assign", reject)
    run = start_team(env)
    teamrun.tick(forge)
    cur = teamrun.load_run(forge, run["run_id"])
    assert cur["steps"][0]["status"] == "failed" and "REJECTED_BEFORE_SUBMIT" in cur["steps"][0]["error"]
    teamrun.tick(forge)
    assert teamrun.load_run(forge, run["run_id"])["status"] == "paused"


def test_retry_only_failed_step_and_only_once(env):
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle")])]
    run = start_team(env)
    env.cycle(); env.cycle(); env.cycle()
    jid = [j for j in env.jobs.values() if j.step_id == "i1"][0].job_id
    env.finish(jid, outcome="fail2")
    teamrun.tick(forge)
    rid = run["run_id"]
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.control(forge, rid, "retry", step_id="i2")       # pending, not failed
    assert exc.value.code == "BAD_STATE"
    out = teamrun.control(forge, rid, "retry", step_id="i1")
    assert out["status"] == "running" and step(rid, "i1")["status"] == "pending" and step(rid, "i1")["retries"] == 1
    teamrun.tick(forge)
    jid2 = [j for j in env.jobs.values() if j.step_id == "i1"][-1].job_id
    assert jid2 != jid
    env.finish(jid2, outcome="fail2")
    teamrun.tick(forge)
    with pytest.raises(forge_json.Reject) as exc:
        teamrun.control(forge, rid, "retry", step_id="i1")
    assert exc.value.code == "RETRY_LIMIT"


def test_resume_does_not_redispatch_failed_step(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    env.cycle(); env.cycle(); env.cycle()
    jid = [j for j in env.jobs.values() if j.step_id == "i1"][0].job_id
    env.finish(jid, outcome="fail2")
    teamrun.tick(forge)
    n = len(env.calls)
    teamrun.control(forge, run["run_id"], "resume")
    teamrun.tick(forge)
    assert len(env.calls) == n and teamrun.load_run(forge, run["run_id"])["status"] == "paused"


def test_skip_failed_step_lets_run_continue(env):
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle", ["i1"])])]
    run = start_team(env)
    rid = run["run_id"]
    env.cycle(); env.cycle(); env.cycle()
    jid = [j for j in env.jobs.values() if j.step_id == "i1"][0].job_id
    env.finish(jid, outcome="fail2")
    teamrun.tick(forge)
    assert teamrun.load_run(forge, rid)["status"] == "paused"
    teamrun.control(forge, rid, "skip", step_id="i1")
    assert step(rid, "i1")["status"] == "skipped"
    env.run_until(rid, "done")
    i2 = [j for j in env.jobs.values() if j.step_id == "i2"][0]
    assert i2.attach_texts == {}                    # skipped prerequisite has no result to attach


def test_skip_rejects_plan_integrate_and_running_steps(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    env.cycle(); env.cycle()
    for sid in ("plan", "integrate"):
        with pytest.raises(forge_json.Reject):
            teamrun.control(forge, rid, "skip", step_id=sid)
    with pytest.raises(forge_json.Reject):
        teamrun.control(forge, rid, "skip", step_id="nope")


def test_add_appends_item_before_integrate_and_depends_on_unfinished(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    env.cycle(); env.cycle()                        # plan parsed, steps built
    out = teamrun.control(forge, rid, "add", to="bot:auditor", brief="再查一次來源")
    assert out["step"] == "add1"
    cur = teamrun.load_run(forge, rid)
    assert [s["id"] for s in cur["steps"]] == ["plan", "i1", "add1", "integrate"]
    assert cur["steps"][2]["depends_on"] == ["i1"] and "add1" in cur["steps"][3]["depends_on"]
    env.run_until(rid, "done")
    added = [j for j in env.jobs.values() if j.step_id == "add1"][0]
    assert added.ns.bot == "auditor" and "再查一次來源" in added.ns.task and len(added.attach_texts) == 1
    with pytest.raises(forge_json.Reject):          # done runs accept nothing
        teamrun.control(forge, rid, "add", to="bot:auditor", brief="x")


def test_add_before_plan_is_queued_and_applied_after_parse(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    out = teamrun.control(forge, run["run_id"], "add", to="bot:scout", brief="先查情報")
    assert out["queued"] is True
    env.run_until(run["run_id"], "done")
    assert "add1" in [j.step_id for j in env.jobs.values()]


def test_add_rejects_team_target_on_team_run_unknown_bot_and_late_add(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    for to in ("team:writing", "bot:ghost", "bot:chief", "oops"):
        with pytest.raises(forge_json.Reject) as exc:
            teamrun.control(forge, rid, "add", to=to, brief="x")
        assert exc.value.code == "BAD_ARG"
    env.run_until(rid, "done")


def test_pause_blocks_ticks_and_resume_continues(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    teamrun.control(forge, rid, "pause")
    assert teamrun.tick(forge)["runs"] == 0 and env.calls == []
    assert teamrun.load_run(forge, rid)["pause_reason"] == "Operator手動暫停"
    teamrun.control(forge, rid, "resume")
    env.run_until(rid, "done")


def test_attach_over_five_is_merged_into_one_inputs_file(env):
    items = [item("i%d" % n, "footage") for n in range(1, 7)] + [item("i7", "subtitle", ["i%d" % n for n in range(1, 7)])]
    env.plans["editor"] = [team_plan(items)]
    run = start_team(env)
    env.run_until(run["run_id"], "done")
    i7 = [j for j in env.jobs.values() if j.step_id == "i7"][0]
    assert list(i7.attach_texts) and len(i7.ns.attach) == 1
    name = Path(i7.ns.attach[0]).name
    assert name == "%s_i7_inputs.md" % run["run_id"]
    for n in range(1, 7):
        assert "# 來源 i%d" % n in i7.attach_texts[name]
    assert "合併了 6 份" in i7.ns.task
    integ = [j for j in env.jobs.values() if j.step_id == "integrate"][0]
    assert len(integ.ns.attach) == 1 and Path(integ.ns.attach[0]).name.endswith("_integrate_inputs.md")


def test_exactly_five_sources_are_attached_separately(env):
    items = [item("i%d" % n, "footage") for n in range(1, 6)] + [item("i6", "subtitle", ["i%d" % n for n in range(1, 6)])]
    env.plans["editor"] = [team_plan(items)]
    run = start_team(env)
    env.run_until(run["run_id"], "done")
    i6 = [j for j in env.jobs.values() if j.step_id == "i6"][0]
    assert len(i6.ns.attach) == 5 and all(Path(p).name.endswith("_result.md") for p in i6.ns.attach)


def test_two_concurrent_ticks_dispatch_once(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    start_team(env)
    env.delay = 0.4
    reports, barrier = [], threading.Barrier(2)

    def go():
        barrier.wait()
        reports.append(teamrun.tick(forge))
    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(env.calls) == 1
    assert sorted(r["busy"] for r in reports) == [False, True]


def test_unreadable_run_file_does_not_stop_other_runs(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    bad = teamrun.runs_dir(forge) / "run_20261015_083200_abcdef"
    bad.mkdir(parents=True)
    (bad / "run.json").write_bytes(b"{not json")
    run = start_team(env)
    assert len(teamrun.tick(forge)["dispatched"]) == 1


# ===================================================================== chief run
def test_chief_run_two_team_children_and_bot_item_then_integrate(env):
    env.plans["chief"] = [chief_plan([
        {"id": "a1", "to": "team:video", "brief": "剪一支短片", "depends_on": []},
        {"id": "a2", "to": "team:writing", "brief": "寫稿配合短片", "depends_on": ["a1"]},
        {"id": "a3", "to": "bot:analyst", "brief": "查市場資料", "depends_on": []}])]
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    env.plans["chiefeditor"] = [team_plan([item("w1", "planner")])]
    run = teamrun.start(forge, "chief", "做一支宣傳短片加文案", analyze=False, require=[])
    rid = run["run_id"]
    done = env.run_until(rid, "done", limit=200)
    chief_steps = {s["id"]: s for s in done["steps"]}
    assert set(chief_steps) == {"plan", "a1", "a2", "a3", "integrate"}
    assert chief_steps["a1"]["type"] == "team" and chief_steps["a3"]["type"] == "item"
    c1, c2 = chief_steps["a1"]["child_run"], chief_steps["a2"]["child_run"]
    assert teamrun.load_run(forge, c1)["status"] == "done" and teamrun.load_run(forge, c2)["status"] == "done"
    assert teamrun.load_run(forge, c1)["parent"]["run_id"] == rid
    assert chief_steps["a1"]["result_path"] == teamrun.load_run(forge, c1)["final_result"]
    # a2 child plan received a1 final result as attachment
    writing_plan = [j for j in env.jobs.values() if j.run_id == c2 and j.step_id == "plan"][0]
    assert any(n.endswith("_a1_result.md") for n in writing_plan.attach_texts)
    assert any("成果 %s／integrate" % c1 in t for t in writing_plan.attach_texts.values())
    # final integrate by chief with 3 results, final_result set
    integ = [j for j in env.jobs.values() if j.run_id == rid and j.step_id == "integrate"][0]
    assert integ.ns.bot == "chief" and len(integ.attach_texts) == 3
    assert done["final_result"] == str(integ.result)
    assert teamrun.load_run(forge, rid)["dispatched"] == 3  # plan, a3, integrate (children count themselves)


def test_chief_plan_validation_rejects_bad_targets_and_too_many():
    cfg = {"teams": TEAMS["teams"]}
    bots = BOT_IDS
    ok = lambda rows: teamrun.validate_chief_plan(teamrun.last_json_block(chief_plan(rows)), cfg, bots, [], "需求")
    for bad, needle in [
        ([{"id": "a1", "to": "team:nope", "brief": "x", "depends_on": []}], "查無團隊"),
        ([{"id": "a1", "to": "bot:ghost", "brief": "x", "depends_on": []}], "查無 bot"),
        ([{"id": "a1", "to": "bot:chief", "brief": "x", "depends_on": []}], "chief 自己"),
        ([{"id": "a1", "to": "video", "brief": "x", "depends_on": []}], "team:<隊 id>"),
        ([{"id": "a%d" % n, "to": "bot:scout", "brief": "x", "depends_on": []} for n in range(5)], "最多 4 個"),
        ([{"id": "a1", "to": "bot:scout", "brief": "x", "depends_on": ["a2"]},
          {"id": "a2", "to": "bot:scout", "brief": "x", "depends_on": ["a1"]}], "有環"),
    ]:
        _, _, errors, _ = ok(bad)
        assert any(needle in e for e in errors), (bad, errors)


def test_require_missing_is_auto_added_with_original_request(env):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "team:video", "brief": "剪片", "depends_on": []}])]
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = teamrun.start(forge, "chief", "Operator原文需求", analyze=False, require=["team:video", "bot:scout"])
    rid = run["run_id"]
    for _ in range(4):
        env.cycle()
        if teamrun.load_run(forge, rid)["items"] is not None:
            break
    cur = teamrun.load_run(forge, rid)
    targets = {s["id"]: s for s in cur["steps"] if s["type"] in ("item", "team")}
    assert set(targets) == {"a1", "a2"}
    assert targets["a2"]["bot"] == "scout" and targets["a2"]["brief"] == "Operator原文需求"
    assert "bot:scout" in env.calls[0].task and "team:video" in env.calls[0].task and "一定要排進去" in env.calls[0].task
    assert any(r.get("action") == "run-require-added" for r in forge_log())


def test_child_failure_pauses_child_and_parent(env):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "team:video", "brief": "剪片", "depends_on": []}])]
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = teamrun.start(forge, "chief", "需求", analyze=False)
    rid = run["run_id"]
    child = None
    for _ in range(30):
        env.cycle()
        cur = teamrun.load_run(forge, rid)
        a1 = teamrun.step_by_id(cur, "a1")
        if a1 and a1["child_run"]:
            child = a1["child_run"]
            ji = [j for j in env.jobs.values() if j.run_id == child and j.step_id == "i1"]
            if ji and not ji[0].finished:
                break
    ji = [j for j in env.jobs.values() if j.run_id == child and j.step_id == "i1"][0]
    env.finish(ji.job_id, outcome="fail2")
    teamrun.tick(forge)
    teamrun.tick(forge)
    assert teamrun.load_run(forge, child)["status"] == "paused"
    parent = teamrun.load_run(forge, rid)
    assert parent["status"] == "paused" and child in parent["pause_reason"] and "i1" in parent["pause_reason"]
    # retry on the child resumes both
    teamrun.control(forge, child, "retry", step_id="i1")
    assert teamrun.load_run(forge, child)["status"] == "running"
    assert teamrun.load_run(forge, rid)["status"] == "running"
    env.run_until(rid, "done", limit=200)


def test_chief_add_assignment(env):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "bot:analyst", "brief": "查", "depends_on": []}])]
    run = teamrun.start(forge, "chief", "需求", analyze=False)
    rid = run["run_id"]
    env.cycle(); env.cycle()
    teamrun.control(forge, rid, "add", to="team:writing", brief="加派寫稿")
    cur = teamrun.load_run(forge, rid)
    assert [s["id"] for s in cur["steps"]] == ["plan", "a1", "add1", "integrate"]
    assert cur["steps"][2]["type"] == "team" and cur["steps"][2]["depends_on"] == ["a1"]


# ===================================================================== verbs
def test_run_start_without_confirm_is_refused_and_creates_nothing(env):
    code, out = verb(["run-start", "--stdin"], {"kind": "team", "team": "video", "request": "x"})
    assert code == 2 and out["code"] == "CONFIRM_REQUIRED" and "花錢" in out["message"]
    code, out = verb(["run-start", "--stdin"], {"kind": "team", "team": "video", "request": "x", "confirm": "yes"})
    assert out["code"] == "CONFIRM_REQUIRED"
    assert teamrun.run_ids(forge) == []


def test_run_start_ok_shape_audit_and_validation(env):
    code, out = verb(["run-start", "--stdin"], {"kind": "team", "team": "video", "request": "做片", "confirm": "RUN"})
    assert code == 0 and out["ok"] and out["max_tasks"] == 15 and out["audit_id"].startswith("web_")
    assert teamrun.RUN_ID_RE.fullmatch(out["run_id"])
    assert any(r.get("audit_id") == out["audit_id"] and r.get("action") == "run-start" for r in forge_log())
    for payload, expect in [
        ({"kind": "team", "request": "x"}, "BAD_ARG"),
        ({"kind": "team", "team": "nope", "request": "x"}, "NOT_FOUND"),
        ({"kind": "other", "request": "x"}, "BAD_ARG"),
        ({"kind": "team", "team": "video", "request": "x", "require": ["bot:scout"]}, "BAD_ARG"),
        ({"kind": "chief", "team": "video", "request": "x"}, "BAD_ARG"),
        ({"kind": "chief", "request": "x", "require": ["team:nope"]}, "BAD_ARG"),
        ({"kind": "chief", "request": "x", "require": ["scout"]}, "BAD_ARG"),
        ({"kind": "chief", "request": "   "}, "BAD_ARG"),
        ({"kind": "chief", "request": "x" * 8001}, "BAD_ARG"),
        ({"kind": "chief", "request": "x", "attach": ["C:/elsewhere/x.txt"]}, "BAD_ARG"),
    ]:
        code, bad = verb(["run-start", "--stdin"], dict(payload, confirm="RUN"))
        assert code == 2 and bad["code"] == expect, (payload, bad)
    code, bad = verb(["run-start", "--stdin"], {"kind": "chief", "request": "x", "confirm": "RUN", "surprise": 1})
    assert bad["code"] == "BAD_ARG"
    assert len(teamrun.run_ids(forge)) == 1


def test_run_start_attach_must_be_in_plan_bot_uploads_and_is_forwarded(env):
    mine = forge.BOTS / "chief" / "uploads" / "ref.txt"
    mine.write_bytes("參考".encode("utf-8"))
    other = forge.BOTS / "editor" / "uploads" / "x.txt"
    other.write_bytes(b"x")
    code, bad = verb(["run-start", "--stdin"], {"kind": "chief", "request": "x", "attach": [str(other)], "confirm": "RUN"})
    assert bad["code"] == "BAD_ARG"
    code, out = verb(["run-start", "--stdin"], {"kind": "chief", "request": "x", "attach": [str(mine)], "confirm": "RUN"})
    assert code == 0
    env.cycle()
    assert env.calls[0].bot == "chief" and env.calls[0].attach == [str(mine)]


def test_runs_and_run_output_shapes(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    a = start_team(env, request="第一個需求" * 30)
    env.run_until(a["run_id"], "done")
    b = start_team(env, team="writing")
    code, out = verb(["runs", "--stdin"], {})
    assert code == 0 and out["ok"] and [r["run_id"] for r in out["runs"]] == [b["run_id"], a["run_id"]]
    row = out["runs"][1]
    assert set(row) >= {"run_id", "kind", "team", "status", "dispatched", "max_tasks", "created_at", "request"}
    assert row["status"] == "done" and row["dispatched"] == 3 and row["max_tasks"] == 15 and len(row["request"]) <= 80
    code, out = verb(["run", "--stdin"], {"run_id": a["run_id"]})
    run = out["run"]
    assert code == 0 and run["status"] == "done" and run["final_result"].endswith(".result.md")
    assert run["plan"]["items"][0]["id"] == "i1" and run["plan"]["integrate"] == "合成一份最終交付"
    s = {x["id"]: x for x in run["steps"]}
    assert set(s) == {"plan", "i1", "integrate"}
    assert s["i1"]["bot"] == "footage" and s["i1"]["task_id"].startswith("task_") and s["i1"]["job_id"].startswith("job_")
    assert s["i1"]["status"] == "qc_pass" and s["i1"]["depends_on"] == [] and s["integrate"]["depends_on"] == ["i1"]
    code, out = verb(["run", a["run_id"]])           # CLI positional form
    assert code == 0 and out["run"]["run_id"] == a["run_id"]
    code, out = verb(["run", "--stdin"], {"run_id": "run_20990101_000000_aaaaaa"})
    assert code == 2 and out["code"] == "NOT_FOUND"
    code, out = verb(["run", "--stdin"], {"run_id": "../x"})
    assert out["code"] == "BAD_ID"


def test_run_verb_shows_live_state_and_nested_children(env):
    env.plans["chief"] = [chief_plan([{"id": "a1", "to": "team:video", "brief": "剪片", "depends_on": []}])]
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = teamrun.start(forge, "chief", "需求", analyze=False)
    for _ in range(6):
        env.cycle()
    view = teamrun.run_view(forge, run["run_id"])
    a1 = [s for s in view["steps"] if s["id"] == "a1"][0]
    assert a1["type"] == "team" and a1["child"]["kind"] == "team" and a1["child"]["parent"]["run_id"] == run["run_id"]
    assert {s["id"] for s in a1["child"]["steps"]} >= {"plan", "i1"}


def test_run_control_verb_audit_and_errors(env):
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    run = start_team(env)
    rid = run["run_id"]
    code, out = verb(["run-control", "--stdin"], {"run_id": rid, "action": "pause"})
    assert code == 0 and out["status"] == "paused" and out["audit_id"].startswith("web_")
    assert any(r.get("audit_id") == out["audit_id"] and r.get("action_name") == "pause" for r in forge_log())
    code, out = verb(["run-control", "--stdin"], {"run_id": rid, "action": "resume"})
    assert out["status"] == "running"
    for payload, expect in [({"run_id": rid, "action": "dance"}, "BAD_ARG"),
                            ({"run_id": rid, "action": "skip"}, "BAD_ARG"),
                            ({"run_id": rid, "action": "retry", "step": "plan"}, "BAD_STATE"),
                            ({"run_id": rid, "action": "add", "to": "bot:scout"}, "BAD_ARG"),
                            ({"run_id": rid, "action": "add", "to": "team:video", "brief": "x"}, "BAD_ARG"),
                            ({"run_id": "run_20990101_000000_aaaaaa", "action": "pause"}, "NOT_FOUND"),
                            ({"run_id": "bad", "action": "pause"}, "BAD_ID")]:
        code, bad = verb(["run-control", "--stdin"], payload)
        assert code == 2 and bad["code"] == expect, (payload, bad)
    code, out = verb(["run-control", "--stdin"], {"run_id": rid, "action": "add", "to": "bot:scout", "brief": "加派"})
    assert code == 0 and out["queued"] is True


def test_bots_verb_teams_carries_chief(env):
    code, out = verb(["bots", "--stdin"], {})
    assert code == 0 and out["teams"]["chief"] == "chief"


def test_new_verbs_have_no_delete_and_are_registered():
    assert {"runs", "run"} <= set(forge_json.READ_VERBS) and {"run-start", "run-control"} <= set(forge_json.WRITE_VERBS)
    assert not [v for v in forge_json.VERBS if "delete" in v or "remove" in v]


# ===================================================================== real files
def test_real_chief_bot_exists_with_opus_5_5():
    profile = json.loads((HERE / "bots" / "chief" / "profile.json").read_text(encoding="utf-8"))
    assert profile["id"] == "chief" and profile["name"] == "主CEO"
    assert profile["engine"] == "claude" and profile["model"] == "claude-opus-5-5" and profile["schema_version"] == 2
    assert "總指揮" in profile["role"] and "整合" in profile["role"]
    for tier in ("profile", "log", "note"):
        assert (HERE / "bots" / "chief" / "memory" / (tier + ".md")).is_file()
    assert (HERE / "bots" / "chief" / "uploads").is_dir()


def test_real_teams_json_has_chief_and_only_rt_leader_titles_changed():
    now = json.loads((HERE / "teams.json").read_text(encoding="utf-8"))
    assert now["chief"] == "chief" and len(now["teams"]) == 8 and now["shared_qa"] == ["auditor", "scout"]
    # APP2 moves the established leader aliases into settings. Verify precisely
    # those additions, then keep the full historical equality for every other field.
    titles = {row["id"]: row.pop("leader_title") for row in now["teams"] if "leader_title" in row}
    assert titles == {"video": "導演", "writing": "總編"}
    before = HERE / "artifacts" / "WU8a_job_20261015_153324" / "before" / "teams.json"
    if before.is_file():
        old = json.loads(before.read_text(encoding="utf-8"))
        now.pop("chief")
        assert now == old


def test_real_bots_and_tasks_untouched_by_a_full_run(env):
    def snapshot():
        out = {}
        for root in (HERE / "bots", HERE / "tasks", HERE / "runs"):
            for p in root.rglob("*"):
                if p.is_file() and p.name not in ("_runner.log", "_runner_state.json"):
                    out[str(p)] = sha(p.read_bytes())
        return out
    before = snapshot()
    env.plans["editor"] = [team_plan([item("i1", "footage"), item("i2", "subtitle", ["i1"])])]
    run = start_team(env)
    env.run_until(run["run_id"], "done")
    assert snapshot() == before
    assert (teamrun.runs_dir(forge)).parent != HERE      # the run lives under tmp_path


def test_tick_script_and_register_script_exist_and_follow_rules():
    tick = (HERE / "scripts" / "teamrun_tick.py").read_bytes()
    reg = (HERE / "scripts" / "register_BotForgeTeamRuns.ps1").read_bytes()
    for raw in (tick, reg):
        assert not raw.startswith(b"\xef\xbb\xbf") and b"\x00" not in raw
    text = reg.decode("utf-8")
    assert "HiddenRun.ps1" in text and "New-HiddenTaskAction" in text and "Resolve-ToolPath -Name python" in text
    assert "BotForgeTeamRuns" in text and "New-TimeSpan -Minutes 1" in text
    assert all(ord(c) < 128 for c in text), "register script must be ASCII"
    assert "toolpaths" not in text.replace("Resolve-ToolPath", "")  # no hardcoded tool path
    assert b"teamrun.tick(forge)" in tick


def forge_log():
    return [json.loads(x) for x in forge.CEO_LOG.read_text(encoding="utf-8").splitlines() if x.strip()]
