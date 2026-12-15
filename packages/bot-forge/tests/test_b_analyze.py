"""B：以假 8791、假時鐘驗證先分析再確認；全程離線。"""
import json

import pytest

import forge
import teamrun
from test_wu8a_teamrun import Env, TEAMS, BOT_IDS, block, chief_plan, item, team_plan, verb
from test_wo1_protocol import cli, timeline


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    return Env(tmp_path, monkeypatch)


def analysis(**changes):
    value = dict(groups=[dict(team="writing", why="需要介紹文"), dict(team="bot:scout", why="查資料")],
                 skip=[dict(team="team:video", why="暫時不做影片")], steps=4, max_tasks=8,
                 deliver_dir="新品介紹_20261020", questions=["需要英文版嗎？"])
    value.update(changes)
    return value


def start(env, **kw):
    code, result = verb(["run-start", "--stdin"], dict(kind="chief", request="介紹新品", confirm="RUN", **kw))
    assert code == 0, result
    return result["run_id"]


def read(rid):
    return teamrun.load_run(forge, rid)


def finish_step(env, rid, sid, body):
    st = teamrun.step_by_id(read(rid), sid)
    env.finish(st["job_id"], body)
    return teamrun.tick(forge)


def waiting(env, **kw):
    rid = start(env, **kw)
    teamrun.tick(forge)
    finish_step(env, rid, "analyze", block(analysis()))
    return rid


def resolve(rid, **kw):
    return verb(["gate-resolve", "--stdin"], dict(run_id=rid, gate="g_confirm", decision="approve", **kw))


def test_default_analysis_waits_for_confirmation_without_dispatching_plan(env):
    rid = start(env)
    initial = read(rid)
    assert [s["id"] for s in initial["steps"]] == ["analyze"]
    assert initial["deliver_dir"] == teamrun.default_deliver_dir(rid, forge)
    teamrun.tick(forge)
    assert len(env.calls) == 1 and env.calls[0].bot == "chief"
    prompt = env.calls[0].task
    assert all(s in prompt for s in ("只做分析", "worker-done", "team:writing", "scout", "max_tasks", "DELIVER_ROOT"))
    finish_step(env, rid, "analyze", block(analysis()))
    run = read(rid)
    assert run["dispatched"] == 1 and run["analysis"]["groups"][0]["team"] == "team:writing"
    assert run["analysis"]["task_id"] == run["steps"][0]["task_id"] and run["analysis"]["at"]
    assert teamrun.step_by_id(run, "g_confirm")["status"] == "waiting"
    assert teamrun.step_by_id(run, "plan") is None
    teamrun.tick(forge)
    assert len(env.calls) == 1
    events = [e for e in timeline(run_id=rid) if e["type"] == "analysis"]
    assert len(events) == 1 and events[0]["data"] == run["analysis"]
    assert events[0]["actor"] == dict(kind="chief", id="chief")
    code, view = verb(["run", "--stdin"], dict(run_id=rid))
    assert code == 0 and view["run"]["analysis"] == run["analysis"]
    assert teamrun.protocol_view(forge, rid)["steps"][-1]["status"] == "waiting"


def test_confirmation_default_directory_reads_current_settings(env):
    """舊 run 兩處都缺交付目錄時，確認仍要套目前設定的父資料夾。"""
    import settings
    from pathlib import PureWindowsPath
    rid = waiting(env)
    run = read(rid)
    run.pop("deliver_dir", None)
    run["analysis"].pop("deliver_dir", None)
    teamrun.save_run(forge, run)
    settings.apply(forge, "deliver", {"default_parent": "本期"}, settings.etag(forge, "deliver"))
    assert resolve(rid)[0] == 0
    assert PureWindowsPath(read(rid)["deliver_dir"]).parent == PureWindowsPath(teamrun.DELIVER_ROOT) / "本期"


