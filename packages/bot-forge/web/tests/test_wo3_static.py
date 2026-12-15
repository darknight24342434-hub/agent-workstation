"""WO3（2026-10-19）靜態檢查：看板動詞在頁面、dev_server、board_api 三處同一張表；新程式碼守頁面的安全規則。"""
from __future__ import annotations

import re

import board_api
import dev_server
from test_web_static import script_text, strip_comments, text

BOARD = {"thread", "monitor", "agents", "quota", "peek", "agent-launch"}
NEW_READ = {"settings", "frames", "frame-dispatch"}  # 2026-10-20 介面改版階段 1：⚙ 設定頁的唯讀動詞（只有新頁用，舊三分頁頁沒有）


def test_board_verbs_are_one_table_in_three_places():
    js = script_text()
    page = set(re.findall(r"\x27([a-z-]+)\x27", re.search(r"const BOARD_VERBS = \[(.*?)\];", js, re.S).group(1)))
    writes = set(re.findall(r"\x27([a-z-]+)\x27", re.search(r"const BOARD_WRITE_VERBS = \[(.*?)\];", js, re.S).group(1)))
    assert page == BOARD and BOARD | NEW_READ == set(dev_server.BOARD_VERBS) == set(board_api.VERBS)
    assert writes == {"agent-launch"} == set(board_api.WRITE_VERBS) == BOARD - set(dev_server.BOARD_READ_VERBS)
    used = set(re.findall(r"\bboardApi\(\s*\x27([a-z-]+)\x27", js))
    assert used == BOARD, used
    assert not BOARD & set(dev_server.VERBS)  # 舊的 16 個 forge 動詞表不動


def test_agent_launch_only_after_the_dialog_and_no_new_markup_paths():
    js = script_text()
    assert js.count("boardApi(\x27agent-launch\x27") == 1
    body = js[js.index("function openLaunch"):js.index("// ==== SECTION: INIT")]
    assert body.index("return modal(") < body.index("boardApi(\x27agent-launch\x27") and "submit: async function" in body
    code = strip_comments(js)
    for pat in ("innerHTML", "outerHTML", "insertAdjacentHTML", r"\beval\s*\(", "new Function", "file://"):
        assert not re.search(pat, code), pat
    t = text()
    assert 'id="navMon"' in t and 'data-tab="mon"' in t and 'id="agentDock"' in t and 'id="colMon"' in t
    assert 'main[data-tab="mon"] #colMon' in t
    assert "AGENT_POLL_MS = 12000" in js and "MON_POLL_MS = 15000" in js


def test_monitor_tab_has_no_control_verbs():
    js = script_text()
    mon = js[js.index("function renderMon"):js.index("// ---- ① 開 agent 格")]
    assert "api(\x27run-control\x27" not in mon and "run-start" not in mon and "agent-launch" not in mon
