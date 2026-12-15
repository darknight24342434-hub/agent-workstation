# -*- coding: utf-8 -*-
"""protocol.py - WO1（2026-10-19）：抄 Orca agent 協定進 MyBots 後台的共用層。

只抄設計、自己寫（Orca 為 MIT，但這裡沒有搬它的程式碼）。規則見 DECISIONS.md「WO1 協定」P1–P12，欄位見
bots/_schema.md「WO1 協定檔」節。

  * 冪等帳本：requests/<sha256 前 32 碼>.json（--retry-request；completed／pending／refused／absent）
  * 每個任務的協定狀態：tasks/<tid>/protocol.json（ask 的問題、reply 的答案、instruct 的補充指示）
  * 結案：tasks/<tid>/worker_done.json（只寫一次）＋結果檔尾端的「## 結案（worker_done）」區塊
  * 事件流：runs/<根 run>/timeline.jsonl（單發任務：tasks/<tid>/timeline.jsonl），只追加

所有拒絕一律丟 forge_json.Reject（code＋message＋nextSteps），CLI 與 json 動詞同一套。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

import forge_json
import fusion_client
import statestore

Reject = forge_json.Reject

RETRY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
QID_RE = re.compile(r"^q[1-9]\d*$")  # no hidden cap on the number of questions (P12)
OUTCOMES = ("succeeded", "failed")
SUMMARY_MAX = 600
QUESTION_MAX = 2000
ANSWER_MAX = 4000
INSTRUCT_MAX = 4000
OPTION_MAX = 200
OPTIONS_MAX = 10
ARTIFACTS_MAX = 50
BY_MAX = 40
EVENT_TEXT_MAX = 4000
EVENT_TITLE_MAX = 120
ASK_WAIT_DEFAULT = 60
ASK_WAIT_MAX = 600
ASK_POLL_SECONDS = 2.0
TIMELINE_VERSION = 1
CLOSURE_HEADER = "## 結案（worker_done）"
CLOSURE_KEYS = (("changed", "摘要-改了什麼："), ("found", "摘要-發現什麼："), ("left", "摘要-還剩什麼："))
ARTIFACT_LINE = re.compile(r"檔案：(.+?)｜(\d+)｜([0-9a-fA-F]{64})")
# dispatch codes after which 8791 may or may not hold the job: the ledger stays pending (never replay blind)
UNKNOWN_CODES = ("UNVERIFIED_SUBMIT", "OPERATION_UNKNOWN")
# refusals after which the effect exists but is not finished (the question was asked): the entry stays pending
UNFINISHED_CODES = ("ASK_TIMEOUT",)
# refusals that may be raised after the change already landed (write or audit trouble): for verbs without an effect id
# the entry stays pending, so the same request id answers OPERATION_UNKNOWN instead of applying the change twice
AFTER_EFFECT_CODES = ("WRITE_FAILED", "AUDIT_MISSING", "STATE_ERROR", "INTERNAL")


# ---------------------------------------------------------------- 階段 2-C：事件分層（只影響讀取檢視）
OWNER_EVENTS = frozenset({
    "run_start", "analysis", "analysis_confirmed", "roundtable", "ceo_chosen", "plan", "child_run", "question", "reply",
    "gate_created", "gate_resolved", "worker_done", "step_failed", "run_paused", "run_done", "run_cancelled",
})


def event_view(e):
    """已知的Operator事件歸 boss，其餘（含新型別）一律歸工程層。"""
    return "boss" if e.get("type") in OWNER_EVENTS else "eng"


def boss_event(e):
    """回傳淺拷貝；摘要資料另建字典，保留原文字且不改來源事件。"""
    out = dict(e)
    keys = {"worker_done": ("outcome", "summary", "result_path", "revision"),
            "plan": ("items", "integrate")}.get(e.get("type"))
    if keys is not None:
        data = e.get("data") if isinstance(e.get("data"), dict) else {}
        out["data"] = {k: data[k] for k in keys if k in data}
    return out


def filter_view(events, view):
    """boss 只保留Operator事件；eng 與 all 都看全貌，摘要精簡由呼叫端套用。"""
    if view not in ("boss", "eng", "all"):
        raise Reject("BAD_ARG", "view 只准 boss、eng 或 all")
    return [e for e in events if view != "boss" or event_view(e) == "boss"]


# ---------------------------------------------------------------- small helpers
def clip(text, limit):
    text = text if isinstance(text, str) else ("" if text is None else str(text))
    return text if len(text) <= limit else text[:limit] + "…（已截斷）"


def stamp(f):
    return f.now().isoformat(timespec="seconds")


def read_json(path, default=None):
    try:
        return json.loads(statestore.no_links(path).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, statestore.StateError):
        return default


def write_json(path, value):
    """Atomic write plus read-back: the protocol never reports success on bytes it did not see land."""
    raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_or_unknown(path, raw)
    return raw


def atomic_or_unknown(path, raw):
    try:
        statestore.atomic_write(path, raw)
    except statestore.StateError as exc:
        if str(exc).startswith("READBACK_MISMATCH"):
            raise Reject("OPERATION_UNKNOWN", "寫入後讀回不符：%s" % path) from None
        raise
    if statestore.no_links(path).read_bytes() != raw:
        raise Reject("OPERATION_UNKNOWN", "寫入後讀回不符：%s" % path)


def check_retry(value):
    if value is None:
        return None
    if not isinstance(value, str) or not RETRY_RE.fullmatch(value):
        raise Reject("BAD_ARG", "--retry-request 只准 1–80 字英數與 _.:-")
    return value


def check_by(value, default="boss"):
    if value is None or value == "":
        return default
    return forge_json.check_text("by", value, BY_MAX)


def check_options(values):
    values = list(values or [])
    if len(values) > OPTIONS_MAX:
        raise Reject("BAD_ARG", "選項最多 %d 個" % OPTIONS_MAX)
    return [forge_json.check_text("option", v, OPTION_MAX) for v in values]


def cli_prefix(f=None):
    """The copyable command prefix used in prompts and nextSteps: python and forge.py resolved, never hard-coded."""
    forge_path = Path(getattr(f, "HERE", None) or Path(__file__).resolve().parent) / "forge.py"
    try:
        import toolpath
        return '& "%s" "%s"' % (toolpath.resolve("python"), forge_path)
    except Exception:  # noqa: BLE001 - a hint string must never break a refusal
        return 'python "%s"' % forge_path


# ---------------------------------------------------------------- idempotency ledger (--retry-request)
def requests_dir(f):
    return f.BOTS.parent / "requests"


def request_path(f, rid):
    return statestore.no_links(requests_dir(f) / (hashlib.sha256(rid.encode("utf-8")).hexdigest()[:32] + ".json"))


def digest(args):
    return hashlib.sha256(json.dumps(args, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def request_show(f, rid):
    rid = check_retry(rid)
    if rid is None:
        raise Reject("BAD_ARG", "request-show 要帶 --retry-request")
    rec = read_json(request_path(f, rid))
    if not isinstance(rec, dict) or rec.get("retry_request") != rid:
        return dict(ok=True, retry_request=rid, state="absent",
                    note="absent 不代表沒發生：查任務或 run 的狀態再決定要不要重送")
    out = dict(ok=True, retry_request=rid, state=rec.get("state"), verb=rec.get("verb"),
               started_at=rec.get("started_at"), finished_at=rec.get("finished_at"))
    if rec.get("state") == "completed":
        out["result"] = rec.get("result")
    if rec.get("refusal"):
        out["refusal"] = rec.get("refusal")
    return out


def idempotent(f, rid, verb, args, fn, blind_unsafe=None, done=None):
    """Run fn() once per retry-request id. Same id + same verb/args replays the stored receipt; a refusal (nothing took
    effect) may be redone; a pending entry (interrupted, or unfinished like an unanswered ask) is redone only for verbs
    whose effect carries the request id (they find their own earlier effect and return it); every other verb — dispatch
    and the generic json write verbs — refuses with OPERATION_UNKNOWN instead of running twice. One request id runs
    under one lock at a time. done(result) False keeps the entry pending (an ask answered later must be re-read)."""
    blind_unsafe = (verb == "dispatch") if blind_unsafe is None else blind_unsafe
    rid = check_retry(rid)
    if rid is None:
        return fn()
    path = request_path(f, rid)
    path.parent.mkdir(parents=True, exist_ok=True)
    with statestore.FileLock(path.with_name(path.name + ".lock")):
        return _idempotent_locked(f, rid, verb, args, fn, blind_unsafe, done, path)


def _idempotent_locked(f, rid, verb, args, fn, blind_unsafe, done, path):
    want = digest(args)
    rec = dict(retry_request=rid, verb=verb, digest=want, state="pending", started_at=stamp(f), finished_at=None)
    try:
        with path.open("xb") as handle:
            handle.write((json.dumps(rec, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except FileExistsError:
        old = read_json(path, {})
        if old.get("verb") != verb or old.get("digest") != want:
            raise Reject("RETRY_REQUEST_CONFLICT", "這個 --retry-request 已用在別的動作或不同參數（%s）" % old.get("verb"),
                         retry_request=rid) from None
        if old.get("state") == "completed":
            result = dict(old.get("result") or {})
            result["replayed"] = True
            return result
        if old.get("state") == "pending" and blind_unsafe:
            raise Reject("OPERATION_UNKNOWN", "同一個請求上次執行結果不明（可能已生效），不重做",
                         retry_request=rid) from None
        rec = dict(old, state="pending", retried_at=stamp(f))
        write_json(path, rec)
    try:
        result = fn()
    except Reject as exc:
        if exc.code in UNKNOWN_CODES + UNFINISHED_CODES or (blind_unsafe and exc.code in AFTER_EFFECT_CODES):
            rec.update(state="pending", refusal=dict(code=exc.code, message=exc.message[:300]))
        else:
            rec.update(state="refused", refusal=dict(code=exc.code, message=exc.message[:300]), finished_at=stamp(f))
        exc.extra.setdefault("retry_request", rid)
        try:
            write_json(path, rec)
        except (Reject, OSError, statestore.StateError):
            pass  # the entry stays as it was (pending at worst): the original refusal is what the caller must see
        raise
    if done is not None and not done(result):
        rec.update(state="pending", last_result=result)
    else:
        rec.update(state="completed", result=result, finished_at=stamp(f))
    write_json(path, rec)
    return result


# ---------------------------------------------------------------- tasks
def task_dir(f, tid):
    forge_json.check_task_id(f, tid)
    d = statestore.no_links(f.TASKS / tid)
    if not d.is_dir():
        raise Reject("NOT_FOUND", "查無任務 " + tid, task_id=tid)
    return d


def task_ref(d):
    ref = read_json(d / "job_ref.json", {})
    return ref if isinstance(ref, dict) else {}


UNREADABLE = object()


def task_ref_strict(d):
    """{} when the task has no job_ref yet, UNREADABLE when one exists but cannot be read now, else the ref."""
    path = Path(d) / "job_ref.json"
    try:
        if not path.exists():
            return {}
        value = json.loads(statestore.no_links(path).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, statestore.StateError):
        return UNREADABLE
    return value if isinstance(value, dict) else UNREADABLE


def protocol_state(d):
    state = read_json(d / "protocol.json", None)
    if not isinstance(state, dict):
        state = dict(v=1, task_id=d.name, questions=[], instructions=[])
    state.setdefault("questions", [])
    state.setdefault("instructions", [])
    return state


def pending_questions(d):
    return [q for q in protocol_state(d)["questions"] if q.get("status") == "pending"]


# ---------------------------------------------------------------- timeline
def runs_dir(f):
    return f.BOTS.parent / "runs"


def root_run_id(f, run_id, limit=12):
    """Follow parent links up to the tree root (read-only; a broken link stops at the last readable run)."""
    seen, cur = set(), run_id
    for _ in range(limit):
        if cur in seen:
            break
        seen.add(cur)
        run = read_json(runs_dir(f) / cur / "run.json", None)
        if not isinstance(run, dict):
            break
        if run.get("root_run_id"):
            return run["root_run_id"]
        parent = (run.get("parent") or {}).get("run_id")
        if not parent:
            return cur
        cur = parent
    return cur


def timeline_file(f, run_id=None, task_id=None):
    if run_id:
        return statestore.no_links(runs_dir(f) / root_run_id(f, run_id) / "timeline.jsonl")
    return statestore.no_links(f.TASKS / task_id / "timeline.jsonl")


def actor(kind, ident=None):
    return dict(kind=kind, id=ident)


def append_event(f, etype, *, run_id=None, task_id=None, step_id=None, attempt_id=None, job_id=None,
                 who=None, to=None, title="", text="", data=None, retry_request=None):
    """Append one event (schema: bots/_schema.md「timeline.jsonl」). Returns the record."""
    if not run_id and not task_id:
        raise ValueError("event needs run_id or task_id")
    path = timeline_file(f, run_id=run_id, task_id=task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with statestore.FileLock(path.with_name(path.name + ".lock")):
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = b""
        rec = dict(v=TIMELINE_VERSION, seq=raw.count(b"\n") + 1, ts=f.now().isoformat(timespec="seconds"),
                   event_id="ev_" + secrets.token_hex(6), type=etype,
                   root_run_id=root_run_id(f, run_id) if run_id else None, run_id=run_id, step_id=step_id,
                   attempt_id=attempt_id, task_id=task_id, job_id=job_id,
                   actor=who or actor("system", "forge"), to=to, title=clip(title, EVENT_TITLE_MAX),
                   text=clip(text, EVENT_TEXT_MAX), data=data or {}, retry_request=retry_request)
        with path.open("ab") as handle:
            handle.write((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
    return rec


def safe_event(f, etype, errors=None, **kw):
    """Timeline writes never stop the main flow (run.json stays the source of truth)."""
    try:
        return append_event(f, etype, **kw)
    except Exception as exc:  # noqa: BLE001 - courtesy write
        if errors is not None:
            errors.append("事件流寫入失敗 %s：%s" % (etype, type(exc).__name__))
        return None


def task_event(f, d, etype, **kw):
    """Event about one task: into its run's timeline when it belongs to a run, else the task's own."""
    ref = task_ref(d)
    kw.setdefault("task_id", d.name)
    kw.setdefault("job_id", ref.get("job_id"))
    kw.setdefault("step_id", ref.get("step_id"))
    kw.setdefault("attempt_id", ref.get("attempt_id") or d.name)
    return safe_event(f, etype, run_id=ref.get("run_id"), **kw)


def read_timeline(f, run_id=None, task_id=None, since=0, limit=500, only_task=None):
    """Events with seq > since, oldest first; only_task filters before the limit is applied."""
    path = timeline_file(f, run_id=run_id, task_id=task_id)
    try:
        raw = path.read_bytes()
    except (OSError, statestore.StateError):
        return []
    out = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("seq"), int) and rec["seq"] > since:
            if only_task is None or rec.get("task_id") == only_task:
                out.append(rec)
    return out if limit is None else out[:limit]


# ---------------------------------------------------------------- closure (result contract v2)
def artifact_lines(text):
    out = {}
    for line in (text or "").splitlines():
        m = ARTIFACT_LINE.fullmatch(line.strip())
        if m:
            out[m[1].strip().casefold()] = (int(m[2]), m[3].lower())
    return out


def parse_closure(text):
    """Parse the last「## 結案（worker_done）」block. Returns dict(found, outcome, summary, products, report, record,
    problems). Rules = DECISIONS P8 (1-4); rule 5 needs the worker_done record, see check_closure."""
    out = dict(found=False, outcome=None, summary={}, products=[], product_meta={}, report=None, record=None,
               problems=[])
    lines = (text or "").splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == CLOSURE_HEADER]
    if not starts:
        out["problems"].append("沒有結案區塊（%s）" % CLOSURE_HEADER)
        return out
    out["found"] = True
    block = []
    for line in lines[starts[-1] + 1:]:
        if line.startswith("## "):
            break
        block.append(line.strip())
    results = [line[len("結果："):].strip() for line in block if line.startswith("結果：")]
    if len(results) != 1:
        out["problems"].append("結果：行要剛好一行（實際 %d 行）" % len(results))
    if results:
        if results[-1] in OUTCOMES:
            out["outcome"] = results[-1]
        else:
            out["problems"].append("結果：只准 succeeded 或 failed")
    for key, prefix in CLOSURE_KEYS:
        vals = [line[len(prefix):].strip() for line in block if line.startswith(prefix)]
        if not vals or not vals[-1]:
            out["problems"].append("缺 %s" % prefix.rstrip("："))
        else:
            out["summary"][key] = vals[-1]
    # 產物：<path> or 產物：<path>｜<bytes>｜<SHA-256> (worker-done writes the second form)
    out["products"] = [line[len("產物："):].split("｜")[0].strip() for line in block if line.startswith("產物：")]
    for line in block:
        if not line.startswith("產物：") or "｜" not in line:
            continue  # old form: path only
        m = re.fullmatch(r"產物：(.+?)｜(\d+)｜([0-9a-fA-F]{64})", line)
        if m:
            out["product_meta"][m[1].strip().casefold()] = (int(m[2]), m[3].lower())
        else:
            out["problems"].append("「產物：」行的 bytes／SHA-256 格式不對：%s" % line)
    reports = [line[len("報告："):].strip() for line in block if line.startswith("報告：")]
    if not reports:
        out["problems"].append("缺 報告：行（沒有就寫「無」）")
    else:
        out["report"] = None if reports[-1] in ("", "無") else reports[-1]
    records = [line[len("結案紀錄："):].strip() for line in block if line.startswith("結案紀錄：")]
    out["record"] = records[-1] if records else None
    files = artifact_lines(text)
    if out["outcome"] == "succeeded" and not out["products"]:
        out["problems"].append("succeeded 至少要一行 產物：")
    for p in out["products"]:
        if p.casefold() not in files:
            out["problems"].append("產物沒有對應的「檔案：」行：%s" % p)
    return out


def check_closure(text, executor_spec=None, record=None, record_path=None):
    """Full P8 judgement: parse_closure plus rule 5 (Claude/Codex executors must point at a matching worker_done).
    record_path: where this task's worker_done.json really is; the 結案紀錄 line must name exactly that file."""
    out = parse_closure(text)
    engine_loop = str(executor_spec or "").startswith("engine-loop:")
    if out["found"] and not engine_loop:
        if not out["record"]:
            out["problems"].append("缺 結案紀錄：行（Claude／Codex 執行體要用 worker-done 結案）")
        elif record is None:
            out["problems"].append("結案紀錄指的 worker_done.json 讀不到")
        elif record_path is not None and out["record"].casefold() != str(record_path).casefold():
            out["problems"].append("結案紀錄：行指的不是本任務的 worker_done.json（%s）" % out["record"])
    if out["found"] and isinstance(record, dict):
        if record.get("outcome") != out["outcome"]:
            out["problems"].append("worker_done 的 outcome 與 結果：行不一致")
        if (record.get("summary") or {}) != out["summary"]:
            out["problems"].append("worker_done 的三句摘要與結果檔不一致")
        want = sorted(str(a.get("path", "")).casefold() for a in record.get("artifacts") or [])
        if want != sorted(p.casefold() for p in out["products"]):
            out["problems"].append("worker_done 的產物與 產物：行不一致")
        files = artifact_lines(text)
        evidence = [record["evidence"]] if record.get("evidence") else []
        for art in list(record.get("artifacts") or []) + evidence:
            key = str(art.get("path", "")).casefold()
            numbers = (art.get("bytes"), str(art.get("sha256", "")).lower())
            if key in files and files[key] != numbers:
                out["problems"].append("「檔案：」行的 bytes／SHA-256 與 worker_done 紀錄不符：%s" % art.get("path"))
            if key in out["product_meta"] and out["product_meta"][key] != numbers:
                out["problems"].append("「產物：」行的 bytes／SHA-256 與 worker_done 紀錄不符：%s" % art.get("path"))
        if evidence and str(evidence[0]["path"]).casefold() not in files:
            out["problems"].append("協定紀錄沒有對應的「檔案：」行")
    out["ok"] = out["found"] and not out["problems"]
    return out


