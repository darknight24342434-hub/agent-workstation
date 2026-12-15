"""W5 routine scanner. No model calls in dry-run; assign is the only submit path."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

import cronlite
import runner_config
import statestore
import toolpath

ROOT = Path(__file__).resolve().parent
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
UTC = timezone.utc


def read_json(path):
    value = json.loads(statestore.no_links(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON object required: " + str(path))
    return value


def write_json(path, value):
    statestore.atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def stamp(value, zone):
    return cronlite.localize(datetime.fromisoformat(value), zone).astimezone(UTC)


def emit(bots, message, dry_run):
    message = " ".join(str(message).splitlines())
    print(message)
    if not dry_run:
        path = statestore.no_links(bots / "_runner.log")
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(message + "\n")


@contextmanager
def bot_lock(path, dry_run=False):
    """O_EXCL lock; an expired (>2h) lock is reclaimed under a reaper lock."""
    path = statestore.no_links(path)
    token = uuid.uuid4().hex
    owned = False
    if dry_run:
        yield not lock_busy(path)
        return
    for _ in range(2):
        try:
            with path.open("x", encoding="utf-8") as handle:
                json.dump(dict(pid=os.getpid(), time=time.time(), token=token), handle)
                handle.flush()
                os.fsync(handle.fileno())
            owned = True
            break
        except FileExistsError:
            if lock_busy(path):
                break
            reaper = statestore.no_links(path.with_name(".lock.reap"))
            try:
                with reaper.open("x", encoding="utf-8") as handle:
                    handle.write(token)
            except FileExistsError:
                break
            try:
                if not lock_busy(path) and path.exists():
                    path.unlink()
            finally:
                reaper.unlink()
    try:
        yield owned
    finally:
        if owned and path.exists() and read_json(path).get("token") == token:
            path.unlink()


def lock_busy(path):
    statestore.no_links(path)
    try:
        modified = path.stat().st_mtime
        try:
            modified = float(read_json(path)["time"])
        except (KeyError, TypeError, ValueError):
            pass
        return time.time() - modified <= 7200
    except FileNotFoundError:
        return False


class AssignRejected(RuntimeError):
    """The CLI rejected locally before creating files or contacting Fusion."""


def submit(bot, prompt, routine, *, root=ROOT):
    """Call the existing CLI; accept a machine receipt or the W1 local receipt."""
    completed = subprocess.run(
        [str(toolpath.resolve("python")), str(root / "forge.py"), "assign", bot,
         "--task", prompt, "--from-routine", routine],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", timeout=6600,
    )
    if completed.returncode == 3:
        raise AssignRejected(completed.stdout + "\n" + completed.stderr[-500:])
    if completed.returncode:
        raise RuntimeError("ASSIGN_FAILED: " + completed.stdout[-500:] + "\n" + completed.stderr[-500:])
    for line in reversed(completed.stdout.splitlines()):
        if line.startswith("FORGE_ASSIGN_JSON: "):
            receipt = json.loads(line.removeprefix("FORGE_ASSIGN_JSON: "))
            if not isinstance(receipt, dict) or not (receipt.get("job_id") or receipt.get("task_id")):
                raise ValueError("ASSIGN_UNKNOWN: invalid receipt")
            return receipt
    # W4 can change the submit implementation without changing this scanner:
    # the task directory is the durable bridge to its 8791 job reference.
    found = re.search(r"^ASSIGNED: (task_[a-zA-Z0-9_-]+)", completed.stdout, re.M)
    if found:
        tid = found[1]
        task = root / "tasks" / tid
        ref = task / "job_ref.json"
        receipt = read_json(ref) if ref.exists() else {"job_id": None}
        receipt["task_id"] = tid
        receipt.setdefault("result_path", str(task / "result.md"))
        return receipt
    raise ValueError("ASSIGN_UNKNOWN: no durable task/job receipt; do not retry automatically")


def unanswered(record, root):
    """Only finished unread results count; pending jobs neither count nor reset."""
    streak = 0
    for run in record.get("runs", []):
        if run.get("status") != "submitted":
            continue
        meta = {}
        tid = run.get("task_id")
        if isinstance(tid, str) and re.fullmatch(r"task_[a-zA-Z0-9_-]+", tid):
            ref = root / "tasks" / tid / "job_ref.json"
            if ref.exists():
                meta = read_json(ref)
        read_at = run.get("read_at") or meta.get("read_at")
        result = run.get("result_path") or meta.get("result_path")
        if read_at:
            streak = 0
        elif result and statestore.no_links(Path(result)).is_file():
            streak += 1
    return streak


def scan_window(bots, now, interval, catch_up):
    state = bots / "_runner_state.json"
    if catch_up:
        return now - timedelta(minutes=catch_up), now
    if state.exists():
        previous = stamp(read_json(state)["last_scan_at"], now.tzinfo)
        elapsed = (now - previous).total_seconds()
        if 0 < elapsed <= interval * 60:
            return previous, now
    # First run, restart gap, same timestamp or clock rollback: current minute.
    return now, now + timedelta(minutes=1)


def slot_for(expr, start, end, zone):
    cronlite.parse(expr)  # reject unsupported syntax even when no minute matches
    cursor = start
    latest = None
    while cursor < end:
        local = cursor.astimezone(zone)
        if cronlite.parse(expr)[1] is None:
            hit = cronlite.matches(expr, local)
        else:
            event = cronlite.next_after(expr, local - timedelta(microseconds=1))
            hit = event.astimezone(UTC) < cursor + timedelta(minutes=1)
        if hit:
            # CRON_TZ selects the matching zone; IDs use configured local time.
            latest = (local.strftime("%Y%m%dT%H%M"), cursor)
        cursor += timedelta(minutes=1)
    return latest


def append_run(record, entry):
    record["runs"] = (record.get("runs", []) + [entry])[-20:]


def process(path, bot, owned, start, end, now, config, bots, root, dry_run):
    gate = nullcontext() if dry_run else statestore.FileLock(path.parents[2] / ".lock", timeout=2)
    with gate:
        record = read_json(path)
        if record.get("enabled") is not True:
            return 0
        rid = path.parent.name
        if record.get("id", rid) != rid or not ID.fullmatch(rid):
            raise ValueError("BAD_ROUTINE_ID")
        if not isinstance(record.get("runs", []), list) or not all(isinstance(row, dict) for row in record.get("runs", [])):
            raise ValueError("BAD_RUNS")
        if record.get("trigger") is not None:
            emit(bots, "skipped_trigger %s/%s" % (bot, rid), dry_run)
            if not dry_run:
                append_run(record, dict(at=now.isoformat(), job_id=None, status="skipped_trigger"))
                write_json(path, record)
            return 0
        if not record.get("schedule"):
            return 0
        zone = cronlite.get_zone(config["timezone"])
        schedule_zone = cronlite.get_zone(record.get("timezone") or config["timezone"])
        slot = slot_for(record["schedule"], start, end, schedule_zone)
        if slot is None:
            return 0
        # IDs always use runner local timezone, including CRON_TZ expressions.
        slot_name = slot[1].astimezone(zone).strftime("%Y%m%dT%H%M")
        if (record.get("last_slot") or "") >= slot_name:
            return 0
        if record.get("last_run_at") and (now - stamp(record["last_run_at"], zone)).total_seconds() < 300:
            return 0
        run_id = "%s/%s/%s" % (bot, rid, slot_name)
        if not owned:
            emit(bots, "skipped_lock " + run_id, dry_run)
            if not dry_run:
                append_run(record, dict(at=now.isoformat(), run_id=run_id, job_id=None, status="skipped_lock"))
                write_json(path, record)
            return 0
        prompt = record.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("EMPTY_PROMPT")
        if dry_run:
            emit(bots, "WOULD_SUBMIT " + run_id, True)
            return 1
        record["unanswered_streak"] = unanswered(record, root)
        if record["unanswered_streak"] >= 5:
            emit(bots, "UNANSWERED_THRESHOLD %s streak=%s pause=false (phase1)" %
                 (run_id, record["unanswered_streak"]), False)
        # Durable intent BEFORE the external call: crash/timeout cannot resubmit
        # the slot. Unknown outcomes require manual reconciliation, not retries.
        entry = dict(at=now.isoformat(), run_id=run_id, job_id=None, status="unknown")
        record["last_slot"] = slot_name
        record["last_run_at"] = now.isoformat()
        append_run(record, entry)
        write_json(path, record)
    try:
        receipt = submit(bot, prompt, rid, root=root)
        entry.update({k: receipt[k] for k in ("task_id", "job_id", "result_path", "read_at") if k in receipt})
        entry["status"] = "submitted"
        emit(bots, "SUBMITTED " + run_id, False)
    except Exception as exc:
        # An external process may have accepted a job before failing to report.
        entry.update(status="failed", error=str(exc),
                     needs_reconciliation=not isinstance(exc, AssignRejected))
        emit(bots, "ASSIGN_FAILED %s %s" % (run_id, exc), False)
    with statestore.FileLock(path.parents[2] / ".lock", timeout=2):
        current = read_json(path)
        for i, row in enumerate(current.get("runs", [])):
            if row.get("run_id") == run_id and row.get("status") == "unknown":
                current["runs"][i] = entry
                break
        current["runs"] = current.get("runs", [])[-20:]
        current["unanswered_streak"] = unanswered(current, root)
        write_json(path, current)
    if entry["status"] != "submitted":
        reason = "ASSIGN_NEEDS_RECONCILIATION" if entry["needs_reconciliation"] else "ASSIGN_REJECTED"
        raise ValueError(reason + ": " + run_id)
    return 1


def scan(*, bots=None, now=None, dry_run=False, catch_up=0):
    bots = statestore.no_links(Path(bots) if bots is not None else ROOT / "bots")
    root = bots.parent
    config = runner_config.load(bots)
    zone = cronlite.get_zone(config["timezone"])
    now = cronlite.localize(now or datetime.now(UTC), zone).astimezone(UTC).replace(second=0, microsecond=0)
    if type(catch_up) is not int or not 0 <= catch_up <= 10080:
        raise ValueError("CATCH_UP: expected 0..10080 minutes")
    start, end = scan_window(bots, now, config["scan_interval_minutes"], catch_up)
    checked = fired = errors = enabled = 0
    for bot_dir in sorted(bots.iterdir()):
        if not ID.fullmatch(bot_dir.name) or not bot_dir.is_dir():
            continue
        try:
            routines = statestore.no_links(bot_dir / "routines")
            if not routines.is_dir():
                continue
            paths = sorted(routines.glob("*/automation.json"))
            if len(paths) > 50:
                emit(bots, "WARN %s routine limit=50 found=%d" % (bot_dir.name, len(paths)), dry_run)
            with bot_lock(routines / ".lock", dry_run) as owned:
                for path in paths[:50]:
                    checked += 1
                    try:
                        statestore.no_links(path)
                        enabled += read_json(path).get("enabled") is True
                        fired += process(path, bot_dir.name, owned, start, end, now, config, bots, root, dry_run)
                    except (ValueError, OSError, statestore.StateError, TypeError, KeyError) as exc:
                        errors += 1
                        emit(bots, "ERROR %s %s" % (path, exc), dry_run)
        except (ValueError, OSError, statestore.StateError) as exc:
            errors += 1
            emit(bots, "ERROR %s %s" % (bot_dir.name, exc), dry_run)
    if not dry_run and (enabled or errors):
        state = bots / "_runner_state.json"
        # Preserve the high-water time if a concurrent scan already advanced it.
        prior = read_json(state) if state.exists() else {}
        if not prior.get("last_scan_at") or stamp(prior["last_scan_at"], zone) < now:
            write_json(state, dict(last_scan_at=now.isoformat()))
    print("SCAN %s checked=%d fired=%d" % (now.astimezone(zone).isoformat(), checked, fired))
    return dict(checked=checked, fired=fired, errors=errors)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Scan once (also the default)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--now", help="Local YYYY-MM-DD HH:MM test time")
    parser.add_argument("--catch-up", type=int, default=0, metavar="MINUTES")
    args = parser.parse_args(argv)
    try:
        now = datetime.strptime(args.now, "%Y-%m-%d %H:%M") if args.now else None
        result = scan(now=now, dry_run=args.dry_run, catch_up=args.catch_up)
        return 1 if result["errors"] else 0
    except (ValueError, OSError, statestore.StateError) as exc:
        print("RUNNER_ERROR: " + str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
