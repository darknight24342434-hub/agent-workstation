"""CEO web actions and snapshots. Offline, isolated engine root only."""
import json
import chief
import pytest


def setup(tmp_path, monkeypatch):
    engine = tmp_path / 'engine'
    engine.mkdir()
    cfg = tmp_path / 'desktop.json'
    cfg.write_text(json.dumps(dict(engine_root=str(engine))), encoding='utf8')
    monkeypatch.setattr(chief, 'DESKTOP_CFG', cfg)
    return engine


def test_web_task_exact_schema_and_replay(tmp_path, monkeypatch):
    engine = setup(tmp_path, monkeypatch)
    action = dict(type='web_task', goal='讀 example.com 標題', done_when='回報標題', url='https://example.com')
    r = chief.execute(None, action, 'web:1')
    assert r['ok'] and r['queued']
    jobs = list((engine / 'web-inbox').glob('*.json'))
    assert len(jobs) == 1
    assert json.loads(jobs[0].read_text(encoding='utf8')) == dict(schema=1, request_id=r['request_id'],
            action='web_task', goal=action['goal'], done_when=action['done_when'], url=action['url'])
    assert chief.execute(None, action, 'web:1')['replayed']
    assert not chief.execute(None, {**action, 'goal':'另一個'}, 'web:1')['ok']
    assert not (engine / 'inbox').exists()


def test_followup_same_task_and_conflict(tmp_path, monkeypatch):
    engine = setup(tmp_path, monkeypatch)
    action = dict(type='web_task_followup', task='12345678', message='已處理，繼續讀頁')
    r = chief.execute(None, action, 'web:f')
    assert r['ok']
    assert chief.execute(None, action, 'web:f')['replayed']
    assert not chief.execute(None, {**action,'message':'另一件'}, 'web:f')['ok']
    job = json.loads(next((engine/'web-inbox').glob('*.json')).read_text(encoding='utf8'))
    assert job['task'] == '12345678' and job['action'] == 'web_task_followup'


@pytest.mark.parametrize('extra', [dict(goal=''),dict(done_when=''),dict(goal=1),dict(extra='x'),
    dict(url='file:///private'),dict(url='https://user:pass@example.com'),dict(goal='enter password'),
    dict(goal='付款'),dict(goal='publish public post'),dict(goal='purchase product')])
def test_invalid_or_dangerous_action_is_rejected(tmp_path, monkeypatch, extra):
    engine = setup(tmp_path, monkeypatch)
    action = dict(type='web_task', goal='read page', done_when='title', **{})
    action.update(extra)
    assert not chief.execute(None, action, 'bad')['ok']
    assert not (engine/'web-inbox').exists()


def test_receipt_rejection_and_success_replayed(tmp_path, monkeypatch):
    engine = setup(tmp_path, monkeypatch)
    action = dict(type='web_task_followup', task='12345678', message='continue')
    first = chief.execute(None, action, 'web:receipt')
    (engine/'web-outbox').mkdir()
    p = engine/'web-outbox'/(first['request_id']+'.json')
    p.write_text(json.dumps(dict(accepted=False,error='TASK_NOT_FOUND')),encoding='utf8')
    assert not chief.execute(None, action, 'web:receipt')['ok']
    p.write_text(json.dumps(dict(accepted=True,task_id='task')),encoding='utf8')
    assert chief.execute(None, action, 'web:receipt')['task_id'] == 'task'


def test_snapshot_web_separate_from_code_including_artifacts(tmp_path, monkeypatch):
    engine = setup(tmp_path, monkeypatch)
    web = dict(task_id='12345678-1234-1234-1234-123456789abc', kind='web',origin='ceo', status='needs_review',
               reason='WEB_USER_ACTION_REQUIRED',current_step='要你登入 example.com',goal='read',done_when='title',
               url='https://example.com',result='自報',artifacts=[dict(path='shot.png')],verification='未經獨立驗證')
    (engine/'state.json').write_text(json.dumps(dict(tasks=[web],web_requests={'r':dict(receipt={'accepted':True})})),encoding='utf8')
    snapshot = chief.desktop_web_tasks()
    assert snapshot['tasks'][0]['short_task'] == '12345678'
    assert snapshot['tasks'][0]['artifacts'] == web['artifacts']
    assert snapshot['tasks'][0]['current_step'] == '要你登入 example.com'
    assert snapshot['receipts'] == [{'accepted':True}]
    assert '未經獨立驗證' in snapshot['verification']
    assert chief.desktop_tasks()['tasks'] == []


def test_action_summary_labels_self_report(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    assert '未經獨立驗證' in chief.action_summary(None, dict(type='web_task'), dict(ok=True))
    assert '原網頁任務' in chief.action_summary(None, dict(type='web_task_followup'), dict(ok=True))


def test_ceo_prompt_includes_isolated_web_snapshot(tmp_path, monkeypatch):
    from types import SimpleNamespace
    engine = setup(tmp_path, monkeypatch)
    (engine/'state.json').write_text(json.dumps(dict(tasks=[])),encoding='utf8')
    bots = tmp_path/'bots'
    (bots/'chief').mkdir(parents=True)
    (bots/'chief/chat_skill.md').write_text('CEO rules',encoding='utf8')
    monkeypatch.setattr(chief,'healthy_runs',lambda f: [])
    monkeypatch.setattr(chief,'pending',lambda f: dict(confirms=[]))
    monkeypatch.setattr(chief,'home',lambda f: tmp_path)
    monkeypatch.setattr(chief,'rows',lambda *args: [])
    monkeypatch.setattr(chief.teamrun,'teams_config',lambda f: {})
    monkeypatch.setattr(chief.teamrun,'chief_roster',lambda *args: '')
    prompt = chief.prompt(SimpleNamespace(BOTS=bots))
    assert '"web_tasks"' in prompt and '未經獨立驗證' in prompt
