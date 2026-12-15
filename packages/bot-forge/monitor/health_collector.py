"""後勤巡檢：只讀探測、平行限時；僅寫本機巡檢快照、節流狀態與變化紀錄。"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import csv
import datetime as dt
import errno
import io
import json
import math
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

TZ = dt.timezone(dt.timedelta(hours=8))
MONITOR_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = Path(os.environ.get("BOTFORGE_MONITOR_OUT") or (MONITOR_DIR.parent / "data" / "monitor"))
ROUND_SECONDS = 25.0
INTERVAL_SECONDS = 300
STALE_SECONDS = 900
DEFAULT_TARGETS = {
    "v": 1,
    "machines": [
        {"id": "pcs", "label": "gpu-box", "host": "gpu-box.local", "port": 22, "required": True},
        {"id": "pc2", "label": "remote-box", "host": "remote-box.local", "port": 22, "required": False},
        {"id": "mac", "label": "MacBook Pro", "host": "mac-laptop.local", "fallback_hosts": ["192.0.2.10"], "port": 22, "required": False},
        {"id": "air", "label": "MacBook Air", "host": "192.0.2.11", "port": 22, "required": False}],
    "nas": [{"id": "nas", "label": "NAS", "host": "nas.local", "port": 445, "required": True}],
    "console": [
        {"id": "8791", "label": "總控台 8791", "url": "http://127.0.0.1:8791/health", "required": True},
        {"id": "8790", "label": "報告伺服器 8790", "url": "http://127.0.0.1:8790/health", "required": False}],
    "schedules": [{"id": "BotForgeTeamRuns", "required": True}, {"id": "MyBotsMonitor", "required": True},
                  {"id": "Fusion8791_Board_Autostart", "required": True}],
    "disks": [{"id": letter, "warn_free_pct": 10, "fail_free_pct": 5} for letter in ("C", "D", "F")],
    "freshness": [
        {"id": "status", "path": str(DEFAULT_OUT / "status.json"), "max_age_minutes": 10},
        {"id": "quota", "path": str(DEFAULT_OUT / "quota.json"), "max_age_minutes": 10}],
}
GROUPS = {"machines": "machine", "nas": "nas", "console": "console", "schedules": "schedule",
          "disks": "disk", "freshness": "freshness"}
GROUP_LABELS = {"machine": "機器", "nas": "NAS", "console": "總控台", "schedule": "排程", "disk": "磁碟"}


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, TZ).isoformat(timespec="seconds")


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def write_json(path, value):
    """以獨立暫存檔原子替換，避免並行手動巡檢共用暫存檔。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp_" + uuid.uuid4().hex)
    tmp.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    os.replace(tmp, path)


def health_path(out_dir=None):
    return Path(os.environ.get("MYBOTS_HEALTH_PATH") or
                (Path(os.environ.get("MYBOTS_MONITOR_OUT") or out_dir or DEFAULT_OUT) / "health.json"))


def load_targets(path=None):
    """缺檔、壞格式或缺鍵退回同版預設；空清單表示刻意停查該群。"""
    raw = read_json(path or os.environ.get("MYBOTS_HEALTH_TARGETS") or MONITOR_DIR / "health_targets.json")
    defaults = copy.deepcopy(DEFAULT_TARGETS)
    if not isinstance(raw, dict) or type(raw.get("v", 1)) is not int or raw.get("v", 1) != 1:
        return defaults
    for key in GROUPS:
        rows = raw.get(key)
        if not isinstance(rows, list):
            continue
        known = {r["id"]: r for r in defaults[key]}
        merged = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
                break
            item = dict(known.get(row["id"], {}), **row)
            needed = {"machines": ("host", "port", "required"), "nas": ("host", "port", "required"),
                      "console": ("url", "required"), "schedules": ("required",), "disks": ("warn_free_pct", "fail_free_pct"),
                      "freshness": ("path", "max_age_minutes")}[key]
            if any(k not in item for k in needed) or any(r["id"] == item["id"] for r in merged):
                break
            strings = [k for k in ("host", "url", "path", "label") if k in item]
            numbers = [k for k in ("warn_free_pct", "fail_free_pct", "max_age_minutes") if k in item]
            if (any(not isinstance(item[k], str) or not item[k].strip() for k in strings)
                    or ("port" in item and (type(item["port"]) is not int or not 1 <= item["port"] <= 65535))
                    or any(type(item[k]) not in (int, float) or
                           (type(item[k]) is float and not math.isfinite(item[k])) for k in numbers)
                    or ("required" in item and type(item["required"]) is not bool)):
                break
            if "fallback_hosts" in item and (not isinstance(item["fallback_hosts"], list) or
                    any(not isinstance(host, str) or not host.strip() for host in item["fallback_hosts"])):
                break
            merged.append(item)
        else:
            defaults[key] = merged
    return defaults


