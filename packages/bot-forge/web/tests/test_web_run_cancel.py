"""Cancellation across /bots/api, the real backend, monitor and page DOM."""
import json
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

import dev_server
import toolpath
import protocol
import wo3_support as W
from test_dev_server import TOKEN, post
from test_wo3_board_api import call

WEB = Path(__file__).resolve().parents[1]


def test_cancel_via_existing_api_releases_tree_and_hides_late_results(tmp_path):
    tree = W.build(tmp_path / 'tree')
    f = NS(BOTS=tree / 'bots', TASKS=tree / 'tasks', now=lambda: datetime.now().astimezone())
    old = protocol.append_event(f, 'worker_done', run_id=W.A, step_id='plan', title='取消前歷史成果',
                              data=dict(outcome='succeeded', result_path='historical.txt'))
    ctx = dev_server.Context(dev_server.make_subprocess_runner(tree, toolpath.resolve('python')), token=TOKEN, board=True)
    srv = dev_server.make_server(ctx, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        status, body, _ = post(port, 'run-control', dict(run_id=W.A, action='cancel', reason='取消 API'))
        result = json.loads(body)
        assert status == 200 and result['status'] == 'cancelled'
        assert set(result['cancelled_runs']) == {W.A, W.C}
        status, body, _ = post(port, 'run-control', dict(run_id=W.A, action='cancel', brief='重送'))
        assert status == 200 and json.loads(body)['already_cancelled']
    finally:
        srv.shutdown()
        srv.server_close()
    protocol.append_event(f, 'worker_done', run_id=W.C, step_id='i1', title='遲到成果不可採用',
                          data=dict(outcome='succeeded', result_path='late-do-not-adopt.txt'))
    protocol.append_event(f, 'question', run_id=W.C, step_id='i1', title='遲到問題不可再問Operator',
                          data=dict(question_id='late-q', question='遲到問題'))
    for rid in (W.A, W.C):
        run = json.loads((tree / 'runs' / rid / 'run.json').read_bytes())
        assert run['status'] == 'cancelled' and run['cancel_reason'] == '取消 API'
    mon = call(tree, 'monitor', {})[1]
    row = next(t for t in mon['trees'] if t['run_id'] == W.A)
    assert row['status'] == 'cancelled' and row['live'] == 0 and row['needs_boss'] == 0
    assert not any(r['run_id'] in (W.A, W.C) for r in mon['running'])
    assert not any(w['run_id'] in (W.A, W.C) for w in mon['warnings'])
    thread = call(tree, 'thread', dict(run_id=W.A, view='boss'))[1]
    assert thread['head']['cancel_reason'] == '取消 API'
    cancelled_events = [e for e in thread['events'] if e.get('kind') == 'run_cancelled' and e.get('source') == 'timeline']
    assert {e['run_id'] for e in cancelled_events} == {W.A, W.C}
    for event in cancelled_events:
        assert event['meta']['cancel_reason'] == '取消 API'
        assert event['meta']['cancelled_at'] == thread['head']['cancelled_at']
    assert not any(e.get('resolved') is False for e in thread['events'])
    assert not any(e['type'] == 'worker_done' and e.get('step') == 'i1' for e in thread['events'])
    assert any(e['title'] == '取消前歷史成果' for e in thread['events'])
    assert 'late-do-not-adopt.txt' not in json.dumps(thread)
    assert not any(e['title'] == '遲到問題不可再問Operator' for e in thread['events'])
    raw = protocol.read_timeline(f, run_id=W.A, limit=None)
    assert any(e.get('data', {}).get('result_path') == 'late-do-not-adopt.txt' for e in raw)
    assert 'cancel' in thread['caps']['control']


def test_cancelled_single_task_thread_has_no_unresolved_question(tmp_path):
    tree = W.build(tmp_path / 'tree')
    f = NS(BOTS=tree / 'bots', TASKS=tree / 'tasks', now=lambda: datetime.now().astimezone())
    ref_path = tree / 'tasks' / W.T_CI1 / 'job_ref.json'
    ref = json.loads(ref_path.read_bytes())
    ref.update(run_id=W.C, step_id='i1')
    ref_path.write_text(json.dumps(ref), encoding='utf-8')
    protocol.append_event(f, 'question', run_id=W.C, step_id='i1', task_id=W.T_CI1,
                          data=dict(question_id='cancel-question', question='取消前待答'))
    before = call(tree, 'thread', dict(id=W.T_CI1, view='boss'))[1]
    assert any(e.get('resolved') is False for e in before['events'])
    # Use the same real subprocess adapter as /bots/api without opening a page.
    runner = dev_server.make_subprocess_runner(tree, toolpath.resolve('python'))
    code, raw = runner('run-control', json.dumps(dict(run_id=W.A, action='cancel', reason='task cancellation')).encode('utf-8'))
    assert code == 0 and json.loads(raw)['status'] == 'cancelled'
    after = call(tree, 'thread', dict(id=W.T_CI1, view='boss'))[1]
    assert not any(e.get('resolved') is False for e in after['events'])
    assert after['outputs']['final_result'] is None


def test_page_shows_cancelled_reason_and_no_working_label(tmp_path):
    tree = W.build(tmp_path / 'tree')
    data = W.run(tree, 'cancel', driver=WEB / 'tests/p1_dom_driver.js', page=WEB / 'index.html')
    assert data['cancel']['status'] == 'cancelled'
    target = next(t for t in data['tasks'] if t['run'] == W.A)
    assert '已取消' in target['text'] and '取消理由' in target['text']
    assert 'Operator 取消 <b>保留文字</b>' in target['text']
    assert '結果不再採用' in target['text'] and '在做' not in target['text']
    assert not any(e.get('resolved') is False for e in data['thread']['events'])
