"""MyBots 介面改版階段 1（2026-10-20 Operator定案）新頁測試：左欄（額度→大群→任務）、中間格（主 CEO 對話格＋agent 格）、
工程區、⚙ 設定頁，以及 8791 還沒接上看板動詞時的退路。真的執行 web/index.html 內嵌腳本（node＋DOM 替身，不是瀏覽器），
後端是真的 dev_server＋board_api.py，指向臨時資料樹（wo3_support.build）。"""
from __future__ import annotations

import json
import re

import pytest

import wo3_support as W
from devtree import HOSTILE
from test_dev_server import WEB

DRIVER = WEB / "tests" / "p1_dom_driver.js"
PAGE = WEB / "index.html"


def run(tree, scenario, env=None, **kw):
    e = {} if env and "BOTFORGE_FRAMES_FILE" in env else frame_env(tree)  # 測試自己給了框資料就不覆寫
    e.update(env or {})
    return W.run(tree, scenario, driver=DRIVER, page=PAGE, env=e, **kw)


OWNER_FRAME, CHILD_FRAME = "local_aaaa1111-0000-0000-0000-000000000001", "local_bbbb2222-0000-0000-0000-000000000002"


def frame_env(tree, deep=0):
    """1.10 的兩份資料：框清冊（派工框→子框；工單框與已封存的不列）與框間派工帳（含一則帶 run A 的交代與一行壞資料）。"""
    fdir = tree / "framebridge"
    fdir.mkdir(exist_ok=True)
    frames = [dict(session_id=OWNER_FRAME, title="MyBots 派工框", model="claude-fable-5-1", last_active="2026-10-20T10:00:00",
                   idle_minutes=0, archived=False, parent=None, cwd="BOTFORGE_HOME"),
              dict(session_id=CHILD_FRAME, link="javascript:alert(1)", title="接手：介面改版" + HOSTILE.split("\n")[0], model="claude-opus-5-5",
                   last_active="2026-10-20T09:30:00", idle_minutes=30, archived=False, parent=OWNER_FRAME, cwd="BOTFORGE_HOME"),
              dict(session_id="local_cccc", title="工單 job_20261020_103941 · [bot:chief] 自動", model="claude-opus-5-5",
                   idle_minutes=5, archived=False, parent=None),
              dict(session_id="local_dddd", title="封存的舊框", model="claude-opus-5-5", idle_minutes=1, archived=True, parent=None)]
    for i in range(deep):  # 子框底下再一路往下開 deep 層（樹不能截斷）
        frames.append(dict(session_id="local_deep%02d" % i, title="第 %d 層" % (i + 3), model="claude-opus-5-5", idle_minutes=100 + i,
                           archived=False, parent=CHILD_FRAME if i == 0 else "local_deep%02d" % (i - 1)))
    (fdir / "frames.json").write_bytes(json.dumps(dict(generated_at=W.future(0), frames=frames), ensure_ascii=False).encode("utf-8"))
    log = [dict(v=1, at="2026-10-20T09:31:00+08:00", from_id=OWNER_FRAME, from_title="MyBots 派工框", to_id=CHILD_FRAME,
                to_title="接手：介面改版", action="message", ok=True, summary="照計畫做 1.10",
                body="照計畫做 1.10，相關任務 %s" % W.A, run_id=None, id="fd_1"),
           dict(v=1, at="2026-10-20T09:40:00+08:00", from_id=CHILD_FRAME, from_title="接手：介面改版", to_id=OWNER_FRAME,
                to_title="MyBots 派工框", action="message", ok=True, summary="1.10 做完了", body="1.10 做完了", run_id=None, id="fd_2")]
    raw = "\n".join(json.dumps(x, ensure_ascii=False) for x in log) + "\n{壞行\n"
    (fdir / "frame_dispatch.jsonl").write_bytes(raw.encode("utf-8"))
    return {"BOTFORGE_FRAMES_FILE": str(fdir / "frames.json"), "BOTFORGE_FRAME_DISPATCH_FILE": str(fdir / "frame_dispatch.jsonl")}