def closure_for(f, task_id, ref=None, result_text=None):
    """What the dispatcher knows about how the task closed: worker_done.json first, else the result-file block.
    Read-only (used by the json read verbs)."""
    record = read_json(f.TASKS / task_id / "worker_done.json", None)
    if isinstance(record, dict) and record.get("task_id") == task_id:
        view = dict(source="worker_done", outcome=record.get("outcome"), summary=record.get("summary") or {},
                    artifacts=record.get("artifacts") or [], report=record.get("report"), at=record.get("at"))
    else:
        record = None
        parsed = parse_closure(result_text) if result_text else None
        if parsed and parsed["found"] and parsed["outcome"]:
            view = dict(source="result_file", outcome=parsed["outcome"], summary=parsed["summary"],
                        artifacts=[dict(path=p) for p in parsed["products"]], report=parsed["report"], at=None)
        else:
            view = dict(source=None, outcome=None, summary={}, artifacts=[], report=None, at=None)
    if result_text:
        checked = check_closure(result_text, (ref or {}).get("executor_spec"), record,
                                f.TASKS / task_id / "worker_done.json")
        view["contract_ok"], view["problems"] = checked["ok"], checked["problems"]
    else:
        view["contract_ok"], view["problems"] = False, ["結果檔還沒有內容"]
    return view


