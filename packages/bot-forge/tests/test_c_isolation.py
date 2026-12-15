"""階段 2-C：以隔離資料樹驗證事件分層、待Operator事項與 agent 歸屬，全程離線。"""
import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

import agents
import forge
import forge_json
import protocol
import teamrun
from test_wu8a_teamrun import Env, verb
from test_wo1_protocol import cli


OWNER = {"run_start", "analysis", "analysis_confirmed", "roundtable", "ceo_chosen", "plan", "child_run", "question", "reply",
        "gate_created", "gate_resolved", "worker_done", "step_failed", "run_paused", "run_done", "run_cancelled"}
ENGINEERING = {"instruction", "dispatch_failed", "plan_invalid", "checkpoint", "step_completed",
               "instruct", "run_control", "chief_confirm", "新型別"}


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    return Env(tmp_path, monkeypatch)


@pytest.fixture
def no_start(monkeypatch):
    """即使漏掉 start=False，也在代理啟動入口直接擋住。"""
    def forbidden(*args, **kwargs):
        pytest.fail("隔離測試禁止啟動真程序")
    monkeypatch.setattr(agents, "Popen", forbidden)


def saved(run):
    teamrun.save_run(forge, run)
    return run


def new_run(parent=None):
    return teamrun.create_run(forge, "team", "隔離測試", team="video", parent=parent)


def tree():
    root = new_run()
    child = new_run(dict(run_id=root["run_id"], step_id="team1"))
    grand = new_run(dict(run_id=child["run_id"], step_id="team2"))
    root["steps"] = [teamrun.new_step("g_confirm", "gate", None, status="waiting"),
                     teamrun.new_step("team1", "team", None, child_run=child["run_id"])]
    child["steps"] = [teamrun.new_step("g1", "gate", None, status="waiting"),
                      teamrun.new_step("team2", "team", None, child_run=grand["run_id"])]
    tid = "task_20261020_120001_footage"
    grand["steps"] = [teamrun.new_step("i1", "item", "footage", task_id=tid, status="dispatched")]
    for run in (root, child, grand):
        saved(run)
    protocol.write_json(forge.TASKS / tid / "protocol.json",
                        dict(questions=[dict(question_id="q1", question="要哪個版本？", status="pending")]))
    return root, child, grand, tid


def event(kind, seq=1, **extra):
    return dict(type=kind, seq=seq, text="改了什麼\n發現什麼\n還剩什麼", data=dict(
        outcome="succeeded", summary=dict(changed="完成", found="無", left="無"), result_path="成果.md",
        revision=1, artifacts=["私有產物"], evidence="工程證據", report="品管報告",
        items=[dict(id="i1")], integrate="整合", gates=["g1"]), **extra)


def write_events(run, records):
    path = protocol.timeline_file(forge, run_id=run["run_id"])
    path.write_bytes(("\n".join(json.dumps(e, ensure_ascii=False) for e in records) + "\n").encode("utf-8"))
    return path


@pytest.mark.parametrize("kind", sorted(OWNER | ENGINEERING))
def test_event_layers_and_filter_do_not_change_source(kind):
    original = event(kind)
    snapshot = copy.deepcopy(original)
    assert protocol.OWNER_EVENTS == OWNER
    assert protocol.event_view(original) == ("boss" if kind in OWNER else "eng")
    assert protocol.filter_view([original], "boss") == ([original] if kind in OWNER else [])
    for view in ("eng", "all"):
        assert protocol.filter_view([original], view) == [original]
    shown = protocol.boss_event(original)
    assert shown is not original and shown["text"] == original["text"]
    if kind in ("worker_done", "plan"):
        keys = {"outcome", "summary", "result_path", "revision"} if kind == "worker_done" else {"items", "integrate"}
        assert set(shown["data"]) == keys
        assert shown["data"] is not original["data"]
        assert not {"artifacts", "evidence", "report"} & shown["data"].keys()
    assert original == snapshot