@pytest.fixture
def tree(tmp_path):
    root = W.build(tmp_path / "tree")
    W.write_timeline(root)  # 有一個未回的提問 q1、一個未決的決策閘 g1
    agents, _ = W.status_files(root)
    data = json.loads(agents.read_bytes().decode("utf-8"))
    data["agents"] = AGENT_CELLS  # 中間格的上台規則：只放 MyBots 的格（8791 工單的 bot、看板開的格），各種邊界一格
    agents.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    teams = json.loads((root / "teams.json").read_bytes().decode("utf-8"))  # 再加一群（研究隊，群主 scout），驗多群
    teams["teams"].append(dict(id="research", name="研究隊", pm="scout", members=[], optional=[], scope="研究"))
    teams["teams"].append(dict(id="ops", name="系統維運隊", pm="opsbot", members=[], optional=[], scope="巡檢"))
    (root / "teams.json").write_bytes(json.dumps(teams, ensure_ascii=False).encode("utf-8"))
    return root


def cell(cid, kind, bot, state, hours_ago, **kw):
    out = dict(id=cid, kind=kind, engine="claude", bot=bot, model="haiku", title="[bot:%s] 給 agent 的完整指令 %s" % (bot, cid),
               state=state, attention=None, last_line="最後一行 " + cid, updated_at=W.future(-hours_ago))
    out.update(kw)
    return out


AGENT_CELLS = [
    cell("job_old_working", "job", "scout", "working", 30),                              # 上台：正在跑，不論多久
    cell("job_old_blocked", "job", "auditor", "blocked", 30, attention="approval"),     # 不上台：舊的卡住、跟任務無關
    cell("job_recent_unrelated", "job", "penman", "waiting", 1, attention="input"),     # 不上台：近期但跟左欄任務無關
    cell("sess_dev", "session", None, "working", 0, attention="guidance", title="Claude Code 會話（_tools）"),  # 不上台：開發會話
    cell("job_nobot", "job", None, "working", 0, title="W12 守衛補強"),                  # 不上台：8791 工單但不是 MyBots 的 bot
    cell("cell_writer_c", "job", "writer", "working", 1, engine="codex", model="gpt-6.1-sol", run_id=W.C,
         last_line="寫到第 3 段"),                                                       # 上台：影音隊在子 run C
    cell("job_done_related", "job", "editor", "done", 2, run_id=W.C),                   # 上台：近期、跟任務有關（完成）
    cell("job_ops_bad", "job", "opsbot", "blocked", 1, attention="failure", last_line=""),  # 不上台；左欄後勤紅字
    cell("job_sent_by_boss", "job", "chief", "done", 0),  # 不上台；Operator從對話格送出後才上台（做完也留著）
]


def skills_dir(tmp_path):
    """兩個技能：good 與 manifest 相符；bad 的 SKILL.md 被改過 → 校驗紅叉。"""
    import hashlib
    root = tmp_path / "skills"
    files = {}
    for name in ("good-skill", "bad-skill"):
        raw = ("---\nname: %s\n---\n內容\n" % name).encode("utf-8")
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_bytes(raw)
        files[name] = [dict(path="SKILL.md", size=len(raw), sha256=hashlib.sha256(raw).hexdigest())]
    (root / "bad-skill" / "SKILL.md").write_bytes("---\nname: bad-skill\n---\n被改過\n".encode("utf-8"))
    man = dict(schemaVersion=1, generatedAt="2026-10-19T12:53:49+0800", skillCount=2,
               skills={n: dict(name=n, linked=False, lines=4, files=f) for n, f in files.items()})
    (root / "current-manifest.json").write_bytes(json.dumps(man, ensure_ascii=False).encode("utf-8"))
    return root


