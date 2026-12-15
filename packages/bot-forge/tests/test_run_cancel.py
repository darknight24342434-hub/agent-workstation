"""RunCancel: real storage/state transitions, fake jobs, no model or production I/O."""
import json
from types import SimpleNamespace as NS

import pytest
import chief
import forge
import forge_json as fj
import protocol
import teamrun
from test_wu8a_teamrun import Env, verb
from test_wo1_protocol import cli


@pytest.fixture
def env(tmp_path, monkeypatch, fixed_now):
    value = Env(tmp_path, monkeypatch)
    monkeypatch.setattr(chief, 'sync', lambda *a, **kw: None)
    return value


def cancel(rid, **kw):
    return teamrun.control(forge, rid, 'cancel', reason='測試取消', **kw)


@pytest.mark.parametrize('status', ['running', 'paused', 'error'])
def test_cancel_stops_tick_and_repeat_preserves_reason_time(env, status, monkeypatch):
    run = teamrun.start(forge, 'chief', '需求')
    run['status'] = status
    teamrun.save_run(forge, run)
    first = cancel(run['run_id'])
    before = teamrun.run_file(forge, run['run_id']).read_bytes()
    second = teamrun.control(forge, run['run_id'], 'cancel', brief='重複送出')
    assert second['already_cancelled'] and first['cancelled_at'] == second['cancelled_at']
    assert second['cancel_reason'] == '測試取消'
    assert teamrun.run_file(forge, run['run_id']).read_bytes() == before
    for _ in range(3):
        report = teamrun.tick(forge)
        assert not report['dispatched'] and report['runs'] == 0
    assert not env.calls
    events = protocol.read_timeline(forge, run_id=run['run_id'], limit=None)
    assert len([e for e in events if e['type'] == 'run_cancelled']) == 1
    for action in ('pause', 'resume', 'retry', 'skip', 'add', 'approve'):
        with pytest.raises(fj.Reject, match='已結束'):
            teamrun.control(forge, run['run_id'], action)


def test_running_job_is_ignored_without_killing_or_accepting_late_result(env):
    run = teamrun.start(forge, 'team', '需求', team='video')
    teamrun.tick(forge)
    run = teamrun.load_run(forge, run['run_id'])
    st = run['steps'][0]
    job = env.jobs[st['job_id']]
    cancel(run['run_id'])
    saved = teamrun.load_run(forge, run['run_id'])
    assert saved['steps'][0]['ignore_result'] and saved['steps'][0]['status'] == 'cancelled'
    assert saved['steps'][0]['attempts'][-1]['ignore_result']
    assert not job.finished  # cancellation never touches the actual job
    env.finish(st['job_id'])
    assert teamrun.refresh(forge, saved) is None
    teamrun.tick(forge)
    assert teamrun.load_run(forge, run['run_id']) == saved
    events = protocol.read_timeline(forge, run_id=run['run_id'], limit=None)
    ignored = [e for e in events if e['type'] == 'run_result_ignored']
    assert len(ignored) == 1 and ignored[0]['job_id'] == st['job_id']
    assert ignored[0]['data']['force_stopped'] is False
    view = teamrun.protocol_view(forge, run['run_id'])
    assert view['steps'][0]['status'] == 'cancelled' and not view['steps'][0]['pending_questions']
    assert view['final_result'] is None and len(env.calls) == 1


def test_parent_links_and_grandchildren_cascade_terminal_children_preserved(env):
    root = teamrun.start(forge, 'chief', '根')
    kid = teamrun.create_run(forge, 'team', '子', team='video', parent=dict(run_id=root['run_id'], step='a1'))
    grandkid = teamrun.create_run(forge, 'team', '孫', team='video', parent=dict(run_id=kid['run_id'], step='a1'))
    done = teamrun.create_run(forge, 'team', '已完成', team='video', parent=dict(run_id=kid['run_id'], step='a2'))
    done['status'] = 'done'
    teamrun.save_run(forge, done)
    before = teamrun.run_file(forge, done['run_id']).read_bytes()
    # No step child_run pointers: cancellation must also discover parent-only descendants.
    result = cancel(root['run_id'])
    assert set(result['cancelled_runs']) == {r['run_id'] for r in (root, kid, grandkid)}
    for r in (root, kid, grandkid):
        value = teamrun.load_run(forge, r['run_id'])
        assert value['status'] == 'cancelled' and value['cancel_reason'] == '測試取消'
    assert teamrun.run_file(forge, done['run_id']).read_bytes() == before


