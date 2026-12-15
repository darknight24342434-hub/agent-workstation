"""forge.py json <verb>: JSON verbs for the BotForge web entry (WU1 read, WU2 write).

Contract: stdout carries exactly one JSON document (UTF-8, no BOM, no escaping of
non-ASCII); success exits 0, failure prints {"ok": false, "code", "message"} and
exits 2. Text is passed through verbatim, never rendered.

Read verbs (bots, bot, tasks, task, pairs, pair) write no file, create no directory, take no
lock, never read the 8791 token and never touch the network. Write verbs (create, assign,
memory-add, memory-forget, routine-set, upload, run-start, run-control) take their input only from one JSON object on
standard input (--stdin), go through the locked, audited state layer (forge.operation) and
add an "audit_id" (source "web") to the audit log. Read verbs also accept --stdin.
There is deliberately no verb that deletes anything.
WO1 (2026-10-19): read verbs status, timeline, request-show; write verbs reply, instruct, gate-create, gate-resolve;
every write verb except upload takes an optional retry_request (idempotency ledger, protocol.idempotent); every
refusal carries nextSteps[] (plain sentences with copyable commands). See DECISIONS.md「WO1 協定」.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import colorsys
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import stat
import sys
import time
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import cronlite
import fusion_client
import runner_config
import stateops
import statestore
import settings

STDIN_MAX = 100000
UPLOAD_STDIN_MAX = 1500000  # one upload segment: 1,000,000 raw bytes as base64 plus the other fields
TEXT_MAX = 200000
LIMIT_DEFAULT, LIMIT_MAX = 50, 500
THREAD_RE = re.compile(r"^[\w.-]{1,64}$")  # same character set as TalkBox talk.py
MSG_RE = re.compile(r"^(\d{3,})_(.+)\.md$")  # same as TalkBox talk.py
SECRET_KEY = re.compile(r"token|secret|passw|credential|api[_-]?key|private[_-]?key|access[_-]?key|authorization|cookie|bearer", re.I)


class Reject(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


# ------------------------------------------------------------ refusals carry nextSteps (WO1 P6, 2026-10-19)
# Shape copied from Orca's refusals (error.data.nextSteps: a list of plain sentences, each naming the exact command to
# run). A Reject may bring its own nextSteps; otherwise the code is looked up here; unknown codes get GENERIC_NEXT.
NEXT_STEPS = {
    "BAD_ARG": ["照 message 改好參數再送；看用法：{cli} <動詞> --help（json 動詞看 README「WU1／WU2」與「WO1」節的欄位表）"],
    "BAD_ID": ["編號格式不對；查現有的 run 與任務：{cli} status --json"],
    "NOT_FOUND": ["先確認編號存在：{cli} status --json", "查 run 清單：{cli} json runs"],
    "BUSY": ["鎖被占用（推進器或別的指令正在寫），等幾秒後用同一個 --retry-request 重送"],
    "EXISTS": ["已經有了；看現況：{cli} json bots"],
    "CONFIRM_REQUIRED": ["確認要派出會花錢的工單後，加上 confirm（run-start 用 confirm=RUN）再送"],
    "REJECTED_BEFORE_SUBMIT": ["送單前就被拒、8791 沒收到：照 message 修好 bot 設定或任務文字再派",
                               "看 bot 設定：{cli} json bot <bot id>"],
    "REJECTED_BY_8791": ["8791 檢查沒過、沒有開工：照 violations 逐條改任務文字再派"],
    "UNVERIFIED_SUBMIT": ["不要再送一張新的：先看 8791 執行台或 BOTFORGE_HOME\\Records\\Jobs 最新工單確認有沒有收到",
                          "查這個請求：{cli} request-show --retry-request {retry_request}"],
    "OPERATION_UNKNOWN": ["結果不明，不要換新的請求重送：先查 {cli} request-show --retry-request {retry_request}",
                          "再看任務狀態：{cli} status --json --task {task_id}；確定沒生效才用同一個 --retry-request 重送"],
    "SUBMIT_FAILED": ["8791 沒有受理；先確認 8791 在跑（http://127.0.0.1:8791），再用同一個 --retry-request 重送"],
    "TASK_NOT_STARTABLE": ["這一步現在不能派：看前置與目前狀態 {cli} status --json --run {run_id}",
                           "--retry-of 只能指名已失敗的那一次嘗試；還在跑的就等它結束"],
    "RETRY_LIMIT": ["每步最多重派 1 次；要再做請改用略過（json run-control action=skip）或加派新步驟（action=add）"],
    "BAD_STATE": ["看目前狀態再決定：{cli} status --json --run {run_id}"],
    "RETRY_REQUEST_CONFLICT": ["同一個 --retry-request 已經用在別的動作或不同參數；換一個新的 id 再送",
                               "查那一筆：{cli} request-show --retry-request {retry_request}"],
    "WORKER_DONE_ALREADY_SENT": ["這個任務已經結案，不要再發 worker-done；看結案內容：{cli} status --json --task {task_id}",
                                 "要補做請協調者重派一次新的嘗試：{cli} dispatch <bot> --task \"…\" --retry-of {task_id}"],
    "ARTIFACTS_REQUIRED": ["succeeded 要列實際產物：加 --artifacts \"<產物絕對路徑>\"；真的沒做完就改 --outcome failed"],
    "ARTIFACT_MISSING": ["產物路徑讀不到：確認檔案已寫好、用絕對路徑，再用同一個 --retry-request 重送"],
    "ARTIFACT_MISMATCH": ["結果檔裡那一行「檔案：」的 bytes／SHA-256 跟實檔不符：重算後改正那一行，再用同一個 --retry-request 重送"],
    "REPORT_MISSING": ["--report 要指向已存在的報告檔（絕對路徑）；沒有報告就拿掉 --report"],
    "ASK_TIMEOUT": ["問題還在等回覆、不會自動決定：用同一個 --retry-request 再跑一次 ask 續等，或 {cli} ask --task {task_id} --resume {question_id}",
                    "等的時候可以先做不受這題影響的部分；每個檢查點跑 {cli} status --json --task {task_id}"],
    "REDO_NEEDS_NEW_REQUEST": ["品管退件重做中：用新的 --retry-request（{retry_request}）再跑一次 worker-done，正文草稿照品管意見改好"],
    "UNKNOWN_SUBMIT_UNCHECKED": ["上一次送單結果不明：先查 8791 執行台或 BOTFORGE_HOME\\Records\\Jobs 有沒有那張工單",
                                 "確定 8791 沒收到才重派：json run-control 加 confirm=UNKNOWN_CHECKED（CLI：dispatch --run {run_id} --step <步驟> --confirm-unknown）"],
    "SUBMIT_PENDING": ["送單結果還在補對（推進器每分鐘掃一次 8791 工單檔，最多 15 分鐘）：稍後看 {cli} status --json --run {run_id}"],
    "PROMPT_REQUIRED": ["開 agent 格要給第一句任務：{cli} agent-launch --bot <bot> --prompt \"<任務>\"（或 --prompt @<UTF-8 檔案路徑>）"],
    "RUN_TASK_USE_RUN_RETRY": ["這個任務屬於 run {run_id} 的步驟 {step_id}，要經推進器重派：{cli} dispatch --run {run_id} --step {step_id}"],
    "ALREADY_ANSWERED": ["這題已經答過；看答案：{cli} status --json --task {task_id}"],
    "GATE_ALREADY_RESOLVED": ["這個閘已經決定過；看結果：{cli} status --json --run {run_id}",
                              "要重開被駁回的閘：{cli} json run-control --stdin（action=retry、step=閘編號）"],
    "NO_DOWNSTREAM": ["分工單還沒通過、沒有 integrate 可卡：等 {cli} status --json --run {run_id} 顯示 plan completed 後再建閘，或用 --before 指名還沒派出的步驟"],
    "AUDIT_MISSING": ["狀態可能已改但稽核沒落檔：先看 {cli} status --json，再決定要不要重送"],
    "WRITE_FAILED": ["寫檔失敗（多半是檔案被別的程式開著）：等幾秒用同一個 --retry-request 重送"],
}
GENERIC_NEXT = ["讀 message 了解原因；看目前狀態：{cli} status --json", "不要原封不動重送同一個請求"]


class _Blank(dict):
    def __missing__(self, key):
        return "<%s>" % key


def next_steps(f, code, fields):
    import protocol
    values = _Blank({k: v for k, v in (fields or {}).items() if isinstance(v, (str, int))})
    values["cli"] = protocol.cli_prefix(f)
    return [line.format_map(values) for line in NEXT_STEPS.get(code, GENERIC_NEXT)]


def refusal(f, code, message, **extra):
    """The one refusal document: ok false, stable code, message, extra data, nextSteps."""
    out = dict(ok=False, code=code, message=message, **extra)
    if not isinstance(out.get("nextSteps"), list):
        try:
            out["nextSteps"] = next_steps(f, code, out)
        except Exception:  # noqa: BLE001 - a hint must never break the refusal itself
            out["nextSteps"] = list(GENERIC_NEXT)
    return out


# ------------------------------------------------------------ helpers
def put_text(obj, key, text):
    obj[key] = text  # cap and flag are applied to the whole document by finish()


def scrub(value):
    """Drop credential-looking keys at any depth."""
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items() if not SECRET_KEY.search(str(k))}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def fit(value):
    """Cap every string at TEXT_MAX; return (value, cut) and flag the nearest enclosing dict."""
    if isinstance(value, str):
        return (value[:TEXT_MAX], True) if len(value) > TEXT_MAX else (value, False)
    if isinstance(value, list):
        items, cut = [], False
        for item in value:
            item, c = fit(item)
            items.append(item)
            cut = cut or (c and not isinstance(item, (dict, list)))
        return items, cut
    if isinstance(value, dict):
        out, cut = {}, False
        for k, item in value.items():
            item, c = fit(item)
            out[k] = item
            cut = cut or (c and not isinstance(item, dict))
        if cut:
            out["truncated"] = True
        return out, False
    return value, False


def finish(result):
    """Every output passes through here: credential keys removed, long strings capped and flagged."""
    return fit(scrub(result))[0]


def read_text(path):
    """Read UTF-8 (BOM tolerated, bad bytes replaced); links and reparse points rejected."""
    return statestore.no_links(path).read_bytes().decode("utf-8-sig", errors="replace")


def read_json(path):
    return json.loads(read_text(path))


def check_bot_id(f, value):
    if not isinstance(value, str) or not f.ID_RE.fullmatch(value):
        raise Reject("BAD_ID", "bot 代號不合格式（小寫英數、底線、減號，1-32 字）")
    return value


def check_task_id(f, value):
    if not isinstance(value, str) or not f.TASK_RE.fullmatch(value):
        raise Reject("BAD_ID", "任務編號不合格式")
    return value


def check_thread(value):
    if (not isinstance(value, str) or not THREAD_RE.fullmatch(value)
            or value in (".", "..") or ".." in value):
        raise Reject("BAD_ID", "互驗串名稱不合格式")
    return value


def avatar_color(bot_id):
    """Stable #rrggbb: hue from SHA-256(id), fixed saturation and lightness."""
    hue = int.from_bytes(hashlib.sha256(bot_id.encode("utf-8")).digest()[:4], "big") % 360
    r, g, b = colorsys.hls_to_rgb(hue / 360.0, 0.45, 0.55)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


