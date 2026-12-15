"""2-F 設定寫入：全部正本、備份、工單與引擎均使用隔離替身。"""
import hashlib
import json
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace as NS

import pytest

import agents
import chief
import forge
import forge_json as fj
import fusion_client
import protocol
import settings
import statestore
import teamrun
from test_forge_json_write import run_cli


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    settings._cache.clear()
    for bid in ("chief", "editor", "scout"):
        bot = forge.BOTS / bid
        save(bot / "profile.json", dict(id=bid, name=bid, role="查證角色", engine="claude", model="sonnet",
             box="local-box", schema_version=2, projects=[], avatar=None))
        (bot / "uploads").mkdir()
        (bot / "memory").mkdir()
        for tier in ("profile", "log", "note"):
            (bot / "memory" / (tier + ".md")).write_bytes(b"")
    save(tmp_path / "teams.json", dict(chief="chief", shared_qa=[], teams=[
        dict(id="video", name="影音隊", pm="editor", members=["scout"], optional=[])]))
    skills = tmp_path / "manifest"
    save(skills / "current-manifest.json", dict(skills={
        "剪接": dict(skillMd=str(skills / "剪接" / "SKILL.md")), "敘事": dict(name="敘事")}))
    monkeypatch.setenv("BOTFORGE_SKILLS_DIR", str(skills))
    providers = tmp_path / "router" / "providers.toml"
    providers.parent.mkdir()
    providers.write_bytes(('''# 前言：保留註解
[other]
remote_port = 1234
default_model = "保留"
[pcs_local]
default_model = "a" # 保留這個註解
models = ["a", "b"]
ssh_tunnel = { alias = "pcs", lan_hostnames = ["192.0.2.10"], remote_port = 8098 } # 保留這行註解
[after]
default_model = "保留後段"
''').encode("utf-8"))
    monkeypatch.setenv("BOTFORGE_PROVIDERS_FILE", str(providers))
    ssh = tmp_path / "ssh-config"
    ssh.write_bytes(b"Host pcs local\n  HostName 192.0.2.10\n")
    monkeypatch.setenv("BOTFORGE_SSH_CONFIG", str(ssh))
    monkeypatch.setattr(forge.toolpath, "resolve", lambda name: tmp_path / (name + ".exe"))
    monkeypatch.setattr(forge, "chief_spawn", lambda *a: None, raising=False)
    (forge.BOTS / "chief" / "chat_skill.md").write_bytes(
        (Path(chief.__file__).parent / "bots" / "chief" / "chat_skill.md").read_bytes())
    return NS(root=tmp_path, providers=providers, manifest=skills / "current-manifest.json")


def get():
    code, out, _ = run_cli(["settings-get", "--stdin"], {})
    assert code == 0, out
    return out


def set_(section, changes, expected=None, **kw):
    return run_cli(["settings-set", "--stdin"], dict(section=section, changes=changes,
        expected_hash=expected if expected is not None else get()["etags"][section], **kw))[:2]


def ok(section, changes, **kw):
    code, out = set_(section, changes, **kw)
    assert code == 0 and out["ok"], out
    return out


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_get_all_sections_etags_and_no_writes(env):
    before = snapshot(env.root)
    out = get()
    assert set(out["sections"]) == set(settings.SECTIONS) == set(out["etags"])
    assert all(len(x) == 64 for x in out["etags"].values())
    assert out["sections"]["chief"]["allow_fable"] is False
    assert out["sections"]["chief"]["model"] == "sonnet"
    assert out["sections"]["chief"]["choices"][1]["paid"] is True
    assert out["sections"]["quota"] == dict(switch_at_percent=90, max_age_hours=6)
    assert out["sections"]["teams"][0]["icon"] is None
    assert out["sections"]["machines"] == dict(hosts=["pcs", "local"], writable=False)
    assert next(b for b in out["sections"]["bots"] if b["id"] == "editor")["role"] == "pm"
    assert "chief" not in {b["id"] for b in out["sections"]["bots"]}
    assert snapshot(env.root) == before