def test_invalid_filter_and_sparse_boss_event():
    with pytest.raises(forge_json.Reject) as exc:
        protocol.filter_view([], "未知")
    assert exc.value.code == "BAD_ARG"
    assert protocol.boss_event(dict(type="plan", data=None))["data"] == {}


@pytest.mark.parametrize("view", [None, "boss", "eng", "all"])
@pytest.mark.parametrize("target", ["run", "task"])
def test_timeline_view_stdin_and_cli(env, monkeypatch, view, target):
    run = new_run()
    tid = "task_20261020_120001_footage"
    protocol.write_json(forge.TASKS / tid / "job_ref.json", dict(run_id=run["run_id"]))
    records = [event(k, i + 1, task_id=tid) for i, k in enumerate(["instruction", "worker_done", "plan", "新型別"])]
    path = write_events(run, records)
    before = path.read_bytes()
    payload = {"run_id": run["run_id"]} if target == "run" else {"task_id": tid}
    if view is not None:
        payload["view"] = view
    code, result = verb(["timeline", "--stdin"], payload)
    assert code == 0 and result["view"] == (view or "all")
    expected = [protocol.boss_event(e) for e in records if e["type"] in OWNER] if view == "boss" else records
    assert result["events"] == expected
    argv = ["json", "timeline", "--run" if target == "run" else "--task", run["run_id"] if target == "run" else tid]
    if view is not None:
        argv += ["--view", view]
    assert cli(monkeypatch, *argv) == (code, result)
    assert path.read_bytes() == before


@pytest.mark.parametrize("value", ["未知", "", 1, None])
def test_timeline_bad_view_is_bad_arg(env, monkeypatch, value):
    rid = new_run()["run_id"]
    code, bad = verb(["timeline", "--stdin"], dict(run_id=rid, view=value))
    assert code == 2 and bad["code"] == "BAD_ARG"
    code, bad = cli(monkeypatch, "json", "timeline", "--run", rid, "--view", str(value))
    assert code == 2 and bad["code"] == "BAD_ARG"


def test_timeline_since_limit_and_single_task_still_apply(env):
    run = new_run()
    records = [event("instruction", 1), event("question", 2), event("reply", 3)]
    write_events(run, records)
    code, shown = verb(["timeline", "--stdin"], dict(run_id=run["run_id"], view="boss", since=1, limit=1))
    assert code == 0 and shown["events"] == [records[1]]


def test_needs_boss_counts_each_subtree_and_clears(env):
    root, child, grand, tid = tree()
    broken = teamrun.runs_dir(forge) / "run_20261020_120000_ffffff" / "run.json"
    broken.parent.mkdir()
    broken.write_bytes(b"{broken")
    snapshots = {r["run_id"]: teamrun.run_file(forge, r["run_id"]).read_bytes() for r in (root, child, grand)}
    rows = {r["run_id"]: r for r in teamrun.list_runs(forge)}
    expected = {root["run_id"]: dict(confirms=1, gates=1, questions=1),
                child["run_id"]: dict(confirms=0, gates=1, questions=1),
                grand["run_id"]: dict(confirms=0, gates=0, questions=1)}
    for rid, detail in expected.items():
        for shown in (rows[rid], teamrun.run_view(forge, rid), teamrun.summary(teamrun.load_run(forge, rid))):
            assert shown["needs_boss"] == sum(detail.values())
            assert shown["needs_boss_detail"] == detail
        assert teamrun.run_file(forge, rid).read_bytes() == snapshots[rid]
    assert rows[broken.parent.name]["needs_boss"] == 0
    assert rows[broken.parent.name]["needs_boss_detail"] == dict(confirms=0, gates=0, questions=0)
    code, listed = verb(["runs", "--stdin"], {})
    assert code == 0 and listed["runs"] == teamrun.list_runs(forge)
    code, shown = verb(["run", "--stdin"], dict(run_id=root["run_id"]))
    assert code == 0 and shown["run"]["needs_boss"] == 3
    child_view = shown["run"]["steps"][1]["child"]
    assert child_view["needs_boss"] == 2 and child_view["steps"][1]["child"]["needs_boss"] == 1
    # 閘放行與問題回答的持久狀態，下一次唯讀檢視必須立即反映。
    root["steps"][0]["status"] = "approved"
    child["steps"][0]["status"] = "approved"
    saved(root)
    saved(child)
    protocol.write_json(forge.TASKS / tid / "protocol.json",
                        dict(questions=[dict(question_id="q1", status="answered", answer="第一版")]))
    assert all(r["needs_boss"] == 0 for r in teamrun.list_runs(forge))
    assert teamrun.run_view(forge, root["run_id"])["needs_boss"] == 0
    assert broken.read_bytes() == b"{broken"


