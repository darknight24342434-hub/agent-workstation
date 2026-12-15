"""W4 offline contract tests: transport, submission, evidence, no real jobs/models."""
import hashlib
import io
import json
import sys
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import fusion_client as client

JOB = "job_20261015_120000"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # Explicit fake endpoint, shared with the external PM verification harness.
    monkeypatch.setattr(client, "BASE", "http://127.0.0.1:1")
    monkeypatch.setenv("FAKE_BASE", client.BASE)
    def forbidden(*args, **kwargs):
        pytest.fail("W4 must not call a real network, model, or process")
    monkeypatch.setattr(client, "_open", forbidden)
    monkeypatch.setattr(forge, "engine_once", forbidden)
    monkeypatch.setattr(forge.subprocess, "run", forbidden)
    monkeypatch.setattr(forge.subprocess, "Popen", forbidden)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    for attr, name in (("BOTS", "bots"), ("TASKS", "tasks"), ("CEO_LOG", "ceo_log.jsonl")):
        monkeypatch.setattr(forge, attr, tmp_path / name)
    monkeypatch.setattr(client, "JOBS", tmp_path / "jobs")
    ticks = iter(datetime(2026, 10, 15, 12, 0) + timedelta(seconds=n) for n in range(300))
    monkeypatch.setattr(forge, "now", lambda: next(ticks))
    forge.cmd_create(SimpleNamespace(id="tester", name="測試員", role="查證",
                                     engine="codex", model="gpt-6-astra"))
    forge.remember("tester", "已知事實", tier="profile")
    calls = []
    def resolve(name):
        calls.append(("resolve", name))
        return tmp_path / (name + ".exe")
    monkeypatch.setattr(forge.toolpath, "resolve", resolve)
    monkeypatch.setattr(client, "health", lambda: calls.append(("health",)) or {"ok": True})
    monkeypatch.setattr(client, "validate", lambda b: calls.append(("validate", b)) or {"ok": True})
    def submit(body):
        calls.append(("submit", body))
        return dict(job_id=JOB, result_path=str(client.JOBS / (JOB + ".result.md")))
    monkeypatch.setattr(client, "submit", submit)
    return tmp_path, calls


def args(**kw):
    return SimpleNamespace(**(dict(bot="tester", task="產出測試成果", attach=[],
        from_routine=None, local=False, step_limit=60, token_limit=600000) | kw))


def read_ref():
    refs = list(forge.TASKS.glob("*/job_ref.json"))
    assert len(refs) == 1
    return refs[0], json.loads(refs[0].read_text(encoding="utf-8"))


def status(ref):
    return forge.cmd_task_status(SimpleNamespace(task_id=ref["task_id"]))


def complete(sandbox):
    root, calls = sandbox
    forge.cmd_assign(args())
    path, ref = read_ref()
    artifact = forge.BOTS / "tester/uploads/成果.txt"
    artifact.write_text("成果物", encoding="utf-8")
    data = artifact.read_bytes()
    result = Path(ref["result_path"])
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text("成果\n檔案：%s｜%d｜%s\n" % (artifact, len(data), sha(data)), encoding="utf-8")
    receipt = client.JOBS / (JOB + ".qc.r1.json")
    save(receipt, dict(job_id=JOB, round=1, verdict="PASS", readonly_ok=True,
                      qc="deepseek", executor="codex", qc_family="DeepSeek", executor_family="GPT"))
    progress = dict(job_id=JOB, status="完成", completion_file_seen=True,
                    result_bytes=len(result.read_bytes()), qc_status="PASS", qc_verdict="PASS",
                    qc_readonly_ok=True, qc_verified_at="2026-10-15T12:00:00Z",
                    qc_reviewer="deepseek", qc_round=1, qc_receipt_path=str(receipt),
                    qc_receipt_sha256=sha(receipt.read_bytes()), qc_result_sha256=sha(result.read_bytes()))
    save(client.job_path(JOB, ".progress.json"), progress)
    return path, ref, artifact, result, receipt, progress


