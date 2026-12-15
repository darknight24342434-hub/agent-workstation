"""共用鎖回收回歸測試；外部 PID 由替身控制，僅自身存活探測使用真實實作。"""
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import statestore as store


@pytest.fixture
def external_pids(monkeypatch):
    """外部 PID 的存活狀態完全由替身決定，不探測真實程序。"""
    own_pid = os.getpid()
    dead_pid = own_pid + 100000
    live_pid = own_pid + 200000
    states = {own_pid: True, dead_pid: False, live_pid: True}
    assert len(states) == 3 and all(pid > 0 for pid in states)

    def fake_pid_alive(pid):
        assert pid in states, "出現未指定存活狀態的 PID"
        return states[pid]

    monkeypatch.setattr(store, "pid_alive", fake_pid_alive)
    return dead_pid, live_pid


@pytest.fixture
def dead_pid(external_pids):
    return external_pids[0]


@pytest.fixture
def live_pid(external_pids):
    return external_pids[1]


def test_pid_alive_recognizes_current_process():
    """不替換 pid_alive；真實實作必須認得自身程序仍存活。"""
    assert store.pid_alive(os.getpid()) is True


def write_lock(path, metadata, age=0):
    raw = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
    path.write_bytes(raw)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return raw


def assert_busy(path, contender=None):
    raw = path.read_bytes()
    if contender is None:
        contender = store.FileLock(path, timeout=0.3)
    with pytest.raises(store.StateError, match="LOCK_BUSY"):
        with contender:
            pytest.fail("不應搶走仍受保護的鎖")
    assert path.read_bytes() == raw
    assert not list(path.parent.glob(path.name + ".orphan.*"))


@pytest.mark.parametrize("timestamp", ["now", "missing", "invalid"])
def test_recent_dead_owner_reclaimed_immediately(tmp_path, dead_pid, timestamp):
    path = tmp_path / "shared.lock"
    metadata = dict(pid=dead_pid, token="死亡持有者")
    if timestamp != "missing":
        metadata["time"] = time.time() if timestamp == "now" else "無效時間"
    raw = write_lock(path, metadata)
    started = time.monotonic()
    with store.FileLock(path, timeout=1) as lock:
        assert time.monotonic() - started < 1
        assert json.loads(path.read_bytes())["token"] == lock.token
        orphans = list(tmp_path.glob("shared.lock.orphan.*"))
        assert len(orphans) == 1 and orphans[0].read_bytes() == raw
    assert not path.exists()
    assert not path.with_name(path.name + ".reap").exists()


@pytest.mark.parametrize("raw", [b"", b"{", b"\xff", b"[]", b"null"])
def test_incomplete_or_invalid_metadata_uses_mtime(tmp_path, raw):
    path = tmp_path / "shared.lock"
    path.write_bytes(raw)
    assert_busy(path)


@pytest.mark.parametrize("pid", [None, 0, -1, True, False, "123", 1.5, [], {}])
def test_invalid_pid_does_not_use_old_metadata_time(tmp_path, pid):
    path = tmp_path / "shared.lock"
    metadata = dict(time=time.time() - store.LOCK_TTL - 60)
    if pid is not None:
        metadata["pid"] = pid
    write_lock(path, metadata)
    assert_busy(path)


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b'{"time": 9999999999}',
                                      b'{"pid": true, "time": 9999999999}'])
def test_expired_invalid_metadata_still_reclaimed_by_mtime(tmp_path, raw):
    path = tmp_path / "shared.lock"
    path.write_bytes(raw)
    stamp = time.time() - store.LOCK_TTL - 60
    os.utime(path, (stamp, stamp))
    with store.FileLock(path, timeout=1):
        orphans = list(tmp_path.glob("shared.lock.orphan.*"))
        assert len(orphans) == 1 and orphans[0].read_bytes() == raw


@pytest.mark.parametrize("age", [0, store.LOCK_TTL + 60])
def test_live_external_owner_is_protected(tmp_path, live_pid, age):
    path = tmp_path / "shared.lock"
    write_lock(path, dict(pid=live_pid, time=time.time() - age, token="存活持有者"), age)
    assert_busy(path)


def test_same_process_different_token_is_protected(tmp_path):
    path = tmp_path / "shared.lock"
    with store.FileLock(path) as owner:
        contender = store.FileLock(path, timeout=0.3)
        assert owner.token != contender.token
        assert_busy(path, contender)


