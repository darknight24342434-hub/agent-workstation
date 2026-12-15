"""WU8b 頁面測試（一）：任務看板清單、run 詳情樹、Operator控制、加派。DOM 驅動見 wu8b_dom_driver.js（不是瀏覽器）。"""
from __future__ import annotations

import pytest

from devtree import HOSTILE, HOSTILE_NAME
from wu8b_support import A, C, D, E, F, G, run, tree  # noqa: F401  (tree is a fixture)

# ---------------------------------------------------------------- board list
def test_board_list_renders_rows_and_filters(tree):
    data = run(tree, "list")
    assert "主CEO" in data["chiefCard"] and data["chiefDisabled"] is False
    assert data["tabBefore"] == "bots" and data["tab"] == "runs" and data["hash"] == "#runs"
    assert data["navPressed"] == "true"
    rows = data["rows"]
    assert [r["run"] for r in rows] == [D, A, C, E, F, G]
    by = {r["run"]: r for r in rows}
    assert by[D]["kind"] == "主CEO" and by[D]["st"] == "進行中" and by[D]["prog"] == "已派 3／上限 15"
    assert by[A]["st"] == "暫停" and by[E]["st"] == "完成" and by[F]["st"] == "失敗"
    assert by[C]["kind"] == "團隊＋" + HOSTILE_NAME + "（子 run）"  # hostile team name shown as text
    assert by[D]["req"] == "資" * 80 + "…"  # first 80 characters only
    assert "<script>alert(1)</script>" in by[A]["req"]
    for word in ("進行中", "暫停", "完成", "失敗"):
        assert word in data["legend"]
    assert data["filterOptions"] == ["全部", "進行中", "暫停", "完成", "失敗"]
    f = data["filtered"]
    assert f["paused"] == [A, C] and f["running"] == [D] and f["done"] == [E] and f["failed"] == [F, G]
    assert f["all"] == [D, A, C, E, F, G]
    assert by[G]["kind"] == "（無法讀取）" and by[G]["st"] == "失敗（資料損壞）" and "載入失敗" in by[G]["req"]
    assert data["runsRequests"] == 1  # one list read; filtering is done in the page


# ---------------------------------------------------------------- run detail tree
def test_run_detail_tree_has_child_run_nodes_edges_and_states(tree):
    data = run(tree, "detail")
    nodes = {(n["run"], n["step"]): n for n in data["nodes"]}
    assert len(data["nodes"]) == 9
    expect = {(A, "plan"): "pass", (A, "a1"): "paused", (A, "a2"): "failed", (A, "a3"): "pending",
              (A, "integrate"): "pending", (C, "plan"): "pass", (C, "i1"): "review", (C, "i2"): "pending",
              (C, "integrate"): "pending"}
    assert {k: v["status"] for k, v in nodes.items()} == expect
    assert sorted(data["kindLabels"]) == sorted([
        "主CEO排單・plan", "交給團隊・a1", "執行項・a2", "執行項・a3", "主CEO整合・integrate",
        "PM 排單・plan", "執行項・i1", "執行項・i2", "PM 整合・integrate"])
    # lines: parent tree and child tree each draw their own edges
    assert data["treePaths"][0] == sorted(["plan>a1", "plan>a3", "a1>a2", "a1>integrate", "a2>integrate", "a3>integrate"])
    assert data["treePaths"][1] == sorted(["plan>i1", "i1>i2", "i1>integrate", "i2>integrate"])
    assert data["paths"] == 10
    # upstream is also written as text (the only link display on a phone)
    assert "上游：a1" in data["upstream"] and "上游：a1、a2、a3" in data["upstream"]
    # buttons only in legal states
    b = {k: v["buttons"] for k, v in nodes.items()}
    assert b[(A, "a2")] == ["詳情", "略過", "重派"] and b[(A, "a3")] == ["詳情", "略過"]
    assert b[(A, "a1")] == ["詳情", "見子 run"] and b[(A, "plan")] == ["詳情"] and b[(A, "integrate")] == ["詳情"]
    assert b[(C, "i1")] == ["詳情"] and b[(C, "i2")] == ["詳情", "略過"]
    # parent paused by the operator: only resume (+ add); the child is held by its parent: no resume of its own
    assert data["parentCtl"] == ["繼續", "加派"] and data["childCtl"] == ["加派"]
    assert all(n["hold"] for k, n in nodes.items() if k[0] == C) and not any(n["hold"] for k, n in nodes.items() if k[0] == A)
    assert "暫停原因：Operator手動暫停" in data["sectionText"]
    assert "上層暫停：上層 run 暫停中" in data["childSectionText"]
    assert data["hash"] == "#run=" + A
    # node detail: task text (falls back to the plan when the task cannot be read), result file, receipt
    assert data["taskReqs"] == [{"id": "task_20261015_100500_writer"}]
    assert "任務內文" in data["detailText"] and "交代：寫稿" in data["detailText"] and "結果檔（還沒有）" in data["detailText"]
    assert "無法讀取實際派出的內文" in data["detailText"] and "收據（尚無收據）" in data["detailText"]
    assert "這一步的交代內容沒有隨 run 回傳" in data["addedDetail"]
    # the child link opens the child run; back returns to the list
    assert data["childHash"] == "#run=" + C and data["childTopButtons"] == ["加派"]
    assert data["childNodes"] == [C + ":plan", C + ":i1", C + ":i2", C + ":integrate"]
    assert data["backHash"] == "#runs" and data["backRows"] == 6