def test_needs_boss_ignores_attempts_and_handles_legacy_parent(env, monkeypatch):
    root, child, grand, tid = tree()
    grand["steps"][0]["attempts"] = [dict(task_id=tid), dict(task_id=tid)]
    child.pop("parent")
    saved(child)
    saved(grand)
    pending = protocol.pending_questions
    calls = []
    monkeypatch.setattr(protocol, "pending_questions", lambda d: (calls.append(d), pending(d))[1])
    assert teamrun.run_view(forge, root["run_id"])["needs_boss"] == 3
    assert calls == [forge.TASKS / tid]


@pytest.mark.parametrize("size", [12, 48])
def test_list_runs_loads_each_run_and_task_once(env, monkeypatch, size):
    # 深鏈讓「每個 run 重讀整棵樹」即使有小型快取也會被計數抓出。
    previous = None
    for n in range(size):
        run = new_run(dict(run_id=previous["run_id"], step_id="child") if previous else None)
        tid = "task_20261020_%06d_footage" % n
        run["steps"] = [teamrun.new_step("i1", "item", "footage", task_id=tid, status="dispatched")]
        saved(run)
        previous = run
    loads, questions = [], []
    old_load, old_pending = teamrun.load_run, protocol.pending_questions
    def load(f, rid):
        loads.append(rid)
        return old_load(f, rid)
    def pending(d):
        questions.append(d)
        return old_pending(d)
    monkeypatch.setattr(teamrun, "load_run", load)
    monkeypatch.setattr(protocol, "pending_questions", pending)
    assert len(teamrun.list_runs(forge, limit=size)) == size
    assert len(loads) == len(set(loads)) == size
    assert len(questions) == len(set(questions)) == size


def fake_command(monkeypatch):
    """只驗後端歸屬，命令組裝用注入替身，絕不接模型。"""
    monkeypatch.setattr(agents, "build_command", lambda f, bot, *args: (
        ["不執行的引擎", "測試"], forge.BOTS / bot / "uploads", "claude", "測試模型", "測試任務"))


def test_agent_launch_validates_and_stores_links(env, monkeypatch, no_start):
    fake_command(monkeypatch)
    run = new_run()
    result = agents.launch(forge, "footage", run_id=run["run_id"], step_id="plan", start=False)
    record = json.loads(Path(result["agent_json"]).read_bytes())
    assert result["run_id"] == record["run_id"] == run["run_id"]
    assert result["step_id"] == record["step_id"] == "plan"
    unlinked = agents.launch(forge, "subtitle", start=False)
    assert json.loads(Path(unlinked["agent_json"]).read_bytes())["run_id"] is None
    assert unlinked["step_id"] is None
    run_only = agents.launch(forge, "highlight", run_id=run["run_id"], start=False)
    assert run_only["run_id"] == run["run_id"] and run_only["step_id"] is None