def artifact_record(value):
    if not isinstance(value, str) or not value:
        raise Reject("BAD_ARG", "產物要是路徑字串")
    path = Path(value)
    if not path.is_absolute():
        raise Reject("BAD_ARG", "產物要用絕對路徑：%s" % value)
    try:
        raw = statestore.no_links(path).read_bytes()
    except (OSError, statestore.StateError):
        raise Reject("ARTIFACT_MISSING", "產物讀不到：%s" % value) from None
    return dict(path=str(path), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def closure_block(record, record_path, existing_text):
    """The block appended to the result file; 檔案： lines already present are verified, missing ones added
    (a repeated 檔案： line would make artifact_manifest refuse the whole result as ARTIFACT_PATH). The protocol
    evidence snapshot gets its own 檔案： line so the 8791 QC framework actually reads it (it reads 檔案： paths)."""
    have = artifact_lines(existing_text)
    lines = ["", CLOSURE_HEADER, "結果：" + record["outcome"]]
    for key, prefix in CLOSURE_KEYS:
        lines.append(prefix + " ".join(record["summary"][key].split()))
    for art in record["artifacts"]:  # size and hash on the line itself (QC asked for it, real run B 10-19)
        lines.append("產物：%s｜%d｜%s" % (art["path"], art["bytes"], art["sha256"]))
    lines.append("報告：" + (record.get("report") or "無"))
    lines.append("結案紀錄：" + str(record_path))
    evidence = record.get("evidence")
    if evidence:
        lines.append("協定紀錄：" + evidence["path"])
        lines.append("結案收據：" + str(receipt_path(record)))  # written right after the result (no 檔案： line: no hash cycle)
    for art in record["artifacts"] + ([evidence] if evidence else []):
        seen = have.get(art["path"].casefold())
        if seen is None:
            lines.append("檔案：%s｜%d｜%s" % (art["path"], art["bytes"], art["sha256"]))
        elif seen != (art["bytes"], art["sha256"]):
            raise Reject("ARTIFACT_MISMATCH", "結果檔「檔案：」行與實檔不符（%s）：先改正那一行再結案" % art["path"])
    return "\n".join(lines) + "\n"


def receipt_path(record):
    return Path(record["evidence"]["path"]).with_name(
        "_protocol_receipt_%s_r%d.json" % (record["task_id"], record.get("revision", 1)))


def write_receipt(f, record, record_path, result_sha):
    """What worker-done hands back (ok, read-back SHA-256 of the result), next to the evidence in the work dir."""
    if not record.get("evidence"):
        return None
    out = receipt_path(record)
    write_json(out, dict(ok=True, task_id=record["task_id"], revision=record.get("revision", 1),
                         outcome=record["outcome"], result_path=record["result_path"],
                         result_sha256_readback=result_sha, result_bytes=Path(record["result_path"]).stat().st_size,
                         worker_done_path=str(record_path), evidence=record["evidence"], at=stamp(f)))
    return str(out)


def write_result(result_path, record, record_path, body=None):
    """body given: result = body + block in one atomic write (8791 may end the job once the result file stays the same
    size for about 2 seconds, so the closure must land together with the body). No body: append the block."""
    path = statestore.no_links(Path(result_path))
    if body is None:
        try:
            existing = path.read_bytes().decode("utf-8-sig")
        except FileNotFoundError:
            existing = ""
        evidence = record.get("evidence")
        marker = ("協定紀錄：" + evidence["path"]) if evidence else ("結案紀錄：" + str(record_path))
        if marker in existing:  # replay of this very report (each revision has its own evidence file)
            checked = check_closure(existing, "claude", record, record_path)
            if evidence:
                try:
                    if artifact_record(evidence["path"]) != evidence:
                        checked["problems"].append("協定紀錄檔已被改過")
                except Reject:
                    checked["problems"].append("協定紀錄檔不見了")
            core = (record.get("evidence_body") or {}).get("core_sha256")
            cut = existing.rfind("\n" + CLOSURE_HEADER)
            head = existing[:cut].rstrip("\n") if cut >= 0 else ""
            if not core:
                checked["problems"].append("結案紀錄沒有正文雜湊，無法確認結果檔正文")
            elif hashlib.sha256(head.encode("utf-8")).hexdigest() != core:
                checked["problems"].append("結果檔的正文跟結案時不一樣")
            checked["ok"] = checked["ok"] and not checked["problems"]
            if not checked["ok"] or marker not in existing.split(CLOSURE_HEADER)[-1]:
                raise Reject("OPERATION_UNKNOWN", "結果檔裡的結案區塊不完整或不是這次的（%s）：請帶同一份 --body 重送"
                             % "；".join(checked["problems"][:3] or ["最後一個結案區塊不是這一版"]), task_id=record["task_id"])
            return hashlib.sha256(path.read_bytes()).hexdigest()
    else:
        existing = body
    problems = []
    core = (record.get("evidence_body") or {}).get("core_sha256")
    if record.get("evidence"):
        if not core:
            problems.append("結案紀錄沒有正文雜湊，無法確認結果檔正文")
        elif hashlib.sha256(existing.rstrip("\n").encode("utf-8")).hexdigest() != core:
            problems.append("結果檔的正文跟結案時不一樣")
        try:
            if artifact_record(record["evidence"]["path"]) != record["evidence"]:
                problems.append("協定紀錄檔已被改過")
        except Reject:
            problems.append("協定紀錄檔不見了")
    if problems:
        raise Reject("OPERATION_UNKNOWN", "不能照原樣寫結案區塊（%s）：請帶同一份 --body 重送或改發新一版"
                     % "；".join(problems), task_id=record["task_id"])
    block = closure_block(record, record_path, existing)
    text = existing.rstrip("\n") + "\n" + block if existing.strip() else block.lstrip("\n")
    raw = text.encode("utf-8")
    atomic_or_unknown(path, raw)
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------- verbs: worker-done, ask, reply, instruct
def worker_done(f, task_id, outcome, changed, found, left, artifacts=(), report=None, result=None, body=None,
                retry_request=None, audit=None):
    d = task_dir(f, task_id)
    if outcome not in OUTCOMES:
        raise Reject("BAD_ARG", "--outcome 只准 succeeded 或 failed")
    summary = dict(changed=forge_json.check_text("summary-changed", changed, SUMMARY_MAX, multiline=True),
                   found=forge_json.check_text("summary-found", found, SUMMARY_MAX, multiline=True),
                   left=forge_json.check_text("summary-left", left, SUMMARY_MAX, multiline=True))
    summary = {k: " ".join(v.split()) for k, v in summary.items()}  # one line each in the result block
    artifacts = list(artifacts or [])
    if len(artifacts) > ARTIFACTS_MAX:
        raise Reject("BAD_ARG", "產物最多 %d 個" % ARTIFACTS_MAX)
    args = dict(task_id=task_id, outcome=outcome, summary=summary, artifacts=artifacts, report=report, result=result,
                body=body)
    if retry_request:
        old = read_json(d / "worker_done.json", None)
        progress = job_progress_or_empty(task_ref(d).get("job_id"))
        if (isinstance(old, dict) and old.get("retry_request") == retry_request
                and progress.get("qc_status") == "FAIL 重做中" and progress.get("qc_round") != old.get("qc_round")):
            raise Reject("REDO_NEEDS_NEW_REQUEST", "品管退件重做中：這一輪的結案要用新的 --retry-request（例如 %s-r%d）"
                         % (retry_request, int(old.get("revision") or 1) + 1), task_id=d.name,
                         retry_request="%s-r%d" % (retry_request, int(old.get("revision") or 1) + 1))

    def run():
        body_text = None
        if body is not None:  # read only when the report really runs: a replay never needs the draft any more
            try:
                body_text = statestore.no_links(Path(body)).read_bytes().decode("utf-8-sig")
            except (OSError, UnicodeError, statestore.StateError):
                raise Reject("BAD_ARG", "--body 讀不到或不是 UTF-8：%s" % body) from None
        return _worker_done(f, d, outcome, summary, artifacts, report, result, body_text, retry_request, audit)
    return idempotent(f, retry_request, "worker-done", args, run)


def job_progress_or_empty(job_id):
    if not job_id:
        return {}
    try:
        return fusion_client.job_progress(job_id)
    except fusion_client.FusionError:
        return {}


PRODUCT_COPY_MAX = 20000


def product_copy(path, work_dir):
    """One product as QC can see it: inside the work dir it is read directly (no copy); outside, a small UTF-8 file
    is copied as text with its size and SHA-256; anything else is only described."""
    p = Path(path)
    try:
        raw = statestore.no_links(p).read_bytes()
    except (OSError, statestore.StateError):
        return dict(path=str(p), readable=False)
    inside = Path(os.path.normcase(os.path.abspath(p))).is_relative_to(Path(os.path.normcase(os.path.abspath(work_dir))))
    out = dict(path=str(p), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(), inside_work_dir=inside)
    if not out["inside_work_dir"] and len(raw) <= PRODUCT_COPY_MAX:
        try:
            out["text"] = raw.decode("utf-8")
            out["bom"] = raw.startswith(b"\xef\xbb\xbf")
            out["crlf"] = b"\r\n" in raw
        except UnicodeError:
            out["text"] = None
    return out


def evidence_snapshot(f, d, record, body_text):
    """Immutable copy of what the protocol recorded for this task, written into the bot work dir (outside it the QC
    framework cannot read): the worker_done record, questions and answers, instructions, this task's timeline."""
    uploads = f.BOTS / record["bot_id"] / "uploads"
    folder = statestore.no_links(uploads if uploads.is_dir() else d)
    ref = task_ref(d)
    events = read_timeline(f, run_id=ref.get("run_id"), task_id=d.name, limit=None, only_task=d.name)
    baseline = d / "protected_before.json"
    snap = dict(v=1, note="forge.py worker-done 寫的協定紀錄快照；結果檔＝--body 草稿＋結案區塊（worker-done 一次寫入並讀回）",
                task_id=d.name, revision=record.get("revision", 1), worker_done=record,
                # computed here by forge.py from the real file (QC asked for proof of the baseline numbers)
                protected_before=artifact_record(str(baseline)) if baseline.is_file() else None,
                protocol=protocol_state(d), timeline=events,
                # LLM_Router qc.py only reads files under the work dir, Records\Jobs and Records\Reports; products in
                # the BotForge deliverables folder are invisible to it. Small UTF-8 products are copied
                # here verbatim (with their hash) so QC can at least read what was delivered.
                product_copies=[product_copy(a["path"], folder) for a in record.get("artifacts") or []],
                body=dict(bytes=len(body_text.encode("utf-8")),
                          sha256=hashlib.sha256(body_text.encode("utf-8")).hexdigest()) if body_text is not None else None)
    name = "_protocol_evidence_%s_r%d.json" % (d.name, record.get("revision", 1))
    out = folder / name
    write_json(out, snap)
    return artifact_record(str(out))


def _worker_done(f, d, outcome, summary, artifacts, report, result, body_text, retry_request, audit):
    ref = task_ref(d)
    path = statestore.no_links(d / "worker_done.json")
    pending_path = statestore.no_links(d / "worker_done_pending.json")
    progress = job_progress_or_empty(ref.get("job_id"))
    revision, previous = 1, []
    with statestore.FileLock(d / ".protocol.lock"):
        old = read_json(path, None)
        pending = read_json(pending_path, None)
        if (retry_request and isinstance(pending, dict) and pending.get("retry_request") == retry_request
                and (not isinstance(old, dict) or pending.get("revision", 1) >= old.get("revision", 1))):
            return _worker_done_finish(f, d, pending, path, pending_path, body_text, audit)
        if isinstance(old, dict):
            redo = progress.get("qc_status") == "FAIL 重做中" and progress.get("qc_round") != old.get("qc_round")
            if retry_request and old.get("retry_request") == retry_request and old.get("result_path"):
                # crashed between the record and the result: write body + block again (never the block alone when a
                # body was given), the body must be the one the record was made from
                want_body = ((old.get("evidence_body") or {}).get("sha256"))
                if body_text is not None and want_body and hashlib.sha256(body_text.encode("utf-8")).hexdigest() != want_body:
                    raise Reject("OPERATION_UNKNOWN", "上次結案的正文草稿已被改過，無法照原樣補寫結果檔", task_id=d.name)
                sha = write_result(old["result_path"], old, path, body_text)
                write_receipt(f, old, path, sha)
                return dict(ok=True, task_id=d.name, outcome=old["outcome"], worker_done_path=str(path),
                            result_path=old["result_path"], result_written=True, result_sha256=sha,
                            artifacts=old.get("artifacts") or [], revision=old.get("revision", 1),
                            evidence=old.get("evidence"))
            if not redo:
                raise Reject("WORKER_DONE_ALREADY_SENT", "任務 %s 已在 %s 結案（outcome=%s），worker-done 只能發一次"
                             "（品管退件重做時每一輪可再發一次）" % (d.name, old.get("at"), old.get("outcome")),
                             task_id=d.name, outcome=old.get("outcome"))
            # 8791 QC sent the job back (FAIL 重做中): one revision per QC round, the earlier reports are kept
            revision = int(old.get("revision") or 1) + 1
            previous = list(old.get("previous") or []) + [{k: v for k, v in old.items() if k != "previous"}]
        arts = [artifact_record(a) for a in artifacts]
        if outcome == "succeeded" and not arts:
            raise Reject("ARTIFACTS_REQUIRED", "outcome=succeeded 至少要一項 --artifacts（實際產物的絕對路徑）",
                         task_id=d.name)
        if report not in (None, "", "無"):
            if not Path(report).is_absolute() or not statestore.no_links(Path(report)).is_file():
                raise Reject("REPORT_MISSING", "--report 要是存在的絕對路徑檔案（沒有報告就不要帶）：%s" % report)
        else:
            report = None
        result_path = result or ref.get("result_path")
        if result_path and not Path(result_path).is_absolute():
            raise Reject("BAD_ARG", "--result 要是絕對路徑")
        if body_text is not None and not result_path:
            raise Reject("BAD_ARG", "帶 --body 時要知道結果檔：這個任務沒有 8791 結果檔路徑，請加 --result")
        record = dict(v=1, task_id=d.name, bot_id=ref.get("bot_id") or forge_json.task_bot(d.name),
                      run_id=ref.get("run_id"), step_id=ref.get("step_id"),
                      attempt_id=ref.get("attempt_id") or d.name, job_id=ref.get("job_id"), outcome=outcome,
                      summary=summary, artifacts=arts, report=report, result_path=result_path,
                      retry_request=retry_request, at=stamp(f), revision=revision,
                      qc_round=progress.get("qc_round"), previous=previous)
        if result_path:  # verify the block can be built (檔案： lines agree) before anything is written
            closure_block(record, path, body_text if body_text is not None else _read_or_empty(result_path))
            record["evidence"] = evidence_snapshot(f, d, record, body_text)
            body_now = body_text if body_text is not None else _read_or_empty(result_path)
            record["evidence_body"] = dict(bytes=len(body_now.encode("utf-8")),
                                           sha256=hashlib.sha256(body_now.encode("utf-8")).hexdigest(),
                                           core_sha256=hashlib.sha256(body_now.rstrip("\n").encode("utf-8")).hexdigest(),
                                           from_body=body_text is not None)
        # 預先算完 closure，驗證失敗時不先記成功稽核；結果仍由既有 write_result 原子寫入。
        if result_path:
            closure_block(record, path, body_now)
        write_json(pending_path, record)
        return _worker_done_finish(f, d, record, path, pending_path, body_text, audit)


def _worker_done_finish(f, d, record, path, pending_path, body_text, audit):
    """持任務協定鎖：耐久 journal 可補寫；稽核、事件必須先於可讓 8791 收工的結果檔。"""
    want_body = (record.get("evidence_body") or {}).get("sha256")
    if body_text is not None and want_body and hashlib.sha256(body_text.encode("utf-8")).hexdigest() != want_body:
        raise Reject("OPERATION_UNKNOWN", "上次結案的正文草稿已被改過，無法照原樣補寫結果檔", task_id=d.name)
    revision = record.get("revision", 1)
    retry = record.get("retry_request")
    if not record.get("logged"):
        # 收到 kill 的位置也可能在 log_ceo 已落盤、journal 尚未寫回之間。
        logs = _worker_done_logs(f)
        if not any(r.get("action") == "worker-done" and r.get("task_id") == d.name and
                   r.get("revision") == revision and r.get("retry_request") == retry for r in logs):
            f.log_ceo("worker-done", task_id=d.name, outcome=record["outcome"], run_id=record["run_id"],
                      step_id=record["step_id"], revision=revision, retry_request=retry,
                      **(audit or dict(source="protocol")))
        record["logged"] = True
        write_json(pending_path, record)
    if not record.get("evented"):
        events = read_timeline(f, run_id=record.get("run_id"), task_id=d.name, limit=None, only_task=d.name)
        exists = any(e.get("type") == "worker_done" and e.get("retry_request") == retry and
                     (e.get("data") or {}).get("revision", 1) == revision for e in events)
        if not exists:
            summary = record["summary"]
            event = task_event(f, d, "worker_done", who=actor("bot", record["bot_id"]),
                       title="%s 結案：%s%s" % (record["bot_id"], record["outcome"],
                              "（第 %d 版）" % revision if revision > 1 else ""),
                       text="改了什麼：%s\n發現什麼：%s\n還剩什麼：%s" % (summary["changed"], summary["found"], summary["left"]),
                       data=dict(outcome=record["outcome"], summary=summary, artifacts=record["artifacts"],
                                 report=record.get("report"), result_path=record.get("result_path"),
                                 revision=revision, evidence=(record.get("evidence") or {}).get("path")),
                       retry_request=retry)
            if event is None:
                raise Reject("OPERATION_UNKNOWN", "worker_done 事件尚未寫入，不提前發出結果檔", task_id=d.name)
        record["evented"] = True
        write_json(pending_path, record)
    result_path = record.get("result_path")
    result_sha = write_result(result_path, record, path, body_text) if result_path else None
    write_json(path, record)
    if result_path:
        write_receipt(f, record, path, result_sha)
    return dict(ok=True, task_id=d.name, outcome=record["outcome"], worker_done_path=str(path), result_path=result_path,
                result_written=bool(result_path), result_sha256=result_sha, artifacts=record["artifacts"], revision=revision,
                evidence=record.get("evidence"))


def _worker_done_logs(f):
    """只讀最後 5 MB；截斷的首行與毀損稽核行不參與判重。"""
    try:
        with Path(f.CEO_LOG).open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - 5 * 1024 * 1024)
            handle.seek(start)
            raw = handle.read(5 * 1024 * 1024)
    except FileNotFoundError:
        return []
    if start:
        # 檔尾視窗可能從 UTF-8 字元或 JSON 中間開始，只保留完整行。
        _, _, raw = raw.partition(b"\n")
    records = []
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def checkpoint(f, task_id, label):
    """A bot ran status at a checkpoint: leave a trace (timeline event) so the check itself is evidence."""
    d = task_dir(f, task_id)
    label = forge_json.check_text("checkpoint", label, 60)
    ref = task_ref(d)
    task_event(f, d, "checkpoint", who=actor("bot", ref.get("bot_id") or forge_json.task_bot(d.name)),
               title="檢查點：%s" % label, text="", data=dict(label=label))