def tcp_probe(target):
    started = time.monotonic()
    with socket.create_connection((target["host"], int(target["port"])), timeout=3):
        pass  # 只建立連線，不登入、不送資料。
    return round((time.monotonic() - started) * 1000, 1)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 只判目標端點的回應，不跟轉址。


def http_probe(target):
    url = urllib.parse.urlsplit(target["url"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
        raise ValueError("巡檢網址必須是無帳密的 HTTP／HTTPS")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(urllib.request.Request(target["url"], method="GET"), timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def parse_schedule(text):
    """解析繁中與英文 schtasks CSV；無法辨認時報異常，不猜成正常。"""
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows:
        raise ValueError("排程查詢沒有資料")
    row = {k.strip().casefold(): (v or "").strip() for k, v in rows[0].items() if k}
    def field(names):
        for name in names:
            if name in row:
                return row[name]
        raise ValueError("排程查詢缺少狀態或上次結果")
    status = field(("status", "狀態"))
    result = field(("last result", "上次結果", "上次執行結果", "最近的結果"))
    return status, int(result, 16 if result.lower().startswith("0x") else 10)


def schedule_probe(target):
    command = shutil.which("schtasks")
    if not command:
        raise OSError("找不到排程唯讀查詢工具 schtasks")
    done = subprocess.run([command, "/query", "/tn", target["id"], "/fo", "csv", "/v"],
                          capture_output=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode:
        raise OSError("排程查詢失敗，代碼 %s" % done.returncode)
    # Windows 主控台輸出使用 OEM 字碼頁；常見繁中為 CP950。
    import ctypes
    encoding = "cp%d" % ctypes.windll.kernel32.GetOEMCP()
    return parse_schedule(done.stdout.decode(encoding, errors="replace"))


def disk_probe(target):
    return shutil.disk_usage(target["id"] + ":\\")


def mtime_probe(target):
    return Path(target["path"]).stat().st_mtime


def default_probes():
    return {"tcp": tcp_probe, "http": http_probe, "schedule": schedule_probe,
            "disk": disk_probe, "mtime": mtime_probe}


def result_text(code):
    return {267009: "執行中", 0: "正常", 267011: "尚未執行"}.get(code, "代碼 %s" % code)


def check_target(group, target, probes, now_epoch):
    """探測依賴全部可注入；提供映射時不混入任何真探測。"""
    started = time.monotonic()
    required = bool(target.get("required", False))
    bad = "fail" if required else "warn"
    row = dict(id=group + ":" + target["id"], group=group, label=target.get("label") or target["id"],
               status="ok", detail="正常", required=required, checked_at=iso(now_epoch))
    if group == "schedule":
        row.update(result_code=None, result_text="查詢未完成")
    try:
        if group in ("machine", "nas"):
            failures = []
            for index, host in enumerate([target["host"], *target.get("fallback_hosts", [])]):
                row["route"] = "primary" if index == 0 else "fallback:" + host
                try:
                    row["latency_ms"] = probes["tcp"](dict(target, host=host))
                except Exception as exc:
                    reason = ("主機名解析失敗（getaddrinfo %s）：%s" % (exc.errno, exc)
                              if isinstance(exc, socket.gaierror) else "連線失敗：%s" % exc)
                    failures.append("%s：%s" % (host, reason))
                    continue
                row["detail"] = ("；".join(failures) + "；改走區網 %s 連線正常" % host
                                 if index else "TCP 連線正常（主路徑 %s）" % host)
                break
            else:
                row.update(status=bad, detail="；".join(failures))
        elif group == "console":
            code = probes["http"](target)
            row.update(status="ok" if code == 200 else bad, detail="HTTP %s" % code)
        elif group == "schedule":
            status, result = probes["schedule"](target)
            disabled = str(status).strip().casefold() in ("disabled", "停用", "已停用")
            row.update(status=bad if disabled or result not in (0, 267009) else "ok",
                       result_code=result, result_text=result_text(result),
                       detail="排程狀態：%s；上次結果：%s" % (status, result_text(result)))
            if result == -2147020576 and not disabled:
                row["_transient"] = True
        elif group == "disk":
            usage = probes["disk"](target)
            free_pct = 100 * usage.free / usage.total
            if not math.isfinite(free_pct) or not 0 <= free_pct <= 100:
                raise ValueError("磁碟容量資料無效")
            row.update(status="fail" if free_pct < target["fail_free_pct"] else
                       "warn" if free_pct < target["warn_free_pct"] else "ok",
                       detail="可用空間 %.1f%%" % free_pct)
        elif group == "freshness":
            age = max(0, now_epoch - probes["mtime"](target))
            row.update(status="fail" if age > target["max_age_minutes"] * 60 else "ok",
                       detail="資料距今 %.1f 分鐘" % (age / 60))
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        row.update(status="fail" if group in ("disk", "freshness") else bad,
                   detail="查詢逾時：%s" % exc if group == "schedule" else "探測逾時：%s" % exc)
        if group == "schedule":
            row.update(result_text="查詢逾時", _transient=True)
    except FileNotFoundError:
        row.update(status="skip" if group == "disk" else "fail" if group == "freshness" else bad,
                   detail="磁碟不存在，略過" if group == "disk" else "巡檢目標不存在")
    except Exception as exc:
        row.update(status="fail" if group in ("disk", "freshness") else bad,
                   detail="探測失敗：%s" % exc)
    if group in ("machine", "nas") and "latency_ms" not in row:
        row["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
    return row


def valid_snapshot(value):
    """結構損壞與壞 JSON 同樣當作沒有上一份。"""
    return (isinstance(value, dict) and value.get("schema") == "mybots.health/1"
            and value.get("overall") in ("ok", "warn", "fail")
            and isinstance(value.get("summary"), str)
            and isinstance(value.get("checks"), list) and isinstance(value.get("anomalies"), list)
            and all(isinstance(r, dict) and isinstance(r.get("id"), str)
                    and r.get("status") in ("ok", "warn", "fail", "skip") for r in value["checks"])
            and all(isinstance(r, dict) and isinstance(r.get("id"), str)
                    and r.get("status") in ("warn", "fail")
                    and all(isinstance(r.get(k), str) for k in ("label", "detail", "since"))
                    for r in value["anomalies"]))


def collect(*, targets=None, probes=None, previous=None, now_epoch=None, timeout=ROUND_SECONDS):
    """每項各用 daemon 執行緒；到期不等待卡住的探測，也不讓它寫快照。"""
    deadline = time.monotonic() + min(ROUND_SECONDS, max(0, timeout))
    now_epoch = time.time() if now_epoch is None else now_epoch
    targets = load_targets() if targets is None else targets
    probes = default_probes() if probes is None else probes
    jobs = [(GROUPS[key], t) for key in GROUPS for t in targets.get(key, [])]
    completed = queue.Queue()
    def worker(index, group, target):
        row = check_target(group, target, probes, now_epoch)
        completed.put((index, row, time.monotonic()))
    for index, (group, target) in enumerate(jobs):
        threading.Thread(target=worker, args=(index, group, target), daemon=True).start()
    rows = {}
    while len(rows) < len(jobs):
        try:
            index, row, finished = completed.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if finished <= deadline:
            rows[index] = row
    checks = []
    previous_checks = {r["id"]: r for r in previous["checks"]} if valid_snapshot(previous) else {}
    for index, (group, target) in enumerate(jobs):
        row = rows.get(index) or dict(id=group + ":" + target["id"], group=group,
                      label=target.get("label") or target["id"], required=bool(target.get("required", False)),
                      status="fail", detail="逾時：超過整輪巡檢上限", checked_at=iso(now_epoch),
                      **({"latency_ms": None, "route": "primary"} if group in ("machine", "nas") else {}))
        transient = row.pop("_transient", False)
        if group == "schedule" and index not in rows:
            row.update(result_code=None, result_text="查詢逾時")
            transient = True
        if group == "console" or group == "schedule":
            failed = row["status"] in ("warn", "fail")
            debounced = group == "console" or transient
            last = previous_checks.get(row["id"], {}).get("fail_streak", 0)
            last = last if type(last) is int and last >= 0 else 0
            row["fail_streak"] = last + 1 if failed and debounced else 0
            if failed and debounced:
                row["status"] = "fail" if row["required"] else "warn"
                if row["fail_streak"] == 1:
                    row.update(status="ok", detail="單次逾時（第 1 次），暫不告警；" + row["detail"])
        checks.append(row)
    old = {r["id"]: r for r in previous["anomalies"]} if valid_snapshot(previous) else {}
    anomalies = [dict(id=r["id"], label=r["label"], status=r["status"], detail=r["detail"],
                      since=old.get(r["id"], {}).get("since") or iso(now_epoch))
                 for r in checks if r["status"] in ("warn", "fail")]
    anomalies.sort(key=lambda r: r["status"] != "fail")
    overall = "fail" if any(r["status"] == "fail" for r in checks) else "warn" if anomalies else "ok"
    counts = []
    for group, label in GROUP_LABELS.items():
        selected = [r for r in checks if r["group"] == group]
        counts.append("%s %d/%d" % (label, sum(r["status"] == "ok" for r in selected), len(selected)))
    summary = "後勤：" + "、".join(counts)
    summary += "；%s ⚠ %d 項" % ("、".join(r["label"] for r in anomalies), len(anomalies)) if anomalies else " ✓"
    return dict(schema="mybots.health/1", generated_at=iso(now_epoch), generator="monitor/health_collector.py",
                by="ops", overall=overall, summary=summary, checks=checks, anomalies=anomalies)


class PatrolBusy(RuntimeError):
    def __init__(self):
        super().__init__("巡檢進行中，請稍後")


@contextmanager
def patrol_lock(state_dir=None):
    """非阻塞的跨程序鎖；關閉控制代碼即釋放，鎖檔保留且不需回收。"""
    state = Path(state_dir or os.environ.get("MYBOTS_MONITOR_STATE") or MONITOR_DIR / "state")
    state.mkdir(parents=True, exist_ok=True)
    fd = os.open(state / "health.lock", os.O_CREAT | os.O_RDWR, 0o666)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise PatrolBusy() from exc
            raise
        yield
    finally:
        os.close(fd)


def run_once(*, output_path=None, targets=None, probes=None, now_epoch=None, timeout=ROUND_SECONDS,
             state_dir=None):
    with patrol_lock(state_dir):
        return _run_once(output_path=output_path, targets=targets, probes=probes,
                         now_epoch=now_epoch, timeout=timeout)


def _run_once(*, output_path=None, targets=None, probes=None, now_epoch=None, timeout=ROUND_SECONDS):
    """呼叫端必須已持有巡檢鎖；讀前檔、探測、快照與 history 均在同一鎖內。"""
    path = Path(output_path) if output_path is not None else health_path()
    previous = read_json(path)
    previous = previous if valid_snapshot(previous) else None
    doc = collect(targets=targets, probes=probes, previous=previous, now_epoch=now_epoch, timeout=timeout)
    old = {r["id"]: r for r in previous["checks"]} if previous else {}
    current = {r["id"]: r for r in doc["checks"]}
    changes = []
    for ident in ["overall"] + list(dict.fromkeys([*current, *old])):
        before = previous["overall"] if ident == "overall" and previous else old.get(ident, {}).get("status")
        after = doc["overall"] if ident == "overall" else current.get(ident, {}).get("status")
        if before != after:
            changes.append(dict(at=doc["generated_at"], id=ident, **{"from": before, "to": after},
                                detail=doc["summary"] if ident == "overall" else
                                current.get(ident, {}).get("detail", "目標已移除")))
    write_json(path, doc)
    if changes:
        with path.with_name("health_history.jsonl").open("ab") as stream:
            stream.write("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in changes).encode("utf-8"))
    return doc


def read_snapshot(*, path=None, out_dir=None, now_epoch=None):
    """唯讀快照；缺檔、壞檔或無效時間戳一律視為未知／過時。"""
    doc = read_json(Path(path) if path is not None else health_path(out_dir))
    if not valid_snapshot(doc):
        return dict(ok=True, overall="unknown", summary="後勤：尚無巡檢資料", generated_at=None,
                    checks=[], anomalies=[], age_seconds=None, stale=True)
    age = None
    try:
        generated = dt.datetime.fromisoformat(doc["generated_at"])
        if generated.tzinfo is not None:
            age = max(0, (time.time() if now_epoch is None else now_epoch) - generated.timestamp())
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    if age is None:
        return dict(doc, ok=True, overall="unknown", age_seconds=None, stale=True, note="健康檔時間戳無效")
    return dict(doc, ok=True, age_seconds=age, stale=age is None or age > STALE_SECONDS)


_start_lock = threading.Lock()
_active = None


def start_if_due(*, state_dir=None, now_epoch=None, runner=None, on_error=None):
    """共用巡檢鎖內重查節流、記時再背景巡檢；忙碌回 None 並提示。"""
    global _active
    state = Path(state_dir or os.environ.get("MYBOTS_MONITOR_STATE") or MONITOR_DIR / "state")
    stamp = state / "health_last.json"
    now_epoch = time.time() if now_epoch is None else now_epoch
    with _start_lock:
        if _active is not None and _active.is_alive():
            print(str(PatrolBusy()))
            return None
        guard = patrol_lock(state)
        try:
            guard.__enter__()
        except PatrolBusy as exc:
            print(str(exc))
            return None
        handed_off = False
        try:
            last = read_json(stamp)
            last = last.get("last_started") if isinstance(last, dict) else None
            if isinstance(last, (int, float)) and math.isfinite(last) and 0 <= now_epoch - last < INTERVAL_SECONDS:
                return None
            write_json(stamp, {"last_started": now_epoch})
            def background():
                try:
                    (runner or _run_once)()
                except Exception:
                    if on_error is not None:
                        on_error()
                finally:
                    guard.__exit__(None, None, None)
            # 鎖由背景協調執行緒持有至落盤完成；不等待底層逾時 daemon 探測。
            _active = threading.Thread(target=background, name="後勤巡檢", daemon=False)
            _active.start()
            handed_off = True
            return _active
        finally:
            if not handed_off:
                guard.__exit__(None, None, None)
