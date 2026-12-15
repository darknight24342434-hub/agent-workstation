import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import statestore as store


def audit(key=None):
    return dict(ts=datetime.now(timezone.utc).isoformat(), action="state", result="OK", op_key=key)


def test_lock_exclusion_and_release(tmp_path):
    lock = tmp_path / ".lock"
    with store.FileLock(lock):
        meta = json.loads(lock.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid() and meta["time"] > 0
        with pytest.raises(store.StateError, match="LOCK_BUSY"):
            with store.FileLock(lock, timeout=0.05):
                pytest.fail("lock was acquired twice")
    assert not lock.exists()
    with store.FileLock(lock):
        pass


def test_orphan_recovery_and_live_lock_protection(tmp_path):
    lock = tmp_path / ".lock"
    lock.write_text(json.dumps(dict(pid=999999999, time=time.time() - 601)), encoding="utf-8")
    with store.FileLock(lock):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert len(list(tmp_path.glob(".lock.orphan.*"))) == 1
    lock.write_text(json.dumps(dict(pid=os.getpid(), time=time.time() - 601)), encoding="utf-8")
    with pytest.raises(store.StateError, match="LOCK_BUSY"):
        with store.FileLock(lock, timeout=0.05):
            pytest.fail("stole a live lock")


def test_atomic_replace_failure_never_partially_overwrites(tmp_path, monkeypatch):
    path = tmp_path / "state.txt"
    path.write_bytes(b"old")
    original = store.os.replace
    def fail(src, dst):
        if Path(dst) == path:
            raise OSError("injected replacement failure")
        return original(src, dst)
    monkeypatch.setattr(store.os, "replace", fail)
    with pytest.raises(OSError, match="injected"):
        store.atomic_write(path, b"new complete content")
    assert path.read_bytes() == b"old"
    assert [x.read_bytes() for x in tmp_path.glob(".*.tmp")] == [b"new complete content"]


def test_multi_file_failure_rolls_back_and_retry_works(tmp_path, monkeypatch):
    root, log = tmp_path / "writer", tmp_path / "ceo_log.jsonl"
    root.mkdir()
    first, second = root / "a.json", root / "b.json"
    first.write_bytes(b"old a")
    second.write_bytes(b"old b")
    original = store.atomic_write
    hit = False
    def fail(path, data):
        nonlocal hit
        if Path(path) == second and not hit:
            hit = True
            raise OSError("midway failure")
        original(path, data)
    monkeypatch.setattr(store, "atomic_write", fail)
    with pytest.raises(OSError, match="midway"):
        with store.locked(root, log) as tx:
            tx.write(first, b"new a")
            tx.write(second, b"new b")
            tx.commit(audit())
    assert first.read_bytes() == b"old a" and second.read_bytes() == b"old b"
    assert not log.exists() and not (root / ".state-transaction.json").exists()
    with store.locked(root, log) as tx:
        tx.write(first, b"new a")
        tx.write(second, b"new b")
        tx.commit(audit())
    assert first.read_bytes() == b"new a" and second.read_bytes() == b"new b"


def test_interruption_recovers_before_next_operation(tmp_path, monkeypatch):
    class Crash(BaseException):
        pass
    root, log = tmp_path / "writer", tmp_path / "ceo_log.jsonl"
    root.mkdir()
    first, second = root / "a", root / "b"
    first.write_bytes(b"old a")
    second.write_bytes(b"old b")
    original = store.atomic_write
    def crash(path, data):
        if Path(path) == second:
            raise Crash()
        original(path, data)
    monkeypatch.setattr(store, "atomic_write", crash)
    with pytest.raises(Crash):
        with store.locked(root, log) as tx:
            tx.write(first, b"new a")
            tx.write(second, b"new b")
            tx.commit(audit())
    assert first.read_bytes() == b"new a" and (root / ".state-transaction.json").exists()
    monkeypatch.setattr(store, "atomic_write", original)
    with store.locked(root, log):
        assert first.read_bytes() == b"old a" and second.read_bytes() == b"old b"
    assert not (root / ".state-transaction.json").exists()


def test_crash_after_commit_marker_preserves_success(tmp_path, monkeypatch):
    class Crash(BaseException):
        pass
    root, log = tmp_path / "writer", tmp_path / "ceo_log.jsonl"
    original = store.append_unlocked
    def crash(log, rec):
        original(log, rec)
        raise Crash()
    monkeypatch.setattr(store, "append_unlocked", crash)
    with pytest.raises(Crash):
        with store.locked(root, log) as tx:
            tx.write(root / "data", "committed")
            tx.commit(audit("a"))
    with store.locked(root, log):
        assert (root / "data").read_text(encoding="utf-8") == "committed"
    assert store.duplicate(log, "a")


def test_op_key_normalizes_and_dedupe_window(tmp_path):
    assert store.op_key("b", "m", "w", {"x": 1, "y": "中文"}) == store.op_key("b", "m", "w", {"y": "中文", "x": 1})
    assert store.op_key("b", "m", "w", {"x": 1}) != store.op_key("b", "m", "w", {"x": 2})
    log = tmp_path / "log"
    store.append_audit(log, audit("key"))
    assert store.duplicate(log, "key")
    store.append_audit(log, dict(audit("expired"), ts=datetime.fromtimestamp(time.time() - 301, timezone.utc).isoformat()))
    assert not store.duplicate(log, "expired")
    store.append_audit(log, dict(audit("failed"), result="ERROR"))
    assert not store.duplicate(log, "failed")


def test_concurrent_different_bots_do_not_lose_audit(tmp_path):
    log = tmp_path / "ceo_log.jsonl"
    def write(index):
        root = tmp_path / ("bot%d" % index)
        with store.locked(root, log) as tx:
            tx.write(root / "data", str(index))
            tx.commit(dict(audit(), bot=root.name))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(12)))
    rows = store.records(log)
    assert len(rows) == 12 and len({x["bot"] for x in rows}) == 12


