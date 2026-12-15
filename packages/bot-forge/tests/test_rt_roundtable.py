"""RT1–RT10 offline integration: no real Fusion, models or child processes."""
import copy
import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import chief
import forge
import forge_json as fj
import protocol
import roundtable as rt
import settings
import teamrun
from test_b_analyze import analysis
from test_wu8a_teamrun import Env, TEAMS, BOT_IDS, block, verb
import test_wu8a_teamrun as fake_teamrun
from test_wo1_protocol import timeline

REAL_CMD_ASSIGN = forge.cmd_assign
REAL_ENGINE = chief.call_engine
LINEUP = dict(name="深度", seats=dict(claude=dict(enabled=True, model="opus"),
              codex=dict(enabled=False, model="ignored"), gemini=dict(enabled=True, model="gemini")),
              judge=dict(provider="codex", model="judge"), webSearch=True)


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    with monkeypatch.context() as setup:
        setup.setattr(fake_teamrun, "BOT_IDS", ["chief", "editor", "scout"])
        value = Env(tmp_path, monkeypatch)
    cfg = copy.deepcopy(TEAMS)
    cfg["teams"][0]["leader_title"] = "導演"
    (tmp_path / "teams.json").write_bytes(json.dumps(cfg, ensure_ascii=False).encode("utf-8"))
    cfg = json.loads((forge.BOTS.parent / "teams.json").read_bytes())
    cfg["teams"][0]["leader_title"] = "導演"
    (forge.BOTS.parent / "teams.json").write_bytes(json.dumps(cfg, ensure_ascii=False).encode("utf-8"))
    (forge.BOTS / "chief/chat_skill.md").write_bytes((Path(chief.__file__).parent / "bots/chief/chat_skill.md").read_bytes())
    value.launches = []
    value.wire = []
    value.records = value.tmp / "fusion_records"
    config = value.tmp / "fusion.config.json"
    config.write_text(json.dumps(dict(recordsRoot=str(value.records))), encoding="utf-8")
    monkeypatch.setenv("FUSION_CONFIG_PATH", str(config))
    monkeypatch.setattr(forge, "roundtable_spawn", lambda f, rid: value.launches.append(rid), raising=False)
    monkeypatch.setattr(forge, "chief_spawn", lambda *a: None, raising=False)
    (forge.BOTS / "chief/chat_skill.md").write_bytes((Path(chief.__file__).parent / "bots/chief/chat_skill.md").read_bytes())
    def wire(path, body=None, timeout=10):
        value.wire.append((path, body, timeout))
        if path == "/lineups":
            return dict(ok=True, lineups=[copy.deepcopy(LINEUP)])
        response = dict(final=block(dict(plan="先寫文案再剪影片", groups=["team:video"],
                    ceo_rank=list(reversed(rt.DEFAULT_RANK)), team_models=[])))
        at = datetime.now().astimezone()
        directory = value.records / at.strftime("%Y-%m") / at.strftime("%Y-%m-%d_%H%M_測試")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "原始資料.json").write_text(json.dumps(dict(response, prompt=body["prompt"],
            startedAt=at.isoformat()), ensure_ascii=False), encoding="utf-8")
        return response
    monkeypatch.setattr(rt, "request_json", wire)
    return value


def start(mode="roundtable", **kw):
    code, out = verb(["run-start", "--stdin"], dict(kind="chief", request="介紹新品", confirm="RUN", mode=mode, **kw))
    assert code == 0, out
    return out["run_id"]


def waiting_ceo(env):
    rid = start()
    teamrun.tick(forge)
    run = teamrun.load_run(forge, rid)
    assert env.launches == [rid] and not env.calls and not env.wire
    rt.run_roundtable(run, run["lineup"])
    teamrun.tick(forge)
    return rid, teamrun.load_run(forge, rid)


def choose(rid, model, **kw):
    return verb(["gate-resolve", "--stdin"], dict(run_id=rid, gate="g_ceo", decision="approve", ceo_model=model, **kw))


def test_two_modes_and_default(env):
    rid = start("direct")
    assert teamrun.load_run(forge, rid)["steps"][0]["id"] == "analyze"
    code, out = verb(["run-start", "--stdin"], dict(kind="chief", request="預設", confirm="RUN"))
    assert code == 0 and teamrun.load_run(forge, out["run_id"])["mode"] == "direct"
    rid = start(analyze=False)
    run = teamrun.load_run(forge, rid)
    assert run["analyze"] is True and run["steps"][0]["type"] == "roundtable" and run["lineup"] == "深度"


@pytest.mark.parametrize("extra", [dict(mode="bad"), dict(mode=[]), dict(lineup=""), dict(lineup=2), dict(lineup="x"*81)])
def test_start_rejects_bad_preferences(env, extra):
    code, result = verb(["run-start", "--stdin"], dict(kind="chief", request="新品", confirm="RUN", **extra))
    assert code == 2 and result["code"] == "BAD_ARG" and not teamrun.run_ids(forge)


