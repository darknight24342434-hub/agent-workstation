"""收工結果檔必須最後發出；離線注入中斷，核對稽核與事件不重複。"""
import ast
import hashlib
import json
from pathlib import Path

import pytest

import forge
import protocol
import statestore
from test_wo1_protocol import env, dispatch_one, artifact, timeline


class Killed(BaseException):
    pass


def setup_done(env, monkeypatch):
    task = dispatch_one(env, monkeypatch)
    body = env.tmp / "body.md"
    body.write_bytes("成果正文\n驗證：讀回一致\n".encode("utf-8"))
    args = dict(task_id=task["task_id"], outcome="succeeded", changed="寫了成果檔", found="沒有問題", left="無",
                artifacts=[str(artifact(env))], body=str(body), retry_request=task["task_id"] + "-done")
    return task, args


def records(tid):
    logs = [json.loads(line) for line in forge.CEO_LOG.read_bytes().splitlines()]
    return ([r for r in logs if r.get("action") == "worker-done" and r.get("task_id") == tid],
            [e for e in timeline(task_id=tid) if e["type"] == "worker_done"])


def test_killed_immediately_after_atomic_result_has_ceo_and_timeline(env, monkeypatch):
    task, args = setup_done(env, monkeypatch)
    result = Path(task["result_path"])
    original = statestore.atomic_write
    def killed(path, raw):
        original(path, raw)
        if Path(path) == result:
            raise Killed()
    monkeypatch.setattr(statestore, "atomic_write", killed)
    with pytest.raises(Killed):
        protocol.worker_done(forge, **args)
    assert result.exists() and len(records(task["task_id"])[0]) == len(records(task["task_id"])[1]) == 1
    assert not (forge.TASKS / task["task_id"] / "worker_done.json").exists()
    monkeypatch.setattr(statestore, "atomic_write", original)
    assert protocol.worker_done(forge, **args)["ok"]
    assert len(records(task["task_id"])[0]) == len(records(task["task_id"])[1]) == 1


def test_killed_after_event_before_result_same_request_completes_once(env, monkeypatch):
    task, args = setup_done(env, monkeypatch)
    original = protocol.write_result
    def killed(*a, **kw):
        assert len(records(task["task_id"])[0]) == len(records(task["task_id"])[1]) == 1
        raise Killed()
    monkeypatch.setattr(protocol, "write_result", killed)
    with pytest.raises(Killed):
        protocol.worker_done(forge, **args)
    assert not Path(task["result_path"]).exists()
    monkeypatch.setattr(protocol, "write_result", original)
    done = protocol.worker_done(forge, **args)
    assert done["ok"] and Path(done["result_path"]).read_bytes().startswith("成果正文\n".encode("utf-8"))
    assert len(records(task["task_id"])[0]) == len(records(task["task_id"])[1]) == 1
    assert protocol.worker_done(forge, **args)["replayed"]


@pytest.mark.parametrize("point", ["log", "event"])
def test_killed_before_progress_flag_dedupes_from_durable_logs(env, monkeypatch, point):
    task, args = setup_done(env, monkeypatch)
    if point == "log":
        original = forge.log_ceo
        def killed(*a, **kw):
            original(*a, **kw)
            if a[0] == "worker-done":
                raise Killed()
        monkeypatch.setattr(forge, "log_ceo", killed)
    else:
        original = protocol.task_event
        def killed(*a, **kw):
            original(*a, **kw)
            raise Killed()
        monkeypatch.setattr(protocol, "task_event", killed)
    with pytest.raises(Killed):
        protocol.worker_done(forge, **args)
    if point == "log":
        monkeypatch.setattr(forge, "log_ceo", original)
    else:
        monkeypatch.setattr(protocol, "task_event", original)
    assert protocol.worker_done(forge, **args)["ok"]
    assert len(records(task["task_id"])[0]) == len(records(task["task_id"])[1]) == 1