def test_assign_body_and_receipt(sandbox, capsys):
    root, calls = sandbox
    before = (forge.BOTS / "tester/memory/log.md").read_bytes()
    assert forge.cmd_assign(args(task="任務" * 30, step_limit=80, token_limit=900000)) == 0
    path, ref = read_ref()
    assert [c[0] for c in calls] == ["resolve", "resolve", "health", "validate", "submit"]
    assert [c[1] for c in calls[:2]] == ["python", "codex"]
    body = calls[-1][1]
    assert body["title"] == "[bot:tester] " + ("任務" * 30)[:40]
    assert body["executor"] == "codex" and body["model"] == "gpt-6-astra"
    assert body["pm"] == "BotForge/tester" and body["qc"] == "claude"  # codex executor -> ladder first rung "claude"
    assert body["stepLimit"] == 80 and body["tokenLimit"] == 900000
    assert body["workDir"] == str(forge.BOTS / "tester/uploads")
    assert 'source="bot-memory"' in body["task"] and 'source="ceo"' in body["task"]
    assert "收工前請在 PowerShell 執行" in body["task"] and "PROTECTED_DIFF: n" in body["task"]  # codex/claude keep the compare duty
    # WO1 (2026-10-19): Claude/Codex bots write the result file through worker-done (body + closure in one write)
    assert "由 worker-done 寫本工單的結果檔（result_path）" in body["task"] and "寫後讀回" in body["task"]
    assert "complete_task" not in body["task"]
    tid = ref["task_id"]
    assert "TASK_ID＝%s（嘗試 %s）" % (tid, tid) in body["task"]
    assert "worker-done --task %s" % tid in body["task"] and "status --json --task %s" % tid in body["task"]
    assert "ask --task %s" % tid in body["task"] and "--retry-request %s-done" % tid in body["task"]
    assert ref["protocol"] == 2 and ref["attempt_id"] == tid and ref["run_id"] is None and ref["retry_of"] is None
    assert "已知事實" in body["task"] and "結果檔" in body["task"] and "附件：無" in body["task"]
    assert ref["state"] == "accepted" and ref["job_id"] == JOB
    assert ref["job_path"] == str(client.JOBS / (JOB + ".job.json"))
    assert not (path.parent / "result.md").exists()
    assert (forge.BOTS / "tester/memory/log.md").read_bytes() == before
    audit = [json.loads(x) for x in forge.CEO_LOG.read_text(encoding="utf-8").splitlines()][-1]
    assert audit["action"] == "assign" and audit["mode"] == "8791" and audit["job_id"] == JOB
    assert "FORGE_ASSIGN_JSON:" in capsys.readouterr().out


def test_attach_and_routine_limits(sandbox):
    root, calls = sandbox
    source = root / "中文附件.txt"
    source.write_text("附件原文", encoding="utf-8")
    forge.cmd_assign(args(attach=[str(source), str(source)], from_routine="daily",
                          step_limit=99, token_limit=999))
    body = calls[-1][1]
    copied = list((forge.BOTS / "tester/uploads").glob("*_中文附件.txt"))
    assert len(copied) == 2 and all(p.read_bytes() == source.read_bytes() for p in copied)
    assert all(str(p) in body["task"] for p in copied)
    assert "routine:daily" in body["conclusion"]
    assert (body["stepLimit"], body["tokenLimit"]) == (60, 600000)
    assert read_ref()[1]["from_routine"] == "daily"


@pytest.mark.parametrize("engine,model", [("claude", "haiku"), ("claude", "claude-opus-5-5")])
def test_claude_body(sandbox, engine, model):
    p = forge.BOTS / "tester/profile.json"
    b = json.loads(p.read_text(encoding="utf-8"))
    b.update(engine=engine, model=model)
    save(p, b)
    forge.cmd_assign(args())
    body = sandbox[1][-1][1]
    assert (body["executor"], body["model"], body["qc"]) == (engine, model, "codex")  # claude executor -> ladder first rung "codex"


@pytest.mark.parametrize("field,value,code", [
    ("box", "PCS", "BOX_UNSUPPORTED"), ("engine", "hermes", "ENGINE_UNSUPPORTED_ON_8791"),
    ("model", "unknown", "MODEL_UNSUPPORTED"), ("model", "gpt-unlisted-w12", "MODEL_UNSUPPORTED")])
