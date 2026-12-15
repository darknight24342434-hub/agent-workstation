"""D 主 CEO 對話席：假 8791、假時鐘、假引擎；不送真工單、不啟動程序。"""
import io
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import chief
import forge
import forge_json as fj
import protocol
import statestore
import teamrun
import test_wu8a_teamrun as fake_teamrun
from test_b_analyze import analysis, waiting
from test_wu8a_teamrun import Env, block, verb
from test_wo1_protocol import cli, timeline

REAL_ENGINE = chief.call_engine


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    # 沿用既有假 8791，只建立本檔會用到的 bot；不改共用測試的清單。
    with monkeypatch.context() as setup:
        setup.setattr(fake_teamrun, "BOT_IDS", ["chief", "editor", "scout"])
        value = Env(tmp_path, monkeypatch)
    value.spawns = []
    monkeypatch.setattr(forge, "chief_spawn", lambda f, tid: value.spawns.append(tid), raising=False)
    monkeypatch.setattr(chief, "call_engine", lambda text, model: (0, block(dict(reply="收到。", actions=[]))))
    (forge.BOTS / "chief" / "chat_skill.md").write_bytes(
        (Path(chief.__file__).parent / "bots" / "chief" / "chat_skill.md").read_bytes())
    return value


def say(text="請介紹新品", **kw):
    return verb(["chief-say", "--stdin"], dict(text=text, **kw))


def view(**kw):
    code, result = verb(["chief-log", "--stdin"], kw)
    assert code == 0, result
    return result


def turn_record(tid):
    return fj.read_json(chief.turn_dir(forge, tid) / "turn.json")


def run_turn(env, monkeypatch, actions=(), reply="我先處理。"):
    monkeypatch.setattr(chief, "call_engine", lambda text, model: (0, block(dict(reply=reply, actions=list(actions)))))
    code, result = say()
    assert code == 0, result
    chief.worker(forge, result["turn_id"])
    return result, turn_record(result["turn_id"])


@pytest.mark.parametrize("payload", [dict(text=""), dict(text=" \n"), dict(text="長" * 4001),
    dict(text="好", shell="bad"), dict(text="好", shell=2), dict(text="好", surprise=True)])
def test_say_validation(env, payload):
    code, result = verb(["chief-say", "--stdin"], payload)
    assert code == 2 and result["code"] == "BAD_ARG"
    assert not env.spawns and not (chief.home(forge) / "conversation.jsonl").exists()


def test_say_seq_queue_retry_and_audit(env):
    code, first = say("第一句", retry_request="d-say")
    assert code == 0 and first["mode"] == "turn" and len(env.spawns) == 1
    code, replay = say("第一句", retry_request="d-say")
    assert code == 0 and replay["replayed"] and replay["msg_id"] == first["msg_id"]
    code, queued = say("第二句", shell="orca")
    assert code == 0 and queued["mode"] == "queued" and queued["seq"] == first["seq"] + 1
    assert len(env.spawns) == 1
    result = view()
    assert result["turn"]["status"] == "thinking" and result["turn"]["queued"]
    assert [m["shell"] for m in result["messages"]] == ["cli", "orca"]
    audits = [r for r in chief.rows(forge.CEO_LOG) if r["action"] == "chief-say"]
    assert len(audits) == 2 and audits[0]["length"] == 3 and "text" not in audits[0]
    chief.worker(forge, first["turn_id"])
    messages = view()["messages"]
    assert [m["kind"] for m in messages] == ["text"] * 4
    assert len({m["turn_id"] for m in messages if m["role"] == "chief"}) == 2
    assert turn_record(first["turn_id"])["boss_msg_ids"] == [first["msg_id"]]
    assert messages[-1]["reply_to"] == queued["msg_id"]


def test_worker_chain_limit_three(env, monkeypatch):
    calls = []
    def engine(text, model):
        calls.append(text)
        assert say("又想到一件事")[1]["mode"] == "queued"
        return 0, block(dict(reply="收到", actions=[]))
    monkeypatch.setattr(chief, "call_engine", engine)
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    assert len(calls) == 3 and len(env.spawns) == 2
    assert view()["turn"]["status"] == "thinking"
    assert view()["turn"]["turn_id"] == env.spawns[-1]
    assert not view()["turn"]["queued"]
    assert len([m for m in view()["messages"] if m["role"] == "chief"]) == 3


def test_run_start_forces_analysis_and_actions_precede_text(env, monkeypatch):
    out, record = run_turn(env, monkeypatch, [dict(type="run_start", request="寫介紹", analyze=False)])
    run = teamrun.load_run(forge, record["results"][0]["run_id"])
    assert run["kind"] == "chief" and run["analyze"] is True and run["steps"][0]["id"] == "analyze"
    messages = view()["messages"]
    assert [m["kind"] for m in messages] == ["text", "action", "text"]
    assert messages[1]["data"]["ok"] and messages[-1]["actions"] == record["summaries"]
    assert messages[-1]["actions"][0]["type"] == "run_start" and messages[-1]["actions"][0]["ok"]
    prompt = fj.read_text(chief.turn_dir(forge, out["turn_id"]) / "prompt.md")
    assert all(s in prompt for s in ("主 CEO 對話技能", "會話最後 30 則", "可派的隊", "pending"))
    assert not env.calls


def test_three_active_runs_refuses_start_but_other_actions_continue(env, monkeypatch):
    runs = [teamrun.start(forge, "chief", "需求") for _ in range(3)]
    _, record = run_turn(env, monkeypatch, [dict(type="run_start", request="第四個"),
                                           dict(type="pause", run_id=runs[0]["run_id"])])
    assert [r["ok"] for r in record["results"]] == [False, True]
    assert len(teamrun.run_ids(forge)) == 3 and teamrun.load_run(forge, runs[0]["run_id"])["status"] == "paused"


def test_only_one_run_start_each_turn(env, monkeypatch):
    _, record = run_turn(env, monkeypatch, [dict(type="run_start", request="第一個"), dict(type="run_start", request="第二個")])
    assert [r["ok"] for r in record["results"]] == [True, False]
    assert len(teamrun.run_ids(forge)) == 1