def test_normal_result_is_byte_identical_to_before_fix1_writer(env, monkeypatch):
    task, args = setup_done(env, monkeypatch)
    events_before = protocol.read_timeline(forge, task_id=task["task_id"], limit=None, only_task=task["task_id"])
    done = protocol.worker_done(forge, **args)
    path = forge.TASKS / task["task_id"] / "worker_done.json"
    record = json.loads(path.read_bytes())
    before = Path(__file__).resolve().parent / "fixtures/baselines/d_chief_before_fix1_protocol.py"
    tree = ast.parse(before.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in ("write_result", "closure_block", "evidence_snapshot", "_worker_done")]
    namespace = dict(vars(protocol))
    captured = []
    namespace["atomic_or_unknown"] = lambda path, raw: captured.append(raw)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(before), "exec"), namespace)
    original_read = protocol.read_json
    namespace["read_json"] = lambda p, default=None: None if Path(p) == path else original_read(p, default)
    namespace["read_timeline"] = lambda *a, **kw: events_before
    evidence_bytes = []
    def capture_json(p, value):
        raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if Path(p).name.startswith("_protocol_evidence_"):
            evidence_bytes.append(raw)
        return raw
    namespace["write_json"] = capture_json
    namespace["write_receipt"] = lambda *a, **kw: None
    namespace["task_event"] = lambda *a, **kw: None
    with monkeypatch.context() as patch:
        patch.setattr(forge, "log_ceo", lambda *a, **kw: None)
        old = namespace["_worker_done"](forge, path.parent, args["outcome"], record["summary"], args["artifacts"],
                                       None, None, Path(args["body"]).read_text(encoding="utf-8"), args["retry_request"], None)
    old_sha = old["result_sha256"]
    assert evidence_bytes == [Path(done["evidence"]["path"]).read_bytes()]
    assert captured == [Path(done["result_path"]).read_bytes()]
    assert old_sha == done["result_sha256"] == hashlib.sha256(captured[0]).hexdigest()
    assert record["logged"] and record["evented"]


def test_event_failure_does_not_publish_result_and_retry_recovers(env, monkeypatch):
    task, args = setup_done(env, monkeypatch)
    original = protocol.task_event
    monkeypatch.setattr(protocol, "task_event", lambda *a, **kw: None)
    with pytest.raises(protocol.Reject, match="worker_done 事件"):
        protocol.worker_done(forge, **args)
    assert not Path(task["result_path"]).exists()
    monkeypatch.setattr(protocol, "task_event", original)
    assert protocol.worker_done(forge, **args)["ok"]
    assert len(records(task["task_id"])[0]) == len(records(task["task_id"])[1]) == 1


@pytest.mark.parametrize("bad_line", [b"not-json", b"[]", b"null", b'"text"', b"123", b"\xff"])
def test_worker_done_skips_bad_ceo_rows_and_dedupes_after_interruption(env, monkeypatch, bad_line):
    task, args = setup_done(env, monkeypatch)
    with forge.CEO_LOG.open("ab") as handle:
        handle.write(bad_line + b"\n")
    original = forge.log_ceo
    def killed(*a, **kw):
        original(*a, **kw)
        if a[0] == "worker-done":
            raise Killed()
    monkeypatch.setattr(forge, "log_ceo", killed)
    with pytest.raises(Killed):
        protocol.worker_done(forge, **args)
    monkeypatch.setattr(forge, "log_ceo", original)
    done = protocol.worker_done(forge, **args)
    assert done["ok"] and Path(done["result_path"]).exists()
    assert protocol.worker_done(forge, **args)["replayed"]
    logs = protocol._worker_done_logs(forge)
    assert len([r for r in logs if r.get("action") == "worker-done" and r.get("task_id") == task["task_id"]]) == 1
    assert len([e for e in timeline(task_id=task["task_id"]) if e["type"] == "worker_done"]) == 1


@pytest.mark.parametrize("leading", [b"x", "中".encode("utf-8")])
def test_worker_done_logs_reads_only_five_mb_and_skips_partial_first_line(env, monkeypatch, leading):
    limit = 5 * 1024 * 1024
    wanted = dict(action="worker-done", task_id="假工單", revision=1)
    # 尾窗從一段合法 JSON 後半部開始；不能把截斷首行誤當完整物件。
    partial = b'{"partial":true}'
    tail = partial + b"\n" + json.dumps(wanted, ensure_ascii=False).encode("utf-8") + b"\n"
    raw = b'{"old":true}\n' + leading * limit + b"\n" + b" " * (limit - len(tail)) + tail
    forge.CEO_LOG.write_bytes(raw)
    original = Path.open
    reads = []
    class TailReader:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.handle.close()
        def seek(self, *args):
            return self.handle.seek(*args)
        def read(self, size=-1):
            reads.append((self.handle.tell(), size))
            assert size == limit
            return self.handle.read(size)
    def guarded(path, *a, **kw):
        handle = original(path, *a, **kw)
        return TailReader(handle) if path == forge.CEO_LOG else handle
    monkeypatch.setattr(Path, "open", guarded)
    assert protocol._worker_done_logs(forge) == [wanted]
    assert reads == [(len(raw) - limit, limit)]