def test_layout_left_column_panes_focus_and_polling(tree):
    # 2-C：主頁「成果」改讀 run 的成品資料夾（head.deliver_dir，後端 E），不再掃工程正文；給測試 run 補上這一欄
    rp = tree / "runs" / W.A / "run.json"
    r = json.loads(rp.read_bytes().decode("utf-8"))
    r["deliver_dir"] = str(tree / "deliverables" / W.DELIV)
    rp.write_bytes(json.dumps(r, ensure_ascii=False).encode("utf-8"))
    d = run(tree, "layout")
    # 左欄：額度五引擎（假資料標示）、群主卡（系統維運不列；影音隊群主叫「導演」）、任務卡
    assert [q["engine"] for q in d["quota"]] == ["claude", "codex", "agy", "minimax", "pcs_local"]
    claude = d["quota"][0]
    assert claude["right"] == "剩 7%" and "lv-bad" in claude["cls"]
    assert [g["team"] for g in d["groups"]] == ["video", "research"] and d["groups"][0]["text"].startswith("導演・影音隊")
    assert len(d["tasks"]) == 1 and d["tasks"][0]["run"] == W.A and "／" in d["tasks"][0]["text"]
    # 中間：第一格固定主 CEO，其餘是格子；徽章
    # 主頁只放 MyBots 的格：正在跑的（不論多久）、近 24 小時且跟左欄任務有關的；開發會話、沒有 bot 的工單、舊的卡住都不上台
    assert d["panes"][0]["cell"] == "ceo" and all(p["cell"] for p in d["panes"])
    assert {p["cell"] for p in d["panes"][1:]} == {"job_old_working", "cell_writer_c", "job_done_related"}, [p["cell"] for p in d["panes"]]
    writer = [p for p in d["panes"] if p["cell"] == "cell_writer_c"][0]["text"]
    assert writer.startswith("寫手・做一個示範介紹包") and "Codex（gpt-6.1-sol）" in writer  # 格名＝誰・哪個任務，引擎放小字
    assert "任務：做一個示範介紹包" in writer
    scout = [p for p in d["panes"] if p["cell"] == "job_old_working"][0]["text"]
    assert "單發工單（完整指令在工程區）" in scout and "給 agent 的完整指令" not in " ".join(p["text"] for p in d["panes"])
    # 徽章（後端 D 上線後）＝chief-log 的 pending 三項加總；測試樹的 run.json 沒有待決閘／問題 → 不顯示（舊的卡住 approval 也不算）
    assert d["badges"][0] is True and d["badges"][2] is True
    # 群主卡：影音隊（寫手）、研究隊（偵察員，跑了 30 小時）都在做；摘要只寫誰在做，不放工單指令原文
    assert "工作中 1・寫手" in d["groups"][0]["text"] and "工作中 1・偵察" in d["groups"][1]["text"]
    assert all("給 agent 的完整指令" not in g["text"] for g in d["groups"])
    # 1.10 左欄 Claude 框：派工框→子框（樹狀）；工單框與封存的不列
    assert [f["frame"] for f in d["frames"]] == [OWNER_FRAME, CHILD_FRAME] and d["frames"][1]["nested"] is True
    assert "MyBots 派工框" in d["frames"][0]["text"] and "工作中" in d["frames"][0]["text"] and "照計畫做 1.10" in d["frames"][1]["text"]
    # 看板只看：左欄與工作區除了群主卡、任務、⤢／≡、送出與兩個入口之外沒有按鈕；開機不送任何寫入
    assert set(d["buttons"]) <= {"⤢", "≡", "送出", "⚙ 設定", "工程區（給 agent／驗收看，平常不用開）"} | {
        b for b in d["buttons"] if b.startswith("▦ 智能體儀表板")} | {
        t["text"] for t in d["tasks"]} | {g["text"] for g in d["groups"]} | {f["text"] for f in d["frames"]}, d["buttons"]
    assert d["writes"] == 0
    # 2-F：開機另讀一次 settings（工程區入口開關 eng.show_entry）
    assert set(d["verbsAtBoot"]) == {"/agent/api/session", "bots", "quota", "monitor", "agents", "thread", "frames", "frame-dispatch", "settings",
                                  "chief-log"}
    assert d["intervals"] == [12000, 15000, 3000]
    # 點群主卡：影音隊的格（寫手）排到主 CEO 後面、框起來；再點取消
    assert d["groupsAfter"][0]["pressed"] == "true" and d["groupsAfter"][1]["pressed"] == "false" and d["afterGroup"][0]["cell"] == "ceo"
    assert d["afterGroup"][1]["focus"] is True and d["afterGroup"][1]["team"] == "video" and d["afterGroupOff"] == 0
    # 點任務：讀 thread、展開精簡串（需求→主 CEO 分析→各隊回報→要你處理→成果→後勤）
    assert d["threadReqs"][0] == {"run_id": W.A, "view": "boss"}  # 2-C：主頁明送 boss
    det = d["detail"]
    for word in ("需求：", "主 CEO 分析：", "各隊回報：", "要你處理：", "成果：", W.DELIV, "後勤："):
        assert word in det, word
    assert "要幾秒" in det and "要不要加配樂" in det and HOSTILE.split("\n")[0] in det  # 敵意文字原樣當文字
    assert "```" not in det and "assignments" not in det
    # 2-C：卡片徽章改看 monitor 的整棵樹 needs_boss（後端計數）；這棵樹的 run.json／protocol.json 沒有待決事項 → 0、不顯示，
    # 即使事件流裡有兩則未決（不由 timeline 重算）。有待決時的徽章見 test_c_pages.py
    assert d["tasksAfter"][0]["sel"] is True and not re.search(r"要你處理 \d", d["tasksAfter"][0]["text"])
    assert "Claude 框派工：MyBots 派工框 → 接手：介面改版：照計畫做 1.10" in det  # 派工帳裡提到這個任務的交代
    assert "直接在主 CEO 那一格回答就好" in det  # 後端 D 上線：主 CEO 能代為回答提問、放行閘
    assert d["badgesAfter"][0] == "等待您的批准 0"  # 頂端徽章只看 chief-log pending，不因展開任務改變
    assert d["panesAfterTask"][1]["focus"] is True and d["panesAfterTask"][2]["focus"] is True
    assert {d["panesAfterTask"][1]["cell"], d["panesAfterTask"][2]["cell"]} == {"cell_writer_c", "job_done_related"}
    assert len(d["maxed"]) == 1
    # 輪詢：15 秒讀 quota＋monitor、12 秒讀 agents；切到背景全停，回來再開
    assert d["tickFetched"] == [1, 1, 1] and d["intervalsHidden"] == [] and d["intervalsBack"] == [12000, 15000, 3000]