@pytest.mark.parametrize('status', ['done', 'failed'])
def test_terminal_cannot_cancel(env, status):
    run = teamrun.start(forge, 'chief', '需求')
    run['status'] = status
    teamrun.save_run(forge, run)
    before = teamrun.run_file(forge, run['run_id']).read_bytes()
    with pytest.raises(fj.Reject):
        cancel(run['run_id'])
    assert teamrun.run_file(forge, run['run_id']).read_bytes() == before


def test_quota_released_api_cli_reason_validation_and_chief_no_model(env, monkeypatch):
    roots = [teamrun.start(forge, 'chief', '任務' + str(i)) for i in range(3)]
    assert len(chief.active_chief_runs(forge)) == 3
    assert not chief.execute(forge, dict(type='run_start', request='第四個'), 'cancel-limit-deny')['ok']
    code, result = verb(['run-control', '--stdin'], dict(run_id=roots[0]['run_id'], action='cancel', reason='API理由', retry_request='cancel-api'))
    assert code == 0 and result['status'] == 'cancelled'
    assert verb(['run-control', '--stdin'], dict(run_id=roots[0]['run_id'], action='cancel', reason='API理由', retry_request='cancel-api'))[1]['replayed']
    assert len(chief.active_chief_runs(forge)) == 2
    assert chief.execute(forge, dict(type='run_start', request='第四個'), 'cancel-limit-ok')['ok']
    code, result = cli(monkeypatch, 'run-cancel', roots[1]['run_id'], '--reason', 'CLI理由')
    assert code == 0 and result['cancel_reason'] == 'CLI理由'
    monkeypatch.setattr(forge, 'chief_spawn', lambda *a: pytest.fail('cancel should not spawn a model'), raising=False)
    result = chief.say(forge, '取消 ' + roots[2]['run_id'])
    assert result['mode'] == 'fast_cancel' and teamrun.load_run(forge, roots[2]['run_id'])['status'] == 'cancelled'
    fresh = chief.active_chief_runs(forge)[0]
    for reason in (None, '', ' ', 1, '長' * 2001):
        code, bad = verb(['run-control', '--stdin'], dict(run_id=fresh['run_id'], action='cancel', reason=reason))
        assert code == 2 and bad['code'] == 'BAD_ARG'
    assert teamrun.load_run(forge, fresh['run_id'])['status'] == 'running'


def test_cancel_hides_waiting_gates_and_blocks_gate_operations(env):
    run = teamrun.start(forge, 'chief', '需求')
    run['steps'].append(teamrun.new_step('g1', 'gate', None, [], status='waiting', question='決定', options=[]))
    teamrun.save_run(forge, run)
    assert chief.pending(forge)['gates']
    cancel(run['run_id'])
    assert chief.pending(forge) == dict(confirms=[], gates=[], questions=[])
    assert teamrun.list_runs(forge)[0]['needs_boss'] == 0
    with pytest.raises(fj.Reject):
        teamrun.gate_resolve(forge, run['run_id'], 'g1', 'approve')
    with pytest.raises(fj.Reject):
        teamrun.gate_create(forge, run['run_id'], '新閘')