@pytest.mark.parametrize("kind,expected", [("absent", "NOT_FOUND"), ("foreign_step", "BAD_ARG"),
                                          ("step_only", "BAD_ARG"), ("bad_id", "BAD_ID")])
def test_agent_launch_refusals_match_verb_and_cli(env, monkeypatch, no_start, kind, expected):
    fake_command(monkeypatch)
    run = new_run()
    other = new_run()
    other["steps"] = [teamrun.new_step("foreign", "item", "footage")]
    saved(other)
    args = {"absent": dict(run_id="run_20261020_120000_ffffff"),
            "foreign_step": dict(run_id=run["run_id"], step_id="foreign"),
            "step_only": dict(step_id="plan"), "bad_id": dict(run_id="錯誤編號")}[kind]
    with pytest.raises(forge_json.Reject) as exc:
        agents.launch(forge, "footage", **args)
    assert exc.value.code == expected
    code, bad = verb(["agent-launch", "--stdin"], dict(bot="footage", prompt="測試", **args))
    assert code == 2 and bad["code"] == expected
    argv = ["agent-launch", "footage", "--prompt", "測試"]
    for k, v in args.items():
        argv += ["--" + k.replace("_", "-"), v]
    code, bad = cli(monkeypatch, *argv)
    assert code == 2 and bad["code"] == expected
    assert not list(forge.TASKS.glob("*/agent.json"))


def test_agent_launch_verb_cli_and_subtree_filter(env, monkeypatch, no_start):
    fake_command(monkeypatch)
    root, child, grand, tid = tree()
    rows = []
    for bot, run in zip(("footage", "subtitle", "highlight"), (root, child, grand)):
        sid = run["steps"][0]["id"]
        if bot == "subtitle":
            code, out = verb(["agent-launch", "--stdin"], dict(bot=bot, prompt="測試", run_id=run["run_id"], step_id=sid))
        else:
            code, out = cli(monkeypatch, "agent-launch", bot, "--prompt", "測試", "--run-id", run["run_id"], "--step-id", sid)
        assert code == 0 and not out["started"]
        rows.append(out)
    legacy = agents.launch(forge, "editor", start=False)
    rec_path = Path(legacy["agent_json"])
    rec = json.loads(rec_path.read_bytes())
    rec.pop("run_id")
    rec.pop("step_id")
    protocol.write_json(rec_path, rec)
    unrelated = agents.launch(forge, "planner", run_id=new_run()["run_id"], start=False)
    all_rows = agents.list_agents(forge)
    assert len(all_rows["agents"]) == 5
    legacy_row = next(a for a in all_rows["agents"] if a["task_id"] == legacy["task_id"])
    assert legacy_row["run_id"] is legacy_row["step_id"] is None
    for run, count in ((root, 3), (child, 2), (grand, 1)):
        result = agents.list_agents(forge, run_id=run["run_id"])
        assert result["total"] == count
        assert not {legacy["task_id"], unrelated["task_id"]} & {a["task_id"] for a in result["agents"]}
        assert verb(["agents", "--stdin"], dict(run_id=run["run_id"])) == (0, result)
        for argv in (["json", "agents"], ["agents"], ["agent-list"]):
            assert cli(monkeypatch, *argv, "--run-id", run["run_id"]) == (0, result)
    assert len(agents.list_agents(forge, run_id=root["run_id"], limit=1)["agents"]) == 1
    assert cli(monkeypatch, "agents") == (0, all_rows)


def baseline(name):
    path = Path(__file__).resolve().parent / "fixtures" / "baselines" / "c_isolation_before" / (name + ".py")
    spec = importlib.util.spec_from_file_location("c_before_" + name, path)
    module = importlib.util.module_from_spec(spec)
    # 舊 agents 會把自己的目錄插入 sys.path；對照完立即還原，避免污染後續測試。
    old_path = sys.path[:]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = old_path
    return module


