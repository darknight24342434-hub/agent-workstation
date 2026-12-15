"""階段 2-G 後勤巡檢（2026-10-21）頁面：任務展開最後一行「後勤：…」（只一個前綴；全正常灰字 ✓）；有異常時左欄最底紅字
「後勤異常：<第一項>（+N）」，點了只切到工程區的後勤明細（不送任何請求、沒有動手按鈕）；過時／沒資料灰字標明；
寫一份新快照後下一輪輪詢恢復。巡檢檔放在開發樹預設落點 reports\\monitor\\health.json；node 跑 p1_dom_driver.js 的 logi 情境。"""
from __future__ import annotations

import pytest

from test_g_board_api import at, check, default_path, put_health, snapshot
from test_p1_pages import run, tree  # noqa: F401  (tree 是 fixture)

NO_ENV = {"MYBOTS_HEALTH_PATH": None, "MYBOTS_MONITOR_OUT": None}


def test_all_ok_shows_grey_line_and_no_alert(tree):
    put_health(default_path(tree), snapshot(summary="後勤：機器 4/4、NAS 1/1 ✓"))
    d = run(tree, "logi", env=NO_ENV)
    assert d["logiHidden"] is True and d["logiText"] == ""
    assert d["lastLine"] == "後勤：機器 4/4、NAS 1/1 ✓" and "logibad" not in d["lastCls"] and d["detailLogiCount"] == 1
    assert not d["violations"] and d["writes"] == 0


def test_fail_and_warn_alert_opens_engineering_detail_only(tree):
    bad = check("nas:nas", "nas", "<script>alert(1)</script>NAS", "fail", "連不上 <b>x</b>")
    warn = check("disk:F", "disk", "F 槽", "warn", "剩 8%")
    ok = check("machine:pcs", "machine", "gpu-box", "ok", "TCP 連線正常", latency_ms=25.5)
    put_health(default_path(tree), snapshot("fail", [bad, warn, ok], [dict(bad, since=at(600)), dict(warn, since=at(300))],
                                            summary="後勤：NAS 0/1、磁碟 2/3"))
    d = run(tree, "logi", env=NO_ENV)
    assert d["logiHidden"] is False and d["logiButtons"] == ["後勤異常：<script>alert(1)</script>NAS（+1）"]
    assert d["lastLine"] == "後勤：NAS 0/1、磁碟 2/3" and "logibad" in d["lastCls"] and d["detailLogiCount"] == 1
    assert d["engOpen"] is True and d["chipPressed"] == ["後勤巡檢"]
    rows = {r[0]: r for r in d["engRows"]}
    assert set(rows) == {"nas:nas", "disk:F", "machine:pcs"}
    assert "logibad" in rows["nas:nas"][1] and "logibad" in rows["disk:F"][1] and "logibad" not in rows["machine:pcs"][1]
    assert "<script>alert(1)</script>NAS" in rows["nas:nas"][2] and "連不上 <b>x</b>" in rows["nas:nas"][2] and "異常" in rows["nas:nas"][2]
    assert "25.5" in rows["machine:pcs"][2]
    assert d["engButtons"] == []  # 明細區沒有任何按鈕（不放修復／重啟／重新巡檢）
    assert d["fetchesFromClick"] == []  # 點紅字只切畫面，不送任何請求
    assert not d["violations"] and d["writes"] == 0
    # 下一輪：新快照全正常 → 紅字消失
    assert d["afterHidden"] is True and d["afterLast"] == "後勤：恢復 4/4 ✓" and "logibad" not in d["afterCls"]


@pytest.mark.parametrize("make", ["stale", "missing", "stale_fail"])
def test_stale_or_missing_is_grey_and_recovers(tree, make):
    if make == "stale":
        put_health(default_path(tree), snapshot(age=3600, summary="後勤：機器 4/4 ✓"))
    if make == "stale_fail":  # 過時但有異常：異常列與舊明細保留，另標過時
        bad = check("nas:nas", "nas", "NAS", "fail", "連不上")
        put_health(default_path(tree), snapshot("fail", [bad], [dict(bad, since=at(4000))], age=3600, summary="後勤：NAS 0/1"))
    d = run(tree, "logi", env=NO_ENV)
    assert d["logiHidden"] is False and "後勤資料過時" in d["logiText"]
    if make == "stale_fail":
        assert d["logiButtons"] == ["後勤異常：NAS"] and [r[0] for r in d["engRows"]] == ["nas:nas"]
        assert "連不上" in d["engRows"][0][2] and "後勤資料過時" in d["engText"] and "巡檢時間" in d["engText"]
        assert "後勤資料過時" in d["lastLine"] and "logibad" not in d["lastCls"]  # 過時不標紅
        assert d["afterHidden"] is True and "過時" not in d["afterLast"]
        return
    assert d["logiButtons"] == []
    assert "後勤資料過時" in d["lastLine"] and d["detailLogiCount"] == 1
    if make == "stale":
        assert "最後巡檢" in d["logiText"] and "最後巡檢" in d["lastLine"] and "✓" in d["lastLine"]
    else:
        assert "還沒有巡檢資料" in d["logiText"] and d["lastLine"].startswith("後勤：尚無巡檢資料")
    assert d["afterHidden"] is True and d["afterText"] == "" and "過時" not in d["afterLast"]