def test_confirm_replace_groups_directory_answer_and_plan2(env):
    rid = waiting(env, deliver_dir="最初資料夾")
    assert read(rid)["deliver_dir"] == teamrun.validate_deliver_dir("最初資料夾")
    code, out = resolve(rid, groups=["writing", "bot:analyst"], deliver_dir="確認資料夾", answer="請附英文版", by="boss")
    assert code == 0, out
    run = read(rid)
    assert run["require"] == run["confirmed_groups"] == ["team:writing", "bot:analyst"]
    assert run["deliver_dir"] == teamrun.validate_deliver_dir("確認資料夾")
    ev = [e for e in timeline(run_id=rid) if e["type"] == "analysis_confirmed"][0]
    assert ev["data"] == dict(groups=run["require"], removed=["bot:scout"], added=["bot:analyst"],
                              deliver_dir=run["deliver_dir"], answer="請附英文版", team_models=run["team_models"])
    assert ev["actor"]["kind"] == "boss"
    teamrun.tick(forge)
    prompt = env.calls[-1].task
    assert all(s in prompt for s in ("Operator已確認的大群：team:writing、bot:analyst", "只准派這些，缺一不可",
                                    "Operator附註：請附英文版", run["deliver_dir"]))
    finish_step(env, rid, "plan", chief_plan([dict(id="a1", to="bot:scout", brief="多派的項目", depends_on=[])]))
    assert teamrun.step_by_id(read(rid), "plan2")["status"] == "pending"
    teamrun.tick(forge)
    assert "不在Operator確認清單" in env.calls[-1].task
    finish_step(env, rid, "plan2", chief_plan([dict(id="a1", to="team:writing", brief="文案", depends_on=[])]))
    assert {e["to"] for e in read(rid)["items"]} == {"team:writing", "bot:analyst"}


def test_invalid_analysis_gets_one_fix_then_fails(env):
    rid = start(env)
    teamrun.tick(forge)
    finish_step(env, rid, "analyze", block(analysis(steps=True)))
    assert teamrun.step_by_id(read(rid), "analyze2")["status"] == "pending"
    teamrun.tick(forge)
    job = list(env.jobs.values())[-1]
    assert job.step_id == "analyze2" and job.attach_texts and "修正分析" in job.ns.task
    finish_step(env, rid, "analyze2", "沒有 JSON")
    assert teamrun.step_by_id(read(rid), "analyze2")["status"] == "failed"
    teamrun.tick(forge)
    assert read(rid)["status"] == "paused" and read(rid)["dispatched"] == 2
    assert not any(s["id"] in ("plan", "g_confirm") for s in read(rid)["steps"])


def test_corrected_analysis_can_pass(env):
    rid = start(env)
    teamrun.tick(forge)
    finish_step(env, rid, "analyze", "沒有 JSON")
    teamrun.tick(forge)
    finish_step(env, rid, "analyze2", block(analysis()))
    assert read(rid)["analysis"]["task_id"] == teamrun.step_by_id(read(rid), "analyze2")["task_id"]
    assert teamrun.step_by_id(read(rid), "g_confirm")["status"] == "waiting"


@pytest.mark.parametrize("included,skipped", [("writing", "team:writing"), ("team:writing", "writing"),
                                             ("bot:scout", "bot:scout")])
def test_groups_skip_overlap_is_normalized_and_rejected(included, skipped):
    obj, errors = teamrun.validate_analysis(json.dumps(analysis(
        groups=[dict(team=included, why="需要")], skip=[dict(team=skipped, why="不需要")])), TEAMS, BOT_IDS)
    assert obj is None and any("groups 與 skip 不得重疊" in e for e in errors)


def test_overlapping_analysis_uses_existing_analyze2_and_can_recover(env):
    rid = start(env)
    teamrun.tick(forge)
    finish_step(env, rid, "analyze", block(analysis(skip=[dict(team="team:writing", why="不需要")])))
    run = read(rid)
    fix = teamrun.step_by_id(run, "analyze2")
    assert fix["status"] == "pending" and any("不得重疊" in e for e in fix["fix_errors"])
    assert teamrun.step_by_id(run, "g_confirm") is None and teamrun.step_by_id(run, "plan") is None
    teamrun.tick(forge)
    assert "groups 與 skip 不得重疊" in env.calls[-1].task
    finish_step(env, rid, "analyze2", block(analysis()))
    assert teamrun.step_by_id(read(rid), "g_confirm")["status"] == "waiting"


@pytest.mark.parametrize("explicit", [None, "指定建議資料夾"])
def test_analysis_and_fix_prompts_prohibit_deliverable_writes(env, monkeypatch, explicit):
    def forbidden_rule(run):
        pytest.fail("分析階段不得沿用 deliver_rule")
    monkeypatch.setattr(teamrun, "deliver_rule", forbidden_rule)
    rid = start(env, **(dict(deliver_dir=explicit) if explicit else {}))
    teamrun.tick(forge)
    first = env.calls[-1].task
    finish_step(env, rid, "analyze", "沒有 JSON")
    teamrun.tick(forge)
    for prompt in (first, env.calls[-1].task):
        assert "不得建立或寫入成品資料夾" in prompt
        assert "deliverables 底下一律不碰" in prompt
        assert "分析只寫在本工單結果檔與工作目錄" in prompt
        assert "deliver_dir 只是「建議的資料夾名」" in prompt
        assert "成品存放位置" not in prompt
        assert (explicit or rid.removeprefix("run_")) in prompt
    assert "修正分析" in env.calls[-1].task


