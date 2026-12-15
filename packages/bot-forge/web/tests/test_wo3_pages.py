"""WO3（2026-10-19）三分頁頁面測試：①工作台的開 agent 格、②任務看板的對話串／成果區／互驗串／預覽、③進度監控與額度列，
加上 8791 還沒接上看板動詞時的退路。真的執行 index.html 內嵌腳本（node＋DOM 替身，不是瀏覽器），後端是真的 dev_server
＋board_api.py，指向臨時資料樹（wo3_support.build）。"""
from __future__ import annotations

import json

import pytest

import wo3_support as W
from devtree import HOSTILE


@pytest.fixture
def tree(tmp_path):
    return W.build(tmp_path / "tree")


def test_three_tabs_dock_monitor_and_quota(tree):
    d = W.run(tree, "tabs")
    assert d["navLabels"] == ["工作台", "任務看板", "進度監控"] and "mon" in d["mobileTabs"]
    # ① 工作台：開 agent 格並排、四態小點＋注意力徽章；真狀態檔才輪詢（12 秒）
    assert d["benchTab"] == "bots" and d["dockHiddenBench"] is False
    assert len(d["cells"]) == 5 and "5 格：工作中 2・卡住 1・等回覆 1・完成 1" in d["dockToggle"] and "每 12 秒更新" in d["dockSrc"]
    states = {(c["state"], c["attention"]) for c in d["cells"]}
    assert ("blocked", "approval") in states and ("waiting", "input") in states and ("done", "") in states
    blocked = [c for c in d["cells"] if c["state"] == "blocked"][0]["text"]
    assert "卡住" in blocked and "要放行" in blocked and "Codex" in blocked
    assert 12000 in d["intervalsBench"]
    # ② 任務看板：格列收起、只剩看板輪詢
    assert d["boardTab"] == "runs" and d["dockHiddenBoard"] is True and d["intervalsBoard"] == [15000]
    # ③ 進度監控：額度列、警示、正在跑、用量條；只看不按
    assert d["monTab"] == "mon" and d["monHash"] == "#mon" and d["dockHiddenMon"] is True
    assert d["pressed"] == ["false", "false", "true"]
    lv = {c["engine"]: c["level"] for c in d["qcards"]}
    assert lv == {"claude": "bad", "codex": "warn", "agy": "bad", "minimax": "unknown", "pcs_local": "ok"}
    claude = [c for c in d["qcards"] if c["engine"] == "claude"][0]["text"]
    assert "剩 7%" in claude and "低於門檻" in claude and "重置" in claude
    assert "未登入" in [c for c in d["qcards"] if c["engine"] == "agy"][0]["text"]
    assert "查無" in [c for c in d["qcards"] if c["engine"] == "minimax"][0]["text"]
    assert "RTX 5090" in d["quotaText"] and "分鐘沒更新" in d["quotaText"]
    assert "寫手" in d["warnText"] and W.J_CI1 in d["runningText"]
    assert [t["run"] for t in d["monTrees"]] == [W.A]
    tree_text = d["monTrees"][0]["text"]
    assert "5／15 張" in tree_text and "影音隊" in tree_text and "GPT-6.1 Sol" in tree_text and "DeepSeek" in tree_text
    assert set(d["monButtons"]) <= {"重新整理", "看對話串"}
    assert d["intervalsMon"] == [15000] and d["monTickFetched"] == [1, 1] and d["intervalsMonHidden"] == []
    # 回工作台：網址清掉、格列回來、看板與監控的輪詢都停
    assert d["backTab"] == "bots" and d["backHash"] == "" and d["dockHiddenBack"] is False and d["intervalsBack"] == [12000]
    assert d["cellsHiddenAfterToggle"] is True and d["intervalsDockClosed"] == []


def test_run_thread_outputs_pairs_and_peek(tree):
    d = W.run(tree, "thread", hash_="#run=" + W.A)
    assert d["tab"] == "runs" and d["threadReqs"][0] == {"run_id": W.A}
    t = d["types"]
    assert t[0] == "request" and {"plan", "dispatch", "handoff", "worker_done", "qc", "decision_gate"} <= set(t)
    assert HOSTILE.split("\n")[0] in d["firstEv"]  # 敵意文字原樣當文字顯示
    assert W.DELIV in d["outText"] and "2 個檔" in d["outText"] and "品管判定與收據" in d["outText"]
    assert "產物雜湊核對：1／1 相符" in d["outText"] and len(d["delivRows"]) == 1 and d["qcRows"] == 4
    labels = [p["label"] for p in d["pending"]]
    assert labels == []  # 工單 1 的 approve／reply／gate-resolve 都在，沒有停用中的佔位鈕
    assert "放行閘" not in labels  # 已人工判通過的決策閘不再給按鈕
    assert d["treeStillThere"] > 0 and set(d["controls"]) == {"暫停", "加派"} and d["sourceHint"] is True
    assert "qc" not in d["typesNoQc"] and len(d["typesNoQc"]) < len(t)
    assert d["runOptions"] == ["全部隊", "主CEO", "隊：影音隊"] and d["childOnly"] and all("depth1" in c for c in d["childOnly"])
    assert "第 3 秒的字卡太長" in d["pairText"] and HOSTILE.split("\n")[0] in d["pairText"]
    assert "facts.md" in d["peekDir"] and "99_發佈包" in d["peekDir"] and HOSTILE.split("\n")[0] in d["peekFile"]
    assert d["peekReqs"][0].endswith(W.DELIV) and d["peekReqs"][-1].endswith("介紹包.md")