def _read_or_empty(path):
    try:
        return statestore.no_links(Path(path)).read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeError, statestore.StateError):
        return ""


def ask(f, task_id, question=None, options=(), wait=ASK_WAIT_DEFAULT, resume=None, retry_request=None, audit=None,
        sleep=time.sleep, clock=time.monotonic):
    d = task_dir(f, task_id)
    if not isinstance(wait, int) or isinstance(wait, bool) or not 0 <= wait <= ASK_WAIT_MAX:
        raise Reject("BAD_ARG", "--wait 要是 0–%d 的整數秒" % ASK_WAIT_MAX)
    if resume is not None and not QID_RE.fullmatch(str(resume)):
        raise Reject("BAD_ARG", "--resume 要是問題編號（q1、q2…）")
    if resume is None:
        question = forge_json.check_text("question", question, QUESTION_MAX, multiline=True)
    options = check_options(options)
    args = dict(task_id=task_id, question=question, options=options, resume=resume)
    return idempotent(f, retry_request, "ask", args, lambda: _ask(
        f, d, question, options, wait, resume, retry_request, audit, sleep, clock),
        done=lambda r: r.get("status") == "answered")


def _ask(f, d, question, options, wait, resume, retry_request, audit, sleep, clock):
    ref = task_ref(d)
    created = False
    with statestore.FileLock(d / ".protocol.lock"):
        state = protocol_state(d)
        found = None
        for q in state["questions"]:
            if (resume and q["question_id"] == resume) or (retry_request and q.get("retry_request") == retry_request):
                found = q
        if resume and found is None:
            raise Reject("NOT_FOUND", "查無問題 %s" % resume, task_id=d.name)
        if found is None:
            found = dict(question_id="q%d" % (len(state["questions"]) + 1), question=question, options=options,
                         free_text=True, asked_by=ref.get("bot_id") or forge_json.task_bot(d.name),
                         asked_at=stamp(f), status="pending", resolution=None, retry_request=retry_request)
            state["questions"].append(found)
            write_json(d / "protocol.json", state)
            created = True
    qid = found["question_id"]
    if created:
        f.log_ceo("ask", task_id=d.name, question_id=qid, **(audit or dict(source="protocol")))
        task_event(f, d, "question", who=actor("bot", found["asked_by"]), to=actor("boss", None),
                   title="%s 提問 %s" % (found["asked_by"], qid), text=found["question"],
                   data=dict(question_id=qid, options=found["options"]), retry_request=retry_request)
    deadline = clock() + wait
    while True:
        q = next(x for x in protocol_state(d)["questions"] if x["question_id"] == qid)
        if q["status"] == "answered":
            res = q.get("resolution") or {}
            return dict(ok=True, task_id=d.name, question_id=qid, status="answered", answer=res.get("answer"),
                        by=res.get("by"), at=res.get("at"))
        if wait == 0:
            return dict(ok=True, task_id=d.name, question_id=qid, status="pending", answer=None)
        if clock() >= deadline:
            raise Reject("ASK_TIMEOUT", "問題 %s 等了 %d 秒還沒人回（問題留著等，不會自動決定）" % (qid, wait),
                         task_id=d.name, question_id=qid)
        sleep(ASK_POLL_SECONDS)


