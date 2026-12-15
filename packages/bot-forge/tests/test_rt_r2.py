"""RT continuation regressions: real dispatch boundary and card isolation, all offline."""
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import chief
import forge
import forge_json as fj
import roundtable as rt
import settings
import teamrun
from test_rt_roundtable import env, REAL_CMD_ASSIGN, choose, start, waiting_ceo  # noqa: F401
from test_wo1_protocol import timeline

REAL_TRANSPORT = rt.request_json


def test_multiple_ceo_cards_resolve_only_clicked_run(env):
    ids = []
    for _ in range(2):
        run = teamrun.start(forge, "chief", "兩個任務各選 CEO")
        run["steps"] = [teamrun.new_step("g_ceo", "gate", None, status="waiting",
            options=rt.DEFAULT_RANK + ["駁回"], resolution=None)]
        teamrun.save_run(forge, run)
        ids.append(run["run_id"])
    assert chief.direct_action(forge, "選 GPT", chief.pending(forge)) is None
    result = chief.say(forge, "CEO 選 " + rt.TOP_MODELS["codex"], run_id=ids[1], retry_request="card-isolated")
    assert result["mode"] == "fast_gate"
    assert "chief_model" not in teamrun.load_run(forge, ids[0])
    assert teamrun.load_run(forge, ids[1])["chief_model"] == rt.TOP_MODELS["codex"]


def test_team_alias_reads_configured_leader_title(env):
    from test_b_analyze import analysis
    cfg = json.loads((forge.BOTS.parent / "teams.json").read_bytes())
    cfg["teams"][0]["leader_title"] = "我的剪輯主管"
    (forge.BOTS.parent / "teams.json").write_bytes(json.dumps(cfg, ensure_ascii=False).encode("utf-8"))
    run = teamrun.start(forge, "chief", "依設定的稱呼換模型")
    parsed, errors = teamrun.validate_analysis(json.dumps(analysis(groups=[dict(team="video", why="剪片")], skip=[])),
        teamrun.teams_config(forge), teamrun.all_bot_ids(forge))
    assert not errors
    run["analysis"] = parsed
    run["steps"] = [teamrun.new_step("g_confirm", "gate", None, status="waiting", resolution=None)]
    teamrun.save_run(forge, run)
    assert chief.say(forge, "我的剪輯主管改 GPT")["mode"] == "fast_confirm"
    assert teamrun.load_run(forge, run["run_id"])["team_models"]["team:video"]["engine"] == "codex"


def test_child_dispatch_records_actual_override_and_other_run_is_unchanged(env, monkeypatch):
    root = teamrun.start(forge, "chief", "這一單才改隊伍模型")
    root["team_models"] = {"team:video": dict(engine="codex", model=rt.TOP_MODELS["codex"], why="精確執行")}
    teamrun.save_run(forge, root)
    child = teamrun.create_run(forge, "team", "剪片", team="video", parent=dict(run_id=root["run_id"], step="a1"))
    original = (forge.BOTS / "editor/profile.json").read_bytes()
    bodies = []
    monkeypatch.setattr(forge, "cmd_assign", REAL_CMD_ASSIGN)
    monkeypatch.setattr(forge.toolpath, "resolve", lambda name: env.tmp / (name + ".exe"))
    monkeypatch.setattr(forge.fusion_client, "health", lambda: {})
    monkeypatch.setattr(forge.fusion_client, "validate", lambda body: {})
    monkeypatch.setattr(forge.fusion_client, "submit", lambda body: bodies.append(body) or dict(
        job_id="job_20261015_080101", result_path=str(env.tmp / "result.md")))
    tid, _ = teamrun.assign_step(forge, child, child["steps"][0], "fake task", [])
    ref = json.loads((forge.TASKS / tid / "job_ref.json").read_bytes())
    assert ref["executor"] == bodies[0]["executor"] == "codex"
    assert ref["model"] == bodies[0]["model"] == rt.TOP_MODELS["codex"]
    assert bodies[0]["qc"] == "claude"
    other = teamrun.create_run(forge, "team", "另一單", team="video")
    assert teamrun.model_override(forge, other, other["steps"][0], dict(engine="claude")) == {}
    assert (forge.BOTS / "editor/profile.json").read_bytes() == original


def test_unbacked_override_refused_before_task_creation(env, monkeypatch):
    run = teamrun.start(forge, "chief", "沒有選定 CEO")
    args = NS(bot="chief", task="fake", local=False, engine_override="codex", model_override=rt.TOP_MODELS["codex"],
              run_id=run["run_id"], step_id="analyze")
    with pytest.raises(SystemExit) as exc:
        REAL_CMD_ASSIGN(args)
    assert exc.value.code == 3
    assert not forge.TASKS.exists()


def test_background_spawn_failure_is_reported_and_not_retried(env, monkeypatch):
    def fail(*args):
        raise OSError("synthetic launch failure")
    monkeypatch.setattr(forge, "roundtable_spawn", fail)
    rid = start()
    report = teamrun.tick(forge)
    run = teamrun.load_run(forge, rid)
    assert run["status"] == "paused" and teamrun.step_by_id(run, "roundtable")["status"] == "failed"
    assert report["failed"] and any(e["type"] == "step_failed" for e in timeline(run_id=rid))
    teamrun.tick(forge)
    assert not env.wire and not env.calls