def test_preflight_profile_rejections(sandbox, capsys, field, value, code):
    p = forge.BOTS / "tester/profile.json"
    b = json.loads(p.read_text(encoding="utf-8")); b[field] = value; save(p, b)
    with pytest.raises(SystemExit) as caught:
        forge.cmd_assign(args())
    assert caught.value.code == 3
    assert not any(c[0] in ("health", "validate", "submit") for c in sandbox[1])
    assert code in capsys.readouterr().out


# 2026-10-19: agy (Gemini) bots dispatch as the 8791 engine-loop executor; the Gemini model id travels in `model`.
def test_agy_bot_dispatches_as_engine_loop(sandbox, capsys):
    root, calls = sandbox
    p = forge.BOTS / "tester/profile.json"
    b = json.loads(p.read_text(encoding="utf-8"))
    b.update(engine="agy", model="gemini-4-argon-low")
    save(p, b)
    assert forge.cmd_assign(args()) == 0
    assert [c[0] for c in calls] == ["resolve", "resolve", "resolve", "health", "validate", "submit"]
    assert [c[1] for c in calls[:3]] == ["python", "antigravity-cli", "agy-accounts"]  # both agy tools must resolve
    body = calls[-1][1]
    assert (body["executor"], body["model"], body["qc"]) == ("engine", "gemini-4-argon-low", "codex")
    assert body["pm"] == "BotForge/tester" and body["stepLimit"] == 60 and body["tokenLimit"] == 600000
    # engine-loop contract: the bot cannot run protected_compare (path circle); the dispatcher does it at tas\x6b-status
    assert "引擎層代理" in body["task"] and "收工前請在 PowerShell 執行" not in body["task"] and "PROTECTED_DIFF 與前基線" in body["task"]
    assert "每項產物在結果檔以獨立一行列出" in body["task"]
    assert "complete_task 的 summary" in body["task"] and "寫後讀回」由代理完成" in body["task"]
    # WO1: engine-loop bots cannot run forge.py; they copy the closure block into the summary instead
    assert "## 結案（worker_done）" in body["task"] and "跑不了 forge.py" in body["task"]
    assert "worker-done --task" not in body["task"]
    path, ref = read_ref()
    assert ref["state"] == "accepted" and ref["job_id"] == JOB
    assert (ref["executor"], ref["model"], ref["executor_spec"]) == ("agy", "gemini-4-argon-low", "engine-loop:gemini-4-argon-low")
    audit = [json.loads(x) for x in forge.CEO_LOG.read_text(encoding="utf-8").splitlines()][-1]
    assert audit["action"] == "assign" and audit["mode"] == "8791" and audit["job_id"] == JOB
    assert "FORGE_ASSIGN_JSON:" in capsys.readouterr().out


def test_agy_tool_missing_rejects_before_submit(sandbox, monkeypatch, capsys):
    p = forge.BOTS / "tester/profile.json"
    b = json.loads(p.read_text(encoding="utf-8"))
    b.update(engine="agy", model="gemini-4-argon-low")
    save(p, b)
    def resolve(name):
        if name == "agy-accounts":
            raise forge.toolpath.ToolNotFound("switcher missing")
        return sandbox[0] / (name + ".exe")
    monkeypatch.setattr(forge.toolpath, "resolve", resolve)
    with pytest.raises(SystemExit) as caught:
        forge.cmd_assign(args())
    assert caught.value.code == 3
    assert "TOOL_UNAVAILABLE" in capsys.readouterr().out
    assert not any(c[0] in ("health", "validate", "submit") for c in sandbox[1])