def _reply_checked(f, task_id, question_id, answer, by=None, retry_request=None, audit=None):
    """json reply: the ledger runs in call_verb; here only validation plus the request-aware effect."""
    d = task_dir(f, task_id)
    if not isinstance(question_id, str) or not QID_RE.fullmatch(question_id):
        raise Reject("BAD_ARG", "question_id 要是問題編號（q1、q2…）")
    answer = forge_json.check_text("answer", answer, ANSWER_MAX, multiline=True)
    return _reply(f, d, question_id, answer, check_by(by), check_retry(retry_request), audit)


def _instruct_checked(f, task_id, text, by=None, retry_request=None, audit=None):
    d = task_dir(f, task_id)
    text = forge_json.check_text("text", text, INSTRUCT_MAX, multiline=True)
    return _instruct(f, d, text, check_by(by), check_retry(retry_request), audit)


def reply(f, task_id, question_id, answer, by=None, retry_request=None, audit=None):
    d = task_dir(f, task_id)
    if not isinstance(question_id, str) or not QID_RE.fullmatch(question_id):
        raise Reject("BAD_ARG", "--question 要是問題編號（q1、q2…）")
    answer = forge_json.check_text("answer", answer, ANSWER_MAX, multiline=True)
    by = check_by(by)
    args = dict(task_id=task_id, question_id=question_id, answer=answer, by=by)
    return idempotent(f, retry_request, "reply", args,
                      lambda: _reply(f, d, question_id, answer, by, retry_request, audit))