def test_confirm_groups_directory_and_missing_gate(env, monkeypatch):
    rid = waiting(env)
    _, record = run_turn(env, monkeypatch, [dict(type="confirm", run_id=rid, groups=["writing"],
                                              deliver_dir="確認成品", answer="附英文"),
                                           dict(type="gate", run_id=rid, gate="g999", decision="approve")])
    assert [r["ok"] for r in record["results"]] == [True, False]
    run = teamrun.load_run(forge, rid)
    assert run["confirmed_groups"] == ["team:writing"]
    assert run["deliver_dir"] == teamrun.validate_deliver_dir("確認成品")
    events = [e for e in timeline(run_id=rid) if e["type"] == "analysis_confirmed"]
    assert len(events) == 1 and events[0]["actor"]["kind"] == "boss"
    assert "team:writing" in view()["messages"][-2]["text"] or "team:writing" in view()["messages"][-3]["text"]


def question(env):
    tid = "task_20261015_080001_scout"
    d = forge.TASKS / tid
    d.mkdir(parents=True)
    chief.write_json(d / "job_ref.json", dict(task_id=tid, bot_id="scout", state="accepted"))
    result = protocol.ask(forge, tid, "要英文嗎？", options=["是", "否"], wait=0)
    assert result["status"] == "pending"
    return tid


def test_reply_pending_gate_reject_needs_answer_and_disallowed_actions(env, monkeypatch):
    tid = question(env)
    rid = teamrun.start(forge, "chief", "需求")["run_id"]
    teamrun.gate_create(forge, rid, "要繼續嗎", before=["analyze"], gate_id="g1")
    _, record = run_turn(env, monkeypatch, [dict(type="reply", task_id=tid, question_id="q1", answer="是"),
                                           dict(type="gate", run_id=rid, gate="g1", decision="reject"),
                                           dict(type="retry", run_id=rid)])
    assert [r["ok"] for r in record["results"]] == [True, False, False]
    assert not protocol.pending_questions(forge.TASKS / tid)
    assert protocol.protocol_state(forge.TASKS / tid)["questions"][0]["resolution"]["by"] == "boss"
    assert not chief.execute(forge, dict(type="add", run_id=rid), "d-add")["ok"]
    assert teamrun.step_by_id(teamrun.load_run(forge, rid), "g1")["status"] == "waiting"


def test_worker_recovery_after_action_before_message_does_not_repeat(env, monkeypatch):
    monkeypatch.setattr(chief, "call_engine", lambda text, model: (0, block(dict(reply="已安排分析", actions=[
        dict(type="run_start", request="介紹新品")]))))
    tid = say()[1]["turn_id"]
    original = chief.action_message
    class Interrupted(BaseException):
        pass
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise Interrupted()
    monkeypatch.setattr(chief, "action_message", interrupt)
    with pytest.raises(Interrupted):
        chief.worker(forge, tid)
    assert len(teamrun.run_ids(forge)) == 1
    monkeypatch.setattr(chief, "action_message", original)
    chief.worker(forge, tid)
    before = (chief.home(forge) / "conversation.jsonl").read_bytes()
    chief.worker(forge, tid)
    assert len(teamrun.run_ids(forge)) == 1
    assert (chief.home(forge) / "conversation.jsonl").read_bytes() == before
    assert [m["kind"] for m in view()["messages"]] == ["text", "action", "text"]


def test_worker_recovers_completed_action_ledger_before_turn_result(env, monkeypatch):
    tid = say()[1]["turn_id"]
    action = dict(type="run_start", request="介紹新品", analyze=False)
    first = chief.execute(forge, action, "chief:%s:1" % tid)
    assert first["ok"]
    record = turn_record(tid)
    record.update(reply="已安排", actions=[action])
    chief.write_json(chief.turn_dir(forge, tid) / "turn.json", record)
    chief.worker(forge, tid)
    assert len(teamrun.run_ids(forge)) == 1 and turn_record(tid)["results"][0]["replayed"]


@pytest.mark.parametrize("raw", ["普通回覆" + "長" * 2100 + "\n```python\nprint(1)\n```\n",
    '```json\n{"reply":"好","actions":[1,2,3,4]}\n```', "```json\n不是 JSON\n```\n原文"])
def test_parse_error_falls_back_without_actions(env, monkeypatch, raw):
    monkeypatch.setattr(chief, "call_engine", lambda text, model: (0, raw))
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    record = turn_record(tid)
    m = view()["messages"][-1]
    assert record["parse_error"] and record["actions"] == [] and m["actions"] == []
    assert len(m["text"]) <= 2000 and "```" not in m["text"] and "print(1)" not in m["text"]


@pytest.mark.parametrize("failure", ["timeout", "nonzero", "missing"])
def test_engine_failure_clears_turn(env, monkeypatch, failure):
    def engine(text, model):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("假引擎", 300)
        if failure == "missing":
            raise FileNotFoundError("查無執行檔")
        return 5, "沒有完成"
    monkeypatch.setattr(chief, "call_engine", engine)
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    result = view()
    assert result["turn"]["status"] == "idle"
    assert result["messages"][-1]["role"] == "system" and result["messages"][-1]["kind"] == "error"
    assert "請再說一次" in result["messages"][-1]["text"] and turn_record(tid)["status"] == "failed"


@pytest.mark.parametrize("entry", ["say", "log"])
def test_thinking_expires_after_600_seconds(env, monkeypatch, fixed_now, entry):
    tid = say()[1]["turn_id"]
    monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
    if entry == "say":
        assert say("再說一次")[1]["mode"] == "turn"
    else:
        assert view()["turn"]["status"] == "idle"
    assert turn_record(tid)["status"] == "failed"
    assert len([m for m in view()["messages"] if m["kind"] == "error"]) == 1


@pytest.mark.parametrize("changes,expected", [(dict(model="Claude-FABLE-test"), "Fable"),
                                            (dict(engine="codex"), "codex 最高模型")])