def strip_attention(value):
    if isinstance(value, dict):
        return {k: strip_attention(v) for k, v in value.items() if k not in {"needs_boss", "needs_boss_detail"}}
    if isinstance(value, list):
        return [strip_attention(v) for v in value]
    return value


def test_default_outputs_match_before_modules(env, monkeypatch, no_start):
    root, child, grand, tid = tree()
    records = [event("instruction", 1), event("worker_done", 2)]
    write_events(root, records)
    before_json, before_runs, before_agents = (baseline(n) for n in ("forge_json", "teamrun", "agents"))
    ns = forge_json.build_parser().parse_args(["timeline", "--run", root["run_id"]])
    current = forge_json.verb_timeline(forge, ns)
    assert {k: v for k, v in current.items() if k not in {"view", "next_since"}} == before_json.verb_timeline(forge, ns)
    assert strip_attention(teamrun.list_runs(forge)) == before_runs.list_runs(forge)
    view = teamrun.run_view(forge, root["run_id"])
    def without_logistics(value):
        if isinstance(value, dict):
            if "logistics" in value:
                logistics = value["logistics"]
                assert set(logistics) == {"overall", "summary", "generated_at", "stale", "anomalies"}
                assert logistics["overall"] in {"ok", "warn", "fail", "unknown"}
                assert isinstance(logistics["summary"], str)
                assert logistics["generated_at"] is None or isinstance(logistics["generated_at"], str)
                assert type(logistics["stale"]) is bool
                assert isinstance(logistics["anomalies"], list)
                assert all(isinstance(ident, str) for ident in logistics["anomalies"])
            return {k: without_logistics(v) for k, v in value.items() if k != "logistics"}
        if isinstance(value, list):
            return [without_logistics(v) for v in value]
        return value
    assert "logistics" in view
    def without_rt_defaults(value):
        if isinstance(value, dict):
            if "mode" in value:
                assert value["mode"] == "direct"
            if "lineup" in value:
                assert value["lineup"] == "深度"
            return {k: without_rt_defaults(v) for k, v in value.items() if k not in {"mode", "lineup"}}
        if isinstance(value, list):
            return [without_rt_defaults(v) for v in value]
        return value
    assert strip_attention(without_rt_defaults(without_logistics(view))) == before_runs.run_view(forge, root["run_id"])
    fake_command(monkeypatch)
    out = agents.launch(forge, "footage", start=False)
    current_list = agents.list_agents(forge)
    before_list = before_agents.list_agents(forge)
    for row in current_list["agents"]:
        row.pop("run_id")
        row.pop("step_id")
    for row in before_list["agents"]:
        row.pop("run_id", None)
        row.pop("step_id", None)
    assert current_list == before_list and out["started"] is False


@pytest.mark.parametrize("status", ["pending", "skipped", "qc_pass", "failed", "dispatched"])
def test_needs_boss_only_current_dispatched_task(env, monkeypatch, status):
    run = new_run()
    old, current = "task_20261020_120002_footage", "task_20261020_120003_footage"
    for tid in (old, current):
        protocol.write_json(forge.TASKS / tid / "protocol.json",
                            dict(questions=[dict(question_id="q1", status="pending")]))
    run["steps"] = [teamrun.new_step("i1", "item", "footage", task_id=current, status=status,
                                    attempts=[dict(task_id=old)])]
    saved(run)
    calls, pending = [], protocol.pending_questions
    monkeypatch.setattr(protocol, "pending_questions", lambda d: (calls.append(d.name), pending(d))[1])
    row = teamrun.list_runs(forge)[0]
    assert row["needs_boss_detail"]["questions"] == (1 if status == "dispatched" else 0)
    assert calls == ([current] if status == "dispatched" else [])