def _reply(f, d, qid, answer, by, retry_request, audit):
    with statestore.FileLock(d / ".protocol.lock"):
        state = protocol_state(d)
        q = next((x for x in state["questions"] if x["question_id"] == qid), None)
        if q is None:
            raise Reject("NOT_FOUND", "查無問題 %s" % qid, task_id=d.name)
        if q["status"] == "answered":
            res = q.get("resolution") or {}
            if retry_request and res.get("retry_request") == retry_request:  # our own earlier answer (interrupted)
                f.log_ceo("reply", task_id=d.name, question_id=qid, by_whom=res.get("by"), recovered=True,
                          **(audit or dict(source="protocol")))
                return dict(ok=True, task_id=d.name, question_id=qid, status="answered", by=res.get("by"))
            raise Reject("ALREADY_ANSWERED", "問題 %s 已經由 %s 答過" % (qid, res.get("by")),
                         task_id=d.name, question_id=qid)
        q.update(status="answered", resolution=dict(answer=answer, by=by, at=stamp(f), retry_request=retry_request))
        write_json(d / "protocol.json", state)
    f.log_ceo("reply", task_id=d.name, question_id=qid, by_whom=by, **(audit or dict(source="protocol")))
    task_event(f, d, "reply", who=actor("boss" if by == "boss" else "ceo", by), to=actor("bot", q["asked_by"]),
               title="%s 回覆 %s" % (by, qid), text=answer, data=dict(question_id=qid, question=q["question"]),
               retry_request=retry_request)
    return dict(ok=True, task_id=d.name, question_id=qid, status="answered", by=by)


