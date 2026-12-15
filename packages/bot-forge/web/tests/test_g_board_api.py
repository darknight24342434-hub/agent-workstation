"""階段 2-G 後勤巡檢（2026-10-21）看板資料層：monitor 每輪只讀一份 health.json 快照（後端 health_collector.read_snapshot），
附 health（完整）與 logistics（摘要＋異常 id）；本機 health 動詞同一份。缺檔、壞檔、連結、無效時間戳＝unknown＋過時，
不建檔、不退假資料；不在請求裡跑任何探測。全部用臨時樹，不連網、不查排程。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

import devtree
import wo3_support as W
from test_c_board_api_more import inproc
from test_wo3_board_api import call

TZ = timezone(timedelta(hours=8))
NO_ENV = {"MYBOTS_HEALTH_PATH": None, "MYBOTS_MONITOR_OUT": None}


@pytest.fixture
def tree(tmp_path):
    return W.build(tmp_path / "tree")


def at(seconds_ago):
    return (datetime.now(TZ) - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds")


def check(cid, group, label, status, detail="", **kw):
    return dict(id=cid, group=group, label=label, status=status, detail=detail, required=True, checked_at=at(5), **kw)


def snapshot(overall="ok", checks=None, anomalies=None, age=30, summary=None):
    checks = checks if checks is not None else [check("machine:pcs", "machine", "gpu-box", "ok", "TCP 連線正常", latency_ms=25.5)]
    return dict(schema="mybots.health/1", generated_at=at(age), generator="monitor/health_collector.py", by="ops",
                overall=overall, summary=summary or "後勤：機器 1/1 ✓", checks=checks, anomalies=anomalies or [])


def default_path(tree):
    return tree / "reports" / "monitor" / "health.json"


def put_health(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(doc, ensure_ascii=False).encode("utf-8"))


def test_missing_and_broken_health_is_unknown_and_stale_without_creating_files(tree):
    code, m = call(tree, "monitor", {}, env=NO_ENV)
    h = m["health"]
    assert code == 0 and h["overall"] == "unknown" and h["stale"] is True and h["checks"] == [] and h["anomalies"] == []
    assert m["logistics"] == dict(overall="unknown", summary="後勤：尚無巡檢資料", generated_at=None, stale=True, anomalies=[])
    assert not default_path(tree).exists() and m["trees"] and m["trees"][0]["run_id"] == W.A  # 不建檔、任務清單照常
    # 看板動詞表三處一致（board_api、dev_server、8791）：不另開 health 動詞，只經 monitor
    assert call(tree, "health", {}, env=NO_ENV)[1]["code"] == "BAD_ARG"  # board_api 對不認得的動詞回 BAD_ARG
    default_path(tree).parent.mkdir(parents=True)
    default_path(tree).write_bytes(b"{broken")
    h = call(tree, "monitor", {}, env=NO_ENV)[1]["health"]
    assert h["overall"] == "unknown" and h["stale"] is True
    for bad_ts in ("not a time", "2026-10-21T00:00:00", None, 12345):  # 格式錯、沒時區、空、非字串
        put_health(default_path(tree), dict(snapshot(), generated_at=bad_ts))
        m = call(tree, "monitor", {}, env=NO_ENV)[1]
        h = m["health"]
        assert h["stale"] is True and h["overall"] == "unknown" and m["logistics"]["overall"] == "unknown", bad_ts
        if h["checks"]:  # 後端認得的檔：明細照留、標明原因；認不得（valid_snapshot 不過）就是尚無資料
            assert h["note"]


def test_default_path_env_override_and_staleness(tree, tmp_path):
    put_health(default_path(tree), snapshot(summary="後勤：預設落點 ✓"))
    code, m = call(tree, "monitor", {}, env=NO_ENV)
    assert code == 0 and m["health"]["summary"] == "後勤：預設落點 ✓" and m["health"]["stale"] is False
    assert m["health"]["path"] == str(default_path(tree))
    other = tmp_path / "elsewhere" / "health.json"
    put_health(other, snapshot(summary="後勤：環境變數 ✓"))
    h = call(tree, "monitor", {}, env={"MYBOTS_HEALTH_PATH": str(other), "MYBOTS_MONITOR_OUT": None})[1]["health"]
    assert h["summary"] == "後勤：環境變數 ✓" and h["path"] == str(other)
    put_health(default_path(tree), snapshot(age=860))
    assert call(tree, "monitor", {}, env=NO_ENV)[1]["health"]["stale"] is False
    put_health(default_path(tree), snapshot(age=960))
    assert call(tree, "monitor", {}, env=NO_ENV)[1]["health"]["stale"] is True  # 超過 900 秒


def test_anomalies_summary_and_hostile_text_pass_through_as_data(tree):
    bad = check("nas:nas", "nas", "<script>alert(1)</script>NAS", "fail", "連不上 <b>x</b>")
    warn = check("disk:F", "disk", "F 槽", "warn", "剩 8%")
    doc = snapshot("fail", [bad, warn, check("machine:pcs", "machine", "gpu-box", "ok")],
                   [dict(bad, since=at(600)), dict(warn, since=at(300))], summary="後勤：NAS 0/1、磁碟 2/3")
    put_health(default_path(tree), doc)
    m = call(tree, "monitor", {}, env=NO_ENV)[1]
    assert m["logistics"]["overall"] == "fail" and m["logistics"]["anomalies"] == ["nas:nas", "disk:F"]
    assert m["health"]["anomalies"][0]["label"] == "<script>alert(1)</script>NAS" and m["health"]["anomalies"][0]["since"]
    assert len(m["health"]["checks"]) == 3


def test_health_link_is_refused(tree, tmp_path):
    real = tmp_path / "real_health.json"
    put_health(real, snapshot())
    default_path(tree).parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(real, default_path(tree))
    except (OSError, NotImplementedError):
        os.link(real, default_path(tree))  # 符號連結要管理員權限；硬連結不用，statestore.no_links 一樣拒絕
    h = call(tree, "monitor", {}, env=NO_ENV)[1]["health"]
    assert h["overall"] == "unknown" and h["stale"] is True and "連結" in h["note"]


def test_one_snapshot_read_per_monitor_and_no_probing(tree):
    put_health(default_path(tree), snapshot())
    code, d = inproc(tree, dict(op="health_guarded"))
    assert code == 0 and d["reads"] == 1 and d["probes"] == 0 and d["ok"] is True and d["overall"] == "ok"


def test_large_snapshot_is_not_truncated(tree):
    checks = [check("disk:%d" % i, "disk", "磁碟 %d" % i, "ok") for i in range(200)]
    nas = check("nas:nas", "nas", "NAS", "fail", "連不上")
    anomalies = [dict(check("x:%d" % i, "disk", "x%d" % i, "warn"), since=at(60)) for i in range(205)]
    put_health(default_path(tree), snapshot("fail", checks + [nas], [dict(nas, since=at(60))] + anomalies))
    m = call(tree, "monitor", {}, env=NO_ENV)[1]
    assert len(m["health"]["checks"]) == 201 and m["health"]["checks"][-1]["id"] == "nas:nas"
    assert len(m["health"]["anomalies"]) == 206 and len(m["logistics"]["anomalies"]) == 206