def test_single_task_thread_and_list(tree):
    d = W.run(tree, "task", hash_="#task=" + W.T_SOLO)
    assert d["threadReqs"] == [{"id": W.T_SOLO}] and "單一任務" in d["head"] and W.T_SOLO in d["head"]
    assert {"dispatch", "worker_done", "qc"} <= set(d["types"]) and "單一任務做完了" in d["detail"]
    assert "heartbeat" not in d["types"] and "工作紀錄（1）" in d["detail"]  # 工具步驟預設收起，勾選才顯示
    s = W.run(tree, "solo")
    assert W.T_SOLO in s["soloRows"] and s["hash"] == "#task=" + s["soloRows"][0]


def test_launch_registers_a_cell_through_wo1(tree):
    d = W.run(tree, "launch")
    assert d["engineOptions"] == ["claude", "codex", "agy", "pcs_local"] and "scout" in d["botOptions"]
    assert d["startChecked"] is True and d["emptyPromptError"] == "請寫這一格要做什麼" and d["sentWithoutPrompt"] == 0
    assert d["launchBody"] == {"engine": "claude", "bot": "scout", "prompt": "整理上傳區的檔名", "start": True}
    assert "已登記" in d["toast"] and "BOTFORGE_DEV_ALLOW_START" in d["toast"] and d["cellsAfter"] == d["cellsBefore"] + 1
    assert "整理上傳區的檔名" in d["firstCell"] and "看輸出" in d["firstCell"]


def test_manual_approve_with_reason_from_the_qc_table(tree):
    W.fail_step(tree, W.C, "i1")  # 子 run 的 i1 品管兩驗不過 → 失敗、run 暫停
    d = W.run(tree, "approve", hash_="#run=" + W.A)
    assert d["approveButtons"] == 1  # 只有失敗的 i1 能判；通過的、run 已完成的步驟不給
    assert d["emptyError"] == "請寫判通過的理由" and d["callsBeforeReason"] == 0
    assert d["body"] == {"run_id": W.C, "action": "approve", "step": "i1", "brief": "Operator看過腳本，可用"}
    assert "已人工判通過 i1" in d["after"]  # 工單 1 的 run-control approve 真的在臨時樹執行成功
    run = json.loads((tree / "runs" / W.C / "run.json").read_bytes().decode("utf-8"))
    i1 = [s for s in run["steps"] if s["id"] == "i1"][0]
    assert i1["manual_pass"]["reason"] == "Operator看過腳本，可用" and i1["status"] != "failed"
    assert "人工判通過：Operator看過腳本，可用" in d["qcAfter"]


def test_answer_ask_and_resolve_gate_from_the_thread(tree):
    W.write_timeline(tree)
    d = W.run(tree, "gates", hash_="#run=" + W.A)
    assert "timeline.jsonl（訊息流）為主" in d["source"] and "改了 寫了腳本｜發現 字卡太長｜還剩 配樂" in d["summary3"]
    assert d["askOptions"] == ["（自己寫）", "30", "60"] and d["askFilled"] == "60"
    assert d["replyBody"] == {"task_id": W.T_CI1, "question_id": "q1", "answer": "60"}
    # 臨時樹裡沒有這個 pending 問題的協定檔，後端（工單 1 的 reply）拒絕；頁面把原因留在對話框，不假裝成功
    assert "已回答" not in d["replyToast"] and "：" in d["replyDialog"]
    assert d["gateBody"] == {"run_id": W.A, "gate": "g1", "decision": "approve"} and d["rejectButton"] is True
    assert "：" in d["gateDialog"]


def test_bench_task_polling_stops_on_monitor_and_comes_back(tree):
    d = W.run(tree, "taskpoll")
    assert 10000 in d["before"]
    assert 10000 not in d["onMon"] and 15000 in d["onMon"]
    assert d["backTab"] == "bots" and 10000 in d["back"] and 15000 not in d["back"]


def test_agent_dock_retries_after_a_failed_first_load(tree):
    half = tree / "monitor" / "half.json"
    W.status_files(tree)
    half.write_bytes(b'{"agents": [')
    d = W.run(tree, "agentretry", env={"BOTFORGE_AGENTS_FILE": str(half)})
    assert "STATUS_UNREADABLE" in d["errorText"] and 12000 in d["intervalsAfterError"]
    assert d["cellsAfter"] == 5 and "讀不到" not in d["srcAfter"] and 12000 in d["intervalsAfterOk"]


def test_unwired_8791_falls_back_without_breaking(tree):
    d = W.run(tree, "unwired", hash_="#run=" + W.A, board=False)
    assert "還沒接上" in d["dockSrc"] and 12000 not in d["intervalsBench"]
    assert "簡版" in d["simple"] and d["simpleTypes"][0] == "request" and "寫 60 秒腳本" in d["simple"]
    assert d["treeStillThere"] > 0 and "還沒接上" in d["mon"]