@pytest.mark.parametrize("override", [None, ""])
def test_nonproduction_without_provider_override_is_unavailable_and_never_reads_router(env, monkeypatch, override):
    if override is None:
        monkeypatch.delenv("BOTFORGE_PROVIDERS_FILE")
    else:
        monkeypatch.setenv("BOTFORGE_PROVIDERS_FILE", override)
    read = settings._raw
    def guarded(path):
        assert Path(path).name != "providers.toml", "隔離樹不得推導或讀取 providers.toml"
        return read(path)
    monkeypatch.setattr(settings, "_raw", guarded)
    before = snapshot(env.root)
    assert settings.providers_path(forge) is None
    assert settings.source_paths(forge, "pcs_local") == []
    data = get()
    assert "BOTFORGE_PROVIDERS_FILE" in data["sections"]["pcs_local"]["error"]
    assert data["sections"]["pcs_local"]["default_model"] is None
    assert snapshot(env.root) == before
    for expected in (data["etags"]["pcs_local"], "過時雜湊"):
        code, out = set_("pcs_local", {"default_model": "a"}, expected=expected)
        assert code == 2 and out["code"] == "BAD_ARG"
        assert "BOTFORGE_PROVIDERS_FILE" in out["message"]
        assert snapshot(env.root) == before


def test_provider_path_is_explicit_and_portable(env, monkeypatch):
    monkeypatch.delenv("BOTFORGE_PROVIDERS_FILE")
    assert settings.providers_path(NS(BOTS=env.root / "bots")) is None
    monkeypatch.setenv("BOTFORGE_PROVIDERS_FILE", str(env.providers))
    assert settings.providers_path(forge) == env.providers
    assert get()["sections"]["pcs_local"]["default_model"] == "a"


def test_skills_unknown_names_per_team_and_readonly(env):
    save(forge.BOTS / "editor" / "skills.json", {"skills": [
        {"name": "剪接"}, {"name": "舊剪輯"}, {"name": "舊敘事"}, {"name": "舊剪輯"}]})
    cfg = json.loads((env.root / "teams.json").read_text(encoding="utf-8"))
    cfg["teams"].append(dict(id="research", name="研究隊", pm="scout", members=[], optional=[]))
    save(env.root / "teams.json", cfg)
    before = snapshot(env.root)
    rows = {row["team"]: row for row in get()["sections"]["skills"]}
    assert rows["video"]["enabled"] == ["剪接", "舊剪輯", "舊敘事", "舊剪輯"]
    assert rows["video"]["unknown"] == sorted(["舊剪輯", "舊敘事"])
    assert rows["research"]["unknown"] == rows["research"]["enabled"] == []
    assert snapshot(env.root) == before


@pytest.mark.parametrize("names,invalid", [
    (["剪接", "舊剪輯", "舊敘事"], ["舊剪輯", "舊敘事"]),
    (["剪接", "剪接"], ["剪接"]), (["剪接", 12, None, ["錯型別"]], ["12", "null", "錯型別"]),
])
def test_skills_rejection_lists_each_invalid_name(env, names, invalid):
    before = snapshot(env.root)
    code, out = set_("skills", {"video": names})
    assert code == 2 and out["code"] == "BAD_ARG"
    assert "不合名稱" in out["message"]
    assert all(name in out["message"] for name in invalid)
    # 既有鎖檔由 settings 的交易層管理；拒絕沒有改正本或留下備份。
    assert snapshot(env.root) == before


@pytest.mark.parametrize("data", [None, {}, {"quota": {"switch_at_percent": 75}}, {"chief": {"allow_fable": "true"}},
    {"rules": {"max_tasks": True}}, {"deliver": {"default_parent": "../越界"}}, {"eng": {"show_entry": 1}}])
def test_defaults_missing_keys_and_invalid_types(env, data):
    if data is not None:
        save(env.root / "settings.json", data)
    out = settings.load(forge)
    assert out["chief"]["allow_fable"] is False
    assert out["rules"]["max_tasks"] == 15
    assert out["eng"]["show_entry"] is True
    assert out["deliver"]["default_parent"] is None
    assert out["quota"]["switch_at_percent"] == (75 if data and "quota" in data else 90)


def test_broken_settings_safe_defaults_and_mtime_refresh(env):
    path = env.root / "settings.json"
    path.write_bytes(b"{broken")
    assert settings.load(forge) == settings.DEFAULTS
    save(path, dict(chief=dict(allow_fable=True)))
    assert settings.load(forge)["chief"]["allow_fable"] is True
    save(path, dict(chief=dict(allow_fable=False)))
    assert settings.load(forge)["chief"]["allow_fable"] is False


