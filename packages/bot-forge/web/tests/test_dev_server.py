"""dev_server 離線測試：真的啟動伺服器（只綁 127.0.0.1）指向臨時資料樹，用標準函式庫 HTTP 用戶端打。"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import dev_server
import devtree
import toolpath

WEB = Path(__file__).resolve().parents[1]
PROJECT = WEB.parent
TOKEN = "test-token-abc"


@pytest.fixture
def server(tmp_path):
    root = devtree.build(tmp_path / "tree")
    ctx = dev_server.Context(dev_server.make_subprocess_runner(root, toolpath.resolve("python")), token=TOKEN)
    srv = dev_server.make_server(ctx, 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv.server_address[1], root
    srv.shutdown()
    srv.server_close()


def call(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.read(), dict(r.getheaders())
    finally:
        conn.close()


def post(port, verb, payload, token=TOKEN, ctype="application/json"):
    h = {}
    if token is not None:
        h["X-Agent-Loop-Token"] = token
    if ctype:
        h["Content-Type"] = ctype
    raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return call(port, "POST", "/bots/api/" + verb, raw, h)


def test_get_bots_serves_index_and_session_gives_fake_token(server):
    port, _ = server
    status, body, headers = call(port, "GET", "/bots")
    assert status == 200 and body == (WEB / "index.html").read_bytes()
    assert headers["Content-Type"].startswith("text/html")
    status, body, _ = call(port, "GET", "/agent/api/session")
    assert status == 200 and json.loads(body) == {"token": TOKEN}


def test_missing_or_wrong_token_is_403_with_exact_error(server):
    port, _ = server
    for tok in (None, "wrong"):
        status, body, _ = post(port, "bots", {}, token=tok)
        assert status == 403 and json.loads(body)["error"] == "agent loop token required"


def test_wrong_content_type_is_415(server):
    port, _ = server
    for ctype in ("text/plain", None, "application/x-www-form-urlencoded"):
        status, _, _ = post(port, "bots", {}, ctype=ctype)
        assert status == 415, ctype


def test_verb_outside_whitelist_is_400(server):
    port, _ = server
    for verb in ("delete", "forget", "update", "state", "migrate", "..%2Fbots", "bots%00", "Bots", ""):
        status, body, _ = post(port, verb, {})
        assert status == 400, verb
        assert json.loads(body)["ok"] is False


def test_success_is_200_and_output_passes_through_untouched(server):
    port, _ = server
    status, body, _ = post(port, "bots", {})
    assert status == 200
    data = json.loads(body)
    assert data["ok"] is True
    by_id = {b["id"]: b for b in data["bots"]}
    assert set(by_id) == {"scout", "writer", "editor"}
    # 敵意字串與中文原樣回傳，未被轉義或改動
    assert by_id["scout"]["name"] == "偵察<b>員</b>"
    assert "<script>alert(1)</script>" in body.decode("utf-8")


def test_hostile_task_text_and_artifacts_round_trip_verbatim(server):
    port, _ = server
    status, body, _ = post(port, "task", {"id": devtree.TID})
    assert status == 200
    task = json.loads(body)["task"]
    assert task["prompt"].startswith(devtree.HOSTILE)
    assert "😀" in task["result_text"] and "<img src=x onerror=alert(2)>" in task["result_text"]
    assert task["state"] == "qc_pass"
    assert task["artifacts"] and task["artifacts"][0]["verified"] is True


def test_bad_id_is_400(server):
    port, _ = server
    status, body, _ = post(port, "bot", {"id": "../../etc"})
    assert status == 400 and json.loads(body)["code"] == "BAD_ID"
    status, body, _ = post(port, "task", {"id": "BAD ID"})
    assert status == 400 and json.loads(body)["code"] == "BAD_ID"


def test_not_found_is_404(server):
    port, _ = server
    status, body, _ = post(port, "bot", {"id": "nobody"})
    assert status == 404 and json.loads(body)["code"] == "NOT_FOUND"
    status, _, _ = call(port, "GET", "/nope")
    assert status == 404


def test_non_object_body_is_400_without_running_forge(server):
    port, _ = server
    status, body, _ = post(port, "bots", b"[1,2]")
    assert status == 400 and json.loads(body)["code"] == "BAD_ARG"
    status, _, _ = post(port, "bots", b"not json")
    assert status == 400


def test_error_codes_map_to_expected_statuses():
    f = dev_server.status_for
    assert f({"code": "BAD_ARG"}) == 400 and f({"code": "BAD_ID"}) == 400
    assert f({"code": "NOT_FOUND"}) == 404
    assert f({"code": "EXISTS"}) == 409 and f({"code": "CONFIRM_REQUIRED"}) == 409
    assert f({"code": "SOMETHING_ELSE"}) == 422 and f({}) == 422


def test_create_then_memory_roundtrip_only_touches_temp_tree(server):
    port, root = server
    real_bots = PROJECT / "bots"
    before = sorted(p.name for p in real_bots.iterdir()) if real_bots.exists() else []
    status, body, _ = post(port, "create", {"id": "newbie", "name": "新手", "role": "測試", "engine": "claude", "model": "haiku"})
    assert status == 200 and json.loads(body)["ok"] is True
    assert (root / "bots" / "newbie" / "profile.json").exists()
    status, body, _ = post(port, "create", {"id": "newbie", "name": "新手", "role": "測試", "engine": "claude", "model": "haiku"})
    assert status == 409 and json.loads(body)["code"] == "EXISTS"
    line = "<b>行</b> 😀"
    status, body, _ = post(port, "memory-add", {"bot": "newbie", "tier": "profile", "line": line})
    listed = [x for x in json.loads(body)["lines"] if x.endswith(line)]
    assert status == 200 and len(listed) == 1, "後端會自動加日期前綴，敵意字串本身不得被改動"
    status, body, _ = post(port, "memory-forget", {"bot": "newbie", "tier": "profile", "line": listed[0]})
    assert status == 200 and listed[0] not in json.loads(body)["lines"]
    after = sorted(p.name for p in real_bots.iterdir()) if real_bots.exists() else []
    assert before == after, "真實 bots 不得被動到"


def test_routine_enable_without_confirm_is_refused(server):
    port, _ = server
    status, body, _ = post(port, "routine-set", {"bot": "scout", "routine": "daily", "enabled": True})
    assert status == 409 and json.loads(body)["code"] == "CONFIRM_REQUIRED"


def test_assign_never_reaches_8791_by_default(server):
    port, root = server
    status, body, _ = post(port, "assign", {"bot": "scout", "task": "測試"})
    data = json.loads(body)
    assert status == 409 and data["code"] == "REJECTED_BEFORE_SUBMIT" and data["ok"] is False
    assert not any(p.name.startswith("task_") and "測試" in (p / "task.md").read_text(encoding="utf-8")
                   for p in (root / "tasks").iterdir() if (p / "task.md").exists())


def test_runner_uses_argument_list_without_shell(monkeypatch, tmp_path):
    seen = {}

    class FakeProc:
        returncode = 0

        def communicate(self, body=None, timeout=None):
            seen["body"] = body
            return b"{}", b""

    def fake_popen(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    run = dev_server.make_subprocess_runner(tmp_path, "python-x")
    code, out = run("bots", b"{\"a\":1}")
    assert isinstance(seen["argv"], list) and seen["argv"][-2:] == ["bots", "--stdin"]
    assert seen["kw"]["shell"] is False and seen["kw"]["stderr"] == subprocess.DEVNULL
    assert seen["body"] == b"{\"a\":1}" and (code, out) == (0, b"{}")


def test_refuses_to_start_without_dev_root_and_with_real_tree(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOTFORGE_")}
    py = str(toolpath.resolve("python"))
    p = subprocess.run([py, "-I", str(WEB / "dev_server.py"), "--port", "0"], env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60, cwd=str(tmp_path))
    assert p.returncode == 2 and b"BOTFORGE_DEV_ROOT" in p.stderr
    for bad in (str(PROJECT), str(PROJECT.parent)):
        env2 = dict(env, BOTFORGE_DEV_ROOT=bad)
        p = subprocess.run([py, "-I", str(WEB / "dev_server.py"), "--port", "0"], env=env2, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=60, cwd=str(tmp_path))
        assert p.returncode == 2, bad


def test_binds_loopback_only(server):
    port, _ = server
    assert dev_server.HOST == "127.0.0.1"
    import socket
    s = socket.socket()
    try:
        s.settimeout(3)
        s.connect(("127.0.0.1", port))
    finally:
        s.close()
    src = (WEB / "dev_server.py").read_text(encoding="utf-8")
    assert "0.0.0.0" not in src and "\"\"" not in src.split("def make_server")[1].split("def main")[0]


def test_check_root_creates_dirs_only_under_given_root(tmp_path):
    root = dev_server.check_root(str(tmp_path / "x"))
    assert (root / "bots").is_dir() and (root / "tasks").is_dir()
    with pytest.raises(dev_server.DevConfigError):
        dev_server.check_root("")
    with pytest.raises(dev_server.DevConfigError):
        dev_server.check_root(str(PROJECT))

def test_http_body_is_byte_identical_to_forge_stdout(server):
    port, root = server
    runner = dev_server.make_subprocess_runner(root, toolpath.resolve("python"))
    for verb, payload in (("task", {"id": devtree.TID}), ("bot", {"id": "scout"}), ("bots", {}),
                          ("pair", {"name": "pair_20261015_120000_a_vs_b"}), ("bot", {"id": "nobody"})):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        code, direct = runner(verb, raw)
        status, body, _ = post(port, verb, raw)
        assert body == direct, verb
        assert status == (200 if code == 0 else dev_server.status_for(json.loads(direct)))


def test_handle_returns_runner_stdout_bytes_unchanged_even_with_odd_spacing():
    body_text = json.dumps({"ok": True, "x": devtree.HOSTILE, "z": "中文😀"}, ensure_ascii=False, indent=3)
    odd = (body_text + "   ").encode("utf-8")
    headers = {"x-agent-loop-token": TOKEN, "content-type": "application/json"}
    ctx = dev_server.Context(lambda verb, body: (0, odd), token=TOKEN)
    status, ctype, out = dev_server.handle(ctx, "POST", "/bots/api/bots", headers, b"{}")
    assert status == 200 and out == odd
    bad = odd.replace(b"true", b"false")
    ctx2 = dev_server.Context(lambda verb, body: (2, bad), token=TOKEN)
    status, ctype, out = dev_server.handle(ctx2, "POST", "/bots/api/bots", headers, b"{}")
    assert out == bad