@pytest.mark.parametrize("entry", ["json", "cli"])
@pytest.mark.parametrize("kind", ["chief", "team", "confirmed"])
def test_gate_create_rejects_reserved_name_without_run_changes(env, monkeypatch, entry, kind):
    rid = (waiting(env) if kind == "confirmed" else
           teamrun.start(forge, kind, "需求", **(dict(team="video") if kind == "team" else
                                               dict(analyze=False)))["run_id"])
    before = teamrun.run_file(forge, rid).read_bytes()
    events = timeline(run_id=rid)
    if entry == "json":
        code, out = verb(["gate-create", "--stdin"], dict(run_id=rid, gate="g_confirm", question="確認"))
    else:
        code, out = cli(monkeypatch, "gate-create", "--run", rid, "--id", "g_confirm", "--question", "確認")
    assert code == 2 and out["code"] == "BAD_ARG" and "保留名" in out["message"]
    assert teamrun.run_file(forge, rid).read_bytes() == before and timeline(run_id=rid) == events


@pytest.mark.parametrize("kind", ["chief", "team"])
def test_plan_gates_reject_reserved_name_and_request_plan2(env, kind):
    rid = teamrun.start(forge, kind, "需求", **(dict(team="video") if kind == "team" else
                                           dict(analyze=False)))["run_id"]
    teamrun.tick(forge)
    plan = (dict(items=[item("i1", "footage")], integrate="整合") if kind == "team" else
            dict(assignments=[dict(id="i1", to="bot:scout", brief="查資料", depends_on=[])], integrate="整合"))
    plan["gates"] = [dict(id="g_confirm", question="確認", before=["i1"])]
    gates, errors = teamrun.validate_plan_gates(json.dumps(plan), ["i1"])
    assert gates == [] and any("BAD_ARG" in e and "保留名" in e for e in errors)
    finish_step(env, rid, "plan", block(plan))
    run = read(rid)
    assert teamrun.step_by_id(run, "g_confirm") is None and run["items"] is None
    assert any("BAD_ARG" in e and "保留名" in e for e in teamrun.step_by_id(run, "plan2")["fix_errors"])


def test_generated_gate_ids_skip_existing_gates_and_reserved_name(env):
    rid = waiting(env)
    assert resolve(rid)[0] == 0
    first = teamrun.gate_create(forge, rid, "確認一", before=["plan"])
    second = teamrun.gate_create(forge, rid, "確認二", before=["plan"])
    assert [first["gate"], second["gate"]] == ["g1", "g2"]
    gates, errors = teamrun.validate_plan_gates(json.dumps(dict(gates=[dict(question="確認", before=["i1"])])),
                                               ["i1"], [s["id"] for s in read(rid)["steps"]])
    assert not errors and gates[0]["id"] == "g3"
    assert sum(s["id"] == "g_confirm" for s in read(rid)["steps"]) == 1


@pytest.mark.parametrize("value", ["..", "a/../b", teamrun.DELIVER_ROOT, teamrun.DELIVER_ROOT + "\\",
                                    r"C:\其他資料夾", teamrun.DELIVER_ROOT + r"外\作品", "a?b", "a:b",
                                    "a<b", "a>b", 'a"b', "a|b", "a*b", "a\nb", "a\x00b", "a\x7fb",
                                    "", "a" * 81, None, 42, r"\作品", r"F:作品"])
def test_invalid_deliver_dir_rejected_before_writes(env, value):
    code, out = verb(["run-start", "--stdin"], dict(kind="chief", request="需求", confirm="RUN", deliver_dir=value))
    assert code == 2 and out["code"] == "BAD_ARG", out
    assert teamrun.run_ids(forge) == [] and not env.calls


@pytest.mark.parametrize("value", ["../外面", teamrun.DELIVER_ROOT, r"C:\外面", "a?b", None])
def test_gate_invalid_directory_leaves_gate_untouched(env, value):
    rid = waiting(env)
    before = teamrun.run_file(forge, rid).read_bytes()
    code, out = resolve(rid, deliver_dir=value)
    assert code == 2 and out["code"] == "BAD_ARG"
    assert teamrun.run_file(forge, rid).read_bytes() == before