def test_roundtable_success_full_record_prompt_and_gate(env):
    rid, run = waiting_ceo(env)
    assert run["dispatched"] == 0
    path, body, timeout = env.wire[-1]
    assert path == "/fusion" and timeout == 2400 and body["timeoutMs"] == 2400000
    assert body["providers"] == ["claude", "gemini"] and body["models"] == dict(claude="opus", gemini="gemini")
    assert body["judge"] == LINEUP["judge"] and body["webSearch"] is True
    assert all(x in body["prompt"] for x in ("介紹新品", "video", "writing", *rt.TOP_MODELS.values()))
    saved = json.loads(Path(run["roundtable"]["path"]).read_bytes())
    assert saved["request"] == body and "recordPath" not in saved["response"]
    assert Path(run["roundtable"]["fusion_record_path"]).is_dir()
    assert saved["fusion_record_search"]["matches"] == [run["roundtable"]["fusion_record_path"]]
    gate = teamrun.step_by_id(run, "g_ceo")
    assert gate["status"] == "waiting" and gate["options"] == list(reversed(rt.DEFAULT_RANK)) + ["駁回"]
    teamrun.tick(forge)
    assert len([c for c in env.wire if c[0] == "/fusion"]) == 1 and not env.calls
    assert choose(rid, rt.TOP_MODELS["codex"], retry_request="rt-choice")[0] == 0
    assert choose(rid, rt.TOP_MODELS["codex"], retry_request="rt-choice")[1]["replayed"]
    run = teamrun.load_run(forge, rid)
    assert (run["chief_engine"], run["chief_model"]) == ("codex", rt.TOP_MODELS["codex"])
    events = timeline(run_id=rid)
    assert len([e for e in events if e["type"] == "ceo_chosen"]) == 1
    teamrun.tick(forge)
    assert env.calls[-1].engine_override == "codex"
    assert "圓桌結論摘要" in env.calls[-1].task and "先寫文案再剪影片" in env.calls[-1].task


@pytest.mark.parametrize("failure", ["timeout", "judge", "empty"])
def test_roundtable_failure_no_retry_no_job(env, monkeypatch, failure):
    real = rt.request_json
    def wire(path, body=None, timeout=10):
        if path == "/lineups":
            return real(path, body, timeout)
        env.wire.append((path, body, timeout))
        if failure == "timeout":
            raise TimeoutError("synthetic timeout")
        return dict(final="" if failure == "empty" else "假結論", judgeFailed=failure == "judge")
    monkeypatch.setattr(rt, "request_json", wire)
    rid = start()
    teamrun.tick(forge)
    run = teamrun.load_run(forge, rid)
    assert rt.run_roundtable(run, run["lineup"])["ok"] is False
    teamrun.tick(forge)
    failed = teamrun.load_run(forge, rid)
    assert teamrun.step_by_id(failed, "roundtable")["status"] == "failed" and failed["status"] == "paused"
    assert any(e["type"] == "step_failed" and e["text"] for e in timeline(run_id=rid))
    with pytest.raises(fj.Reject):
        teamrun.control(forge, rid, "retry", step_id="roundtable")
    teamrun.tick(forge)
    assert len([c for c in env.wire if c[0] == "/fusion"]) == 1 and not env.calls


def test_roundtable_bad_json_falls_back(env, monkeypatch):
    real = rt.request_json
    monkeypatch.setattr(rt, "request_json", lambda path, body=None, timeout=10:
                        dict(final="討論完成但 JSON 壞了") if path == "/fusion" else real(path, body, timeout))
    _, run = waiting_ceo(env)
    assert run["roundtable"]["parse_error"]
    assert teamrun.step_by_id(run, "g_ceo")["options"] == rt.DEFAULT_RANK + ["駁回"]


@pytest.mark.parametrize("allow", [False, True])
def test_ceo_options_paid_setting_and_selection_validation(env, monkeypatch, allow):
    values = settings.load(forge)
    values["chief"]["allow_fable"] = allow
    monkeypatch.setattr(settings, "load", lambda f: values)
    rid, run = waiting_ceo(env)
    assert (rt.FABLE_MODEL in teamrun.step_by_id(run, "g_ceo")["options"]) == allow
    assert choose(rid, "gpt-wrong")[0] == 2
    assert choose(rid, "駁回")[0] == 2
    code, _ = choose(rid, rt.FABLE_MODEL)
    assert code == (0 if allow else 2)


@pytest.mark.parametrize("sid,kind", [("analyze", "analyze"), ("analyze2", "analyze"),
    ("plan", "plan"), ("plan2", "plan"), ("integrate", "integrate")])
