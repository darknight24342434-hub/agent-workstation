"""RT keeps existing bridge verbs and development requests local."""
import json

import dev_server
import toolpath
import wo3_support as W


def post(ctx, verb, body):
    status, _, raw = dev_server.handle(ctx, "POST", "/bots/api/" + verb,
        {"content-type": "application/json", "x-agent-loop-token": "t"}, json.dumps(body).encode("utf-8"))
    return status, json.loads(raw)


def test_dev_chief_log_lineups_from_local_fixture_only(tmp_path):
    tree = W.build(tmp_path / "tree")
    (tree / "lineups.json").write_bytes(json.dumps(dict(lineups=[dict(name="離線陣容", seats={})])).encode("utf-8"))
    ctx = dev_server.Context(dev_server.make_subprocess_runner(tree, toolpath.resolve("python")), token="t")
    status, out = post(ctx, "chief-log", {})
    assert status == 200 and out["lineups"][0]["name"] == "離線陣容" and out["lineups_reason"] is None
    assert all(k in out["runs"][0] for k in ("roundtable", "ceo_options", "team_models", "mode"))
    (tree / "lineups.json").unlink()
    status, out = post(ctx, "chief-log", {})
    assert status == 200 and out["lineups"] == [] and "停用外部讀取" in out["lineups_reason"]


def test_dev_chief_say_passes_mode_lineup_and_stays_offline(tmp_path):
    tree = W.build(tmp_path / "tree")
    ctx = dev_server.Context(dev_server.make_subprocess_runner(tree, toolpath.resolve("python")), token="t")
    status, out = post(ctx, "chief-say", dict(text="新任務", mode="roundtable", lineup="省錢", retry_request="rt-api"))
    assert status == 200 and out["mode"] == "turn"
    rows = (tree / "runs/_chief/conversation.jsonl").read_text(encoding="utf-8").splitlines()
    message = json.loads(rows[-1])
    assert message["mode"] == "roundtable" and message["lineup"] == "省錢"
    status, replay = post(ctx, "chief-say", dict(text="新任務", mode="roundtable", lineup="省錢", retry_request="rt-api"))
    assert status == 200 and replay["replayed"] and replay["msg_id"] == out["msg_id"]
