"""RT-fix acceptance regressions with real temporary files and offline dispatch."""
import copy
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import chief
import forge
import forge_json
import fusion_client
import roundtable as rt
import rt_runtime as runtime
import teamrun
from test_rt_roundtable import env, start, waiting_ceo  # noqa: F401
from test_wo1_protocol import timeline


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def quota(env, percent=96, age=0, reset=3600, **kw):
    path = env.tmp / "quota.json"
    save(path, dict(engines=dict(claude=dict(source_at_epoch=time.time() - age,
        windows=[dict(id="seven_day", window_minutes=10080, used_percent=percent,
                      resets_at_epoch=time.time() + reset, **kw)]))))
    return path


@pytest.mark.parametrize("percent,age,reset,expected", [(96, 0, 3600, True), (90, 0, 3600, True),
    (89.9, 0, 3600, False), (96, 7*3600, 3600, False), (96, 0, -1, False)])
def test_confirmation_reads_monitor_quota_and_respects_threshold_freshness_reset(env, monkeypatch, percent, age, reset, expected):
    path = quota(env, percent, age, reset)
    monkeypatch.setenv("BOTFORGE_QUOTA_FILE", str(path))
    run = teamrun.start(forge, "chief", "額度提示")
    run["analysis"] = dict(groups=[dict(team="team:video", why="剪片")])
    card = chief.confirmation(run, forge)
    assert bool(card["quota_notice"]) == expected
    assert bool(card["quota_warnings"]) == expected
    if expected:
        row = card["quota_warnings"]["team:video"]
        assert row["backup_engine"] == "codex" and row["used_percent"] == percent
        assert "本週用量已達" in row["text"] and "GPT" in row["text"]
        event = dict(type="analysis", run_id=run["run_id"], data=run["analysis"])
        assert chief.event_messages(event, run, forge)[1][2] == card


def test_monitor_default_path_and_settings_threshold(env, monkeypatch):
    path = quota(env, 91)
    target = Path(forge.LIVE_ROOT) / "monitor/quota.json"
    save(target, json.loads(path.read_bytes()))
    for name in ("BOTFORGE_QUOTA_FILE", "MYBOTS_QUOTA_PATH", "MYBOTS_MONITOR_OUT"):
        monkeypatch.delenv(name, raising=False)
    save(forge.BOTS.parent / "settings.json", dict(quota=dict(switch_at_percent=95)))
    assert runtime.quota_warnings(forge, {"team:video": dict(engine="claude")}) == {}
    save(forge.BOTS.parent / "settings.json", dict(quota=dict(switch_at_percent=90)))
    assert runtime.quota_warnings(forge, {"team:video": dict(engine="claude")})["team:video"]["source_path"] == str(target)


@pytest.mark.parametrize("engine", ["agy", "pcs_local", "engine"])
def test_special_bot_is_not_given_ineffective_model_on_card_or_confirm(env, engine):
    path = forge.BOTS / "scout/profile.json"
    profile = json.loads(path.read_bytes())
    profile.update(engine=engine, model="original-special-model")
    save(path, profile)
    run = teamrun.start(forge, "chief", "特殊引擎")
    run["analysis"] = dict(groups=[dict(team="bot:scout")],
        team_models={"bot:scout": dict(engine="claude", model=rt.TOP_MODELS["claude"], why="建議")})
    run["steps"] = [teamrun.new_step("g_confirm", "gate", None, status="waiting", resolution=None)]
    teamrun.save_run(forge, run)
    assert chief.confirmation(run, forge)["team_models"] == {}
    teamrun.gate_resolve(forge, run["run_id"], "g_confirm", "approve")
    assert teamrun.load_run(forge, run["run_id"])["team_models"] == {}
    assert json.loads(path.read_bytes()) == profile