def test_scope_and_hardlinks_rejected(tmp_path):
    root, log = tmp_path / "writer", tmp_path / "log"
    outside = tmp_path / "DECISIONS.md"
    outside.write_bytes(b"original")
    with store.locked(root, log) as tx:
        with pytest.raises(store.StateError, match="WRITE_SCOPE"):
            tx.write(outside, "bad")
        hardlink = root / "linked"
        os.link(outside, hardlink)
        with pytest.raises(store.StateError, match="UNSAFE_PATH"):
            tx.write(hardlink, "bad")
    assert outside.read_bytes() == b"original"


def test_corrupt_audit_fails_closed(tmp_path):
    log = tmp_path / "ceo_log.jsonl"
    log.write_text("{broken\n", encoding="utf-8")
    with pytest.raises(store.StateError, match="AUDIT_CORRUPT"):
        store.duplicate(log, "key")


def test_readback_failure_rolls_back(tmp_path, monkeypatch):
    root, log = tmp_path / "writer", tmp_path / "log"
    root.mkdir()
    path = root / "data"
    path.write_bytes(b"old")
    original = store.os.replace
    damaged = False
    def corrupt(src, dst):
        nonlocal damaged
        if Path(dst) == path and not damaged:
            damaged = True
            Path(src).write_bytes(b"corrupted")
        original(src, dst)
    monkeypatch.setattr(store.os, "replace", corrupt)
    with pytest.raises(store.StateError, match="READBACK_MISMATCH"):
        with store.locked(root, log) as tx:
            tx.write(path, b"expected")
            tx.commit(audit())
    assert path.read_bytes() == b"old" and not log.exists()


def test_failed_new_files_rolled_back_and_original_deletion_recovered(tmp_path, monkeypatch):
    root, log = tmp_path / "writer", tmp_path / "log"
    root.mkdir()
    original_file = root / "keep"
    original_file.write_bytes(b"preserve")
    def fail(*args):
        raise OSError("audit unavailable")
    monkeypatch.setattr(store, "append_unlocked", fail)
    with pytest.raises(OSError, match="audit unavailable"):
        with store.locked(root, log) as tx:
            tx.backup_remove(original_file)
            tx.write(root / "new", b"new content")
            tx.commit(audit())
    assert original_file.read_bytes() == b"preserve"
    assert not (root / "keep.bak").exists() and not (root / "new").exists()