def test_pcs_local_down_shows_unavailable(tree, tmp_path):
    q = tmp_path / "wo2_quota.json"
    data = json.loads(json.dumps(W_QUOTA_PCS_DOWN))
    q.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    d = run(tree, "layout", env={"BOTFORGE_QUOTA_FILE": str(q)})
    pcs = [x for x in d["quota"] if x["engine"] == "pcs_local"][0]
    assert pcs["right"] == "未開" and "lv-bad" in pcs["cls"] and pcs["mid"] == "試寫台沒開"


def chief_conversation(tree):
    """預放主 CEO 會話（後端 D 的 conversation.jsonl 格式）：各種 kind 各一則，含敵意文字。"""
    def msg(seq, role, kind, text, **kw):
        out = dict(v=1, seq=seq, ts="2026-10-20T17:%02d:00+08:00" % seq, msg_id="cm_%024d" % seq, role=role, kind=kind, text=text,
                   run_id=None, root_run_id=None, ref=dict(event_id=None, gate_id=None, task_id=None, question_id=None, step_id=None),
                   turn_id=None, reply_to=None, shell="web" if role == "boss" else None, actions=[], data={})
        out.update(kw)
        return out
    rows = [msg(1, "boss", "text", "做一個介紹包" + HOSTILE.split("\n")[0]),
            msg(2, "chief", "analysis", "我建議交給：寫作隊、社群隊；成品放：deliverables\\介紹包_20261020"),
            msg(3, "chief", "confirm_request", "回『好』就照這樣派。"),
            msg(4, "chief", "action", "已確認派出：寫作隊、社群隊", data=dict(type="confirm", ok=True)),
            msg(5, "chief", "action", "暫停失敗：找不到任務", data=dict(type="pause", ok=False)),
            msg(6, "system", "error", "主 CEO 這次沒有回應：逾時，請再說一次"),
            msg(7, "chief", "gate", "配樂要不要加？（選項：可、不可）要你決定。"),
            msg(8, "chief", "text", "好的，我先等你決定配樂。")]
    d = tree / "runs" / "_chief"
    d.mkdir(parents=True, exist_ok=True)
    (d / "conversation.jsonl").write_bytes(("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n").encode("utf-8"))