def task_at(task_id):
    m = re.fullmatch(r"task_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})_.+", task_id)
    return "%s-%s-%sT%s:%s:%s" % m.groups() if m else None


def task_bot(task_id):
    return task_id.split("_", 3)[3]


def task_order(task_id):
    parts = task_id.split("_", 3)
    return (parts[1] + parts[2], task_id)


def safe_iterdir(path):
    try:
        return sorted(statestore.no_links(path).iterdir())
    except (OSError, statestore.StateError):
        return []


# ------------------------------------------------------------ tasks
def judge(f, task_id):
    """Fresh, write-free state judgement; same rules as forge.cmd_task_status."""
    d = f.TASKS / task_id
    row = dict(task_id=task_id, bot_id=task_bot(task_id), job_id=None, state="unknown",
               qc_status=None, qc_verdict=None, artifacts_verified=False,
               qc_receipt_verified=False, at=task_at(task_id), title="")
    detail = dict(prompt=None, result_text=None, result_path=None, artifacts=[],
                  qc=dict(status=None, verdict=None, receipt_path=None, report_path=None))
    try:
        prompt = read_text(d / "task.md")
        put_text(detail, "prompt", prompt)
        row["title"] = (prompt.splitlines() or [""])[0][:80]
    except (OSError, statestore.StateError):
        pass
    try:
        ref = read_json(d / "job_ref.json")
        if not isinstance(ref, dict):
            raise ValueError()
    except (OSError, ValueError, statestore.StateError):
        return row, detail, None
    row["job_id"] = ref.get("job_id") or None
    import rt_runtime
    detail["execution"] = rt_runtime.execution(ref)
    detail["result_path"] = ref.get("result_path")
    if not row["job_id"]:
        row["state"] = ref.get("state") if ref.get("state") in (
            "accepted", "executed", "qc_pass", "failed", "unknown") else "unknown"
        return row, detail, ref
    try:
        progress = fusion_client.job_progress(row["job_id"])  # file read only
    except fusion_client.FusionError:
        return row, detail, ref  # unknown, as tas\x6b-status would record
    raw, issue, entries = b"", None, []
    result = Path(ref.get("result_path") or "")
    if not result.is_absolute():
        issue = "BAD_RESULT_PATH"
    else:
        try:
            if statestore.no_links(result).is_file():
                raw = result.read_bytes()
                entries, issue = f.artifact_manifest(raw.decode("utf-8"), result)
            else:
                issue = "RESULT_MISSING"
        except (OSError, UnicodeError, statestore.StateError):
            issue = "RESULT_UNREADABLE"
    hashes_ok = issue is None and f.verify_artifacts(entries)
    qc_ok = f.verify_qc_receipt(progress, ref, raw)
    row.update(state=f.task_state(progress, hashes_ok, qc_ok),
               qc_status=progress.get("qc_status"), qc_verdict=progress.get("qc_verdict"),
               artifacts_verified=hashes_ok, qc_receipt_verified=qc_ok)
    # WO1 P7/P9: how the bot closed the task; a self-reported failure wins over a QC pass
    import protocol
    detail["closure"] = protocol.closure_for(f, task_id, ref, raw.decode("utf-8-sig", errors="replace") if raw else None)
    if (detail["closure"]["source"] and detail["closure"]["outcome"] == "failed" and row["state"] != "failed"
            and progress.get("status") in ("完成", "失敗", "停止")):
        row["state"] = "failed"
        detail["closure_error"] = "WORKER_REPORTED_FAILED"
    detail["qc"] = dict(status=progress.get("qc_status"), verdict=progress.get("qc_verdict"),
                        receipt_path=progress.get("qc_receipt_path"),
                        report_path=progress.get("qc_last_path"))
    if raw:
        put_text(detail, "result_text", raw.decode("utf-8-sig", errors="replace"))
    for item in entries:
        ok = False
        try:
            data = statestore.no_links(item["path"]).read_bytes()
            ok = len(data) == item["bytes"] and hashlib.sha256(data).hexdigest() == item["sha256"]
        except (OSError, statestore.StateError):
            pass
        detail["artifacts"].append(dict(path=item["path"], bytes=item["bytes"],
                                        sha256=item["sha256"], verified=ok))
    return row, detail, ref


def task_ids(f, bot=None):
    ids = [p.name for p in safe_iterdir(f.TASKS)
           if f.TASK_RE.fullmatch(p.name) and p.is_dir()
           and (bot is None or task_bot(p.name) == bot)]
    return sorted(ids, key=task_order, reverse=True)


def verb_tasks(f, a):
    bot = check_bot_id(f, a.bot) if a.bot is not None else None
    text = str(LIMIT_DEFAULT) if a.limit is None else a.limit
    if not re.fullmatch(r"[0-9]{1,6}", text) or not 1 <= int(text) <= LIMIT_MAX:
        raise Reject("BAD_ARG", "--limit 必須是 1 到 %d 的整數" % LIMIT_MAX)
    limit = int(text)
    return dict(ok=True, tasks=[judge(f, t)[0] for t in task_ids(f, bot)[:limit]])


def verb_task(f, a):
    tid = check_task_id(f, a.task_id)
    d = statestore.no_links(f.TASKS / tid)
    if not d.is_dir():
        raise Reject("NOT_FOUND", "查無任務 " + tid)
    row, detail, _ = judge(f, tid)
    task = dict(row)
    task.update(detail)
    return dict(ok=True, task=task)


# ------------------------------------------------------------ bots
def load_profile(f, bot_id):
    path = statestore.no_links(f.BOTS / bot_id / "profile.json")
    if not path.is_file():
        raise Reject("NOT_FOUND", "查無 bot " + bot_id)
    try:
        value = read_json(path)
    except ValueError:
        raise Reject("NOT_FOUND", "bot %s 的 profile.json 損壞" % bot_id) from None
    if not isinstance(value, dict):
        raise Reject("NOT_FOUND", "bot %s 的 profile.json 損壞" % bot_id)
    return value