@pytest.mark.parametrize("status", ["done", "failed"])
def test_needs_boss_closed_run_own_attention_is_zero(env, status):
    root, child, grand, tid = tree()
    grand["steps"].append(teamrun.new_step("g_confirm", "gate", None, status="waiting"))
    grand["steps"].append(teamrun.new_step("g1", "gate", None, status="waiting"))
    grand["status"] = status
    saved(grand)
    rows = {r["run_id"]: r for r in teamrun.list_runs(forge)}
    assert rows[grand["run_id"]]["needs_boss"] == 0
    assert rows[root["run_id"]]["needs_boss"] == 2
    # 結案父 run 本身為零，但仍須加總現役子 run。
    root["status"] = status
    saved(root)
    assert teamrun.run_view(forge, root["run_id"])["needs_boss"] == 1


@pytest.mark.parametrize("shape", ["three_cycle", "cycle_with_leaf"])
def test_needs_boss_cycles_include_all_reachable_once(env, monkeypatch, shape):
    root, child, grand, tid = tree()
    if shape == "three_cycle":
        root["parent"] = dict(run_id=grand["run_id"], step_id="back")
        expected = [3, 3, 3]
    else:
        root["parent"] = dict(run_id=child["run_id"], step_id="back")
        grand["steps"].append(teamrun.new_step("leaf_gate", "gate", None, status="waiting"))
        saved(grand)
        expected = [4, 4, 2]
    saved(root)
    loads, pending_calls = [], []
    original_load, original_pending = teamrun.load_run, protocol.pending_questions
    def load(f, rid):
        loads.append(rid)
        return original_load(f, rid)
    def pending(d):
        pending_calls.append(d.name)
        return original_pending(d)
    monkeypatch.setattr(teamrun, "load_run", load)
    monkeypatch.setattr(protocol, "pending_questions", pending)
    rows = {r["run_id"]: r for r in teamrun.list_runs(forge)}
    assert [rows[r["run_id"]]["needs_boss"] for r in (root, child, grand)] == expected
    assert len(loads) == len(set(loads)) == 3 and pending_calls == [tid]


def test_needs_boss_shared_task_deduplicates_across_subtree(env, monkeypatch):
    root, child, grand, tid = tree()
    root["steps"].append(teamrun.new_step("shared", "item", "footage", task_id=tid, status="dispatched"))
    child["steps"].extend([teamrun.new_step(sid, "item", "footage", task_id=tid, status="dispatched")
                            for sid in ("shared1", "shared2")])
    saved(root)
    saved(child)
    calls, pending = [], protocol.pending_questions
    monkeypatch.setattr(protocol, "pending_questions", lambda d: (calls.append(d.name), pending(d))[1])
    rows = {r["run_id"]: r for r in teamrun.list_runs(forge)}
    assert [rows[r["run_id"]]["needs_boss_detail"]["questions"] for r in (root, child, grand)] == [1, 1, 1]
    assert calls == [tid]


@pytest.mark.parametrize("target", ["run", "task"])
def test_timeline_boss_fills_limit_and_cursor_tracks_raw_seq(env, target):
    run = new_run()
    tid = "task_20261020_120003_footage"
    protocol.write_json(forge.TASKS / tid / "job_ref.json", dict(run_id=run["run_id"]))
    kinds = ["instruction", "checkpoint", "question", "instruction", "reply", "step_completed", "checkpoint"]
    records = [event(k, n + 1, task_id=tid) for n, k in enumerate(kinds)]
    path = write_events(run, records)
    # 混入壞行；原始序號與 since 語意不變。
    path.write_bytes(path.read_bytes() + b'{bad\n[]\n{"seq":"bad"}\n')
    snapshot = path.read_bytes()
    scope = dict(run_id=run["run_id"]) if target == "run" else dict(task_id=tid)
    code, first = verb(["timeline", "--stdin"], dict(**scope, view="boss", since=0, limit=2))
    assert code == 0 and [e["seq"] for e in first["events"]] == [3, 5]
    assert first["next_since"] == 5
    code, tail = verb(["timeline", "--stdin"], dict(**scope, view="boss", since=5, limit=2))
    assert code == 0 and tail["events"] == [] and tail["next_since"] == 7
    code, exhausted = verb(["timeline", "--stdin"], dict(**scope, view="boss", since=7, limit=2))
    assert code == 0 and exhausted["events"] == [] and exhausted["next_since"] == 7
    code, eng = verb(["timeline", "--stdin"], dict(**scope, view="eng", since=0, limit=2))
    assert code == 0 and eng["events"] == records[:2] and eng["next_since"] == 2
    assert path.read_bytes() == snapshot