def test_chat_reads_chief_log_and_says_through_chief_say(tree):
    chief_conversation(tree)
    d = run(tree, "chat")
    assert d["firstLog"] == {"since": 0, "limit": 100}
    kinds = [(m["role"], m["kind"]) for m in d["msgs"][:6]]
    assert kinds == [("boss", "text"), ("chief", "analysis"), ("chief", "confirm_request"), ("system", "error"),
                     ("chief", "gate"), ("chief", "text")]
    m = d["msgs"]
    assert " me" in m[0]["cls"] and HOSTILE.split("\n")[0] in m[0]["text"]  # 敵意文字原樣當文字
    assert " card" in m[1]["cls"] and "主 CEO 的分析" in m[1]["text"] and " card" in m[2]["cls"] and "要我照這樣派嗎" in m[2]["text"]
    assert " err" in m[3]["cls"] and " ask" in m[4]["cls"] and "要你決定" in m[4]["text"]
    assert [a["text"].split("（")[0] for a in d["acts"]] == ["・已確認派出：寫作隊、社群隊", "・暫停失敗：找不到任務"]
    assert "bad" not in d["acts"][0]["cls"] and "bad" in d["acts"][1]["cls"]
    assert d["chatButtons"] == []  # 對話格不放按鈕（Operator用說的）
    assert 3000 in d["intervals"] and d["intervalsHidden"] == []
    # 徽章＝chief-log 的 pending 三項加總（測試樹沒有待決事項 → 不顯示）
    assert d["ceoBadge"][0] is True and d["wbadge"][0] is True
    # 送話：空白與控制字元在頁面擋；送出走 chief-say（shell=web、retry_request），開發樹不起 worker → 思考中
    assert d["emptySay"] == 0 and d["badCharSay"] == 0
    say = d["says"][0]
    assert say["text"] == "幫我寫三則貼文" and say["shell"] == "web" and say["retry_request"].startswith("web_")
    assert d["afterSay"][-1]["text"].endswith("幫我寫三則貼文") and d["thinking"] is True and d["input"] == ""
    assert "d-run" in d["dot"]
    assert d["pollSince"] and all(b == {"since": d["pollSince"][0]["since"]} and b["since"] >= 9 for b in d["pollSince"])
    # 結果不明：保留原句、再按一次用同一個編號；換內容就是新編號
    assert "不確定主 CEO 有沒有收到" in d["unsureNote"] and d["inputKept"] == "再寫一則"
    r = d["retryIds"]
    assert r[0] == r[1] and r[2] != r[0]
    # 502 壞輸出、500 看不懂的回應也是結果不明（紅字、保留編號）；結果不明期間改內容換編號；4xx 拒絕才說沒有送出、下次換編號
    assert "不確定主 CEO 有沒有收到" in d["note502"] and "BRIDGE_BAD_OUTPUT" in d["note502"] and "不確定" in d["note500"]
    assert "沒有送出：" in d["note400"] and d["input400"] == "第五句改過"
    assert "不確定主 CEO 有沒有收到" in d["note422"] and "OPERATION_UNKNOWN" in d["note422"]  # 4xx 但屬結果不明
    f = d["failIds"]
    assert f[0] == f[1] == f[2] and f[3] != f[2] and f[4] != f[3] and len(set(f)) == 3


