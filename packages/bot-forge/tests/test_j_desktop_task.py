"""CEO Air task actions are file dispatch only, never invoke SSH/UI in chief."""
import json
import chief
import pytest
from test_i_web_task import setup

def action():return dict(type='desktop_task',app='剪映專業版',goal='新建空白專案',done_when='空白時間軸並截圖')

def test_exact_job_schema_replay_conflict(tmp_path,monkeypatch):
    root=setup(tmp_path,monkeypatch);a=action()
    r=chief.execute(None,a,'desktop:1')
    assert r['ok'] and r['queued']
    p=next((root/'desktop-inbox').glob('*.json'))
    assert json.loads(p.read_text(encoding='utf8'))==dict(schema=1,request_id=r['request_id'],action='desktop_task',**{k:v for k,v in a.items() if k!='type'})
    assert chief.execute(None,a,'desktop:1')['replayed']
    assert not chief.execute(None,{**a,'goal':'其他'},'desktop:1')['ok']
    assert not (root/'inbox').exists() and not (root/'web-inbox').exists()

@pytest.mark.parametrize('extra',[dict(app='CapCut'),dict(app='剪映'),dict(goal='登入'),dict(goal='付款'),dict(goal='匯出'),dict(goal='發佈'),dict(goal='password'),dict(goal=' '),dict(done_when=''),dict(extra='x'),dict(goal=1)])
def test_denied_before_inbox(tmp_path,monkeypatch,extra):
    root=setup(tmp_path,monkeypatch)
    assert not chief.execute(None,{**action(),**extra},'bad')['ok']
    assert not (root/'desktop-inbox').exists()

def test_followup_and_engine_receipt(tmp_path,monkeypatch):
    root=setup(tmp_path,monkeypatch)
    a=dict(type='desktop_task_followup',task='12345678',message='已處理，繼續新建空白專案')
    r=chief.execute(None,a,'f');assert r['ok']
    assert chief.execute(None,a,'f')['replayed']
    assert not chief.execute(None,{**a,'message':'其他'},'f')['ok']
    out=root/'desktop-outbox';out.mkdir();p=out/(r['request_id']+'.json')
    p.write_text(json.dumps(dict(accepted=False,error='TASK_NOT_FOUND')),encoding='utf8')
    assert not chief.execute(None,a,'f')['ok']
    p.write_text(json.dumps(dict(accepted=True,task_id='task')),encoding='utf8')
    assert chief.execute(None,a,'f')['task_id']=='task'

def test_snapshot_separate_and_summary(tmp_path,monkeypatch):
    root=setup(tmp_path,monkeypatch)
    t=dict(task_id='12345678-1234-1234-1234-123456789abc',origin='ceo',kind='desktop',status='needs_review',current_step='要你處理：登入',artifacts=[dict(path='shot.png')],app='剪映專業版')
    (root/'state.json').write_text(json.dumps(dict(tasks=[t],desktop_requests={'r':dict(receipt={'accepted':True})})),encoding='utf8')
    snap=chief.desktop_air_tasks()
    assert snap['tasks'][0]['artifacts']==t['artifacts']
    assert snap['receipts']==[dict(accepted=True)]
    assert chief.desktop_tasks()['tasks']==[] and chief.desktop_web_tasks()['tasks']==[]
    assert '桌面操作工自報，未經獨立驗證' in snap['verification']
    assert '未經獨立驗證' in chief.action_summary(None,action(),dict(ok=True))

def test_prompt_has_desktop_snapshot(tmp_path,monkeypatch):
    from types import SimpleNamespace
    root=setup(tmp_path,monkeypatch);(root/'state.json').write_text('{"tasks":[]}',encoding='utf8')
    bots=tmp_path/'bots';(bots/'chief').mkdir(parents=True);(bots/'chief/chat_skill.md').write_text('rules',encoding='utf8')
    for name,value in [('healthy_runs',lambda f:[]),('pending',lambda f:dict(confirms=[])),('home',lambda f:tmp_path),('rows',lambda *a:[])]:monkeypatch.setattr(chief,name,value)
    monkeypatch.setattr(chief.teamrun,'teams_config',lambda f:{})
    monkeypatch.setattr(chief.teamrun,'chief_roster',lambda *a:'')
    assert '"desktop_tasks"' in chief.prompt(SimpleNamespace(BOTS=bots))
