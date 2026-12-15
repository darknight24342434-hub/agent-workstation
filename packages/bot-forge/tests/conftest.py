"""All BotForge tests are offline; missed stubs must fail before any network I/O."""
import socket
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fusion_client


@pytest.fixture(autouse=True)
def block_live_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("LIVE_NETWORK_FORBIDDEN: tests must monkeypatch Fusion or its transport")
    monkeypatch.setattr(fusion_client, "_open", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


# Session-wide audit protection starts before test collection; unlike monkeypatch,
# it also covers saved aliases and accidental process launches that escape stubs.
_ORIGINAL_CONNECT = socket.socket.connect
_AUDIT_ACTIVE = False
_AUDIT_BLOCKS = {}


def _offline_audit(event, args):
    if _AUDIT_ACTIVE and event in {
        "socket.connect", "socket.sendto", "socket.getaddrinfo",
        "subprocess.Popen", "os.system", "os.startfile", "os.posix_spawn",
        "os.spawn", "os.exec",
    }:
        _AUDIT_BLOCKS[event] = _AUDIT_BLOCKS.get(event, 0) + 1
        pytest.fail("LIVE_NETWORK_FORBIDDEN: offline audit blocked " + event)


def pytest_sessionstart(session):
    global _AUDIT_ACTIVE
    _AUDIT_ACTIVE = True
    sys.addaudithook(_offline_audit)


def pytest_collection_finish(session):
    # Collection stays guarded. During execution the audit is switched on per root-suite
    # test (below); web/tests runs under its own loopback-only guard because it starts
    # dev_server on 127.0.0.1, which this audit would otherwise deny.
    global _AUDIT_ACTIVE
    _AUDIT_ACTIVE = False


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    global _AUDIT_ACTIVE
    _AUDIT_ACTIVE = Path(str(item.path)).resolve().is_relative_to(Path(__file__).resolve().parent)
    try:
        yield
    finally:
        _AUDIT_ACTIVE = False


def pytest_sessionfinish(session, exitstatus):
    global _AUDIT_ACTIVE
    _AUDIT_ACTIVE = False


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_line("OFFLINE_AUDIT: collection and execution guarded; real network/process events denied")
    terminalreporter.write_line("OFFLINE_AUDIT_BLOCKS: " + repr(_AUDIT_BLOCKS))


@pytest.fixture(autouse=True)
def block_live_processes(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("LIVE_PROCESS_FORBIDDEN: tests must monkeypatch process/model calls")
    monkeypatch.setattr(subprocess, "Popen", forbidden)


@pytest.fixture(autouse=True)
def isolate_render_outputs(tmp_path, monkeypatch):
    import forge
    import roundtable
    def no_roundtable_wire(*args, **kwargs):
        raise OSError("offline: roundtable transport must be replaced")
    monkeypatch.setattr(roundtable, "request_json", no_roundtable_wire)
    monkeypatch.setattr(roundtable, "_cache", None)
    monkeypatch.setattr(forge, "LIVE_ROOT", tmp_path / "reports")
    monkeypatch.setattr(forge, "TALK_ROOT", tmp_path / "talk")
    monkeypatch.setattr(forge, "TASKS", tmp_path / "tasks")
    monkeypatch.setattr(forge, "BOTS", tmp_path / "bots")
    monkeypatch.setattr(forge, "CEO_LOG", tmp_path / "ceo_log.jsonl")


# W7 shared fixtures. Existing W1-W6 fixtures and audit barriers remain intact.
from datetime import datetime
from types import SimpleNamespace as NS
import json


@pytest.fixture
def fixed_now(monkeypatch):
    import cronlite
    import forge
    value = datetime(2026, 10, 15, 8, 32, tzinfo=cronlite.get_zone("Asia/Taipei"))
    monkeypatch.setattr(forge, "now", lambda: value)
    monkeypatch.setattr(forge, "today", lambda: value.date().isoformat())
    return value


@pytest.fixture
def temp_bot(tmp_path, monkeypatch, fixed_now):
    import forge
    forge.cmd_create(NS(id="w7bot", name="Test bot", role="Inspect", engine="codex", model=None))
    return forge.BOTS / "w7bot"


@pytest.fixture
def fake_engine():
    class Engine:
        text = "fixed offline response"
        def __init__(self):
            self.calls = []
        def __call__(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return self.text
    return Engine()


@pytest.fixture
def fake_fusion(tmp_path, monkeypatch):
    calls = []
    def submit(body):
        calls.append(body)
        return {"job_id": "job_20261015_123456", "result_path": str(tmp_path / "result.md")}
    monkeypatch.setattr(fusion_client, "BASE", "http://127.0.0.1:1")
    monkeypatch.setenv("FAKE_BASE", fusion_client.BASE)
    monkeypatch.setattr(fusion_client, "health", lambda: {"ok": True})
    monkeypatch.setattr(fusion_client, "validate", lambda body: {"ok": True})
    monkeypatch.setattr(fusion_client, "submit", submit)
    return NS(submit=submit, calls=calls)


@pytest.fixture
def temporary_routine(tmp_path):
    bots = tmp_path / "bots"
    path = bots / "writer/routines/w7/automation.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(json.dumps(dict(id="w7", enabled=True, runs=[], last_slot=None,
                                    schedule="32 8 * * *", prompt="offline")).encode("utf-8"))
    return bots, path


@pytest.fixture
def w7_dialogue(tmp_path, monkeypatch):
    import forge
    sys.path.insert(0, str(forge.TALK.parent))
    import talk
    root = tmp_path / "talk"
    monkeypatch.setattr(talk, "ROOT", root)
    monkeypatch.setattr(talk, "STOP_ALL", root / "_STOP_ALL")
    args = NS(thread="w7", topic="Offline guard", side_a="writer", side_b="auditor",
              engine="codex", engine_a=None, engine_b=None, model="gpt-6-astra",
              model_a=None, model_b=None, role_a="Writer", role_b="Reviewer",
              label_a="Writer", label_b="Auditor", read_dir=[], closer=["auditor"],
              max_turns=8, ttl=60)
    assert talk.cmd_open(args) == 0
    return talk, root / "w7"

@pytest.fixture
def rejected_endpoint():
    # Reserved invalid DNS name, used only to verify rejection before transport.
    return "http://example.invalid:1"


# WU8a-fix: the PM hostile test file is copied verbatim and its assertions are not edited. One parameter
# (request of 4001 characters must be refused) contradicts CEO decision section 9 item 5 (limit raised
# to 8000, same as the page). It is marked strict xfail so the suite stays honest and CEO can rule on it.
def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.nodeid.endswith("test_pm_hostile_run_start_rejected_and_nothing_created[payload1-too long]"):
            item.add_marker(pytest.mark.xfail(
                strict=True, reason="PM asserts 4001 chars refused; decision section 9 item 5 sets the limit to 8000"))