@pytest.mark.parametrize("section,changes", [
    ("chief", {"model": "claude-opus-5-5"}), ("bots", {"editor": {"engine": "codex", "model": "gpt-6-astra"}}),
    ("pcs_local", {"default_model": "b", "remote_port": 65535, "lan_hostnames": ["pcs", "192.0.2.11"]}),
    ("quota", {"switch_at_percent": 50, "max_age_hours": 24}), ("skills", {"video": ["剪接", "敘事"]}),
    ("teams", {"video": {"icon": "🎬", "color": "#aAbB12", "leader_title": "隊長"}}),
    ("rules", {"max_tasks": 1}), ("deliver", {"default_parent": "本期交付"}), ("eng", {"show_entry": False})])
def test_every_writable_section_success_backup_and_event(env, section, changes):
    old = {p: p.read_bytes() for p in settings.source_paths(forge, section) if p.is_file()}
    before = get()["etags"][section]
    result = ok(section, changes, by="Operator")
    assert result["etag"] == get()["etags"][section] and result["etag"] != before
    backup = Path(result["backup_dir"])
    assert backup.parent == env.root / "settings_history" and backup.name.endswith("_" + section)
    for p in backup.rglob("*"):
        if p.is_file() and p.name != "_absent.json":
            assert p.read_bytes() in old.values()
    events = [json.loads(line) for line in (env.root / "runs/_settings/timeline.jsonl").read_bytes().splitlines()]
    assert len(events) == 1
    event = events[0]
    assert event["v"] == protocol.TIMELINE_VERSION and event["seq"] == 1 and event["type"] == "settings_changed"
    assert event["actor"] == dict(kind="boss", id="Operator") and protocol.event_view(event) == "eng"
    assert event["data"] == dict(section=section, changed=sorted(changes), backup_dir=str(backup),
                                 etag_before=before, etag_after=result["etag"])


@pytest.mark.parametrize("section,changes", [
    ("chief", {"allow_fable": True}), ("chief", {"model": "gpt-obsolete"}),
    ("bots", {"editor": {"role": "不准"}}), ("bots", {"chief": {"model": "sonnet"}}),
    ("bots", {"editor": {"model": "claude-fable-5-1"}}), ("bots", {"editor": {"model": "FABLE-test"}}),
    ("bots", {"editor": {"engine": "engine"}}), ("bots", {"editor": {"model": "未知"}}),
    ("bots", {"other": {"model": "sonnet"}}), ("bots", {"editor": {"engine": []}}),
    ("pcs_local", {"models": ["越界"]}), ("pcs_local", {"default_model": "不存在"}),
    ("pcs_local", {"remote_port": 1023}), ("pcs_local", {"remote_port": 65536}), ("pcs_local", {"remote_port": True}),
    ("pcs_local", {"lan_hostnames": []}), ("pcs_local", {"lan_hostnames": ["a"] * 5}),
    ("pcs_local", {"lan_hostnames": ["256.1.1.1"]}), ("pcs_local", {"lan_hostnames": ["a/b"]}),
    ("pcs_local", {"lan_hostnames": ["-abc"]}), ("pcs_local", {"lan_hostnames": ["a..b"]}),
    ("quota", {"extra": 1}), ("quota", {"switch_at_percent": 49}), ("quota", {"switch_at_percent": 100}),
    ("quota", {"max_age_hours": 0}), ("quota", {"max_age_hours": 25}), ("quota", {"max_age_hours": True}),
    ("skills", {"unknown": []}), ("skills", {"video": ["不存在"]}), ("skills", {"video": ["剪接", "剪接"]}),
    ("skills", {"video": "剪接"}), ("teams", {"unknown": {"icon": "X"}}),
    ("teams", {"video": {"name": "不得改名"}}), ("teams", {"video": {"pm": "scout"}}),
    ("teams", {"video": {"members": []}}), ("teams", {"video": {"icon": ""}}),
    ("teams", {"video": {"icon": "12345"}}), ("teams", {"video": {"color": "red"}}),
    ("teams", {"video": {"leader_title": "長" * 21}}), ("teams", {"video": {"leader_title": ""}}),
    ("rules", {"unknown": 1}), ("rules", {"max_tasks": 0}), ("rules", {"max_tasks": 16}),
    ("rules", {"max_tasks": True}), ("deliver", {"root": "C:\\"}), ("deliver", {"default_parent": "a/b"}),
    ("deliver", {"default_parent": "../a"}), ("deliver", {"default_parent": "C:\\a"}),
    ("deliver", {"default_parent": "CON"}), ("deliver", {"default_parent": "a."}),
    ("deliver", {"default_parent": ""}), ("eng", {"unknown": True}), ("eng", {"show_entry": 1})])