@pytest.mark.parametrize("tamper,expected", [
    (None, "qc_pass"),
    ("plain_engine_in_receipt", "executed"),  # receipt must carry the engine-loop spec, not the bot engine name
    ("same_family_qc", "executed"),  # gemini reviewing a Google executor is not independent
    ("wrong_family", "executed"),
])
def test_agy_receipt_verification(sandbox, tamper, expected):
    path, ref, artifact, result, receipt, progress = complete(sandbox)
    ref.update(executor="agy", model="gemini-4-argon-low", executor_spec="engine-loop:gemini-4-argon-low")
    save(path, ref)
    r = json.loads(receipt.read_text(encoding="utf-8"))
    r.update(executor="engine-loop:gemini-4-argon-low", executor_family="Google", qc="codex", qc_family="GPT")
    if tamper == "plain_engine_in_receipt":
        r["executor"] = "agy"
    elif tamper == "same_family_qc":
        r.update(qc="gemini", qc_family="Google")
        progress["qc_reviewer"] = "gemini"
    elif tamper == "wrong_family":
        r["executor_family"] = "GPT"
    save(receipt, r)
    progress.update(qc_reviewer=progress.get("qc_reviewer") if tamper == "same_family_qc" else "codex",
                    qc_receipt_sha256=sha(receipt.read_bytes()))
    save(client.job_path(JOB, ".progress.json"), progress)
    status(ref)
    after = read_ref()[1]
    assert after["state"] == expected
    assert after["protected_diff"] == 0 and (path.parent / "protected_after.json").is_file()  # dispatcher-side compare


def test_missing_workdir(sandbox, capsys):
    uploads = forge.BOTS / "tester/uploads"
    uploads.rename(uploads.with_name("uploads_saved"))
    with pytest.raises(SystemExit) as caught:
        forge.cmd_assign(args())
    assert caught.value.code == 3
    assert "WORKDIR_MISSING" in capsys.readouterr().out
    assert not any(c[0] == "submit" for c in sandbox[1])


def test_tool_resolution_failure(sandbox, monkeypatch, capsys):
    def missing(name):
        raise forge.toolpath.ToolNotFound("missing")
    monkeypatch.setattr(forge.toolpath, "resolve", missing)
    with pytest.raises(SystemExit) as caught:
        forge.cmd_assign(args())
    assert caught.value.code == 3
    assert "TOOL_UNAVAILABLE" in capsys.readouterr().out
    assert not sandbox[1]


@pytest.mark.parametrize("stage,code", [("health", "FUSION_DOWN"), ("validate", "VALIDATE_FAILED"),
                                       ("submit", "SUBMIT_FAILED")])
def test_fail_closed(sandbox, monkeypatch, capsys, stage, code):
    def fail(*a):
        sandbox[1].append((stage + "_failed",))
        raise client.FusionError(code, 422 if stage == "validate" else None)
    monkeypatch.setattr(client, stage, fail)
    with pytest.raises(SystemExit) as caught:
        forge.cmd_assign(args())
    assert caught.value.code == 2
    assert read_ref()[1]["state"] == "failed"
    assert code in capsys.readouterr().out
    assert not any(c[0] == "submit" for c in sandbox[1])


@pytest.mark.parametrize("error", [client.FusionError("UNVERIFIED_SUBMIT"), TimeoutError()])
def test_unknown_submit_no_retry(sandbox, monkeypatch, capsys, error):
    called = []
    def uncertain(body):
        called.append(1)
        assert read_ref()[1]["state"] == "unknown"  # durable before external side effect
        raise error
    monkeypatch.setattr(client, "submit", uncertain)
    with pytest.raises(SystemExit):
        forge.cmd_assign(args())
    _, ref = read_ref()
    assert ref["state"] == "unknown" and len(called) == 1
    with pytest.raises(SystemExit):
        status(ref)
    assert len(called) == 1 and "UNVERIFIED_SUBMIT" in capsys.readouterr().out


def test_local_explicit_and_never_remembers_completion(sandbox, monkeypatch):
    called = []
    monkeypatch.setattr(forge, "engine_once", lambda b, p, d: called.append(p) or "本機測試")
    before = (forge.BOTS / "tester/memory/log.md").read_bytes()
    forge.cmd_assign(args(local=True))
    assert len(called) == 1 and not sandbox[1]
    assert not list(forge.TASKS.glob("*/job_ref.json"))
    assert next(forge.TASKS.glob("*/result.md")).read_text(encoding="utf-8") == "本機測試\n"
    assert (forge.BOTS / "tester/memory/log.md").read_bytes() == before
    with pytest.raises(SystemExit):
        forge.cmd_assign(args(local=True, from_routine="daily"))
    assert len(called) == 1