def test_profile_engine_model_policy(env, monkeypatch, changes, expected):
    p = fj.load_profile(forge, "chief")
    p.update(changes)
    chief.write_json(forge.BOTS / "chief" / "profile.json", p)
    def forbidden(*args):
        pytest.fail("不合規設定不得呼叫引擎")
    monkeypatch.setattr(chief, "call_engine", forbidden)
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    assert expected in view()["messages"][-1]["text"] and view()["turn"]["status"] == "idle"


@pytest.mark.parametrize("count", [0, 1, 2])
def test_fast_confirmation_requires_exactly_one(env, count):
    rids = [waiting(env) for _ in range(count)]
    _, result = say("好。")
    if count == 1:
        assert result["mode"] == "fast_confirm" and result["run_id"] == rids[0] and not env.spawns
        run = teamrun.load_run(forge, rids[0])
        assert run["confirmed_groups"] == ["team:writing", "bot:scout"]
        assert view()["messages"][-1]["kind"] == "action" and "成品資料夾" in view()["messages"][-1]["text"]
    else:
        assert result["mode"] == "turn" and len(env.spawns) == 1


def test_sync_first_enable_skips_history_then_new_runs_start_at_zero(env):
    rid = teamrun.start(forge, "chief", "舊需求")["run_id"]
    protocol.append_event(forge, "analysis", run_id=rid, data=analysis())
    chief.sync(forge)
    assert view()["messages"] == []
    rid2 = teamrun.start(forge, "chief", "新需求")["run_id"]
    protocol.append_event(forge, "analysis", run_id=rid2, data=analysis())
    chief.sync(forge)
    result = view()
    assert [m["kind"] for m in result["messages"]] == ["analysis", "confirm_request"]
    assert all(m["run_id"] == rid2 for m in result["messages"])
    assert result["messages"][0]["data"]["steps"] == 4


def test_sync_event_mapping_child_ids_and_reentry(env):
    chief.sync(forge)
    parent = teamrun.start(forge, "chief", "需求")
    with teamrun.run_lock(forge):
        child = teamrun.create_run(forge, "team", "子需求", team="video",
                                   parent=dict(run_id=parent["run_id"], step="a1"))
    rid = child["run_id"]
    for kind, data in [("analysis", analysis()), ("gate_created", dict(gate_id="g_confirm")),
        ("gate_created", dict(gate_id="g1", options=["是", "否"])),
        ("question", dict(question_id="q1", options=["是"])),
        ("step_failed", dict(status="失敗", qc_status="兩驗不過")),
        ("run_paused", dict(kind="auto")), ("run_paused", dict(kind="boss")),
        ("run_done", dict(final_result="成果.md")), ("run_start", {})]:
        protocol.append_event(forge, kind, run_id=rid, task_id="task_20261015_080001_scout", step_id="i1",
                              who=protocol.actor("bot", "scout"), text="問題或原因\n第二行", data=data)
    chief.sync(forge)
    first = view()
    assert [m["kind"] for m in first["messages"]] == ["analysis", "confirm_request", "gate", "question",
                                                                   "step_failed", "run_paused", "run_done"]
    assert all(m["run_id"] == rid and m["root_run_id"] == parent["run_id"] for m in first["messages"])
    assert all(m["ref"]["event_id"] for m in first["messages"])
    assert first["messages"][2]["data"] == dict(gate_id="g1", options=["是", "否"])
    chief.sync(forge)
    assert view()["messages"] == first["messages"]


def test_sync_message_append_before_state_save_recovery(env, monkeypatch):
    chief.sync(forge)
    rid = teamrun.start(forge, "chief", "需求")["run_id"]
    protocol.append_event(forge, "analysis", run_id=rid, data=analysis())
    original = chief.save
    monkeypatch.setattr(chief, "save", lambda *args: (_ for _ in ()).throw(OSError("假寫入失敗")))
    with pytest.raises(OSError):
        chief.sync(forge)
    monkeypatch.setattr(chief, "save", original)
    chief.sync(forge)
    messages = view()["messages"]
    assert [m["seq"] for m in messages] == [1, 2]
    assert len(messages) == 2


def test_tick_hook_runs_after_unlock_and_is_best_effort(env, monkeypatch):
    def broken(f):
        with teamrun.run_lock(f, timeout=0):
            pass
        raise ValueError("假推送失敗")
    monkeypatch.setattr(chief, "sync", broken)
    report = teamrun.tick(forge)
    assert not report["busy"] and "主 CEO 事件推送失敗：ValueError" in report["errors"]


@pytest.mark.parametrize("limit", [0, 501, -1, True, "多"])
def test_log_bad_limit(env, limit):
    code, result = verb(["chief-log", "--stdin"], dict(limit=limit))
    assert code == 2 and result["code"] == "BAD_ARG"


def test_log_since_last_limit_and_live_pending(env):
    say("一")
    say("二")
    say("三")
    assert [m["text"] for m in view(since=1, limit=1)["messages"]] == ["三"]
    assert view(since=999)["messages"] == [] and view()["last_seq"] == 3
    rid = waiting(env)
    other = teamrun.start(forge, "team", "另一個需求", team="video")["run_id"]
    teamrun.gate_create(forge, other, "要執行嗎", before=["plan"], gate_id="g1", options=["是"])
    tid = question(env)
    p = view()["pending"]
    assert p["confirms"][0]["run_id"] == rid and p["confirms"][0]["questions"]
    assert p["gates"][0]["gate_id"] == "g1" and p["questions"][0]["task_id"] == tid
    protocol.reply(forge, tid, "q1", "是")
    teamrun.gate_resolve(forge, other, "g1", "approve")
    teamrun.gate_resolve(forge, rid, "g_confirm", "approve")
    assert view()["pending"] == dict(confirms=[], gates=[], questions=[])