def test_concurrent_same_operation_executes_once(tmp_path):
    log, root = tmp_path / "log", tmp_path / "writer"
    key = store.op_key("writer", "counter", "increment", {})
    def write(_):
        with store.locked(root, log) as tx:
            rec = audit(key)
            if store.duplicate(log, key):
                rec["result"] = "DUP_OP"
            else:
                path = root / "counter"
                count = int(path.read_text()) if path.exists() else 0
                tx.write(path, str(count + 1))
            tx.commit(rec)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(8)))
    assert (root / "counter").read_text() == "1"
    assert [r["result"] for r in store.records(log)].count("OK") == 1

def test_shared_memory_exact_exception_and_concurrent_writers(tmp_path):
    log = tmp_path / "ceo_log.jsonl"
    shared = tmp_path / "_user_memory.md"
    def write(index):
        root = tmp_path / ("bot%d" % index)
        with store.locked(root, log) as tx:
            path = tx.allow_user_memory()
            old = path.read_text(encoding="utf-8") if path.exists() else ""
            tx.write(path, old + str(index) + "\n")
            with pytest.raises(store.StateError, match="WRITE_SCOPE"):
                tx.write(tmp_path / "_other_memory.md", "bad")
            with pytest.raises(store.StateError, match="WRITE_SCOPE"):
                tx.write(tmp_path / "peer" / "profile.json", "bad")
            tx.commit(dict(audit(), bot=root.name))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(12)))
    assert sorted(map(int, shared.read_text(encoding="utf-8").splitlines())) == list(range(12))
    assert len(store.records(log)) == 12


def test_shared_memory_rollback_and_cross_bot_crash_barrier(tmp_path, monkeypatch):
    class Crash(BaseException):
        pass
    log = tmp_path / "ceo_log.jsonl"
    first, second = tmp_path / "writer", tmp_path / "reviewer"
    shared = tmp_path / "_user_memory.md"
    shared.write_bytes(b"original\n")
    original = store.append_unlocked
    def failure(*args):
        raise OSError("audit unavailable")
    monkeypatch.setattr(store, "append_unlocked", failure)
    with pytest.raises(OSError, match="audit unavailable"):
        with store.locked(first, log) as tx:
            tx.write(tx.allow_user_memory(), "rolled back\n")
            tx.commit(audit())
    assert shared.read_bytes() == b"original\n"
    def crash(*args):
        raise Crash()
    monkeypatch.setattr(store, "append_unlocked", crash)
    with pytest.raises(Crash):
        with store.locked(first, log) as tx:
            tx.write(tx.allow_user_memory(), "interrupted\n")
            tx.commit(audit())
    monkeypatch.setattr(store, "append_unlocked", original)
    with store.locked(second, log) as tx:
        with pytest.raises(store.StateError, match="USER_RECOVERY_REQUIRED: writer"):
            tx.allow_user_memory()
    with store.locked(first, log):
        assert shared.read_bytes() == b"original\n"
    with store.locked(second, log) as tx:
        tx.write(tx.allow_user_memory(), "later success\n")
        tx.commit(audit())
    with store.locked(first, log):
        assert shared.read_bytes() == b"later success\n"


def test_shared_memory_hardlink_rejected(tmp_path):
    outside = tmp_path / "sentinel.md"
    outside.write_bytes(b"unchanged")
    os.link(outside, tmp_path / "_user_memory.md")
    with pytest.raises(store.StateError, match="UNSAFE_PATH"):
        with store.locked(tmp_path / "writer", tmp_path / "ceo_log.jsonl"):
            pytest.fail("shared hard link accepted")
    assert outside.read_bytes() == b"unchanged"