def test_three_states_and_memory_once(sandbox):
    path, ref, artifact, result, receipt, progress = complete(sandbox)
    before = (forge.BOTS / "tester/memory/log.md").read_text(encoding="utf-8")
    pending = dict(progress, status="進行中", qc_status="未啟動", qc_verdict=None,
                   completion_file_seen=False, result_bytes=0)
    save(client.job_path(JOB, ".progress.json"), pending)
    status(ref)
    assert read_ref()[1]["state"] == "accepted"
    save(client.job_path(JOB, ".progress.json"), dict(progress, qc_status="驗收中", qc_verdict=None))
    status(ref)
    assert read_ref()[1]["state"] == "executed"
    assert (forge.BOTS / "tester/memory/log.md").read_text(encoding="utf-8") == before
    save(client.job_path(JOB, ".progress.json"), progress)
    status(ref); status(ref)
    assert read_ref()[1]["state"] == "qc_pass"
    assert (path.parent / "result.md").read_bytes() == result.read_bytes()
    manifest = json.loads((path.parent / "artifacts.json").read_text(encoding="utf-8"))
    assert manifest == [dict(path=str(artifact), bytes=len(artifact.read_bytes()), sha256=sha(artifact.read_bytes()))]
    assert (forge.BOTS / "tester/memory/log.md").read_text(encoding="utf-8").count("完成任務") == 1
    artifact.write_text("被改過", encoding="utf-8")
    status(ref)
    assert read_ref()[1]["state"] == "executed"


@pytest.mark.parametrize("tamper", [
    "artifact", "missing_artifact", "result", "receipt", "same_family",
    "wrong_job", "wrong_executor", "wrong_round", "readonly", "status_only", "receipt_missing",
    "missing_manifest", "malformed_manifest", "relative_manifest", "duplicate_manifest",
])
def test_unverified_evidence_never_passes(sandbox, tamper):
    path, ref, artifact, result, receipt, progress = complete(sandbox)
    if tamper == "artifact":
        artifact.write_text("changed", encoding="utf-8")
    elif tamper == "missing_artifact":
        artifact.rename(artifact.with_suffix(".saved"))
    elif tamper == "result":
        result.write_text(result.read_text(encoding="utf-8") + "changed", encoding="utf-8")
    elif tamper == "receipt":
        receipt.write_text(receipt.read_text(encoding="utf-8") + " ", encoding="utf-8")
    elif tamper in ("same_family", "wrong_job", "wrong_executor", "wrong_round"):
        r = json.loads(receipt.read_text(encoding="utf-8"))
        key, value = {"same_family": ("qc_family", "GPT"), "wrong_job": ("job_id", "job_20000101_000000"),
                      "wrong_executor": ("executor", "claude"), "wrong_round": ("round", 2)}[tamper]
        r[key] = value; save(receipt, r)
        progress["qc_receipt_sha256"] = sha(receipt.read_bytes())
    elif tamper == "readonly":
        progress["qc_readonly_ok"] = False
    elif tamper == "status_only":
        progress["qc_verdict"] = None
    elif tamper == "receipt_missing":
        receipt.rename(receipt.with_suffix(".saved"))
    else:
        line = result.read_text(encoding="utf-8").splitlines()[-1]
        text = {"missing_manifest": "成果", "malformed_manifest": line + "\n檔案：broken",
                "relative_manifest": "檔案：relative.txt｜3｜" + "a" * 64,
                "duplicate_manifest": line + "\n" + line}[tamper]
        result.write_text(text, encoding="utf-8")
        progress["qc_result_sha256"] = sha(result.read_bytes())
    save(client.job_path(JOB, ".progress.json"), progress)
    status(ref)
    assert read_ref()[1]["state"] == "executed"
    assert "完成任務" not in (forge.BOTS / "tester/memory/log.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("changes", [{"status": "失敗"}, {"status": "停止"},
                                    {"qc_status": "兩驗不過", "qc_verdict": "FAIL"}])
def test_failed_progress(sandbox, changes):
    _, ref, _, _, _, progress = complete(sandbox)
    save(client.job_path(JOB, ".progress.json"), progress | changes)
    assert status(ref) == 2 and read_ref()[1]["state"] == "failed"