def test_cli_say_same_json_receipt_and_log_same_messages(env, monkeypatch, capsys):
    code, first = cli(monkeypatch, "chief", "say", "第一句", "--shell", "desktop", "--retry-request", "d-cli")
    code2, replay = say("第一句", shell="desktop", retry_request="d-cli")
    assert code == code2 == 0 and replay["msg_id"] == first["msg_id"] and replay["mode"] == first["mode"]
    expected = view()["messages"]
    monkeypatch.setattr(sys, "argv", ["forge.py", "chief", "log", "--since", "0", "--limit", "2"])
    assert forge.main() == 0
    output = capsys.readouterr().out
    assert output == "".join("[%s] %s Operator：%s\n" % (m["seq"], m["ts"], m["text"]) for m in expected)


def test_log_follow_reads_new_messages_until_interrupt(env, monkeypatch, capsys):
    say("第一句")
    calls = []
    def sleep(seconds):
        calls.append(seconds)
        if len(calls) == 1:
            say("第二句")
        else:
            raise KeyboardInterrupt()
    monkeypatch.setattr(forge.time, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["forge.py", "chief", "log", "--follow"])
    assert forge.main() == 0
    output = capsys.readouterr().out
    assert output.count("第一句") == output.count("第二句") == 1 and calls == [3, 3]