def test_section_boundaries_and_unknown_keys_zero_effect(env, section, changes):
    before = snapshot(env.root)
    code, out = set_(section, changes)
    assert code == 2 and out["code"] == "BAD_ARG", out
    assert snapshot(env.root) == before


@pytest.mark.parametrize("section", settings.SECTIONS)
def test_empty_changes_and_stale_hash(env, section):
    before = snapshot(env.root)
    code, out = set_(section, {}, expected="0" * 64)
    assert code == 2 and out["code"] == ("READ_ONLY" if section == "machines" else "CONFLICT"), out
    assert snapshot(env.root) == before
    assert not (env.root / "settings_history").exists()
    if section != "machines":
        code, out = set_(section, {})
        assert code == 2 and out["code"] == "BAD_ARG", out
        assert snapshot(env.root) == before


@pytest.mark.parametrize("section,changes", [
    ("quota", {"switch_at_percent": 99, "max_age_hours": 1}), ("rules", {"max_tasks": 15}),
    ("pcs_local", {"remote_port": 1024, "lan_hostnames": ["a", "b", "c", "d"]}),
    ("teams", {"video": {"icon": "1234", "leader_title": "長" * 20, "color": "#000000"}}),
    ("skills", {"video": []}), ("deliver", {"default_parent": None}), ("eng", {"show_entry": True})])
def test_legal_boundary_values(env, section, changes):
    ok(section, changes)


def test_stdin_hash_name_machines_and_types(env):
    for payload in [dict(section="rules", changes={"max_tasks": 3}, expect="0" * 64),
        dict(section="rules", changes=[], expected_hash="0" * 64),
        dict(section="rules", changes={}, expected_hash=5)]:
        code, out, _ = run_cli(["settings-set", "--stdin"], payload)
        assert code == 2 and out["code"] == "BAD_ARG"
    assert set_("machines", {"hosts": []})[1]["code"] == "READ_ONLY"


@pytest.mark.parametrize("expected", ["", "舊雜湊"])
def test_any_nonmatching_string_hash_is_conflict(env, expected):
    before = snapshot(env.root)
    code, out = set_("rules", {"max_tasks": 3}, expected=expected)
    assert code == 2 and out["code"] == "CONFLICT"
    assert snapshot(env.root) == before
    assert not (env.root / "settings_history").exists()


def test_teams_metadata_old_null_and_new_values(env):
    assert all(get()["sections"]["teams"][0][k] is None for k in ("icon", "color", "leader_title"))
    fields = dict(icon="🎥", color="#123456", leader_title="總監")
    ok("teams", dict(video=fields))
    assert all(fj.load_teams(forge)["teams"][0][k] == v for k, v in fields.items())


@pytest.mark.parametrize("bom,newline", [(False, b"\n"), (True, b"\r\n")])
def test_providers_exact_bytes_and_toml_readback(env, bom, newline):
    import tomllib
    old = env.providers.read_bytes().replace(b"\n", newline)
    old = (b"\xef\xbb\xbf" if bom else b"") + old
    env.providers.write_bytes(old)
    result = ok("pcs_local", dict(default_model="b", remote_port=9000, lan_hostnames=["pcs-a", "127.0.0.1"]))
    expected = old.replace(b'default_model = "a"', b'default_model = "b"').replace(b'remote_port = 8098', b'remote_port = 9000').replace(
        b'lan_hostnames = ["192.0.2.10"]', b'lan_hostnames = ["pcs-a", "127.0.0.1"]')
    assert env.providers.read_bytes() == expected
    assert tomllib.loads(expected.decode("utf-8-sig"))["pcs_local"]["ssh_tunnel"]["remote_port"] == 9000
    assert (Path(result["backup_dir"]) / "router/providers.toml").read_bytes() == old


def test_json_preserves_bom_crlf_and_backup_old_bytes(env):
    path = env.root / "settings.json"
    old = b'\xef\xbb\xbf{\r\n  "rules": {"max_tasks": 14}\r\n}\r\n'
    path.write_bytes(old)
    result = ok("rules", {"max_tasks": 3})
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\n" not in raw.replace(b"\r\n", b"")
    assert (Path(result["backup_dir"]) / "settings.json").read_bytes() == old