def test_missing_progress_unknown_then_recovery(sandbox, capsys):
    forge.cmd_assign(args())
    _, ref = read_ref()
    with pytest.raises(SystemExit):
        status(ref)
    assert read_ref()[1]["state"] == "unknown"
    save(client.job_path(JOB, ".progress.json"), dict(job_id=JOB, status="待派"))
    assert status(ref) == 0 and read_ref()[1]["state"] == "accepted"
    assert len([x for x in sandbox[1] if x[0] == "submit"]) == 1


@pytest.mark.parametrize("tid", ["../outside", "task_bad", "task_20261015_120000_../../x"])
def test_status_rejects_traversal(sandbox, tid):
    with pytest.raises(SystemExit):
        forge.cmd_task_status(SimpleNamespace(task_id=tid))


class Response:
    def __init__(self, status, body):
        self.status, self.body = status, body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        return self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()


def wire(monkeypatch, responses):
    seen = []
    stream = iter(responses)
    def open_request(req, timeout):
        seen.append((req, timeout))
        value = next(stream)
        if isinstance(value, BaseException):
            raise value
        return value
    monkeypatch.setattr(client, "_open", open_request)
    return seen


def test_client_fresh_tokens_headers_and_utf8(monkeypatch, tmp_path):
    job = dict(job_id=JOB, result_path=str(tmp_path / "結果.md"))
    seen = wire(monkeypatch, [
        Response(200, {"token": "secret-1"}), Response(200, {"ok": True}),
        Response(200, {"token": "secret-2"}), Response(200, {"ok": True}),
        Response(200, {"token": "secret-3"}), Response(201, {"job": job}),
    ])
    client.health(); client.validate({"task": "中文"}); assert client.submit({"task": "中文"}) == job
    assert len(seen) == 6 and all(timeout == 30 for _, timeout in seen)
    for i, (req, _) in enumerate(seen):
        headers = {k.lower(): v for k, v in req.header_items()}
        assert headers["x-fusion-client"] == client.CLIENT
        if i % 2:
            assert headers["x-agent-loop-token"] == "secret-%d" % ((i + 1) // 2)
        else:
            assert "x-agent-loop-token" not in headers
    assert json.loads(seen[-1][0].data)["task"] == "中文"


@pytest.mark.parametrize("error", [
    TimeoutError("sensitive-token"), ConnectionResetError("sensitive-token"),
    urllib.error.URLError("sensitive-token")])
def test_client_submit_uncertain_sanitized(monkeypatch, error):
    seen = wire(monkeypatch, [Response(200, {"token": "sensitive-token"}), error])
    with pytest.raises(client.FusionError, match="UNVERIFIED_SUBMIT") as caught:
        client.submit({})
    assert "sensitive-token" not in str(caught.value) and len(seen) == 2


@pytest.mark.parametrize("response", [
    Response(201, b"not JSON sensitive-token"), Response(201, []), Response(201, {}),
    Response(201, {"job": {"job_id": JOB}}), Response(201, {"job": {"job_id": "../x", "result_path": "relative"}}),
])
def test_client_malformed_submission_is_unknown(monkeypatch, response):
    seen = wire(monkeypatch, [Response(200, {"token": "sensitive-token"}), response])
    with pytest.raises(client.FusionError, match="UNVERIFIED_SUBMIT"):
        client.submit({})
    assert len(seen) == 2


@pytest.mark.parametrize("status_code", [200, 202, 302, 400, 422, 500])
def test_client_non_201_never_accepts_or_retries(monkeypatch, status_code):
    seen = wire(monkeypatch, [Response(200, {"token": "sensitive-token"}),
                              Response(status_code, {"token": "sensitive-token"})])
    with pytest.raises(client.FusionError, match="SUBMIT_FAILED") as caught:
        client.submit({})
    assert "sensitive-token" not in str(caught.value) and len(seen) == 2


def test_http_error_does_not_echo_body_or_token(monkeypatch):
    error = urllib.error.HTTPError(client.BASE, 422, "sensitive-token", {},
                                   io.BytesIO(b"sensitive-token"))
    wire(monkeypatch, [Response(200, {"token": "sensitive-token"}), error])
    with pytest.raises(client.FusionError, match="VALIDATE_FAILED") as caught:
        client.validate({})
    assert "sensitive-token" not in str(caught.value)


def test_session_and_health_fail_closed(monkeypatch):
    wire(monkeypatch, [urllib.error.URLError("sensitive-token")])
    with pytest.raises(client.FusionError, match="FUSION_DOWN"):
        client.health()
    wire(monkeypatch, [Response(200, {"token": "x"}), Response(200, {"ok": False})])
    with pytest.raises(client.FusionError, match="FUSION_DOWN"):
        client.health()
    wire(monkeypatch, [Response(200, {})])
    with pytest.raises(client.FusionError, match="FUSION_NO_TOKEN"):
        client.session_token()


def test_redirect_is_disabled():
    assert client.NoRedirect().redirect_request(None, None, 307, "", {}, "http://other") is None


def test_progress_readback_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "JOBS", tmp_path)
    p = client.job_path(JOB, ".progress.json")
    save(p, dict(job_id="job_20000101_000000", status="完成"))
    with pytest.raises(client.FusionError, match="PROGRESS_UNAVAILABLE"):
        client.job_progress(JOB)
    with pytest.raises(client.FusionError, match="BAD_JOB_ID"):
        client.job_progress("../secret")