def routine_list(f, bot_id):
    out = []
    for d in safe_iterdir(f.BOTS / bot_id / "routines"):
        path = d / "automation.json"
        try:
            if not d.is_dir() or not path.is_file():
                continue
        except OSError:
            continue
        try:
            data = read_json(path)
            if not isinstance(data, dict):
                raise ValueError()
        except (OSError, ValueError, statestore.StateError):
            out.append(dict(id=d.name, error="BAD_JSON"))
            continue
        runs = data.get("runs")
        runs = [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []
        out.append(dict(id=d.name, name=data.get("name"),
                        schedule=data.get("schedule"), trigger=data.get("trigger"),
                        timezone=data.get("timezone"), enabled=data.get("enabled"),
                        paused=data.get("paused"), runs_count=len(runs),
                        last_run=scrub(runs[-1]) if runs else None))
    return out


def last_task(f, bot_id):
    ids = task_ids(f, bot_id)[:1]
    if not ids:
        return None
    row = judge(f, ids[0])[0]
    return dict(task_id=row["task_id"], state=row["state"], at=row["at"])


def bot_card(f, bot_id):
    """One entry of the bots list; Reject(NOT_FOUND) when the profile is missing or damaged."""
    p = load_profile(f, bot_id)
    name = p.get("name") if isinstance(p.get("name"), str) else bot_id
    routines = [r for r in routine_list(f, bot_id) if "error" not in r]
    return dict(
        id=bot_id, name=p.get("name"), engine=p.get("engine"), model=p.get("model"),
        role=p.get("role"), box=p.get("box"),
        avatar=dict(initial=name[:1], color=avatar_color(bot_id), custom=p.get("avatar") or None),
        routine_count=len(routines),
        enabled_routine_count=sum(1 for r in routines if r.get("enabled") is True),
        last_task=last_task(f, bot_id))


def verb_bots(f, a):
    bots = []
    for d in safe_iterdir(f.BOTS):
        if not f.ID_RE.fullmatch(d.name) or not (d / "profile.json").is_file():
            continue
        try:
            bots.append(bot_card(f, d.name))
        except Reject:
            bots.append(dict(id=d.name, error="BAD_JSON"))
    out = dict(ok=True, bots=sorted(bots, key=lambda b: b["id"]))
    teams = load_teams(f)
    if teams is not None:
        out["teams"] = teams
    return out


TEAMS_MAX, TEAM_LIST_MAX, TEAM_NAME_MAX, TEAM_SCOPE_MAX = 30, 20, 40, 200


def clean_label(value, limit):
    """Display string for teams: control characters and separators dropped, then cut to limit."""
    if not isinstance(value, str):
        return ""
    kept = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cs", "Zl", "Zp", "Cc"))
    return fusion_client.mask_credentials(kept)[:limit]  # credential-looking values masked like other output


def clean_ids(f, value, cap):
    if not isinstance(value, list):
        return []
    ids = [x for x in value if isinstance(x, str) and f.ID_RE.fullmatch(x)]
    return ids[:cap]


def clean_team_metadata(key, value):
    """不可信的團隊外觀欄位一律清成 None；合法文字去除前後空白。"""
    if not isinstance(value, str) or any(ord(c) < 32 or 0x7f <= ord(c) <= 0x9f for c in value):
        return None
    if key == "color":
        return value if re.fullmatch(r"#[0-9A-Fa-f]{6}", value) else None
    value = value.strip()
    return value if 1 <= len(value) <= (4 if key == "icon" else 20) else None


def load_teams(f):
    """teams.json beside the bots folder -> {shared_qa, teams}; None when absent or malformed."""
    try:
        data = read_json(f.BOTS.parent / "teams.json")
    except (OSError, ValueError, statestore.StateError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("teams"), list):
        return None
    teams = []
    for item in data["teams"]:
        if len(teams) >= TEAMS_MAX:
            break
        if not isinstance(item, dict):
            continue
        tid = item.get("id")
        if not isinstance(tid, str) or not f.ID_RE.fullmatch(tid):
            continue
        pm = item.get("pm")
        teams.append(dict(
            id=tid,
            name=clean_label(item.get("name"), TEAM_NAME_MAX) or tid,
            pm=pm if isinstance(pm, str) and f.ID_RE.fullmatch(pm) else "",
            members=clean_ids(f, item.get("members"), TEAM_LIST_MAX),
            optional=clean_ids(f, item.get("optional"), TEAM_LIST_MAX),
            scope=clean_label(item.get("scope"), TEAM_SCOPE_MAX),
            **{k: clean_team_metadata(k, item.get(k)) for k in ("icon", "color", "leader_title")}))
    out = dict(shared_qa=clean_ids(f, data.get("shared_qa"), TEAM_LIST_MAX), teams=teams)
    chief = data.get("chief")
    if isinstance(chief, str) and f.ID_RE.fullmatch(chief):
        out["chief"] = chief  # WU8a: the top-level CEO bot id
    return out


def memory_tiers(f, bot_id):
    out = {}
    for tier in f.MEMORY_TIERS:
        try:
            text = read_text(f.BOTS / bot_id / "memory" / (tier + ".md"))
        except (OSError, statestore.StateError):
            text = ""
        out[tier] = [line for line in text.splitlines() if line.strip()]
    return out


def list_file(f, bot_id, name, key):
    try:
        value = read_json(f.BOTS / bot_id / name)
    except (OSError, ValueError, statestore.StateError):
        return []
    value = value.get(key) if isinstance(value, dict) else value
    return scrub(value) if isinstance(value, list) else []


UPLOAD_LIST_MAX = 200


def upload_list(f, bot_id):
    """Files directly inside the bot uploads folder: newest first, at most 200; no subfolders,
    no hidden (dot) names, no links. Read-only: nothing is created."""
    rows = []
    for item in safe_iterdir(f.BOTS / bot_id / "uploads"):
        if item.name.startswith("."):
            continue
        try:
            info = statestore.no_links(item).lstat()
        except (OSError, statestore.StateError):
            continue
        if stat.S_ISREG(info.st_mode):
            rows.append((info.st_mtime, item.name, info.st_size))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [dict(name=name, bytes=size,
                 mtime=datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds"))
            for mtime, name, size in rows[:UPLOAD_LIST_MAX]]


def verb_bot(f, a):
    bot_id = check_bot_id(f, a.id)
    profile = load_profile(f, bot_id)
    return dict(ok=True, bot=scrub(profile), memory=memory_tiers(f, bot_id),
                routines=routine_list(f, bot_id),
                skills=list_file(f, bot_id, "skills.json", "skills"),
                channels=list_file(f, bot_id, "channels.json", "channels"),
                uploads=upload_list(f, bot_id),
                uploads_dir=str(Path(os.path.abspath(f.BOTS / bot_id / "uploads"))))


# ------------------------------------------------------------ pairs
def thread_messages(path):
    out = []
    for item in safe_iterdir(path):
        m = MSG_RE.match(item.name)
        if not m or not item.is_file():
            continue
        try:
            raw = read_text(item)
        except (OSError, statestore.StateError):
            continue
        head = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
        body = head.group(2) if head else raw
        if head and body.startswith("\n"):
            body = body[1:]  # the single separator line after the header, not content
        if body.endswith("\n"):
            body = body[:-1]  # the writer final newline; all other whitespace is kept
        msg = dict(seq=int(m.group(1)), speaker=m.group(2),
                   kind="observer" if m.group(2) == "ceo" else "turn")
        put_text(msg, "text", body)
        out.append(msg)
    return sorted(out, key=lambda x: x["seq"])


def pair_dir(f, name):
    root = statestore.no_links(f.TALK_ROOT)
    path = statestore.no_links(root / name)
    if path.parent != root or not (path / "thread.json").is_file():
        raise Reject("NOT_FOUND", "查無互驗串 " + name)
    return path


def pair_meta(path):
    try:
        meta = read_json(path / "thread.json")
    except (OSError, ValueError, statestore.StateError):
        raise Reject("NOT_FOUND", "互驗串 %s 的 thread.json 損壞" % path.name) from None
    if not isinstance(meta, dict):
        raise Reject("NOT_FOUND", "互驗串 %s 的 thread.json 損壞" % path.name)
    parts = meta.get("participants") if isinstance(meta.get("participants"), list) else []
    status = "closed" if (path / "_CLOSED").exists() else meta.get("status")
    return dict(name=path.name, side_a=parts[0] if parts else None,
                side_b=parts[1] if len(parts) > 1 else None, status=status)


def verb_pairs(f, a):
    pairs = []
    for path in safe_iterdir(f.TALK_ROOT):
        if not THREAD_RE.fullmatch(path.name) or not (path / "thread.json").is_file():
            continue
        try:
            head = pair_meta(path)
        except Reject:
            continue
        msgs = thread_messages(path)
        stamps = [p.stat().st_mtime for p in safe_iterdir(path)
                  if p.name == "thread.json" or MSG_RE.match(p.name)]
        pairs.append(dict(name=head["name"], side_a=head["side_a"], side_b=head["side_b"],
                          turns=sum(1 for m in msgs if m["kind"] == "turn"), status=head["status"],
                          updated_at=datetime.fromtimestamp(max(stamps)).astimezone().isoformat(
                              timespec="seconds") if stamps else None))
    return dict(ok=True, pairs=sorted(pairs, key=lambda p: p["name"]))


def verb_pair(f, a):
    name = check_thread(a.name)
    path = pair_dir(f, name)
    head = pair_meta(path)
    return dict(ok=True, pair=dict(name=head["name"], side_a=head["side_a"],
                                   side_b=head["side_b"], status=head["status"]),
                messages=thread_messages(path))


# ------------------------------------------------------------ write verbs (WU2)
ENGINES = ("claude", "codex", "agy")
ENGINES_ON_8791 = ("claude", "codex", "agy")  # 2026-10-19 起 agy 以 8791 引擎層代理執行（見 forge.ENGINES_ON_8791）
TIERS = ("profile", "log", "note")
PER_FIRE = "每次觸發會向 8791 派一張工單"
STATE_CODES = dict(NO_SUCH_BOT="NOT_FOUND", BOT_EXISTS="EXISTS", BAD_MODEL="BAD_ARG",
                   BAD_ENGINE="BAD_ARG", BAD_MEMORY_TIER="BAD_ARG", BAD_UNTIL="BAD_ARG",
                   EMPTY_MEMORY="BAD_ARG", MISSING_PARAM="BAD_ARG", BAD_PARAM="BAD_ARG",
                   LOCK_BUSY="BUSY", BAD_ID="BAD_ID",
                   READBACK_MISMATCH="OPERATION_UNKNOWN")  # WO1: the write may have landed; never a plain refusal


class Failed(Exception):
    """A forge function ended through fail(): exit code plus the text it printed."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


def check_text(name, value, limit, multiline=False):
    """String field: non-blank, at most `limit` characters, no control characters
    (newline only when multiline), no lone surrogates, no line or paragraph separators."""
    if not isinstance(value, str):
        raise Reject("BAD_ARG", "%s 必須是字串" % name)
    if not value.strip():
        raise Reject("BAD_ARG", "%s 不可空白" % name)
    if len(value) > limit:
        raise Reject("BAD_ARG", "%s 超過 %d 字" % (name, limit))
    for ch in value:
        cat = unicodedata.category(ch)
        if cat in ("Cs", "Zl", "Zp") or (cat == "Cc" and not (multiline and ch == "\n")):
            raise Reject("BAD_ARG", "%s 含不允許的控制字元" % name)
    return value


def need_payload(a):
    payload = getattr(a, "payload", None)
    if not isinstance(payload, dict):
        raise Reject("BAD_ARG", "寫入動詞只接受 --stdin（一份 JSON 物件）")
    return payload


def new_audit():
    return dict(source="web", audit_id="web_" + uuid.uuid4().hex[:12])


def audit_confirmed(f, audit):
    """The audit record must really be on disk before a write verb reports success."""
    try:
        found = any(r.get("audit_id") == audit["audit_id"] and r.get("source") == "web"
                    for r in reversed(statestore.records(f.CEO_LOG)))
    except statestore.StateError:
        found = False
    if not found:
        raise Reject("AUDIT_MISSING", "狀態已處理但查無稽核紀錄 " + audit["audit_id"])
    return audit["audit_id"]


def capture(fn, *args, **kw):
    """Run a forge function that may print or call fail(); stdout must stay one JSON document."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            value = fn(*args, **kw)
    except SystemExit as exc:
        raise Failed(exc.code if isinstance(exc.code, int) else 2,
                     (out.getvalue() + err.getvalue()).strip()) from None
    except statestore.StateError as exc:
        raise Reject(STATE_CODES.get(str(exc).split(":")[0], "STATE_ERROR"), str(exc)) from None
    except OSError as exc:
        raise Reject("WRITE_FAILED", "%s: %s" % (type(exc).__name__, exc)) from None
    return value, out.getvalue()


def quiet(fn, *args, **kw):
    try:
        return capture(fn, *args, **kw)[0]
    except Failed as exc:
        raise Reject("BOT_INVALID", exc.text[:300]) from None


def audited(f, bot_id, target, action, params, callback, audit, create=False):
    """The one audited write path: forge.operation (global audit lock, bot lock, journal) with a
    per-request id in the dedupe key, so two deliberate identical clicks are never swallowed."""
    key_params = dict(params, request_id=audit["audit_id"])
    for attempt in range(5):
        try:
            return quiet(f.operation, bot_id, target, action, key_params, callback, "state",
                         create=create, audit_extra=audit)
        except Reject as exc:
            # Windows refuses os.replace while a reader (a page polling `bot`) holds the file open.
            # The transaction already rolled back, so a short wait and one more try is safe.
            if exc.code != "WRITE_FAILED" or "PermissionError" not in exc.message or attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def verb_create(f, a):
    p = need_payload(a)
    bot_id = check_bot_id(f, p["id"])
    name = check_text("name", p["name"], 40)
    role = check_text("role", p["role"], 500, multiline=True)
    engine = p["engine"]
    if engine not in ENGINES:
        raise Reject("BAD_ARG", "engine 只准 " + "、".join(ENGINES))
    model = check_text("model", p["model"], 100)
    if "fable" in model.lower() and not settings.fable_model_ok(f, bot_id, engine, model):
        raise Reject("BAD_ARG", "Fable 只開放已啟用的主 CEO 席")
    try:
        if not settings.fable_model_ok(f, bot_id, engine, model):
            stateops.model_allowed(f.TALK, engine, model)  # 沿用 TalkBox 正本白名單
    except statestore.StateError as exc:
        raise Reject("BAD_ARG", str(exc)) from None
    if statestore.no_links(f.BOTS / bot_id / "profile.json").exists():
        raise Reject("EXISTS", "已有 bot " + bot_id)
    audit = new_audit()
    result, _ = quiet(f.create_bot, bot_id, name, role, engine, model, audit_extra=audit)
    if result != "OK":
        raise Reject("DUPLICATE_OP", "同一建立動作剛處理過：" + str(result))
    return dict(ok=True, bot=bot_card(f, bot_id), audit_id=audit_confirmed(f, audit))


def check_attach(uploads, value):
    """Attachment must be an absolute path inside this bot own uploads folder and an existing file."""
    if not isinstance(value, str) or not value or len(value) > 1000:
        raise Reject("BAD_ARG", "attach 每項必須是絕對路徑字串")
    check_text("attach", value, 1000)
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or ":" in value[2:]:
        raise Reject("BAD_ARG", "attach 必須是絕對路徑，不得含 .. 或資料流")
    norm = Path(os.path.abspath(path))
    root = Path(os.path.abspath(uploads))
    try:
        statestore.no_links(norm)
    except statestore.StateError:
        raise Reject("BAD_ARG", "attach 不得經過連結") from None
    if norm == root or not norm.is_relative_to(root):
        raise Reject("BAD_ARG", "attach 必須位於該 bot 的 uploads 之內")
    if not norm.is_file():
        raise Reject("BAD_ARG", "attach 不是既有檔案：" + value)
    return str(norm)


def parse_violations(text):
    """Read the VIOLATIONS_JSON line printed by cmd_assign; anything malformed gives []."""
    found = re.search(r"^VIOLATIONS_JSON: (.*)$", text, re.M)
    if not found:
        return []
    try:
        items = json.loads(found[1])
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    return [dict(rule=i["rule"], message=i["message"]) for i in items
            if isinstance(i, dict) and isinstance(i.get("rule"), str) and isinstance(i.get("message"), str)]


def verb_assign(f, a):
    p = need_payload(a)
    bot_id = check_bot_id(f, p["bot"])
    task = check_text("task", p["task"], 8000, multiline=True)
    attach = p.get("attach", [])
    if not isinstance(attach, list) or len(attach) > 5:
        raise Reject("BAD_ARG", "attach 最多 5 個")
    load_profile(f, bot_id)
    uploads = f.BOTS / bot_id / "uploads"
    paths = [check_attach(uploads, item) for item in attach]
    audit = new_audit()
    ns = SimpleNamespace(bot=bot_id, task=task, attach=paths, from_routine=None, local=False,
                         step_limit=60, token_limit=600000, audit_extra=audit)
    ref = dispatch_via_assign(f, ns)
    return dict(ok=True, task_id=ref["task_id"], job_id=ref["job_id"], state="accepted",
                audit_id=audit_confirmed(f, audit))


def dispatch_via_assign(f, ns):
    """forge.cmd_assign answered as a receipt dict or a Reject with a stable code (shared by json assign and the
    WO1 CLI verb dispatch)."""
    try:
        _, out = capture(f.cmd_assign, ns)
    except Failed as exc:
        found = re.search(r"TASK_ID: (task_\S+)", exc.text)
        extra = dict(task_id=found[1]) if found else {}
        if exc.code == 3:
            raise Reject("REJECTED_BEFORE_SUBMIT", exc.text[:500], **extra) from None
        if "VALIDATE_FAILED" in exc.text:
            extra["violations"] = parse_violations(exc.text)
            raise Reject("REJECTED_BY_8791", exc.text[:2000], **extra) from None
        if "UNVERIFIED_SUBMIT" in exc.text:
            raise Reject("UNVERIFIED_SUBMIT", exc.text[:500], **extra) from None
        raise Reject("SUBMIT_FAILED", exc.text[:500], **extra) from None
    line = next((x for x in reversed(out.splitlines()) if x.startswith("FORGE_ASSIGN_JSON: ")), None)
    if line is None:
        raise Reject("SUBMIT_FAILED", "派單沒有回收據")
    ref = json.loads(line[len("FORGE_ASSIGN_JSON: "):])
    if ref.get("state") != "accepted" or not ref.get("job_id"):
        raise Reject("SUBMIT_FAILED", "8791 沒有受理", task_id=ref.get("task_id"))
    return ref


def memory_args(f, a):
    p = need_payload(a)
    bot_id = check_bot_id(f, p["bot"])
    if p["tier"] not in TIERS:
        raise Reject("BAD_ARG", "tier 只准 " + "、".join(TIERS))
    line = check_text("line", p["line"], 400)
    load_profile(f, bot_id)
    return bot_id, p["tier"], line


def verb_memory_add(f, a):
    bot_id, tier, line = memory_args(f, a)
    params = dict(fact=line, tier=tier, scope="agent")
    audit = new_audit()
    result, _ = audited(f, bot_id, "memory", "write", params,
                        lambda tx: stateops.state(f, tx, bot_id, "memory", "write", params), audit)
    if result == "PROFILE_FULL":
        raise Reject("PROFILE_FULL", "profile 記憶已滿 40 行，請先整理")
    if result not in ("OK", "DUP"):
        raise Reject("STATE_ERROR", str(result))
    return dict(ok=True, bot=bot_id, tier=tier, added=result == "OK",
                lines=memory_tiers(f, bot_id)[tier], audit_id=audit_confirmed(f, audit))


def verb_memory_forget(f, a):
    bot_id, tier, line = memory_args(f, a)
    if line != line.strip():
        raise Reject("BAD_ARG", "line 前後不可有空白（必須與記憶整行相同）")
    params = dict(tier=tier, line=line)
    audit = new_audit()
    result, _ = audited(f, bot_id, "memory", "forget-exact", params,
                        lambda tx: stateops.memory_forget_exact(f, tx, bot_id, tier, line), audit)
    if result == "NOT_FOUND":
        raise Reject("NOT_FOUND", "查無與此整行完全相同的記憶")
    return dict(ok=True, bot=bot_id, tier=tier, forgotten=True,
                lines=memory_tiers(f, bot_id)[tier], audit_id=audit_confirmed(f, audit))


def enable_checks(f, profile, record):
    """Everything that must hold before a routine may be switched on; raises Reject, writes nothing."""
    schedule = record.get("schedule")
    if not isinstance(schedule, str) or not schedule.strip():
        raise Reject("NO_SCHEDULE", "此例程沒有 cron 排程（trigger 型不可由網頁開啟）")
    try:
        cronlite.parse(schedule)
    except ValueError as exc:
        raise Reject("BAD_SCHEDULE", str(exc)) from None
    if not isinstance(record.get("prompt"), str) or not record["prompt"].strip():
        raise Reject("NO_PROMPT", "例程沒有提示詞")
    engine, model = profile.get("engine"), profile.get("model")
    if engine not in ENGINES_ON_8791:
        raise Reject("ENGINE_UNSUPPORTED_ON_8791:%s" % engine, "此引擎不能經 8791 派單")
    if profile.get("box") != "local-box":
        raise Reject("BOX_UNSUPPORTED", "只支援 local-box 的 bot")
    if not isinstance(model, str) or ("fable" in model.lower() and not settings.fable_model_ok(f, profile.get("id"), engine, model)):
        raise Reject("MODEL_UNSUPPORTED", "型號不可派工")
    try:
        if not settings.fable_model_ok(f, profile.get("id"), engine, model):
            stateops.model_allowed(f.TALK, engine, model)
        config = runner_config.load(f.BOTS)
        zone = cronlite.get_zone(record.get("timezone") or config["timezone"])
        cursor, fires = f.now().astimezone(zone), []
        for _ in range(3):
            cursor = cronlite.next_after(schedule, cursor).astimezone(zone)
            fires.append(cursor.isoformat(timespec="seconds"))
    except statestore.StateError as exc:
        raise Reject("MODEL_UNSUPPORTED", str(exc)) from None
    except ValueError as exc:
        raise Reject("BAD_SCHEDULE", str(exc)) from None
    return dict(next_fire=fires, per_fire=PER_FIRE, engine=engine, model=model)


def verb_routine_set(f, a):
    p = need_payload(a)
    bot_id = check_bot_id(f, p["bot"])
    routine = p["routine"]
    if not isinstance(routine, str) or not f.ID_RE.fullmatch(routine):
        raise Reject("BAD_ID", "例程代號不合格式（小寫英數、底線、減號，1-32 字）")
    enabled = p["enabled"]
    if enabled and p.get("confirm") != "ENABLE":
        raise Reject("CONFIRM_REQUIRED", "開啟例程必須帶 confirm=ENABLE，未改任何東西")
    profile = load_profile(f, bot_id)
    path = statestore.no_links(f.BOTS / bot_id / "routines" / routine / "automation.json")
    if not path.is_file():
        raise Reject("NOT_FOUND", "查無例程 %s/%s" % (bot_id, routine))
    audit, shown = new_audit(), {}

    def apply(tx):
        # Same bot lock the runner takes around its read-modify-write (bots/<id>/.lock).
        try:
            record = read_json(path)
        except ValueError:
            raise statestore.StateError("BAD_STATE: automation.json 損壞") from None
        if not isinstance(record, dict):
            raise statestore.StateError("BAD_STATE: automation.json 損壞")
        before = dict(enabled=record.get("enabled"), paused=record.get("paused"))
        if enabled:
            shown.update(enable_checks(f, profile, record))
        after = dict(enabled=enabled, paused=not enabled)
        if after != before:
            record.update(after, updated_at=f.now().isoformat())
            tx.json(path, record)
        return "OK", dict(routine=routine, before=before, after=after)

    audited(f, bot_id, "routine", "set", dict(routine=routine, enabled=enabled), apply, audit)
    return dict(ok=True, bot=bot_id, routine=routine, enabled=enabled, **shown,
                audit_id=audit_confirmed(f, audit))


# ------------------------------------------------------------ upload (WU7)
UPLOAD_MAX = 200 * 1024 * 1024  # one whole file (200 MiB); bigger files go straight into the folder
SEGMENT_MAX = 1000000  # raw bytes in one segment
PARTIAL_MAX = 10  # unfinished uploads per bot
PARTIAL_TTL = 24 * 3600
NAME_MAX = 120
BLOCKED_EXT = frozenset("exe dll bat cmd com ps1 psm1 vbs vbe js jse wsf wsh msi msp scr lnk reg hta cpl jar".split())
RESERVED_NAME = re.compile("^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)
NAME_FORBIDDEN = frozenset("\\/:*?\"<>|")
BIDI_CONTROLS = frozenset("‪‫‬‭‮⁦⁧⁨⁩")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{16}$")
PARTIAL_FILE_RE = re.compile(r"^([0-9a-f]{16})\.(part|json)$")


def check_upload_name(value):
    """Final file name for an upload: basename only, control characters dropped, then the
    Windows-safe rules. Returns the cleaned name or raises Reject(BAD_ARG)."""
    if not isinstance(value, str):
        raise Reject("BAD_ARG", "name 必須是字串")
    for ch in value:
        if unicodedata.category(ch) in ("Cs", "Zl", "Zp") or ch in BIDI_CONTROLS:
            raise Reject("BAD_ARG", "檔名含不允許的字元")
    text = "".join(ch for ch in value if unicodedata.category(ch) != "Cc")
    name = re.split(r"[\\/]", text)[-1]
    if not name:
        raise Reject("BAD_ARG", "檔名是空的")
    bad = sorted(set(name) & NAME_FORBIDDEN)
    if bad:
        raise Reject("BAD_ARG", "檔名不得含 " + " ".join(bad))
    if name[0] == "." or name[-1] == ".":
        raise Reject("BAD_ARG", "檔名不得以句點開頭或結尾")
    if name != name.rstrip():
        raise Reject("BAD_ARG", "檔名不得以空白結尾")
    if RESERVED_NAME.fullmatch(name.split(".")[0].rstrip(" ")):
        raise Reject("BAD_ARG", "檔名是 Windows 保留名")
    if len(name) > NAME_MAX:
        raise Reject("BAD_ARG", "檔名超過 %d 字" % NAME_MAX)
    ext = name.rpartition(".")[2].lower() if "." in name else ""
    if ext in BLOCKED_EXT:
        raise Reject("BAD_ARG", "不收副檔名 ." + ext + "（可執行或腳本類）")
    return name


def trash_partial(pdir, upload_id):
    """Move this upload .part and .json into .partial/_trash (rename only, nothing is deleted)."""
    trash = statestore.no_links(pdir / "_trash")
    trash.mkdir(exist_ok=True)
    stamp = "%s_%s" % (datetime.now().strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:6])
    for ext in ("part", "json"):
        src = statestore.no_links(pdir / (upload_id + "." + ext))
        if src.is_file():
            os.replace(src, statestore.no_links(trash / ("%s_%s.%s" % (upload_id, stamp, ext))))


def sweep_partials(pdir):
    """Move partials idle for more than 24 hours into _trash; return the ids still live.
    Only files named <16 hex>.part or <16 hex>.json inside .partial are ever looked at."""
    groups = {}
    for item in safe_iterdir(pdir):
        m = PARTIAL_FILE_RE.fullmatch(item.name)
        if m and item.is_file():
            groups.setdefault(m.group(1), []).append(item)
    live, now = [], time.time()
    for upload_id, items in groups.items():
        if now - max(i.stat().st_mtime for i in items) > PARTIAL_TTL:
            trash_partial(pdir, upload_id)
        else:
            live.append(upload_id)
    return live


def file_sha256(path):
    h = hashlib.sha256()
    with statestore.no_links(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def decode_segment(data):
    if len(data) > (SEGMENT_MAX + 2) // 3 * 4:
        raise Reject("BAD_ARG", "單段原始資料不得超過 %d bytes" % SEGMENT_MAX)
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise Reject("BAD_ARG", "data 不是合法的 base64") from None
    if not raw:
        raise Reject("BAD_ARG", "data 是空的")
    if len(raw) > SEGMENT_MAX:
        raise Reject("BAD_ARG", "單段原始資料不得超過 %d bytes" % SEGMENT_MAX)
    return raw


def store_segment(f, bot_id, name, size, sha, offset, raw, upload_id):
    """Under the bot lock: sweep stale partials, then start or continue one upload.
    Returns (upload_id, received, complete). A complete upload has passed its SHA-256 check."""
    pdir = statestore.no_links(f.BOTS / bot_id / "uploads" / ".partial")
    with statestore.FileLock(f.BOTS / bot_id / ".lock"):
        pdir.mkdir(parents=True, exist_ok=True)
        live = sweep_partials(pdir)
        if upload_id is None:
            if offset != 0:
                raise Reject("BAD_ARG", "第一段的 offset 必須是 0")
            if len(live) >= PARTIAL_MAX:
                raise Reject("TOO_MANY_PARTIALS", "這個 bot 已有 %d 個未完成的上傳，請稍後再試" % PARTIAL_MAX)
            upload_id = secrets.token_hex(8)
            meta = dict(bot=bot_id, name=name, size=size, sha256=sha,
                        created=datetime.now().astimezone().isoformat(timespec="seconds"))
            statestore.no_links(pdir / (upload_id + ".part")).open("xb").close()
            statestore.no_links(pdir / (upload_id + ".json")).write_bytes(
                json.dumps(meta, ensure_ascii=False).encode("utf-8"))
        else:
            if not UPLOAD_ID_RE.fullmatch(upload_id):
                raise Reject("BAD_ARG", "upload_id 格式不合")
            try:
                meta = read_json(pdir / (upload_id + ".json"))
                statestore.no_links(pdir / (upload_id + ".part")).stat()
            except (OSError, ValueError, statestore.StateError):
                raise Reject("BAD_ARG", "查無這個未完成的上傳，請重新開始") from None
            if (not isinstance(meta, dict) or meta.get("name") != name
                    or meta.get("size") != size or meta.get("sha256") != sha):
                raise Reject("BAD_ARG", "name、size、sha256 與第一段不一致")
        part = statestore.no_links(pdir / (upload_id + ".part"))
        have = part.stat().st_size
        if offset == have:
            with part.open("ab") as handle:
                try:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                except OSError:
                    handle.truncate(have)
                    raise
            have += len(raw)
        elif offset < have:
            with part.open("rb") as handle:
                handle.seek(offset)
                same = handle.read(len(raw)) == raw
            if not same:
                raise Reject("BAD_ARG", "offset %d 小於已收 %d，且資料與已收內容不同" % (offset, have))
        else:
            raise Reject("BAD_ARG", "offset %d 跳號，已收 %d" % (offset, have))
        if have < size:
            return upload_id, have, False
        if have > size or file_sha256(part) != sha:
            trash_partial(pdir, upload_id)
            raise Reject("BAD_ARG", "整檔 SHA-256 與宣告不符，這次上傳已作廢（暫存搬進 _trash）")
        return upload_id, have, True


def place_upload(f, bot_id, upload_id, name, size, sha):
    """Audited move of a verified partial to uploads/<final name>; never overwrites."""
    uploads = statestore.no_links(f.BOTS / bot_id / "uploads")
    pdir = uploads / ".partial"
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    result = {}

    def move(tx):
        part = statestore.no_links(pdir / (upload_id + ".part"))
        if not part.is_file():
            raise statestore.StateError("NO_PARTIAL: " + upload_id)
        for n in range(1, 1000):
            final = name if n == 1 else "%s (%d)%s" % (stem, n, dot + ext if dot else "")
            dest = statestore.no_links(uploads / final)
            if os.path.lexists(dest):
                continue
            try:
                os.rename(part, dest)  # on Windows an existing target fails instead of being replaced
            except FileExistsError:
                continue
            break
        else:
            raise statestore.StateError("NAME_EXHAUSTED: " + name)
        trash_partial(pdir, upload_id)  # the part is gone; this moves the small .json beside it
        result.update(name=final, path=str(Path(os.path.abspath(dest))))
        return "OK", dict(uploaded_name=final, bytes=size, sha256=sha)

    audit = new_audit()
    audited(f, bot_id, "uploads", "upload", dict(upload_id=upload_id, name=name, bytes=size, sha256=sha),
            move, audit)
    return result, audit_confirmed(f, audit)


def verb_upload(f, a):
    p = need_payload(a)
    bot_id = check_bot_id(f, p["bot"])
    name = check_upload_name(p["name"])
    size, offset, sha, upload_id = p["size"], p["offset"], p["sha256"], p.get("upload_id")
    if size < 1:
        raise Reject("BAD_ARG", "size 必須大於 0（空檔案不上傳）")
    if size > UPLOAD_MAX:
        raise Reject("BAD_ARG", "檔案超過 %d MB；大檔請直接放進該 bot 的 uploads 資料夾" % (UPLOAD_MAX >> 20))
    if not SHA_RE.fullmatch(sha):
        raise Reject("BAD_ARG", "sha256 必須是 64 位小寫十六進位")
    if offset < 0:
        raise Reject("BAD_ARG", "offset 不可為負")
    raw = decode_segment(p["data"])
    if offset + len(raw) > size:
        raise Reject("BAD_ARG", "這一段超出宣告的檔案大小")
    load_profile(f, bot_id)
    try:
        upload_id, received, complete = store_segment(f, bot_id, name, size, sha, offset, raw, upload_id)
        if not complete:
            return dict(ok=True, done=False, upload_id=upload_id, received=received, size=size)
        placed, audit_id = place_upload(f, bot_id, upload_id, name, size, sha)
    except statestore.StateError as exc:
        raise Reject(STATE_CODES.get(str(exc).split(":")[0], "STATE_ERROR"), str(exc)) from None
    except OSError as exc:
        raise Reject("WRITE_FAILED", "%s: %s" % (type(exc).__name__, exc)) from None
    return dict(ok=True, done=True, path=placed["path"], name=placed["name"], bytes=size,
                sha256=sha, audit_id=audit_id)


# ------------------------------------------------------------ team runs (WU8a)
RUN_REQUEST_MAX = 8000


def verb_runs(f, a):
    import teamrun
    return dict(ok=True, runs=teamrun.list_runs(f))


def verb_run(f, a):
    import teamrun
    run_id = teamrun.check_run_id(a.run_id)
    return dict(ok=True, run=teamrun.run_view(f, run_id))


def verb_run_start(f, a):
    import teamrun
    p = need_payload(a)
    if p.get("confirm") != "RUN":
        raise Reject("CONFIRM_REQUIRED", "run-start 會自動派出多張會花錢的工單（每個 run 上限 %d 張），"
                     "必須帶 confirm=RUN，未建立任何 run" % teamrun.MAX_TASKS)
    kind = p["kind"]
    if kind not in ("chief", "team"):
        raise Reject("BAD_ARG", "kind 只准 chief 或 team")
    if "analyze" in p and type(p["analyze"]) is not bool:
        raise Reject("BAD_ARG", "analyze 要是布林值")
    if kind == "team" and p.get("analyze") is True:
        raise Reject("BAD_ARG", "kind=team 不可啟用 analyze")
    if "deliver_dir" in p:
        teamrun.validate_deliver_dir(p["deliver_dir"])
    request = check_text("request", p["request"], RUN_REQUEST_MAX, multiline=True)
    cfg = teamrun.teams_config(f)
    team = p.get("team")
    require = p.get("require", [])
    if kind == "team":
        if not isinstance(team, str) or not team:
            raise Reject("BAD_ARG", "kind=team 必須帶 team")
        if require:
            raise Reject("BAD_ARG", "require 只用於 kind=chief")
        plan_bot = teamrun.team_of(cfg, team)["pm"]
    else:
        if team is not None:
            raise Reject("BAD_ARG", "kind=chief 不帶 team")
        plan_bot = teamrun.chief_bot(cfg)
        if not isinstance(require, list) or len(require) > 12 or not all(isinstance(x, str) for x in require):
            raise Reject("BAD_ARG", "require 要是字串陣列（最多 12 個）")
        bots = teamrun.all_bot_ids(f)
        for need in require:
            problem = teamrun.parse_target(need, cfg, bots)
            if problem:
                raise Reject("BAD_ARG", "require：" + problem)
    load_profile(f, plan_bot)
    attach = p.get("attach", [])
    if not isinstance(attach, list) or len(attach) > 5:
        raise Reject("BAD_ARG", "attach 最多 5 個")
    uploads = f.BOTS / plan_bot / "uploads"
    paths = [check_attach(uploads, item) for item in attach]
    audit = new_audit()
    run = quiet(teamrun.start, f, kind, request, team=team, require=require, attach=paths, audit=audit,
                analyze=p.get("analyze"), deliver_dir=p.get("deliver_dir"), mode=p.get("mode", "direct"), lineup=p.get("lineup"))
    return dict(ok=True, run_id=run["run_id"], max_tasks=run["max_tasks"], audit_id=audit_confirmed(f, audit))


def verb_run_control(f, a):
    import teamrun
    p = need_payload(a)
    run_id = teamrun.check_run_id(p["run_id"])
    action = p["action"]
    step = p.get("step")
    to, brief = p.get("to"), p.get("brief")
    reason = p.get("reason", brief)
    if action == "cancel":
        reason = check_text("reason", reason, 2000, multiline=True)
    if action in ("skip", "retry", "approve") and not isinstance(step, str):
        raise Reject("BAD_ARG", "%s 必須帶 step" % action)
    if action == "approve":
        brief = check_text("brief", brief, 2000, multiline=True)  # 人工判通過 must carry the reason
    if action == "add":
        if not isinstance(to, str):
            raise Reject("BAD_ARG", "add 必須帶 to（team:<id> 或 bot:<id>）")
        brief = check_text("brief", brief, 4000, multiline=True)
    audit = new_audit()
    result = quiet(teamrun.control, f, run_id, action, step_id=step, to=to, brief=brief, audit=audit,
                   confirm=p.get("confirm"), reason=reason)
    return dict(ok=True, **result, audit_id=audit_confirmed(f, audit))


# ------------------------------------------------------------ WO1 protocol verbs (2026-10-19)
def verb_status(f, a):
    """Read-only protocol view: one task (bot checkpoint), one run tree, or the overview."""
    import protocol
    import teamrun
    run_id, task_id = getattr(a, "run_id", None), getattr(a, "task_id", None)
    if run_id and task_id:
        raise Reject("BAD_ARG", "run_id 與 task_id 只能擇一")
    if task_id:
        return protocol.task_status(f, check_task_id(f, task_id), since=check_since(getattr(a, "since", None)))
    if run_id:
        return dict(ok=True, run=teamrun.protocol_view(f, teamrun.check_run_id(run_id)))
    return dict(ok=True, **teamrun.protocol_overview(f))


def check_since(value):
    if value is None:
        return 0
    if isinstance(value, str):
        if not re.fullmatch(r"[0-9]{1,9}", value):
            raise Reject("BAD_ARG", "since 要是 0 以上的整數")
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise Reject("BAD_ARG", "since 要是 0 以上的整數")
    return value


def verb_timeline(f, a):
    import protocol
    import teamrun
    view = getattr(a, "view", "all")
    if view not in ("boss", "eng", "all"):
        raise Reject("BAD_ARG", "view 只准 boss、eng 或 all")

    def page(path, only_task=None):
        # view 與 task 篩選都在湊滿 limit 之前；游標涵蓋已掃過的工程事件。
        out, next_since = [], since
        try:
            raw = statestore.no_links(path).read_bytes()
        except (OSError, statestore.StateError):
            return out, next_since
        for line in raw.decode("utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or not isinstance(rec.get("seq"), int) or rec["seq"] <= since:
                continue
            next_since = rec["seq"]
            if only_task is not None and rec.get("task_id") != only_task:
                continue
            if view == "boss" and protocol.event_view(rec) != "boss":
                continue
            out.append(protocol.boss_event(rec) if view == "boss" else rec)
            if len(out) >= int(text):
                break
        return out, next_since

    run_id, task_id = getattr(a, "run_id", None), getattr(a, "task_id", None)
    if bool(run_id) == bool(task_id):
        raise Reject("BAD_ARG", "timeline 要帶 run_id 或 task_id（擇一）")
    since = check_since(getattr(a, "since", None))
    text = str(LIMIT_MAX) if getattr(a, "limit", None) is None else str(a.limit)
    if not re.fullmatch(r"[0-9]{1,6}", text) or not 1 <= int(text) <= 5000:
        raise Reject("BAD_ARG", "limit 必須是 1 到 5000 的整數")
    if run_id:
        teamrun.load_run(f, teamrun.check_run_id(run_id))
        root = protocol.root_run_id(f, run_id)
        path = protocol.timeline_file(f, run_id=run_id)
        events, next_since = page(path)
        return dict(ok=True, root_run_id=root, path=str(path),
                    events=events, view=view, next_since=next_since)
    protocol.task_dir(f, check_task_id(f, task_id))
    ref = protocol.task_ref(f.TASKS / task_id)
    path = protocol.timeline_file(f, run_id=ref.get("run_id"), task_id=task_id)
    events, next_since = page(path, only_task=task_id)
    return dict(ok=True, path=str(path), events=events, view=view, next_since=next_since)


def verb_request_show(f, a):
    import protocol
    return protocol.request_show(f, getattr(a, "retry_request", None))


def verb_reply(f, a):
    import protocol
    p = need_payload(a)
    audit = new_audit()
    result = protocol._reply_checked(f, p["task_id"], p["question_id"], p["answer"], by=p.get("by"), audit=audit,
                                     retry_request=p.get("retry_request"))
    return dict(result, audit_id=audit_confirmed(f, audit))


def verb_instruct(f, a):
    import protocol
    p = need_payload(a)
    audit = new_audit()
    result = protocol._instruct_checked(f, p["task_id"], p["text"], by=p.get("by"), audit=audit,
                                        retry_request=p.get("retry_request"))
    return dict(result, audit_id=audit_confirmed(f, audit))


def verb_gate_create(f, a):
    import teamrun
    p = need_payload(a)
    audit = new_audit()
    result = teamrun.gate_create(f, teamrun.check_run_id(p["run_id"]), p["question"], options=p.get("options"),
                                 before=p.get("before"), gate_id=p.get("gate"), by=p.get("by"), audit=audit,
                                 retry_request=p.get("retry_request"))
    return dict(result, audit_id=audit_confirmed(f, audit))


def verb_gate_resolve(f, a):
    import teamrun
    p = need_payload(a)
    audit = new_audit()
    result = teamrun.gate_resolve(f, teamrun.check_run_id(p["run_id"]), p["gate"], p["decision"],
                                  answer=p.get("answer"), by=p.get("by"), audit=audit,
                                  retry_request=p.get("retry_request"),
                                  **{k: p[k] for k in ("groups", "deliver_dir", "ceo_model", "team_models") if k in p})
    return dict(result, audit_id=audit_confirmed(f, audit))


def verb_agents(f, a):
    import agents
    return agents.list_agents(f, run_id=getattr(a, "run_id", None))


def verb_agent_launch(f, a):
    import agents
    p = need_payload(a)
    audit = new_audit()
    result = agents.launch(f, p["bot"], engine=p.get("engine"), model=p.get("model"), workdir=p.get("workdir"),
                           prompt=p["prompt"], start=bool(p.get("start")), audit=audit,
                           run_id=p.get("run_id"), step_id=p.get("step_id"))
    return dict(result, audit_id=audit_confirmed(f, audit))


def verb_chief_say(f, a):
    """主 CEO 送話，與命令列共用同一實作。"""
    import chief
    p = need_payload(a)
    audit = new_audit()
    result = chief.say(f, p["text"], shell=p.get("shell", "cli"),
                       retry_request=p.get("retry_request"), audit=audit, mode=p.get("mode", "direct"), lineup=p.get("lineup"), run_id=p.get("run_id"))
    return dict(result, audit_id=audit_confirmed(f, audit))


def verb_chief_log(f, a):
    """主 CEO 會話與即時待決事項。"""
    import chief
    return chief.log(f, since=getattr(a, "since", None) if getattr(a, "since", None) is not None else 0,
                     limit=getattr(a, "limit", None) if getattr(a, "limit", None) is not None else 100)


def verb_health(f, a):
    """後勤唯讀快照；共用時間戳驗證，無效回 unknown／stale 並保留明細。"""
    from monitor import health_collector
    return health_collector.read_snapshot(out_dir=Path(f.LIVE_ROOT) / "monitor")


def verb_settings_get(f, a):
    return settings.get(f)


def verb_settings_set(f, a):
    p = need_payload(a)
    audit = new_audit()
    result = settings.apply(f, p["section"], p["changes"], p["expected_hash"], audit=audit,
                            retry_request=p.get("retry_request"), by=p.get("by"))
    # 重播必須核對第一次成功的稽核收據，不能替重播產生查無紀錄的新 id。
    receipt_audit = dict(audit, audit_id=result.get("audit_id") or audit["audit_id"])
    return dict(result, audit_id=audit_confirmed(f, receipt_audit))


READ_VERBS = dict(bots=verb_bots, bot=verb_bot, tasks=verb_tasks, task=verb_task,
                  pairs=verb_pairs, pair=verb_pair, runs=verb_runs, run=verb_run,
                  status=verb_status, timeline=verb_timeline)
READ_VERBS["health"] = verb_health
READ_VERBS["settings-get"] = verb_settings_get
READ_VERBS["request-show"] = verb_request_show
READ_VERBS["agents"] = verb_agents
READ_VERBS["chief-log"] = verb_chief_log
WRITE_VERBS = {"settings-set": verb_settings_set, "create": verb_create, "assign": verb_assign, "memory-add": verb_memory_add,
               "memory-forget": verb_memory_forget, "routine-set": verb_routine_set,
               "upload": verb_upload, "run-start": verb_run_start,
               "run-control": verb_run_control,
               "reply": verb_reply, "instruct": verb_instruct, "gate-create": verb_gate_create,
               "gate-resolve": verb_gate_resolve, "agent-launch": verb_agent_launch,
               "chief-say": verb_chief_say}
VERBS = dict(READ_VERBS, **WRITE_VERBS)
# write verbs whose effect carries the request id (they find their own earlier effect): a pending retry_request may be
# redone; every other write verb with a pending (interrupted) request answers OPERATION_UNKNOWN instead of running twice
REQUEST_AWARE = ("json:reply", "json:instruct", "json:gate-create", "json:gate-resolve")

# --stdin field tables: verb -> (required, optional). Anything else is BAD_ARG.
FIELD_TYPES = dict(id=str, name=str, role=str, engine=str, model=str, bot=str, task=str, line=str,
                   tier=str, routine=str, confirm=str, limit=int, attach=list, enabled=bool,
                   size=int, offset=int, data=str, sha256=str, upload_id=str,
                   kind=str, request=str, require=list, team=str, run_id=str, action=str, step=str,
                   to=str, brief=str, reason=str, analyze=bool, deliver_dir=str, groups=list,
                   task_id=str, question_id=str, answer=str, question=str, options=list, before=list, gate=str,
                   decision=str, text=str, by=str, since=int, retry_request=str, workdir=str, prompt=str, start=bool,
                   shell=str, view=str, step_id=str, section=str, changes=dict, expected_hash=str,
                   mode=str, lineup=str, ceo_model=str, team_models=(list, dict))
RID = ("retry_request",)
STDIN_FIELDS = {
    "health": ((), ()),
    "settings-get": ((), ()),
    "settings-set": (("section", "changes", "expected_hash"), ("by",) + RID),
    "chief-say": (("text",), ("shell", "mode", "lineup", "run_id") + RID),
    "chief-log": ((), ("since", "limit")),
    "bots": ((), ()), "bot": (("id",), ()), "tasks": ((), ("bot", "limit")), "task": (("id",), ()),
    "pairs": ((), ()), "pair": (("name",), ()),
    "create": (("id", "name", "role", "engine", "model"), RID),
    "assign": (("bot", "task"), ("attach",) + RID),
    "memory-add": (("bot", "tier", "line"), RID), "memory-forget": (("bot", "tier", "line"), RID),
    "routine-set": (("bot", "routine", "enabled"), ("confirm",) + RID),
    "upload": (("bot", "name", "size", "sha256", "offset", "data"), ("upload_id",)),
    "runs": ((), ()), "run": (("run_id",), ()),
    "run-start": (("kind", "request"), ("team", "require", "attach", "confirm", "analyze", "deliver_dir", "mode", "lineup") + RID),
    "run-control": (("run_id", "action"), ("step", "to", "brief", "confirm", "reason") + RID),
    # WO1 (2026-10-19)
    "status": ((), ("run_id", "task_id", "since")),
    "timeline": ((), ("run_id", "task_id", "since", "limit", "view")),
    "request-show": (("retry_request",), ()),
    "reply": (("task_id", "question_id", "answer"), ("by",) + RID),
    "instruct": (("task_id", "text"), ("by",) + RID),
    "gate-create": (("run_id", "question"), ("options", "before", "gate", "by") + RID),
    "gate-resolve": (("run_id", "gate", "decision"), ("answer", "by", "groups", "deliver_dir", "ceo_model", "team_models") + RID),
    "agents": ((), ("run_id",)),
    "agent-launch": (("bot", "prompt"), ("engine", "model", "workdir", "start", "run_id", "step_id") + RID),
}


def reject_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key " + key)
        out[key] = value
    return out


def read_stdin_object(limit=STDIN_MAX):
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        raise Reject("BAD_ARG", "沒有標準輸入")
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise Reject("BAD_ARG", "標準輸入超過 %d 位元組" % limit)
    if not raw.strip():
        raise Reject("BAD_ARG", "標準輸入是空的，需要一份 JSON 物件")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=reject_duplicate_keys)
    except (ValueError, RecursionError):  # includes UnicodeDecodeError
        raise Reject("BAD_ARG", "標準輸入不是合法的 UTF-8 JSON") from None
    if not isinstance(data, dict):
        raise Reject("BAD_ARG", "標準輸入必須是一份 JSON 物件")
    return data


def stdin_namespace(argv):
    """argv must be exactly one verb plus --stdin; every parameter comes from the JSON object."""
    rest = [x for x in argv if x != "--stdin"]
    if argv.count("--stdin") != 1 or len(rest) != 1 or rest[0] not in VERBS:
        raise Reject("BAD_ARG", "--stdin 只能搭配一個動詞，命令列不得有其他參數")
    verb = rest[0]
    data = read_stdin_object(UPLOAD_STDIN_MAX if verb == "upload" else STDIN_MAX)
    required, optional = STDIN_FIELDS[verb]
    extra = sorted(set(data) - set(required) - set(optional))
    if extra:
        raise Reject("BAD_ARG", "表外欄位：" + "、".join(extra))
    missing = [k for k in required if k not in data]
    if missing:
        raise Reject("BAD_ARG", "缺少欄位：" + "、".join(missing))
    for key, value in data.items():
        want = FIELD_TYPES[key]
        if not isinstance(value, want) or (want is int and isinstance(value, bool)):
            raise Reject("BAD_ARG", "欄位 %s 型別錯誤" % key)
    ns = SimpleNamespace(verb=verb, id=None, task_id=None, name=None, bot=None, limit=None, payload=None,
                         run_id=None, since=None, retry_request=None)
    if verb in WRITE_VERBS:
        ns.payload = data
    elif verb == "task":
        ns.task_id = data["id"]
    else:
        ns.id, ns.name, ns.bot = data.get("id"), data.get("name"), data.get("bot")
        ns.limit = str(data["limit"]) if "limit" in data else None
        ns.run_id = data.get("run_id")
        ns.view = data.get("view", "all")
        ns.task_id, ns.since, ns.retry_request = data.get("task_id"), data.get("since"), data.get("retry_request")
    return ns


def emit(value):
    sys.stdout.buffer.write(json.dumps(finish(value), ensure_ascii=False).encode("utf-8", errors="replace"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


def call_verb(f, a):
    """A write verb with retry_request goes through the idempotency ledger (WO1 P5); everything else runs directly."""
    payload = getattr(a, "payload", None)
    rid = payload.get("retry_request") if isinstance(payload, dict) else None
    # settings.apply 自己管理冪等帳，避免同一請求在內外兩層重複取得鎖。
    if a.verb not in WRITE_VERBS or rid is None or a.verb == "settings-set":
        return VERBS[a.verb](f, a)
    import protocol
    args = {k: v for k, v in payload.items() if k != "retry_request"}
    name = "json:" + a.verb
    return protocol.idempotent(f, rid, name, args, lambda: VERBS[a.verb](f, a),
                               blind_unsafe=name not in REQUEST_AWARE)


def run(a, f):
    """Entry used by forge.cmd_json; f is the loaded forge module."""
    try:
        result = call_verb(f, a)
        code = 0
    except Reject as exc:
        result, code = refusal(f, exc.code, exc.message, **exc.extra), 2
    except statestore.StateError as exc:
        payload = getattr(a, "payload", None)
        rid = payload.get("retry_request") if isinstance(payload, dict) else None
        name = "OPERATION_UNKNOWN" if str(exc).startswith("READBACK_MISMATCH") else STATE_CODES.get(
            str(exc).split(":")[0], "NOT_FOUND")
        result, code = refusal(f, name, str(exc), **(dict(retry_request=rid) if rid else {})), 2
    except (OSError, ValueError) as exc:
        result, code = refusal(f, "NOT_FOUND", str(exc)), 2
    except Exception as exc:  # keep the one-JSON-document contract
        result, code = refusal(f, "INTERNAL", type(exc).__name__), 2
    emit(result)
    return code


class JsonParser(argparse.ArgumentParser):
    """Parse errors keep the one-JSON-document contract (BAD_ARG, exit 2)."""

    def error(self, message):
        emit(refusal(None, "BAD_ARG", message))
        sys.exit(2)

    def exit(self, status=0, message=None):
        if status:
            emit(refusal(None, "BAD_ARG", (message or "").strip()))
        sys.exit(status)


def build_parser():
    ap = JsonParser(prog="forge.py json")
    sub = ap.add_subparsers(dest="verb", required=True, parser_class=JsonParser)
    sub.add_parser("settings-get")
    sub.add_parser("health")
    sub.add_parser("bots")
    sub.add_parser("bot").add_argument("id")
    t = sub.add_parser("tasks")
    t.add_argument("--bot")
    t.add_argument("--limit")
    sub.add_parser("task").add_argument("task_id")
    sub.add_parser("pairs")
    sub.add_parser("pair").add_argument("name")
    sub.add_parser("runs")
    sub.add_parser("run").add_argument("run_id")
    s = sub.add_parser("status")  # WO1
    s.add_argument("--run", dest="run_id")
    s.add_argument("--task", dest="task_id")
    s.add_argument("--since")
    t = sub.add_parser("timeline")
    t.add_argument("--run", dest="run_id")
    t.add_argument("--task", dest="task_id")
    t.add_argument("--since")
    t.add_argument("--limit")
    sub.add_parser("request-show").add_argument("--retry-request", dest="retry_request", required=True)
    t.add_argument("--view", default="all")
    sub.add_parser("agents").add_argument("--run-id", dest="run_id")
    cl = sub.add_parser("chief-log")
    cl.add_argument("--since", type=int)
    cl.add_argument("--limit", type=int)
    for verb in WRITE_VERBS:  # no command-line form: run() answers BAD_ARG asking for --stdin
        sub.add_parser(verb)
    return ap


def main(argv, f):
    try:
        a = stdin_namespace(argv) if "--stdin" in argv else build_parser().parse_args(argv)
    except Reject as exc:
        emit(refusal(f, exc.code, exc.message))
        return 2
    return run(a, f)
