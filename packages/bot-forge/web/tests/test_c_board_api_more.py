"""階段 2-C 補測（Codex 第 1 輪指出的缺口）：改前／改後 thread 全貌逐欄一致、孫 run 與獨立 run 的 agents 篩選、
單發任務（沒有 run）的 boss 路徑、真 thread 注入 Reject／StateError／OSError／ValueError、工程原型別的推導 escalation、
巢狀 meta／data 的工程欄位。改前版本＝artifacts\\C_board_20261020\\before\\board_api.py（經 c_inproc.py 當成 web 版載入）。"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

import devtree
import toolpath
import wo3_support as W
from test_c_board_api import ENG_KEYS, full_timeline, keys_deep, launch, set_run
from test_wo3_board_api import BOARD, call

HERE = Path(__file__).resolve().parent
BEFORE = HERE / "fixtures" / "c_board_before_board_api.py"
D = "run_20261019_101000_dddddd"  # 孫 run（C 的子）
E = "run_20261019_102000_eeeeee"  # 獨立的另一棵


@pytest.fixture
def tree(tmp_path):
    return W.build(tmp_path / "tree")


def inproc(tree, op, src=BOARD):
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    p = subprocess.run([str(toolpath.resolve("python")), str(HERE / "c_inproc.py"), str(src), str(tree),
                        json.dumps(op, ensure_ascii=False)], capture_output=True, env=env, timeout=120)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-2000:]
    return json.loads(p.stdout.decode("utf-8"))


def add_runs(tree):
    """C 底下加孫 run D；另加一棵獨立的根 run E。"""
    base = dict(kind="team", team="video", require=[], attach=[], inputs=[], pause_reason=None, pause_kind=None,
                max_tasks=15, dispatched=0, created_at="2026-10-19T10:10:00+08:00", updated_at="2026-10-19T10:10:00+08:00",
                items=[], integrate_note="", plan_attempts=1, pending_adds=[], add_counter=0, final_result=None,
                steps=[W.step("x1", "item", "writer", "pending")])
    devtree.putj(tree / "runs" / D / "run.json", dict(base, run_id=D, request="孫任務", parent=dict(run_id=W.C, step="t1"),
                                                     order=4, status="running"))
    devtree.putj(tree / "runs" / E / "run.json", dict(base, run_id=E, request="另一棵", parent=None, order=5,
                                                     status="running"))
    set_run(tree, W.C, lambda r: r["steps"].append(W.step("t1", "team", None, "dispatched", team="video", child_run=D)))


# ---------------------------------------------------------------- 1：改前／改後全貌一致
@pytest.mark.skipif(not BEFORE.is_file(), reason="改前備份不在")
@pytest.mark.parametrize("payload", [{"run_id": W.A}, {"run_id": W.C}, {"id": W.T_SOLO}])
@pytest.mark.parametrize("timeline", [False, True])
def test_all_and_eng_match_the_old_board_api(tree, payload, timeline):
    if timeline:
        full_timeline(tree)
    old = inproc(tree, dict(op="call", verb="thread", payload=payload), src=BEFORE)
    assert old[0] == 0, old
    old = old[1]
    for view in (None, "all", "eng"):
        p = dict(payload, view=view) if view else payload
        code, new = inproc(tree, dict(op="call", verb="thread", payload=p))
        assert code == 0 and new["view"] == (view or "all")
        for k in ("events", "outputs", "pairs", "source", "event_types"):
            assert new[k] == old[k], (view, k)
        executions = new["head"]["executions"]
        assert isinstance(executions, list) and executions
        for execution in executions:
            assert execution["actual_executor"] in {"claude", "codex"}
            assert isinstance(execution["actual_model"], str) and execution["actual_model"]
            assert isinstance(execution["changed"], bool)
        assert {k: v for k, v in new["head"].items() if k not in {"deliver_dir", "executions"}} == old["head"]
        assert set(new) - set(old) == {"view"}


# ---------------------------------------------------------------- 5：孫 run、獨立 run
def test_agents_run_filter_with_grandchild_and_independent_run(tree):
    add_runs(tree)
    t = {rid: launch(tree, run_id=rid)[1]["task_id"] for rid in (W.A, W.C, D, E)}
    none = launch(tree)[1]["task_id"]
    want = {W.A: {W.A, W.C, D}, W.C: {W.C, D}, D: {D}, E: {E}}
    for rid, members in want.items():
        d = call(tree, "agents", {"run_id": rid})[1]
        ids = {a["task_id"] for a in d["agents"]}
        assert ids == {t[m] for m in members}, rid
        assert none not in ids and d["total"] == len(members) == sum(d["counts"].values())
        assert {a["task_id"] for a in d["mybots"]} == ids and {a["run_id"] for a in d["agents"]} == members


# ---------------------------------------------------------------- 3：單發任務（沒有 run）的 boss 路徑
def test_standalone_task_boss_path(tree):
    sysa, bot = dict(kind="system", id="x"), dict(kind="bot", id="scout")
    lines = [W.ev(1, "instruction", "2026-10-19T11:00:00+08:00", sysa, "給 agent 的指令", "很長的指令", run_id=None,
                  task_id=W.T_SOLO),
             W.ev(2, "heartbeat", "2026-10-19T11:00:05+08:00", sysa, "心跳", "還活著", run_id=None, task_id=W.T_SOLO),
             W.ev(3, "worker_done", "2026-10-19T11:05:00+08:00", bot, "結案", "改了什麼：做完", run_id=None,
                  task_id=W.T_SOLO, data=dict(outcome="succeeded", summary=dict(changed="做完", found="無", left="無"),
                                              artifacts=["a.png"], evidence=["e.md"], result_path="r.md"))]
    devtree.put(tree / "tasks" / W.T_SOLO / "timeline.jsonl",
                "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n")
    code, d = call(tree, "thread", {"id": W.T_SOLO, "view": "boss"})
    assert code == 0 and d["head"]["kind"] == "task" and "pairs" not in d and set(d["outputs"]) == {"final_result"}
    tl = [e for e in d["events"] if e.get("source") == "timeline"]
    assert [e["kind"] for e in tl] == ["worker_done"]
    assert tl[0]["summary3"] == dict(changed="做完", found="無", left="無") and tl[0]["result_path"] == "r.md"
    assert not (keys_deep(d["events"]) & ENG_KEYS)
    assert not {e["type"] for e in d["events"]} & {"dispatch", "heartbeat", "qc"}
    e = call(tree, "thread", {"id": W.T_SOLO, "view": "eng"})[1]
    assert {"instruction", "heartbeat", "worker_done"} <= {x.get("kind") for x in e["events"]} and "pairs" in e


# ---------------------------------------------------------------- fix1-3：真 thread 注入例外
@pytest.mark.parametrize("exc", ["Reject", "StateError", "OSError", "ValueError"])
def test_injected_errors_only_drop_that_worker_done(tree, exc):
    devtree.putj(tree / "tasks" / W.T_A1 / "worker_done.json",
                 dict(outcome="succeeded", summary=dict(changed="查了", found="有", left="無")))
    ok = inproc(tree, dict(op="call", verb="thread", payload={"run_id": W.A, "view": "boss"}))
    assert ok[0] == 0 and any(e["type"] == "worker_done" and e.get("task_id") == W.T_A1 for e in ok[1]["events"])
    code, d = inproc(tree, dict(op="inject", exc=exc, tid=W.T_A1, payload={"run_id": W.A, "view": "boss"}))
    assert code == 0 and d["ok"] is True
    assert not [e for e in d["events"] if e["type"] == "worker_done" and e.get("task_id") == W.T_A1]
    rest = [e for e in ok[1]["events"] if not (e["type"] == "worker_done" and e.get("task_id") == W.T_A1)]
    assert [(e["type"], e.get("title")) for e in d["events"]] == [(e["type"], e.get("title")) for e in rest]


# ---------------------------------------------------------------- fix1-2：工程原型別的推導 escalation
def test_derived_escalations_by_origin_and_needs(tree):
    evs = [dict(type="escalation", kind="dispatch_failed", needs="Operator", title="派工失敗"),
           dict(type="escalation", kind="plan_invalid", needs="Operator", title="排單壞"),
           dict(type="escalation", kind="foo_unknown", needs="Operator", title="未知工程"),
           dict(type="escalation", needs="CEO", title="給 CEO"),
           dict(type="escalation", title="沒有 needs 的出錯", step="a1"),
           dict(type="escalation", needs="Operator", title="暫停：等Operator", text="等Operator"),
           dict(type="escalation", kind="step_failed", needs="Operator", title="步驟失敗", step="a1", text="品管不過"),
           dict(type="dispatch", title="給 agent 的指令", text="很長"),
           dict(type="qc", title="品管第 1 輪")]
    code, out = inproc(tree, dict(op="boss_events", events=evs))
    assert [(e["title"], e["meta"].get("reason")) for e in out] == [("暫停：等Operator", "等Operator"), ("步驟失敗", "品管不過")]
    assert out[1]["step"] == "a1"


# ---------------------------------------------------------------- Codex r1 高：巢狀 meta／data 的工程欄位
def test_nested_engineering_fields_do_not_leak(tree):
    boss, chief = dict(kind="boss", id="web"), dict(kind="ceo", id="chief")
    lines = [W.ev(1, "run_start", "2026-10-19T10:00:00+08:00", boss, "需求", "做", to=chief,
                  meta=dict(report="ENGINEERING_META", note="留著", deep=dict(evidence=["x"], ok=1)),
                  data=dict(attach=[dict(path="a.md", report="ENG2")])),
             W.ev(2, "plan", "2026-10-19T10:01:00+08:00", chief, "排單", "x", step_id="plan",
                  data=dict(items=[dict(id="a1", artifacts=["leak.png"], brief="查")], integrate="合併")),
             W.ev(3, "analysis", "2026-10-19T10:00:30+08:00", chief, "分析", "x",
                  data=dict(groups=[], report="分析本體合法欄位", evidence="分析本體也留"))]
    (tree / "runs" / W.A / "timeline.jsonl").write_bytes(
        ("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n").encode("utf-8"))
    d = call(tree, "thread", {"run_id": W.A, "view": "boss"})[1]
    raw = json.dumps(d["events"], ensure_ascii=False)
    assert "ENGINEERING_META" not in raw and "ENG2" not in raw and "leak.png" not in raw
    assert not (keys_deep(d["events"]) & ENG_KEYS)
    k = {e.get("kind"): e for e in d["events"] if e.get("source") == "timeline"}
    assert k["run_start"]["meta"]["meta"] == dict(note="留著", deep=dict(ok=1))
    assert k["run_start"]["meta"]["attach"] == [dict(path="a.md")]
    assert k["plan"]["meta"]["items"] == [dict(id="a1", brief="查")]
    assert k["analysis"]["meta"]["analysis"] == dict(groups=[], report="分析本體合法欄位", evidence="分析本體也留")
    e = call(tree, "thread", {"run_id": W.A, "view": "eng"})[1]
    assert "ENGINEERING_META" in json.dumps(e["events"], ensure_ascii=False)  # eng 原樣


# ---------------------------------------------------------------- Codex r2：推導 worker_done 的巢狀摘要、計數失敗時壞 run
def test_derived_worker_summary_nested_engineering_does_not_leak(tree):
    devtree.putj(tree / "tasks" / W.T_A1 / "worker_done.json",
                 dict(outcome="succeeded", result_path="facts.md",
                      summary=dict(changed=dict(report="DERIVED_SECRET", what="改了底稿"), found="有出處", left="無",
                                   evidence=["SECRET_EV"])))
    d = call(tree, "thread", {"run_id": W.A, "view": "boss"})[1]
    w = [e for e in d["events"] if e["type"] == "worker_done" and e.get("task_id") == W.T_A1][0]
    raw = json.dumps(d["events"], ensure_ascii=False)
    assert "DERIVED_SECRET" not in raw and "SECRET_EV" not in raw
    assert w["summary3"]["changed"] == dict(what="改了底稿") and w["summary3"]["found"] == "有出處"
    assert "DERIVED_SECRET" not in w["text"] and "發現什麼：有出處" in w["text"]
    assert w["meta"]["summary"] == dict(changed=dict(what="改了底稿"), found="有出處", left="無")


def test_broken_run_kept_even_when_count_fails(tree):
    (tree / "runs" / "run_20261019_120000_bbbbbb").mkdir()
    (tree / "runs" / "run_20261019_120000_bbbbbb" / "run.json").write_bytes(b"{broken")
    code, d = inproc(tree, dict(op="count_fails", payload={}))
    assert code == 0 and d["ok"] is True and "計數失敗" in d["needs_boss_error"]
    assert all(t["needs_boss"] is None for t in d["trees"] if not t.get("broken"))
    bad = [t for t in d["trees"] if t["run_id"] == "run_20261019_120000_bbbbbb"]
    assert len(bad) == 1 and bad[0]["status"] == "error" and bad[0]["needs_boss"] == 0
    assert any(w["run_id"] == "run_20261019_120000_bbbbbb" and w["level"] == "bad" for w in d["warnings"])
    assert any(t["run_id"] == W.A for t in d["trees"])


# ---------------------------------------------------------------- Codex r3：結案檔兄弟欄位、後端判壞但讀得到的 run
@pytest.mark.parametrize("field", ["outcome", "result_path", "revision"])
def test_derived_worker_sibling_fields_never_carry_objects(tree, field):
    rec = dict(outcome="succeeded", result_path="facts.md", revision=2, summary=dict(changed="改", found="有", left="無"))
    rec[field] = dict(report="SIBLING_SECRET", x=1)
    devtree.putj(tree / "tasks" / W.T_A1 / "worker_done.json", rec)
    code, d = call(tree, "thread", {"run_id": W.A, "view": "boss"})
    assert code == 0 and "SIBLING_SECRET" not in json.dumps(d, ensure_ascii=False)
    w = [e for e in d["events"] if e["type"] == "worker_done" and e.get("task_id") == W.T_A1][0]
    assert w["summary3"] == dict(changed="改", found="有", left="無")
    where = w if field in ("outcome", "result_path") else w["meta"]
    assert not isinstance(where.get(field), dict)  # 型別不對的整欄不帶，不把物件搬上主頁
    if field != "revision":
        assert w["meta"]["revision"] == 2
    if field != "result_path":
        assert w["result_path"] == "facts.md"


def test_monitor_follows_backend_when_it_rejects_a_readable_run(tree):
    code, d = inproc(tree, dict(op="reject_run", run_id=W.A, payload={"limit": 20}))
    assert code == 0 and d["ok"] is True
    a = [t for t in d["trees"] if t["run_id"] == W.A]
    assert len(a) == 1 and a[0]["status"] == "error" and a[0]["broken"] is True and a[0]["needs_boss"] == 0
    assert a[0]["rows"] == [] and "注入" in (a[0]["reason"] or "")
    assert any(w["run_id"] == W.A and w["level"] == "bad" for w in d["warnings"])
    assert not [x for x in d["running"] if x["run_id"] == W.A]


# ---------------------------------------------------------------- Codex r4：內部 run_id 與資料夾不符、load_all 整個失敗
def test_monitor_does_not_list_a_run_whose_id_mismatches_its_folder(tree):
    folder, inner = "run_20261019_130000_ffffff", "run_20261019_130000_gggggg"
    r = json.loads((tree / "runs" / W.A / "run.json").read_bytes().decode("utf-8"))
    r.update(run_id=inner, status="done", order=9, request="冒名的任務")
    devtree.putj(tree / "runs" / folder / "run.json", r)
    code, d = call(tree, "monitor", {"limit": 20})
    assert code == 0
    ids = {t["run_id"]: t for t in d["trees"]}
    assert inner not in ids and "冒名的任務" not in json.dumps(d["trees"], ensure_ascii=False)
    assert ids[folder]["status"] == "error" and ids[folder]["broken"] is True and ids[folder]["needs_boss"] == 0
    assert ids[W.A]["status"] == "running" and ids[W.A]["rows"]


def test_monitor_falls_back_to_own_read_when_load_all_fails(tree):
    code, d = inproc(tree, dict(op="load_all_fails", payload={"limit": 20}))
    assert code == 0 and d["ok"] is True and "load_all 失敗" in d["needs_boss_error"]
    a = [t for t in d["trees"] if t["run_id"] == W.A]
    assert len(a) == 1 and a[0]["status"] == "running" and a[0]["rows"] and a[0]["needs_boss"] is None