def test_engineering_area_holds_agent_material(tree):
    d = run(tree, "eng")
    assert d["engHiddenAtBoot"] is True and d["engHiddenAfter"] is True
    t = d["engText"]
    assert "品管報告與收據" in t and "人工判通過" in t and "給 agent 的指令" in t and d["qcRows"] >= 3 and d["evCount"] > 5
    assert d["pairReqs"] == [{"name": W.PAIR}] and "互驗逐字稿 " + W.PAIR in t and "第 3 秒的字卡太長" in t
    assert "後勤巡檢" in t
    assert "共 9 格" in d["cellsText"] and "（不在主頁）" in d["cellsText"] and "歷史會話（全部格子）" in d["runChips"]


def test_settings_pages_are_read_only_and_check_skills(tree, tmp_path):
    sk = skills_dir(tmp_path)
    d = run(tree, "settings", env={"BOTFORGE_SKILLS_DIR": str(sk)})
    assert d["nav"] == ["① 專案與落點", "② 模型與引擎", "③ 技能", "④ 群與群主", "⑤ 派工規則", "⑥ 機器與遠端", "⑦ 通知", "⑧ 外觀", "⑨ 工程區"]
    # 2-F：設定後端接上後 ② 改成可選的主 CEO 模型（Opus／Fable，Fable 標會花點數），各頁有可改欄位；細節見 test_f_pages.py
    assert "Claude Opus 5.5" in d["s2"] and "Claude Fable 5.1" in d["s2"] and "花點數" in d["s2"]
    assert d["controls"] > 0
    assert "校驗通過 1／2" in d["s3"]
    sks = {s["name"]: s["text"] for s in d["skills"]}
    assert "✓" in sks["good-skill"] and "✗" in sks["bad-skill"] and "內容變了" in sks["bad-skill"]
    p = d["pages"]
    assert "deliverables" in p["① 專案與落點"] and "Demo_20261019" in p["① 專案與落點"]
    assert "導演・影音隊" in p["④ 群與群主"] and "整棵任務最多派出" in p["⑤ 派工規則"]  # 2-F：值改成可改的數字框（值 15 見 test_f_pages.py）
    assert "1–15 張" in p["⑤ 派工規則"] and "暫不做" in p["⑦ 通知"]
    # 2-F：開機讀一次、每次打開設定再重讀（可改的頁要看真值）
    assert d["settingsReqs"] == 2 and d["settingsReqsAfterReopen"] == 3


def test_unwired_8791_falls_back(tree):
    d = run(tree, "unwired", board=False)
    assert "8791 還沒接上額度動詞" in d["quota"] and "8791 還沒接上 monitor 動詞" in d["tasks"]
    assert "8791 還沒接上 agents 動詞" in d["panes"] and d["groups"] == 2
    assert "8791 還沒接上 settings 動詞" in d["set"]


W_QUOTA_PCS_DOWN = dict(schema="mybots.quota/1", generated_at=W.future(0), thresholds=dict(switch_at_percent=90),
                        engines=dict(pcs=dict(status="ok", reachable=True, source_at=W.future(0),
                                              gpus=[dict(name="RTX 5090", util_percent=98, mem_used_mb=24269, mem_total_mb=32607)],
                                              services=dict(comfyui_8191=dict(up=False), tryout_8098=dict(up=False, http_code="000")),
                                              queue_total=0)), errors=[])


