import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import stateops
import statestore


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(forge, "BOTS", tmp_path / "bots")
    monkeypatch.setattr(forge, "CEO_LOG", tmp_path / "ceo_log.jsonl")
    monkeypatch.setattr(forge, "TASKS", tmp_path / "tasks")
    def forbidden(*args, **kwargs):
        pytest.fail("A state operation must never call a process/model")
    monkeypatch.setattr(forge, "engine_once", forbidden)
    monkeypatch.setattr(forge.subprocess, "run", forbidden)
    monkeypatch.setattr(forge.subprocess, "Popen", forbidden)
    forge.cmd_create(SimpleNamespace(id="writer", name="Writer", role="Write", engine="codex", model=None))
    return tmp_path


def call(target, action, **params):
    if target == "memory":
        params.setdefault("tier", "log")
        params.setdefault("scope", "agent")
    return forge.operation("writer", target, action, params,
                           lambda tx: stateops.state(forge, tx, "writer", target, action, params))[0]


def botfile(path):
    return forge.BOTS / "writer" / path


def readjson(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_update_partial_allowlist_and_audit(env):
    before = forge.load_bot("writer")
    forge.cmd_update(SimpleNamespace(id="writer", name="Renamed", box="local-box"))
    after = forge.load_bot("writer")
    assert after["name"] == "Renamed" and after["role"] == before["role"]
    assert after["updated_at"] != before["updated_at"]
    rec = statestore.records(forge.CEO_LOG)[-1]
    assert rec["changed"] == {"name": ["Writer", "Renamed"]}
    assert rec["action"] == "update" and rec["approved_by"] == "pm" and rec["tool"] == "forge.py"
    saved = botfile("profile.json").read_bytes()
    with pytest.raises(statestore.StateError, match="BAD_MODEL"):
        forge.cmd_update(SimpleNamespace(id="writer", model="not-approved"))
    with pytest.raises(statestore.StateError, match="BAD_MODEL"):
        forge.cmd_update(SimpleNamespace(id="writer", engine="claude"))
    assert botfile("profile.json").read_bytes() == saved
    forge.cmd_update(SimpleNamespace(id="writer", engine="claude", model="haiku"))
    assert forge.load_bot("writer")["model"] == "haiku"


def test_memory_write_dedup_forget_exact_preserves_other_bytes(env):
    path = botfile("memory/log.md")
    path.write_bytes(b"# header\r\n- (2020-01-01) keep\r\n- (2020-01-01) exact\r\nlast")
    assert call("memory", "write", fact="exact") == "DUP"
    assert call("memory", "forget", fact="exa") == "NOT_FOUND"
    assert call("memory", "forget", fact="exact") == "OK"
    assert path.read_bytes() == b"# header\r\n- (2020-01-01) keep\r\nlast"
    assert call("memory", "write", fact="new fact") == "OK"
    before = path.read_bytes()
    assert call("memory", "write", fact="new fact") == "DUP_OP"
    assert path.read_bytes() == before


def test_memory_capacity_note_validation_user_boundary(env):
    path = botfile("memory/profile.md")
    path.write_text("".join("- (2020-01-01) f%d\n" % n for n in range(40)), encoding="utf-8")
    before = path.read_bytes()
    assert call("memory", "write", tier="profile", fact="overflow") == "PROFILE_FULL"
    assert call("memory", "write", tier="profile", fact="f0") == "DUP"
    assert path.read_bytes() == before
    with pytest.raises(statestore.StateError, match="BAD_UNTIL"):
        call("memory", "write", tier="note", fact="invalid", until="2026-02-30")
    assert call("memory", "write", tier="note", fact="temporary", until="2099-12-31") == "OK"
    assert "[until 2099-12-31] temporary" in botfile("memory/note.md").read_text(encoding="utf-8")
    assert call("memory", "forget", tier="note", fact="temporary") == "OK"
    shared = forge.BOTS / "_user_memory.md"
    own_before = botfile("memory/log.md").read_bytes()
    assert call("memory", "write", scope="user", fact="shared") == "OK"
    assert shared.read_text(encoding="utf-8") == "- (%s) shared\n" % forge.today()
    assert call("memory", "write", scope="user", fact="shared") == "DUP_OP"
    assert call("memory", "write", scope="user", fact="- (2000-01-01) shared") == "DUP"
    saved = shared.read_bytes()
    with pytest.raises(statestore.StateError, match="BAD_PARAM"):
        call("memory", "write", scope="user", project="other", fact="bad")
    with pytest.raises(statestore.StateError, match="BAD_UNTIL"):
        call("memory", "write", scope="user", tier="note", fact="bad")
    assert shared.read_bytes() == saved
    assert call("memory", "forget", scope="user", fact="share") == "NOT_FOUND"
    assert call("memory", "forget", scope="user", fact="shared") == "OK"
    assert shared.read_bytes() == b""
    assert botfile("memory/log.md").read_bytes() == own_before


def test_routine_lifecycle_defaults_and_backups(env):
    assert call("routine", "create", object_id="daily", name="Daily report", prompt="Inspect") == "OK"
    path = botfile("routines/daily/automation.json")
    data = readjson(path)
    assert data["enabled"] is False and data["paused"] is True and data["runs"] == []
    assert data["schedule"].split()[1:] == ["9-18", "*", "*", "1-5"]
    assert stateops.cron("? ? * * ?", 17) == "17 9-18 * * 1-5"
    assert stateops.cron("0 7 * * 0", 17) == "0 7 * * 0"

    assert call("routine", "update", object_id="daily", prompt="Inspect again", schedule="0 10 * * 1-5") == "OK"
    assert readjson(path)["prompt"] == "Inspect again"
    assert call("routine", "resume", object_id="daily") == "OK"
    assert readjson(path)["paused"] is False and readjson(path)["enabled"] is False
    assert call("routine", "pause", object_id="daily") == "OK"
    before = path.read_bytes()
    assert call("routine", "delete", object_id="daily") == "OK"
    assert not path.exists() and path.with_name("automation.json.bak").read_bytes() == before


@pytest.mark.parametrize("params,error", [
    (dict(schedule="61 * * * *"), "BAD_SCHEDULE"),
    (dict(schedule="* * * * *"), "ROUTINE_INTERVAL"),
    (dict(schedule="0 0 * *"), "BAD_SCHEDULE"),
    (dict(trigger="[]"), "BAD_TRIGGER"),
    (dict(trigger="{"), "BAD_TRIGGER"),
    (dict(trigger="{}", schedule="0 0 * * *"), "BAD_SCHEDULE"),
])
def test_routine_rejects_invalid_input_without_files(env, params, error):
    with pytest.raises(statestore.StateError, match=error):
        call("routine", "create", object_id="bad", name="Bad", prompt="Inspect", **params)
    assert not botfile("routines/bad/automation.json").exists()


def test_routine_cap_trigger_and_missing(env):
    for i in range(50):
        path = botfile("routines/r%d/automation.json" % i)
        path.parent.mkdir()
        path.write_text("{}", encoding="utf-8")
    with pytest.raises(statestore.StateError, match="ROUTINE_FULL"):
        call("routine", "create", object_id="extra", name="Extra", prompt="x")
    assert call("routine", "pause", object_id="missing") == "NOT_FOUND"
    assert call("routine", "update", object_id="r0", trigger=json.dumps({"type": "manual"})) == "OK"
    assert readjson(botfile("routines/r0/automation.json"))["trigger"] == {"type": "manual"}


def test_workflow_frontmatter_index_delete_and_invalid(env):
    with pytest.raises(statestore.StateError, match="BAD_DESCRIPTION"):
        call("workflow", "write", object_id="w", name="Workflow", description="No context", body="x")
    assert call("workflow", "write", object_id="w", name="Name:\nquoted", description="use this when testing", body="Run checks") == "OK"
    path = botfile("skills/w/SKILL.md")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\nname: ") and "\\nquoted" in text and text.endswith("Run checks\n")
    assert readjson(botfile("skills.json"))["skills"] == [{"name": "Name:\nquoted", "path": "skills/w/SKILL.md"}]
    before = path.read_bytes()
    assert call("workflow", "delete", object_id="w") == "OK"
    assert not path.exists() and path.with_name("SKILL.md.bak").read_bytes() == before
    assert readjson(botfile("skills.json"))["skills"] == []
    assert call("workflow", "delete", object_id="missing") == "NOT_FOUND"


def test_profile_positive_negative(env):
    assert call("profile", "set", name="Name", description="Description") == "OK"
    assert forge.load_bot("writer")["role"] == "Description"
    with pytest.raises(statestore.StateError, match="MISSING_PARAM"):
        call("profile", "set", name="")
    with pytest.raises(statestore.StateError, match="BAD_PARAM"):
        call("profile", "set", model="haiku")


def test_settings_positive_negative(env):
    assert call("settings", "set", hidden_from_sidebar="true", notify_on_updates="false") == "OK"
    assert forge.load_bot("writer")["settings"] == {"hidden_from_sidebar": True, "notify_on_updates": False}
    before = botfile("profile.json").read_bytes()
    with pytest.raises(statestore.StateError, match="BAD_BOOLEAN"):
        call("settings", "set", hidden_from_sidebar="maybe")
    assert botfile("profile.json").read_bytes() == before


def test_channel_disconnect_preserves_other_entries(env):
    path = botfile("channels.json")
    path.write_text(json.dumps({"channels": [{"platform": "one", "address": "label"}, {"platform": "two"}]}), encoding="utf-8")
    assert call("channel", "disconnect", platform="missing") == "NOT_FOUND"
    assert call("channel", "disconnect", platform="one") == "OK"
    assert readjson(path)["channels"] == [{"platform": "two"}]


def test_project_registration_memory_leave_and_scope(env):
    project = env / "project"
    project.mkdir()
    sentinel = project / "DECISIONS.md"
    sentinel.write_bytes(b"unchanged")
    with pytest.raises(statestore.StateError, match="PROJECT_NOT_REGISTERED"):
        call("memory", "write", scope="project", project="demo", fact="before join")
    assert call("project", "create", project="demo", path=str(project)) == "OK"
    assert (project / "_memory").is_dir()
    assert call("memory", "write", scope="project", project="demo", fact="project fact") == "OK"
    path = project / "_memory/writer.md"
    assert "project fact" in path.read_text(encoding="utf-8")
    assert call("project", "leave", project="demo") == "OK"
    assert path.exists() and sentinel.read_bytes() == b"unchanged"
    with pytest.raises(statestore.StateError, match="PROJECT_PATH_NOT_FOUND"):
        call("project", "join", project="absent", path=str(env / "absent"))
    assert call("project", "join", project="demo", path=str(project)) == "OK"
    assert call("project", "leave", project="absent") == "NOT_FOUND"


def test_avatar_set_replacement_clear_and_invalid(env):
    source = env / "picture.png"
    # Signature validation only; BotForge is not an image decoder.
    source.write_bytes(b"\x89PNG\r\n\x1a\noriginal")
    assert call("avatar", "set", path=str(source)) == "OK"
    dest = botfile("avatar.png")
    assert dest.read_bytes() == source.read_bytes()
    assert forge.load_bot("writer")["avatar"] == "avatar.png"
    replacement = env / "replacement.png"
    replacement.write_bytes(b"\x89PNG\r\n\x1a\nreplacement")
    assert call("avatar", "set", path=str(replacement)) == "OK"
    assert dest.read_bytes() == replacement.read_bytes()
    assert dest.with_name("avatar.png.bak").read_bytes() == source.read_bytes()
    assert call("avatar", "clear") == "OK"
    assert "avatar" not in forge.load_bot("writer") and not dest.exists()
    bad = env / "bad.png"
    bad.write_bytes(b"text is not an image")
    with pytest.raises(statestore.StateError, match="BAD_AVATAR"):
        call("avatar", "set", path=str(bad))


@pytest.mark.parametrize("target,action,params", [
    ("routine", "create", dict(object_id="../escape", name="n", prompt="p")),
    ("workflow", "write", dict(object_id="../escape", name="n", description="use this when x", body="b")),
    ("project", "join", dict(project="../escape", path=".")),
    ("memory", "write", dict(tier="../escape", fact="x")),
])
def test_traversal_rejected(env, target, action, params):
    with pytest.raises(statestore.StateError):
        call(target, action, **params)
    assert not (env / "escape").exists()


def test_state_cannot_mutate_thread_or_arbitrary_fields(env):
    thread = env / "thread.json"
    thread.write_bytes(b"unchanged")
    with pytest.raises(statestore.StateError, match="BAD_ACTION"):
        call("thread", "set", path=str(thread))
    with pytest.raises(statestore.StateError, match="BAD_PARAM"):
        call("profile", "set", closers=["writer"])
    assert thread.read_bytes() == b"unchanged"


def test_audit_every_result_and_text_truncation(env):
    assert call("memory", "write", fact="x" * 200) == "OK"
    assert call("memory", "write", fact="x" * 200) == "DUP_OP"
    assert call("channel", "disconnect", platform="missing") == "NOT_FOUND"
    rows = statestore.records(forge.CEO_LOG)[-3:]
    assert [r["result"] for r in rows] == ["OK", "DUP_OP", "NOT_FOUND"]
    for row in rows:
        assert {"ts", "action", "by", "bot", "target", "action_name", "params", "result", "tool", "approved_by", "op_key"} <= row.keys()
    assert rows[0]["params"]["fact"] == "x" * 80


def test_cli_parameter_mapping(env, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["forge.py", "state", "writer", "--target", "routine", "--action", "create",
                                    "--id", "cli", "--name", "CLI", "--prompt", "Inspect", "--schedule", "0 9 * * 1-5"])
    assert forge.main() == 0
    assert readjson(botfile("routines/cli/automation.json"))["id"] == "cli"


def test_create_and_remember_store_audit_and_dedupe(env):
    assert forge.remember("writer", "history")
    assert not forge.remember("writer", "history")
    rows = statestore.records(forge.CEO_LOG)
    assert rows[0]["action"] == "create" and rows[0]["op_key"]
    assert rows[-1]["action"] == "remember" and rows[-1]["result"] == "DUP_OP"