def test_team_model_card_identifies_mixed_and_all_special_members(env):
    path = forge.BOTS.parent / "teams.json"
    cfg = json.loads(path.read_bytes())
    cfg["teams"][0].update(members=["scout"], optional=[])
    save(path, cfg)
    profile_path = forge.BOTS / "scout/profile.json"
    profile = json.loads(profile_path.read_bytes())
    profile["engine"] = "agy"
    save(profile_path, profile)
    models = teamrun.complete_team_models({}, ["team:video"], f=forge)
    assert models["team:video"]["applies_to"] == runtime.TEXT["special_members"]
    editor = forge.BOTS / "editor/profile.json"
    profile = json.loads(editor.read_bytes())
    profile["engine"] = "pcs_local"
    save(editor, profile)
    assert teamrun.complete_team_models({}, ["team:video"], f=forge) == {}


@pytest.mark.parametrize("source", ["job", "progress", "receipt"])
def test_actual_executor_persisted_and_notified_once_without_rewriting_assignment(env, monkeypatch, source):
    rid = start("direct")
    teamrun.tick(forge)
    run = teamrun.load_run(forge, rid)
    step = run["steps"][0]
    tid, jid = step["task_id"], step["job_id"]
    refpath = forge.TASKS / tid / "job_ref.json"
    ref_before = refpath.read_bytes()
    ref = json.loads(ref_before)
    actual = dict(job_id=jid, executor="codex", model=rt.TOP_MODELS["codex"])
    switch = dict(from_executor=ref["executor"], from_model=ref["model"], to_executor="codex",
                  to_model=rt.TOP_MODELS["codex"], reason="Claude 額度 96% ≥ 90%")
    progress = json.loads(fusion_client.job_path(jid, ".progress.json").read_bytes())
    if source == "job":
        save(fusion_client.job_path(jid, ".job.json"), dict(actual, quota_switch=switch))
    elif source == "progress":
        save(fusion_client.job_path(jid, ".progress.json"), dict(progress, quota_switch=switch))
    else:
        receipt = env.tmp / "receipt.json"
        save(receipt, actual)
        save(fusion_client.job_path(jid, ".progress.json"), dict(progress, qc_receipt_path=str(receipt)))
    teamrun.refresh(forge, run)
    teamrun.save_run(forge, run)
    known = copy.deepcopy(step["execution"])
    with monkeypatch.context() as temporary:
        temporary.setattr(runtime, "execution", lambda *a, **kw: dict(actual_executor=None, actual_model=None, changed=False))
        teamrun.refresh(forge, run)
    assert step["execution"] == known
    teamrun.refresh(forge, run)
    changes = [e for e in timeline(run_id=rid) if e["type"] == "execution_changed"]
    assert len(changes) == 1
    assert "GPT" in changes[0]["text"]
    if source != "receipt":
        assert "Claude 額度" in changes[0]["text"]
    execution = step["attempts"][-1]["execution"]
    assert execution["actual_executor"] == "codex" and execution["actual_model"] == rt.TOP_MODELS["codex"]
    chief.sync(forge)
    chief.sync(forge)
    messages = chief.rows(chief.home(forge) / "conversation.jsonl")
    assert len([m for m in messages if m["kind"] == "execution_changed"]) == 1
    assert runtime.run_executions(forge, run)[0]["actual_model"] == rt.TOP_MODELS["codex"]
    assert forge_json.judge(forge, tid)[1]["execution"]["changed"] is True
    assert refpath.read_bytes() == ref_before
    assert runtime.TEXT["worker"] in env.calls[-1].task


def test_unchanged_executor_does_not_emit_switch_and_other_job_receipt_ignored(env):
    jid = "job_20261015_080001"
    ref = dict(job_id=jid, executor="codex", model="chosen")
    save(fusion_client.job_path(jid, ".job.json"), ref)
    receipt = env.tmp / "wrong.json"
    save(receipt, dict(job_id="job_20261015_080002", executor="claude", model="wrong"))
    value = runtime.execution(ref, dict(job_id=jid, qc_receipt_path=str(receipt)))
    assert value["changed"] is False and value["actual_model"] == "chosen"


def test_legacy_unprefixed_and_removed_team_names_do_not_break_historical_sync(env):
    models = teamrun.complete_team_models({}, ["writing", "team:removed"], f=forge)
    assert set(models) == {"writing", "team:removed"}
    assert all(row["model"] == rt.TOP_MODELS["claude"] for row in models.values())


