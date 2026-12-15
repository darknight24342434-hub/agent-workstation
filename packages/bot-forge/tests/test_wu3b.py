"""WU3b offline tests: bots returns teams, credential masking, web audit operator, rejection snapshot."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import fusion_client as client
from test_forge_json_write import (  # noqa: F401  (env is a shared fixture)
    assign, audit_rows, bad, env, ok, real_validate, run_cli)

TEAM_KEYS = {"id", "name", "pm", "members", "optional", "scope", "icon", "color", "leader_title"}


def put_teams(text):
    path = forge.BOTS.parent / "teams.json"
    raw = text if isinstance(text, bytes) else text.encode("utf-8")
    path.write_bytes(raw)
    assert path.read_bytes() == raw  # read back right after writing
    return path


def bots_reply():
    code, value, raw = run_cli(["bots"])
    assert code == 0 and value["ok"] is True, value
    return value


def test_bots_returns_teams_with_only_the_allowed_keys(env):
    put_teams(json.dumps(dict(
        version=1, source="x", note="y", updated="z", shared_qa=["auditor", "scout"],
        teams=[dict(id="video", name="影音剪輯隊", pm="editor", members=["footage", "music"],
                    optional=["voice"], scope="剪輯", extra="drop-me", version=9)]), ensure_ascii=False))
    v = bots_reply()
    assert v["teams"] == {"shared_qa": ["auditor", "scout"], "teams": [dict(
        id="video", name="影音剪輯隊", pm="editor", members=["footage", "music"], optional=["voice"], scope="剪輯",
        icon=None, color=None, leader_title=None)]}
    assert set(v["teams"]["teams"][0]) == TEAM_KEYS and set(v["teams"]) == {"shared_qa", "teams"}
    assert {b["id"] for b in v["bots"]} == {"tester", "gem", "other"}


def test_bots_teams_drops_bad_ids_and_cuts_long_text(env):
    bad_ids = ["../x", "A", "a b", "", "a" * 33, 5, None, ["x"], "-x", "x\x00y"]
    put_teams(json.dumps(dict(
        shared_qa=["good"] + bad_ids,
        teams=[dict(id="ok1", name="N" * 100, pm="Bad PM", members=["m1"] + bad_ids, optional=["o1"] + bad_ids,
                    scope="S" * 500),
               dict(id="Bad Id", name="x", pm="p", members=[], optional=[], scope=""),
               "not-a-dict", 7,
               dict(id="ctl", name="a\x07b c", pm="p", members="notalist", optional=None,
                    scope="s\x1b[31mt")])))
    t = bots_reply()["teams"]
    assert t["shared_qa"] == ["good"]
    assert [x["id"] for x in t["teams"]] == ["ok1", "ctl"]
    first, ctl = t["teams"]
    assert first["name"] == "N" * 40 and first["scope"] == "S" * 200
    assert first["pm"] == "" and first["members"] == ["m1"] and first["optional"] == ["o1"]
    assert ctl["name"] == "abc" and ctl["scope"] == "s[31mt" and ctl["members"] == [] and ctl["optional"] == []


def test_bots_teams_counts_are_capped(env):
    ids = ["b%d" % i for i in range(40)]
    put_teams(json.dumps(dict(shared_qa=ids, teams=[
        dict(id="t%d" % i, name="n", pm="p", members=ids, optional=ids, scope="s") for i in range(45)])))
    t = bots_reply()["teams"]
    assert len(t["teams"]) == 30 and len(t["shared_qa"]) == 20
    assert all(len(x["members"]) == 20 and len(x["optional"]) == 20 for x in t["teams"])


def test_bots_teams_hostile_name_comes_back_as_plain_string(env):
    name = "<img src=x onerror=alert(3)>&lt;隊"
    put_teams(json.dumps(dict(shared_qa=[], teams=[dict(
        id="h", name=name, pm="p", members=[], optional=[], scope="<script>alert(4)</script>")]),
        ensure_ascii=False))
    t = bots_reply()["teams"]["teams"][0]
    assert t["name"] == name and t["scope"] == "<script>alert(4)</script>"


@pytest.mark.parametrize("content", [None, b"{not json", b"[1, 2]", b'"str"', b"{}", b'{"teams": "x"}', b"\xff\xfe\x00"])
def test_bots_without_usable_teams_file_has_no_teams_field(env, content):
    path = forge.BOTS.parent / "teams.json"
    if content is not None:
        path.write_bytes(content)
    v = bots_reply()
    assert "teams" not in v and v["ok"] is True
    assert {b["id"] for b in v["bots"]} == {"tester", "gem", "other"}


def test_bots_teams_text_has_credential_values_masked(env):
    put_teams(json.dumps(dict(shared_qa=[], teams=[dict(
        id="c", name="team token=AAA", pm="p", members=[], optional=[],
        scope='scope {"api_key":"CCC"} and Authorization: Bearer EEE')])))
    t = bots_reply()["teams"]["teams"][0]
    for decoy in ("AAA", "CCC", "EEE"):
        assert decoy not in t["name"] and decoy not in t["scope"]
    assert "<masked>" in t["name"] and "<masked>" in t["scope"]


def test_bots_does_not_follow_a_teams_link(env, tmp_path):
    outside = tmp_path.parent / "wu3b_outside_teams.json"
    outside.write_bytes(json.dumps(dict(teams=[dict(
        id="leak", name="n", pm="p", members=[], optional=[], scope="")])).encode())
    link = forge.BOTS.parent / "teams.json"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("no symlink privilege")
    assert "teams" not in bots_reply()


def test_other_verbs_do_not_gain_a_teams_field(env):
    put_teams(json.dumps(dict(teams=[dict(id="a", name="n", pm="p", members=[], optional=[], scope="")])))
    code, value, _ = run_cli(["bot", "--stdin"], dict(id="tester"))
    assert code == 0 and value["ok"] is True and "teams" not in value
    code, value, _ = run_cli(["tasks"])
    assert code == 0 and value["ok"] is True and "teams" not in value


# ------------------------------------------------------------ masking
DECOYS = {"token=AAA": "AAA", "password: BBB": "BBB", '{"api_key":"CCC"}': "CCC",
          "{'secret':'DDD'}": "DDD", "Authorization: Bearer EEE": "EEE"}


def test_mask_credentials_unit_shapes():
    for text, value in list(DECOYS.items()) + [
            ('{ "Cookie" : "FFF" }', "FFF"), ("x-api-key = GGG", "GGG"), ("api-key:HHH", "HHH"),
            ('"passwd": "I I"', "I I"), ("apikey=JJJ", "JJJ"), ("see Bearer KKK.lll-m done", "KKK.lll-m"),
            ("TOKEN_VALUE=MMM", "MMM"), ("'authorization' : 'NNN'", "NNN")]:
        out = client.mask_credentials("pre " + text + " post")
        assert value not in out and "<masked>" in out and out.startswith("pre ") and out.endswith(" post"), (text, out)
    assert client.mask_credentials("nothing secret-like here") == "nothing secret-like here"
    assert client.mask_credentials("s\x6b-ABCDEFGH12345678") == "<masked>"


def test_decoys_never_appear_in_detail_exception_stdout_or_assign_reply(env, monkeypatch):
    root, calls = env
    body = {"violations": [{"rule": "r%d" % i, "message": "note " + s + " tail"} for i, s in enumerate(DECOYS)]}
    real_validate(monkeypatch, 422, body)
    # 1) the client itself: detail and exception text
    with pytest.raises(client.FusionError) as info:
        client.validate({})
    exc = info.value
    seen = json.dumps(exc.detail, ensure_ascii=False) + str(exc) + repr(exc)
    # 2) json assign reply (stdout) and the audit row / task folder it leaves behind
    code, value, raw = run_cli(["assign", "--stdin"], assign("decoy masking"))
    assert code == 2 and value["code"] == "REJECTED_BY_8791"
    disk = forge.CEO_LOG.read_text(encoding="utf-8") + "".join(
        p.read_text(encoding="utf-8", errors="replace") for p in forge.TASKS.rglob("*") if p.is_file())
    for decoy in DECOYS.values():
        assert decoy not in seen, decoy
        assert decoy not in raw.decode("utf-8"), decoy
        assert decoy not in value["message"] and decoy not in json.dumps(value["violations"]), decoy
        assert decoy not in disk, decoy
    assert len(value["violations"]) == 5
    assert all("<masked>" in v["message"] and v["message"].endswith(" tail") for v in value["violations"])


# ------------------------------------------------------------ audit operator
def test_web_audit_records_web_operator_cli_keeps_old_identity(env, monkeypatch):
    monkeypatch.delenv("FORGE_CEO", raising=False)
    v = ok("memory-add", dict(bot="tester", tier="log", line="web side note"))
    row = [r for r in audit_rows() if r.get("audit_id") == v["audit_id"]][0]
    assert row["source"] == "web" and row["by"] == "web" and row["approved_by"] == "web-user"
    forge.log_ceo("cli-action", bot="tester")  # command line path: no source
    cli = audit_rows()[-1]
    assert cli["action"] == "cli-action" and "source" not in cli
    assert cli["by"] == "ceo" and cli["approved_by"] == "pm"
    monkeypatch.setenv("FORGE_CEO", "boss")
    forge.log_ceo("cli-action-2")
    assert audit_rows()[-1]["by"] == "boss" and audit_rows()[-1]["approved_by"] == "pm"
    forge.log_ceo("other-source", source="orca")
    assert audit_rows()[-1]["by"] == "boss" and audit_rows()[-1]["approved_by"] == "pm"
    v = ok("memory-add", dict(bot="tester", tier="log", line="web side note 2"))
    row = [r for r in audit_rows() if r.get("audit_id") == v["audit_id"]][0]
    assert row["by"] == "web" and row["approved_by"] == "web-user"


# ------------------------------------------------------------ rejection snapshot
def tree_sha(*roots):
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for r in roots for p in sorted(r.rglob("*")) if p.is_file()}


def test_rejected_assign_whole_tree_snapshot(env, monkeypatch):
    root, calls = env
    first = ok("assign", assign("an earlier accepted task"))  # an existing task folder with several files
    ok("memory-add", dict(bot="other", tier="log", line="pre-existing memory"))
    assert (forge.TASKS / first["task_id"]).is_dir()
    before = tree_sha(forge.BOTS, forge.TASKS)
    log_before = forge.CEO_LOG.read_bytes()
    n_submits = sum(1 for c in calls if c[0] == "submit")
    real_validate(monkeypatch, 422, {"violations": [{"rule": "a", "message": "token=ZZZ"}]})
    e = bad("assign", assign("this one is refused"), "REJECTED_BY_8791")
    after = tree_sha(forge.BOTS, forge.TASKS)
    # every file that existed before is byte-identical (all bots and all earlier task folders)
    assert {k: v for k, v in after.items() if k in before} == before
    # the only new files belong to the refused task own folder (its failed record)
    new = set(after) - set(before)
    # exact whitelist: the refused task own record folder, nothing else anywhere in bots or tasks
    rel = {Path(k).relative_to(forge.TASKS.parent).as_posix() for k in new}
    assert rel == {"tasks/%s/%s" % (e["task_id"], n) for n in ("task.md", "job_ref.json", "protected_before.json")}, rel
    assert json.loads((forge.TASKS / e["task_id"] / "job_ref.json").read_text(encoding="utf-8"))["state"] == "failed"
    # the audit file only grew by exactly one line, the old bytes untouched
    log_after = forge.CEO_LOG.read_bytes()
    assert log_after.startswith(log_before) and log_after[len(log_before):].count(b"\n") == 1
    assert sum(1 for c in calls if c[0] == "submit") == n_submits