def test_cli_routes_new_options(sandbox, monkeypatch):
    captured = []
    monkeypatch.setattr(forge, "cmd_assign", lambda a: captured.append(a) or 0)
    monkeypatch.setattr(sys, "argv", ["forge.py", "assign", "tester", "--task", "作業",
        "--attach", "a", "b", "--attach", "c", "--step-limit", "75", "--token-limit", "800000"])
    assert forge.main() == 0
    a = captured[0]
    assert a.attach == ["a", "b", "c"] and not a.local
    assert a.step_limit == 75 and a.token_limit == 800000


@pytest.mark.parametrize("token", ["secret\\r\\nInjected: value", "secret value", "秘密", "x" * 513])
def test_invalid_token_never_reaches_request_headers(monkeypatch, token):
    seen = wire(monkeypatch, [Response(200, {"token": token})])
    with pytest.raises(client.FusionError, match="FUSION_NO_TOKEN") as caught:
        client.submit({})
    assert token not in str(caught.value) and len(seen) == 1


def test_transport_value_error_is_sanitized(monkeypatch):
    wire(monkeypatch, [Response(200, {"token": "secret"}), ValueError("secret")])
    with pytest.raises(client.FusionError, match="UNVERIFIED_SUBMIT") as caught:
        client.submit({})
    assert "secret" not in str(caught.value)


def test_global_socket_guard_is_active():
    import socket
    with pytest.raises(pytest.fail.Exception, match="LIVE_NETWORK_FORBIDDEN"):
        socket.create_connection(("127.0.0.1", 1))


@pytest.mark.parametrize("executor,family,qc,qc_family", [
    ("codex", "GPT", "deepseek", "DeepSeek"),
    ("claude", "Anthropic", "deepseek", "DeepSeek"),
    ("claude", "Anthropic", "gemini", "Google"),
    ("codex", "GPT", "gemini", "Google"),
])
def test_actual_8791_governance_families(sandbox, executor, family, qc, qc_family):
    path, ref, artifact, result, receipt, progress = complete(sandbox)
    ref.update(executor=executor, executor_spec=executor)  # codex/claude: spec == engine name
    save(path, ref)
    r = json.loads(receipt.read_text(encoding="utf-8"))
    r.update(executor=executor, executor_family=family, qc=qc, qc_family=qc_family)
    save(receipt, r)
    progress.update(qc_reviewer=qc, qc_receipt_sha256=sha(receipt.read_bytes()))
    save(client.job_path(JOB, ".progress.json"), progress)
    status(ref)
    assert read_ref()[1]["state"] == "qc_pass"


@pytest.mark.parametrize("engine,model,expected", [
    ("codex", "gpt-6-astra", "claude"), ("claude", "haiku", "codex"), ("claude", "claude-opus-5-5", "codex"),
    ("agy", "gemini-4-argon", "codex"), ("something-else", "x", "codex"),
])
def test_new_assign_never_uses_deepseek_and_picks_other_family(engine, model, expected):
    # The operator-approved QC fallback ladder (qc.py QC_LADDER_BY_FAMILY) has no DeepSeek rung;
    # new jobs get the first rung for the executor's family; the deepseek entries elsewhere model OLD receipts.
    assert forge.qc_for_engine(engine) == expected
    assert forge.qc_for_engine(engine) != "deepseek"