@pytest.mark.parametrize("changes", [dict(groups=[]), dict(groups=[dict(team="writing", why="")]),
    dict(groups=[dict(team="writing", why="長" * 201)]), dict(groups=[dict(team="missing", why="原因")]),
    dict(groups=[dict(team="bot:chief", why="自己")]), dict(groups=[1]),
    dict(groups=[dict(team="writing", why="原因")] * 2), dict(groups=[dict(team="writing", why="原因")] * 5),
    dict(skip=[dict(team="video", why="原因")] * 9), dict(skip=[dict(team="missing", why="原因")]),
    dict(steps=0), dict(steps=16), dict(steps=1.0), dict(max_tasks=0), dict(max_tasks=16),
    dict(max_tasks=True), dict(questions=["問"] * 6), dict(questions=["問" * 201]), dict(questions=[1])])
def test_analysis_validation(changes):
    obj, errors = teamrun.validate_analysis(json.dumps(analysis(**changes)), TEAMS, BOT_IDS)
    assert obj is None and errors


@pytest.mark.parametrize("raw", [None, "[]", "{", " " * (teamrun.PLAN_JSON_MAX + 1), "{}"])
def test_analysis_missing_or_oversized_json(raw):
    assert teamrun.validate_analysis(raw, TEAMS, BOT_IDS)[1]


@pytest.mark.parametrize("explicit,suggested,expected", [
    (None, "建議資料夾", "建議資料夾"), ("啟動資料夾", "建議資料夾", "啟動資料夾"),
    (None, "../不合格", None), (None, None, None)])
def test_directory_priority_and_invalid_suggestion_is_ignored(env, explicit, suggested, expected):
    rid = start(env, **(dict(deliver_dir=explicit) if explicit else {}))
    teamrun.tick(forge)
    obj = analysis(deliver_dir=suggested)
    finish_step(env, rid, "analyze", block(obj))
    assert read(rid)["deliver_dir"] == (teamrun.validate_deliver_dir(expected) if expected else teamrun.default_deliver_dir(rid, forge))
    assert resolve(rid)[0] == 0
    assert read(rid)["confirmed_groups"] == ["team:writing", "bot:scout"]


@pytest.mark.parametrize("name", ["文案", "文案.", "文案 "])
def test_absolute_nested_directory(name):
    value = teamrun.DELIVER_ROOT.lower().replace("\\", "/") + "/作品/" + name
    assert teamrun.validate_deliver_dir(value) == teamrun.DELIVER_ROOT + "\\作品\\" + name


def test_no_analyze_and_team_keep_direct_plan(env):
    rid = start(env, analyze=False)
    env.plans["chief"] = [chief_plan([dict(id="a1", to="bot:scout", brief="查資料", depends_on=[])])]
    assert read(rid)["steps"][0]["id"] == "plan"
    teamrun.tick(forge)
    env.cycle()
    assert read(rid)["items"] and "analysis" not in read(rid)
    code, out = verb(["run-start", "--stdin"], dict(kind="team", team="video", request="剪輯", confirm="RUN"))
    assert code == 0 and read(out["run_id"])["steps"][0]["id"] == "plan"
    code, out = verb(["run-start", "--stdin"], dict(kind="team", team="video", request="剪輯", confirm="RUN", analyze=True))
    assert code == 2 and out["code"] == "BAD_ARG"


@pytest.mark.parametrize("value", [None, "true", 1, []])
def test_analyze_requires_boolean(env, value):
    code, out = verb(["run-start", "--stdin"], dict(kind="chief", request="需求", confirm="RUN", analyze=value))
    assert code == 2 and out["code"] == "BAD_ARG" and not teamrun.run_ids(forge)


@pytest.mark.parametrize("extra", [dict(groups=["writing"]), dict(deliver_dir="資料夾"), dict(groups=None)])
def test_extra_fields_only_for_confirmation_gate(env, extra):
    run = teamrun.start(forge, "team", "需求", team="video")
    teamrun.gate_create(forge, run["run_id"], "確認", before=["plan"], gate_id="g1")
    code, out = verb(["gate-resolve", "--stdin"], dict(run_id=run["run_id"], gate="g1", decision="approve", **extra))
    assert code == 2 and out["code"] == "BAD_ARG"