@pytest.mark.parametrize("bad_run_id", [[], {}, ["run"], {"run": "x"}, 1, None])
def test_agents_non_string_run_id_is_unlinked(env, monkeypatch, bad_run_id):
    monkeypatch.setattr(agents, "_ours_alive", lambda *a: False)
    run = new_run()
    tid = "task_20261020_120003_footage"
    protocol.write_json(forge.TASKS / tid / "agent.json",
                        dict(kind="agent", task_id=tid, run_id=bad_run_id))
    assert agents.list_agents(forge, run_id=run["run_id"])["agents"] == []
    assert agents.list_agents(forge)["total"] == 1


@pytest.fixture
def board_patch_helpers():
    # 原樣編譯待接補丁，避免測試只驗另一份鏡像實作；不匯入或修改 web。
    path = Path(__file__).resolve().parent / "fixtures/baselines/c_isolation_board_patch.md"
    blocks = [b.split("```", 1)[0] for b in path.read_bytes().decode("utf-8").split("```python\n")[1:]]
    source = next(b for b in blocks if "def thread_boss_events(" in b)
    scope = dict(json=json, forge_json=forge_json, statestore=__import__("statestore"))
    exec(compile(source, str(path), "exec"), scope)
    return scope


BOARD_PAYLOADS = {
    "run_start": dict(kind="chief", team="video", require="需求", attach=["來源"]),
    "plan": dict(items=[dict(id="i1")], integrate="整合"),
    "analysis": dict(groups=[dict(team="video")], questions=["問題"], custom=dict(all="完整物件")),
    "analysis_confirmed": dict(groups=["video"], removed=["old"], added=["new"], deliver_dir="交付", answer="好"),
    "gate_created": dict(gate_id="g1", question="放行？", options=["好"], before=["i1"], from_plan=True),
    "gate_resolved": dict(gate_id="g1", decision="approve", question="放行？", answer="好"),
    "child_run": dict(child_run_id="run_child", team="video", inputs=["來源"]),
    "question": dict(question_id="q1", question="版本？", options=["一"], answer="一"),
    "reply": dict(question_id="q1", question="版本？", options=["一"], answer="一"),
    "worker_done": dict(outcome="succeeded", summary=dict(changed="完成", found="無", left="無"),
                        result_path="成果.md", revision=2),
    "step_failed": dict(reason="失敗原因", error="錯誤", errors=["錯誤"], step="i1"),
    "run_done": dict(final_result="最終成果.md"),
    "run_paused": dict(reason="待決定", kind="boss"),
}


@pytest.mark.parametrize("kind", sorted(BOARD_PAYLOADS))
def test_board_patch_all_boss_payloads_survive_projection(board_patch_helpers, kind):
    helper = board_patch_helpers
    data = copy.deepcopy(BOARD_PAYLOADS[kind])
    raw = dict(type=kind, data=data, text="事件摘要", step_id="i1")
    projected = dict(type="status", kind=kind, text=raw["text"], source="timeline", meta={}, step="i1")
    snapshot = copy.deepcopy((raw, projected))
    projected = helper["boss_projection"](projected, raw)
    shown, = helper["thread_boss_events"](forge, [projected])
    assert shown["kind"] == kind
    if kind == "analysis":
        assert shown["meta"]["analysis"] == data
    else:
        for key, value in data.items():
            assert (shown if key in helper["OWNER_TOP"] else shown["meta"])[key] == value
    assert raw == snapshot[0] and snapshot[1]["meta"] == {}
    if kind == "child_run":
        assert shown["child_run"] == shown["child_run_id"] == data["child_run_id"]
    if kind == "worker_done":
        assert shown["summary3"] == data["summary"]