def test_frame_pane_opens_with_timeline(tree):
    d = run(tree, "frames")
    assert d["paneOrder"][0] == "ceo" and d["paneOrder"][1] == "frame:" + CHILD_FRAME  # 點了的框排在主 CEO 後面
    assert d["frameReqs"][-1] == {"id": CHILD_FRAME, "limit": 50}
    t = d["frameText"]
    assert "Claude 框・接手：介面改版" in t and HOSTILE.split("\n")[0] in t  # 敵意標題原樣當文字
    assert t.index("1.10 做完了") < t.index("照計畫做 1.10")  # 新的在上
    assert "交代・來自 MyBots 派工框" in t and "交代・給 MyBots 派工框" in t
    assert d["pressed"] == "true" and d["closed"] is True and d["pressedAfter"] == "false"
    # 「在 App 開」：每列一個＋展開的框格標題一個；只有 claude://claude.ai/epitaxy/<id>；壞格式的 link 不出現
    assert set(d["links"]) == {"claude://claude.ai/epitaxy/" + OWNER_FRAME, "claude://claude.ai/epitaxy/" + CHILD_FRAME}
    assert d["links"].count("claude://claude.ai/epitaxy/" + CHILD_FRAME) == 2 and "在 App 開" in t


def test_agents_first_load_failure_keeps_retrying(tree):
    agents, _ = W.status_files(tree)
    half = tree / "monitor" / "half.json"
    half.write_bytes(b'{"agents": [')  # 寫到一半
    d = run(tree, "agentretry", env={"BOTFORGE_AGENTS_FILE": str(half)})
    assert "每 12 秒重試" in d["errorText"] and 12000 in d["intervalsAfterError"]
    assert d["agentsFetched"] >= 1 and "job_old_working" in d["cellsAfter"]


def test_frame_tree_has_no_depth_cut(tree):
    d = run(tree, "frames", env=frame_env(tree, deep=6))
    assert d["frameCount"] == 8 and d["deepest"] == "第 8 層"


def test_mybots_cells_survive_the_40_cell_cap(tree):
    agents, _ = W.status_files(tree)
    data = json.loads(agents.read_bytes().decode("utf-8"))
    data["agents"] = [cell("sess%02d" % i, "session", None, "blocked", 0, attention="approval") for i in range(41)] + [
        cell("job_bot_late", "job", "writer", "working", 0, run_id=W.C)]
    agents.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    d = run(tree, "layout")
    assert [p["cell"] for p in d["panes"]] == ["ceo", "job_bot_late"]  # 41 個開發會話排在前面也擠不掉 bot 工單
    assert d["badges"][2] is True and "工作中 1・寫手" in d["groups"][0]["text"]


def test_layout_ops_alert_hides_instruction(tree):
    d = run(tree, "layout")
    assert d["ops"][0] is False and d["ops"][1].startswith("後勤異常：") and "給 agent 的完整指令" not in d["ops"][1]
    assert "卡住" in d["ops"][1] and "job_ops_bad" not in [p["cell"] for p in d["panes"]]
    assert "job_sent_by_boss" not in [p["cell"] for p in d["panes"]]  # 完成、跟任務無關的單發工單不上台




def test_all_working_cells_are_shown_side_by_side(tree):
    agents, _ = W.status_files(tree)
    data = json.loads(agents.read_bytes().decode("utf-8"))
    data["agents"] = [cell("work%02d" % i, "job", "writer", "working", 0) for i in range(25)]
    agents.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    d = run(tree, "layout")
    assert len(d["panes"]) == 26  # 主 CEO＋25 格全部並排，不設上限


def test_badge_counts_chief_log_pending(tree):
    """有一個等Operator決定的閘（run.json 的 gate 步驟 waiting）→ 頂端與主 CEO 格標題都顯示「等待您的批准 1」。"""
    path = tree / "runs" / W.A / "run.json"
    run_ = json.loads(path.read_bytes().decode("utf-8"))
    run_["steps"].insert(3, W.step("g1", "gate", None, "waiting", ["a2"], question="要不要加配樂？", options=["可", "不可"]))
    path.write_bytes(json.dumps(run_, ensure_ascii=False).encode("utf-8"))
    chief_conversation(tree)
    d = run(tree, "chat")
    assert d["wbadge"] == [False, "等待您的批准 1"] and d["ceoBadge"] == [False, "等待您的批准 1"]
