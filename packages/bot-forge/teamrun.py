# -*- coding: utf-8 -*-
"""teamrun.py - WU8a: 主 CEO bot 與「照單自動派出」引擎（後端）。

一個 run（runs/<run_id>/run.json）＝一次「主 CEO 任務」或「團隊任務」的整個流程：
  團隊 run：PM 排單(plan) -> 解析驗證分工單 -> 依相依順序派隊員(item) -> PM 整合(integrate) -> done
  主 CEO run：chief 排單(plan) -> 每個 assignment 展開成子團隊 run(team) 或 bot item -> chief 整合 -> done

推進器 tick() 由排程每分鐘呼叫：每個 run 每輪最多推進一步、整輪最多派 1 張新任務；
派單前先看單工閘（Records/Jobs 有進行中的工單就不派）；整棵 run 樹（根加所有子孫）合計派出上限 15 張。
所有派單都走 forge.cmd_assign（含 attach 規則與 protected 基線），稽核記 source: run。
本檔不連網、不讀 8791 令牌；只讀 Jobs 進度檔（與 forge_json.judge 同一條路）。

WO1（2026-10-19，DECISIONS「WO1 協定」）：每步 attempts[]（一步多次嘗試、重派記 retry_of）、gate 步驟（決策閘，
gate_create／gate_resolve）、事件流 runs/<根 run>/timeline.jsonl（protocol.append_event）、協定狀態檢視 protocol_view。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import forge_json
import fusion_client
import protocol
import statestore
import settings
import roundtable
import rt_runtime
from run_text import TEXT as CANCEL_TEXT
from roundtable import TOP_MODELS

MAX_TASKS = 15  # 整棵 run 樹（根 run 加所有子孫 run）合計派出的任務上限
MAX_ITEMS = 8
MAX_ASSIGNMENTS = 4
PLAN_JSON_MAX = 8000
TASK_MAX = 8000
REQUEST_MAX = 8000
ATTACH_MAX = 5
RUN_ID_RE = re.compile(r"^run_\d{8}_\d{6}_[0-9a-f]{6}$")
STEP_ID_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
RESERVED_IDS = ("plan", "plan2", "integrate")
ADD_ID_RE = re.compile(r"^add\d+$")
GATE_ID_RE = re.compile(r"^g\d{1,4}$")  # WO1 decision gates
MAX_PLAN_GATES = 3
# Fences count only at the start of a line, so a ``` inside a JSON string (never a raw newline) cannot end a block.
JSON_BLOCK = re.compile(r"^```json[ \t]*\r?\n(.*?)^```[ \t]*\r?$", re.S | re.M)
TERMINAL_STATUS = ("done", "failed", "cancelled")
DONE_STEP = ("qc_pass", "skipped")


# ---------------------------------------------------------------- paths and storage
def runs_dir(f):
    return f.BOTS.parent / "runs"


def check_run_id(value):
    if not isinstance(value, str) or not RUN_ID_RE.fullmatch(value):
        raise forge_json.Reject("BAD_ID", "run 編號不合格式")
    return value


def run_file(f, run_id):
    return statestore.no_links(runs_dir(f) / check_run_id(run_id) / "run.json")


class RunUnreadable(forge_json.Reject):
    """The run folder exists but cannot be trusted: link or reparse point, corrupt or foreign run.json."""

    def __init__(self, run_id, path, why):
        super().__init__("NOT_FOUND", "run %s 讀不了（%s）：%s" % (run_id, why, path))


def load_run(f, run_id):
    check_run_id(run_id)
    path = runs_dir(f) / run_id / "run.json"
    try:
        path = run_file(f, run_id)
    except statestore.StateError as exc:
        raise RunUnreadable(run_id, path, "連結或重解析點被拒絕：" + str(exc)[:120]) from None
    if not path.is_file():
        raise forge_json.Reject("NOT_FOUND", "查無 run " + run_id)
    try:
        value = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (ValueError, OSError) as exc:
        raise RunUnreadable(run_id, path, "run.json 損壞：" + type(exc).__name__) from None
    if not isinstance(value, dict) or value.get("run_id") != run_id:
        raise RunUnreadable(run_id, path, "run.json 內容不符")
    return value


def save_run(f, run):
    run["updated_at"] = f.now().isoformat(timespec="seconds")
    data = (json.dumps(run, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    statestore.atomic_write(run_file(f, run["run_id"]), data)


def run_ids(f):
    root = runs_dir(f)
    try:
        return sorted(p.name for p in root.iterdir() if RUN_ID_RE.fullmatch(p.name) and p.is_dir())
    except OSError:
        return []


def broken_run(run_id, reason):
    """In-memory stand-in for a run folder that cannot be loaded: status error, reason with the path.
    Never written to disk (the evidence stays as found, and a link must not be written through)."""
    return dict(run_id=run_id, kind="?", team=None, request="", require=[], attach=[], inputs=[], parent=None,
                order=0, status="error", pause_reason=reason, pause_kind="error", max_tasks=MAX_TASKS,
                dispatched=0, created_at="", items=None, integrate_note="", plan_attempts=0, pending_adds=[],
                add_counter=0, final_result=None, steps=[], broken=True)


def load_all(f):
    """Every run, oldest first (nanosecond order stamp, then id). One bad folder never stops the rest:
    it comes back as a status-error stand-in (see broken_run) with the reason and path."""
    runs = []
    for rid in run_ids(f):
        try:
            runs.append(load_run(f, rid))
        except RunUnreadable as exc:
            runs.append(broken_run(rid, exc.message))
        except forge_json.Reject:
            continue  # no run.json yet: not a run
        except Exception as exc:  # StateError, OSError, anything a single folder can throw
            runs.append(broken_run(rid, "run %s 載入失敗（%s）：%s" % (rid, type(exc).__name__, runs_dir(f) / rid)))
    return sorted(runs, key=lambda r: (r.get("order", 0), r["run_id"]))


def run_lock(f, timeout=30):
    return statestore.FileLock(runs_dir(f) / ".lock", timeout=timeout)


def audit_run(f, action, run, **kw):
    f.log_ceo(action, run_id=run["run_id"], **dict(dict(source="run"), **kw))


def clip(text, limit):
    text = text if isinstance(text, str) else ""
    return text if len(text) <= limit else text[:limit] + "…（已截斷）"


# ---------------------------------------------------------------- team and bot lookups
def teams_config(f):
    cfg = forge_json.load_teams(f)
    if cfg is None:
        raise forge_json.Reject("NOT_FOUND", "teams.json 不存在或格式不合")
    return cfg


def team_of(cfg, team_id):
    for team in cfg["teams"]:
        if team["id"] == team_id:
            return team
    raise forge_json.Reject("NOT_FOUND", "查無團隊 " + str(team_id))


def team_allowed_bots(cfg, team):
    out = []
    for bid in [team["pm"]] + team["members"] + team["optional"] + cfg["shared_qa"]:
        if bid and bid not in out:
            out.append(bid)
    return out


def bot_line(f, bid, limit=30):
    try:
        p = forge_json.load_profile(f, bid)
        return "- %s｜%s｜%s" % (bid, p.get("name") or bid, clip(" ".join(str(p.get("role", "")).split()), limit))
    except forge_json.Reject:
        return "- %s｜（查無此 bot）" % bid


def all_bot_ids(f):
    return [d.name for d in forge_json.safe_iterdir(f.BOTS)
            if f.ID_RE.fullmatch(d.name) and (d / "profile.json").is_file()]


def chief_bot(cfg):
    value = cfg.get("chief")
    return value if isinstance(value, str) and value else "chief"


# ---------------------------------------------------------------- create
def new_step(sid, kind, bot, depends_on=None, **extra):
    step = dict(id=sid, type=kind, bot=bot, status="pending", depends_on=list(depends_on or []),
                task_id=None, job_id=None, result_path=None, state=None, qc_status=None,
                error=None, retries=0, history=[], child_run=None, attempts=[])
    step.update(extra)
    return step


# ---------------------------------------------------------------- WO1: events and attempts
def event(f, run, etype, report=None, **kw):
    """One timeline event for this run (written into the tree root's timeline.jsonl); never stops the flow."""
    return protocol.safe_event(f, etype, errors=(report or {}).get("errors"), run_id=run["run_id"], **kw)


def planner(run):
    """Who speaks for the run in the conversation thread: the chief for chief runs, the PM for team runs."""
    plans = [s for s in run.get("steps") or [] if s.get("type") in ("plan", "analyze")]
    return protocol.actor("chief" if run.get("kind") == "chief" else "pm", plans[-1]["bot"] if plans else None)


def legacy_attempts(st):
    """Attempts of a step written before WO1 (no attempts[]): rebuilt from history and the current fields, read-only."""
    if st.get("type") in ("team", "gate"):
        return []
    out = []
    for i, h in enumerate(st.get("history") or [], 1):
        out.append(dict(attempt_id="%s-a%d" % (st["id"], i), n=i, task_id=h.get("task_id"), job_id=h.get("job_id"),
                        outcome="failed", closure_outcome=None, dispatched_at=None, ended_at=None,
                        retry_of=out[-1]["attempt_id"] if out else None, error=h.get("error"), legacy=True))
    if st.get("task_id") or st.get("status") in ("dispatched", "qc_pass", "failed"):
        n = len(out) + 1
        out.append(dict(attempt_id="%s-a%d" % (st["id"], n), n=n, task_id=st.get("task_id"), job_id=st.get("job_id"),
                        outcome={"qc_pass": "succeeded", "failed": "failed", "dispatched": "running"}.get(
                            st.get("status"), "unknown"),
                        closure_outcome=None, dispatched_at=st.get("dispatched_at"), ended_at=None,
                        retry_of=out[-1]["attempt_id"] if out else None, error=st.get("error"), legacy=True))
    return out


def attempts_of(st):
    if "attempts" not in st:
        st["attempts"] = legacy_attempts(st)
    return st["attempts"]


def current_attempt(st):
    """The attempt that matches the step's current task (the last one sent), or None."""
    for att in reversed(st.get("attempts") or []):
        if att.get("task_id") and att.get("task_id") == st.get("task_id"):
            return att
    return None


def create_run(f, kind, request, team=None, require=None, attach=None, parent=None, inputs=None,
               analyze=None, deliver_dir=None, mode="direct", lineup=None):
    """Write a new run.json (status running) and return it. Callers hold the run lock or are single-threaded."""
    cfg = teams_config(f)
    if mode not in ("direct", "roundtable") or (kind != "chief" and mode != "direct"):
        raise forge_json.Reject("BAD_ARG", "mode 只准 direct／roundtable；圓桌只用於主 CEO")
    if lineup is not None and (not isinstance(lineup, str) or not lineup.strip() or len(lineup) > 80):
        raise forge_json.Reject("BAD_ARG", "lineup 要是 1–80 字的陣容名")
    if mode == "roundtable":
        analyze = True
    if kind == "team":
        pm = team_of(cfg, team)["pm"]
        if not pm:
            raise forge_json.Reject("BAD_ARG", "團隊 %s 沒有 PM" % team)
    elif kind == "chief":
        pm = chief_bot(cfg)
    else:
        raise forge_json.Reject("BAD_ARG", "kind 只准 chief 或 team")
    if analyze is not None and type(analyze) is not bool:
        raise forge_json.Reject("BAD_ARG", "analyze 要是布林值")
    if kind == "team" and analyze is True:
        raise forge_json.Reject("BAD_ARG", "kind=team 不可啟用 analyze")
    analyze = kind == "chief" and analyze is not False
    explicit_dir = validate_deliver_dir(deliver_dir) if deliver_dir is not None else None
    stamp = f.now().strftime("%Y%m%d_%H%M%S")
    run_id = "run_%s_%s" % (stamp, secrets.token_hex(3))
    root = protocol.root_run_id(f, parent["run_id"]) if parent else run_id
    run = dict(run_id=run_id, kind=kind, team=team, request=request, require=list(require or []),
               attach=list(attach or []), inputs=[list(x) for x in (inputs or [])], parent=parent,
               root_run_id=root, order=time.time_ns(), status="running", pause_reason=None, pause_kind=None,
               max_tasks=settings.load(f)["rules"]["max_tasks"], dispatched=0,
               created_at=f.now().isoformat(timespec="seconds"), items=None, integrate_note="",
               plan_attempts=1, pending_adds=[], add_counter=0, final_result=None,
               mode=mode, lineup=lineup or rt_runtime.TEXT["default_lineup"],
               analyze=analyze, deliver_dir=explicit_dir or default_deliver_dir(run_id, f),
               deliver_dir_explicit=explicit_dir is not None,
               steps=[new_step("roundtable", "roundtable", None) if mode == "roundtable" else
                      new_step("analyze", "analyze", pm) if analyze else new_step("plan", "plan", pm)])
    if mode == "roundtable":
        run.update(_roundtable_dir=str(runs_dir(f) / run_id), _roundtable_teams=cfg["teams"])
    save_run(f, run)
    return run


# ---------------------------------------------------------------- plan parsing and validation
def last_json_block(text):
    blocks = JSON_BLOCK.findall(text or "")
    return blocks[-1] if blocks else None


def topo_order(entries):
    """Entries with id and depends_on; returns ids in dependency order, or None when there is a cycle."""
    deps = {e["id"]: list(e["depends_on"]) for e in entries}
    order, done = [], set()
    while len(order) < len(deps):
        ready = [i for i in deps if i not in done and all(d in done for d in deps[i])]
        if not ready:
            return None
        for i in ready:
            order.append(i)
            done.add(i)
    return order


def check_entries(entries, errors, label):
    """Common id and dependency rules; returns True when the graph is usable."""
    seen = set()
    for e in entries:
        sid = e["id"]
        if not isinstance(sid, str) or not STEP_ID_RE.fullmatch(sid):
            errors.append("%s id 不合格式（英數 1-16 字）：%r" % (label, sid))
        elif sid in RESERVED_IDS or ADD_ID_RE.fullmatch(sid):
            errors.append("%s id 是保留字：%s" % (label, sid))
        elif sid in seen:
            errors.append("%s id 重複：%s" % (label, sid))
        seen.add(sid)
    if errors:
        return False
    for e in entries:
        for d in e["depends_on"]:
            if d not in seen:
                errors.append("%s %s 的 depends_on 指向不存在的 id：%s" % (label, e["id"], d))
            elif d == e["id"]:
                errors.append("%s %s 依賴自己" % (label, e["id"]))
    if errors:
        return False
    if topo_order(entries) is None:
        errors.append("%s 的相依關係有環" % label)
        return False
    return True


def text_field(obj, key, errors, label, limit=2000):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        errors.append("%s 缺少 %s（要非空字串）" % (label, key))
        return ""
    if len(value) > limit:
        errors.append("%s 的 %s 超過 %d 字" % (label, key, limit))
    return value


def dep_list(obj, errors, label):
    value = obj.get("depends_on", [])
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        errors.append("%s 的 depends_on 要是字串陣列" % label)
        return []
    return value


def load_plan_object(raw_block, errors):
    if raw_block is None:
        errors.append("結果檔最後沒有 ```json 區塊")
        return None
    if len(raw_block) > PLAN_JSON_MAX:
        errors.append("分工單 JSON 超過 %d 字（現在 %d 字）" % (PLAN_JSON_MAX, len(raw_block)))
        return None
    try:
        obj = json.loads(raw_block)
    except ValueError as exc:
        errors.append("分工單不是合法 JSON：%s" % str(exc)[:120])
        return None
    if not isinstance(obj, dict):
        errors.append("分工單最外層要是 JSON 物件")
        return None
    return obj


def validate_team_plan(raw_block, allowed_bots):
    """Returns (items, integrate_note, errors). Items are in dependency order."""
    errors = []
    obj = load_plan_object(raw_block, errors)
    if obj is None:
        return [], "", errors
    items = obj.get("items")
    if not isinstance(items, list) or not items:
        return [], "", ["items 要是非空陣列"]
    if len(items) > MAX_ITEMS:
        return [], "", ["items 最多 %d 項（現在 %d 項）" % (MAX_ITEMS, len(items))]
    clean = []
    for n, raw in enumerate(items, 1):
        label = "第 %d 項" % n
        if not isinstance(raw, dict):
            errors.append(label + " 不是物件")
            continue
        e = dict(id=raw.get("id"), bot=raw.get("bot"), depends_on=dep_list(raw, errors, label))
        e["task"] = text_field(raw, "task", errors, label)
        e["deliverable"] = text_field(raw, "deliverable", errors, label)
        e["acceptance"] = text_field(raw, "acceptance", errors, label)
        if e["bot"] not in allowed_bots:
            errors.append("%s 的 bot「%s」不在本隊可用名單" % (label, e["bot"]))
        clean.append(e)
    integrate = obj.get("integrate")
    if not isinstance(integrate, str) or not integrate.strip():
        errors.append("integrate 要是非空字串（整合方式）")
        integrate = ""
    if errors:
        return [], "", errors
    if not check_entries(clean, errors, "items"):
        return [], "", errors
    order = topo_order(clean)
    by_id = {e["id"]: e for e in clean}
    return [by_id[i] for i in order], integrate.strip(), []


def parse_target(value, cfg, bots):
    """to: team:<id> or bot:<id>; returns an error text or None."""
    if not isinstance(value, str) or ":" not in value:
        return "to 要寫成 team:<隊 id> 或 bot:<bot id>：%r" % (value,)
    kind, _, ident = value.partition(":")
    if kind == "team":
        if not any(t["id"] == ident for t in cfg["teams"]):
            return "查無團隊 " + ident
    elif kind == "bot":
        if ident == "chief":
            return "assignment 不得派給 chief 自己"
        if ident not in bots:
            return "查無 bot " + ident
    else:
        return "to 要寫成 team:<隊 id> 或 bot:<bot id>：%r" % (value,)
    return None


def normalize_groups(values, cfg, bots):
    """確認清單與分析建議共用的目標正規化；不接受重複目標。"""
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_ASSIGNMENTS:
        raise forge_json.Reject("BAD_ARG", "groups 要是 1–4 項的字串陣列")
    clean = []
    for value in values:
        if isinstance(value, str) and ":" not in value:
            value = "team:" + value
        problem = parse_target(value, cfg, bots)
        if problem:
            raise forge_json.Reject("BAD_ARG", "groups：" + problem)
        if value in clean:
            raise forge_json.Reject("BAD_ARG", "groups 不得重複：" + value)
        clean.append(value)
    return clean


def validate_team_models(values, groups):
    """RT6: one assignment per confirmed target, only the two highest engine/model pairs."""
    if isinstance(values, dict):
        values = [dict(v, team=k) for k, v in values.items() if isinstance(v, dict)] if all(
            isinstance(v, dict) for v in values.values()) else None
    if not isinstance(values, list) or len(values) > MAX_ASSIGNMENTS:
        raise forge_json.Reject("BAD_ARG", "team_models 要是最多四項的陣列或對應表")
    clean = {}
    for row in values:
        if not isinstance(row, dict):
            raise forge_json.Reject("BAD_ARG", "team_models 每項要是物件")
        target, engine, model = row.get("team"), row.get("engine"), row.get("model")
        if isinstance(target, str) and ":" not in target:
            target = "team:" + target
        if not isinstance(target, str) or target not in groups or target in clean:
            raise forge_json.Reject("BAD_ARG", "team_models 的 team 必須在 groups 且不可重複")
        if not isinstance(engine, str) or engine not in TOP_MODELS or model != TOP_MODELS[engine]:
            raise forge_json.Reject("BAD_ARG", "team_models 只准 Claude／Codex 對應的最高模型")
        why = row.get("why", "Operator指定")
        if not isinstance(why, str) or not 1 <= len(why.strip()) <= 200:
            raise forge_json.Reject("BAD_ARG", "team_models why 要是 1–200 字")
        clean[target] = dict(engine=engine, model=model, why=why.strip())
    return clean


def complete_team_models(values, groups, f=None):
    clean = validate_team_models(values, groups)
    for target in groups:
        special = False
        if f is not None:
            if target.startswith("bot:"):
                ids = [target[4:]]
            else:
                lookup = target if ":" in target else "team:" + target
                team = next((t for t in teams_config(f)["teams"] if "team:" + t["id"] == lookup), None)
                ids = list(dict.fromkeys([team["pm"]] + team["members"] + team.get("optional", []))) if team else []
            engines = [forge_json.load_profile(f, bid).get("engine") for bid in ids
                       if (Path(f.BOTS) / bid / "profile.json").is_file()]
            if engines and not any(engine in TOP_MODELS for engine in engines):
                clean.pop(target, None)
                continue
            special = any(engine not in TOP_MODELS for engine in engines)
        clean.setdefault(target, dict(engine="claude", model=TOP_MODELS["claude"], why="最高模型預設"))
        if special:
            clean[target] = dict(clean[target], applies_to=rt_runtime.TEXT["special_members"])
    return clean


def model_override(f, run, step, profile):
    """Run-scoped choices only; special engines keep their original profile."""
    if run.get("kind") == "chief" and step.get("type") in ("analyze", "plan", "integrate"):
        if run.get("chief_model"):
            return dict(engine=run["chief_engine"], model=run["chief_model"])
        return {}
    if profile.get("engine") not in TOP_MODELS:
        return {}
    root = load_run(f, run["root_run_id"]) if run.get("parent") else run
    target = "team:" + run["team"] if run.get("kind") == "team" else "bot:" + step["bot"]
    choice = (run.get("team_models") or root.get("team_models") or {}).get(target)
    if not choice:
        return {}
    return {k: choice[k] for k in ("engine", "model")}


def validate_analysis(raw_block, cfg, bots):
    """驗分析 JSON；資料夾建議不合規時忽略，其他錯誤需修正。"""
    errors = []
    obj = load_plan_object(raw_block, errors)
    if obj is None:
        return None, errors
    clean = {}
    for key, minimum, maximum in (("groups", 1, 4), ("skip", 0, 8)):
        rows = obj.get(key, [] if key == "skip" else None)
        if not isinstance(rows, list) or not minimum <= len(rows) <= maximum:
            errors.append("%s 要是 %d–%d 項的陣列" % (key, minimum, maximum))
            continue
        result, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                errors.append(key + " 每項要是物件")
                continue
            try:
                target = normalize_groups([row.get("team")], cfg, bots)[0]
            except forge_json.Reject as exc:
                errors.append(exc.message)
                continue
            if target in seen:
                errors.append(key + " 不得重複：" + target)
            seen.add(target)
            why = text_field(row, "why", errors, key, 200)
            result.append(dict(team=target, why=why.strip()))
        clean[key] = result
    overlap = {row["team"] for row in clean.get("groups", [])} & {
        row["team"] for row in clean.get("skip", [])}
    if overlap:
        errors.append("groups 與 skip 不得重疊：" + "、".join(sorted(overlap)))
    for key in ("steps", "max_tasks"):
        value = obj.get(key)
        if type(value) is not int or not 1 <= value <= MAX_TASKS:
            errors.append(key + " 要是 1–15 的整數")
        clean[key] = value
    questions = obj.get("questions", [])
    if (not isinstance(questions, list) or len(questions) > 5 or
            any(not isinstance(q, str) or len(q) > 200 for q in questions)):
        errors.append("questions 要是最多 5 條、每條不超過 200 字的字串陣列")
    else:
        clean["questions"] = questions
    if "deliver_dir" in obj:
        try:
            clean["deliver_dir"] = validate_deliver_dir(obj["deliver_dir"])
        except forge_json.Reject:
            pass  # 規格 §2：無效的建議忽略，改採明示值或預設值。
    if "team_models" in obj and not errors:
        try:
            clean["team_models"] = validate_team_models(obj["team_models"], [r["team"] for r in clean["groups"]])
        except forge_json.Reject as exc:
            errors.append(exc.message)
    return (None if errors else clean), errors


def validate_chief_plan(raw_block, cfg, bots, require, request, confirmed_groups=None):
    """Returns (assignments, integrate_note, errors, auto_added_targets)."""
    errors = []
    obj = load_plan_object(raw_block, errors)
    if obj is None:
        return [], "", errors, []
    rows = obj.get("assignments")
    if not isinstance(rows, list) or not rows:
        return [], "", ["assignments 要是非空陣列"], []
    if len(rows) > MAX_ASSIGNMENTS:
        return [], "", ["assignments 最多 %d 個（現在 %d 個）" % (MAX_ASSIGNMENTS, len(rows))], []
    clean = []
    for n, raw in enumerate(rows, 1):
        label = "第 %d 個 assignment" % n
        if not isinstance(raw, dict):
            errors.append(label + " 不是物件")
            continue
        e = dict(id=raw.get("id"), to=raw.get("to"), depends_on=dep_list(raw, errors, label))
        e["brief"] = text_field(raw, "brief", errors, label, 4000)
        problem = parse_target(e["to"], cfg, bots)
        if problem:
            errors.append("%s：%s" % (label, problem))
        if confirmed_groups is not None and e["to"] not in confirmed_groups:
            errors.append("%s 的 to 不在Operator確認清單：%s" % (label, e["to"]))
        clean.append(e)
    integrate = obj.get("integrate")
    if not isinstance(integrate, str) or not integrate.strip():
        errors.append("integrate 要是非空字串（整合方式）")
        integrate = ""
    if errors:
        return [], "", errors, []
    if not check_entries(clean, errors, "assignments"):
        return [], "", errors, []
    order = topo_order(clean)
    by_id = {e["id"]: e for e in clean}
    result = [by_id[i] for i in order]
    added = []
    have = {e["to"] for e in result}
    taken = set(by_id)
    for need in require:
        if need in have:
            continue
        n = 1
        while "a%d" % n in taken:
            n += 1
        taken.add("a%d" % n)
        result.append(dict(id="a%d" % n, to=need, brief=request, depends_on=[]))
        have.add(need)
        added.append(need)
    return result, integrate.strip(), [], added


def validate_plan_gates(raw_block, item_ids, existing_ids=()):
    """Optional "gates" in a plan (WO1): [{"id":"g1","question":"…","before":["i2"],"options":["可","不可"]}].
    Returns (gates, errors); every gate must hold back at least one planned item. Ids are unique against every step
    already in the run too (a gate created earlier with gate-create keeps its id)."""
    errors = []
    try:
        obj = json.loads(raw_block or "{}")
    except ValueError:
        return [], []  # the plan validator already reported it
    rows = obj.get("gates", []) if isinstance(obj, dict) else []
    if not isinstance(rows, list):
        return [], ["gates 要是陣列"]
    if len(rows) > MAX_PLAN_GATES:
        return [], ["gates 最多 %d 個（現在 %d 個）" % (MAX_PLAN_GATES, len(rows))]
    taken, out = set(item_ids) | set(existing_ids) | {"g_confirm", "g_ceo"}, []
    for n, raw in enumerate(rows, 1):
        label = "第 %d 個 gate" % n
        if not isinstance(raw, dict):
            errors.append(label + " 不是物件")
            continue
        gid = raw.get("id")
        if gid == "g_confirm":
            errors.append("BAD_ARG：g_confirm 是分析確認閘專用的保留名")
            continue
        if gid is None:
            k = 1
            while "g%d" % k in taken:
                k += 1
            gid = "g%d" % k
        if not isinstance(gid, str) or not GATE_ID_RE.fullmatch(gid) or gid in taken:
            errors.append("%s 的 id 要是 g 加數字且不得與分工項重複：%r" % (label, gid))
            continue
        taken.add(gid)
        question = text_field(raw, "question", errors, label)
        before = raw.get("before")
        if not isinstance(before, list) or not before or not all(isinstance(x, str) and x in item_ids for x in before):
            errors.append("%s 的 before 要是分工項 id 的非空陣列" % label)
            continue
        options = raw.get("options", [])
        if not isinstance(options, list) or len(options) > 10 or not all(
                isinstance(x, str) and x.strip() and len(x) <= 200 for x in options):
            errors.append("%s 的 options 要是最多 10 個短字串" % label)
            continue
        out.append(dict(id=gid, question=question, before=list(dict.fromkeys(before)), options=options))
    return (out, []) if not errors else ([], errors)


# ---------------------------------------------------------------- single-task gate and job views
def pid_number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def gate_check():
    """(job id, orphan) of the first interactive job that blocks the gate; None when free. Judged in order,
    first hit wins, file age never matters:
    a) qc_status is checking or redoing -> blocks (status is usually already final, pid usually empty);
    b) status is running or checking -> always blocks; running with finished_at empty and a pid that no longer
       exists is an orphan: still blocks, flagged so the long-block warning says so;
    c) any other final status never blocks, whatever stale pid the file still carries."""
    jobs = fusion_client.JOBS
    if not jobs.is_dir():
        return None
    for path in sorted(jobs.glob("*.progress.json")):
        try:
            value = json.loads(path.read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        status, qc = value.get("status"), value.get("qc_status")
        pid = pid_number(value.get("pid"))
        finished = bool(value.get("finished_at"))
        name = str(value.get("job_id") or path.name)
        if qc in ("FAIL 重做中", "驗收中") or status == "驗收中":
            return name, False
        if status == "進行中":
            # running always blocks (CEO ruling 2026-10-15, section 9 item 11), whatever finished_at and pid say;
            # only a running job with no finished_at and a dead pid is flagged as orphan for the long-block warning
            return name, (not finished) and bool(pid) and not statestore.pid_alive(pid)
    return None


def gate_busy():
    """Job id (or file name) of any interactive job still running, being checked, or redoing QC; None when free."""
    found = gate_check()
    return found[0] if found else None


GATE_WARN_AFTER = timedelta(hours=2)
GATE_WARN_EVERY = timedelta(hours=1)


def append_tick_line(f, text):
    with statestore.no_links(runs_dir(f) / "_tick.log").open("ab") as handle:
        handle.write((text + "\n").encode("utf-8"))


def read_json_file(path, default):
    try:
        value = json.loads(statestore.no_links(path).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, statestore.StateError):
        return default
    return value if isinstance(value, type(default)) else default


def record_broken_runs(f, broken):
    """Append each not-yet-recorded broken run folder to runs/_errors.json (array, append only) and one line
    to runs/_tick.log. Written beside the run folders, never inside them, so nothing goes through a link."""
    path = runs_dir(f) / "_errors.json"
    seen = read_json_file(path, [])
    known = {(e.get("run_id"), e.get("reason")) for e in seen if isinstance(e, dict)}
    fresh = [(rid, reason) for rid, reason in broken if (rid, reason) not in known]
    if not fresh:
        return
    stamp = f.now().isoformat(timespec="seconds")
    for rid, reason in fresh:
        seen.append(dict(run_id=rid, path=str(runs_dir(f) / rid), reason=reason, time=stamp))
    statestore.atomic_write(path, (json.dumps(seen, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    for rid, reason in fresh:
        append_tick_line(f, json.dumps(dict(ts=stamp, 壞夾=rid, reason=reason), ensure_ascii=False))


def watch_gate(f, found):
    """Track how long the same job has blocked the engine (state in runs/_gate_state.json). Past 2 hours write
    one 擋單警告 line to _tick.log plus an audit record, at most one per hour; a different job restarts the
    clock and a free gate clears it. found is gate_check() output."""
    path = runs_dir(f) / "_gate_state.json"
    state = read_json_file(path, {})
    now = f.now()
    if not found:
        if state.get("job_id"):
            statestore.atomic_write(path, b"{}\n")
        return
    job_id, orphan = found
    if state.get("job_id") != job_id:
        state = dict(job_id=job_id, since=now.isoformat(timespec="seconds"), last_warned=None)
    try:
        since = datetime.fromisoformat(state["since"])
        warned = datetime.fromisoformat(state["last_warned"]) if state.get("last_warned") else None
    except (KeyError, ValueError):
        since, warned = now, None
        state.update(since=now.isoformat(timespec="seconds"), last_warned=None)
    waited = now - since
    if waited > GATE_WARN_AFTER and (warned is None or now - warned >= GATE_WARN_EVERY):
        hours = waited.total_seconds() / 3600
        kind = "（孤兒：進行中但程序已不在）" if orphan else ""
        text = "job %s 已連續擋住推進器 %.1f 小時%s，建議用 8791 停止該單" % (job_id, hours, kind)
        append_tick_line(f, json.dumps({"ts": now.isoformat(timespec="seconds"), "擋單警告": text}, ensure_ascii=False))
        f.log_ceo("run-gate-warn", source="run", job_id=job_id, blocked_hours=round(hours, 1), orphan=orphan)
        state["last_warned"] = now.isoformat(timespec="seconds")
    statestore.atomic_write(path, (json.dumps(state, ensure_ascii=False) + "\n").encode("utf-8"))


def job_view(f, task_id):
    """Write-free judgement of one bot task: state as the task verb reads it, plus run-level outcome."""
    row, detail, _ = forge_json.judge(f, task_id)
    progress = None
    if row["job_id"]:
        try:
            progress = fusion_client.job_progress(row["job_id"])
        except fusion_client.FusionError:
            progress = None
    qc_status = row.get("qc_status")
    status = (progress or {}).get("status")
    closure = detail.get("closure") or {}
    reported_failed = bool(closure.get("source")) and closure.get("outcome") == "failed"
    if row["state"] == "qc_pass":
        outcome = "qc_pass"
    elif status in ("失敗", "停止") or qc_status == "兩驗不過":
        outcome = "failed"
    elif reported_failed and status in ("完成", "失敗", "停止"):
        outcome = "failed"  # WO1 P9: the bot said failed and the job has ended, whatever QC says
    elif not row["job_id"] and row["state"] in ("failed", "unknown"):
        outcome = "failed"
    else:
        outcome = "running"
    return dict(state=row["state"], qc_status=qc_status, status=status, outcome=outcome,
                result_path=detail.get("result_path"), job_id=row["job_id"], closure=closure,
                reported_failed=reported_failed, execution=detail.get("execution"))


# ---------------------------------------------------------------- dispatching
class DispatchError(Exception):
    def __init__(self, code, message, task_id=None):
        super().__init__(message)
        self.code, self.message, self.task_id = code, message, task_id


def assign_step(f, run, step, text, attach, attempt_id=None, retry_of=None, task_id=None, submit_request_id=None):
    """The only dispatch path: forge.cmd_assign with audit source run. Returns (task_id, job_id)."""
    ns = SimpleNamespace(bot=step["bot"], task=text + "\n\n" + rt_runtime.TEXT["worker"], attach=list(attach), from_routine=None, local=False,
                         step_limit=60, token_limit=600000, run_id=run["run_id"], step_id=step["id"],
                         attempt_id=attempt_id, retry_of=retry_of, task_id=task_id,
                         submit_request_id=submit_request_id,
                         audit_extra=dict(source="run", run_id=run["run_id"], step_id=step["id"]))
    choice = model_override(f, run, step, forge_json.load_profile(f, step["bot"]))
    if choice:
        ns.engine_override, ns.model_override = choice["engine"], choice["model"]
    try:
        _, out = forge_json.capture(f.cmd_assign, ns)
    except forge_json.Failed as exc:
        found = re.search(r"TASK_ID: (task_\S+)", exc.text)
        tid = found[1] if found else None
        if exc.code == 3:
            raise DispatchError("REJECTED_BEFORE_SUBMIT", exc.text[:300], tid) from None
        if "VALIDATE_FAILED" in exc.text:
            raise DispatchError("REJECTED_BY_8791", exc.text[:300], tid) from None
        if "UNVERIFIED_SUBMIT" in exc.text:
            raise DispatchError("UNVERIFIED_SUBMIT", exc.text[:300], tid) from None
        raise DispatchError("SUBMIT_FAILED", exc.text[:300], tid) from None
    except forge_json.Reject as exc:
        raise DispatchError(exc.code, exc.message) from None
    line = next((x for x in reversed(out.splitlines()) if x.startswith("FORGE_ASSIGN_JSON: ")), None)
    if line is None:
        raise DispatchError("SUBMIT_FAILED", "派單沒有回收據")
    try:
        ref = json.loads(line[len("FORGE_ASSIGN_JSON: "):])
    except ValueError:
        raise DispatchError("SUBMIT_FAILED", "派單收據不是 JSON") from None
    if ref.get("state") != "accepted" or not ref.get("job_id"):
        raise DispatchError("SUBMIT_FAILED", "8791 沒有受理", ref.get("task_id"))
    return ref["task_id"], ref["job_id"]


# DispatchError codes that are proven to happen before anything reached 8791
DEFINITE_REFUSALS = ("REJECTED_BEFORE_SUBMIT", "REJECTED_BY_8791", "SUBMIT_FAILED", "ATTACH_TOO_MANY",
                     "ATTACH_READBACK_MISMATCH", "WORKDIR_MISSING", "INPUT_MISSING")


def task_of_attempt(f, run_id, attempt_id, limit=60):
    """The task folder cmd_assign created for this attempt (when a failure swallowed the TASK_ID line)."""
    for tid in forge_json.task_ids(f)[:limit]:
        ref = protocol.task_ref(f.TASKS / tid)
        if ref.get("run_id") == run_id and ref.get("attempt_id") == attempt_id:
            return tid
    return None


def stage_sources(f, run, step, sources):
    """Copy each source result into the bot uploads as <run_id>_<label>_result.md and return the paths to
    attach. More than ATTACH_MAX sources are merged into one <run_id>_<step>_inputs.md."""
    if not sources:
        return []
    uploads = statestore.no_links(f.BOTS / step["bot"] / "uploads")
    if not uploads.is_dir():
        raise DispatchError("WORKDIR_MISSING", "bot %s 沒有 uploads 資料夾" % step["bot"])
    loaded = []
    for label, path in sources:
        try:
            raw = statestore.no_links(Path(path)).read_bytes()
        except (OSError, statestore.StateError):
            raise DispatchError("INPUT_MISSING", "前置成果讀不到：%s（%s）" % (label, path)) from None
        loaded.append((label, raw))
    if len(loaded) <= ATTACH_MAX:
        out = []
        for label, raw in loaded:
            dest = statestore.no_links(uploads / ("%s_%s_result.md" % (run["run_id"], label)))
            dest.write_bytes(raw)
            if dest.read_bytes() != raw:
                raise DispatchError("ATTACH_READBACK_MISMATCH", str(dest))
            out.append(str(dest))
        return out
    parts = []
    for label, raw in loaded:
        parts.append("# 來源 %s\n\n%s\n" % (label, raw.decode("utf-8-sig", errors="replace").rstrip()))
    merged = "\n---\n\n".join(parts).encode("utf-8")
    dest = statestore.no_links(uploads / ("%s_%s_inputs.md" % (run["run_id"], step["id"])))
    dest.write_bytes(merged)
    if dest.read_bytes() != merged:
        raise DispatchError("ATTACH_READBACK_MISMATCH", str(dest))
    return [str(dest)]


def step_by_id(run, sid):
    for st in run["steps"]:
        if st["id"] == sid:
            return st
    return None


def dep_sources(run, step):
    """(label, result path) of each finished prerequisite; skipped ones have no result and are left out."""
    out = []
    for d in step["depends_on"]:
        dep = step_by_id(run, d)
        if dep and dep["status"] == "qc_pass" and dep.get("result_path"):
            out.append((dep["id"], dep["result_path"]))
    return out


def all_item_sources(run):
    return [(s["id"], s["result_path"]) for s in run["steps"]
            if s["type"] in ("item", "team") and s["status"] == "qc_pass" and s.get("result_path")]


def compose(head, request, tail):
    room = max(200, TASK_MAX - len(head) - len(tail) - 40)
    return head + clip(request, room) + tail


# Acceptance must be checkable against the members' closure block; operator decisions become gates
PLAN_PROTOCOL = (
    "\n【MyBots 協定】每個分工項的驗收標準要寫成看得到的證據，對得上隊員結案區塊（worker-done）的「產物：」與三句摘要；"
    "需要Operator或 CEO 拍板才能往下做的點，在同一個 JSON 加 \"gates\":[{\"id\":\"g1\",\"question\":\"<要決定什麼>\","
    "\"before\":[\"<被卡住的分工項 id>\"],\"options\":[\"可\",\"不可\"]}]（最多 %d 個，可省略）；"
    "閘在Operator用 gate-resolve 放行前，被卡住的分工項不會派出。" % MAX_PLAN_GATES)

PLAN_FORMAT_TEAM = (
    "\n\n【輸出要求】在結果檔輸出一個 ```json 區塊（有多個時只認最後一個；其後仍可接外層契約要求的受保護比對、產物、驗證段落），格式：\n"
    "{\"items\":[{\"id\":\"i1\",\"bot\":\"<隊員 bot id>\",\"task\":\"<要做什麼>\",\"deliverable\":\"<交付物>\","
    "\"acceptance\":\"<驗收標準>\",\"depends_on\":[\"<前面的 id>\"]}],\"integrate\":\"<整合方式>\"}\n"
    "規則：只准用上列 bot；最多 %d 項；不得有環；id 用英數 1–16 字（不可用 plan、plan2、integrate、addN）；"
    "task、deliverable、acceptance 都要寫；整段 JSON 不超過 %d 字。" % (MAX_ITEMS, PLAN_JSON_MAX) + PLAN_PROTOCOL)

PLAN_FORMAT_CHIEF = (
    "\n\n【輸出要求】在結果檔輸出一個 ```json 區塊（有多個時只認最後一個；其後仍可接外層契約要求的受保護比對、產物、驗證段落），格式：\n"
    "{\"assignments\":[{\"id\":\"a1\",\"to\":\"team:<隊 id>\" 或 \"bot:<bot id>\",\"brief\":\"<交代什麼、交付什麼>\","
    "\"depends_on\":[]}],\"integrate\":\"<整合方式>\"}\n"
    "規則：最多 %d 個 assignment；不得有環；id 用英數 1–16 字；to 只准用上列的隊或 bot；整段 JSON 不超過 %d 字。"
    % (MAX_ASSIGNMENTS, PLAN_JSON_MAX) + PLAN_PROTOCOL)

ANALYZE_FORMAT_CHIEF = (
    "\n\n【分析輸出】只做分析，不派工、不建立分工單，也不要自行呼叫 dispatch／run-start。"
    "分析階段不得建立或寫入成品資料夾（deliverables 底下一律不碰）；"
    "分析只寫在本工單結果檔與工作目錄，deliver_dir 只是「建議的資料夾名」，待Operator確認後才供後續工單使用。"
    "在結果檔最後一個 ```json 區塊輸出完整分析：\n"
    '{"groups":[{"team":"team:writing","why":"需要文案"}],'
    '"skip":[{"team":"team:video","why":"不需影片"}],"steps":4,"max_tasks":8,'
    '"deliver_dir":"專案短名_20261020","questions":["需要英文版嗎？"]}\n'
    "規則：groups 必填 1–4 項，skip 選填 0–8 項；team 只准上列 team:<隊 id> 或 bot:<bot id>"
    "（裸隊 id 會補 team:），各清單不得重複，groups 與 skip 不得重疊，why 要有 1–200 字；steps、max_tasks 必填整數 1–15。"
    'team_models 必須列出每隊建議與理由：[{"team":"team:writing","engine":"claude",'
    '"model":"' + TOP_MODELS["claude"] + '","why":"理由"}]；team 必須在 groups；'
    'engine/model 只准 ' + json.dumps(TOP_MODELS, ensure_ascii=False) + '，不得使用 Fable。'
    "questions 可省略，最多 5 條、每條不超過 200 字；整段 JSON 不超過 %d 字。"
    "成品資料夾建議可省略，建議用專案短名加日期，名稱 1–80 字，不可含 ..、控制字元或 <>:\"|?*；"
    "絕對路徑必須在 DELIVER_ROOT 底下且不可等於根目錄；無效建議會忽略。"
    "照既有協定用 worker-done 結案，保留結案區塊、產物與雜湊證據；分析不代表已獲派工授權。"
    % PLAN_JSON_MAX)


# Deliverables live with the project, never under the reports folder
DELIVER_ROOT = str(Path(os.environ.get("BOTFORGE_HOME", Path(__file__).resolve().parent)) / "deliverables")
DELIVER_RULE = ("【成品存放位置（Operator 2026-10-17 定）】本任務所有成品一律放在 " + DELIVER_ROOT +
                "\\<任務短名>_<YYYYMMDD>\\ 底下（主任務建這個資料夾，各隊放進自己的子資料夾，例如 01_介紹文、"
                "02_社群短貼文）；不要放在 Records\\Reports。分工單要寫明這個資料夾的完整路徑。"
                "各隊交件時用 worker-done 結案（結案區塊列出放進這個資料夾的每項產物），主任務整合時照結案區塊核對。\n\n")

UNSET = object()


def validate_deliver_dir(value):
    """以 Windows 路徑規則驗證；只回絕對路徑，不建立資料夾。"""
    if not isinstance(value, str) or not value or ".." in value:
        raise forge_json.Reject("BAD_ARG", "deliver_dir 要是 DELIVER_ROOT 底下的資料夾，不得含 ..")
    root, path = PureWindowsPath(DELIVER_ROOT), PureWindowsPath(value)
    if not path.is_absolute():
        if path.drive or path.root or "/" in value or "\\" in value:
            raise forge_json.Reject("BAD_ARG", "deliver_dir 相對值只准資料夾名")
        path = root / value
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        raise forge_json.Reject("BAD_ARG", "deliver_dir 必須在 DELIVER_ROOT 底下") from None
    if not parts or any(not 1 <= len(p) <= 80 or
                        re.search(r'[<>:"|?*\x00-\x1f\x7f-\x9f]', p) for p in parts):
        raise forge_json.Reject("BAD_ARG", "deliver_dir 名稱要是 1–80 字，不得含非法字元或等於根目錄")
    return str(root.joinpath(*parts))


def default_deliver_dir(run_id, f):
    parent = settings.load(f)["deliver"]["default_parent"]
    base = PureWindowsPath(DELIVER_ROOT)
    return str((base / parent if parent else base) / run_id.removeprefix("run_"))


def deliver_rule(run):
    """舊 run 保留原有說法；新 run 使用已決定的完整路徑。"""
    if not run.get("deliver_dir"):
        return DELIVER_RULE
    return ("【成品存放位置】成品資料夾：%s\n所有成品存進此資料夾，各隊可建子資料夾；"
            "分工單寫明完整路徑，交件用 worker-done 結案並列產物與雜湊。\n\n" % run["deliver_dir"])


def chief_roster(f, cfg):
    """分析與排單使用同一份可派清單。"""
    teams = "\n".join("- team:%s｜%s｜PM %s｜%s" % (t["id"], t["name"], t["pm"], clip(t["scope"], 50))
                      for t in cfg["teams"])
    bots = "\n".join(bot_line(f, b, 24) for b in all_bot_ids(f) if b != "chief")
    return "可派的隊：\n%s\n\n可直接派的 bot：\n%s\n\n" % (teams, bots)


def analyze_task_text(f, run, step, fix_errors=None):
    head = ("【自動派出｜run %s｜主 CEO 分析】\n你是主 CEO，先分析需求與建議大群，等Operator確認才排單。\n\n"
            % run["run_id"] + chief_roster(f, teams_config(f)))
    if run["require"]:
        head += "Operator原先指定：%s\n" % "、".join(run["require"])
    head += ("DELIVER_ROOT（分析階段底下一律不碰）：%s\n"
             "deliver_dir 只是「建議的資料夾名」：%s\nOperator需求：\n" %
             (DELIVER_ROOT, PureWindowsPath(run.get("deliver_dir") or default_deliver_dir(run["run_id"], f)).name))
    if run.get("mode") == "roundtable":
        head += "圓桌結論摘要（作為分析資料）：\n" + clip((run.get("roundtable") or {}).get("summary", ""), 1400) + "\n"
        head += "圓桌完整隊伍與模型建議（作為分析資料）：\n" + json.dumps(
            {k: (run.get("roundtable") or {}).get("conclusion", {}).get(k, []) for k in ("groups", "team_models")},
            ensure_ascii=False) + "\n"
    tail = ANALYZE_FORMAT_CHIEF
    if fix_errors:
        tail += "\n【修正分析】上一份分析不合格：\n" + "\n".join("- " + e for e in fix_errors) + \
                "\n上一份結果檔在附件，請重新輸出完整分析 JSON。"
    return compose(head, run["request"], tail)


def plan_task_text(f, run, step, fix_errors=None):
    cfg = teams_config(f)
    if run["kind"] == "team":
        team = team_of(cfg, run["team"])
        roster = "\n".join(bot_line(f, b) for b in team_allowed_bots(cfg, team))
        head = "【自動派出｜run %s｜排單】\n你是「%s」的 PM。請把Operator需求拆成分工單。\n\n本隊可用 bot：\n%s\n\n%sOperator需求：\n" % (
            run["run_id"], team["name"], roster, deliver_rule(run))
        tail = PLAN_FORMAT_TEAM
    else:
        head = ("【自動派出｜run %s｜主 CEO 排單】\n你是主 CEO。請決定交給哪幾個隊或哪幾個 bot、先後順序與各自要交什麼。\n\n"
                % run["run_id"] + chief_roster(f, cfg))
        if run["require"]:
            head += "【必須排進去】以下這些一定要排進去（缺一不可）：%s\n\n" % "、".join(run["require"])
        if run.get("confirmed_groups") is not None:
            head += "Operator已確認的大群：%s（只准派這些，缺一不可）\n" % "、".join(run["confirmed_groups"])
            head += "每隊確認模型：" + json.dumps(run.get("team_models", {}), ensure_ascii=False) + "\n"
            gate = step_by_id(run, "g_confirm") or {}
            head += "Operator附註：%s\n" % ((gate.get("resolution") or {}).get("answer") or "無")
        head += deliver_rule(run) + "Operator需求：\n"
        tail = PLAN_FORMAT_CHIEF
    if fix_errors:
        tail += "\n\n【修正分工單】上一份分工單不合格，原因：\n" + "\n".join("- " + e for e in fix_errors) + \
            "\n上一份的結果檔已附在附件，請修正後重新輸出完整分工單。"
    return compose(head, run["request"], tail)


def item_task_text(run, step, sources):
    request = clip(run["request"], 1200)
    names = "、".join("%s_%s_result.md" % (run["run_id"], label) for label, _ in sources) or "無"
    if step.get("brief") is not None and not step.get("task"):
        body = "本項交代（brief）：\n%s\n" % step["brief"]
    else:
        body = "本項任務：%s\n交付物：%s\n驗收標準：%s\n" % (step["task"], step["deliverable"], step["acceptance"])
    if len(sources) > ATTACH_MAX:
        names = "%s_%s_inputs.md（合併了 %d 份前置成果）" % (run["run_id"], step["id"], len(sources))
    text = "【自動派出｜run %s｜步驟 %s】\nOperator需求摘要：\n%s\n\n%s前置成果（附件）：%s\n" % (
        run["run_id"], step["id"], request, body, names)
    return (deliver_rule(run) + text)[:TASK_MAX] if run.get("deliver_dir") else text[:TASK_MAX]


def integrate_task_text(run, step, sources):
    lines = []
    for s in run["steps"]:
        if s["type"] in ("item", "team"):
            what = s.get("deliverable") or clip(s.get("brief") or "", 80)
            who_did = s["bot"] if s["type"] == "item" else "team:%s" % s.get("team")
            lines.append("- %s｜%s｜%s｜%s" % (s["id"], who_did, s["status"], what))
    who = "PM" if run["kind"] == "team" else "主 CEO"
    head = "【自動派出｜run %s｜整合】\n你是%s。以下分工項都已完成，成果在附件。請依整合方式產出最終交付。\n\n整合方式：%s\n\n各項清單：\n%s\n\nOperator需求：\n" % (
        run["run_id"], who, run["integrate_note"], "\n".join(lines) or "（無）")
    if len(sources) > ATTACH_MAX:
        head += "（成果已合併成 %s_%s_inputs.md）\n\n" % (run["run_id"], step["id"])
    head += ("【整合邊界】本項只負責整合，並在結果檔列出「建議抽驗項」與成品路徑；抽驗由後續 auditor 任務處理，"
             "交Operator看要等品管通過後由 CEO 轉交，兩者都不是本項的完成條件，不要為此等待或自行開單。\n\n")
    return compose(deliver_rule(run) + head if run.get("deliver_dir") else head, run["request"], "")


def pause(f, run, reason, kind="auto"):
    if run["status"] == "paused" and run.get("pause_reason") == reason:
        return
    run["status"] = "paused"
    run["pause_reason"] = reason
    run["pause_kind"] = kind
    audit_run(f, "run-pause", run, reason=reason[:200], kind=kind)
    event(f, run, "run_paused", who=protocol.actor("system", "teamrun"), title="run 暫停", text=reason,
          data=dict(kind=kind))


# ---------------------------------------------------------------- run tree: cap, ancestors, pause propagation
def lookup(f, index, run_id):
    """A run from the tick-wide index (the same dict objects the tick advances), loading it when missing."""
    if run_id in index:
        return index[run_id]
    try:
        index[run_id] = load_run(f, run_id)
    except forge_json.Reject:
        return None
    return index[run_id]


def ancestors(f, index, run):
    """Parents upward, nearest first; stops at a missing parent or a loop."""
    out, seen = [], {run["run_id"]}
    cur = run
    while cur.get("parent"):
        pid = (cur["parent"] or {}).get("run_id")
        if pid in seen:
            break
        up = lookup(f, index, pid)
        if up is None:
            break
        out.append(up)
        seen.add(pid)
        cur = up
    return out


def descendants(f, index, run):
    """Every child, grandchild and so on (each once), nearest first."""
    out, seen, queue = [], {run["run_id"]}, [run]
    while queue:
        cur = queue.pop(0)
        for cid in child_ids(cur):
            if cid in seen:
                continue
            seen.add(cid)
            kid = lookup(f, index, cid)
            if kid is not None:
                out.append(kid)
                queue.append(kid)
    return out


def tree_root(f, index, run):
    chain = ancestors(f, index, run)
    return chain[-1] if chain else run


def tree_dispatched(f, index, run):
    """Tasks sent so far by the whole tree this run belongs to (root plus every descendant)."""
    root = tree_root(f, index, run)
    return root["dispatched"] + sum(r["dispatched"] for r in descendants(f, index, root))


def tree_cap(f, index, run):
    """使用建立當時儲存的上限；後續設定變更不改既有 run。"""
    try:
        return max(1, int(tree_root(f, index, run).get("max_tasks") or MAX_TASKS))
    except (TypeError, ValueError):
        return MAX_TASKS


def pause_tree(f, index, run, reason):
    """Cap reached: every running run of the tree stops (runs already paused keep their own reason)."""
    root = tree_root(f, index, run)
    for r in [root] + descendants(f, index, root):
        if r["status"] == "running":
            pause(f, r, reason)
            r["dirty"] = True


def blocked_by_ancestor(f, index, run):
    """Id of the nearest ancestor that is paused, done or in error; None when the way up is clear."""
    for up in ancestors(f, index, run):
        if up["status"] in ("paused", "error") + TERMINAL_STATUS:
            return up["run_id"]
    return None


def dispatch_task_step(f, run, step, budget, report, index):
    """Try to send one task step. Returns True when the step was consumed (sent or failed), False when blocked."""
    if run["status"] in TERMINAL_STATUS or blocked_by_ancestor(f, index, run):
        return False
    total = tree_dispatched(f, index, run)
    cap = tree_cap(f, index, run)
    if total >= cap:
        pause_tree(f, index, run, "達上限：整棵 run 樹已派出 %d 張任務（上限 %d）" % (total, cap))
        report["paused"].append(run["run_id"])
        return True
    if budget["new"] <= 0:
        report["blocked"].append("%s/%s:本輪已派過" % (run["run_id"], step["id"]))
        return False
    found = gate_check()
    try:
        watch_gate(f, found)
    except Exception as exc:  # the warning is a courtesy: it must never stop a dispatch
        report["errors"].append("單工閘警告失敗 %s" % type(exc).__name__)
    if found:
        report["blocked"].append("%s/%s:單工閘 %s" % (run["run_id"], step["id"], found[0]))
        budget["new"] = 0
        return False
    attempts = attempts_of(step)
    planned_tid = "task_%s_%s" % (f.now().strftime("%Y%m%d_%H%M%S"), step["bot"])
    attempt = dict(attempt_id="%s-a%d" % (step["id"], len(attempts) + 1), n=len(attempts) + 1, task_id=None,
                   job_id=None, outcome="running", closure_outcome=None,
                   dispatched_at=f.now().isoformat(timespec="seconds"), ended_at=None,
                   retry_of=step.get("retry_of"), error=None, planned_task_id=planned_tid,
                   # named before cmd_assign runs: a lost answer can always be matched to the 8791 job (CEO 10-19)
                   submit_request_id="sr_%s_%s" % (f.now().strftime("%Y%m%d%H%M%S"), secrets.token_hex(4)))
    reserved = False
    try:
        if step["type"] in ("plan", "analyze"):
            fix = step.get("fix_errors")
            sources = [list(x) for x in step.get("fix_sources", [])] if fix else [list(x) for x in run["inputs"]]
            text = (analyze_task_text if step["type"] == "analyze" else plan_task_text)(f, run, step, fix)
            attach = list(run["attach"]) if not fix else []
        elif step["type"] == "integrate":
            sources = all_item_sources(run)
            text = integrate_task_text(run, step, sources)
            attach = []
        else:
            sources = dep_sources(run, step)
            text = item_task_text(run, step, sources)
            attach = []
        attach = attach + stage_sources(f, run, step, [(a, b) for a, b in sources])
        if len(attach) > ATTACH_MAX:
            raise DispatchError("ATTACH_TOO_MANY", "附件超過 %d 個" % ATTACH_MAX)
        # write-ahead (Codex r7): the attempt, its ids, the submitting state and the count are on disk before any POST
        attempt.update(outcome="submitting", task_id=planned_tid)
        attempts.append(attempt)
        run["dispatched"] += 1
        retry_of = step.pop("retry_of", None)
        step.update(status="dispatched", task_id=planned_tid, job_id=None, error=None, submitting=True,
                    dispatched_at=f.now().isoformat(timespec="seconds"))
        reserved = True
        try:
            save_run(f, run)
        except Exception as exc:  # noqa: BLE001 - the reservation did not land: undo it, send nothing
            attempts.remove(attempt)
            run["dispatched"] -= 1
            step.update(status="pending", task_id=None, submitting=False)
            if retry_of:
                step["retry_of"] = retry_of
            raise DispatchError("RESERVE_FAILED", "送單前的預留沒寫進 run.json（%s），這輪不送" % type(exc).__name__) from None
        task_id, job_id = assign_step(f, run, step, text, attach, attempt["attempt_id"], attempt["retry_of"],
                                      planned_tid, attempt["submit_request_id"])
    except DispatchError as exc:
        if exc.code == "RESERVE_FAILED":
            report["errors"].append("%s/%s:%s" % (run["run_id"], step["id"], exc.message))
            budget["new"] = 0
            return False
        if exc.code == "SUBMIT_FAILED" and "HTTP 409" in (exc.message or ""):
            # 8791 refused at its own single-task gate (a job got busy between gate_check and submit): nothing
            # ran, so this is a wait, not a failure; the step stays pending and goes out on a later tick
            if reserved:
                attempts.remove(attempt)
                run["dispatched"] -= 1
                step.update(status="pending", task_id=None, submitting=False)
                if attempt["retry_of"]:
                    step["retry_of"] = attempt["retry_of"]
            report["blocked"].append("%s/%s:8791 單工閘拒收（409），下輪再派" % (run["run_id"], step["id"]))
            budget["new"] = 0
            return False
        if not reserved:
            run["dispatched"] += 1
            attempts.append(attempt)
        tid_found = exc.task_id or (planned_tid if (f.TASKS / planned_tid).is_dir() else None) or task_of_attempt(
            f, run["run_id"], attempt["attempt_id"])
        strict = protocol.task_ref_strict(f.TASKS / tid_found) if tid_found else {}
        persisted = strict if isinstance(strict, dict) else {}
        # only a refusal proven before the POST is a plain failure; anything in doubt waits for the reconcile
        before_submit = exc.code in DEFINITE_REFUSALS or persisted.get("submit_state") == "refused" or (
            tid_found is None and exc.code not in ("UNVERIFIED_SUBMIT", "OPERATION_UNKNOWN"))
        if isinstance(strict, dict) and tid_found and not persisted.get("submit_state") and not persisted.get("job_id") \
                and exc.code not in ("UNVERIFIED_SUBMIT", "OPERATION_UNKNOWN"):
            before_submit = True  # the ref is readable and never reached the POST
        after_submit = not before_submit
        if after_submit:
            # CEO 10-19: never "unknown". The job may be in 8791: keep the step dispatched with its task and let
            # refresh() find the job by the submit request id (or prove it was not received)
            tid = tid_found
            step.update(status="dispatched", task_id=tid or planned_tid, job_id=persisted.get("job_id"), error=None,
                        submitting=not persisted.get("job_id"),
                        dispatched_at=f.now().isoformat(timespec="seconds"))
            step.pop("retry_of", None)
            attempt.update(task_id=tid or planned_tid, job_id=persisted.get("job_id"),
                           outcome="running" if persisted.get("job_id") else "submitting",
                           error="%s: %s" % (exc.code, exc.message[:200]))
            event(f, run, "dispatch_failed", report, step_id=step["id"], attempt_id=attempt["attempt_id"],
                  task_id=tid, who=protocol.actor("system", "teamrun"), to=protocol.actor("bot", step["bot"]),
                  title="步驟 %s 送單結果待補對：%s" % (step["id"], exc.code), text=exc.message,
                  data=dict(code=exc.code, retry_of=attempt["retry_of"], submitting=True))
            report["dispatched"].append("%s/%s:送單待補對" % (run["run_id"], step["id"]))
            budget["new"] -= 1
            return True
        step.update(status="failed", error="%s: %s" % (exc.code, exc.message[:200]), task_id=exc.task_id,
                    submitting=False)
        step.pop("retry_of", None)
        attempt.update(task_id=exc.task_id, ended_at=attempt["dispatched_at"],
                       outcome="failed",
                       error=step["error"], next_steps=forge_json.next_steps(f, exc.code, dict(
                           run_id=run["run_id"], task_id=exc.task_id or "")))
        event(f, run, "dispatch_failed", report, step_id=step["id"], attempt_id=attempt["attempt_id"],
              task_id=exc.task_id, who=protocol.actor("system", "teamrun"), to=protocol.actor("bot", step["bot"]),
              title="步驟 %s 派單失敗：%s" % (step["id"], exc.code), text=exc.message,
              data=dict(code=exc.code, retry_of=attempt["retry_of"]))
        report["failed"].append("%s/%s" % (run["run_id"], step["id"]))
        return True
    budget["new"] -= 1
    step.update(status="dispatched", task_id=task_id, job_id=job_id, error=None, submitting=False,
                dispatched_at=f.now().isoformat(timespec="seconds"))
    attempt.update(task_id=task_id, job_id=job_id, outcome="running")
    who = protocol.actor("system", "teamrun") if step["type"] in ("analyze", "plan", "integrate") else planner(run)
    event(f, run, "instruction", report, step_id=step["id"], attempt_id=attempt["attempt_id"], task_id=task_id,
          job_id=job_id, who=who, to=protocol.actor("bot", step["bot"]),
          title="%s → %s：步驟 %s（第 %d 次）" % (who["id"] or who["kind"], step["bot"], step["id"], attempt["n"]),
          text=text, data=dict(step_type=step["type"], retry_of=attempt["retry_of"],
                               attach=[Path(p).name for p in attach]))
    report["dispatched"].append("%s/%s:%s" % (run["run_id"], step["id"], job_id))
    return True


# ---------------------------------------------------------------- state machine
def refresh(f, run):
    """Update dispatched steps from their jobs or child runs. Returns a pause reason or None."""
    if run["status"] in TERMINAL_STATUS:
        return None
    reason = None
    for st in run["steps"]:
        if st["status"] != "dispatched":
            continue
        if st["type"] == "team":
            try:
                child = load_run(f, st["child_run"])
            except forge_json.Reject:
                st.update(status="failed", error="CHILD_MISSING: 子 run %s 讀不到" % st["child_run"])
                continue
            if child["status"] == "done" and child.get("final_result"):
                st.update(status="qc_pass", result_path=child["final_result"])
                event(f, run, "step_completed", step_id=st["id"], who=protocol.actor("pm", child["steps"][0]["bot"]),
                      title="子 run %s 完成（步驟 %s）" % (child["run_id"], st["id"]),
                      data=dict(child_run_id=child["run_id"], result_path=child["final_result"]))
            elif child["status"] == "paused":
                reason = "子 run %s 暫停：%s" % (child["run_id"], child.get("pause_reason") or "")
            elif child["status"] == "cancelled":
                st.update(status="failed", error=CANCEL_TEXT["child_cancelled"])
            continue
        attempts_of(st)
        att = current_attempt(st)
        if st.get("submitting") or (st.get("task_id") and not st.get("job_id")):
            ref = f.reconcile_submit(st["task_id"], fallback_since=(att or {}).get("dispatched_at")) \
                if st.get("task_id") else None
            folder_missing = not st.get("task_id") or not (f.TASKS / st["task_id"]).is_dir()
            if ref is None and not folder_missing and protocol.task_ref_strict(f.TASKS / st["task_id"]) == {}:
                folder_missing = True  # folder made, first receipt never written: cmd_assign stopped before any POST
            if ref and ref.get("submit_state") == "refused":
                if ref.get("submit_http_status") == 409 and att is not None:
                    # 8791 single-task gate said wait; the tick died before undoing the reservation: undo it now
                    st["attempts"].remove(att)
                    run["dispatched"] = max(0, run["dispatched"] - 1)
                    st.update(status="pending", task_id=None, job_id=None, submitting=False, error=None)
                    if att.get("retry_of"):
                        st["retry_of"] = att["retry_of"]
                    continue
                st.update(status="failed", submitting=False,
                          error="8791 拒收這張送單（%s）" % (ref.get("error") or ref.get("submit_http_status")))
                if att is not None:
                    att.update(outcome="failed", error=st["error"], ended_at=f.now().isoformat(timespec="seconds"))
                continue
            if ref is None and not folder_missing:
                srid = (att or {}).get("submit_request_id")
                found, job = f.find_submitted_job(srid) if srid else ("error", None)
                if found == "found":
                    ref = dict(job_id=job["job_id"])  # matched by the attempt's own request id
                else:
                    continue  # the task folder is there but its job_ref cannot be read now: wait, conclude nothing
            if ref and ref.get("job_id"):
                st.update(job_id=ref["job_id"], submitting=False)
                if att is not None:
                    att.update(job_id=ref["job_id"], outcome="running", error=None)
                event(f, run, "submit_reconciled", step_id=st["id"], attempt_id=(att or {}).get("attempt_id"),
                      task_id=st["task_id"], job_id=ref["job_id"], who=protocol.actor("system", "teamrun"),
                      title="步驟 %s 補對到 8791 工單 %s" % (st["id"], ref["job_id"]))
            elif ref is None or ref.get("submit_state") == "not_received":
                st.update(status="failed", submitting=False,
                          error=("NOT_RECEIVED_BY_8791：%d 分鐘內 8791 查無這張送單（請求 %s），可放心重派" % (
                              f.SUBMIT_RECONCILE_WINDOW // 60, (ref or {}).get("submit_request_id"))) if ref else
                          "NOT_RECEIVED_BY_8791：任務夾或首次收據尚未建立（未送出），可放心重派")
                if att is not None:
                    att.update(outcome="failed", error=st["error"], ended_at=f.now().isoformat(timespec="seconds"))
                event(f, run, "step_failed", step_id=st["id"], attempt_id=(att or {}).get("attempt_id"),
                      task_id=st.get("task_id"), who=protocol.actor("system", "teamrun"),
                      to=protocol.actor("bot", st["bot"]), title="步驟 %s：8791 沒收到送單" % st["id"], text=st["error"])
                continue
            else:
                continue  # still inside the reconcile window
        if protocol.task_ref_strict(f.TASKS / st["task_id"]) is protocol.UNREADABLE:
            continue  # job_ref cannot be read right now: judge nothing this tick (never "failed" out of doubt)
        view = job_view(f, st["task_id"])
        execution = view.get("execution")
        if execution and execution.get("actual_executor"):
            previous = (att or st).get("execution")
            st["execution"] = execution
            if att is not None:
                att["execution"] = execution
            if execution.get("changed") and (not previous or any(
                    execution.get(k) != previous.get(k) for k in ("actual_executor", "actual_model"))):
                target = st["bot"]
                if run.get("kind") == "team":
                    target = next((t["name"] for t in teams_config(f)["teams"] if t["id"] == run.get("team")), target)
                switch = execution.get("quota_switch") or {}
                reason = switch.get("reason") or "8791 工單／收據顯示執行模型調整"
                text = rt_runtime.TEXT["switched"].format(target=target,
                    engine=rt_runtime.ENGINE_NAMES.get(execution["actual_executor"], execution["actual_executor"]), reason=reason)
                event(f, run, "execution_changed", step_id=st["id"], attempt_id=(att or {}).get("attempt_id"),
                      task_id=st["task_id"], job_id=st.get("job_id"), title=text, text=text, data=execution)
        st["state"], st["qc_status"] = view["state"], view["qc_status"]
        closure = view.get("closure") or {}
        if view["outcome"] in ("qc_pass", "failed") and att is not None:
            att.update(outcome="succeeded" if view["outcome"] == "qc_pass" else "failed",
                       closure_outcome=closure.get("outcome"), closure_source=closure.get("source"),
                       ended_at=f.now().isoformat(timespec="seconds"))
        if view["outcome"] == "qc_pass":
            st.update(status="qc_pass", result_path=view["result_path"])
            event(f, run, "step_completed", step_id=st["id"], attempt_id=(att or {}).get("attempt_id"),
                  task_id=st["task_id"], job_id=st.get("job_id"), who=protocol.actor("system", "qc"),
                  to=protocol.actor("bot", st["bot"]),
                  title="步驟 %s 品管通過（%s）" % (st["id"], st["bot"]),
                  text=closure_text(closure),
                  data=dict(qc_status=view["qc_status"], result_path=view["result_path"],
                            closure_source=closure.get("source"), contract_ok=closure.get("contract_ok"),
                            problems=closure.get("problems") or []))
        elif view["outcome"] == "failed":
            if view.get("reported_failed"):
                st.update(status="failed", error="WORKER_REPORTED_FAILED：bot 自報失敗（%s）" %
                          clip((closure.get("summary") or {}).get("left") or "", 160))
            else:
                st.update(status="failed", error="任務終態：%s（品管 %s）" % (view["status"] or view["state"], view["qc_status"]))
            if att is not None:
                att["error"] = st["error"]
            event(f, run, "step_failed", step_id=st["id"], attempt_id=(att or {}).get("attempt_id"),
                  task_id=st["task_id"], job_id=st.get("job_id"), who=protocol.actor("system", "qc"),
                  to=protocol.actor("bot", st["bot"]), title="步驟 %s 失敗（%s）" % (st["id"], st["bot"]),
                  text=st["error"] + ("\n" + closure_text(closure) if closure.get("source") else ""),
                  data=dict(qc_status=view["qc_status"], status=view["status"], closure_source=closure.get("source")))
    return reason


def readable(path):
    """The file really reads (not just stats): a result handed on must be readable."""
    try:
        statestore.no_links(Path(path)).read_bytes()
        return True
    except (OSError, statestore.StateError):
        return False


def closure_text(closure):
    s = closure.get("summary") or {}
    if not closure.get("source"):
        return "（沒有結案區塊）"
    return "結果：%s\n改了什麼：%s\n發現什麼：%s\n還剩什麼：%s" % (
        closure.get("outcome"), s.get("changed", ""), s.get("found", ""), s.get("left", ""))


def latest_plan_step(run):
    plans = [s for s in run["steps"] if s["type"] == "plan"]
    return plans[-1] if plans else None


def parse_analysis(f, run, step, report):
    """品管通過後解析分析；只允許一張修正單，通過才建立確認閘。"""
    try:
        text = Path(step["result_path"]).read_bytes().decode("utf-8-sig", errors="replace")
        analysis, errors = validate_analysis(last_json_block(text), teams_config(f), all_bot_ids(f))
    except (OSError, TypeError):
        analysis, errors = None, ["讀不到分析結果檔：%s" % step.get("result_path")]
    if errors:
        if step["id"] == "analyze":
            run["steps"].append(new_step("analyze2", "analyze", step["bot"], fix_errors=errors,
                                         fix_sources=[[step["id"], step["result_path"]]]
                                         if step.get("result_path") else []))
            report["advanced"].append("%s:分析不合格，派修正單" % run["run_id"])
        else:
            step.update(status="failed", error="分析修正後仍不合格：" + "；".join(errors[:5]))
            report["failed"].append("%s/%s" % (run["run_id"], step["id"]))
        audit_run(f, "run-analysis-invalid", run, errors=errors[:5])
        return
    analysis.update(task_id=step.get("task_id"), at=f.now().isoformat(timespec="seconds"))
    run["analysis"] = analysis
    if not run.get("deliver_dir_explicit") and analysis.get("deliver_dir"):
        run["deliver_dir"] = analysis["deliver_dir"]
    question = "請確認分析建議的大群與成品資料夾。"
    if analysis.get("questions"):
        question += "\n" + "\n".join(analysis["questions"])
    gate = new_step("g_confirm", "gate", None, [step["id"]], status="waiting", question=question,
                    options=["確認", rt_runtime.TEXT["reject"]], created_by=step["bot"],
                    created_at=f.now().isoformat(timespec="seconds"), resolution=None)
    run["steps"].append(gate)
    event(f, run, "analysis", report, step_id=step["id"], task_id=step.get("task_id"),
          job_id=step.get("job_id"), who=protocol.actor("chief", step["bot"]),
          title="主 CEO 分析與建議", data=analysis)
    event(f, run, "gate_created", report, step_id="g_confirm", who=planner(run),
          to=protocol.actor("boss", None), title="確認分析後才排單", text=question,
          data=dict(gate_id="g_confirm", options=gate["options"], before=["plan"]))
    report["advanced"].append("%s:分析通過，等Operator確認" % run["run_id"])


def parse_plan(f, run, report):
    """The plan step passed QC: read its result, validate, then build the steps (or ask for one fix)."""
    ps = latest_plan_step(run)
    errors = []
    block = None
    try:
        text = Path(ps["result_path"]).read_bytes().decode("utf-8-sig", errors="replace")
        block = last_json_block(text)
    except (OSError, TypeError):
        errors.append("讀不到排單結果檔：%s" % ps.get("result_path"))
    cfg = teams_config(f)
    items, note, verrors, added = [], "", list(errors), []
    before_plan = {s["id"] for s in run["steps"] if s["type"] not in ("plan",)}
    if not errors and run["kind"] == "team":
        team = team_of(cfg, run["team"])
        items, note, verrors = validate_team_plan(block, team_allowed_bots(cfg, team))
    elif not errors:
        items, note, verrors, added = validate_chief_plan(
            block, cfg, all_bot_ids(f), run["require"], run["request"], run.get("confirmed_groups"))
    gates = []
    clash = sorted({e["id"] for e in items} & before_plan) if not verrors else []
    if clash:
        verrors = ["分工項 id 跟 run 裡已有的步驟重複（%s），請換別的 id" % "、".join(clash)]
    if not verrors:
        gates, verrors = validate_plan_gates(block, [e["id"] for e in items], [s["id"] for s in run["steps"]])
    if verrors:
        event(f, run, "plan_invalid", report, step_id=ps["id"], task_id=ps.get("task_id"), job_id=ps.get("job_id"),
              who=protocol.actor("system", "teamrun"), to=planner(run),
              title="分工單不合格（%s）" % ps["id"], text="\n".join("- " + e for e in verrors[:8]),
              data=dict(errors=verrors[:8], will_retry=run["plan_attempts"] < 2))
        if run["plan_attempts"] < 2:
            run["plan_attempts"] += 1
            fix = new_step("plan2", "plan", ps["bot"], fix_errors=verrors,
                           fix_sources=[[ps["id"], ps["result_path"]]] if ps.get("result_path") else [])
            run["steps"].append(fix)
            report["advanced"].append("%s:分工單不合格，派修正單" % run["run_id"])
            audit_run(f, "run-plan-invalid", run, errors=verrors[:5])
        else:
            ps["status"] = "failed"
            ps["plan_invalid"] = True
            ps["error"] = "分工單修正後仍不合格：" + "；".join(verrors[:5])
            report["failed"].append("%s/%s" % (run["run_id"], ps["id"]))
        return
    build_steps(run, items, note, gates)
    if added:
        audit_run(f, "run-require-added", run, added=added)
    run["items"] = items
    run["integrate_note"] = note
    report["advanced"].append("%s:分工單通過，共 %d 項" % (run["run_id"], len(items)))
    audit_run(f, "run-plan-ok", run, count=len(items))
    event(f, run, "plan", report, step_id=ps["id"], task_id=ps.get("task_id"), job_id=ps.get("job_id"),
          who=planner(run), title="%s 的分工（%d 項）" % ("主 CEO" if run["kind"] == "chief" else "PM", len(items)),
          text=plan_thinking(text if not errors else ""),
          data=dict(items=items, integrate=note, require_added=added or [], gates=gates))
    for g in gates:
        event(f, run, "gate_created", report, step_id=g["id"], who=planner(run), to=protocol.actor("boss", None),
              title="決策閘 %s（卡住 %s）" % (g["id"], "、".join(g["before"])), text=g["question"],
              data=dict(gate_id=g["id"], options=g["options"], before=g["before"], from_plan=True))


def plan_thinking(text):
    """The planner's own words before its last ```json block: the「想法」shown in the conversation thread."""
    blocks = list(JSON_BLOCK.finditer(text or ""))
    head = (text or "")[:blocks[-1].start()] if blocks else (text or "")
    return clip(head.strip(), 3000)


def build_steps(run, items, note, gates=()):
    ids = []
    for e in items:
        if run["kind"] == "team":
            run["steps"].append(new_step(e["id"], "item", e["bot"], e["depends_on"], task=e["task"],
                                         deliverable=e["deliverable"], acceptance=e["acceptance"]))
        else:
            kind, _, ident = e["to"].partition(":")
            if kind == "team":
                run["steps"].append(new_step(e["id"], "team", None, e["depends_on"], brief=e["brief"], team=ident))
            else:
                run["steps"].append(new_step(e["id"], "item", ident, e["depends_on"], brief=e["brief"]))
        ids.append(e["id"])
    for add in run["pending_adds"]:
        sid = make_added_step(run, add["to"], add["brief"], integrate=None, cross=add.get("cross_team", False))
        ids.append(sid)
    run["pending_adds"] = []
    pm = latest_plan_step(run)["bot"]
    for g in gates:  # WO1: decision gates written by the planner hold back the named items
        held = [step_by_id(run, sid) for sid in g["before"]]
        gate = new_step(g["id"], "gate", None, [], question=g["question"], options=g["options"], created_by=pm,
                        resolution=None)
        gate["status"] = "waiting"
        run["steps"].insert(min(run["steps"].index(st) for st in held), gate)
        for st in held:
            st["depends_on"].append(g["id"])
    run["steps"].append(new_step("integrate", "integrate", pm, ids))
    seen = [s["id"] for s in run["steps"]]
    if len(seen) != len(set(seen)):  # never two steps with one id: step_by_id would find the wrong one
        raise ValueError("步驟編號重複：%s" % sorted({x for x in seen if seen.count(x) > 1}))


def make_added_step(run, to, brief, integrate, cross=False):
    run["add_counter"] += 1
    sid = "add%d" % run["add_counter"]
    deps = [s["id"] for s in run["steps"] if s["type"] in ("item", "team") and s["status"] not in DONE_STEP]
    kind, _, ident = to.partition(":")
    if kind == "team":
        step = new_step(sid, "team", None, deps, brief=brief, team=ident)
    else:
        step = new_step(sid, "item", ident, deps, brief=brief)
    step["added"] = True
    step["cross_team"] = bool(cross)
    if integrate is None:
        run["steps"].append(step)
    else:
        run["steps"].insert(run["steps"].index(integrate), step)
        integrate["depends_on"].append(sid)
    return sid


def start_child(f, run, step, report, index):
    sources = dep_sources(run, step)
    child = create_run(f, "team", step["brief"], team=step["team"],
                       parent=dict(run_id=run["run_id"], step=step["id"]), inputs=sources,
                       deliver_dir=run.get("deliver_dir"))
    index[child["run_id"]] = child
    step.update(status="dispatched", child_run=child["run_id"],
                dispatched_at=f.now().isoformat(timespec="seconds"))
    audit_run(f, "run-child", run, step_id=step["id"], child_run=child["run_id"])
    event(f, run, "child_run", report, step_id=step["id"], who=planner(run),
          to=protocol.actor("pm", child["steps"][0]["bot"]),
          title="主 CEO → team:%s（步驟 %s）" % (step["team"], step["id"]), text=step["brief"],
          data=dict(child_run_id=child["run_id"], team=step["team"], inputs=[s[0] for s in sources]))
    report["advanced"].append("%s/%s:展開子 run %s" % (run["run_id"], step["id"], child["run_id"]))


def advance_roundtable(f, run, report):
    st = step_by_id(run, "roundtable")
    if st["status"] == "pending":
        st.update(status="running", started_at=time.time())
        save_run(f, run)  # write-ahead: subsequent ticks never POST again
        report.setdefault("roundtable_launches", []).append(run["run_id"])
        report["advanced"].append(run["run_id"] + ":圓桌背景啟動")
        return
    path = roundtable.result_path(run)
    if path.is_file():
        try:
            value = json.loads(path.read_bytes().decode("utf-8"))
            if not isinstance(value, dict) or value.get("run_id") != run["run_id"]:
                raise ValueError("圓桌回應不屬於此 run")
        except (OSError, ValueError) as exc:
            value = dict(ok=False, error="圓桌紀錄讀取失敗：" + type(exc).__name__)
    elif time.time() - st["started_at"] > roundtable.TIMEOUT + 60:
        value = dict(ok=False, error="圓桌背景程序逾時，未自動重試")
    else:
        return
    if not value.get("ok"):
        st.update(status="failed", error=value.get("error") or "圓桌失敗")
        event(f, run, "step_failed", report, step_id="roundtable", text=st["error"], data=dict(error=st["error"]))
        report["failed"].append(run["run_id"] + "/roundtable")
        pause(f, run, st["error"])
        return
    run["roundtable"] = dict(summary=value["summary"], path=str(path),
                              fusion_record_path=value.get("fusion_record_path") or rt_runtime.TEXT["missing_record"],
                              fusion_record_search=value.get("fusion_record_search"), parse_error=value.get("parse_error"),
                              conclusion=value["conclusion"])
    st.update(status="qc_pass", result_path=str(path))
    options = roundtable.ceo_options(value["conclusion"]["ceo_rank"], settings.load(f)["chief"]["allow_fable"])
    run["steps"].append(new_step("g_ceo", "gate", None, ["roundtable"], status="waiting",
                               question="請選主 CEO；Fable 會花點數。" if roundtable.FABLE_MODEL in options else "請選主 CEO。",
                               options=options + [rt_runtime.TEXT["reject"]], resolution=None, history=[]))
    event(f, run, "roundtable", report, step_id="roundtable", title="圓桌結論", data=run["roundtable"])
    event(f, run, "gate_created", report, step_id="g_ceo", title="選主 CEO",
          data=dict(gate_id="g_ceo", options=options, paid_models=[roundtable.FABLE_MODEL] if roundtable.FABLE_MODEL in options else []))
    report["advanced"].append(run["run_id"] + ":圓桌完成，等待選 CEO")


def advance(f, run, budget, report, index):
    """One step of progress for one run: refresh jobs, then do at most one action."""
    if run["status"] in TERMINAL_STATUS or blocked_by_ancestor(f, index, run):
        return
    rt = step_by_id(run, "roundtable")
    if rt and rt["status"] in ("pending", "running"):
        advance_roundtable(f, run, report)
        return
    child_pause = refresh(f, run)
    failed = [s for s in run["steps"] if s["status"] == "failed"]
    if failed:
        s = failed[0]
        pause(f, run, "步驟 %s 失敗（job_id %s）：%s" % (s["id"], s.get("job_id") or "無", s.get("error") or ""))
        report["paused"].append(run["run_id"])
        return
    if child_pause:
        pause(f, run, child_pause)
        report["paused"].append(run["run_id"])
        return
    if run.get("analyze") and run.get("analysis") is None:
        analyses = [s for s in run["steps"] if s["type"] == "analyze"]
        if analyses and analyses[-1]["status"] == "qc_pass":
            parse_analysis(f, run, analyses[-1], report)
            return
    ps = latest_plan_step(run)
    if run["items"] is None:
        if ps and ps["status"] == "qc_pass":
            parse_plan(f, run, report)
            return
    else:
        integ = step_by_id(run, "integrate")
        if integ["status"] == "qc_pass" and not (integ.get("result_path") and readable(integ["result_path"])):
            pause(f, run, "整合步驟已判通過，但最終成果讀不到：%s" % integ.get("result_path"))
            report["paused"].append(run["run_id"])
            return
        if integ["status"] == "qc_pass":
            run.update(status="done", final_result=integ["result_path"], pause_reason=None, pause_kind=None)
            audit_run(f, "run-done", run, final_result=integ["result_path"])
            event(f, run, "run_done", report, who=planner(run), title="run 完成",
                  text="最終成果：%s" % integ["result_path"], data=dict(final_result=integ["result_path"]))
            report["done"].append(run["run_id"])
            return
    held = blocked_by_ancestor(f, index, run)
    if held:
        report["blocked"].append("%s:上層 run %s 不是 running" % (run["run_id"], held))
        return
    for st in run["steps"]:
        if st["status"] != "pending" or st["type"] == "gate":  # a gate is never dispatched: it waits for gate-resolve
            continue
        if not all(step_by_id(run, d)["status"] in DONE_STEP for d in st["depends_on"] if step_by_id(run, d)):
            continue
        if st["type"] == "team":
            start_child(f, run, st, report, index)
            return
        if dispatch_task_step(f, run, st, budget, report, index):
            return


def save_quietly(f, run, report):
    """Save one run; a folder that cannot be written is reported for that run only."""
    run.pop("dirty", None)
    try:
        save_run(f, run)
    except Exception as exc:
        report["errors"].append("%s:存檔失敗 %s" % (run["run_id"], type(exc).__name__))


def tick(f):
    """Advance every running run once under the global run lock; at most one new task per call."""
    report = dict(busy=False, runs=0, dispatched=[], advanced=[], paused=[], failed=[], done=[], blocked=[], errors=[],
                  broken=[])
    root = runs_dir(f)
    lock = run_lock(f, timeout=0.05)
    try:
        lock.__enter__()
    except statestore.StateError as exc:
        if str(exc).startswith("LOCK_BUSY"):
            report["busy"] = True
            return report
        raise
    lock.timeout = 30
    try:
        budget = dict(new=1)
        everyone = load_all(f)
        index = {r["run_id"]: r for r in everyone}
        try:
            record_broken_runs(f, [(r["run_id"], r["pause_reason"]) for r in everyone if r.get("broken")])
        except Exception as exc:
            report["errors"].append("壞夾落檔失敗 %s" % type(exc).__name__)
        for run in everyone:
            rid = run["run_id"]
            if run.get("broken"):
                report["broken"].append("%s:%s" % (rid, run["pause_reason"]))
                continue
            if run["status"] != "running":
                continue
            report["runs"] += 1
            try:
                advance(f, run, budget, report, index)
            except Exception as exc:  # one broken run must not stop the others
                pause(f, run, "推進器內部錯誤：%s %s" % (type(exc).__name__, str(exc)[:120]))
                report["errors"].append("%s:%s" % (rid, type(exc).__name__))
            save_quietly(f, run, report)
        for run in index.values():  # runs the cap paused after they had already been visited
            if run.get("dirty"):
                save_quietly(f, run, report)
        if any(report[k] for k in ("dispatched", "advanced", "paused", "failed", "done", "errors")):
            line = json.dumps(dict(ts=f.now().isoformat(timespec="seconds"), **report), ensure_ascii=False) + "\n"
            with statestore.no_links(root / "_tick.log").open("ab") as handle:
                handle.write(line.encode("utf-8"))
    finally:
        lock.__exit__(None, None, None)
    for rid in report.pop("roundtable_launches", []):
        try:
            with run_lock(f):
                if load_run(f, rid)["status"] != "running":
                    continue
                roundtable.spawn(f, rid)  # launcher only; serialize cancellation with launch
        except Exception as exc:
            with run_lock(f):
                run = load_run(f, rid)
                if run["status"] in TERMINAL_STATUS:
                    continue
                st = step_by_id(run, "roundtable")
                st.update(status="failed", error="圓桌背景程序啟動失敗：" + type(exc).__name__)
                event(f, run, "step_failed", report, step_id="roundtable", text=st["error"], data=dict(error=st["error"]))
                pause(f, run, st["error"])
                save_run(f, run)
                report["failed"].append(rid + "/roundtable")
    # 主 CEO 會話鎖與任務鎖不得交叉；推送失敗只記錄，不影響既有推進。
    try:
        import chief
        chief.sync(f)
    except Exception as exc:
        report["errors"].append("主 CEO 事件推送失敗：%s" % type(exc).__name__)
    return report


# ---------------------------------------------------------------- verbs: start, list, view, control
def start(f, kind, request, team=None, require=None, attach=None, audit=None, analyze=None, deliver_dir=None, mode="direct", lineup=None):
    with run_lock(f):
        run = create_run(f, kind, request, team=team, require=require, attach=attach,
                         analyze=analyze, deliver_dir=deliver_dir, mode=mode, lineup=lineup)
        f.log_ceo("run-start", run_id=run["run_id"], kind=kind, team=team, require=run["require"],
                  request=request[:200], **(audit or {}))
    event(f, run, "run_start", who=protocol.actor("boss", (audit or {}).get("source") or "cli"), to=planner(run),
          title="Operator需求（%s）" % ("主 CEO 任務" if kind == "chief" else "團隊任務 team:%s" % team), text=request,
          data=dict(kind=kind, team=team, require=run["require"], attach=[Path(p).name for p in run["attach"]]))
    return run


def child_ids(run):
    return [s["child_run"] for s in run["steps"] if s.get("child_run")]


def isolation_children(index):
    """一次建立子樹索引；以 parent 為準，舊資料缺 parent 才採步驟的 child_run。"""
    parents = {}
    for rid, run in index.items():
        pid = (run.get("parent") or {}).get("run_id")
        if pid in index and pid != rid and not run.get("broken") and not index[pid].get("broken"):
            parents[rid] = pid
    for rid, run in index.items():
        if run.get("broken"):
            continue
        for st in run.get("steps", []):
            cid = st.get("child_run")
            if cid in index and cid != rid and not index[cid].get("broken"):
                parents.setdefault(cid, rid)
    children = {rid: [] for rid in index}
    for cid, pid in parents.items():
        children[pid].append(cid)
    return children


def needs_boss_index(f, index):
    """一次收集現役事項並快取問題檔；各根以 visited 走訪，循環與共用 task 都只算一次。"""
    children = isolation_children(index)
    local, task_counts = {}, {}
    for rid, run in index.items():
        detail = dict(confirms=0, gates=0, questions=0)
        tasks = set()
        if not run.get("broken") and run.get("status") not in TERMINAL_STATUS:
            for st in run.get("steps", []):
                if st.get("type") == "gate" and st.get("status") == "waiting":
                    detail["confirms" if st.get("id") == "g_confirm" else "gates"] += 1
                tid = st.get("task_id")
                if st.get("status") == "dispatched" and isinstance(tid, str) and tid:
                    tasks.add(tid)
            for tid in tasks:
                if tid not in task_counts:
                    try:
                        forge_json.check_task_id(f, tid)
                        task_counts[tid] = len(protocol.pending_questions(statestore.no_links(f.TASKS / tid)))
                    except (forge_json.Reject, statestore.StateError, OSError, ValueError, TypeError):
                        task_counts[tid] = 0
        local[rid] = (detail, tasks)
    totals = {}
    for root in index:
        detail = dict(confirms=0, gates=0, questions=0)
        if index[root].get("status") == "cancelled":
            totals[root] = detail
            continue
        visited, queue, tasks = {root}, [root], set()
        for rid in queue:
            own, current_tasks = local[rid]
            detail["confirms"] += own["confirms"]
            detail["gates"] += own["gates"]
            tasks.update(current_tasks)
            for cid in children[rid]:
                if cid not in visited:
                    visited.add(cid)
                    queue.append(cid)
        detail["questions"] = sum(task_counts[tid] for tid in tasks)
        totals[root] = detail
    return totals


def boss_attention(run, f=None, index=None, attention=None):
    """摘要與完整檢視共用欄位；批次呼叫傳入已算好的索引。"""
    if attention is None:
        if f is None:
            import forge as f
        if index is None:
            index = {r["run_id"]: r for r in load_all(f)}
        else:
            index = dict(index)
        index[run["run_id"]] = run
        attention = needs_boss_index(f, index)
    detail = dict(attention.get(run["run_id"], dict(confirms=0, gates=0, questions=0)))
    return dict(needs_boss=sum(detail.values()), needs_boss_detail=detail)


def summary(run, f=None, *, attention=None):
    return dict(run_id=run["run_id"], kind=run["kind"], team=run.get("team"), status=run["status"],
                dispatched=run["dispatched"], max_tasks=run["max_tasks"], created_at=run["created_at"],
                request=run["request"][:80], parent=(run.get("parent") or {}).get("run_id"),
                pause_reason=run.get("pause_reason"),
                **{k: run[k] for k in ("cancelled_at", "cancel_reason") if k in run},
                **boss_attention(run, f, attention=attention))


def list_runs(f, limit=50):
    runs = load_all(f)
    attention = needs_boss_index(f, {r["run_id"]: r for r in runs})
    return [summary(r, f, attention=attention) for r in reversed(runs)][:limit]


def run_view(f, run_id, depth=0, *, _index=None, _attention=None, _logistics=None):
    # 整棵展開共用一次後勤快照；僅計算 view，不寫回 run.json。
    if _logistics is None:
        health = forge_json.verb_health(f, None)
        _logistics = {k: health.get(k) for k in ("overall", "summary", "generated_at", "stale")}
        _logistics["anomalies"] = [r["id"] for r in health["anomalies"]]
        if "note" in health:
            _logistics["note"] = health["note"]
    if _index is None:
        run = load_run(f, run_id)
        _index = {r["run_id"]: r for r in load_all(f)}
        _index[run_id] = run
        _attention = needs_boss_index(f, _index)
    else:
        run = _index.get(run_id)
        if run is None or run.get("broken"):
            raise forge_json.Reject("NOT_FOUND", "查無可讀的 run " + run_id)
    steps = []
    for st in run["steps"]:
        view = {k: st.get(k) for k in ("id", "type", "bot", "task_id", "job_id", "status", "depends_on",
                                       "error", "result_path", "retries", "team", "added", "cross_team",
                                       "question", "options", "resolution")}
        view.update({k: st[k] for k in ("ignore_result", "cancelled_from_status") if k in st})
        view["attempts"] = st.get("attempts") if "attempts" in st else legacy_attempts(st)  # WO1 P4
        view["child_run_id"] = st.get("child_run")
        view["state"], view["qc_status"] = st.get("state"), st.get("qc_status")
        if st.get("execution"):
            view["execution"] = st["execution"]
        if st["status"] == "dispatched" and st["type"] != "team" and st.get("task_id"):
            live = job_view(f, st["task_id"])
            view["state"], view["qc_status"] = live["state"], live["qc_status"]
            execution = live.get("execution")
            if execution and execution.get("actual_executor"):
                view["execution"] = execution
        if st.get("child_run") and depth < 4:
            try:
                view["child"] = run_view(f, st["child_run"], depth + 1, _index=_index, _attention=_attention, _logistics=_logistics)
            except forge_json.Reject:
                view["child"] = None
        steps.append(view)
    return dict(run_id=run["run_id"], kind=run["kind"], team=run.get("team"), status=run["status"],
                pause_reason=run.get("pause_reason"), request=run["request"], require=run["require"],
                dispatched=run["dispatched"], max_tasks=run["max_tasks"], created_at=run["created_at"],
                parent=run.get("parent"), plan=dict(items=run["items"], integrate=run["integrate_note"]),
                final_result=run.get("final_result"), steps=steps, logistics=_logistics,
                **boss_attention(run, f, attention=_attention),
                **{k: run[k] for k in ("analysis", "deliver_dir", "confirmed_groups", "mode", "lineup", "roundtable", "chief_engine", "chief_model", "team_models", "cancelled_at", "cancel_reason", "ignore_results") if k in run})


ANCESTOR_PAUSE = "上層暫停"


def unpause_up(f, run):
    """Resume a run and every parent that paused only because of it."""
    run.update(status="running", pause_reason=None, pause_kind=None)
    parent = run.get("parent")
    if parent:
        up = load_run(f, parent["run_id"])
        if up["status"] == "paused" and (up.get("pause_reason") or "").startswith("子 run"):
            unpause_up(f, up)
            save_run(f, up)


def pause_down(f, run):
    """Operator pause on a run: every live descendant stops too, with reason 上層暫停 (own pauses are kept)."""
    for kid in descendants(f, {}, run):
        if kid["status"] in ("running",):
            kid.update(status="paused", pause_reason=ANCESTOR_PAUSE, pause_kind="ancestor")
            audit_run(f, "run-pause", kid, reason=ANCESTOR_PAUSE, kind="ancestor", from_run=run["run_id"])
            save_run(f, kid)


def resume_down(f, run):
    """Resume releases only the descendants that stopped because of an upper pause."""
    for kid in descendants(f, {}, run):
        if kid["status"] == "paused" and kid.get("pause_kind") == "ancestor":
            kid.update(status="running", pause_reason=None, pause_kind=None)
            audit_run(f, "run-resume", kid, from_run=run["run_id"])
            save_run(f, kid)


def cancel_tree(f, run, reason, audit):
    """Caller holds run_lock. Preflight both parent and step links before mutation.

    A retry repairs an interrupted cascade, preserving the original reason/time.
    Completed/failed descendants retain their final outcomes.
    """
    reason = forge_json.check_text("reason", reason, 2000, multiline=True)
    index = {r["run_id"]: r for r in load_all(f)}
    index[run["run_id"]] = run
    children = isolation_children(index)
    seen, queue = {run["run_id"]}, [run["run_id"]]
    for rid in queue:
        current = index[rid]
        for cid in child_ids(current):
            if cid not in index or index[cid].get("broken"):
                load_run(f, cid)  # refuse unreadable descendants before any writes
                raise forge_json.Reject("BAD_STATE", CANCEL_TEXT["incomplete_tree"], run_id=cid)
        for cid in children[rid]:
            if cid not in seen:
                seen.add(cid)
                queue.append(cid)
    at = run.get("cancelled_at") or f.now().isoformat(timespec="seconds")
    reason = run.get("cancel_reason") or reason.strip()
    changed, preserved = [], []
    for rid in queue:
        current = index[rid]
        if current["status"] in ("done", "failed"):
            preserved.append(rid)
            continue
        if current["status"] != "cancelled":
            boundary = max((e.get("seq", 0) for e in protocol.read_timeline(f, run_id=rid, limit=None)), default=0)
            current.update(status="cancelled", cancelled_at=at, cancel_reason=reason,
                           cancelled_timeline_seq=boundary,
                           cancelled_by_run=run["run_id"], ignore_results=True, pause_reason=None, pause_kind=None)
            for st in current["steps"]:
                if st["status"] in ("pending", "waiting", "running", "dispatched"):
                    previous = st["status"]
                    st.update(status="cancelled", cancelled_from_status=previous, cancelled_at=at)
                    if previous in ("dispatched", "running"):
                        st["ignore_result"] = True
                        for att in st.get("attempts", []):
                            if att.get("outcome") in ("running", "waiting", "submitting", "unknown"):
                                att.update(ignore_result=True, cancelled_at=at)
            save_run(f, current)
            changed.append(rid)
        existing = protocol.read_timeline(f, run_id=rid, limit=None)
        for st in current["steps"]:
            if st.get("ignore_result") and not any(e["type"] == "run_result_ignored" and
                    e.get("run_id") == rid and e.get("step_id") == st["id"] for e in existing):
                protocol.append_event(f, "run_result_ignored", run_id=rid, step_id=st["id"],
                    task_id=st.get("task_id"), job_id=st.get("job_id"), title=CANCEL_TEXT["ignored"],
                    data=dict(ignore_result=True, force_stopped=False, cancel_reason=current["cancel_reason"]))
        if not any(e["type"] == "run_cancelled" and e.get("run_id") == rid for e in existing):
            protocol.append_event(f, "run_cancelled", run_id=rid,
                who=protocol.actor("boss", (audit or {}).get("source") or "cli"),
                title=CANCEL_TEXT["cancelled"], text=current["cancel_reason"],
                data=dict(cancelled_at=current["cancelled_at"], cancel_reason=current["cancel_reason"],
                          cancelled_by_run=current["cancelled_by_run"], ignore_results=True))
    f.log_ceo("run-control", run_id=run["run_id"], action_name="cancel", reason=reason,
              cancelled_runs=queue, **(audit or {}))
    return dict(run_id=run["run_id"], status="cancelled", cancelled_at=at, cancel_reason=reason,
                cancelled_runs=[rid for rid in queue if rid not in preserved], preserved_runs=preserved,
                already_cancelled=not changed)


def ignores_result_event(run, ev):
    """Keep historical events; ignore worker updates arriving after the cancellation boundary."""
    if not run or run.get("status") != "cancelled":
        return False
    kind = ev.get("kind") or ev.get("type")
    if kind not in ("worker_done", "step_completed", "analysis", "plan", "execution_changed", "question",
                    "gate_created", "run_paused", "run_done", "step_failed"):
        return False
    # The timeline reader retains the original seq in raw events; projections use timeline_seq below.
    seq, boundary = ev.get("timeline_seq", ev.get("seq", 0)), run.get("cancelled_timeline_seq", 0)
    if type(seq) is not int or type(boundary) is not int:
        return True  # malformed worker updates cannot be adopted after cancellation
    return seq > boundary


def control(f, run_id, action, step_id=None, to=None, brief=None, audit=None, confirm=None, reason=None):
    with run_lock(f):
        run = load_run(f, run_id)
        if action == "cancel" and run["status"] not in ("done", "failed"):
            return cancel_tree(f, run, reason if reason is not None else brief, audit)
        if run["status"] in TERMINAL_STATUS or any(up["status"] == "cancelled" for up in ancestors(f, {}, run)):
            raise forge_json.Reject("BAD_STATE", CANCEL_TEXT["terminal"])
        extra = {}
        if action == "pause":
            if run["status"] != "paused":
                run.update(status="paused", pause_reason="Operator手動暫停", pause_kind="boss")
            pause_down(f, run)
        elif action == "resume":
            unpause_up(f, run)
            resume_down(f, run)
        elif action in ("skip", "retry"):
            st = step_by_id(run, step_id) if step_id else None
            if st is None:
                raise forge_json.Reject("BAD_ARG", "找不到步驟 %s" % step_id)
            if st["type"] == "roundtable":
                raise forge_json.Reject("BAD_STATE", "圓桌單次執行，不可略過或重派；請建立新任務")
            if action == "skip":
                if st["type"] in ("analyze", "plan", "integrate") or st["status"] not in ("pending", "failed"):
                    raise forge_json.Reject("BAD_STATE", "只能略過還沒派或已失敗的隊員項目", run_id=run_id)
                st["status"] = "skipped"
            else:
                if st["status"] != "failed":
                    raise forge_json.Reject("BAD_STATE", "只有失敗的步驟可以重派", run_id=run_id)
                if st["retries"] >= 1:
                    raise forge_json.Reject("RETRY_LIMIT", "每個步驟最多重派 1 次", run_id=run_id)
                if st["type"] == "gate":  # a rejected gate is reopened (waits for a new decision), never dispatched
                    st["history"].append(dict(resolution=st.get("resolution"), error=st["error"]))
                    st.update(status="waiting", resolution=None, error=None, retries=st["retries"] + 1)
                else:
                    last = (attempts_of(st) or [None])[-1]
                    if (last or {}).get("outcome") == "submitting":
                        raise forge_json.Reject("SUBMIT_PENDING", "步驟 %s 的送單還在補對 8791 工單，不能重派" % step_id,
                                                run_id=run_id)
                    if (last or {}).get("outcome") == "unknown" and confirm != "UNKNOWN_CHECKED":
                        raise forge_json.Reject("UNKNOWN_SUBMIT_UNCHECKED", "步驟 %s 上一次送單結果不明（%s），可能已在 8791"
                                                "；查過確定沒收到才重派" % (step_id, last.get("task_id")), run_id=run_id)
                    st["history"].append(dict(task_id=st["task_id"], job_id=st["job_id"], error=st["error"]))
                    st.update(status="pending", task_id=None, job_id=None, error=None, state=None,
                              qc_status=None, retries=st["retries"] + 1)
                    st["retry_of"] = (last or {}).get("attempt_id")
                    extra["retry_of"] = st["retry_of"]
                st.pop("plan_invalid", None)
            if run["status"] == "paused" and run.get("pause_kind") not in ("boss", "ancestor"):
                unpause_up(f, run)
            extra["step"] = step_id
        elif action == "approve":
            # 人工判通過: the operator judges a failed step good enough (QC said no). Recorded, never silent.
            st = step_by_id(run, step_id) if step_id else None
            if st is None:
                raise forge_json.Reject("BAD_ARG", "找不到步驟 %s" % step_id, run_id=run_id)
            if st["status"] != "failed" or st["type"] in ("gate", "team", "roundtable"):
                raise forge_json.Reject("BAD_STATE", "只有失敗的隊員／排單／整合步驟可以人工判通過（閘用 gate-resolve）",
                                        run_id=run_id)
            if not isinstance(brief, str) or not brief.strip():
                raise forge_json.Reject("BAD_ARG", "人工判通過要寫理由（brief）", run_id=run_id)
            result_path = st.get("result_path")
            if not result_path and st.get("task_id"):
                result_path = protocol.task_ref(f.TASKS / st["task_id"]).get("result_path")
            if not result_path or not readable(result_path):
                raise forge_json.Reject("BAD_STATE", "這一步沒有讀得到的結果檔可交給下一步，不能人工判通過（%s）"
                                        % result_path, run_id=run_id)
            by = (audit or {}).get("source") or "cli"
            st.update(status="qc_pass", result_path=result_path, error=None,
                      manual_pass=dict(by=by, reason=brief.strip()[:2000], at=f.now().isoformat(timespec="seconds"),
                                       previous_error=st.get("error")))
            att = current_attempt(st) if "attempts" in st else None
            if att is not None:
                att.update(outcome="succeeded", manual_pass=True)
            if st["type"] == "plan":
                run["items"] = None  # the next tick parses the plan from its result file as usual
            if run["status"] == "paused" and run.get("pause_kind") not in ("boss", "ancestor"):
                unpause_up(f, run)
            extra["step"] = step_id
        elif action == "add":
            cfg = teams_config(f)
            problem = parse_target(to, cfg, all_bot_ids(f))
            if problem:
                raise forge_json.Reject("BAD_ARG", problem)
            if run["kind"] == "team" and not to.startswith("bot:"):
                raise forge_json.Reject("BAD_ARG", "團隊 run 只能加派 bot")
            cross = bool(run["kind"] == "team" and to.partition(":")[2] not in team_allowed_bots(
                cfg, team_of(cfg, run["team"])))
            extra["cross_team"] = cross
            integ = step_by_id(run, "integrate")
            if integ is None:
                run["pending_adds"].append(dict(to=to, brief=brief, cross_team=cross))
                extra["queued"] = True
            else:
                if integ["status"] != "pending":
                    raise forge_json.Reject("BAD_STATE", "整合步驟已派出，不能再加派")
                extra["step"] = make_added_step(run, to, brief, integ, cross)
        else:
            raise forge_json.Reject("BAD_ARG", CANCEL_TEXT["actions"])
        extra_audit = dict(cross_team=extra["cross_team"]) if "cross_team" in extra else {}
        f.log_ceo("run-control", run_id=run_id, action_name=action, step=step_id, to=to,
                  brief=(brief or "")[:200], **extra_audit, **(audit or {}))
        save_run(f, run)
    names = dict(pause="暫停", resume="繼續", skip="略過", retry="重派", add="加派", approve="人工判通過")
    event(f, run, "run_control", step_id=extra.get("step") if isinstance(extra.get("step"), str) else step_id,
          who=protocol.actor("boss", (audit or {}).get("source") or "cli"),
          title="Operator操作：%s%s" % (names.get(action, action), " 步驟 %s" % step_id if step_id else ""),
          text=brief or "", data=dict(action=action, to=to, **{k: v for k, v in extra.items() if k != "step"}))
    return dict(run_id=run_id, status=run["status"], **extra)


def find_task_owner(f, task_id):
    """(run_id, step_id) of the run step that sent task_id (current task, history or attempts), or None. Read-only;
    covers runs written before WO1 whose job_ref has no run_id."""
    for run in load_all(f):
        for st in run.get("steps") or []:
            ids = {st.get("task_id")} | {h.get("task_id") for h in st.get("history") or []} | {
                a.get("task_id") for a in st.get("attempts") or []}
            if task_id in ids:
                return run["run_id"], st["id"]
    return None


# ---------------------------------------------------------------- WO1: decision gates
def gate_create(f, run_id, question, options=None, before=None, gate_id=None, by=None, audit=None, retry_request=None):
    """Add a gate step that blocks the named downstream steps until gate_resolve (DECISIONS WO1 P2)."""
    if gate_id in ("g_confirm", "g_ceo"):
        raise forge_json.Reject("BAD_ARG", "%s 是系統保留名（g_confirm＝分析確認、g_ceo＝選主 CEO）" % gate_id)
    question = forge_json.check_text("question", question, protocol.QUESTION_MAX, multiline=True)
    options = protocol.check_options(options)
    by = protocol.check_by(by)
    if before is not None and (not isinstance(before, list) or not all(isinstance(x, str) for x in before)
                               or len(before) > MAX_ITEMS + 4):
        raise forge_json.Reject("BAD_ARG", "before 要是步驟編號的字串陣列")
    if gate_id is not None and (not isinstance(gate_id, str) or not GATE_ID_RE.fullmatch(gate_id)):
        raise forge_json.Reject("BAD_ARG", "閘編號要是 g 加數字（g1、g2…）")
    with run_lock(f):
        run = load_run(f, run_id)
        if run["status"] == "cancelled" or any(up["status"] == "cancelled" for up in ancestors(f, {}, run)):
            raise forge_json.Reject("BAD_STATE", CANCEL_TEXT["terminal"], run_id=run_id)
        mine = [s for s in run["steps"] if retry_request and s.get("type") == "gate"
                and s.get("retry_request") == retry_request]
        if mine:  # interrupted before the receipt: the gate is already there
            g = mine[0]
            f.log_ceo("gate-create", run_id=run_id, gate=g["id"], recovered=True, **(audit or {}))
            return dict(ok=True, run_id=run_id, gate=g["id"], before=[s["id"] for s in run["steps"]
                                                                      if g["id"] in s["depends_on"]], status=g["status"])
        if run["status"] in TERMINAL_STATUS:
            raise forge_json.Reject("BAD_STATE", "這個 run 已完成，不能再加閘", run_id=run_id)
        ids = {s["id"] for s in run["steps"]} | {"g_confirm"}
        if gate_id is None:
            n = 1
            while "g%d" % n in ids:
                n += 1
            gate_id = "g%d" % n
        elif gate_id in ids:
            raise forge_json.Reject("BAD_ARG", "步驟編號 %s 已經有了" % gate_id, run_id=run_id)
        targets = list(dict.fromkeys(before)) if before else (["integrate"] if "integrate" in ids else [])
        if not targets:
            raise forge_json.Reject("NO_DOWNSTREAM", "分工單還沒通過，沒有可卡的下游步驟；請用 before 指名或等分工單通過",
                                    run_id=run_id)
        steps = []
        for sid in targets:
            st = step_by_id(run, sid)
            if st is None:
                raise forge_json.Reject("BAD_ARG", "找不到步驟 %s" % sid, run_id=run_id)
            if st["status"] != "pending" or st["type"] == "gate":
                raise forge_json.Reject("BAD_STATE", "步驟 %s 已經%s，閘卡不住" % (sid, st["status"]), run_id=run_id)
            steps.append(st)
        gate = new_step(gate_id, "gate", None, [], question=question, options=options, created_by=by,
                        created_at=f.now().isoformat(timespec="seconds"), resolution=None, retry_request=retry_request)
        gate["status"] = "waiting"
        run["steps"].insert(min(run["steps"].index(st) for st in steps), gate)
        for st in steps:
            st["depends_on"].append(gate_id)
        f.log_ceo("gate-create", run_id=run_id, gate=gate_id, before=targets, by_whom=by, **(audit or {}))
        save_run(f, run)
    event(f, run, "gate_created", step_id=gate_id, who=protocol.actor("boss" if by == "boss" else "ceo", by),
          to=protocol.actor("boss", None), title="決策閘 %s（卡住 %s）" % (gate_id, "、".join(targets)),
          text=question, data=dict(gate_id=gate_id, options=options, before=targets))
    return dict(ok=True, run_id=run_id, gate=gate_id, before=targets, status="waiting")


def gate_resolve(f, run_id, gate_id, decision, answer=None, by=None, audit=None, retry_request=None,
                 groups=UNSET, deliver_dir=UNSET, ceo_model=UNSET, team_models=UNSET):
    if decision not in ("approve", "reject"):
        raise forge_json.Reject("BAD_ARG", "decision 只准 approve 或 reject")
    if answer is not None and answer != "":
        answer = forge_json.check_text("answer", answer, protocol.ANSWER_MAX, multiline=True)
    else:
        answer = None
    by = protocol.check_by(by)
    if gate_id != "g_confirm" and (groups is not UNSET or deliver_dir is not UNSET or team_models is not UNSET):
        raise forge_json.Reject("BAD_ARG", "groups／deliver_dir／team_models 只用於 g_confirm")
    if gate_id != "g_ceo" and ceo_model is not UNSET:
        raise forge_json.Reject("BAD_ARG", "ceo_model 只用於 g_ceo")
    if deliver_dir is not UNSET:
        deliver_dir = validate_deliver_dir(deliver_dir)
    with run_lock(f):
        run = load_run(f, run_id)
        st = step_by_id(run, gate_id) if isinstance(gate_id, str) else None
        if st is None or st["type"] != "gate":
            raise forge_json.Reject("NOT_FOUND", "查無決策閘 %s" % gate_id, run_id=run_id)
        mine = (st.get("resolution") or {}).get("retry_request") == retry_request and retry_request
        if run["status"] in ("cancelled", "failed") or any(up["status"] == "cancelled" for up in ancestors(f, {}, run)):
            raise forge_json.Reject("BAD_STATE", CANCEL_TEXT["terminal"], run_id=run_id)
        if run["status"] == "done" and not mine and not any(
                (h.get("resolution") or {}).get("retry_request") == retry_request
                for h in st.get("history") or [] if retry_request):
            raise forge_json.Reject("BAD_STATE", "這個 run 已完成", run_id=run_id)
        res = st.get("resolution") or {}
        if st["status"] != "waiting" and retry_request and res.get("retry_request") == retry_request:
            f.log_ceo("gate-resolve", run_id=run_id, gate=gate_id, recovered=True, **(audit or {}))
            return dict(ok=True, run_id=run_id, gate=gate_id, decision=res.get("decision"), status=st["status"])
        old_rounds = [h.get("resolution") or {} for h in st.get("history") or []]
        if retry_request and any(r.get("retry_request") == retry_request for r in old_rounds):
            # decided in an earlier round that was reopened since: never act on the new round
            past = next(r for r in old_rounds if r.get("retry_request") == retry_request)
            f.log_ceo("gate-resolve", run_id=run_id, gate=gate_id, recovered=True, superseded=True, **(audit or {}))
            return dict(ok=True, run_id=run_id, gate=gate_id, decision=past.get("decision"), status=st["status"],
                        superseded=True)
        if st["status"] != "waiting":
            raise forge_json.Reject("GATE_ALREADY_RESOLVED", "決策閘 %s 已經決定過（%s）" % (gate_id, st["status"]),
                                    run_id=run_id, gate=gate_id, resolution=st.get("resolution"))
        confirmed_data = None
        chosen = None
        if gate_id == "g_ceo" and decision == "approve":
            allowed = roundtable.ceo_options([], settings.load(f)["chief"]["allow_fable"])
            if ceo_model not in st.get("options", []) or ceo_model not in allowed:
                raise forge_json.Reject("BAD_ARG", "ceo_model 必須在可選 CEO 型號內")
            chosen = dict(chief_engine=roundtable.engine_for(ceo_model), chief_model=ceo_model)
            run.update(chosen)
            if step_by_id(run, "analyze") is None:
                run["steps"].append(new_step("analyze", "analyze", chief_bot(teams_config(f)), ["g_ceo"]))
        if gate_id == "g_confirm":
            analysis = run.get("analysis")
            if not isinstance(analysis, dict):
                raise forge_json.Reject("BAD_STATE", "這個 run 沒有可確認的分析")
            suggested = [row["team"] for row in analysis["groups"]]
            confirmed = normalize_groups(suggested if groups is UNSET else groups, teams_config(f), all_bot_ids(f))
            if decision == "approve":
                suggested_models = {k: v for k, v in (analysis.get("team_models") or {}).items() if k in confirmed}
                run["team_models"] = complete_team_models(suggested_models if team_models is UNSET else team_models, confirmed, f=f)
                run["require"] = confirmed
                run["confirmed_groups"] = list(confirmed)
                run["deliver_dir"] = deliver_dir if deliver_dir is not UNSET else (
                    run.get("deliver_dir") or analysis.get("deliver_dir") or default_deliver_dir(run_id, f))
                confirmed_data = dict(groups=confirmed, removed=[g for g in suggested if g not in confirmed],
                                      added=[g for g in confirmed if g not in suggested],
                                      deliver_dir=run["deliver_dir"], answer=answer, team_models=run["team_models"])
                if step_by_id(run, "plan") is None:
                    run["steps"].append(new_step("plan", "plan", chief_bot(teams_config(f)), ["g_confirm"]))
        st["resolution"] = dict(decision=decision, answer=answer, by=by, at=f.now().isoformat(timespec="seconds"),
                                retry_request=retry_request, **({"ceo_model": ceo_model} if chosen else {}))
        if decision == "approve":
            st.update(status="qc_pass", error=None)
        else:
            st.update(status="failed", error="決策閘 %s 被駁回（%s）：%s" % (gate_id, by, answer or "未附理由"))
        f.log_ceo("gate-resolve", run_id=run_id, gate=gate_id, decision=decision, by_whom=by, **(audit or {}))
        save_run(f, run)
    event(f, run, "gate_resolved", step_id=gate_id, who=protocol.actor("boss" if by == "boss" else "ceo", by),
          title="決策閘 %s：%s" % (gate_id, "放行" if decision == "approve" else rt_runtime.TEXT["reject"]), text=answer or "",
          data=dict(gate_id=gate_id, decision=decision, question=st.get("question")))
    if chosen:
        event(f, run, "ceo_chosen", step_id=gate_id, title="Operator已選 CEO", data=chosen, retry_request=retry_request)
    if confirmed_data is not None:
        event(f, run, "analysis_confirmed", step_id=gate_id,
              who=protocol.actor("boss" if by == "boss" else "ceo", by),
              title="Operator已確認分析", data=confirmed_data, retry_request=retry_request)
    return dict(ok=True, run_id=run_id, gate=gate_id, decision=decision, status=st["status"])


# ---------------------------------------------------------------- WO1: protocol view (status --json)
def step_pstatus(run, st, pending_questions=()):
    """DECISIONS WO1 P3: protocol status from the stored status (which stays as it was)."""
    raw = st["status"]
    if raw == "cancelled":
        return "cancelled"
    if raw in DONE_STEP:
        return "completed"
    if raw == "failed":
        return "failed"
    if raw == "waiting":
        return "waiting"
    if raw == "running" and st.get("type") == "roundtable":
        return "dispatched"
    if raw == "dispatched":
        return "waiting" if pending_questions else "dispatched"
    if run["status"] != "running":
        return "blocked"
    deps = [step_by_id(run, d) for d in st["depends_on"]]
    if any(d is not None and (d["status"] == "failed" or (d["type"] == "gate" and d["status"] == "waiting"))
           for d in deps):
        return "blocked"
    if all(d is None or d["status"] in DONE_STEP for d in deps):
        return "ready" if run["status"] == "running" else "blocked"
    return "pending"


def protocol_view(f, run_id, depth=0):
    """Read-only task tree for status --json: no write, no lock, no network (job files are read like judge does)."""
    run = load_run(f, run_id)
    index = {run_id: run}
    steps, counts = [], {}
    for st in run["steps"]:
        attempts = [dict(a) for a in (st.get("attempts") if "attempts" in st else legacy_attempts(st))]
        pending, closure, live = [], None, None
        if st.get("task_id") and st["type"] not in ("team", "gate") and not st.get("ignore_result"):
            tdir = f.TASKS / st["task_id"]
            try:
                pending = protocol.pending_questions(statestore.no_links(tdir)) if tdir.is_dir() and run["status"] != "cancelled" else []
            except statestore.StateError:
                pending = []
            if st["status"] == "dispatched":
                live = job_view(f, st["task_id"])
                closure = live.get("closure")
            elif tdir.is_dir():
                text = protocol._read_or_empty(st["result_path"]) if st.get("result_path") else ""
                closure = protocol.closure_for(f, st["task_id"], protocol.task_ref(tdir), text or None)
            for att in attempts:
                if att.get("task_id") == st["task_id"] and live is not None:
                    att["live_state"], att["live_qc_status"] = live["state"], live["qc_status"]
                    if pending:
                        att["outcome"] = "waiting"
        status = step_pstatus(run, st, pending)
        counts[status] = counts.get(status, 0) + 1
        view = dict(id=st["id"], type=st["type"], bot=st.get("bot"), team=st.get("team"), status=status,
                    raw_status=st["status"], skipped=st["status"] == "skipped", depends_on=list(st["depends_on"]),
                    ignore_result=st.get("ignore_result", False),
                    unmet=[d for d in st["depends_on"] if (step_by_id(run, d) or {}).get("status") not in DONE_STEP],
                    task_id=st.get("task_id"), job_id=st.get("job_id"), error=st.get("error"),
                    result_path=st.get("result_path"), retries=st.get("retries", 0), attempts=attempts,
                    current_attempt=(attempts[-1]["attempt_id"] if attempts else None),
                    pending_questions=[dict(question_id=q["question_id"], question=q["question"],
                                            options=q.get("options") or [], asked_at=q.get("asked_at"))
                                       for q in pending],
                    closure=closure, child_run_id=st.get("child_run"), retry_of=st.get("retry_of"))
        if st["type"] == "gate":
            view["gate"] = dict(question=st.get("question"), options=st.get("options") or [],
                                resolution=st.get("resolution"), created_by=st.get("created_by"),
                                created_at=st.get("created_at"))
        if st.get("child_run") and depth < 4:
            try:
                view["child"] = protocol_view(f, st["child_run"], depth + 1)
            except forge_json.Reject:
                view["child"] = None
        steps.append(view)
    try:
        tree_total, cap = tree_dispatched(f, index, run), tree_cap(f, index, run)
    except Exception:  # noqa: BLE001 - a broken relative must not hide this run
        tree_total, cap = run["dispatched"], run["max_tasks"]
    return dict(run_id=run["run_id"], kind=run["kind"], team=run.get("team"), status=run["status"],
                pause_reason=run.get("pause_reason"), request=run["request"], created_at=run["created_at"],
                parent=run.get("parent"), root_run_id=protocol.root_run_id(f, run_id),
                dispatched=run["dispatched"], tree_dispatched=tree_total, max_tasks=cap,
                final_result=run.get("final_result"), counts=counts,
                cancelled_at=run.get("cancelled_at"), cancel_reason=run.get("cancel_reason"),
                timeline=str(protocol.timeline_file(f, run_id=run_id)), steps=steps)


def protocol_overview(f, limit=20):
    """Recent runs plus recent single tasks (those not belonging to a run). Read-only."""
    loaded = load_all(f)
    attention = needs_boss_index(f, {r["run_id"]: r for r in loaded})
    runs = [dict(summary(r, f, attention=attention),
                 root_run_id=r.get("root_run_id") or protocol.root_run_id(f, r["run_id"]))
            for r in reversed(loaded) if not r.get("broken")][:limit]
    tasks = []
    for tid in forge_json.task_ids(f)[:limit * 3]:
        ref = protocol.task_ref(f.TASKS / tid)
        if ref.get("run_id"):
            continue
        row, _, _ = forge_json.judge(f, tid)
        tasks.append(dict(task_id=tid, bot_id=row["bot_id"], job_id=row["job_id"], state=row["state"],
                          retry_of=ref.get("retry_of")))
        if len(tasks) >= limit:
            break
    return dict(runs=runs, tasks=tasks)