def test_board_patch_engineering_sources_stay_eng(board_patch_helpers):
    rows = [dict(type="escalation", kind=k, needs="Operator", source=source)
            for k in ("dispatch_failed", "plan_invalid", "checkpoint", "未知工程")
            for source in ("timeline", "derived")]
    rows += [dict(type="escalation", needs=n) for n in (None, "工程", "隊員")]
    visible = dict(type="escalation", needs="Operator", text="等Operator")
    rows.append(visible)
    snapshot = copy.deepcopy(rows)
    shown = board_patch_helpers["thread_boss_events"](forge, rows)
    assert len(shown) == 1 and shown[0]["text"] == "等Operator"
    assert protocol.filter_view(rows, "eng") == rows and protocol.filter_view(rows, "all") == rows
    assert rows == snapshot


@pytest.mark.parametrize("bad", ["Reject", "StateError", "OSError", "ValueError", "bad_json", "array", "bad_id"])
def test_board_patch_bad_worker_event_does_not_break_thread(env, monkeypatch, board_patch_helpers, bad):
    import statestore
    tid = "task_20261020_120003_footage"
    path = forge.TASKS / tid / "worker_done.json"
    protocol.write_json(path, dict(summary=dict(changed="改", found="見", left="剩")))
    before = dict(type="question", source="derived", question_id="q1", text="前")
    after = dict(type="reply", source="derived", question_id="q1", text="後")
    worker = dict(type="worker_done", source="derived", task_id=tid)
    if bad in ("Reject", "bad_id"):
        worker["task_id"] = "../非法"
    elif bad == "StateError":
        def fail(*args):
            raise statestore.StateError("連結異常")
        monkeypatch.setattr(statestore, "no_links", fail)
    elif bad in ("OSError", "ValueError"):
        def fail(*args):
            raise (OSError if bad == "OSError" else ValueError)("資料異常")
        monkeypatch.setattr(forge_json, "check_task_id", fail)
    elif bad == "bad_json":
        path.write_bytes(b"{broken")
    else:
        path.write_bytes(b"[]")
    shown = board_patch_helpers["thread_boss_events"](forge, [before, worker, after])
    assert [e["text"] for e in shown] == ["前", "後"]


def test_board_patch_worker_summary_and_engineering_redaction(env, board_patch_helpers):
    tid = "task_20261020_120003_footage"
    summary = dict(changed="改", found="見", left="剩")
    protocol.write_json(forge.TASKS / tid / "worker_done.json", dict(summary=summary, outcome="succeeded",
                        revision=3, result_path="成果.md", artifacts=["工程"], report="工程"))
    engineering = {k: "工程" for k in board_patch_helpers["ENGINEERING_FIELDS"]}
    worker = dict(engineering, type="worker_done", source="derived", task_id=tid, text="不該顯示的結果全文",
                  meta=dict(engineering))
    snapshot = copy.deepcopy(worker)
    shown, = board_patch_helpers["thread_boss_events"](forge, [worker])
    assert not board_patch_helpers["ENGINEERING_FIELDS"] & shown.keys()
    assert not board_patch_helpers["ENGINEERING_FIELDS"] & shown["meta"].keys()
    assert shown["summary3"] == shown["meta"]["summary"] == summary
    assert shown["meta"]["revision"] == 3 and shown["outcome"] == "succeeded"
    assert shown["result_path"] == "成果.md" and shown["text"] == "改了什麼：改\n發現什麼：見\n還剩什麼：剩"
    assert worker == snapshot