def instruct(f, task_id, text, by=None, retry_request=None, audit=None):
    d = task_dir(f, task_id)
    text = forge_json.check_text("text", text, INSTRUCT_MAX, multiline=True)
    by = check_by(by)
    args = dict(task_id=task_id, text=text, by=by)
    return idempotent(f, retry_request, "instruct", args, lambda: _instruct(f, d, text, by, retry_request, audit))


def _instruct(f, d, text, by, retry_request, audit):
    ref = task_ref(d)
    with statestore.FileLock(d / ".protocol.lock"):
        state = protocol_state(d)
        mine = [i for i in state["instructions"] if retry_request and i.get("retry_request") == retry_request]
        if mine:  # interrupted before the receipt: the instruction is already there, never add it twice
            f.log_ceo("instruct", task_id=d.name, instruction_id=mine[0]["instruction_id"], recovered=True,
                      **(audit or dict(source="protocol")))
            return dict(ok=True, task_id=d.name, instruction_id=mine[0]["instruction_id"], seq=mine[0]["seq"])
        seq = len(state["instructions"]) + 1
        item = dict(seq=seq, instruction_id="i%d" % seq, text=text, by=by, at=stamp(f), retry_request=retry_request)
        state["instructions"].append(item)
        write_json(d / "protocol.json", state)
    f.log_ceo("instruct", task_id=d.name, instruction_id=item["instruction_id"], by_whom=by,
              **(audit or dict(source="protocol")))
    task_event(f, d, "instruct", who=actor("boss" if by == "boss" else "ceo", by),
               to=actor("bot", ref.get("bot_id") or forge_json.task_bot(d.name)),
               title="%s 補充指示 %s" % (by, item["instruction_id"]), text=text,
               data=dict(instruction_id=item["instruction_id"]), retry_request=retry_request)
    return dict(ok=True, task_id=d.name, instruction_id=item["instruction_id"], seq=seq)


