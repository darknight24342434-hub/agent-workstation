"""code_task：CEO 把改程式任務寫進桌面版收件匣（Operator 2026-10-25 定案）。只寫檔、不碰引擎。"""
import json

import chief


def setup(tmp_path, monkeypatch):
    engine = tmp_path / "engine"
    engine.mkdir()
    cfg = tmp_path / "mybots_desktop.json"
    cfg.write_text(json.dumps({"engine_root": str(engine)}), encoding="utf-8")
    monkeypatch.setattr(chief, "DESKTOP_CFG", cfg)
    repo = tmp_path / "repo"
    repo.mkdir()
    return engine, repo


def test_code_task_writes_one_inbox_job_and_replays(tmp_path, monkeypatch):
    engine, repo = setup(tmp_path, monkeypatch)
    action = {"type": "code_task", "repo": str(repo), "request": "修好登入頁"}
    first = chief.execute(None, action, "chief:m1:1")
    assert first["ok"] and first["queued"]
    jobs = list((engine / "inbox").glob("*.json"))
    assert len(jobs) == 1
    job = json.loads(jobs[0].read_text(encoding="utf-8"))
    assert job == dict(schema=1, request_id=first["request_id"], repo=str(repo), request="修好登入頁",
                       provider="codex", model="gpt-6.1-sol", fallback_provider="claude", fallback_model="sonnet")
    again = chief.execute(None, action, "chief:m1:1")
    assert again == dict(ok=True, request_id=first["request_id"], replayed=True)
    assert len(list((engine / "inbox").glob("*.json"))) == 1


def test_replay_of_rejected_job_reports_the_rejection(tmp_path, monkeypatch):
    engine, repo = setup(tmp_path, monkeypatch)
    action = {"type": "code_task", "repo": str(repo), "request": "x"}
    rid = chief.execute(None, action, "chief:m3:1")["request_id"]
    (engine / "outbox").mkdir()
    (engine / "outbox" / (rid + ".json")).write_text(
        json.dumps({"request_id": rid, "accepted": False, "error": "NOT_GIT_REPOSITORY"}), encoding="utf-8")
    result = chief.execute(None, action, "chief:m3:1")
    assert result["ok"] is False and "NOT_GIT_REPOSITORY" in result["error"]


def test_code_task_rejects_bad_fields(tmp_path, monkeypatch):
    engine, repo = setup(tmp_path, monkeypatch)
    bad = [{"type": "code_task", "repo": str(repo), "request": "x", "model": "fable"},
           {"type": "code_task", "repo": "relative", "request": "x"},
           {"type": "code_task", "repo": str(repo / "missing"), "request": "x"},
           {"type": "code_task", "repo": str(repo), "request": ""},
           {"type": "code_task", "repo": str(repo), "request": "x", "engine": "agy"}]
    for i, action in enumerate(bad):
        result = chief.execute(None, action, "chief:bad:%d" % i)
        assert result["ok"] is False, action
    assert not (engine / "inbox").exists() or not list((engine / "inbox").glob("*.json"))


def test_missing_config_is_reported_not_crashed(tmp_path, monkeypatch):
    monkeypatch.setattr(chief, "DESKTOP_CFG", tmp_path / "none.json")
    repo = tmp_path / "repo"
    repo.mkdir()
    result = chief.execute(None, {"type": "code_task", "repo": str(repo), "request": "x"}, "chief:m2:1")
    assert result["ok"] is False and result["code"] == "BAD_STATE"
    assert chief.desktop_tasks() is None