def test_ceo_override_all_five_steps_is_run_local(env, sid, kind):
    run = teamrun.start(forge, "chief", "測試")
    run.update(chief_engine="codex", chief_model=rt.TOP_MODELS["codex"])
    step = teamrun.new_step(sid, kind, "chief")
    run["steps"] = [step]
    teamrun.save_run(forge, run)
    before = (forge.BOTS / "chief/profile.json").read_bytes()
    teamrun.assign_step(forge, run, step, "測試提示", [])
    ns = env.calls[-1]
    assert (ns.engine_override, ns.model_override) == ("codex", rt.TOP_MODELS["codex"])
    other = teamrun.start(forge, "chief", "另一單")
    assert teamrun.model_override(forge, other, other["steps"][0], fj.load_profile(forge, "chief")) == {}
    assert (forge.BOTS / "chief/profile.json").read_bytes() == before


def test_team_override_inherited_root_special_engine_unchanged(env):
    run = teamrun.start(forge, "chief", "測試")
    model = dict(engine="codex", model=rt.TOP_MODELS["codex"], why="Operator指定")
    run["team_models"] = {"team:video": model, "bot:scout": model}
    teamrun.save_run(forge, run)
    child = teamrun.create_run(forge, "team", "剪影片", team="video", parent=dict(run_id=run["run_id"], step="a1"))
    step = child["steps"][0]
    for engine in ("claude", "codex"):
        assert teamrun.model_override(forge, child, step, dict(engine=engine)) == {k: model[k] for k in ("engine", "model")}
    for engine in ("agy", "pcs_local", "engine"):
        assert teamrun.model_override(forge, child, step, dict(engine=engine)) == {}
    other = teamrun.create_run(forge, "team", "另一單", team="video")
    assert teamrun.model_override(forge, other, other["steps"][0], dict(engine="claude")) == {}
    assert teamrun.model_override(forge, run, teamrun.new_step("a2", "item", "scout"), dict(engine="claude"))["engine"] == "codex"


@pytest.mark.parametrize("row", [dict(team="writing", engine="codex", model=rt.TOP_MODELS["codex"]),
    dict(team="video", engine="codex", model=rt.TOP_MODELS["codex"]),
    dict(team="writing", engine="agy", model="gemini"),
    dict(team="writing", engine="claude", model=rt.FABLE_MODEL),
    dict(team="writing", engine="codex", model=rt.TOP_MODELS["claude"]),
    dict(team="writing", engine=[], model="bad")])
def test_analysis_team_models_validation(row):
    parsed, errors = teamrun.validate_analysis(json.dumps(analysis(team_models=[row])), TEAMS, BOT_IDS)
    valid = row["team"] == "writing" and row["engine"] == "codex" and row["model"] == rt.TOP_MODELS["codex"]
    assert bool(parsed) == valid and bool(errors) != valid


def test_confirm_team_models_event_and_chief_text_reassignment(env):
    run = teamrun.start(forge, "chief", "需求")
    parsed, errors = teamrun.validate_analysis(json.dumps(analysis(groups=[dict(team="video", why="剪片")], skip=[],
        team_models=[dict(team="video", engine="claude", model=rt.TOP_MODELS["claude"])])), TEAMS, BOT_IDS)
    assert not errors
    run["analysis"] = parsed
    run["steps"] = [teamrun.new_step("g_confirm", "gate", None, status="waiting", resolution=None)]
    teamrun.save_run(forge, run)
    out = chief.say(forge, "導演改 GPT", retry_request="rt-direct-confirm")
    assert out["mode"] == "fast_confirm"
    saved = teamrun.load_run(forge, run["run_id"])
    assert saved["team_models"]["team:video"]["model"] == rt.TOP_MODELS["codex"]
    event = next(e for e in timeline(run_id=run["run_id"]) if e["type"] == "analysis_confirmed")
    assert event["data"]["team_models"] == saved["team_models"]


@pytest.mark.parametrize("text,model", [("選 GPT", "codex"), ("用 Opus", "claude"), ("1", "claude"),
                                      ("2", "codex"), ("CEO 選 gpt-6.1-sol", "codex")])
def test_chief_text_ceo_choice(env, text, model):
    rid, _ = waiting_ceo(env)
    out = chief.say(forge, text, retry_request="rt-select")
    assert out["mode"] == "fast_gate" and out["run_id"] == rid
    assert teamrun.load_run(forge, rid)["chief_model"] == rt.TOP_MODELS[model]