# ---------------------------------------------------------------- read: one task's protocol view
def protocol_status_of(row_state, closure, pending):
    """Protocol status of one task/attempt (DECISIONS P3), from the judged state, its closure and open questions."""
    if row_state == "failed" or (closure.get("source") and closure.get("outcome") == "failed"):
        return "failed"
    if row_state == "qc_pass":
        return "completed"
    if pending:
        return "waiting"
    return "dispatched"  # accepted / executed / unknown: the attempt is out, its end not proven yet


def task_status(f, task_id, since=0):
    """Read-only view a bot checks at each checkpoint: new instructions, answered questions, its own closure."""
    d = task_dir(f, task_id)
    row, detail, ref = forge_json.judge(f, task_id)
    ref = ref or {}
    state = protocol_state(d)
    closure = detail.get("closure") or closure_for(f, task_id, ref, detail.get("result_text"))
    pending = [q for q in state["questions"] if q.get("status") == "pending"]
    instructions = [i for i in state["instructions"] if int(i.get("seq") or 0) > since]
    return dict(ok=True, task=dict(
        task_id=task_id, bot_id=row["bot_id"], job_id=row["job_id"], state=row["state"],
        status=protocol_status_of(row["state"], closure, pending),
        qc_status=row.get("qc_status"), run_id=ref.get("run_id"), step_id=ref.get("step_id"),
        attempt_id=ref.get("attempt_id") or task_id, retry_of=ref.get("retry_of"),
        questions=state["questions"], pending_questions=[q["question_id"] for q in pending],
        instructions=instructions, instructions_total=len(state["instructions"]),
        worker_done=read_json(d / "worker_done.json", None), closure=closure,
        timeline=str(timeline_file(f, run_id=ref.get("run_id"), task_id=task_id))))
