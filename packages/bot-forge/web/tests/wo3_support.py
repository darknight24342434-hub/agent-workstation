"""WO3 測試共用（2026-10-19）：造一棵含主CEO run、子團隊 run、工單檔、品管報告、成品資料夾與互驗串的臨時資料樹，
啟動指向它的 dev_server，再用 node 跑 wo3_dom_driver.js（真的執行 index.html 內嵌腳本；不是瀏覽器，沒有排版）。
board_api 的動詞（thread、monitor、agents、quota、peek、agent-launch）經 dev_server 走真的 board_api.py --root。
只寫 tmp 底下，不連 8791、不碰真實樹。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path

import dev_server
import devtree
import toolpath
from devtree import HOSTILE
from test_dev_server import TOKEN, WEB

DRIVER = WEB / "tests" / "wo3_dom_driver.js"
A = "run_20261019_100000_aaaaaa"   # 主CEO run（進行中），a2 交給影音隊（子 run C）
C = "run_20261019_100500_cccccc"   # 子團隊 run（影音隊），i1 進行中且卡住
T_PLAN, J_PLAN = "task_20261019_100100_chief", "job_20261019_100100"
T_A1, J_A1 = "task_20261019_100300_scout", "job_20261019_100300"
T_CPLAN, J_CPLAN = "task_20261019_100600_editor", "job_20261019_100600"
T_CI1, J_CI1 = "task_20261019_100800_writer", "job_20261019_100800"
T_SOLO, J_SOLO = "task_20261019_110000_scout", "job_20261019_110000"
PAIR = "pair_wo3_demo"
DELIV = "Demo_20261019"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def job(root, jid, tid, bot, *, executor, model, status, result=None, qc=(), started="2026-10-19T02:00:00Z",
        finished=None, growth=None, reviewer="deepseek"):
    jobs = root / "jobs"
    devtree.putj(jobs / (jid + ".job.json"), dict(job_id=jid, executor=executor, model=model))
    prog = dict(job_id=jid, status=status, created_at=started, started_at=started, executor=executor)
    if finished:
        prog["finished_at"] = finished
    if growth:
        prog["last_output_growth_at"] = growth
    if qc:
        prog.update(qc_status=qc[-1], qc_verdict=qc[-1], qc_reviewer=reviewer, qc_round=len(qc),
                    qc_last_path=str(jobs / ("%s.qc.r%d.md" % (jid, len(qc)))))
    devtree.putj(jobs / (jid + ".progress.json"), prog)
    for n, verdict in enumerate(qc, 1):
        devtree.put(jobs / ("%s.qc.r%d.md" % (jid, n)),
                    "# 品管驗收報告 — %s（第 %d 輪）\n\n- 執行者：%s\n- 品管：%s（家族 X）\n- 總判：%s\n- 判定來源：品管報告總判\n\n"
                    "## 問題\n第 %d 輪意見：%s\n" % (jid, n, executor, reviewer, verdict, n, HOSTILE))
    rpath = jobs / (jid + ".result.md")
    if result is not None:
        devtree.put(rpath, result)
    devtree.put(root / "tasks" / tid / "task.md", "給 %s 的完整指令\n%s\n第三行\n" % (bot, HOSTILE))
    devtree.putj(root / "tasks" / tid / "job_ref.json", dict(task_id=tid, bot_id=bot, job_id=jid, result_path=str(rpath),
                                                           executor=executor, model=model, state="accepted"))
    return rpath


def step(sid, typ, bot, status, deps=(), **kw):
    out = dict(id=sid, type=typ, bot=bot, status=status, depends_on=list(deps), task_id=None, job_id=None, result_path=None,
               state=None, qc_status=None, error=None, retries=0, history=[], child_run=None)
    out.update(kw)
    return out


def build(root):
    """回傳 root。在 devtree 的基本樹（scout、writer、editor）上加 chief、teams.json、兩個 run、成品夾與互驗串。"""
    root = devtree.build(root)
    devtree.add_bot(root, "chief", "主CEO", "總指揮", model="claude-opus-5-5")
    devtree.putj(root / "teams.json", dict(chief="chief", shared_qa=[], teams=[
        dict(id="video", name="影音隊", pm="editor", members=["writer"], optional=[], scope="影片")]))
    deliv = root / "deliverables" / DELIV
    devtree.put(deliv / "facts.md", "# 事實底稿\n第一條事實\n")
    devtree.put(deliv / "99_發佈包" / "介紹包.md", "# 介紹包\n" + HOSTILE + "\n")
    facts = deliv / "facts.md"
    raw = facts.read_bytes()
    plan_text = ("## 想法\n主CEO 決定：先讓斥候查事實，再交影音隊寫腳本。成品放 %s\n\n```json\n{\"assignments\": []}\n```\n"
                 % deliv)
    job(root, J_PLAN, T_PLAN, "chief", executor="claude", model="claude-opus-5-5", status="完成", result=plan_text,
        qc=("FAIL", "FAIL"), finished="2026-10-19T02:02:00Z", reviewer="codex")
    job(root, J_A1, T_A1, "scout", executor="claude", model="haiku", status="完成",
        result="# 結果\n\n## 結論\n事實底稿完成，三條都有出處。\n\n## 細節\n很長的內容\n檔案：%s｜%d｜%s\n" % (facts, len(raw), sha(raw)),
        qc=("PASS",), finished="2026-10-19T02:04:00Z")
    job(root, J_CPLAN, T_CPLAN, "editor", executor="claude", model="sonnet", status="完成",
        result="PM 拆分：寫手先寫腳本 " + HOSTILE + "\n```json\n{}\n```\n", qc=("PASS",), finished="2026-10-19T02:07:00Z")
    job(root, J_CI1, T_CI1, "writer", executor="codex", model="gpt-6.1-sol", status="進行中", qc=("FAIL",),
        growth="2026-10-19T02:09:00Z")
    job(root, J_SOLO, T_SOLO, "scout", executor="claude", model="haiku", status="完成",
        result="## 結論\n單一任務做完了。\n", qc=("PASS",), finished="2026-10-19T03:05:00Z")
    devtree.put(root / "jobs" / (J_SOLO + ".steps.jsonl"),
                '{"time":"2026-10-19T11:00:05+08:00","step":1,"tool":"read_file","tool_label":"讀檔","status":"ok"}\n'
                '{"time":"2026-10-19T11:00:09+08:00","step":2,"tool":"write_file","tool_label":"寫檔","status":"ok"}\n')
    runs = root / "runs"
    devtree.putj(runs / A / "run.json", dict(
        run_id=A, kind="chief", team=None, request="做一個示範介紹包\n" + HOSTILE, require=[], attach=[], inputs=[],
        parent=None, order=2, status="running", pause_reason=None, pause_kind=None, max_tasks=15, dispatched=3,
        created_at="2026-10-19T10:00:00+08:00", updated_at="2026-10-19T10:09:00+08:00",
        items=[dict(id="a1", to="bot:scout", brief="查事實 " + HOSTILE, depends_on=[]),
               dict(id="a2", to="team:video", brief="寫 60 秒腳本", depends_on=["a1"])],
        integrate_note="整合到 %s" % (deliv / "99_發佈包" / "介紹包.md"), plan_attempts=1, pending_adds=[], add_counter=0,
        final_result=None,
        steps=[step("plan", "plan", "chief", "qc_pass", task_id=T_PLAN, job_id=J_PLAN, state="executed",
                    qc_status="人工判通過（Operator）", human_accepted=True, dispatched_at="2026-10-19T10:01:00+08:00",
                    history=[dict(task_id=T_PLAN, job_id=J_PLAN, error=None, human_accept="Operator人工判通過：內容可用")]),
               step("a1", "item", "scout", "qc_pass", task_id=T_A1, job_id=J_A1, state="qc_pass", qc_status="PASS",
                    dispatched_at="2026-10-19T10:03:00+08:00", brief="查事實"),
               step("a2", "team", None, "dispatched", ["a1"], team="video", child_run=C, dispatched_at="2026-10-19T10:05:00+08:00"),
               step("integrate", "integrate", "chief", "pending", ["a1", "a2"])]))
    devtree.putj(runs / C / "run.json", dict(
        run_id=C, kind="team", team="video", request="寫 60 秒腳本", require=[], attach=[], inputs=[],
        parent=dict(run_id=A, step="a2"), order=3, status="running", pause_reason=None, pause_kind=None, max_tasks=15,
        dispatched=2, created_at="2026-10-19T10:05:00+08:00", updated_at="2026-10-19T10:08:00+08:00",
        items=[dict(id="i1", bot="writer", task="寫腳本", deliverable="腳本.md", acceptance="55–60 秒", depends_on=[])],
        integrate_note="PM 合併", plan_attempts=1, pending_adds=[], add_counter=0, final_result=None,
        steps=[step("plan", "plan", "editor", "qc_pass", task_id=T_CPLAN, job_id=J_CPLAN, state="qc_pass", qc_status="PASS",
                    dispatched_at="2026-10-19T10:06:00+08:00"),
               step("i1", "item", "writer", "dispatched", task_id=T_CI1, job_id=J_CI1, state="accepted",
                    dispatched_at="2026-10-19T10:08:00+08:00"),
               step("integrate", "integrate", "editor", "pending", ["i1"])]))
    t = root / "talk" / PAIR
    devtree.putj(t / "thread.json", dict(thread=PAIR, topic="驗收 %s 的腳本" % A, participants=["exec", "qa"],
                                        status="open"))
    devtree.put(t / "001_exec.md", "---\nfrom: exec\n---\n\n我交了腳本。\n")
    devtree.put(t / "002_qa.md", "---\nfrom: qa\n---\n\n第 3 秒的字卡太長。" + HOSTILE + "\n")
    return root


def ev(seq, etype, ts, actor, title, text="", **kw):
    """工單 1 的事件流一行（protocol.append_event 的欄位）。"""
    rec = dict(v=1, seq=seq, ts=ts, event_id="ev_%06d" % seq, type=etype, root_run_id=A, run_id=kw.pop("run_id", A),
               step_id=kw.pop("step_id", None), attempt_id=None, task_id=kw.pop("task_id", None), job_id=None,
               actor=actor, to=kw.pop("to", None), title=title, text=text, data=kw.pop("data", {}), retry_request=None)
    rec.update(kw)
    return rec


def write_timeline(tree):
    boss, chief, writer = dict(kind="boss", id="web"), dict(kind="ceo", id="chief"), dict(kind="bot", id="writer")
    lines = [ev(1, "run_start", "2026-10-19T10:00:00+08:00", boss, "Operator需求（主 CEO 任務）", "做一個示範介紹包", to=chief),
             ev(2, "child_run", "2026-10-19T10:05:00+08:00", chief, "主 CEO → team:video（步驟 a2）", "寫 60 秒腳本",
                step_id="a2", data=dict(child_run_id=C, team="video")),
             ev(3, "question", "2026-10-19T10:20:00+08:00", writer, "writer 提問 q1", "要幾秒？", run_id=C,
                task_id=T_CI1, data=dict(question_id="q1", options=["30", "60"])),
             ev(4, "gate_created", "2026-10-19T10:21:00+08:00", chief, "決策閘 g1（卡住 integrate）", "要不要加配樂？",
                step_id="g1", data=dict(gate_id="g1", options=["可", "不可"], before=["integrate"])),
             ev(5, "worker_done", "2026-10-19T10:30:00+08:00", writer, "writer 結案：succeeded",
                "改了什麼：寫了腳本\n發現什麼：字卡太長\n還剩什麼：配樂", run_id=C, task_id=T_CI1,
                data=dict(outcome="succeeded", summary=dict(changed="寫了腳本", found="字卡太長", left="配樂"),
                          artifacts=[], result_path="x.md"), extra_field=1)]
    tl = tree / "runs" / A / "timeline.jsonl"
    tl.write_bytes(("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\nnot json\n").encode("utf-8"))
    return tl


def fail_step(root, run_id, step_id, write_result=True):
    """把某個 run 步驟改成失敗、run 暫停（模擬品管兩驗不過），給人工判通過的測試用。"""
    path = Path(root) / "runs" / run_id / "run.json"
    run = json.loads(path.read_bytes().decode("utf-8"))
    for s in run["steps"]:
        if s["id"] == step_id:
            s.update(status="failed", error="任務終態：完成（品管 兩驗不過）")
            if s.get("job_id") and write_result:  # 有交回結果檔、只是品管不過——人工判通過的前提（工單 1：沒有結果檔不能判）
                result = Path(root) / "jobs" / (s["job_id"] + ".result.md")
                if not result.exists():
                    devtree.put(result, "## 結論\n腳本寫好了，字卡偏長。\n")
                s["result_path"] = str(result)
    run.update(status="paused", pause_reason="步驟 %s 失敗" % step_id, pause_kind="auto")
    devtree.putj(path, run)


def status_files(root):
    """把 web/fixtures 的假狀態檔複製一份到 tmp，當成「真實」狀態檔（source=live），測試不受真實 monitor 夾影響。"""
    mon = root / "monitor"
    mon.mkdir(parents=True, exist_ok=True)
    for name in ("agents_fake.json", "quota_fake.json"):
        dest = mon / name.replace("_fake", "")
        if not dest.exists():  # 已有就不重寫（「讀取不寫檔」的測試要比對修改時間）
            data = json.loads((WEB / "fixtures" / name).read_bytes().decode("utf-8"))
            for e in data.get("engines") or []:  # 重置時間改成「現在之後」，測試不會因為時鐘走過假資料的重置時間而變
                for w in e.get("windows") or []:
                    w["resets_at"] = future(3 if w.get("name") == "5h" else 72)
            dest.write_bytes(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))
    return mon / "agents.json", mon / "quota.json"


def future(hours):
    return (datetime.now().astimezone() + timedelta(hours=hours)).isoformat(timespec="seconds")


def run(root, scenario, hash_="", env=None, board=True, driver=None, page=None):
    """起 dev_server（指向 root）＋ node 驅動，回傳驅動輸出的 JSON。env：給 board_api 子程序的環境變數。"""
    agents, quota = status_files(root)
    base_env = {"BOTFORGE_AGENTS_FILE": str(agents), "BOTFORGE_QUOTA_FILE": str(quota)}
    base_env.update(env or {})
    saved = {k: os.environ.get(k) for k in base_env}
    os.environ.update({k: v for k, v in base_env.items() if v is not None})
    for k, v in base_env.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        ctx = dev_server.Context(dev_server.make_subprocess_runner(root, toolpath.resolve("python")), token=TOKEN,
                                 board=board)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    srv = dev_server.make_server(ctx, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        argv = [str(toolpath.resolve("node")), str(driver or DRIVER), base,
                str(page or WEB / "index_v1_tabs.html"), str(root), scenario, hash_]
        out = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=240)
        assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
        data = json.loads(out.stdout.decode("utf-8"))
    finally:
        srv.shutdown()
        srv.server_close()
    assert data["violations"] == [] and data["alerts"] == []
    assert not {"script", "img", "iframe", "foreignobject"} & set(data["created"])
    dump = os.environ.get("WO3_DUMP")  # 證據：每個情境的輸出另存一份
    if dump:
        Path(dump).mkdir(parents=True, exist_ok=True)
        (Path(dump) / ("%s.json" % scenario)).write_bytes(json.dumps(dict(data, scenario=scenario), ensure_ascii=False).encode("utf-8"))
    return data