def test_r10_fable_not_dispatched(sandbox, capsys):
    p = forge.BOTS / "tester/profile.json"
    b = json.loads(p.read_text(encoding="utf-8"))
    b.update(engine="claude", model="claude-fable-5")
    save(p, b)
    with pytest.raises(SystemExit):
        forge.cmd_assign(args())
    assert "R10" in capsys.readouterr().out
    assert not any(c[0] in ("health", "validate", "submit") for c in sandbox[1])


# Regression for the two explicit R1 failures. All tokens below are synthetic.
@pytest.mark.parametrize("case", [
    "timeout", "runtime", "value", "http", "bad_json", "bad_token",
    "bad_health", "bad_validate", "bad_job",
])
def test_diagnostics_clear_credentials_including_locals(monkeypatch, case):
    import traceback
    marker = "SYNTHETIC_W4_CREDENTIAL_6792"
    operation = client.submit
    responses = [Response(200, {"token": marker})]
    if case == "timeout":
        responses += [TimeoutError(marker)]
    elif case == "runtime":
        responses += [RuntimeError(marker)]
    elif case == "value":
        responses += [ValueError(marker)]
    elif case == "http":
        responses += [urllib.error.HTTPError(client.BASE, 422, marker,
                       {"X-Agent-Loop-Token": marker}, io.BytesIO(marker.encode()))]
        operation = client.validate
    elif case == "bad_json":
        responses += [Response(201, marker.encode())]
    elif case == "bad_token":
        responses = [Response(200, {"token": marker + " invalid"})]
    elif case == "bad_health":
        responses += [Response(200, {"ok": False, "echo": marker})]
        operation = lambda body: client.health()
    elif case == "bad_validate":
        responses += [Response(200, {"ok": False, "echo": marker})]
        operation = client.validate
    else:
        responses += [Response(201, {"job": {"echo": marker}})]
    seen = wire(monkeypatch, responses)
    with pytest.raises(client.FusionError) as caught:
        operation({})
    error = caught.value
    tb = error.__traceback__
    # Caller owns the synthetic marker; inspect every client frame and its chains.
    while tb and tb.tb_frame.f_code.co_filename != client.__file__:
        tb = tb.tb_next
    assert tb is not None
    rendered = "".join(traceback.TracebackException(type(error), error, tb,
                        capture_locals=True).format())
    assert marker not in rendered
    assert len(seen) == len(responses)
    if case in {"timeout", "runtime", "value", "bad_json"}:
        assert error.code == "UNVERIFIED_SUBMIT"
        assert error.__context__ is None and error.__cause__ is None


def test_missing_fusion_mock_fails_before_session_access():
    with pytest.raises(pytest.fail.Exception, match="W4 must not call a real network"):
        client.session_token()


def test_audit_guard_blocks_original_socket_alias(request):
    import socket
    # Look up this suite's conftest by file: web/tests has its own conftest module too.
    here = Path(__file__).resolve().parent / "conftest.py"
    conftest = next(m for m in request.config.pluginmanager.get_plugins()
                    if getattr(m, "__file__", None) and Path(m.__file__).resolve() == here)
    assert conftest._AUDIT_ACTIVE
    with socket.socket() as sock:
        with pytest.raises(pytest.fail.Exception, match="offline audit blocked socket.connect"):
            conftest._ORIGINAL_CONNECT(sock, ("127.0.0.1", 1))


def test_audit_guard_blocks_dns():
    import socket
    with pytest.raises(pytest.fail.Exception, match="offline audit blocked socket.getaddrinfo"):
        socket.getaddrinfo("localhost", 1)


def test_audit_guard_blocks_process_event():
    # Audit event raised before OS process creation, without invoking an executable.
    with pytest.raises(pytest.fail.Exception, match="offline audit blocked subprocess.Popen"):
        sys.audit("subprocess.Popen", "unreachable", [], None, None)