def test_background_lost_worker_times_out_without_resubmission(env):
    rid = start()
    teamrun.tick(forge)
    run = teamrun.load_run(forge, rid)
    teamrun.step_by_id(run, "roundtable")["started_at"] = time.time() - rt.TIMEOUT - 61
    teamrun.save_run(forge, run)
    teamrun.tick(forge)
    run = teamrun.load_run(forge, rid)
    assert run["status"] == "paused" and "逾時" in run["pause_reason"]
    assert env.launches == [rid] and not env.wire


def test_disabling_fable_after_gate_creation_prevents_paid_selection(env, monkeypatch):
    values = settings.load(forge)
    values["chief"]["allow_fable"] = True
    monkeypatch.setattr(settings, "load", lambda f: values)
    rid, run = waiting_ceo(env)
    assert rt.FABLE_MODEL in teamrun.step_by_id(run, "g_ceo")["options"]
    values["chief"]["allow_fable"] = False
    assert choose(rid, rt.FABLE_MODEL)[0] == 2
    assert "chief_model" not in teamrun.load_run(forge, rid)


@pytest.mark.parametrize("verb_name,extra", [
    ("run-start", dict(mode=[])), ("chief-say", dict(lineup=2)),
    ("gate-resolve", dict(ceo_model=[])), ("gate-resolve", dict(team_models="bad"))])
def test_stdin_new_fields_reject_wrong_types(verb_name, extra, env):
    from test_wu8a_teamrun import verb
    payload = {"run-start": dict(kind="chief", request="test", confirm="RUN"),
               "chief-say": dict(text="test"),
               "gate-resolve": dict(run_id="run_20261015_080000_aaaaaa", gate="g_ceo", decision="approve")}[verb_name]
    code, result = verb([verb_name, "--stdin"], dict(payload, **extra))
    assert code == 2 and result["code"] == "BAD_ARG"


def test_settings_offers_and_saves_codex_chief(env, monkeypatch):
    # _prepare avoids unrelated SSH/skill discovery and does no actual write.
    targets = settings._prepare(forge, "chief", dict(model=rt.TOP_MODELS["codex"]))
    profile = json.loads(targets[forge.BOTS / "chief/profile.json"])
    assert profile["engine"] == "codex" and profile["model"] == rt.TOP_MODELS["codex"]
    assert rt.TOP_MODELS["codex"] in settings.CHIEF_MODELS


def test_transport_uses_one_post_without_token_redirect_or_retry(monkeypatch):
    calls = []
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return b'{"final":"offline"}'
    class Opener:
        def open(self, request, timeout):
            calls.append((request, timeout))
            return Response()
    handlers = []
    monkeypatch.setattr(rt.urllib.request, "build_opener", lambda handler: handlers.append(handler) or Opener())
    assert REAL_TRANSPORT("/fusion", {"prompt": "中文"}, rt.TIMEOUT)["final"] == "offline"
    request, timeout = calls[0]
    assert len(calls) == 1 and timeout == 2400 and request.get_method() == "POST"
    assert not any("token" in k.lower() or "authorization" in k.lower() for k, _ in request.header_items())
    assert isinstance(handlers[0], rt.fusion_client.NoRedirect)
    assert json.loads(request.data)["prompt"] == "中文"


@pytest.mark.parametrize("kind,data", [
    ("roundtable", dict(summary="會議摘要", path="roundtable.json", fusion_record_path="記錄", parse_error=None)),
    ("ceo_chosen", dict(chief_engine="codex", chief_model=rt.TOP_MODELS["codex"]))])
def test_rt_boss_events_preserve_payload_in_current_board(kind, data):
    from web import board_api as board
    raw = dict(type=kind, data=data, text="摘要")
    base = dict(type="status", kind=kind, text="摘要", source="timeline", meta={})
    projected = board.boss_projection(base, raw)
    shown, = board.thread_boss_events(forge, [projected])
    assert shown["kind"] == kind and shown["meta"] == data
    assert base["meta"] == {} and raw["data"] == data


def test_preferences_saved_before_run_action_and_replayed_after_crash(env, monkeypatch):
    from test_wu8a_teamrun import block
    monkeypatch.setattr(chief, "call_engine", lambda *args: (0, block(dict(
        reply="收到", actions=[dict(type="run_start", request="從圓桌開始")]))))
    tid = chief.say(forge, "開始", mode="roundtable", lineup="深度")["turn_id"]
    execute = chief.execute
    def crash(*args):
        result = execute(*args)
        assert result["ok"]
        raise KeyboardInterrupt()
    monkeypatch.setattr(chief, "execute", crash)
    with pytest.raises(KeyboardInterrupt):
        chief.worker(forge, tid)
    record = fj.read_json(chief.turn_dir(forge, tid) / "turn.json")
    assert record["actions"][0]["mode"] == "roundtable" and record["actions"][0]["lineup"] == "深度"
    assert len(teamrun.run_ids(forge)) == 1
    monkeypatch.setattr(chief, "execute", execute)
    chief.worker(forge, tid)
    record = fj.read_json(chief.turn_dir(forge, tid) / "turn.json")
    assert record["status"] == "done" and record["results"][0]["replayed"]
    assert len(teamrun.run_ids(forge)) == 1
