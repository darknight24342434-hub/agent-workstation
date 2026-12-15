"""WU8b dev_server: runs、run、run-start、run-control 在白名單；BOTFORGE_DEV_RUNS_FIXTURE 的假資料行為與 calls.jsonl 記錄。"""
from __future__ import annotations

import json
import threading

import pytest

import dev_server
import devtree
import toolpath
from test_dev_server import TOKEN, call, post, server  # noqa: F401  (server is a fixture)

RID = "run_20261015_100000_aaaaaa"


@pytest.fixture
def fixture_server(tmp_path):
    root = devtree.build(tmp_path / "tree")
    folder = tmp_path / "runs_fixture"
    folder.mkdir()
    devtree.putj(folder / "runs.json", {"runs": [{"run_id": RID, "kind": "chief", "status": "running"}]})
    devtree.putj(folder / (RID + ".json"), {"run": {"run_id": RID, "kind": "chief", "steps": []}})
    devtree.putj(folder / "run_plain01.json", {"run_id": "run_plain01", "kind": "team", "steps": []})
    ctx = dev_server.Context(dev_server.make_subprocess_runner(root, toolpath.resolve("python")), token=TOKEN,
                             runs_fixture=folder)
    srv = dev_server.make_server(ctx, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], root, folder
    srv.shutdown()
    srv.server_close()


def test_the_four_run_verbs_are_whitelisted_and_only_two_are_reads():
    for verb in ("runs", "run", "run-start", "run-control"):
        assert verb in dev_server.VERBS
    assert {"runs", "run"} <= set(dev_server.READ_VERBS)
    assert not {"run-start", "run-control"} & set(dev_server.READ_VERBS)
    assert len(dev_server.VERBS) == 16 and len(set(dev_server.VERBS)) == 16


def test_fixture_runs_and_run_are_served_from_the_folder(fixture_server):
    port, root, folder = fixture_server
    status, body, _ = post(port, "runs", {})
    assert status == 200 and json.loads(body) == {"ok": True, "runs": [{"run_id": RID, "kind": "chief", "status": "running"}]}
    status, body, _ = post(port, "run", {"run_id": RID})
    assert status == 200 and json.loads(body)["run"]["run_id"] == RID  # a {"run": {...}} file
    status, body, _ = post(port, "run", {"run_id": "plain01"})
    assert status == 200 and json.loads(body)["run"]["run_id"] == "run_plain01"  # a bare view file, id without the prefix
    assert not (folder / "calls.jsonl").exists()  # reads record nothing
    assert not (root / "runs").exists()  # forge was never asked, so no real runs folder appeared


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "x" * 65, 7, None])
def test_fixture_run_rejects_bad_ids_and_unknown_run_is_404(fixture_server, bad):
    port, _, _ = fixture_server
    status, body, _ = post(port, "run", {"run_id": bad})
    assert status == 400 and json.loads(body)["code"] == "BAD_ID"
    status, body, _ = post(port, "run", {"run_id": "run_nope_0001"})
    assert status == 404 and json.loads(body)["code"] == "NOT_FOUND"


def test_fixture_run_start_needs_confirm_then_fakes_success_and_logs_the_call(fixture_server):
    port, root, folder = fixture_server
    status, body, _ = post(port, "run-start", {"kind": "chief", "request": "沒確認"})
    assert status == 409 and json.loads(body)["code"] == "CONFIRM_REQUIRED"
    assert not (folder / "calls.jsonl").exists()  # a refused call is not recorded
    first = {"kind": "chief", "request": "做一支短片 <b>x</b>\n第二行", "require": ["team:video"], "confirm": "RUN"}
    status, body, _ = post(port, "run-start", first)
    reply = json.loads(body)
    assert status == 200 and reply["ok"] is True and reply["run_id"] == "run_fixture_1" and reply["max_tasks"] == 15
    second = {"kind": "team", "team": "video", "request": "再一個", "confirm": "RUN"}
    status, body, _ = post(port, "run-start", second)
    assert json.loads(body)["run_id"] == "run_fixture_2"
    status, body, _ = post(port, "run-control", {"run_id": RID, "action": "add", "to": "bot:writer", "brief": "補"})
    assert status == 200 and json.loads(body)["run_id"] == RID
    raw = (folder / "calls.jsonl").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"\n")
    lines = [json.loads(x) for x in raw.decode("utf-8").splitlines()]
    assert [(x["verb"], x["body"]) for x in lines] == [
        ("run-start", first), ("run-start", second),
        ("run-control", {"run_id": RID, "action": "add", "to": "bot:writer", "brief": "補"})]
    assert all(x["at"] for x in lines)
    assert not (root / "runs").exists() and not list((root / "tasks").glob("run_*"))  # nothing real was started


def test_fixture_mode_keeps_token_content_type_and_body_rules(fixture_server):
    port, _, _ = fixture_server
    for verb in ("runs", "run", "run-start", "run-control"):
        status, body, _ = post(port, verb, {}, token="wrong")
        assert status == 403 and json.loads(body)["error"] == "agent loop token required"
        status, _, _ = post(port, verb, {}, ctype="text/plain")
        assert status == 415
    status, _, _ = post(port, "run-control", [1, 2])
    assert status == 400


def test_without_a_fixture_the_run_verbs_go_to_forge(server):
    port, root = server
    status, body, _ = post(port, "runs", {})
    reply = json.loads(body)
    assert status == 200 and reply["ok"] is True and reply["runs"] == []
    status, body, _ = post(port, "run-start", {"kind": "chief", "request": "x"})
    assert status == 409 and json.loads(body)["code"] == "CONFIRM_REQUIRED"  # forge itself refuses without confirm=RUN
    assert not list(root.glob("**/calls.jsonl"))


def test_teams_fixture_now_carries_the_chief_key(tmp_path):
    path = devtree.teams_fixture(tmp_path / "t.json", chief="chief")
    assert dev_server.load_teams_fixture(str(path))["chief"] == "chief"
    path = devtree.teams_fixture(tmp_path / "t2.json")
    assert "chief" not in dev_server.load_teams_fixture(str(path))


def test_main_refuses_a_runs_fixture_that_is_not_a_folder(tmp_path):
    env = {"BOTFORGE_DEV_ROOT": str(tmp_path / "root"), "BOTFORGE_DEV_RUNS_FIXTURE": str(tmp_path / "missing_dir")}
    assert dev_server.main(["--port", "0"], environ=env) == 2