def test_real_record_tree_no_response_path_and_full_models_reach_analysis(env):
    rid, run = waiting_ceo(env)
    record = json.loads(Path(run["roundtable"]["path"]).read_bytes())
    assert record["request"]["prompt"].startswith(run["request"])
    assert "recordPath" not in record["response"] and Path(record["fusion_record_path"]).is_dir()
    models = [dict(team="team:video", engine="codex", model=rt.TOP_MODELS["codex"], why="完整建議"),
              dict(team="bot:scout", engine="claude", model=rt.TOP_MODELS["claude"], why="第二隊")]
    run["roundtable"]["conclusion"].update(groups=["team:video", "bot:scout"], team_models=models)
    text = teamrun.analyze_task_text(forge, run, teamrun.new_step("analyze", "analyze", "chief"))
    assert json.dumps(models, ensure_ascii=False) in text


@pytest.mark.parametrize("case", ["missing", "wrong_prompt", "outside", "ambiguous", "month_boundary", "session"])
def test_archive_search_window_identity_ambiguity_and_month_boundary(env, case):
    run = teamrun.start(forge, "chief", "需求", mode="roundtable")
    now = datetime.now().astimezone()
    if case == "month_boundary":
        now = now.replace(day=1, hour=0, minute=0, second=30)
    start_at, end_at = now.timestamp(), now.timestamp() + 30
    at = now - timedelta(seconds=40 if case == "month_boundary" else 0)
    root = env.records
    response = dict(final="本場結論")
    prompt = "本場題目"
    raw = dict(startedAt=at.isoformat(), prompt=prompt, final=response["final"])
    if case == "session":
        response["sessionId"] = raw["sessionId"] = "unique-session"
        raw["prompt"] = "session identity"
    if case == "wrong_prompt":
        raw["prompt"] = "另一場題目"
    if case == "outside":
        raw["startedAt"] = (now - timedelta(hours=1)).isoformat()
    if case != "missing":
        for suffix in ("A", "B") if case == "ambiguous" else ("A",):
            save(root / at.strftime("%Y-%m") / (at.strftime("%Y-%m-%d_%H%M_") + suffix) / "原始資料.json", raw)
    path, search = rt.find_record(run, response, prompt, start_at, end_at)
    found = case in ("month_boundary", "session")
    assert (path != "查無") == found
    assert search["records_root"] == str(root) and search["tolerance_seconds"] == 120
    if found:
        assert Path(path).is_dir()
    else:
        assert search["reason"] and path == "查無"
    if case == "month_boundary":
        assert len(search["months"]) == 2


def test_missing_archive_persisted_as_explicit_search_not_null(env, monkeypatch):
    monkeypatch.setattr(rt, "request_json", lambda path, body=None, timeout=10:
        dict(lineups=[copy.deepcopy(__import__("test_rt_roundtable").LINEUP)]) if path == "/lineups" else dict(final="完整結論"))
    _, run = waiting_ceo(env)
    record = json.loads(Path(run["roundtable"]["path"]).read_bytes())
    assert record["ok"] and record["fusion_record_path"] == "查無" and record["fusion_record_search"]["reason"]


def test_long_chief_prompt_keeps_rules_runs_pending_roster_and_latest_request():
    before = "RULES\n即時狀況：RUN_SNAPSHOT PENDING_SNAPSHOT ROSTER\n"
    messages = [dict(text="舊會話" * 10000), dict(text="LATEST_REQUEST")]
    after = "run_start team_models RULES_END"
    text = before + "會話最後 30 則：\n" + json.dumps(messages, ensure_ascii=False) + "\nRT 動作：" + after
    fitted = chief.fit_codex_prompt(text)
    assert fitted.startswith(before) and fitted.endswith(after) and "LATEST_REQUEST" in fitted and "舊會話" not in fitted
    too_large = text.replace(before, before + "不可裁剪快照" * 10000)
    with pytest.raises(ValueError, match="未裁剪快照"):
        chief.fit_codex_prompt(too_large)