def test_chief_roundtable_preferences_worker_and_log(env, monkeypatch):
    monkeypatch.setattr(chief, "call_engine", lambda text, model: (0, block(dict(reply="收到", actions=[dict(type="run_start", request="新任務")]))))
    out = chief.say(forge, "請完成新任務", mode="roundtable", lineup="深度")
    chief.worker(forge, out["turn_id"])
    run = teamrun.load_all(forge)[0]
    assert run["mode"] == "roundtable" and run["lineup"] == "深度"
    logged = chief.log(forge)
    assert logged["lineups"][0]["name"] == "深度" and logged["runs"][0]["mode"] == "roundtable"
    assert chief.rows(chief.home(forge) / "conversation.jsonl")[0]["mode"] == "roundtable"


def test_lineups_cache_memory_and_disk_and_expiry(tmp_path, monkeypatch):
    calls, now = [], [1000.0]
    monkeypatch.setattr(rt.time, "time", lambda: now[0])
    monkeypatch.setattr(rt.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(rt, "request_json", lambda *args: calls.append(args) or dict(lineups=[LINEUP]))
    path = tmp_path / "lineups.json"
    assert rt.lineups(path)["lineups"] == [LINEUP]
    monkeypatch.setattr(rt, "_cache", None)  # emulate a new chief-log process
    assert rt.lineups(path)["lineups"] == [LINEUP] and len(calls) == 1
    now[0] += 601
    assert rt.lineups(path)["lineups"] == [LINEUP] and len(calls) == 2
    def fail(*a):
        raise TimeoutError("offline")
    monkeypatch.setattr(rt, "request_json", fail)
    now[0] += 601
    assert rt.lineups(path)["lineups"] == [] and "TimeoutError" in rt.lineups(path)["reason"]


def test_codex_dialogue_no_tools_readonly_closed_stdin(monkeypatch, tmp_path):
    calls = []
    class Process:
        returncode = 0
        def communicate(self, **kwargs):
            calls.append(kwargs)
            return "純對話", ""
    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return Process()
    monkeypatch.setattr(chief.toolpath, "resolve", lambda name: tmp_path / (name + ".exe"))
    assert REAL_ENGINE("hello", rt.TOP_MODELS["codex"], popen=popen, cwd_factory=lambda: tmp_path) == (0, "純對話")
    argv, kw = calls[0]
    assert "codex.exe" in argv[0] and "read-only" in argv and "mcp_servers={}" in argv
    assert "--ignore-user-config" in argv and 'web_search="disabled"' in argv
    assert "features.shell_tool=false" in argv and "features.apply_patch_freeform=false" in argv
    assert kw["stdin"] == subprocess.DEVNULL and calls[1]["input"] is None


@pytest.mark.parametrize("middle", ['"' * 40000, "長會話" * 20000, "😀" * 30000], ids=["quotes", "cjk", "emoji"])
def test_codex_prompt_fits_windows_quoted_utf16_and_preserves_rules_and_latest(middle):
    text = "開頭規則必須保留\n" + middle + "\n最新需求必須保留"
    fitted = chief.fit_codex_prompt(text)
    assert fitted.startswith("開頭規則必須保留") and fitted.endswith("最新需求必須保留")
    assert len(subprocess.list2cmdline([fitted]).encode("utf-16-le")) // 2 <= 28000
    assert "較早會話因長度省略" in fitted
    assert chief.fit_codex_prompt(fitted) == fitted


def test_real_dispatch_override_body_job_ref_and_qc(env, monkeypatch):
    run = teamrun.start(forge, "chief", "測試實際派單入口")
    run.update(chief_engine="codex", chief_model=rt.TOP_MODELS["codex"])
    teamrun.save_run(forge, run)
    profile_bytes = (forge.BOTS / "chief/profile.json").read_bytes()
    bodies = []
    def real_assign(ns):
        assert ns.engine_override == "codex" and ns.model_override == rt.TOP_MODELS["codex"]
        return REAL_CMD_ASSIGN(ns)
    monkeypatch.setattr(forge, "cmd_assign", real_assign)
    monkeypatch.setattr(forge.toolpath, "resolve", lambda name: env.tmp / (name + ".exe"))
    monkeypatch.setattr(forge.fusion_client, "health", lambda: {})
    monkeypatch.setattr(forge.fusion_client, "validate", lambda body: {})
    monkeypatch.setattr(forge.fusion_client, "submit", lambda body: bodies.append(body) or dict(
        job_id="job_20261015_080001", result_path=str(env.tmp / "result.md")))
    tid, _ = teamrun.assign_step(forge, run, run["steps"][0], "測試提示", [])
    ref = json.loads((forge.TASKS / tid / "job_ref.json").read_bytes())
    assert bodies[0]["executor"] == ref["executor"] == "codex"
    assert bodies[0]["model"] == ref["model"] == rt.TOP_MODELS["codex"]
    assert bodies[0]["qc"] == forge.qc_for_engine("codex") == "claude"
    assert ref["seat"] == "chief" and ref["executor_spec"] == "codex"
    assert (forge.BOTS / "chief/profile.json").read_bytes() == profile_bytes