def test_spawn_and_engine_command_are_hidden_without_tools(env, monkeypatch):
    monkeypatch.delattr(forge, "chief_spawn")
    monkeypatch.delenv("MYBOTS_CHIEF_SPAWN", raising=False)
    monkeypatch.setattr(chief.toolpath, "resolve", lambda name: Path("X:/假工具") / name)
    calls = []
    monkeypatch.setattr(chief.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    chief.spawn(forge, "ct_20261020_010203_abcdef")
    argv, kw = calls[0]
    assert argv[0].endswith("pythonw") and argv[1] == "-I" and argv[2].endswith("hiddenrun")
    assert "chief-turn" in argv and kw["creationflags"] == chief.CREATE_NO_WINDOW
    assert all(kw[k] == subprocess.DEVNULL for k in ("stdin", "stdout", "stderr"))
    communications = []
    class Process:
        returncode = 0
        def communicate(self, **kw):
            communications.append(kw)
            return "假回覆", ""
    def fake_popen(argv, **kw):
        calls.append((argv, kw))
        return Process()
    monkeypatch.setattr(chief.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(chief, "call_engine", REAL_ENGINE)
    monkeypatch.setenv("LOCALAPPDATA", str(env.tmp / "localappdata"))
    assert chief.call_engine("提示全文", "測試模型") == (0, "假回覆")
    argv, kw = calls[-1]
    assert argv[1:] == ["-p", "--model", "測試模型", "--max-turns", "1", "--tools", "",
                       "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence", "--disable-slash-commands"]
    assert "提示全文" not in argv and "--bare" not in argv
    assert Path(kw["cwd"]) == env.tmp / "localappdata" / "MyBots" / "chief_cwd"
    assert communications == [dict(input="提示全文", timeout=300)]


def test_sync_lock_busy_skips_without_error(env):
    with chief.lock(forge):
        chief.sync(forge)
    assert not (chief.home(forge) / "state.json").exists()


def test_log_lock_busy_returns_snapshot_without_writes(env):
    say("先留一句")
    before = (chief.home(forge) / "state.json").read_bytes()
    with chief.lock(forge):
        result = view()
    assert result["messages"][-1]["text"] == "先留一句"
    assert (chief.home(forge) / "state.json").read_bytes() == before


def test_message_text_has_hard_4000_limit(env):
    with chief.lock(forge):
        s = chief.state(forge)
        m = chief.message(forge, s, "system", "error", "長" * 5000)
        chief.save(forge, s)
    assert len(m["text"]) == 4000 and m["text"].endswith("…（已截斷）")


def test_failure_with_queued_message_continues_in_same_worker(env, monkeypatch):
    calls = []
    def engine(text, model):
        calls.append(text)
        if len(calls) == 1:
            say("再處理這句")
            raise subprocess.TimeoutExpired("假引擎", 300)
        return 0, block(dict(reply="已收到後一句", actions=[]))
    monkeypatch.setattr(chief, "call_engine", engine)
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    assert len(calls) == 2 and view()["turn"]["status"] == "idle"
    assert view()["messages"][-1]["text"] == "已收到後一句"


def test_actions_release_conversation_lock_before_run_lock(env, monkeypatch):
    original = teamrun.start
    def checked(*args, **kwargs):
        with chief.lock(forge, timeout=0):
            pass
        return original(*args, **kwargs)
    monkeypatch.setattr(teamrun, "start", checked)
    _, record = run_turn(env, monkeypatch, [dict(type="run_start", request="需求")])
    assert record["results"][0]["ok"]


def test_fast_confirm_replay_is_idempotent(env):
    rid = waiting(env)
    first = say("好。", retry_request="d-fast")[1]
    before = (chief.home(forge) / "conversation.jsonl").read_bytes()
    replay = say("好。", retry_request="d-fast")[1]
    assert replay["mode"] == first["mode"] == "fast_confirm" and replay["replayed"]
    assert (chief.home(forge) / "conversation.jsonl").read_bytes() == before
    assert len([e for e in timeline(run_id=rid) if e["type"] == "analysis_confirmed"]) == 1


def test_inline_spawn_injection(env, monkeypatch):
    monkeypatch.delattr(forge, "chief_spawn")
    monkeypatch.setenv("MYBOTS_CHIEF_SPAWN", "inline")
    result = say()[1]
    assert result["mode"] == "turn" and turn_record(result["turn_id"])["status"] == "done"


def test_old_worker_cannot_clear_new_turn_after_expiry(env, monkeypatch, fixed_now):
    newer = []
    def engine(text, model):
        monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
        newer.append(say("新的一輪")[1]["turn_id"])
        return 0, block(dict(reply="過期回覆", actions=[dict(type="run_start", request="不能執行")]))
    monkeypatch.setattr(chief, "call_engine", engine)
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    assert view()["turn"]["turn_id"] == newer[0] and not teamrun.run_ids(forge)
    assert turn_record(tid)["status"] == "failed"
    assert "過期回覆" not in [m["text"] for m in view()["messages"]]


def test_missing_confirmation_and_invalid_directory_are_rejected(env, monkeypatch):
    rid = teamrun.start(forge, "team", "需求", team="video")["run_id"]
    _, record = run_turn(env, monkeypatch, [dict(type="confirm", run_id=rid),
                                           dict(type="run_start", request="需求", deliver_dir="../外面"),
                                           dict(type="reply", task_id="task_20261015_080001_scout", question_id="q1", answer="是")])
    assert all(not result["ok"] for result in record["results"])
    assert len(teamrun.run_ids(forge)) == 1


def test_invalid_action_run_ids_do_not_abort_following_actions(env, monkeypatch):
    _, record = run_turn(env, monkeypatch, [dict(type="pause", run_id=123), dict(type="pause", run_id="../x"),
                                           dict(type="run_start", request="合法需求")], reply="最後照出")
    messages = [m for m in view()["messages"] if m["kind"] == "action"]
    assert [m["data"]["ok"] for m in messages] == [False, False, True]
    assert all(m["run_id"] is None and m["root_run_id"] is None for m in messages[:2])
    assert record["status"] == "done" and view()["messages"][-1]["text"] == "最後照出"


def test_action_message_failure_records_false_and_continues(env, monkeypatch):
    original = chief.message
    failures = []
    def broken(f, s, role, kind, text, **kw):
        if kind == "action" and not failures:
            failures.append(1)
            raise ValueError("假訊息組裝失敗")
        return original(f, s, role, kind, text, **kw)
    monkeypatch.setattr(chief, "message", broken)
    _, rec = run_turn(env, monkeypatch, [dict(type="run_start", request="需求"), dict(type="pause", run_id=123)])
    assert rec["status"] == "done" and not rec["results"][0]["ok"]
    assert [m["data"]["ok"] for m in view()["messages"] if m["kind"] == "action"] == [False, False]
    assert view()["messages"][-1]["kind"] == "text"


@pytest.mark.parametrize("external,raises", [(False, False), (True, False), (True, True)])
def test_expiry_during_action_keeps_failed_and_suppresses_old_worker(env, monkeypatch, fixed_now, external, raises):
    calls = []
    def execute(*args):
        calls.append(1)
        monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
        if external:
            view()
        if raises:
            raise subprocess.TimeoutExpired("假動作", 300)
        return dict(ok=True)
    monkeypatch.setattr(chief, "execute", execute)
    result, record = run_turn(env, monkeypatch, [dict(type="pause", run_id=123), dict(type="run_start", request="不可執行")])
    assert record["status"] == "failed" and calls == [1]
    assert not [m for m in view()["messages"] if m["turn_id"] == result["turn_id"] and m["kind"] in ("action", "text")]
    assert len(env.spawns) == 1
    assert len([m for m in view()["messages"] if m["kind"] == "error"]) == 1
    assert not [m for m in chief.rows(forge.CEO_LOG) if m["action"] == "chief-turn"]


def test_engine_self_expiry_has_no_actions_or_text(env, monkeypatch, fixed_now):
    def engine(*args):
        monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
        return 0, block(dict(reply="不可回", actions=[dict(type="run_start", request="不可開")]))
    monkeypatch.setattr(chief, "call_engine", engine)
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    assert turn_record(tid)["status"] == "failed" and not teamrun.run_ids(forge)
    assert [m["role"] for m in view()["messages"]] == ["boss", "system"]


@pytest.mark.parametrize("entry", ["say", "log"])
def test_expire_hands_queued_work_to_new_worker_outside_lock(env, monkeypatch, fixed_now, entry):
    old = say("原句")[1]["turn_id"]
    queued = say("真正待回")[1]
    original = forge.chief_spawn
    def spawn(f, tid):
        with chief.lock(f, timeout=0):
            pass
        original(f, tid)
    monkeypatch.setattr(forge, "chief_spawn", spawn)
    monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
    if entry == "say":
        say("補充")
    else:
        view()
    assert len(env.spawns) == 2 and turn_record(old)["status"] == "failed"
    assert queued["msg_id"] in turn_record(env.spawns[-1])["boss_msg_ids"]


def test_old_expired_worker_never_claims_queued_successor(env, monkeypatch, fixed_now):
    def engine(*args):
        say("排隊問題")
        monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
        view()
        raise subprocess.TimeoutExpired("假引擎", 300)
    monkeypatch.setattr(chief, "call_engine", engine)
    old = say()[1]["turn_id"]
    chief.worker(forge, old)
    assert len(env.spawns) == 2 and view()["turn"]["turn_id"] == env.spawns[-1]
    assert turn_record(old)["status"] == "failed"
    assert not [r for r in chief.rows(forge.CEO_LOG) if r["action"] == "chief-turn"]


def test_idle_sync_and_log_do_not_write_state(env):
    import hashlib
    chief.sync(forge)
    path = chief.home(forge) / "state.json"
    before = path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()
    for _ in range(3):
        chief.sync(forge)
        view()
    assert (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()) == before


@pytest.mark.parametrize("entry", ["say", "worker"])
def test_required_sync_waits_for_busy_session_lock(env, monkeypatch, entry):
    import threading
    import time
    chief.sync(forge)
    rid = teamrun.start(forge, "chief", "新需求")["run_id"]
    protocol.append_event(forge, "analysis", run_id=rid, data=analysis())
    tid = None
    if entry == "worker":
        tid = say()[1]["turn_id"]
        protocol.append_event(forge, "run_done", run_id=rid, data=dict(final_result="新成果"))
    acquired = threading.Event()
    def holder():
        with chief.lock(forge):
            acquired.set()
            time.sleep(0.15)
    thread = threading.Thread(target=holder)
    thread.start()
    assert acquired.wait(5)
    timeouts = []
    original = chief.lock
    def checked(f, timeout=30):
        timeouts.append(timeout)
        return original(f, timeout)
    monkeypatch.setattr(chief, "lock", checked)
    try:
        if entry == "say":
            say()
        else:
            chief.worker(forge, tid)
    finally:
        thread.join(5)
    assert timeouts[0] >= 5
    kinds = [m["kind"] for m in view()["messages"]]
    if entry == "say":
        assert kinds[:3] == ["analysis", "confirm_request", "text"]
    else:
        assert kinds.index("run_done") < len(kinds) - 1


def test_fast_confirmation_excluded_from_queued_reply_and_timeline(env):
    tid = say("第一句")[1]["turn_id"]
    queued = say("真正的問題")[1]
    rid = waiting(env)
    fast = say("好", shell="desktop")[1]
    assert fast["mode"] == "fast_confirm"
    with chief.lock(forge):
        assert fast["msg_id"] in chief.state(forge)["handled_extra"]
    chief.worker(forge, tid)
    texts = [m for m in view()["messages"] if m["role"] == "chief" and m["kind"] == "text"]
    rec = turn_record(texts[-1]["turn_id"])
    assert rec["reply_to"] == queued["msg_id"] and rec["boss_msg_ids"] == [queued["msg_id"]]
    events = [e for e in timeline(run_id=rid) if e["type"] == "chief_confirm"]
    assert len(events) == 1 and events[0]["actor"] == dict(kind="boss", id="desktop")
    assert events[0]["data"] == dict(gate_id="g_confirm", msg_id=fast["msg_id"], mode="fast_confirm", source="chief-say")
    assert not [m for m in view()["messages"] if m["ref"]["event_id"] == events[0]["event_id"]]


def test_fast_confirmation_without_active_turn_is_handled(env):
    waiting(env)
    fast = say("好")[1]
    with chief.lock(forge):
        assert chief.state(forge)["handled_seq"] == fast["seq"]
    new = say("新問題")[1]
    assert turn_record(new["turn_id"])["boss_msg_ids"] == [new["msg_id"]]


def test_queued_only_handled_messages_clears_without_empty_turn(env):
    waiting(env)
    fast = say("好")[1]
    with chief.lock(forge):
        s = chief.state(forge)
        s["queued"] = True
        assert chief.new_turn(forge, s) is None and not s["queued"] and s["turn"] is None
    assert fast["mode"] == "fast_confirm" and not env.spawns


def test_broken_and_incomplete_runs_do_not_break_any_chief_path(env, monkeypatch):
    rid = "run_20261020_010203_abcdef"
    path = teamrun.runs_dir(forge) / rid / "run.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{broken")
    original = teamrun.load_all
    monkeypatch.setattr(teamrun, "load_all", lambda f: original(f) + [dict(run_id="missing_kind", status="running", steps=[]),
                                dict(run_id="missing_status", kind="chief", steps=[]), dict(run_id="missing_steps", kind="chief", status="running")])
    result, record = run_turn(env, monkeypatch, [dict(type="run_start", request="正常建立")])
    assert record["status"] == "done" and record["results"][0]["ok"]
    assert view()["turn"]["status"] == "idle" and "即時狀況" in chief.prompt(forge)


def test_log_false_since_is_bad_arg(env):
    code, result = verb(["chief-log", "--stdin"], dict(since=False))
    assert code == 2 and result["code"] == "BAD_ARG"


def test_follow_since_never_moves_backwards(env, monkeypatch):
    calls = []
    def log(f, since=0, limit=100):
        calls.append(since)
        if len(calls) == 3:
            raise KeyboardInterrupt()
        return dict(ok=True, last_seq=10, messages=[])
    monkeypatch.setattr(chief, "log", log)
    monkeypatch.setattr(forge.time, "sleep", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["forge.py", "chief", "log", "--since", "50", "--follow"])
    assert forge.main() == 0 and calls == [50, 50, 50]


@pytest.mark.parametrize("step_id", [None, "a1"])
def test_analysis_ref_has_confirm_gate_and_event_step(env, step_id):
    chief.sync(forge)
    rid = teamrun.start(forge, "chief", "需求")["run_id"]
    protocol.append_event(forge, "analysis", run_id=rid, step_id=step_id, data=analysis())
    message = view()["messages"][0]
    assert message["ref"]["gate_id"] == "g_confirm" and message["ref"]["step_id"] == (step_id or "analyze")


def test_engine_timeout_kills_tree_drains_and_becomes_system_error(env, monkeypatch):
    calls = []
    class Process:
        pid = 321
        def communicate(self, **kw):
            calls.append(("communicate", kw))
            if "input" in kw:
                raise subprocess.TimeoutExpired("假引擎", 300)
            return "", ""
    def engine(text, model):
        return REAL_ENGINE(text, model, cwd_factory=lambda: env.tmp, popen=lambda *a, **k: Process(),
                           tree_killer=lambda pid: calls.append(("kill", pid)))
    monkeypatch.setattr(chief.toolpath, "resolve", lambda name: Path("X:/fake") / name)
    monkeypatch.setattr(chief, "call_engine", engine)
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    assert calls == [("communicate", dict(input=fj.read_text(chief.turn_dir(forge, tid) / "prompt.md"), timeout=300)),
                     ("kill", 321), ("communicate", dict(timeout=5))]
    assert turn_record(tid)["status"] == "failed" and "引擎逾時" in view()["messages"][-1]["text"]


def test_tree_killer_uses_taskkill_pid_t_f(env, monkeypatch):
    calls = []
    monkeypatch.setattr(chief.subprocess, "run", lambda argv, **kw: calls.append((argv, kw)))
    chief.kill_tree(321)
    assert calls[0][0] == ["taskkill", "/PID", "321", "/T", "/F"] and calls[0][1]["check"] is False


@pytest.mark.parametrize("entry", ["normal", "fast", "expired_say", "expired_log", "worker"])
def test_spawn_failure_marks_turn_failed_and_returns_normally(env, monkeypatch, fixed_now, entry):
    if entry == "fast":
        waiting(env)
    if entry != "normal":
        old = say("原句")[1]["turn_id"]
        if entry != "worker":
            queued = say("待回問題")[1]
    failed = []
    def broken_spawn(f, tid):
        with chief.lock(f, timeout=0):
            pass
        failed.append(tid)
        raise OSError("假啟動失敗")
    monkeypatch.setattr(chief, "spawn", broken_spawn)
    if entry == "fast":
        original = chief.execute
        def confirm(*a, **kw):
            result = original(*a, **kw)
            monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
            return result
        monkeypatch.setattr(chief, "execute", confirm)
        code, result = say("好")
        assert code == 0 and result["mode"] == "fast_confirm"
    elif entry.startswith("expired_"):
        monkeypatch.setattr(forge, "now", lambda: fixed_now + timedelta(seconds=601))
        if entry == "expired_say":
            code, result = say("補充")
        else:
            code, result = verb(["chief-log", "--stdin"], {})
        assert code == 0 and result["ok"]
    elif entry == "worker":
        calls = []
        def engine(*a):
            calls.append(1)
            assert say("排隊問題")[1]["mode"] == "queued"
            return 0, block(dict(reply="收到", actions=[]))
        monkeypatch.setattr(chief, "call_engine", engine)
        assert chief.worker(forge, old) is None
        assert len(calls) == 3
    else:
        code, result = say()
        assert code == 0 and result["ok"]
    assert len(failed) == 1
    tid = failed[0]
    rec = turn_record(tid)
    assert rec["status"] == "failed" and rec["error"] == "背景啟動失敗：假啟動失敗"
    if entry in ("fast", "expired_say", "expired_log"):
        assert queued["msg_id"] in rec["boss_msg_ids"] and turn_record(old)["status"] == "failed"
    messages = view()["messages"]
    errors = [m for m in messages if m["turn_id"] == tid and m["role"] == "system" and m["kind"] == "error"]
    assert len(errors) == 1 and "背景啟動失敗" in errors[0]["text"]
    with chief.lock(forge):
        assert chief.state(forge)["turn"] is None


def test_taskkill_nonzero_keeps_worker_timeout_error(env, monkeypatch):
    calls = []
    class Process:
        pid = 321
        def communicate(self, **kw):
            calls.append(("communicate", kw))
            if "input" in kw:
                raise subprocess.TimeoutExpired("假引擎", 300)
            return "", ""
    def taskkill(argv, **kw):
        calls.append(("taskkill", kw))
        if kw.get("check"):
            raise subprocess.CalledProcessError(128, argv)
        return subprocess.CompletedProcess(argv, 128)
    monkeypatch.setattr(chief.subprocess, "run", taskkill)
    monkeypatch.setattr(chief.toolpath, "resolve", lambda name: Path("X:/fake") / name)
    monkeypatch.setattr(chief, "call_engine", lambda text, model: REAL_ENGINE(
        text, model, cwd_factory=lambda: env.tmp, popen=lambda *a, **kw: Process()))
    tid = say()[1]["turn_id"]
    chief.worker(forge, tid)
    assert [c[0] for c in calls] == ["communicate", "taskkill", "communicate"]
    assert calls[1][1]["check"] is False and calls[2][1] == dict(timeout=5)
    assert turn_record(tid)["status"] == "failed"
    assert "逾時" in view()["messages"][-1]["text"]


@pytest.mark.parametrize("cleanup", ["正常", "收樹失敗", "再逾時", "強制終止失敗", "管線失敗"])
def test_engine_cleanup_always_reraises_original_timeout(env, monkeypatch, cleanup):
    original = subprocess.TimeoutExpired("原始引擎", 300)
    calls = []
    class Process:
        pid = 321
        def communicate(self, **kw):
            calls.append(("communicate", kw))
            if "input" in kw:
                raise original
            if cleanup in ("再逾時", "強制終止失敗"):
                raise subprocess.TimeoutExpired("收尾", 5)
            if cleanup == "管線失敗":
                raise OSError("假管線錯誤")
            return "", ""
        def kill(self):
            calls.append(("kill",))
            if cleanup == "強制終止失敗":
                raise OSError("假強制終止錯誤")
    def tree_killer(pid):
        calls.append(("tree", pid))
        if cleanup == "收樹失敗":
            raise OSError("假收樹錯誤")
    monkeypatch.setattr(chief.toolpath, "resolve", lambda name: Path("X:/fake") / name)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        REAL_ENGINE("提示", "假模型", cwd_factory=lambda: env.tmp,
                    popen=lambda *a, **kw: Process(), tree_killer=tree_killer)
    assert caught.value is original
    assert calls[:3] == [("communicate", dict(input="提示", timeout=300)),
                         ("tree", 321), ("communicate", dict(timeout=5))]
    assert calls[3:] == ([("kill",)] if cleanup in ("再逾時", "強制終止失敗") else [])


def test_message_uses_bounded_tail_dedupe_and_fsync_readback(env, monkeypatch):
    chief.sync(forge)
    with chief.lock(forge):
        s = chief.state(forge)
        path = chief.home(forge) / "conversation.jsonl"
        def forbidden(*a, **kw):
            pytest.fail("message 不得讀整份會話")
        monkeypatch.setattr(chief, "rows", forbidden)
        first = chief.message(forge, s, "system", "error", "只寫一則", key="same")
        again = chief.message(forge, s, "system", "error", "只寫一則", key="same")
        assert first == again and len(s["recent_messages"]) == 1
        assert chief.tail_lines(path, 1) == [(json.dumps(first, ensure_ascii=False) + "\n").encode("utf-8")]
        monkeypatch.setattr(chief, "tail_lines", lambda *a, **kw: [b"wrong\n"])
        with pytest.raises(statestore.StateError, match="READBACK_MISMATCH"):
            chief.message(forge, s, "system", "error", "必須回報不符")


def test_all_worker_turn_writes_are_inside_session_lock(env, monkeypatch):
    original = chief.write_json
    def checked(path, value):
        if Path(path).name == "turn.json":
            assert (chief.home(forge) / ".lock").exists()
            assert (Path(path).exists() and fj.read_json(path).get("status") not in ("failed", "done")) or not Path(path).exists()
        return original(path, value)
    monkeypatch.setattr(chief, "write_json", checked)
    _, rec = run_turn(env, monkeypatch, [dict(type="run_start", request="需求")])
    assert rec["status"] == "done"


@pytest.mark.parametrize("bad_lines", [False, True])
def test_message_recovers_more_than_2000_unsaved_rows_without_duplicates(env, bad_lines):
    chief.sync(forge)
    with chief.lock(forge):
        s = chief.state(forge)
        first = chief.message(forge, s, "system", "error", "第一筆", key="first-unsaved")
        rows = [first] + [dict(first, seq=n, msg_id="cm_synthetic_%d" % n) for n in range(2, 2002)]
        path = chief.home(forge) / "conversation.jsonl"
        path.write_bytes(b"".join((json.dumps(m, ensure_ascii=False) + "\n").encode("utf-8") +
                                 (b"not json\n" if bad_lines else b"") for m in rows))
        # 模擬批次訊息已落盤、state 與 cursor 尚未保存即中斷。
        recovered = chief.state(forge)
        assert chief.message(forge, recovered, "system", "error", "第一筆", key="first-unsaved") == first
        assert len(path.read_bytes().splitlines()) == 2001 * (2 if bad_lines else 1)
        assert recovered["next_seq"] == 2002
        chief.save(forge, recovered)
        assert len(fj.read_json(chief.home(forge) / "state.json")["recent_messages"]) == 2000


@pytest.mark.parametrize("bad", [b"not json\n", b"[]\n", b"null\n", b'"text"\n', b"42\n", b"{}\n"])
def test_bad_timeline_rows_log_sync_reentry_say_and_worker(env, bad):
    chief.sync(forge)
    rid = teamrun.start(forge, "chief", "需求")["run_id"]
    protocol.append_event(forge, "analysis", run_id=rid, data=analysis())
    protocol.append_event(forge, "run_done", run_id=rid, data=dict(final_result="測試成果"))
    path = teamrun.runs_dir(forge) / rid / "timeline.jsonl"
    valid = chief.rows(path, ("seq",))
    lines = path.read_bytes().splitlines(keepends=True)
    # 中間與最後均為以換行結尾的壞行。
    path.write_bytes(lines[0] + bad + b"".join(lines[1:]) + bad)
    first = view()
    assert first["ok"] and [m["kind"] for m in first["messages"]] == ["analysis", "confirm_request", "run_done"]
    assert chief.state(forge)["cursors"][rid] == max(e["seq"] for e in valid)
    conversation = chief.home(forge) / "conversation.jsonl"
    before = conversation.read_bytes()
    chief.sync(forge)
    assert view()["messages"] == first["messages"] and conversation.read_bytes() == before
    code, result = say("再補充一個需求")
    assert code == 0 and result["mode"] == "turn" and env.spawns == [result["turn_id"]]
    chief.worker(forge, result["turn_id"])
    assert turn_record(result["turn_id"])["status"] == "done"
    assert len([m for m in view()["messages"] if m["ref"]["event_id"]]) == 3


def test_bad_timeline_rows_first_enable_still_skips_history(env):
    rid = teamrun.start(forge, "chief", "舊需求")["run_id"]
    protocol.append_event(forge, "analysis", run_id=rid, data=analysis())
    path = teamrun.runs_dir(forge) / rid / "timeline.jsonl"
    valid = chief.rows(path, ("seq",))
    path.write_bytes(b"not json\n" + path.read_bytes() + b"{}\nnot json\n")
    assert view()["messages"] == []
    assert chief.state(forge)["cursors"][rid] == max(e["seq"] for e in valid)


@pytest.mark.parametrize("bad", [b"not json\n", b"[]\n", b"null\n", b'"text"\n', b"42\n",
                                 b"{}\n", b'{"seq":99}\n', b'{"msg_id":"missing-seq"}\n'])
def test_bad_conversation_rows_log_next_seq_dedupe_readback_and_turn(env, bad):
    chief.sync(forge)
    with chief.lock(forge):
        s = chief.state(forge)
        first = chief.message(forge, s, "system", "error", "第一則", key="bad-row-first")
        second = chief.message(forge, s, "system", "error", "第二則", key="bad-row-second")
        path = chief.home(forge) / "conversation.jsonl"
        lines = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(bad + lines[0] + bad + lines[1] + bad)
        # 未存 state 即恢復；舊壞行不可影響序號或穩定訊息編號判重。
        recovered = chief.state(forge)
        assert recovered["next_seq"] == 3
        before = path.read_bytes()
        assert chief.message(forge, recovered, "system", "error", "第一則", key="bad-row-first") == first
        assert path.read_bytes() == before
        third = chief.message(forge, recovered, "system", "error", "第三則", key="bad-row-third")
        assert third["seq"] == 3
        assert chief.tail_lines(path, 1) == [(json.dumps(third, ensure_ascii=False) + "\n").encode("utf-8")]
        chief.save(forge, recovered)
    assert view()["messages"] == [first, second, third]
    code, result = say("新的一輪")
    assert code == 0 and result["mode"] == "turn" and result["seq"] == 4
    chief.worker(forge, result["turn_id"])
    assert turn_record(result["turn_id"])["status"] == "done"
    assert view()["last_seq"] == 5


@pytest.mark.parametrize("required", [("seq",), ("seq", "msg_id")])
def test_rows_ignores_unterminated_valid_or_broken_last_line(env, required):
    path = env.tmp / "partial.jsonl"
    valid = dict(seq=1, msg_id="first")
    prefix = (json.dumps(valid) + "\n").encode("utf-8")
    for partial in (b"not json", b'{"seq":2,"msg_id":"second"}'):
        path.write_bytes(prefix + partial)
        assert chief.rows(path, required) == [valid]


def test_recent_rows_bad_tail_does_not_hide_last_seq_or_dedupe(env):
    chief.sync(forge)
    with chief.lock(forge):
        s = chief.state(forge)
        first = chief.message(forge, s, "system", "error", "保留序號", key="bad-tail")
        path = chief.home(forge) / "conversation.jsonl"
        path.write_bytes(path.read_bytes() + b"not json\n" * 2001)
        recovered = chief.state(forge)
        assert recovered["next_seq"] == 2
        assert chief.message(forge, recovered, "system", "error", "保留序號", key="bad-tail") == first
        assert chief.message(forge, recovered, "system", "error", "下一則")["seq"] == 2
