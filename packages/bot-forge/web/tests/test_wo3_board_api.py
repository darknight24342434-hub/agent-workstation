"""WO3（2026-10-19）board_api.py 的資料層測試：一律以子程序跑 `board_api.py --root <臨時樹> <動詞> --stdin`，
驗輸出約定（一份 JSON、結束碼 0／2）、對話串的推導與順序、成果區、timeline.jsonl 優先、進度監控、額度門檻、
開 agent 格（未接上回 LAUNCHER_PENDING、假資料副本可加一格）與預覽範圍。不連網、不碰真實樹。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from datetime import datetime, timedelta

import pytest

import toolpath
import wo3_support as W
from devtree import HOSTILE
from test_dev_server import WEB

BOARD = WEB / "board_api.py"


@pytest.fixture
def tree(tmp_path):
    return W.build(tmp_path / "tree")


def call(root, verb, payload, env=None, raw=None):
    e = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    agents, quota = W.status_files(root)
    e.update(BOTFORGE_AGENTS_FILE=str(agents), BOTFORGE_QUOTA_FILE=str(quota))
    e.pop("BOTFORGE_AGENTS_FAKE_WRITABLE", None)
    for k, v in (env or {}).items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    body = raw if raw is not None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    p = subprocess.run([str(toolpath.resolve("python")), str(BOARD), "--root", str(root), verb, "--stdin"],
                       input=body, capture_output=True, env=e, timeout=60)
    out = p.stdout
    assert not out.startswith(b"\xef\xbb\xbf")
    doc = json.loads(out.decode("utf-8"))
    assert (p.returncode == 0) == (doc.get("ok") is True) and p.returncode in (0, 2), (p.returncode, doc)
    return p.returncode, doc


def test_run_thread_tells_the_story_in_time_order(tree):
    code, d = call(tree, "thread", {"run_id": W.A})
    assert code == 0 and d["source"] == "derived" and d["head"]["kind"] == "run" and d["head"]["status"] == "running"
    ev = d["events"]
    assert [e["seq"] for e in ev] == list(range(1, len(ev) + 1))
    types = [e["type"] for e in ev]
    # Operator需求在最前；主CEO 想法；對各隊指令（分工單）；交給影音隊；PM 拆分；隊員收到的指令；交回成果；品管互驗；人工判通過
    assert types[0] == "request" and ev[0]["from"] == "Operator" and HOSTILE in ev[0]["text"]
    plan = [e for e in ev if e["type"] == "plan" and e["title"] == "主CEO的想法與分工"][0]
    assert "先讓斥候查事實" in plan["text"] and "```json" not in plan["text"]
    briefs = [e for e in ev if e["type"] == "dispatch" and e.get("brief")]
    assert {e["to"] for e in briefs} >= {"偵察<b>員</b>", "隊：影音隊", "寫手"}
    handoff = [e for e in ev if e["type"] == "handoff"][0]
    assert handoff["child_run"] == W.C and handoff["to"] == "隊：影音隊"
    pm = [e for e in ev if e["type"] == "plan" and e["run_id"] == W.C and "想法" in e["title"]][0]
    assert pm["from"] == "剪輯師" and HOSTILE in pm["text"]
    got = [e for e in ev if e["type"] == "dispatch" and e.get("task_id") == W.T_CI1][0]
    assert got["to"] == "寫手" and got["from"] == "剪輯師" and "給 writer 的完整指令" in got["text"] and got["model"] == "GPT-6.1 Sol"
    done = [e for e in ev if e["type"] == "worker_done"][0]
    assert done["from"] == "偵察<b>員</b>" and done["outcome"] == "succeeded" and done["text"] == "事實底稿完成，三條都有出處。"
    assert done["result_path"].endswith(W.J_A1 + ".result.md")
    qc = [e for e in ev if e["type"] == "qc"]
    assert len(qc) == 5 and {e["verdict"] for e in qc} == {"PASS", "FAIL"} and all(e["path"].endswith(".md") for e in qc)
    assert any("第 2 輪" in e["title"] and e["from"] == "GPT（Codex）" for e in qc)
    gate = [e for e in ev if e["type"] == "decision_gate"][0]
    assert gate["from"] == "Operator" and gate["resolved"] is True and "內容可用" in gate["text"]
    # 時間順序：需求 < 主CEO 想法 < 交給影音隊 < 寫手收到指令
    order = {id(e): i for i, e in enumerate(ev)}
    assert order[id(ev[0])] < order[id(plan)] < order[id(handoff)] < order[id(got)]
    # 人工判通過沒有動詞；reply／gate-resolve 由工單 1 提供（forge_json.verb_reply、teamrun.gate_resolve）
    assert d["caps"]["pending"] == [] and d["caps"]["actions"]["accept"] is True and "pause" in d["caps"]["control"]
    can = {(q["run_id"], q["step"]): q["can_approve"] for q in d["outputs"]["qc"]}
    assert not any(can.values())  # 沒有失敗的步驟（i1 派出中、其他已通過）就不給人工判通過
    W.fail_step(tree, W.C, "i1", write_result=False)  # 失敗但沒有結果檔：工單 1 會拒，按鈕也不給、改顯示原因
    _, d1 = call(tree, "thread", {"run_id": W.A})
    q1 = [q for q in d1["outputs"]["qc"] if (q["run_id"], q["step"]) == (W.C, "i1")][0]
    assert q1["can_approve"] is False and "沒有讀得到的結果檔" in q1["approve_blocker"]
    W.fail_step(tree, W.C, "i1")
    _, d2 = call(tree, "thread", {"run_id": W.A})
    can2 = {(q["run_id"], q["step"]): q["can_approve"] for q in d2["outputs"]["qc"]}
    assert can2[(W.C, "i1")] is True and sum(can2.values()) == 1


def test_outputs_list_the_deliverable_folder_results_qc_and_hashes(tree):
    _, d = call(tree, "thread", {"run_id": W.A})
    o = d["outputs"]
    assert len(o["deliver_dirs"]) == 1
    dd = o["deliver_dirs"][0]
    assert dd["path"].endswith(W.DELIV) and dd["exists"] and dd["total"] == 2
    assert {f["name"] for f in dd["files"]} == {"facts.md", os.path.join("99_發佈包", "介紹包.md")}
    steps = {(r["run_id"], r["step"]) for r in o["results"]}
    assert (W.A, "a1") in steps and (W.C, "i1") in steps
    a1 = [q for q in o["qc"] if q["step"] == "a1"][0]
    assert a1["verdict"] == "PASS" and a1["reviewer"] == "DeepSeek" and a1["rounds"] == 1
    plan = [q for q in o["qc"] if q["run_id"] == W.A and q["step"] == "plan"][0]
    assert plan["human"] == "人工判通過（Operator）" and plan["rounds"] == 2
    art = [a for a in o["artifacts"] if a["step"] == "a1"]
    assert len(art) == 1 and art[0]["verified"] is True
    assert [p["name"] for p in d["pairs"]] == [W.PAIR]


def test_timeline_jsonl_leads_and_qc_comes_from_job_files(tree):
    tl = W.write_timeline(tree)
    _, d = call(tree, "thread", {"run_id": W.A})
    assert d["source"] == "timeline+derived"
    kinds = [e.get("kind") for e in d["events"] if e.get("source") == "timeline"]
    assert kinds == ["run_start", "child_run", "question", "gate_created", "worker_done"]
    by = {e.get("kind"): e for e in d["events"] if e.get("source") == "timeline"}
    assert by["run_start"]["type"] == "request" and by["run_start"]["from"] == "Operator" and by["run_start"]["to"] == "主CEO"
    assert by["child_run"]["type"] == "handoff" and by["child_run"]["child_run"] == W.C
    q = by["question"]
    assert q["type"] == "question" and q["from"] == "寫手" and q["question_id"] == "q1" and q["resolved"] is False
    assert q["options"] == ["30", "60"] and q["task_id"] == W.T_CI1
    g = by["gate_created"]
    assert g["type"] == "decision_gate" and g["gate_id"] == "g1" and g["resolved"] is False
    wd = by["worker_done"]
    assert wd["outcome"] == "succeeded" and wd["summary3"] == {"changed": "寫了腳本", "found": "字卡太長", "left": "配樂"}
    assert wd["meta"] == {"extra_field": 1}
    derived = [e for e in d["events"] if e.get("source") != "timeline"]
    # 事件流已涵蓋的（需求、交給影音隊、寫手的結案）不重複；事件流沒記到的（排單想法、分工交代、收到的指令）保留
    assert "request" not in {e["type"] for e in derived}
    assert not [e for e in derived if e["type"] == "handoff" and e.get("child_run") == W.C]
    assert {e["type"] for e in derived} <= {"qc", "worker_done", "decision_gate", "plan", "dispatch"}
    assert any(e["type"] == "qc" for e in derived)  # 品管互驗事件流沒有，從 Jobs 的 qc.rN.md 補
    assert [e["task_id"] for e in derived if e["type"] == "worker_done"] == [W.T_A1]  # 有 worker_done 的工單不重複
    assert d["outputs"]["deliver_dirs"]  # 成果區仍由工單檔推導
    assert d["caps"]["actions"]["reply"] is True and d["caps"]["actions"]["gate-resolve"] is True
    assert d["caps"]["pending"] == [] and d["caps"]["actions"]["agent-launch"] is True
    # 回覆與放行之後，問題與閘標成已處理
    extra = [W.ev(6, "reply", "2026-10-19T10:22:00+08:00", dict(kind="boss", id="web"), "Operator 回覆 q1", "60", run_id=W.C,
                task_id=W.T_CI1, data=dict(question_id="q1")),
             W.ev(7, "gate_resolved", "2026-10-19T10:23:00+08:00", dict(kind="boss", id="web"), "決策閘 g1：放行", "",
                step_id="g1", data=dict(gate_id="g1", decision="approve"))]
    with tl.open("ab") as fh:
        fh.write(("\n".join(json.dumps(x, ensure_ascii=False) for x in extra) + "\n").encode("utf-8"))
    _, d2 = call(tree, "thread", {"run_id": W.A})
    by2 = {e.get("kind"): e for e in d2["events"] if e.get("source") == "timeline"}
    assert by2["question"]["resolved"] is True and by2["gate_created"]["resolved"] is True and by2["reply"]["type"] == "reply"
    # 看子 run：只留子樹的事件
    _, dc = call(tree, "thread", {"run_id": W.C})
    assert {e.get("run_id") for e in dc["events"]} == {W.C}


def test_late_timeline_does_not_swallow_derived_story_and_qc_is_not_doubled(tree):
    """舊 run 後來才開始記事件流（只有一則晚到的狀態）：需求、想法、指令都要留著；事件流若也寫了某張的品管，Jobs 那份不重複。"""
    tl = tree / "runs" / W.A / "timeline.jsonl"
    lines = [W.ev(1, "run_control", "2026-10-19T11:00:00+08:00", dict(kind="boss", id="web"), "暫停", "Operator手動暫停"),
             W.ev(2, "qc", "2026-10-19T11:01:00+08:00", dict(kind="system", id="qc"), "品管", "PASS", job_id=W.J_A1,
                  data=dict(round=1)),
             W.ev(3, "qc", "2026-10-19T11:02:00+08:00", dict(kind="system", id="qc"), "品管第 2 輪", "FAIL",
                  job_id=W.J_PLAN, data=dict(round=2)),
             W.ev(4, "qc", "2026-10-19T11:03:00+08:00", dict(kind="system", id="qc"), "品管（沒寫輪次）", "FAIL",
                  job_id=W.J_CI1)]
    tl.write_bytes(("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n").encode("utf-8"))
    _, d = call(tree, "thread", {"run_id": W.A})
    types = [e["type"] for e in d["events"]]
    assert d["source"] == "timeline+derived" and types[0] == "request"
    assert {"plan", "dispatch", "handoff", "worker_done", "decision_gate"} <= set(types)
    qc = lambda job: sorted((e.get("source") or "derived", e.get("round") or e.get("path", "")[-8:])
                            for e in d["events"] if e["type"] == "qc" and e.get("job_id") == job)
    assert qc(W.J_A1) == [("timeline", 1)]  # 同一張同一輪：事件流那則取代 Jobs 那則
    plan = qc(W.J_PLAN)  # 同一張不同輪：r1 由 Jobs 補、r2 用事件流，歷史不掉
    assert len(plan) == 2 and ("timeline", 2) in plan and any(s == "derived" and "r1.md" in r for s, r in plan)
    assert len(qc(W.J_CI1)) == 2  # 事件流沒寫輪次：不去重，兩則都留


def test_single_task_with_timeline_keeps_one_tool_step_record(tree):
    tl = tree / "tasks" / W.T_SOLO / "timeline.jsonl"
    tl.write_bytes((json.dumps(W.ev(1, "worker_done", "2026-10-19T11:04:00+08:00", dict(kind="bot", id="scout"),
                                    "scout 結案：succeeded", "改了什麼：寫好", run_id=None, task_id=W.T_SOLO,
                                    data=dict(outcome="succeeded")), ensure_ascii=False) + "\n").encode("utf-8"))
    _, d = call(tree, "thread", {"id": W.T_SOLO})
    assert d["source"] == "timeline+derived"
    assert [e["type"] for e in d["events"]].count("heartbeat") == 1
    assert [e["seq"] for e in d["events"]] == list(range(1, len(d["events"]) + 1))
    assert [e.get("source") for e in d["events"] if e["type"] == "worker_done"] == ["timeline"]


WO2_STATUS = dict(schema="mybots.status/1", generated_at="2026-10-19T13:40:43+08:00", counts=dict(working=1),
                  jobs=[dict(job_id="job_20261019_120000", title="寫腳本", bot="writer", run_id=W.C, engine="codex",
                             model="gpt-6.1-sol", state="blocked", attention="approval", detail="等Operator放行",
                             phase="execute", last_event_at="2026-10-19T13:40:00+08:00", work_dir="F:\\x")],
                  sessions=[dict(engine="claude", source="claude-hook", session_id="s1", cwd="BOTFORGE_HOME\\Project.X",
                                 state="working", attention=None, detail="執行工具 Bash", last_event_at="2026-10-19T13:41:00+08:00"),
                            dict(engine="engine:deepseek", session_id="s2", state="done", detail="結束")],
                  runs=[], errors=[])
NOW = time.time()
WO2_QUOTA = dict(schema="mybots.quota/1", generated_at="2026-10-19T13:40:43+08:00",
                 thresholds=dict(switch_at_percent=90.0, exhausted_at_percent=100.0, max_age_seconds=21600),
                 engines=dict(
                     claude=dict(status="near", source="claude-statusline", source_at=W.future(-0.02),
                                 source_at_epoch=NOW - 60,
                                 windows=[dict(id="five_hour", label="5 小時", used_percent=92.0, resets_at=W.future(3),
                                               resets_at_epoch=NOW + 3 * 3600),
                                          dict(id="seven_day", label="7 天", used_percent=25.0, reset_passed=True)]),
                     codex=dict(status="ok", windows=[dict(id="seven_day", label="7 天", used_percent=29.0,
                                                           resets_at_epoch=NOW + 48 * 3600)],
                                credits=dict(has_credits=True, unlimited=False, balance="62405.97"),
                                note="5 小時窗查無", source_at=W.future(-0.02), source_at_epoch=NOW - 60),
                     agy=dict(status="ok", windows=[], accounts=[
                         dict(slot="g1", tier="Pro", logged_in=True, needs_login=False, state="可用", calls_today=13),
                         dict(slot="g3", tier="Plus", logged_in=False, needs_login=True, state="需登入", calls_today=0)]),
                     minimax=dict(status="unknown", windows=[], calls_today=0, note="查無：mcode 沒有額度介面"),
                     pcs=dict(status="ok", reachable=True, gpus=[dict(name="RTX 5090", util_percent=1, mem_used_mb=2728,
                                                                    mem_total_mb=32607)],
                              services=dict(llama_8089=dict(up=False), tryout_8098=dict(up=True)), queue_total=0)),
                 errors=[])


def test_reads_wo2_status_and_quota_schema(tree):
    st, qu = tree / "wo2_status.json", tree / "wo2_quota.json"
    st.write_bytes(json.dumps(WO2_STATUS, ensure_ascii=False).encode("utf-8"))
    qu.write_bytes(json.dumps(WO2_QUOTA, ensure_ascii=False).encode("utf-8"))
    env = {"BOTFORGE_AGENTS_FILE": str(st), "BOTFORGE_QUOTA_FILE": str(qu)}
    a = call(tree, "agents", {}, env=env)[1]
    assert a["source"] == "live" and a["schema"] == "mybots.status/1" and a["total"] == 3
    assert [x["state"] for x in a["agents"]] == ["blocked", "working", "done"]  # 卡住排最前
    job = a["agents"][0]
    assert job["kind"] == "job" and job["bot_name"] == "寫手" and job["attention"] == "approval" and job["run_id"] == W.C
    assert a["agents"][1]["title"] == "Claude Code 會話（Project.X）" and a["agents"][2]["engine_label"] == "引擎層 deepseek"
    assert a["counts"] == {"working": 1, "blocked": 1, "waiting": 0, "done": 1}
    q = call(tree, "quota", {}, env=env)[1]
    e = {x["engine"]: x for x in q["engines"]}
    assert q["thresholds"]["bad_left"] == 10 and set(e) == {"claude", "codex", "agy", "minimax", "pcs_local"}
    assert e["claude"]["level"] == "bad" and e["claude"]["windows"][0]["name"] == "5h" and e["claude"]["windows"][0]["left_pct"] == 8
    assert e["claude"]["windows"][1]["reset_passed"] is True and e["claude"]["windows"][1]["used_pct"] == 0
    assert e["codex"]["level"] == "ok" and e["codex"]["credits"] == "餘額 62405.97"
    assert [x["level"] for x in e["agy"]["accounts"]] == ["ok", "bad"] and e["agy"]["level"] == "bad"
    assert e["minimax"]["level"] == "unknown" and e["minimax"]["calls_today"] == 0
    assert e["pcs_local"]["level"] == "ok" and e["pcs_local"]["gpu"]["name"] == "RTX 5090"
    assert "llama 8089 關" in e["pcs_local"]["services"] and "試寫台 8098 開" in e["pcs_local"]["services"]


def test_wrong_shape_json_is_an_error_but_empty_lists_are_fine(tree):
    def put(name, obj):
        p = tree / name
        p.write_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
        return str(p)
    for obj in ({}, {"schema": "mybots.status/1", "jobs": {}}, {"agents": "x"}, {"schema": "mybots.status/1"},
                {"schema": "mybots.status/1", "jobs": []}):
        assert call(tree, "agents", {}, env={"BOTFORGE_AGENTS_FILE": put("a.json", obj)})[1]["code"] == "STATUS_UNREADABLE", obj
    ok = call(tree, "agents", {}, env={"BOTFORGE_AGENTS_FILE": put("e.json", {"schema": "mybots.status/1", "jobs": [], "sessions": []})})[1]
    assert ok["ok"] is True and ok["total"] == 0
    for obj in (WO2_STATUS, {}, {"engines": "x"}):  # 狀態檔誤當額度檔、空物件、型別不對
        assert call(tree, "quota", {}, env={"BOTFORGE_QUOTA_FILE": put("q.json", obj)})[1]["code"] == "STATUS_UNREADABLE", obj


QUOTA_GATE = Path(os.environ.get("BOTFORGE_QUOTA_GATE_FILE") or WEB.parent.parent / "LLM_Router" / "quota_gate.py")


@pytest.mark.skipif(not QUOTA_GATE.is_file(), reason="needs the external dispatch-side LLM_Router quota_gate.py "
                    "(not shipped with this package; set BOTFORGE_QUOTA_GATE_FILE to run)")
def test_quota_time_rules_match_the_dispatch_gate(tree):
    """工單 2 格式的 claude／codex 直接用派工端 LLM_Router/quota_gate.engine_verdict 判，跟 8791／qc.py 同結論：
    重置已過不算、廠商撞限看對應窗、假值到期與沒時間戳都當查無。"""
    now = time.time()
    win = lambda used, reset, **kw: dict(id="five_hour", used_percent=used, resets_at_epoch=reset,
                                         resets_at=W.future((reset - now) / 3600), **kw)
    eng = lambda **kw: dict(dict(source_at=W.future(-0.03), source_at_epoch=now - 120), **kw)
    q = dict(schema="mybots.quota/1", thresholds=dict(switch_at_percent=90, max_age_seconds=21600), engines=dict(
        claude=eng(status="exhausted", windows=[win(100, now - 60, reset_passed=False)]),        # 已重置 → ok
        codex=eng(status="exhausted", limit_reached="primary",
                  windows=[win(15, now + 3600, slot="primary")]),                                   # 撞限未重置 → 紅
        a1=eng(status="exhausted", override_expires_at_epoch=now - 60, windows=[win(100, now + 3600)]),  # 假值到期 → 查無
        a2=dict(status="ok", source_at=None, windows=[win(15, now + 3600)])))                      # 沒時間戳 → 查無
    p = tree / "q.json"
    p.write_bytes(json.dumps(q).encode("utf-8"))
    e = {x["engine"]: x for x in call(tree, "quota", {}, env={"BOTFORGE_QUOTA_FILE": str(p)})[1]["engines"]}
    assert e["claude"]["windows"][0]["reset_passed"] is True and e["claude"]["level"] == "ok"
    assert e["codex"]["level"] == "bad" and e["codex"]["gate"]["level"] == "exhausted" and e["codex"]["limit_reached"] == "primary"
    assert e["a1"]["level"] == "unknown" and "假值已過期" in e["a1"]["stale_reason"]
    assert e["a2"]["level"] == "unknown" and "時間戳" in e["a2"]["stale_reason"]
    import importlib.util  # 同一份資料直接問派工端，四個引擎結論一致
    spec = importlib.util.spec_from_file_location("qg", str(QUOTA_GATE))
    qg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qg)
    want = {"ok": "ok", "exhausted": "bad", "near": "bad", "unknown": "unknown"}
    for k in ("claude", "codex", "a1", "a2"):
        assert want[qg.engine_verdict(q, k)["level"]] == e[k]["level"], k


def test_unreadable_status_files_are_errors_not_empty(tree):
    bad = tree / "half.json"
    bad.write_bytes(b'{"schema": "mybots.status/1", "jobs": [')
    for verb, envk in (("agents", "BOTFORGE_AGENTS_FILE"), ("quota", "BOTFORGE_QUOTA_FILE")):
        code, d = call(tree, verb, {}, env={envk: str(bad)})
        assert code == 2 and d["code"] == "STATUS_UNREADABLE", d
    arr = tree / "arr.json"
    arr.write_bytes(b"[]")
    assert call(tree, "quota", {}, env={"BOTFORGE_QUOTA_FILE": str(arr)})[1]["code"] == "STATUS_UNREADABLE"


def test_quota_edge_cases_unknown_exhausted_and_zero_threshold(tree):
    _, quota = W.status_files(tree)
    quota.write_bytes(json.dumps(dict(generated_at="2026-10-19T12:00:00+08:00", thresholds=dict(warn_left=0, bad_left=0),
        engines=[dict(engine="claude", windows=[dict(name="5h", used_pct=None), dict(name="7d", used_pct=10)]),
                 dict(engine="codex", windows=[dict(name="5h", used_pct=250)]),
                 dict(engine="agy", accounts=[dict(id="g1", calls_today=100, limit=100, logged_in=True),
                                              dict(id="g2", calls_today=None, limit=100, logged_in=True)]),
                 dict(engine="pcs_local", health="down", gpu=dict(name="RTX 5090")),
                 dict(engine="pcs2", gpu=dict(name="RTX 5090"))]), ensure_ascii=False).encode("utf-8"))
    d = call(tree, "quota", {})[1]
    e = {x["engine"]: x for x in d["engines"]}
    assert d["thresholds"] == {"warn_left": 0, "bad_left": 0}
    assert e["claude"]["windows"][0]["level"] == "unknown" and e["claude"]["level"] == "unknown"
    assert e["codex"]["windows"][0]["used_pct"] is None and e["codex"]["level"] == "unknown"
    assert e["agy"]["accounts"][0]["left_pct"] == 0 and e["pcs_local"]["level"] == "bad"
    assert e["agy"]["accounts"][1]["level"] == "unknown"  # 有上限沒計數：算不出來
    assert e["pcs2"]["level"] == "unknown"  # 只有 GPU 名稱、沒有健康資料：查無，不標正常
    # 門檻設 0 時，剩 0% 不算「低於」；預設門檻下用完一定是紅
    quota.write_bytes(json.dumps(dict(engines=[dict(engine="agy", accounts=[dict(id="g1", calls_today=100, limit=100,
                                                                                logged_in=True)])])).encode("utf-8"))
    d2 = call(tree, "quota", {})[1]
    assert d2["engines"][0]["accounts"][0]["level"] == "bad" and d2["engines"][0]["level"] == "bad"


def test_gate_steps_in_run_json_become_decision_gates(tree):
    path = tree / "runs" / W.A / "run.json"
    run = json.loads(path.read_bytes().decode("utf-8"))
    run["steps"].insert(3, W.step("g1", "gate", None, "waiting", question="要不要加配樂？", options=["可", "不可"],
                                  before=["integrate"], created_by="chief"))
    path.write_bytes(json.dumps(run, ensure_ascii=False).encode("utf-8"))
    _, d = call(tree, "thread", {"run_id": W.A})
    g = [e for e in d["events"] if e["type"] == "decision_gate" and e.get("gate_id") == "g1"][0]
    assert g["resolved"] is False and g["from"] == "主CEO" and "要不要加配樂" in g["title"] and g["options"] == ["可", "不可"]
    m = call(tree, "monitor", {})[1]
    gate = [s for s in m["trees"][0]["rows"][0]["steps"] if s["id"] == "g1"][0]
    assert gate["kind"] == "決策閘" and gate["state"] == "pending" and "等Operator" in gate["who"]


def test_single_task_thread_has_instruction_result_qc_and_tool_steps(tree):
    code, d = call(tree, "thread", {"id": W.T_SOLO})
    assert code == 0 and d["head"]["kind"] == "task" and d["head"]["bot"] == "scout"
    types = [e["type"] for e in d["events"]]
    assert types[0] == "dispatch" and "worker_done" in types and "qc" in types and "heartbeat" in types
    hb = [e for e in d["events"] if e["type"] == "heartbeat"][0]
    assert hb["title"] == "工具步驟 2 筆" and "讀檔" in hb["text"]


def test_thread_rejects_bad_input(tree):
    assert call(tree, "thread", {})[1]["code"] == "BAD_ARG"
    assert call(tree, "thread", {"run_id": W.A, "id": W.T_SOLO})[1]["code"] == "BAD_ARG"
    assert call(tree, "thread", {"run_id": "../x"})[1]["code"] == "BAD_ID"
    assert call(tree, "thread", {"run_id": "run_20990101_000000_abcdef"})[1]["code"] == "NOT_FOUND"
    assert call(tree, "thread", {"id": "task_20990101_000000_nobody"})[1]["code"] == "NOT_FOUND"
    assert call(tree, "thread", {"run_id": W.A, "x": 1})[1]["code"] == "BAD_ARG"
    assert call(tree, "thread", None, raw=b"[1]")[1]["code"] == "BAD_ARG"


def test_monitor_counts_models_usage_and_stuck_warning(tree):
    code, d = call(tree, "monitor", {})
    assert code == 0 and d["poll_seconds"] == 15 and len(d["trees"]) == 1
    t = d["trees"][0]
    assert t["run_id"] == W.A and t["used"] == 5 and t["cap"] == 15 and [r["run_id"] for r in t["rows"]] == [W.A, W.C]
    root = t["rows"][0]
    assert root["counts"] == {"passed": 2, "running": 1, "failed": 0, "pending": 1}
    a1 = [s for s in root["steps"] if s["id"] == "a1"][0]
    assert a1["model"] == "Claude Haiku" and a1["qc_model"] == "DeepSeek" and a1["planned"] is False
    integ = [s for s in root["steps"] if s["id"] == "integrate"][0]
    assert integ["planned"] is True and integ["model"] == "Claude Opus 5.5"
    child = t["rows"][1]
    assert child["current"] and child["current"][0]["job"] == W.J_CI1 and child["current"][0]["stall"] is True
    assert child["current"][0]["model"] == "GPT-6.1 Sol"
    assert any(w["level"] == "bad" and w["job"] == W.J_CI1 for w in d["warnings"])
    assert d["running"] and d["running"][0]["job"] == W.J_CI1


def test_quota_levels_follow_thresholds_and_unknown_stays_unknown(tree):
    code, d = call(tree, "quota", {})
    assert code == 0 and d["source"] == "live" and d["poll_seconds"] == 15
    e = {x["engine"]: x for x in d["engines"]}
    claude = e["claude"]["windows"]
    assert claude[0]["left_pct"] == 7 and claude[0]["level"] == "bad" and claude[1]["level"] == "ok"
    assert e["claude"]["level"] == "bad" and e["codex"]["windows"][1]["level"] == "warn" and e["codex"]["level"] == "warn"
    assert e["agy"]["level"] == "bad" and [a["logged_in"] for a in e["agy"]["accounts"]] == [True, True, False, True]
    assert e["minimax"]["level"] == "unknown" and "查無" in e["minimax"]["note"]
    assert e["pcs_local"]["gpu"]["name"] == "RTX 5090" and e["pcs_local"]["queue"] == 1
    assert d["stale_sec"] > 600  # 假額度檔的時間是 10-19 12:00，視為過期


def test_quota_and_agents_fall_back_to_fake_files_when_status_file_missing(tree):
    env = {"BOTFORGE_QUOTA_FILE": str(tree / "nope.json"), "BOTFORGE_AGENTS_FILE": str(tree / "nope2.json")}
    q = call(tree, "quota", {}, env=env)[1]
    a = call(tree, "agents", {}, env=env)[1]
    assert q["source"] == "fake" and q["path"].endswith("quota_fake.json") and q["stale_sec"] is None
    assert a["source"] == "fake" and all(x["fake"] for x in a["agents"])


def test_agents_normalise_states_and_attention(tree):
    agents, _ = W.status_files(tree)
    data = json.loads(agents.read_bytes().decode("utf-8"))
    data["agents"].append(dict(id="x", engine="claude", bot="scout", state="dancing", attention="nonsense"))
    agents.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    code, d = call(tree, "agents", {}, env={"BOTFORGE_AGENTS_FILE": str(agents)})
    assert code == 0 and d["source"] == "live" and d["states"] == ["working", "blocked", "waiting", "done"]
    states = [(x["bot"], x["state"], x["attention"]) for x in d["agents"]]
    assert ("auditor", "blocked", "approval") in states and ("scout", "unknown", None) in states
    assert {e["engine"] for e in d["engines"]} == {"claude", "codex", "agy", "pcs_local"}
    assert d["launcher"] is True  # 工單 1 的 agents.py 已在（WO1 收尾）


def test_agent_launch_registers_through_wo1_and_shows_a_cell(tree):
    """開格交給工單 1 的 agents.launch（任務必填、workdir、tasks/<tid>/agent.json）；--root（測試樹）時 start 擋下只登記。"""
    assert call(tree, "agent-launch", {"engine": "claude", "bot": "scout"})[1]["code"] == "BAD_ARG"  # 缺 prompt 欄
    assert call(tree, "agent-launch", {"engine": "claude", "bot": "scout", "prompt": "  "})[1]["code"] == "PROMPT_REQUIRED"
    assert call(tree, "agent-launch", {"engine": "claude", "bot": "scout", "prompt": "@C:\\x.md"})[1]["code"] == "BAD_ARG"
    code, d = call(tree, "agent-launch", {"engine": "claude", "bot": "scout", "prompt": "整理上傳區的檔名", "start": True})
    assert code == 0 and d["ok"] is True and d["started"] is False and d["runner_pid"] is None
    assert "BOTFORGE_DEV_ALLOW_START" in d["start_held"] and d["audit_id"].startswith("web_")
    rec = tree / "tasks" / d["task_id"] / "agent.json"
    assert rec.is_file() and d["agent_json"] == str(rec) and d["log_path"].endswith("agent.log")
    assert call(tree, "agent-launch", {"engine": "gpt", "bot": "scout", "prompt": "x"})[1]["code"] == "BAD_ARG"
    assert call(tree, "agent-launch", {"engine": "claude", "bot": "nobody", "prompt": "x"})[1]["code"] == "NOT_FOUND"
    assert call(tree, "agent-launch", {"engine": "claude", "bot": "scout", "prompt": "x", "cwd": "relative"})[1]["code"] == "BAD_ARG"
    a = call(tree, "agents", {})[1]
    first = a["agents"][0]
    assert first["kind"] == "launched" and first["id"] == d["pane_key"] and first["task_id"] == d["task_id"]
    assert first["state"] == "waiting" and first["attention"] == "input" and "只登記" in first["last_line"]
    assert first["title"] == "整理上傳區的檔名" and a["launcher"] is True
    # 起過、結束碼非 0 的格：完成＋失敗徽章，最後一行輸出當摘要
    agent_json = rec.read_bytes().decode("utf-8")
    import json as _j
    r = _j.loads(agent_json)
    r.update(started=True, exit_code=3, ended_at=r["created_at"])
    rec.write_bytes(_j.dumps(r, ensure_ascii=False).encode("utf-8"))
    (tree / "tasks" / d["task_id"] / "agent.log").write_bytes(
        "[2026-10-19T18:00:00+08:00] start claude\n開始\n找不到檔案\n[2026-10-19T18:00:05+08:00] exit 3\n".encode("utf-8"))
    first = call(tree, "agents", {})[1]["agents"][0]
    assert first["state"] == "done" and first["attention"] == "failure" and first["last_line"] == "結束碼 3｜找不到檔案"
    # 已結束超過 12 小時的格淘汰；下落不明（lost）的不論多舊都留著
    old = "2026-01-01T00:00:00+08:00"
    r.update(ended_at=old, created_at=old, started_at=old)
    rec.write_bytes(_j.dumps(r, ensure_ascii=False).encode("utf-8"))
    assert all(a.get("task_id") != d["task_id"] for a in call(tree, "agents", {})[1]["agents"])
    r.update(exit_code=None, ended_at=None, runner_pid=999999)
    rec.write_bytes(_j.dumps(r, ensure_ascii=False).encode("utf-8"))
    lost = [a for a in call(tree, "agents", {})[1]["agents"] if a.get("task_id") == d["task_id"]]
    assert len(lost) == 1 and lost[0]["state"] == "blocked" and lost[0]["attention"] == "interruption"
    # 大的 agent.log：「看輸出」只讀尾端並標示省略
    log = tree / "tasks" / d["task_id"] / "agent.log"
    log.write_bytes(("前段\n" * 120000 + "最後一行輸出\n").encode("utf-8"))
    pk = call(tree, "peek", {"path": str(log)})[1]
    assert pk["truncated"] is True and pk["text"].startswith("…（前面省略") and pk["text"].rstrip().endswith("最後一行輸出")
    log.write_bytes(b"x" * 400000 + b"\n")  # 單一長行：尾讀不能把內容整段切掉
    pk = call(tree, "peek", {"path": str(log)})[1]
    assert pk["truncated"] is True and pk["text"].count("x") == 150 * 1024 - 1 and "150 KB" in pk["text"]
    assert not pk.get("truncated_by_output")  # 尾段小於輸出層上限，不會再被截一次


def test_peek_lists_and_reads_only_inside_output_roots(tree):
    d = call(tree, "peek", {"path": str(tree / "deliverables" / W.DELIV)})[1]
    assert d["kind"] == "dir" and [x["name"] for x in d["entries"]] == ["99_發佈包", "facts.md"] and d["entries"][0]["dir"]
    f = call(tree, "peek", {"path": str(tree / "deliverables" / W.DELIV / "99_發佈包" / "介紹包.md")})[1]
    assert f["kind"] == "file" and HOSTILE in f["text"]
    j = call(tree, "peek", {"path": str(tree / "jobs" / (W.J_A1 + ".qc.r1.md"))})[1]
    assert "總判：PASS" in j["text"]
    for bad in (str(tree / "bots" / "scout" / "profile.json"), "relative.md", str(tree / "deliverables" / ".." / "teams.json")):
        assert call(tree, "peek", {"path": bad})[1]["code"] == "BAD_ARG", bad
    assert call(tree, "peek", {"path": str(tree / "deliverables" / "missing.md")})[1]["code"] == "NOT_FOUND"


def test_cli_contract_one_json_document(tree):
    py = str(toolpath.resolve("python"))
    for argv in ([str(BOARD), "thread"], [str(BOARD), "--root", str(tree), "nope", "--stdin"], [str(BOARD), "--root"]):
        p = subprocess.run([py] + argv, input=b"{}", capture_output=True, timeout=60)
        doc = json.loads(p.stdout.decode("utf-8"))
        assert p.returncode == 2 and doc == {"ok": False, "code": "BAD_ARG", "message": doc["message"]}


def test_board_reads_write_nothing(tree):
    def snap():
        return {str(p): (p.stat().st_size, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                for p in tree.rglob("*") if p.is_file()}
    W.status_files(tree)
    before = snap()
    for verb, payload in (("thread", {"run_id": W.A}), ("thread", {"id": W.T_SOLO}), ("monitor", {}), ("agents", {}),
                          ("quota", {}), ("peek", {"path": str(tree / "deliverables" / W.DELIV)})):
        assert call(tree, verb, payload)[0] == 0
    assert snap() == before