def test_cancel_repair_after_timeline_write_failure(env, monkeypatch):
    run = teamrun.start(forge, 'chief', '需求')
    original = protocol.append_event
    monkeypatch.setattr(protocol, 'append_event', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk')))
    with pytest.raises(OSError):
        cancel(run['run_id'])
    assert teamrun.load_run(forge, run['run_id'])['status'] == 'cancelled'
    monkeypatch.setattr(protocol, 'append_event', original)
    cancel(run['run_id'])
    assert len([e for e in protocol.read_timeline(forge, run_id=run['run_id'], limit=None) if e['type'] == 'run_cancelled']) == 1


def test_late_worker_timeline_and_question_are_evidence_only(env):
    run = teamrun.start(forge, 'team', '需求', team='video')
    teamrun.tick(forge)
    run = teamrun.load_run(forge, run['run_id'])
    st = run['steps'][0]
    old = protocol.append_event(forge, 'worker_done', run_id=run['run_id'], step_id=st['id'], data=dict(outcome='succeeded'))
    cancel(run['run_id'])
    folder = forge.TASKS / st['task_id']
    ref = json.loads((folder / 'job_ref.json').read_bytes())
    ref.update(run_id=run['run_id'], step_id=st['id'])
    (folder / 'job_ref.json').write_text(json.dumps(ref), encoding='utf-8')
    late = protocol.task_event(forge, folder, 'worker_done', data=dict(outcome='succeeded', result_path='late.txt'))
    question = protocol.task_event(forge, folder, 'question', data=dict(question='遲到問題'))
    saved = teamrun.load_run(forge, run['run_id'])
    assert not teamrun.ignores_result_event(saved, old)
    assert teamrun.ignores_result_event(saved, late) and teamrun.ignores_result_event(saved, question)
    assert chief.event_messages(late, saved, forge) == chief.event_messages(question, saved, forge) == []
    assert teamrun.ignores_result_event(saved, dict(type='worker_done', seq='broken'))


def test_partial_tree_cancel_blocks_descendant_gate_and_tick(env, monkeypatch):
    root = teamrun.start(forge, 'chief', '根')
    kid = teamrun.create_run(forge, 'team', '子', team='video', parent=dict(run_id=root['run_id'], step='a1'))
    kid['steps'].append(teamrun.new_step('g1', 'gate', None, [], status='waiting', question='決定', options=[]))
    teamrun.save_run(forge, kid)
    original = teamrun.save_run
    def broken(f, r):
        if r['run_id'] == kid['run_id']:
            raise OSError('disk')
        return original(f, r)
    monkeypatch.setattr(teamrun, 'save_run', broken)
    with pytest.raises(OSError):
        cancel(root['run_id'])
    monkeypatch.setattr(teamrun, 'save_run', original)
    assert teamrun.load_run(forge, root['run_id'])['status'] == 'cancelled'
    with pytest.raises(fj.Reject):
        teamrun.gate_resolve(forge, kid['run_id'], 'g1', 'approve')
    report = teamrun.tick(forge)
    assert not report['dispatched'] and not env.calls
    cancel(root['run_id'])
    assert teamrun.load_run(forge, kid['run_id'])['status'] == 'cancelled'


def test_named_cancel_targets_named_run_even_with_other_chat_context(env):
    other = teamrun.start(forge, 'chief', '另一個任務')
    target = teamrun.start(forge, 'chief', '要收掉的任務')
    pending = dict(confirms=[], gates=[], questions=[])
    action = chief.direct_action(forge, '取消 ' + target['run_id'], pending, run_id=other['run_id'])
    assert action['run_id'] == target['run_id']
    assert chief.direct_action(forge, '取消 查無此任務', pending, run_id=other['run_id']) is None
    assert chief.direct_action(forge, '取消', pending, run_id=other['run_id'])['run_id'] == other['run_id']
    teamrun.start(forge, 'chief', '要收掉的任務（同名）')
    assert chief.direct_action(forge, '取消 要收掉的任務', pending) is None


def test_cancelled_run_never_exposes_failed_steps_pending_questions(env):
    run = teamrun.start(forge, 'team', '需求', team='video')
    teamrun.tick(forge)
    run = teamrun.load_run(forge, run['run_id'])
    st = run['steps'][0]
    st['status'] = 'failed'
    protocol.write_json(forge.TASKS / st['task_id'] / 'protocol.json',
                        dict(questions=[dict(question_id='q1', question='舊問題', status='pending')]))
    teamrun.save_run(forge, run)
    cancel(run['run_id'])
    view = teamrun.protocol_view(forge, run['run_id'])
    assert view['steps'][0]['pending_questions'] == []
    assert view['steps'][0]['status'] == 'failed'
