"""階段 2-C 資料隔離（2026-10-20）看板資料層：thread 的 view（boss／eng／all）、agents 依 run 篩、agent-launch 轉交
run_id／step_id、monitor 帶後端整棵樹 needs_boss。子程序跑真的 board_api.py --root（臨時樹），不連 8791、不起程序。
對照後端 D 框 artifacts/C_isolation_20261020/board_patch.md「建議新增的 web/tests 測試」1～7 與 fix1 1～5。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess

import pytest

import devtree
import wo3_support as W
import toolpath
from test_wo3_board_api import BOARD, call

OWNER = {"run_start", "analysis", "analysis_confirmed", "plan", "child_run", "question", "reply", "gate_created",
        "gate_resolved", "worker_done", "step_failed", "run_paused", "run_done"}
ENG_KEYS = {"artifacts", "evidence", "report", "receipts", "pairs", "heartbeat", "attempts", "qc", "qc_receipt",
            "qc_receipts", "qc_receipt_path", "qc_report", "qc_report_path", "full"}
ANALYSIS = dict(groups=[dict(team="video", why="要影片")], skip=["research"], steps=["a", "b"], max_tasks=4,
                deliver_dir="D:\\x", questions=["幾秒？"], report="分析本體內的合法業務欄位")


@pytest.fixture
def tree(tmp_path):
    return W.build(tmp_path / "tree")


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def keys_deep(v, skip_analysis=True):
    """事件裡所有字典鍵（分析本體 meta.analysis 內的鍵是業務資料，不算）。"""
    out = set()
    if isinstance(v, dict):
        for k, x in v.items():
            out.add(k)
            if not (skip_analysis and k == "analysis"):
                out |= keys_deep(x, skip_analysis)
    elif isinstance(v, list):
        for x in v:
            out |= keys_deep(x, skip_analysis)
    return out


def full_timeline(tree):
    """13 種Operator事件＋工程事件＋未知型別；Operator事件帶工程欄位，看會不會漏到 boss。"""
    boss, chief, writer, sysa = (dict(kind="boss", id="web"), dict(kind="ceo", id="chief"), dict(kind="bot", id="writer"),
                                 dict(kind="system", id="teamrun"))
    leak = dict(artifacts=["x.png"], evidence=["e.md"], report="r.md", receipts=["q"], attempts=[1], qc_receipt_path="q.md")
    E = W.ev
    lines = [
        E(1, "run_start", "2026-10-19T10:00:00+08:00", boss, "Operator需求", "做介紹包", to=chief,
          data=dict(kind="chief", team=None, require=["video"], attach=["a.md"], **leak)),
        E(2, "analysis", "2026-10-19T10:00:30+08:00", chief, "主 CEO 分析", "建議兩隊", data=dict(ANALYSIS)),
        E(3, "analysis_confirmed", "2026-10-19T10:00:40+08:00", boss, "Operator確認", "好",
          data=dict(groups=["video"], removed=["research"], added=[], deliver_dir="D:\\x", answer="好", **leak)),
        E(4, "plan", "2026-10-19T10:01:00+08:00", chief, "排單", "先查再寫", step_id="plan",
          data=dict(items=[dict(id="a1")], integrate="合併", **leak)),
        E(5, "instruction", "2026-10-19T10:02:00+08:00", chief, "給 agent 的完整指令", "很長的指令", task_id=W.T_A1),
        E(6, "child_run", "2026-10-19T10:05:00+08:00", chief, "交給影音隊", "寫腳本", step_id="a2",
          data=dict(child_run_id=W.C, team="video", inputs=["facts.md"], **leak)),
        E(7, "question", "2026-10-19T10:20:00+08:00", writer, "writer 提問 q1", "要幾秒？", run_id=W.C, task_id=W.T_CI1,
          data=dict(question_id="q1", question="要幾秒？", options=["30", "60"])),
        E(8, "reply", "2026-10-19T10:21:00+08:00", boss, "Operator回答 q1", "60", run_id=W.C, task_id=W.T_CI1,
          data=dict(question_id="q1", answer="60")),
        E(9, "gate_created", "2026-10-19T10:22:00+08:00", chief, "決策閘 g1", "要配樂嗎", step_id="g1",
          data=dict(gate_id="g1", question="要配樂嗎", options=["可", "不可"], before=["integrate"], from_plan=True)),
        E(10, "gate_resolved", "2026-10-19T10:23:00+08:00", boss, "放行 g1", "可", step_id="g1",
          data=dict(gate_id="g1", decision="approve", question="要配樂嗎", answer="可")),
        E(11, "worker_done", "2026-10-19T10:30:00+08:00", writer, "writer 結案", "改了什麼：腳本", run_id=W.C,
          task_id=W.T_CI1, data=dict(outcome="succeeded", summary=dict(changed="腳本", found="字卡長", left="配樂"),
                                     result_path="x.md", revision=2, **leak)),
        E(12, "step_failed", "2026-10-19T10:31:00+08:00", sysa, "步驟失敗", "品管兩驗不過", step_id="a1",
          data=dict(error="qc fail", **leak)),
        E(13, "dispatch_failed", "2026-10-19T10:32:00+08:00", sysa, "派工失敗", "8791 沒回", needs="Operator"),
        E(14, "plan_invalid", "2026-10-19T10:33:00+08:00", sysa, "排單格式壞", "JSON 壞", needs="Operator"),
        E(15, "heartbeat", "2026-10-19T10:34:00+08:00", sysa, "心跳", "還活著"),
        E(16, "foo_new_kind", "2026-10-19T10:35:00+08:00", sysa, "新型別", "不認得"),
        E(17, "run_paused", "2026-10-19T10:36:00+08:00", sysa, "暫停", "等Operator", data=dict(kind="auto", reason="品管")),
        E(18, "run_done", "2026-10-19T10:40:00+08:00", chief, "完成", "交付", data=dict(final_result="D:\\x\\final.md")),
    ]
    tl = tree / "runs" / W.A / "timeline.jsonl"
    tl.write_bytes(("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n").encode("utf-8"))
    return tl


def by_kind(events):
    out = {}
    for e in events:
        out.setdefault(e.get("kind"), e)
    return out


# ---------------------------------------------------------------- 1. view 參數
def test_thread_default_view_is_all_and_unchanged(tree):
    W.write_timeline(tree)
    d0 = call(tree, "thread", {"run_id": W.A})[1]
    da = call(tree, "thread", {"run_id": W.A, "view": "all"})[1]
    de = call(tree, "thread", {"run_id": W.A, "view": "eng"})[1]
    assert d0["view"] == "all" and da["view"] == "all" and de["view"] == "eng"
    for k in ("events", "outputs", "pairs", "head", "source"):
        assert d0[k] == da[k] == de[k], k  # eng 與 all 都看全貌，只多 view 欄
    assert d0["pairs"] and d0["outputs"]["qc"]
    for bad in ("OWNER", "x", ""):
        assert call(tree, "thread", {"run_id": W.A, "view": bad})[1]["code"] == "BAD_ARG"
    assert call(tree, "thread", {"run_id": W.A, "view": 1})[1]["code"] == "BAD_ARG"
    assert call(tree, "thread", {"id": W.T_SOLO, "view": "nope"})[1]["code"] == "BAD_ARG"


# ---------------------------------------------------------------- 2／fix1-1／fix1-4：事件流投影
def test_boss_keeps_only_boss_events_with_full_payloads_and_source_untouched(tree):
    tl = full_timeline(tree)
    before = sha(tl)
    code, d = call(tree, "thread", {"run_id": W.A, "view": "boss"})
    assert code == 0 and d["view"] == "boss" and sha(tl) == before  # 原檔逐位元組不變
    assert "pairs" not in d and d["outputs"] == {"final_result": None}
    tlev = [e for e in d["events"] if e.get("source") == "timeline"]
    kinds = {e["kind"] for e in tlev}
    assert kinds == OWNER  # 13 種都在；instruction／dispatch_failed／plan_invalid／heartbeat／未知型別都不在
    assert not (keys_deep(d["events"]) & ENG_KEYS), keys_deep(d["events"]) & ENG_KEYS
    k = by_kind(tlev)
    assert k["run_start"]["meta"]["require"] == ["video"] and k["run_start"]["meta"]["attach"] == ["a.md"]
    assert k["run_start"]["meta"]["kind"] == "chief" and k["run_start"]["kind"] == "run_start"
    assert k["plan"]["meta"]["items"] == [dict(id="a1")] and k["plan"]["meta"]["integrate"] == "合併"
    assert k["analysis"]["meta"]["analysis"] == ANALYSIS  # 完整分析本體（含 report 這種業務鍵）
    ac = k["analysis_confirmed"]["meta"]
    assert (ac["groups"], ac["removed"], ac["added"], ac["deliver_dir"], ac["answer"]) == (["video"], ["research"], [],
                                                                                          "D:\\x", "好")
    g = k["gate_created"]
    assert g["gate_id"] == "g1" and g["options"] == ["可", "不可"] and g["resolved"] is True
    assert g["meta"]["question"] == "要配樂嗎" and g["meta"]["before"] == ["integrate"] and g["meta"]["from_plan"] is True
    gr = k["gate_resolved"]
    assert gr["gate_id"] == "g1" and gr["decision"] == "approve" and gr["meta"]["answer"] == "可"
    cr = k["child_run"]
    assert cr["child_run_id"] == W.C and cr["child_run"] == W.C and cr["meta"]["inputs"] == ["facts.md"]
    q = k["question"]
    assert q["question_id"] == "q1" and q["options"] == ["30", "60"] and q["resolved"] is True
    assert k["reply"]["meta"]["answer"] == "60"
    wd = k["worker_done"]
    assert wd["outcome"] == "succeeded" and wd["result_path"] == "x.md" and wd["meta"]["revision"] == 2
    assert wd["summary3"] == dict(changed="腳本", found="字卡長", left="配樂")
    assert wd["meta"]["summary"] == dict(changed="腳本", found="字卡長", left="配樂")
    sf = k["step_failed"]
    assert sf["step"] == "a1" and sf["meta"]["error"] == "qc fail" and sf["meta"]["reason"] == "品管兩驗不過"
    rp = k["run_paused"]
    assert rp["kind"] == "run_paused" and rp["meta"]["kind"] == "auto" and rp["meta"]["reason"] == "品管"
    assert k["run_done"]["meta"]["final_result"] == "D:\\x\\final.md"
    # eng 原欄位完整
    e = call(tree, "thread", {"run_id": W.A, "view": "eng"})[1]
    ek = by_kind([x for x in e["events"] if x.get("source") == "timeline"])
    assert ek["worker_done"]["artifacts"] == ["x.png"] and {"instruction", "dispatch_failed", "plan_invalid",
                                                           "heartbeat", "foo_new_kind"} <= set(ek)
    assert sha(tl) == before


# ---------------------------------------------------------------- 3／fix1-2／fix1-3：三種來源與推導事件
def test_boss_derived_only_drops_engineering_and_reads_worker_summary(tree):
    # 沒有事件流（source=derived）：推導的指令、品管、心跳、略過、出錯都只在 eng
    wd = tree / "tasks" / W.T_A1 / "worker_done.json"
    devtree.putj(wd, dict(outcome="succeeded", summary=dict(changed="查了事實", found="三條有出處", left="無"),
                          result_path="facts.md", revision=1, artifacts=["leak.png"]))
    code, d = call(tree, "thread", {"run_id": W.A, "view": "boss"})
    assert code == 0 and d["source"] == "derived" and "pairs" not in d
    types = {e["type"] for e in d["events"]}
    assert not types & {"dispatch", "qc", "heartbeat", "status"}, types
    assert not (keys_deep(d["events"]) & ENG_KEYS)
    w = [e for e in d["events"] if e["type"] == "worker_done" and e.get("task_id") == W.T_A1][0]
    assert w["summary3"] == dict(changed="查了事實", found="三條有出處", left="無")
    assert w["text"] == "改了什麼：查了事實\n發現什麼：三條有出處\n還剩什麼：無"  # 不拿結果正文當摘要
    assert w["meta"]["revision"] == 1 and w["result_path"] == "facts.md"
    assert [e["seq"] for e in d["events"]] == list(range(1, len(d["events"]) + 1))
    # 舊物件沒有三行摘要：顯示缺摘要提示
    devtree.putj(wd, dict(outcome="succeeded"))
    w = [e for e in call(tree, "thread", {"run_id": W.A, "view": "boss"})[1]["events"]
         if e["type"] == "worker_done" and e.get("task_id") == W.T_A1][0]
    assert w["text"] == "（舊資料沒有三行摘要）" and "summary3" not in w
    # 壞 JSON、非物件 JSON、缺檔：只略過那一則，其他照常、回應 200
    for raw in (b"{not json", b"[1, 2]", None):
        if raw is None:
            wd.unlink()
        else:
            wd.write_bytes(raw)
        code, d = call(tree, "thread", {"run_id": W.A, "view": "boss"})
        assert code == 0 and not [e for e in d["events"] if e["type"] == "worker_done" and e.get("task_id") == W.T_A1]
        assert {"request", "plan"} <= {e["type"] for e in d["events"]}


def test_boss_escalations_need_boss_and_non_engineering_origin(tree):
    # 推導的步驟出錯（沒有 needs）只在 eng；暫停（needs Operator）進 boss 當 run_paused
    W.fail_step(tree, W.A, "a1")
    e = call(tree, "thread", {"run_id": W.A, "view": "eng"})[1]["events"]
    assert any(x["type"] == "escalation" and not x.get("needs") for x in e)
    b = call(tree, "thread", {"run_id": W.A, "view": "boss"})[1]["events"]
    esc = [x for x in b if x["type"] == "escalation"]
    assert esc and all(x.get("needs") == "Operator" for x in esc)
    # timeline＋derived：事件流的 dispatch_failed／plan_invalid 即使 needs Operator也不進 boss
    full_timeline(tree)
    d = call(tree, "thread", {"run_id": W.A, "view": "boss"})[1]
    assert d["source"] == "timeline+derived"
    assert not {x.get("kind") for x in d["events"]} & {"dispatch_failed", "plan_invalid", "heartbeat", "instruction"}
    assert not (keys_deep(d["events"]) & ENG_KEYS)


# ---------------------------------------------------------------- 4：子樹與單 task 邊界
def test_boss_child_run_and_single_task_boundaries(tree):
    full_timeline(tree)
    d = call(tree, "thread", {"run_id": W.C, "view": "boss"})[1]
    assert d["events"] and {e.get("run_id") for e in d["events"]} <= {W.C}
    q = [e for e in d["events"] if e.get("kind") == "question"][0]
    assert q["resolved"] is True  # 回答在同一子樹，boss 過濾不影響 resolved
    devtree.putj(tree / "tasks" / W.T_CI1 / "job_ref.json", dict(job_id=W.J_CI1, run_id=W.C))  # run 派出的工單
    t = call(tree, "thread", {"id": W.T_CI1, "view": "boss"})[1]
    assert t["view"] == "boss" and "pairs" not in t
    assert {e.get("task_id") for e in t["events"] if e.get("source") == "timeline"} == {W.T_CI1}
    assert not (keys_deep(t["events"]) & ENG_KEYS)


# ---------------------------------------------------------------- 5／6：agents 依 run 篩、launch 轉交歸屬
def launch(tree, **kw):
    p = dict(engine="claude", bot="scout", prompt="做事")
    p.update(kw)
    return call(tree, "agent-launch", p)


def test_agent_launch_forwards_run_and_step(tree):
    code, d = launch(tree, run_id=W.C, step_id="i1", start=True)
    assert code == 0 and d["started"] is False and "BOTFORGE_DEV_ALLOW_START" in d["start_held"]  # 測試樹不起程序
    rec = json.loads((tree / "tasks" / d["task_id"] / "agent.json").read_bytes().decode("utf-8"))
    assert rec["run_id"] == W.C and rec["step_id"] == "i1"
    assert launch(tree, step_id="i1")[1]["code"] == "BAD_ARG"  # step 要搭 run
    assert launch(tree, run_id=W.C, step_id="nope")[1]["code"] == "BAD_ARG"
    assert launch(tree, run_id="run_20991231_000000_ffffff")[1]["code"] == "NOT_FOUND"
    assert launch(tree, run_id="bad")[1]["code"] == "BAD_ID"
    assert launch(tree, run_id=5)[1]["code"] == "BAD_ARG"
    code, d = launch(tree)  # 不帶歸屬照舊
    rec = json.loads((tree / "tasks" / d["task_id"] / "agent.json").read_bytes().decode("utf-8"))
    assert code == 0 and rec.get("run_id") is None


NO_LAUNCHER = """
import json, sys
sys.path.insert(0, sys.argv[1])
import board_api as B
B.launcher_module = lambda: None  # 模擬工單 1 agents.py 不在
f = B.load_forge(sys.argv[2])
out = [B.call(f, "agent-launch", json.loads(a)) for a in sys.argv[3:]] + [B.call(f, "agents", {"run_id": %r})]
sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
"""


def test_without_launcher_no_fake_cell_with_ownership(tree):
    agents_file, _ = W.status_files(tree)
    before = sha(agents_file)
    env = dict(os.environ, PYTHONUTF8="1", BOTFORGE_AGENTS_FILE=str(agents_file), BOTFORGE_AGENTS_FAKE_WRITABLE="1")
    args = [json.dumps(dict(engine="claude", bot="scout", prompt="x", run_id=W.C)),
            json.dumps(dict(engine="claude", bot="scout", prompt="x", step_id="i1"))]
    p = subprocess.run([str(toolpath.resolve("python")), "-c", NO_LAUNCHER % W.A, str(BOARD.parent), str(tree)] + args,
                       capture_output=True, env=env, timeout=60)
    res = json.loads(p.stdout.decode("utf-8"))
    assert [r[1].get("code") for r in res] == ["LAUNCHER_PENDING"] * 3, res
    assert sha(agents_file) == before  # 假資料副本沒有被寫進帶歸屬的格


def test_agents_run_filter_is_subtree_only(tree):
    ta = launch(tree, run_id=W.A, step_id="a1")[1]["task_id"]
    tc = launch(tree, run_id=W.C, step_id="i1")[1]["task_id"]
    tn = launch(tree)[1]["task_id"]
    allc = call(tree, "agents", {})[1]
    assert {ta, tc, tn} <= {a.get("task_id") for a in allc["agents"]}
    assert any(a.get("kind") in ("job", "session", "cell") for a in allc["agents"])  # 全域有狀態檔的格
    d = call(tree, "agents", {"run_id": W.A})[1]
    ids = {a.get("task_id") for a in d["agents"]}
    assert ids == {ta, tc} and d["total"] == 2 and d["run_id"] == W.A  # 根含子 run；不混全域、不混無歸屬
    assert {a.get("task_id") for a in d["mybots"]} == ids and sum(d["counts"].values()) == 2
    assert all(a["kind"] == "launched" for a in d["agents"]) and d["source"] == "launched"
    cell = [a for a in d["agents"] if a["task_id"] == tc][0]
    assert cell["run_id"] == W.C and cell["step_id"] == "i1"
    c = call(tree, "agents", {"run_id": W.C})[1]
    assert {a.get("task_id") for a in c["agents"]} == {tc} and c["total"] == 1
    assert call(tree, "agents", {"run_id": "run_20991231_000000_ffffff"})[1]["code"] == "NOT_FOUND"
    assert call(tree, "agents", {"run_id": "bad"})[1]["code"] == "BAD_ID"
    assert call(tree, "agents", {"run_id": 3})[1]["code"] == "BAD_ARG"


# ---------------------------------------------------------------- 7：monitor 帶整棵樹 needs_boss
def set_run(tree, rid, fn):
    p = tree / "runs" / rid / "run.json"
    run = json.loads(p.read_bytes().decode("utf-8"))
    fn(run)
    devtree.putj(p, run)


def test_monitor_needs_boss_counts_whole_tree(tree):
    t = call(tree, "monitor", {})[1]["trees"][0]
    assert t["run_id"] == W.A and t["needs_boss"] == 0
    set_run(tree, W.A, lambda r: r["steps"].append(W.step("g_confirm", "gate", None, "waiting", question="確認？")))
    set_run(tree, W.C, lambda r: r["steps"].append(W.step("g1", "gate", None, "waiting", question="配樂？")))
    devtree.putj(tree / "tasks" / W.T_CI1 / "protocol.json",
                 dict(v=1, task_id=W.T_CI1, questions=[dict(id="q1", status="pending", question="幾秒？")],
                      instructions=[]))
    d = call(tree, "monitor", {})[1]
    t = [x for x in d["trees"] if x["run_id"] == W.A][0]
    assert t["needs_boss"] == 3 and t["needs_boss_detail"] == dict(confirms=1, gates=1, questions=1)
    assert d["needs_boss_error"] is None
    # 回答、放行後歸零
    devtree.putj(tree / "tasks" / W.T_CI1 / "protocol.json",
                 dict(v=1, task_id=W.T_CI1, questions=[dict(id="q1", status="answered")], instructions=[]))
    for rid in (W.A, W.C):
        set_run(tree, rid, lambda r: [s.update(status="approved") for s in r["steps"] if s["type"] == "gate"])
    t = [x for x in call(tree, "monitor", {})[1]["trees"] if x["run_id"] == W.A][0]
    assert t["needs_boss"] == 0
    # 壞 run 不拖垮
    (tree / "runs" / "run_20261019_120000_bbbbbb").mkdir()
    (tree / "runs" / "run_20261019_120000_bbbbbb" / "run.json").write_bytes(b"{broken")
    code, d = call(tree, "monitor", {})
    assert code == 0 and [x for x in d["trees"] if x["run_id"] == W.A][0]["needs_boss"] == 0
    # 壞 run 不從清單消失：錯誤狀態保留、數字為零、警示一則
    bad = [x for x in d["trees"] if x["run_id"] == "run_20261019_120000_bbbbbb"]
    assert len(bad) == 1 and bad[0]["status"] == "error" and bad[0]["broken"] is True and bad[0]["needs_boss"] == 0
    assert bad[0]["reason"] and bad[0]["rows"] == []
    assert any(w["run_id"] == "run_20261019_120000_bbbbbb" and w["level"] == "bad" for w in d["warnings"])
