"""WU8b 頁面測試（二）：主 CEO 入口、團隊任務改接 run-start、網址路由、輪詢、敵意文字、引擎前言長度對照。"""
from __future__ import annotations

import pytest

import dev_forge_entry
import devtree
import teamrun
from devtree import HOSTILE, HOSTILE_NAME
from wu8b_support import A, C, D, E, F, G, run, tree  # noqa: F401  (tree is a fixture)

# ---------------------------------------------------------------- chief entry
def test_chief_form_checks_confirm_text_and_run_start_params(tree):
    data = run(tree, "chief")
    assert "主CEO" in data["cardText"] and "尚未建立" not in data["cardText"]
    rows = data["requireRows"]
    assert "team:video" in rows and "bot:writer" in rows and "bot:extra" in rows and "bot:chief" not in rows
    assert "請先輸入需求" in data["emptyError"]
    assert "請縮短" in data["overError"]
    assert "控制字元" in data["ctrlError"]
    assert data["callsBefore"] == 0 and data["callsAtConfirm"] == 0  # nothing sent before the confirm dialog is accepted
    assert data["confirmTitle"] == "確認交給主 CEO"
    ct = data["confirmText"]
    assert "15 張" in ct and "花錢" in ct and "獨立品管" in ct and "任務看板暫停" in ct
    assert "必須用到" in ct and "隊：" + HOSTILE_NAME in ct and "bot：寫手" in ct and "brief.txt" in ct
    assert "做一支 <b>短片</b>" in ct
    up = tree / "bots" / "chief" / "uploads" / "brief.txt"
    assert up.is_file() and data["uploadBot"] == "chief"  # the attachment goes to the chief's uploads
    assert data["start"] == {"kind": "chief", "request": "做一支 <b>短片</b>\n第二行", "require": ["team:video", "bot:writer"],
                             "attach": [str(up.resolve())], "confirm": "RUN"}
    assert data["assignCount"] == 0
    assert data["hash"] == "#run=run_fixture_1" and data["tab"] == "runs"
    assert [c["verb"] for c in data["calls"]] == ["run-start"]


def test_confirm_text_uses_the_max_tasks_the_board_reported(tree):
    data = run(tree, "chiefmax", max_tasks=20)
    assert "20 張" in data["confirmText"] and "15 張" not in data["confirmText"]


@pytest.mark.parametrize("chief", ["gone", None])
def test_chief_card_without_chief_bot_says_not_built_and_raises_no_error(tree, chief):
    data = run(tree, "nochief", chief=chief)
    assert data["disabled"] is True and "尚未建立" in data["cardText"] and data["bannerShown"] is False
    assert data["botCards"] > 0
    if chief is None:
        assert "還沒設定主 CEO bot" in data["cardText"]


# ---------------------------------------------------------------- team task now goes through run-start
def test_team_task_button_uses_run_start_kind_team_with_limits(tree):
    data = run(tree, "team")
    assert data["hasRequire"] is False and data["title"] == "團隊任務：" + HOSTILE_NAME
    assert "請先輸入需求" in data["emptyError"] and "請縮短" in data["overError"]
    assert data["exactAccepted"] is True  # exactly at the limit still goes through
    ct = data["confirmText"]
    assert "15 張" in ct and "PM 會先排分工單" in ct and HOSTILE_NAME in ct
    assert data["callsAfterCancel"] == 0
    assert data["start"] == {"kind": "team", "team": "video", "request": "做一支短片", "confirm": "RUN"}
    assert data["assignCount"] == 0  # the old single assign to the PM is gone


# ---------------------------------------------------------------- routing and polling
def test_deep_link_run_opens_that_run_directly(tree):
    data = run(tree, "deeplink", hash_="#run=" + A)
    assert data["tab"] == "runs" and data["hash"] == "#run=" + A
    assert data["hasDetail"] is True and data["nodeCount"] == 9 and data["rows"] == 0
    assert data["runReqs"] == [{"run_id": A}] and data["runsReqs"] == 0


def test_deep_link_runs_opens_the_list_and_bad_hash_is_ignored(tree):
    data = run(tree, "deeplink", hash_="#runs")
    assert data["tab"] == "runs" and data["rows"] == 6 and data["hasDetail"] is False
    bad = run(tree, "deeplink", hash_="#run=../../etc")
    assert bad["tab"] == "bots" and bad["hasDetail"] is False and bad["runReqs"] == []


