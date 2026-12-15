"""Durable, serialized BotForge writes; no model or process execution."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

LOCK_TTL = 600
DEDUPE_TTL = 300


class StateError(RuntimeError):
    pass


def no_links(path):
    """Reject links/reparse points on every existing ancestor, including the leaf."""
    path = Path(os.path.abspath(path))
    for item in (path, *path.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise StateError("UNSAFE_PATH: link/reparse point: %s" % item)
        if item == path and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise StateError("UNSAFE_PATH: hard link: %s" % item)
    return path


def atomic_write(path, data):
    """A failed replacement leaves the old file and an identifiable complete tmp."""
    path = no_links(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
    with tmp.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    no_links(path)
    os.replace(tmp, path)
    if path.read_bytes() != data:
        raise StateError("READBACK_MISMATCH: %s" % path)



def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            # Access denied means a process exists but is not ours to reclaim.
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_ulong()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class FileLock:
    """互斥鎖檔；確認外部持有者死亡即可回收，資訊不完整時仍受期限保護。"""
    def __init__(self, path, timeout=30):
        self.path = no_links(path)
        self.timeout = timeout
        self.token = uuid.uuid4().hex

    def _reclaim(self):
        try:
            no_links(self.path)
            raw = self.path.read_bytes()
            age = time.time() - self.path.stat().st_mtime
            try:
                meta = json.loads(raw)
            except (ValueError, UnicodeError):
                meta = {}
            pid = meta.get("pid") if isinstance(meta, dict) else None
            # 布林值雖是 int 子類別，仍不是合法 PID；不完整資訊一律依 mtime 等待。
            valid_pid = type(pid) is int and pid > 0
            owner_alive = pid_alive(pid) if valid_pid else False
            if valid_pid:
                try:
                    age = time.time() - float(meta["time"])
                except (ValueError, KeyError, TypeError, OverflowError):
                    pass
            # 同行程的另一個鎖物件也可能正在使用，不可走立即回收分支。
            dead_owner = valid_pid and pid != os.getpid() and not owner_alive
            if not dead_owner and (age <= LOCK_TTL or owner_alive):
                return
        except (FileNotFoundError, PermissionError):
            return
        # 只有符合回收條件才競爭回收者鎖，避免兩個競爭者同時回收。
        reaper = self.path.with_name(self.path.name + ".reap")
        no_links(reaper)
        try:
            fd = os.open(reaper, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except (FileExistsError, PermissionError):
            try:
                if time.time() - reaper.stat().st_mtime > LOCK_TTL:
                    reaper.unlink()
            except (FileNotFoundError, PermissionError):
                pass
            return
        try:
            # 第一次讀取後可能已換成新鎖；第二次內容相同才可換名保留舊鎖。
            if self.path.read_bytes() == raw:
                stale = self.path.with_name(self.path.name + ".orphan." + uuid.uuid4().hex)
                os.replace(self.path, stale)
        except (FileNotFoundError, PermissionError):
            pass
        finally:
            os.close(fd)
            reaper.unlink(missing_ok=True)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            no_links(self.path)
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except (FileExistsError, PermissionError):
                # Windows may report sharing/delete-pending conflicts as EACCES.
                self._reclaim()
                if time.monotonic() >= deadline:
                    raise StateError("LOCK_BUSY: %s" % self.path)
                time.sleep(0.02)
                continue
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(dict(pid=os.getpid(), time=time.time(), token=self.token), handle)
                handle.flush()
                os.fsync(handle.fileno())
            return self

    def __exit__(self, *args):
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if json.loads(self.path.read_text(encoding="utf-8")).get("token") == self.token:
                    self.path.unlink()
                return
            except FileNotFoundError:
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise StateError("LOCK_RELEASE_FAILED: %s" % self.path)
                time.sleep(0.02)

def op_key(bot_id, target, action, params):
    normalized = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256((bot_id + target + action + normalized).encode("utf-8")).hexdigest()[:16]


def audit_params(value):
    if isinstance(value, str):
        return value[:80]
    if isinstance(value, dict):
        return {k: audit_params(v) for k, v in value.items()}
    if isinstance(value, list):
        return [audit_params(v) for v in value]
    return value


def records(log):
    if not log.exists():
        return []
    try:
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("non-object audit entry")
        return rows
    except (ValueError, UnicodeError) as exc:
        raise StateError("AUDIT_CORRUPT: %s" % log) from exc


def append_unlocked(log, record):
    old = log.read_bytes() if log.exists() else b""
    if old and not old.endswith(b"\n"):
        raise StateError("AUDIT_CORRUPT: missing final newline")
    atomic_write(log, old + (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))


def append_audit(log, record):
    log = no_links(log)
    with FileLock(log.with_name(log.name + ".lock")):
        append_unlocked(log, record)


class Transaction:
    def __init__(self, root, log):
        self.root = no_links(root)
        self.log = no_links(log)
        self.changes = {}
        self.removals = {}
        self.directories = set()
        # A single explicit shared-file exception, including journal recovery.
        self.user_memory = no_links(self.root.parent / "_user_memory.md")
        self.external = {self.user_memory}
        self.journal = self.root / ".state-transaction.json"

    def allow_user_memory(self):
        # All callers hold the global audit lock. A crashed peer must recover
        # before another bot can change the shared file, or its rollback could
        # overwrite a later successful write. Do not mutate another bot here.
        for journal_path in self.root.parent.glob("*/.state-transaction.json"):
            if journal_path == self.journal:
                continue
            no_links(journal_path)
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            if any(Path(entry["path"]) == self.user_memory for entry in journal["entries"]):
                committed = any(row.get("txid") == journal["txid"] for row in records(self.log))
                if not committed:
                    raise StateError("USER_RECOVERY_REQUIRED: " + journal_path.parent.name)
        return no_links(self.user_memory)

    def allow_project(self, root, bot_id):
        root = no_links(root)
        if not root.is_dir():
            raise StateError("PROJECT_PATH_NOT_FOUND: %s" % root)
        path = no_links(root / "_memory" / (bot_id + ".md"))
        self.external.add(path)
        return path

    def check(self, path):
        path = no_links(path)
        if not path.is_relative_to(self.root) and path not in self.external:
            raise StateError("WRITE_SCOPE: %s" % path)
        return path

    def write(self, path, value):
        path = self.check(path)
        self.changes[path] = value.encode("utf-8") if isinstance(value, str) else value

    def json(self, path, value):
        self.write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    def mkdir(self, path):
        path = no_links(path)
        if not path.is_relative_to(self.root) and not any(p.parent == path for p in self.external):
            raise StateError("WRITE_SCOPE: %s" % path)
        self.directories.add(path)

    def backup_remove(self, path):
        path = self.check(path)
        if path.exists():
            backup = path.with_name(path.name + ".bak")
            if backup.exists():
                backup = path.with_name(path.name + "." + uuid.uuid4().hex + ".bak")
            self.write(backup, path.read_bytes())
            self.changes[path] = None
            self.removals[path] = backup
            return backup

    def _restore(self, journal):
        for entry in reversed(journal["entries"]):
            path = self.check(Path(entry["path"]))
            if entry["before"] is None:
                # Only remove files that did not exist before this transaction.
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, base64.b64decode(entry["before"]))
        self.journal.unlink(missing_ok=True)

    def recover(self):
        if not self.journal.exists():
            return
        no_links(self.journal)
        journal = json.loads(self.journal.read_text(encoding="utf-8"))
        # The audit record is the commit marker, written last under the global lock.
        if any(r.get("txid") == journal["txid"] for r in records(self.log)):
            self.journal.unlink()
        else:
            self._restore(journal)

    def commit(self, record):
        txid = uuid.uuid4().hex
        record = dict(record, txid=txid)
        entries = []
        for path in self.changes:
            self.check(path)
            before = path.read_bytes() if path.exists() else None
            entries.append(dict(path=str(path), before=None if before is None else base64.b64encode(before).decode("ascii")))
        journal = dict(txid=txid, entries=entries)
        if self.changes:
            atomic_write(self.journal, (json.dumps(journal) + "\n").encode("utf-8"))
        try:
            for directory in self.directories:
                no_links(directory).mkdir(parents=True, exist_ok=True)
            # Write backups before removing originals.
            for path, content in self.changes.items():
                if content is not None:
                    self.check(path)
                    atomic_write(path, content)
            for path, content in self.changes.items():
                if content is None:
                    backup = self.check(self.removals[path])
                    os.replace(self.check(path), backup)
                    if backup.read_bytes() != self.changes[backup]:
                        raise StateError("READBACK_MISMATCH: backup")
            append_unlocked(self.log, record)
        except Exception:
            if self.journal.exists():
                # A readback failure after audit replace may have committed already.
                self.recover()
            raise
        if self.journal.exists():
            self.journal.unlink()


@contextmanager
def locked(root, log, projects=()):
    root, log = no_links(root), no_links(log)
    # Global first: serializes shared audit/dedupe and prevents lost cross-bot appends.
    with FileLock(log.with_name(log.name + ".lock")):
        with FileLock(root / ".lock"):
            tx = Transaction(root, log)
            # Only registered project paths can be restored by a journal.
            for project in projects:
                tx.allow_project(project["path"], root.name)
            profile = root / "profile.json"
            if profile.is_file():
                for project in json.loads(profile.read_text(encoding="utf-8")).get("projects", []):
                    tx.allow_project(project["path"], root.name)
            tx.recover()
            # Recover interrupted atomic temp files only in this bot tree, never links.
            for tmp in root.rglob(".*.tmp"):
                no_links(tmp)
                tmp.rename(tmp.with_name(tmp.name + ".orphan.bak"))
            yield tx


def duplicate(log, key):
    current = time.time()
    for record in reversed(records(log)):
        if record.get("op_key") != key or record.get("result") != "OK":
            continue
        try:
            elapsed = current - datetime.fromisoformat(record["ts"]).timestamp()
        except (ValueError, KeyError):
            continue
        if 0 <= elapsed < DEDUPE_TTL:
            return True
    return False


def read_user_memory(bots, log):
    """Read the shared stub under the same audit lock as state writers."""
    bots, log = no_links(bots), no_links(log)
    with FileLock(log.with_name(log.name + ".lock")):
        path = no_links(bots / "_user_memory.md")
        # Do not expose uncommitted shared writes from another bot transaction.
        for journal_path in bots.glob("*/.state-transaction.json"):
            no_links(journal_path)
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            if any(Path(entry["path"]) == path for entry in journal["entries"]):
                if not any(row.get("txid") == journal["txid"] for row in records(log)):
                    raise StateError("USER_RECOVERY_REQUIRED: " + journal_path.parent.name)
        return path.read_text(encoding="utf-8") if path.exists() else ""