def test_running_run_offers_pause_not_resume(tree):
    data = run(tree, "running")
    assert data["ctl"] == ["暫停", "加派"]
    assert [n["status"] for n in data["nodes"]] == ["exec"]
    assert all("重派" not in n["buttons"] for n in data["nodes"])


def test_done_run_has_no_controls_at_all(tree):
    data = run(tree, "done")
    assert data["ctl"] == []
    assert all(b == ["詳情"] for b in data["nodeButtons"])
    assert "F:/x/final.md" in data["text"]


# ---------------------------------------------------------------- operator controls
def test_controls_confirm_first_and_carry_run_id_and_step(tree):
    data = run(tree, "controls")
    assert A in data["resumeDialog"] and "解除暫停" in data["resumeDialog"]
    assert data["callsAfterCancel"] == 0  # cancel sends nothing
    assert data["controls"] == [
        {"run_id": A, "action": "resume"},
        {"run_id": A, "action": "retry", "step": "a2"},
        {"run_id": A, "action": "skip", "step": "a3"},
        {"run_id": C, "action": "skip", "step": "i2"}]  # the child run is controlled with its own run id
    assert "a2" in data["retryDialog"] and "會再花錢" in data["retryDialog"]
    assert [c["body"] for c in data["calls"]] == data["controls"] and {c["verb"] for c in data["calls"]} == {"run-control"}
    assert data["toast"] == "已略過"


def test_pause_asks_then_sends_pause(tree):
    data = run(tree, "pause")
    assert "暫停後引擎不再派出新任務" in data["dialog"] and D in data["dialog"]
    assert data["controls"] == [{"run_id": D, "action": "pause"}]


def test_add_form_params_cross_team_marker_and_empty_brief_blocked(tree):
    data = run(tree, "add")
    assert data["chiefGroups"] == ["隊", "bot"]
    opts = data["chiefOptions"]
    assert opts[:2] == ["team:video", "team:writing"] and "bot:writer" in opts and "bot:extra" in opts
    assert "bot:chief" not in opts  # the chief never gets work added for itself
    assert "請輸入交代內容" in data["emptyError"] and data["callsAfterEmpty"] == 0
    assert data["teamGroups"] == ["本隊", "隊外（越隊）"]
    assert all(o["v"].startswith("bot:") for o in data["teamOptions"])  # a team run only takes bots
    assert data["outsider"] == "bot:extra"
    assert "越隊：" in data["crossNote"] and HOSTILE_NAME in data["crossNote"]
    assert data["controls"] == [
        {"run_id": A, "action": "add", "to": "bot:writer", "brief": "補一份稿 <b>x</b>"},
        {"run_id": C, "action": "add", "to": "bot:extra", "brief": "跨隊幫忙"}]