def test_polling_every_15s_stops_when_hidden_or_leaving_the_board(tree):
    data = run(tree, "polling")
    assert data["intervalsOnBoard"] == [15000]
    assert data["tickFetched"] == 1
    assert data["intervalsHidden"] == [] and data["hiddenTickFetched"] == 0  # hidden page: no timer, a stray tick does nothing
    assert data["intervalsVisible"] == [15000] and data["visibleFetched"] >= 1
    assert data["intervalsAfterLeave"] == [] and data["tabAfterLeave"] == "bots" and data["hashAfterLeave"] == ""
    assert data["detailTickFetched"] == 1
    assert data["mobileTab"] == "runs" and data["mobileHash"] == "#runs"


def test_hostile_api_text_stays_text_on_the_board(tree):
    data = run(tree, "hostile")
    joined = "\n".join(data["rowTexts"])
    assert "<script>alert(1)</script>" in joined and HOSTILE_NAME in joined
    assert "<script>alert(1)</script>" in data["detail"] and "<b>boom</b>" in data["detail"]
    assert "\x07" not in data["detail"] and "\x1b" not in data["detail"]
    assert data["nodes"] == 9
    assert "path" in data["created"] and "svg" in data["created"]


def test_missing_run_shows_the_server_error_without_a_banner(tree):
    data = run(tree, "servererror")
    assert "NOT_FOUND" in data["detailError"] and data["bannerShown"] is False


# ---------------------------------------------------------------- the 8000-character rule follows the engine, not a guess
def engine_text(root, monkeypatch, kind, request, team=None, require=()):
    """The real teamrun.plan_task_text, pointed at the temp tree (paths restored after the test)."""
    import forge
    import fusion_client
    for obj, name in ((forge, "BOTS"), (forge, "TASKS"), (forge, "CEO_LOG"), (forge, "TALK_ROOT"),
                      (forge, "LIVE_ROOT"), (fusion_client, "JOBS")):
        monkeypatch.setattr(obj, name, getattr(obj, name))
    # The frozen legacy page counts the deliver rule with a placeholder root; pin the engine to the same root
    # (the real root depends on where the package is installed).
    monkeypatch.setattr(teamrun, "DELIVER_RULE",
                        teamrun.DELIVER_RULE.replace(teamrun.DELIVER_ROOT, "<BOTFORGE_HOME>\\deliverables"))
    f = dev_forge_entry.point_at(root)
    run_ = dict(run_id="run_20261015_100000_aaaaaa", kind=kind, team=team, require=list(require), request=request)
    return teamrun.plan_task_text(f, run_, {})


def shown(text):
    import re
    return int(re.search(r"佔 (\d+) 字，另留", text).group(1))


def test_chief_preface_length_equals_the_real_engine_text(tree, monkeypatch):
    data = run(tree, "chief", hostile=False)
    assert shown(data["formText"] + data["countBefore"]) == len(engine_text(tree, monkeypatch, "chief", ""))
    required = ["team:video", "bot:writer"]
    assert shown(data["countAfterPick"]) == len(engine_text(tree, monkeypatch, "chief", "", require=required))


def test_team_preface_length_equals_the_real_engine_text(tree, monkeypatch):
    data = run(tree, "team", hostile=False)
    assert data["pref"] == len(engine_text(tree, monkeypatch, "team", "", team="video"))


@pytest.mark.parametrize("scenario,kind,team", [("chief", "chief", None), ("team", "team", "video")])
def test_boundary_is_exactly_where_the_engine_starts_truncating(tree, monkeypatch, scenario, kind, team):
    data = run(tree, scenario, hostile=False)
    room = 8000 - data["pref"] - 40
    fits = engine_text(tree, monkeypatch, kind, "x" * room, team=team)
    over = engine_text(tree, monkeypatch, kind, "x" * (room + 1), team=team)
    assert ("x" * room + "\n\n【輸出要求】") in fits  # room characters go through whole
    assert ("x" * room + "…（已截斷）") in over  # one more and the engine cuts the request
    assert len(fits) <= 8000
    assert data["overError"] and "請縮短" in data["overError"]