@pytest.mark.parametrize("existing", [False, True])
def test_multifile_failure_restores_even_replacement_that_failed_readback(env, monkeypatch, existing):
    if existing:
        save(env.root / "settings.json", settings.DEFAULTS)
    profile = forge.BOTS / "chief/profile.json"
    old_profile = profile.read_bytes()
    old_settings = (env.root / "settings.json").read_bytes() if existing else None
    real = statestore.atomic_write
    failed = []
    def write(path, data):
        real(path, data)
        if Path(path) == env.root / "settings.json" and not failed:
            failed.append(True)
            raise OSError("測試：替換後讀回失敗")
    monkeypatch.setattr(statestore, "atomic_write", write)
    code, out = set_("chief", {"model": "claude-fable-5-1"})
    assert code == 2 and out["code"] == "WRITE_FAILED", out
    assert out["etag"] == settings.etag(forge, "chief")
    assert profile.read_bytes() == old_profile
    assert ((env.root / "settings.json").read_bytes() if existing else not (env.root / "settings.json").exists()) == (old_settings if existing else True)
    assert not (env.root / "runs/_settings/timeline.jsonl").exists()


def test_backup_failure_never_changes_sources(env, monkeypatch):
    real = statestore.atomic_write
    profile = forge.BOTS / "chief/profile.json"
    before = profile.read_bytes()
    def fail(path, raw):
        if "settings_history" in Path(path).parts:
            raise OSError("測試備份失敗")
        real(path, raw)
    monkeypatch.setattr(statestore, "atomic_write", fail)
    assert set_("chief", dict(model="claude-fable-5-1"))[1]["code"] == "WRITE_FAILED"
    assert profile.read_bytes() == before and not (env.root / "settings.json").exists()


def test_shared_file_changed_during_backup_is_conflict(env, monkeypatch):
    real = statestore.atomic_write
    changed = []
    def race(path, raw):
        real(path, raw)
        if Path(path).name == "_absent.json" and not changed:
            changed.append(True)
            env.providers.write_bytes(env.providers.read_bytes() + "# 外部寫入\n".encode("utf-8"))
    monkeypatch.setattr(statestore, "atomic_write", race)
    code, out = set_("pcs_local", dict(default_model="b"))
    assert code == 2 and out["code"] == "CONFLICT"
    assert b'default_model = "a"' in env.providers.read_bytes()
    assert out["etag"] == settings.etag(forge, "pcs_local")
    assert not (env.root / "settings_history").exists()


def test_retry_replays_one_write_one_event(env):
    expected = get()["etags"]["rules"]
    first = ok("rules", {"max_tasks": 3}, expected=expected, retry_request="f-settings-1")
    before = snapshot(env.root)
    second = ok("rules", {"max_tasks": 3}, expected=expected, retry_request="f-settings-1")
    assert second["replayed"] and second["etag"] == first["etag"]
    assert snapshot(env.root) == before
    assert set_("rules", {"max_tasks": 4}, expected=expected, retry_request="f-settings-1")[1]["code"] == "RETRY_REQUEST_CONFLICT"


def test_rules_affect_new_run_only_and_actual_cap(env):
    old = teamrun.create_run(forge, "team", "舊任務", team="video")
    old_bytes = teamrun.run_file(forge, old["run_id"]).read_bytes()
    ok("rules", {"max_tasks": 3})
    new = teamrun.create_run(forge, "team", "新任務", team="video")
    assert old["max_tasks"] == 15 and new["max_tasks"] == 3
    assert teamrun.tree_cap(forge, {new["run_id"]: new}, new) == 3
    assert teamrun.run_file(forge, old["run_id"]).read_bytes() == old_bytes


def test_deliver_parent_default_and_explicit_dir(env):
    ok("deliver", {"default_parent": "本期"})
    run = teamrun.create_run(forge, "team", "交付", team="video")
    assert PureWindowsPath(run["deliver_dir"]).parent == PureWindowsPath(teamrun.DELIVER_ROOT) / "本期"
    explicit = teamrun.create_run(forge, "team", "交付", team="video", deliver_dir="指定")
    assert explicit["deliver_dir"] == str(PureWindowsPath(teamrun.DELIVER_ROOT) / "指定")
    ok("deliver", {"default_parent": None})
    run = teamrun.create_run(forge, "team", "交付", team="video")
    assert PureWindowsPath(run["deliver_dir"]).parent == PureWindowsPath(teamrun.DELIVER_ROOT)


