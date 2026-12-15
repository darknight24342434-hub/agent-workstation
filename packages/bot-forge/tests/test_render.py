"""W6 HTML and state integration, without opening a browser."""
import json
import re
import sys
from datetime import datetime
from types import SimpleNamespace as NS

import pytest
import forge
import statestore
import stateops
from test_observer import dialogue, send


def create(bid):
    return forge.cmd_create(NS(id=bid, name="名稱 <" + bid + ">", role="查證",
                               engine="codex", model="gpt-6-astra"))


def state(target, action, **p):
    return forge.operation("writer", target, action, p,
                           lambda tx: stateops.state(forge, tx, "writer", target, action, p))


def test_render_live_routines_uploads_observer_and_pure_view(dialogue):
    create("writer")
    create("auditor")
    state("routine", "create", object_id="daily", name="<每日>", prompt="check", schedule="0 9 * * 1-5")
    path = forge.BOTS / "writer/routines/daily/automation.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(last_run_at="2026-10-15T09:00:00+08:00", runs=[{"status": "accepted"}, {"status": "failed"}])
    forge.task_json(path, data)
    upload = forge.BOTS / "auditor/uploads/evidence.txt"
    upload.write_bytes(b"evidence")
    send("writer")
    send("ceo", "重查 <img src=x onerror=alert(1)>", True)
    page = forge.render_live("w6").read_text(encoding="utf-8")
    for text in ["純檢視", forge.VIEW_NOTICE, "例程", "附件", "schedule", "last_run_at",
                 "最近 run 狀態", "&lt;每日&gt;", "failed", "evidence.txt", "8 bytes",
                 "msg observer", "CEO 插話", "第 1／4 輪"]:
        assert text in page
    assert "<img" not in page and "<form" not in page and "<textarea" not in page
    assert "<input" not in page


def test_render_index_recent_thread_task_and_escaped_profile(dialogue):
    create("writer")
    create("auditor")
    task = forge.TASKS / "task_20261015_041500_writer"
    forge.task_json(task / "job_ref.json", {"state": "executed", "job_id": "job_offline"})
    out = forge.render_index()
    page = out.read_text(encoding="utf-8")
    for text in ["最後更新", "純檢視", forge.VIEW_NOTICE, "例程數", "最近任務",
                 "名稱 &lt;writer&gt;", "Codex", "gpt-6-astra", "local-box", "w6/live.html",
                 "task_20261015_041500_writer", "executed", "job_offline"]:
        assert text in page
    assert (out.parent / "w6/live.html").is_file()
    assert "<form" not in page and "<textarea" not in page and "<input" not in page


def test_create_update_refresh_index():
    create("writer")
    out = forge.LIVE_ROOT / "index.html"
    assert "名稱 &lt;writer&gt;" in out.read_text(encoding="utf-8")
    forge.cmd_update(NS(id="writer", name="更新名稱"))
    assert "更新名稱" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize("target,prefix,params", [
    ("routine", "rt", {"name": "中文例程", "prompt": "檢查"}),
    ("workflow", "wf", {"name": "中文流程", "description": "use this when checking", "body": "步驟"}),
])
def test_generated_id_cli_and_collision(target, prefix, params, monkeypatch, capsys):
    create("writer")
    monkeypatch.setattr(forge, "now", lambda: datetime.fromisoformat("2026-10-15T04:15:00+08:00"))
    action = "create" if target == "routine" else "write"
    assert forge.cmd_state(NS(id="writer", target=target, action=action, **params)) == 0
    assert prefix + "_20261015_041500" in capsys.readouterr().out
    # A distinct no-id request within the same second must never overwrite.
    with pytest.raises(statestore.StateError, match="EXISTS|COLLISION"):
        state(target, action, **dict(params, name="另一個"))
    data = statestore.records(forge.CEO_LOG)
    assert any(r.get("routine_id", r.get("workflow_id")) == prefix + "_20261015_041500" for r in data)


def test_user_memory_last_eight_and_forget_uses_store(monkeypatch):
    create("writer")
    for i in range(10):
        state("memory", "write", scope="user", fact="共用記憶%02d" % i)
    state("memory", "write", scope="user", tier="note", until="2000-01-01", fact="已到期")
    original = statestore.read_user_memory
    calls = []
    def read(bots, log):
        calls.append(bots)
        return original(bots, log)
    monkeypatch.setattr(statestore, "read_user_memory", read)
    ctx = forge.memory_context("writer")
    assert calls and "[user]" in ctx
    assert "共用記憶00" not in ctx and "共用記憶01" not in ctx
    assert all("共用記憶%02d" % i in ctx for i in range(2, 10))
    assert "已到期" not in ctx
    shared = forge.BOTS / "_user_memory.md"
    assert shared.read_text(encoding="utf-8").count("共用記憶") == 10
    state("memory", "forget", scope="user", fact="共用記憶09")
    assert "共用記憶09" not in forge.memory_context("writer")
    assert shared.exists()


def test_pair_automatically_refreshes_index(tmp_path, monkeypatch):
    create("writer")
    create("auditor")
    index_calls = []
    monkeypatch.setattr(forge, "render_index", lambda: index_calls.append(True))
    monkeypatch.setattr(forge, "render_live", lambda thread: tmp_path / "live.html")
    monkeypatch.setattr(forge, "spawn_bg", lambda *args: 123)
    def stub(cmd, **kwargs):
        assert kwargs["stdin"] == forge.subprocess.DEVNULL
        return NS(returncode=0, stdout="offline stub", stderr="")
    monkeypatch.setattr(forge.subprocess, "run", stub)
    assert forge.cmd_pair(NS(exec="writer", qa="auditor", thread="pair_stub",
                             task="離線測試", deliverable=None, max_turns=4,
                             ttl=60, wait=1, no_open=True)) == 0
    assert index_calls == [True]


def test_watch_does_not_finish_due_to_observer_count(dialogue, monkeypatch, capsys):
    send("writer")
    for i in range(4):
        send("ceo", "observer %d" % i, True)
    capsys.readouterr()
    delays = []
    def sleep(delay):
        delays.append(delay)
        statestore.atomic_write(dialogue / "_CLOSED", b"test end")
    monkeypatch.setattr(forge.time, "sleep", sleep)
    assert forge.cmd_watch(NS(thread="w6", minutes=1)) == 0
    assert delays == [3, 4]
    assert "WATCH_DONE" in capsys.readouterr().out


def test_live_engine_label_is_escaped(dialogue):
    p = dialogue / "thread.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["engines"]["writer"]["engine"] = "<img src=x>"
    forge.task_json(p, data)
    page = forge.render_live("w6").read_text(encoding="utf-8")
    assert "<img" not in page
    assert "&lt;img src=x&gt;" in page


def test_user_context_rejects_uncommitted_shared_transaction():
    create("writer")
    create("auditor")
    shared = forge.BOTS / "_user_memory.md"
    shared.write_bytes(b"- (2026-10-15) uncommitted\n")
    forge.task_json(forge.BOTS / "auditor/.state-transaction.json",
                    {"txid": "not-committed", "entries": [{"path": str(shared), "before": None}]})
    with pytest.raises(statestore.StateError, match="USER_RECOVERY_REQUIRED"):
        forge.memory_context("writer")