@pytest.mark.parametrize("groups", [[], ["writing", "team:writing"], ["bot:missing"], ["video"] * 5, None, "writing"])
def test_invalid_confirmation_groups_are_atomic(env, groups):
    rid = waiting(env)
    before = teamrun.run_file(forge, rid).read_bytes()
    code, out = resolve(rid, groups=groups)
    assert code == 2 and out["code"] == "BAD_ARG"
    assert teamrun.run_file(forge, rid).read_bytes() == before


def test_gate_retry_request_replay_and_pending_recovery_do_not_repeat_events(env):
    rid = waiting(env)
    kw = dict(groups=["video", "bot:analyst"], deliver_dir="重送資料夾", retry_request="b-confirm-replay")
    code, first = resolve(rid, **kw)
    assert code == 0, first
    before = teamrun.run_file(forge, rid).read_bytes()
    events = timeline(run_id=rid)
    code, replay = resolve(rid, **kw)
    assert code == 0 and replay["replayed"] and replay["audit_id"] == first["audit_id"], replay
    assert teamrun.run_file(forge, rid).read_bytes() == before and timeline(run_id=rid) == events
    code, conflict = resolve(rid, **dict(kw, groups=["writing"]))
    assert code == 2 and conflict["code"] == "RETRY_REQUEST_CONFLICT"
    recovered = teamrun.gate_resolve(forge, rid, "g_confirm", "approve", groups=kw["groups"],
                                    deliver_dir=kw["deliver_dir"], retry_request=kw["retry_request"])
    assert recovered["ok"] and teamrun.run_file(forge, rid).read_bytes() == before
    assert timeline(run_id=rid) == events


def test_reject_fails_gate_and_pauses_without_plan(env):
    rid = waiting(env)
    code, out = verb(["gate-resolve", "--stdin"], dict(run_id=rid, gate="g_confirm", decision="reject", answer="不要做"))
    assert code == 0 and out["status"] == "failed"
    teamrun.tick(forge)
    assert read(rid)["status"] == "paused" and teamrun.step_by_id(read(rid), "plan") is None
    assert not any(e["type"] == "analysis_confirmed" for e in timeline(run_id=rid))


def test_child_run_inherits_directory_and_all_prompts_use_full_path(env):
    rid = waiting(env)
    assert resolve(rid, groups=["video"], deliver_dir="專案成品")[0] == 0
    teamrun.tick(forge)
    finish_step(env, rid, "plan", chief_plan([dict(id="a1", to="team:video", brief="剪片", depends_on=[])]))
    teamrun.tick(forge)
    child = read(teamrun.step_by_id(read(rid), "a1")["child_run"])
    assert child["deliver_dir"] == read(rid)["deliver_dir"]
    env.plans["editor"] = [team_plan([item("i1", "footage")])]
    env.run_until(rid, "done")
    assert all(read(rid)["deliver_dir"] in c.task for c in env.calls[1:])


def test_legacy_run_without_new_fields_advances(env):
    run = teamrun.start(forge, "chief", "舊需求", analyze=False)
    for key in ("analyze", "analysis", "deliver_dir", "deliver_dir_explicit", "confirmed_groups"):
        run.pop(key, None)
    teamrun.save_run(forge, run)
    env.plans["chief"] = [chief_plan([dict(id="a1", to="bot:scout", brief="查資料", depends_on=[])])]
    env.run_until(run["run_id"], "done")
    assert "analysis" not in read(run["run_id"]) and "deliver_dir" not in read(run["run_id"])


def test_cli_start_and_gate_share_json_implementation(env, monkeypatch):
    code, out = cli(monkeypatch, "run-start", "--kind", "chief", "--request", "需求", "--confirm", "RUN",
                    "--no-analyze", "--deliver-dir", "命令列成品")
    assert code == 0 and read(out["run_id"])["steps"][0]["id"] == "plan"
    teamrun.control(forge, out["run_id"], "pause")
    rid = waiting(env)
    argv = ("gate-resolve", "--run", rid, "--gate", "g_confirm", "--decision", "approve", "--groups", "writing",
            "bot:analyst", "--deliver-dir", "命令列確認", "--by", "輪值主任", "--retry-request", "b-cli-replay")
    assert cli(monkeypatch, *argv)[0] == 0
    assert cli(monkeypatch, *argv)[1]["replayed"]
    assert read(rid)["require"] == ["team:writing", "bot:analyst"]
    ev = [e for e in timeline(run_id=rid) if e["type"] == "analysis_confirmed"][0]
    assert ev["actor"] == dict(kind="ceo", id="輪值主任")