def test_chief_fable_profile_allow_and_fake_argv(env):
    ok("chief", {"model": "claude-fable-5-1"})
    assert fj.load_profile(forge, "chief")["model"] == "claude-fable-5-1"
    assert settings.fable_seat_ok(forge, "chief")
    argv = agents.build_command(forge, "chief", prompt="回覆一句")[0]
    assert argv[-2:] == ["--model", "claude-fable-5-1"]
    assert fj.enable_checks(forge, fj.load_profile(forge, "chief"), dict(schedule="0 9 * * *", prompt="查證"))["model"] == "claude-fable-5-1"
    ok("chief", {"model": "claude-opus-5-5"})
    assert settings.fable_seat_ok(forge, "chief") is False


def test_chief_worker_fake_engine_argv(env, monkeypatch):
    ok("chief", {"model": "claude-fable-5-1"})
    calls = []
    class Process:
        returncode = 0
        def communicate(self, **kw):
            return '```json\n{"reply":"已收到","actions":[]}\n```', ""
    def popen(argv, **kw):
        calls.append(argv)
        return Process()
    real = chief.call_engine
    monkeypatch.setattr(chief, "call_engine", lambda text, model: real(text, model, cwd_factory=lambda: env.root, popen=popen))
    code, out, _ = run_cli(["chief-say", "--stdin"], dict(text="你好"))
    assert code == 0, out
    chief.worker(forge, out["turn_id"])
    assert len(calls) == 1 and calls[0][calls[0].index("--model") + 1] == "claude-fable-5-1"
    assert fj.read_json(chief.turn_dir(forge, out["turn_id"]) / "turn.json")["status"] == "done"


def test_dispatch_fake_8791_body_has_seat_only_for_chief(env, monkeypatch, fake_fusion):
    monkeypatch.setattr(forge, "protected_baseline", lambda p: save(p, {}))
    for bid in ("chief", "editor"):
        if bid == "chief":
            ok("chief", {"model": "claude-fable-5-1"})
        a = NS(bot=bid, task="查證", attach=[], from_routine=None, local=False)
        assert forge.cmd_assign(a) == 0
    assert fake_fusion.calls[0]["seat"] == "chief" and "seat" not in fake_fusion.calls[1]


@pytest.mark.parametrize("bid,allow", [("chief", False), ("editor", False), ("editor", True)])
def test_fable_refused_at_agent_routine_dispatch_create(env, bid, allow):
    save(env.root / "settings.json", dict(chief=dict(allow_fable=allow)))
    p = fj.load_profile(forge, bid)
    p["model"] = "claude-fable-5-1"
    save(forge.BOTS / bid / "profile.json", p)
    with pytest.raises(fj.Reject):
        agents.build_command(forge, bid, prompt="不得呼叫引擎")
    with pytest.raises(fj.Reject):
        fj.enable_checks(forge, p, dict(schedule="0 9 * * *", prompt="不得派單"))
    with pytest.raises(SystemExit):
        forge.assign_preflight(p)
    code, out, _ = run_cli(["create", "--stdin"], dict(id="other", name="其他", role="角色", engine="claude", model=p["model"]))
    assert code == 2 and out["code"] == "BAD_ARG"


def test_worker_refuses_fable_when_disabled(env, monkeypatch):
    p = fj.load_profile(forge, "chief")
    p["model"] = "claude-fable-5-1"
    save(forge.BOTS / "chief/profile.json", p)
    calls = []
    monkeypatch.setattr(chief, "call_engine", lambda *args: calls.append(args))
    code, out, _ = run_cli(["chief-say", "--stdin"], dict(text="你好"))
    assert code == 0
    chief.worker(forge, out["turn_id"])
    assert calls == []
    assert fj.read_json(chief.turn_dir(forge, out["turn_id"]) / "turn.json")["status"] == "failed"


def test_bots_at_most_twenty(env):
    changes = {"bot" + str(i): dict(model="sonnet") for i in range(21)}
    assert set_("bots", changes)[1]["code"] == "BAD_ARG"


