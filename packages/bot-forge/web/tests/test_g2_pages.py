"""G fix2（2026-10-22）看板：排程「結果／路徑」欄顯示後端 result_text（執行中／正常／尚未執行／代碼 N），原始代碼不當主文字、
舊資料沒有 result_text 不顯示「正常」；機器顯示路徑（主路徑／備援 <host>），備援成功不算異常、能不能通只看 status；
console 的 fail_streak 不顯示、單次逾時（status ok）不標紅；時間戳無效時沿用後端 note「健康檔時間戳無效」並顯示在任務那行，
恢復後消失；惡意字樣只當文字。巡檢檔放開發樹預設落點；node 跑 p1_dom_driver.js 的 logi 情境（欄位見 engRows[i][3]）。"""
from __future__ import annotations

from test_g_board_api import NO_ENV, at, check, default_path, put_health, snapshot
from test_p1_pages import run, tree  # noqa: F401  (tree 是 fixture)
from test_wo3_board_api import call

COL = 3  # 明細表欄位：群、項目、狀態、結果／路徑、說明、檢查時間、異常起始、延遲


def sched(sid, code, text, status="ok", detail="排程狀態：就緒"):
    row = check("schedule:" + sid, "schedule", sid, status, detail, fail_streak=0)
    if code is not ...:
        row["result_code"] = code
    if text is not ...:
        row["result_text"] = text
    return row


def cells(d):
    return {r[0]: r for r in d["engRows"]}


def test_schedule_result_text_route_and_streak(tree):
    rows = [sched("running", 267009, "執行中"), sched("okay", 0, "正常"), sched("never", 267011, "尚未執行"),
            sched("pos", 5, "代碼 5"), sched("neg", -2147020576, "代碼 -2147020576"),
            sched("timeout", None, "查詢逾時"), sched("old", ..., ...),  # 舊資料：沒有 result_code／result_text
            check("machine:mac1", "machine", "Mac 主", "ok", "TCP 連線正常（主路徑 mac-laptop.local）", route="primary"),
            check("machine:mac2", "machine", "Mac 備", "ok", "主機名解析失敗；備援 192.0.2.10 連線正常",
                  route="fallback:192.0.2.10"),
            check("machine:mac3", "machine", "Mac 斷", "fail", "主機名解析失敗；備援 192.0.2.10 也連不上",
                  route="fallback:192.0.2.10"),
            check("console:8791", "console", "總控台 8791", "ok", "單次逾時（第 1 次），暫不告警", fail_streak=1),
            check("machine:evil", "machine", "Evil", "ok", "<img src=x onerror=alert(1)>", route="fallback:<b>x</b>")]
    mac3 = rows[9]
    # 告警要一個（fail）＋一個（warn）才出現「+1」，順便驗只有 mac3 標紅
    put_health(default_path(tree), snapshot("fail", rows, [dict(mac3, since=at(600))], summary="後勤：機器 3/4"))
    d = run(tree, "logi", env=NO_ENV)
    assert not d["violations"] and d["writes"] == 0
    c = cells(d)
    for sid, want in (("running", "執行中"), ("okay", "正常"), ("never", "尚未執行"), ("pos", "代碼 5"),
                      ("neg", "代碼 -2147020576"), ("timeout", "查詢逾時"), ("old", "")):
        assert c["schedule:" + sid][3][COL] == want, sid
    assert "267009" not in c["schedule:running"][2] and "267011" not in c["schedule:never"][2]  # 原始代碼不出現在畫面
    assert c["schedule:old"][3][COL] != "正常"  # 舊資料沒 result_text：結果欄不顯示正常（null 不當 0；狀態欄另依 status）
    assert c["machine:mac1"][3][COL] == "主路徑" and c["machine:mac2"][3][COL] == "備援 192.0.2.10"
    assert c["machine:mac1"][3][0] == "機器" and c["schedule:okay"][3][0] == "排程" and c["console:8791"][3][0] == "總控台"
    assert c["machine:mac3"][3][COL] == "備援 192.0.2.10" and "也連不上" in c["machine:mac3"][2]
    assert "logibad" not in c["machine:mac2"][1] and "logibad" in c["machine:mac3"][1]  # 備援成功不算異常；能不能通看 status
    assert d["logiButtons"] == ["後勤異常：Mac 斷"]
    con = c["console:8791"]
    assert "logibad" not in con[1] and "單次逾時" in con[2] and "fail_streak" not in con[2] and "streak" not in d["engText"]
    assert c["machine:evil"][3][COL] == "備援 <b>x</b>" and "<img src=x onerror=alert(1)>" in c["machine:evil"][2]


def test_invalid_timestamp_note_shows_and_recovers(tree):
    put_health(default_path(tree), snapshot(summary="後勤：機器 1/1 ✓"))
    m = call(tree, "monitor", {}, env=NO_ENV)[1]
    assert set(m["logistics"]) == {"overall", "summary", "generated_at", "stale", "anomalies"}  # 正常資料不多 note 鍵
    bad = check("nas:nas", "nas", "NAS", "fail", "連不上")
    put_health(default_path(tree), dict(snapshot("fail", [bad], [dict(bad, since=at(60))], summary="後勤：NAS 0/1"),
                                        generated_at="壞掉的時間"))
    code, m = call(tree, "monitor", {}, env=NO_ENV)
    h = m["health"]
    assert code == 0 and h["overall"] == "unknown" and h["stale"] is True and h["note"] == "健康檔時間戳無效"
    assert [c["id"] for c in h["checks"]] == ["nas:nas"] and [a["id"] for a in h["anomalies"]] == ["nas:nas"]  # 明細照留
    assert m["logistics"]["overall"] == "unknown" and m["logistics"]["note"] == "健康檔時間戳無效"
    assert m["logistics"]["anomalies"] == ["nas:nas"]
    d = run(tree, "logi", env=NO_ENV)
    assert "健康檔時間戳無效" in d["lastLine"] and "後勤資料過時" in d["lastLine"] and "logibad" not in d["lastCls"]
    assert "健康檔時間戳無效" not in d["afterLast"] and "過時" not in d["afterLast"]  # 新快照時間正常就消失


def test_second_round_alerts_follow_backend_status_and_hostile_text(tree):
    """console 第 2 次（後端改 warn）、排程第 2 次（後端改 fail）才標紅；看板只看後端 status，不自己從 detail 推。
    惡意 result_text／note 只當文字。"""
    con = check("console:8790", "console", "報告伺服器 8790", "warn", "連續逾時（第 2 次）", fail_streak=2)
    sch = sched("MyBotsMonitor", -2147020576, "代碼 -2147020576", status="fail", detail="上次結果：代碼 -2147020576（第 2 次）")
    evil = sched("evil", 1, "<script>alert(1)</script>")
    put_health(default_path(tree), dict(snapshot("fail", [con, sch, evil],
                                                 [dict(sch, since=at(600)), dict(con, since=at(600))], summary="後勤：排程 2/3"),
                                        note="<img src=x onerror=alert(2)>注意"))
    d = run(tree, "logi", env=NO_ENV)
    c = cells(d)
    assert "logibad" in c["console:8790"][1] and "logibad" in c["schedule:MyBotsMonitor"][1]
    assert "logibad" not in c["schedule:evil"][1] and c["schedule:evil"][3][COL] == "<script>alert(1)</script>"
    assert d["logiButtons"] == ["後勤異常：MyBotsMonitor（+1）"]
    assert "<img src=x onerror=alert(2)>注意" in d["engText"] and "streak" not in d["engText"]
    assert not d["violations"] and d["writes"] == 0