def test_same_process_is_not_immediately_reclaimed_even_if_probe_says_dead(tmp_path, monkeypatch):
    path = tmp_path / "shared.lock"
    write_lock(path, dict(pid=os.getpid(), time=time.time(), token="同行程另一把鎖"))
    monkeypatch.setattr(store, "pid_alive", lambda pid: False)
    assert_busy(path)


@pytest.mark.parametrize("age", [0, store.LOCK_TTL + 60])
def test_positive_liveness_probe_is_conservative(tmp_path, dead_pid, monkeypatch, age):
    path = tmp_path / "shared.lock"
    write_lock(path, dict(pid=dead_pid, time=time.time() - age), age)
    # 模擬存取遭拒時的保守探測結果：外部 PID 回傳存活就延續既有保護。
    monkeypatch.setattr(store, "pid_alive", lambda pid: True)
    assert_busy(path)


def test_fresh_reaper_prevents_a_second_reclaimer(tmp_path, dead_pid):
    path = tmp_path / "shared.lock"
    raw = write_lock(path, dict(pid=dead_pid, time=time.time()))
    reaper = path.with_name(path.name + ".reap")
    reaper.write_bytes(b"")
    store.FileLock(path)._reclaim()
    assert path.read_bytes() == raw and reaper.exists()
    assert not list(tmp_path.glob("shared.lock.orphan.*"))


def test_second_read_preserves_replacement_lock(tmp_path, dead_pid, monkeypatch):
    path = tmp_path / "shared.lock"
    write_lock(path, dict(pid=dead_pid, time=time.time()))
    replacement = json.dumps(dict(pid=os.getpid(), time=time.time(), token="新鎖")).encode("utf-8")
    original_open = store.os.open
    reaper = path.with_name(path.name + ".reap")

    def replace_before_reaper_open(target, flags, *args, **kwargs):
        if Path(target) == reaper:
            path.write_bytes(replacement)
        return original_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(store.os, "open", replace_before_reaper_open)
    store.FileLock(path)._reclaim()
    assert path.read_bytes() == replacement
    assert not list(tmp_path.glob("shared.lock.orphan.*"))
    assert not reaper.exists()


def test_two_reclaimers_hold_lock_in_sequence(tmp_path, dead_pid, monkeypatch):
    path = tmp_path / "shared.lock"
    raw = write_lock(path, dict(pid=dead_pid, time=time.time(), token="死亡持有者"))
    barrier = threading.Barrier(2)
    guard = threading.Lock()
    release_first = threading.Event()
    first_entered = threading.Event()
    second_entered = threading.Event()
    seen = set()
    events = []
    active = 0
    original_read = Path.read_bytes

    def synchronized_read(target):
        data = original_read(target)
        if target == path and data == raw:
            with guard:
                first_read = threading.get_ident() not in seen
                seen.add(threading.get_ident())
            if first_read:
                barrier.wait(timeout=3)
        return data

    monkeypatch.setattr(Path, "read_bytes", synchronized_read)

    def contender(index):
        nonlocal active
        with store.FileLock(path, timeout=3):
            with guard:
                active += 1
                assert active == 1, "兩個競爭者不可同時持有鎖"
                first = not events
                events.append(("進入", index))
            if first:
                first_entered.set()
                assert release_first.wait(timeout=3), "未收到釋放第一把鎖的訊號"
            else:
                second_entered.set()
            with guard:
                events.append(("離開", index))
                active -= 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(contender, index) for index in range(2)]
        try:
            assert first_entered.wait(timeout=3), "第一個競爭者未取得鎖"
            assert not second_entered.wait(timeout=0.2), "第一把鎖釋放前第二個競爭者已進入"
        finally:
            release_first.set()
        for future in futures:
            future.result(timeout=5)
    assert second_entered.is_set() and active == 0
    assert events == [("進入", events[0][1]), ("離開", events[0][1]),
                      ("進入", 1 - events[0][1]), ("離開", 1 - events[0][1])]
    orphans = list(tmp_path.glob("shared.lock.orphan.*"))
    assert len(orphans) == 1 and orphans[0].read_bytes() == raw
    assert not path.exists() and not path.with_name(path.name + ".reap").exists()