def test_timeline_page_rejects_links(env, monkeypatch):
    run = teamrun.create_run(forge, "team", "時間軸", team="video")
    event_path = env.root / "runs" / run["run_id"] / "timeline.jsonl"
    event_path.write_bytes(b'{"seq":1,"type":"settings_changed"}\n')
    real = statestore.no_links
    checked = []
    def reject(path):
        if Path(path) == event_path:
            checked.append(True)
            if len(checked) >= 2:
                raise statestore.StateError("測試連結拒絕")
        return real(path)
    monkeypatch.setattr(statestore, "no_links", reject)
    code, out, _ = run_cli(["timeline", "--stdin"], dict(run_id=run["run_id"]))
    assert len(checked) >= 2 and code == 0, out


@pytest.mark.parametrize("configured", ["editor", None])
def test_chief_worker_checks_actual_profile_bot_and_bots_excludes_it(env, monkeypatch, configured):
    cfg = fj.read_json(env.root / "teams.json")
    cfg.pop("chief")
    if configured is not None:
        cfg["chief"] = configured
    save(env.root / "teams.json", cfg)
    actual = configured or "chief"
    other = "chief" if configured else "editor"
    profile = fj.load_profile(forge, actual)
    profile["model"] = "claude-fable-5-1"
    save(forge.BOTS / actual / "profile.json", profile)
    assert fj.load_profile(forge, other)["model"] == "sonnet"
    save(env.root / "settings.json", {"chief": {"allow_fable": True}})
    assert settings.chief_id(forge) == actual
    assert set_("bots", {actual: {"model": "sonnet"}})[1]["code"] == "BAD_ARG"
    view = get()["sections"]
    assert actual not in {b["id"] for b in view["bots"]}
    assert view["chief"]["model"] == "claude-fable-5-1"
    checked, calls = [], []
    real = settings.fable_model_ok
    def check(f, bid, engine, model):
        checked.append(bid)
        return real(f, bid, engine, model)
    monkeypatch.setattr(settings, "fable_model_ok", check)
    monkeypatch.setattr(chief, "call_engine", lambda text, model: (
        calls.append(model) or (0, '```json\n{"reply":"已收到","actions":[]}\n```')))
    code, out, _ = run_cli(["chief-say", "--stdin"], dict(text="你好"))
    assert code == 0, out
    chief.worker(forge, out["turn_id"])
    assert checked == [actual] and calls == ["claude-fable-5-1"]
    assert chief.log(forge)["chief"]["bot"] == actual


def test_prebackup_conflict_creates_no_history_or_writes(env, monkeypatch):
    real = settings._prepare
    def race(*args):
        targets = real(*args)
        env.providers.write_bytes(env.providers.read_bytes() + b"# external\n")
        return targets
    writes = []
    monkeypatch.setattr(settings, "_prepare", race)
    monkeypatch.setattr(statestore, "atomic_write", lambda *args: writes.append(args))
    code, out = set_("pcs_local", dict(default_model="b"))
    assert code == 2 and out["code"] == "CONFLICT" and writes == []
    assert out["etag"] == settings.etag(forge, "pcs_local")
    assert not (env.root / "settings_history").exists()


def test_second_file_conflict_restores_first_then_hashes_and_removes_history(env, monkeypatch):
    profile = forge.BOTS / "chief/profile.json"
    original = profile.read_bytes()
    settings_path = env.root / "settings.json"
    external = b'{"eng":{"show_entry":false}}\n'
    real = statestore.atomic_write
    raced = []
    def race(path, raw):
        real(path, raw)
        if Path(path) == profile and not raced:
            raced.append(True)
            settings_path.write_bytes(external)
    monkeypatch.setattr(statestore, "atomic_write", race)
    code, out = set_("chief", dict(model="claude-fable-5-1"))
    assert code == 2 and out["code"] == "CONFLICT"
    assert profile.read_bytes() == original and settings_path.read_bytes() == external
    assert out["etag"] == settings.etag(forge, "chief")
    assert not (env.root / "settings_history").exists()
    assert not (env.root / "runs/_settings").exists()


def test_teams_strip_before_store(env):
    ok("teams", {"video": {"icon": " " * 100 + "🎬" + " " * 100,
                           "leader_title": "   總監   "}})
    raw = fj.read_json(env.root / "teams.json")["teams"][0]
    assert raw["icon"] == "🎬" and raw["leader_title"] == "總監"


