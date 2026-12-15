"""階段 2-C 資料隔離（2026-10-20）頁面：主頁任務展開明送 view:"boss"、工程區明送 view:"eng"（分開存、不互相覆蓋）；
左欄任務徽章用 monitor 帶的整棵樹 needs_boss（後端計數，含子孫 run），零時不顯示；boss 層不渲染工程欄位。
node 跑 p1_dom_driver.js（DOM 替身，不是瀏覽器），資料走真的 dev_server → board_api.py --root（臨時樹）。"""
from __future__ import annotations

import re

import devtree
import wo3_support as W
from test_c_board_api import full_timeline, set_run
from test_p1_pages import run, tree  # noqa: F401  (tree 是 fixture)


def pending_everywhere(tree):
    """確認閘（根 run）＋一般閘（子 run）＋孫層步驟的待答問題 → 後端 needs_boss＝3。"""
    set_run(tree, W.A, lambda r: r["steps"].append(W.step("g_confirm", "gate", None, "waiting", question="確認分析？")))
    set_run(tree, W.C, lambda r: r["steps"].append(W.step("g1", "gate", None, "waiting", question="要配樂嗎？")))
    devtree.putj(tree / "tasks" / W.T_CI1 / "protocol.json",
                 dict(v=1, task_id=W.T_CI1, questions=[dict(id="q1", status="pending", question="幾秒？")], instructions=[]))


def test_task_badge_uses_backend_needs_boss_and_views_are_split(tree):
    pending_everywhere(tree)
    full_timeline(tree)
    d = run(tree, "cview")
    assert d["badge"] == ["要你處理 3", "確認 1／決策閘 1／問題 1"]  # 整棵樹的數字（含子 run），不由事件流重算
    assert d["bossReqs"] == [{"run_id": W.A, "view": "boss"}]
    assert d["engReqs"] and all(r == {"run_id": W.A, "view": "eng"} for r in d["engReqs"])
    det = d["detail"]
    for word in ("需求：", "主 CEO 分析：", "各隊回報：", "要你處理："):
        assert word in det, word
    # boss 層不渲染工程內容：給 agent 的完整指令、品管、派工失敗／排單壞、心跳、互驗都不在主頁
    for word in ("很長的指令", "8791 沒回", "JSON 壞", "還活著", "品管第", "互驗", "不認得"):
        assert word not in det, word
    assert det == d["detailAfterEng"]  # 開工程區（eng 全貌）不覆蓋主頁的 boss 串
    t = d["engText"]
    assert "很長的指令" in t and "8791 沒回" in t and "品管報告與收據" in t and "互驗逐字稿 " + W.PAIR in t
    assert d["writes"] == 0


def test_no_badge_when_backend_count_is_zero(tree):
    W.write_timeline(tree)  # 事件流有未答的 q1 與未決的 g1，但後端 run.json／protocol.json 沒有待決 → 0、不顯示
    d = run(tree, "cview")
    assert d["badge"] is None or not re.match(r"要你處理 \d", d["badge"][0])
    assert "要你處理：" in d["detail"] and "要幾秒" in d["detail"]  # 展開後仍列出 boss 串裡未決的事項
    assert d["bossReqs"] == [{"run_id": W.A, "view": "boss"}]