def test_desktop_snapshot_lists_only_ceo_tasks(tmp_path, monkeypatch):
    engine, _ = setup(tmp_path, monkeypatch)
    (engine / "inbox").mkdir()
    (engine / "inbox" / "q.json").write_text("{}", encoding="utf-8")
    tid = "aaaaaaaa-1111-1111-1111-111111111111"
    tasks = [{"task_id": tid, "origin": "ceo", "status": "needs_review", "reason": "REVIEW_FAILED",
              "request": "第一行\n第二行", "provider": "codex", "review": {"status": "failed"}},
             {"task_id": "b" * 36, "status": "completed", "request": "manual"}]
    (engine / "state.json").write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
    snap = chief.desktop_tasks()
    assert snap == {"queued": 1, "followups": [], "tasks": [dict(task=tid, short_task="aaaaaaaa", status="needs_review", reason="REVIEW_FAILED",
                                                 request="第一行", engine="codex", review="failed", merged_to=None)]}
    assert chief.execute(None, dict(type="code_task_followup", task=snap["tasks"][0]["task"], message="補上驗證"), "snapshot:full")["ok"]


def test_followup_queues_and_replays_exact_message(tmp_path, monkeypatch):
    engine, _ = setup(tmp_path, monkeypatch)
    action = dict(type="code_task_followup", task="12345678", message="改成保留原介面")
    result = chief.execute(None, action, "chief:follow:1")
    assert result["ok"] and result["queued"]
    jobs = list((engine / "inbox").glob("*.json"))
    assert len(jobs) == 1
    assert json.loads(jobs[0].read_text(encoding="utf8")) == dict(schema=1, request_id=result["request_id"],
            action="followup", task="12345678", message="改成保留原介面")
    assert chief.execute(None, action, "chief:follow:1")["replayed"]
    assert not chief.execute(None, {**action, "message": "不同內容"}, "chief:follow:1")["ok"]
    assert "等桌面引擎確認" in chief.action_summary(None, action, result)


def test_followup_refusal_is_reported_in_plain_words(tmp_path, monkeypatch):
    engine, _ = setup(tmp_path, monkeypatch)
    action = dict(type="code_task_followup", task="12345678-1234-1234-1234-123456789abc", message="繼續")
    first = chief.execute(None, action, "chief:follow:2")
    (engine / "outbox").mkdir()
    receipt = engine / "outbox" / (first["request_id"] + ".json")
    for code, text in [("ALREADY_MERGED", "已合併，請開新任務"), ("OWNER_EXIT_UNCONFIRMED", "尚未確認原執行者"),
                       ("TASK_NOT_FOUND", "找不到"), ("UNKNOWN_CODE", "無法安全續做")]:
        receipt.write_text(json.dumps(dict(accepted=False, error=code)), encoding="utf8")
        result = chief.execute(None, action, "chief:follow:2")
        assert not result["ok"] and text in result["error"]
        assert code not in result["error"]
    receipt.write_text(json.dumps(dict(accepted=True, task_id=action["task"])), encoding="utf8")
    assert chief.execute(None, action, "chief:follow:2")["task_id"] == action["task"]


def test_followup_rejects_invalid_task_message_and_extra_fields(tmp_path, monkeypatch):
    engine, _ = setup(tmp_path, monkeypatch)
    good = dict(type="code_task_followup", task="12345678", message="補充")
    bad = [{**good, "task": "123"}, {**good, "task": "../../file"}, {**good, "message": ""},
           {**good, "message": "x" * 4001}, {**good, "message": 1}, {**good, "engine": "codex"}]
    for i, action in enumerate(bad):
        assert not chief.execute(None, action, "bad-follow:" + str(i))["ok"]
    assert not (engine / "inbox").exists()


def test_snapshot_includes_followup_refusal_and_complete_task_id(tmp_path, monkeypatch):
    engine, _ = setup(tmp_path, monkeypatch)
    for phase in ("rejected", "failed"):
        (engine / "state.json").write_text(json.dumps(dict(tasks=[], followups={"r": dict(task_id="12345678-1234-1234-1234-123456789abc",
            phase=phase, receipt=dict(accepted=False, error="ALREADY_MERGED"))})), encoding="utf8")
        snap = chief.desktop_tasks()
        assert snap["followups"][0]["error"] == "已合併，請開新任務"
        assert snap["followups"][0]["task"] == "12345678-1234-1234-1234-123456789abc"