@pytest.mark.parametrize("control", ["\x00", "\x1f", "\x7f", "\x80", "\x85", "\x9f"])
@pytest.mark.parametrize("key", ["icon", "leader_title"])
def test_teams_control_characters_rejected_before_strip(env, control, key):
    before = snapshot(env.root)
    assert set_("teams", {"video": {key: control + "甲"}})[1]["code"] == "BAD_ARG"
    assert snapshot(env.root) == before


@pytest.mark.parametrize("fields", [dict(icon=123, color=[], leader_title={}),
    dict(icon="12345", color="#12345", leader_title="長" * 21),
    dict(icon="\x7f", color=" #123456", leader_title="甲\x9f"),
    dict(icon=" ", color="#1234567", leader_title="\x80")])
def test_load_teams_invalid_metadata_becomes_none(env, fields):
    cfg = fj.read_json(env.root / "teams.json")
    cfg["teams"][0].update(fields)
    save(env.root / "teams.json", cfg)
    assert all(fj.load_teams(forge)["teams"][0][k] is None for k in fields)


@pytest.mark.parametrize("color", [" #123456", "#123456 ", "#12345", "#1234567", "#GG1234"])
def test_color_requires_exact_six_hex_digits(env, color):
    assert set_("teams", {"video": {"color": color}})[1]["code"] == "BAD_ARG"


def test_pcs_trailing_comment_braces_and_fake_keys_remain_identical(env):
    old = env.providers.read_bytes().replace(b"# ", b"# } remote_port = 9999 { ")
    env.providers.write_bytes(old)
    ok("pcs_local", {"remote_port": 9000, "lan_hostnames": ["pcs"]})
    expected = old.replace(b"remote_port = 8098", b"remote_port = 9000").replace(
        b'lan_hostnames = ["192.0.2.10"]', b'lan_hostnames = ["pcs"]')
    assert env.providers.read_bytes() == expected


@pytest.mark.parametrize("by,source,kind,actor_id", [
    ("ceo", "cli", "ceo", "ceo"), (None, "ceo", "ceo", "ceo"),
    ("someone", "chief", "ceo", "someone"), (None, "cli", "boss", "cli")])
def test_apply_retry_event_actor_and_direct_replay(env, by, source, kind, actor_id):
    expected = settings.etag(forge, "rules")
    args = (forge, "rules", {"max_tasks": 3}, expected)
    result = settings.apply(*args, audit={"source": source}, retry_request="direct-1", by=by)
    replay = settings.apply(*args, audit={"source": source}, retry_request="direct-1", by=by)
    assert replay["replayed"] and replay["etag"] == result["etag"]
    events = [json.loads(line) for line in (env.root / "runs/_settings/timeline.jsonl").read_bytes().splitlines()]
    assert len(events) == 1 and events[0]["retry_request"] == "direct-1"
    assert events[0]["actor"] == dict(kind=kind, id=actor_id)


def test_cli_passes_retry_request_and_ceo_actor_to_settings_event(env):
    result = ok("rules", {"max_tasks": 3}, by="ceo", retry_request="cli-event-1")
    event = json.loads((env.root / "runs/_settings/timeline.jsonl").read_bytes())
    assert event["retry_request"] == "cli-event-1" and event["actor"] == dict(kind="ceo", id="ceo")
    assert event["data"]["etag_after"] == result["etag"]


SHARED_QUOTA_CASES = json.loads((Path(__file__).resolve().parents[1] /
    "tests/fixtures/quota_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", SHARED_QUOTA_CASES, ids=lambda c: c["name"])
def test_shared_fable_conditions_match_ts_and_quota_python(env, case):
    path = env.root / "settings.json"
    if "settings_raw" in case:
        path.write_bytes(case["settings_raw"].encode("utf-8"))
    elif "settings" in case:
        save(path, case["settings"])
    bot = "chief" if case["seat"] == "chief" else "editor"
    assert settings.fable_model_ok(forge, bot, case["executor"], case["model"]) is case["fable_allowed"]


def test_analysis_default_deliver_passes_forge_context(env, monkeypatch):
    ok("deliver", {"default_parent": "本期"})
    run = teamrun.create_run(forge, "chief", "分析交付")
    run.pop("deliver_dir")
    real = teamrun.default_deliver_dir
    calls = []
    def default(rid, f):
        calls.append(f)
        return real(rid, f)
    monkeypatch.setattr(teamrun, "default_deliver_dir", default)
    text = teamrun.analyze_task_text(forge, run, run["steps"][0])
    assert calls == [forge] and run["run_id"].removeprefix("run_") in text
