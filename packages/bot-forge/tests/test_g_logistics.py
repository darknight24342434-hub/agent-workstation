"""階段 2-G 介面離線測試；探測全部注入假值，不呼叫模型或排程。"""
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import pytest

import forge
import forge_json
from monitor import health_collector as hc
import teamrun

NOW = 1792500000


@pytest.fixture(autouse=True)
def isolated_patrol_state(tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOTS_MONITOR_STATE", str(tmp_path / "state"))


@pytest.fixture
def health_env(tmp_path, monkeypatch):
    path = tmp_path / "後勤" / "health.json"
    monkeypatch.setenv("MYBOTS_HEALTH_PATH", str(path))
    monkeypatch.setenv("MYBOTS_MONITOR_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("MYBOTS_MONITOR_OUT", str(path.parent))
    monkeypatch.delenv("MYBOTS_HEALTH_TARGETS", raising=False)
    monkeypatch.setattr(hc.time, "time", lambda: NOW)
    return path


def probes(**changes):
    result = {"tcp": lambda t: 7, "http": lambda t: 200, "schedule": lambda t: ("Ready", 0),
              "disk": lambda t: NS(total=100, free=80), "mtime": lambda t: NOW}
    result.update(changes)
    return result


def seed(path, at=NOW):
    return hc.run_once(output_path=path, probes=probes(), now_epoch=at)


def test_health_missing_readonly_and_read_verb_registration(health_env):
    out = forge_json.verb_health(forge, None)
    assert out["ok"] is True and out["overall"] == "unknown"
    assert out["checks"] == out["anomalies"] == [] and out["stale"] is True
    assert not health_env.parent.exists()
    assert "health" in forge_json.READ_VERBS and "health" not in forge_json.WRITE_VERBS
    assert forge_json.STDIN_FIELDS["health"] == ((), ())


@pytest.mark.parametrize("age,stale", [(0, False), (900, False), (901, True)])
def test_health_age_boundary(health_env, age, stale):
    seed(health_env, NOW - age)
    before = health_env.read_bytes()
    out = forge_json.verb_health(forge, None)
    assert out["overall"] == "ok" and out["age_seconds"] == age and out["stale"] is stale
    assert health_env.read_bytes() == before


@pytest.mark.parametrize("timestamp", [None, "壞時間", "2026-10-20T00:00:00", 123, "缺少欄位"])
def test_unusable_timestamp_is_unknown_preserves_details_and_run_view(health_env, timestamp, monkeypatch):
    doc = hc.run_once(output_path=health_env, probes=probes(tcp=lambda t: (_ for _ in ()).throw(OSError("假離線"))),
                      now_epoch=NOW)
    if timestamp == "缺少欄位":
        doc.pop("generated_at")
    else:
        doc["generated_at"] = timestamp
    hc.write_json(health_env, doc)
    before = health_env.read_bytes()
    out = forge_json.verb_health(forge, None)
    assert out["stale"] is True and out["overall"] == "unknown" and out["age_seconds"] is None
    assert out["note"] == "健康檔時間戳無效"
    assert out["checks"] == doc["checks"] and out["anomalies"] == doc["anomalies"]
    run = fake_run("run_20261020_000000_aaaaaa")
    monkeypatch.setattr(teamrun, "boss_attention", lambda *args, **kw: {})
    logistics = teamrun.run_view(forge, run["run_id"], _index={run["run_id"]: run}, _attention={})["logistics"]
    assert logistics["overall"] == "unknown" and logistics["stale"] is True
    assert logistics["note"] == "健康檔時間戳無效"
    assert logistics["anomalies"] == [r["id"] for r in doc["anomalies"]]
    assert health_env.read_bytes() == before


def test_forge_json_parser_and_empty_stdin(health_env, monkeypatch, capsys):
    assert forge_json.main(["health"], forge) == 0
    assert json.loads(capsys.readouterr().out)["overall"] == "unknown"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf-8"))
    assert forge_json.main(["health", "--stdin"], forge) == 0
    assert json.loads(capsys.readouterr().out)["stale"] is True
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"check_now":true}'), encoding="utf-8"))
    assert forge_json.main(["health", "--stdin"], forge) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "BAD_ARG"
    assert not health_env.exists()


def test_path_overrides_and_live_root_fallback(tmp_path, monkeypatch):
    for env in ("MYBOTS_HEALTH_PATH", "MYBOTS_MONITOR_OUT"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(forge, "LIVE_ROOT", tmp_path / "報告")
    default = forge.LIVE_ROOT / "monitor" / "health.json"
    seed(default)
    assert forge_json.verb_health(forge, None)["overall"] == "ok"
    monkeypatch.setenv("MYBOTS_MONITOR_OUT", str(tmp_path / "覆寫"))
    assert forge_json.verb_health(forge, None)["overall"] == "unknown"
    monkeypatch.setenv("MYBOTS_HEALTH_PATH", str(default))
    assert forge_json.verb_health(forge, None)["overall"] == "ok"


def fake_run(ident, child=None):
    return dict(run_id=ident, kind="chief", team=None, status="running", request="測試任務", require=[],
                dispatched=0, max_tasks=15, created_at=hc.iso(NOW), items=[], integrate_note="",
                steps=[] if child is None else [dict(id="a1", type="team", status="pending", child_run=child)])


def test_run_view_logistics_shared_snapshot_and_list_has_none(health_env, monkeypatch):
    hc.run_once(output_path=health_env, probes=probes(http=lambda t: 503), now_epoch=NOW - 300)
    doc = hc.run_once(output_path=health_env, probes=probes(http=lambda t: 503), now_epoch=NOW)
    parent = fake_run("run_20261020_000000_aaaaaa", "run_20261020_000001_bbbbbb")
    child = fake_run("run_20261020_000001_bbbbbb")
    monkeypatch.setattr(teamrun, "load_run", lambda f, ident: parent)
    monkeypatch.setattr(teamrun, "load_all", lambda f: [parent, child])
    monkeypatch.setattr(teamrun, "needs_boss_index", lambda f, index: {})
    monkeypatch.setattr(teamrun, "boss_attention", lambda *args, **kw: {})
    reader = forge_json.verb_health
    reads = []
    def read(f, a):
        reads.append(1)
        return reader(f, a)
    monkeypatch.setattr(forge_json, "verb_health", read)
    view = teamrun.run_view(forge, parent["run_id"])
    logistics = view["logistics"]
    assert logistics == {"overall": "fail", "summary": doc["summary"], "generated_at": doc["generated_at"],
                         "stale": False, "anomalies": [a["id"] for a in doc["anomalies"]]}
    assert view["steps"][0]["child"]["logistics"] == logistics and reads == [1]
    assert "logistics" not in parent and "logistics" not in child
    assert all("logistics" not in row for row in teamrun.list_runs(forge))
    assert reads == [1]


def test_run_view_missing_health_is_unknown(health_env, monkeypatch):
    run = fake_run("run_20261020_000000_aaaaaa")
    monkeypatch.setattr(teamrun, "boss_attention", lambda *args, **kw: {})
    view = teamrun.run_view(forge, run["run_id"], _index={run["run_id"]: run}, _attention={})
    assert view["logistics"]["overall"] == "unknown" and view["logistics"]["stale"] is True
    assert view["logistics"]["anomalies"] == []


def test_cli_health_is_readonly_and_check_now_uses_injected_probes(health_env, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["forge.py", "health"])
    assert forge.main() == 0
    text = capsys.readouterr().out
    assert "尚無巡檢資料" in text and "後勤資料過時" in text
    assert not health_env.exists() and not forge.BOTS.exists() and not forge.TASKS.exists()
    # 使用真正的一輪收集與落盤，只把五種探測換成假函式。
    monkeypatch.setattr(hc, "default_probes", lambda: probes(http=lambda t: 503))
    monkeypatch.setattr(sys, "argv", ["forge.py", "health", "--check-now"])
    assert forge.main() == 0
    text = capsys.readouterr().out
    assert "✓" in text
    first = json.loads(health_env.read_text(encoding="utf-8"))
    assert first["overall"] == "ok"
    assert next(r for r in first["checks"] if r["id"] == "console:8791")["fail_streak"] == 1
    assert forge.main() == 0
    text = capsys.readouterr().out
    assert "⚠" in text and "總控台 8791" in text and "HTTP 503" in text
    assert "後勤資料過時" not in text
    assert json.loads(health_env.read_text(encoding="utf-8"))["overall"] == "fail"
    assert not forge.BOTS.exists() and not forge.TASKS.exists()


def test_cli_check_now_and_background_share_patrol_lock(health_env, monkeypatch, capsys):
    import threading
    entered, release = threading.Event(), threading.Event()
    # 真背景收集器搭配阻塞的假 TCP，驗證持鎖直到快照與 history 完成。
    def tcp(target):
        entered.set()
        assert release.wait(5)
        return 1
    monkeypatch.setattr(hc, "default_probes", lambda: probes(tcp=tcp))
    monkeypatch.setattr(sys, "argv", ["forge.py", "health", "--check-now"])
    thread = hc.start_if_due(now_epoch=NOW)
    try:
        assert entered.wait(2)
        assert forge.main() == 1
        assert capsys.readouterr().out.strip() == "巡檢進行中，請稍後"
        assert not health_env.exists()
        assert not health_env.with_name("health_history.jsonl").exists()
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert hc.valid_snapshot(json.loads(health_env.read_text(encoding="utf-8")))
    original = health_env.with_name("health_history.jsonl").read_bytes()
    assert forge.main() == 0
    assert health_env.with_name("health_history.jsonl").read_bytes() == original
