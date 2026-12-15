"""Read-only quota warnings and actual execution evidence for run-scoped choices."""
from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime
from pathlib import Path

import fusion_client
import statestore

TEXT = dict(default_lineup="深度", reject="駁回", missing_record="查無",
            quota_top="部分引擎用量已達換家門檻，實際執行模型可能調整。",
            quota_week="本週用量已達 {percent:g}%，可能改由 {backup} 執行",
            quota_window="{window}用量已達 {percent:g}%，可能改由 {backup} 執行",
            special_members="只套用 Claude／Codex 成員；特殊引擎維持原設定",
            switched="{target}這步改由 {engine} 執行（原因：{reason}）",
            worker="實際執行引擎可能與卡片不同，屬正常額度換家，不必因此停下提問；請依任務內容繼續執行。")
ENGINE_NAMES = {"claude": "Claude", "codex": "GPT"}


def read_object(path):
    try:
        value = json.loads(statestore.no_links(Path(path)).read_bytes().decode("utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, statestore.StateError):
        return {}


def epoch(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if isinstance(value, str) else float(value)
    except (ValueError, TypeError, OverflowError):
        return None


def quota_warnings(f, models):
    """Use the same monitor file and settings as dispatch; never substitute demo quota."""
    import settings
    path = Path(os.environ.get("BOTFORGE_QUOTA_FILE") or os.environ.get("MYBOTS_QUOTA_PATH") or
                (Path(os.environ.get("MYBOTS_MONITOR_OUT") or
                      (Path(getattr(f, "LIVE_ROOT", Path(f.BOTS).parent / "reports")) / "monitor")) / "quota.json"))
    data = read_object(path)
    cfg = settings.load(f)["quota"]
    now = time.time()
    warnings = {}
    for target, choice in models.items():
        engine = choice.get("engine")
        if engine not in ENGINE_NAMES:
            continue
        entries = data.get("engines") or {}
        entry = entries.get(engine, {}) if isinstance(entries, dict) else {}
        if not isinstance(entry, dict):
            continue
        at = epoch(entry.get("source_at_epoch") or entry.get("source_at"))
        if at is None or not 0 <= now - at <= cfg["max_age_hours"] * 3600:
            continue
        windows = entry.get("windows") or []
        eligible = []
        for w in windows if isinstance(windows, list) else []:
            if not isinstance(w, dict):
                continue
            pct = w.get("used_percent")
            reset = epoch(w.get("resets_at_epoch") or w.get("resets_at"))
            if (type(pct) not in (float, int) or not math.isfinite(pct) or
                    pct < cfg["switch_at_percent"] or w.get("reset_passed") or (reset is not None and reset <= now)):
                continue
            eligible.append(w)
        if not eligible:
            continue
        w = max(eligible, key=lambda w: w["used_percent"])
        backup = "codex" if engine == "claude" else "claude"
        weekly = w.get("window_minutes") == 10080 or str(w.get("id", "")).startswith("seven_day")
        template = TEXT["quota_week" if weekly else "quota_window"]
        warnings[target] = dict(engine=engine, used_percent=w["used_percent"], backup_engine=backup,
                                window=w.get("id"), source_path=str(path),
                                text=template.format(percent=w["used_percent"], backup=ENGINE_NAMES[backup],
                                                     window=w.get("label") or w.get("id") or "額度窗"))
    return warnings


def execution(ref, progress=None):
    """Preserve the assignment; expose separate actual fields from 8791 files/receipts."""
    out = dict(requested_executor=ref.get("executor"), requested_model=ref.get("model"),
               actual_executor=None, actual_model=None, quota_switch=None, source=None, changed=False)
    jid = ref.get("job_id")
    if not isinstance(jid, str) or not fusion_client.JOB_RE.fullmatch(jid):
        return out
    job = read_object(fusion_client.job_path(jid, ".job.json"))
    if job.get("job_id", jid) != jid:
        job = {}
    if progress is None:
        try:
            progress = fusion_client.job_progress(jid)
        except fusion_client.FusionError:
            progress = {}
    progress = progress if isinstance(progress, dict) and progress.get("job_id", jid) == jid else {}
    receipt = read_object(progress["qc_receipt_path"]) if progress.get("qc_receipt_path") else {}
    if receipt.get("job_id") != jid:
        receipt = {}
    for source, value in (("job", job), ("progress", progress), ("receipt", receipt)):
        if isinstance(value.get("executor"), str):
            out.update(actual_executor=value["executor"], actual_model=value.get("model"), source=source)
    switch = progress.get("quota_switch") or job.get("quota_switch") or receipt.get("quota_switch")
    if isinstance(switch, dict) and switch.get("to_executor") in ENGINE_NAMES:
        out.update(actual_executor=switch["to_executor"], actual_model=switch.get("to_model") or out["actual_model"],
                   quota_switch=switch, source="quota_switch")
    # A receipt often omits model; retain the actual job model only when its engine agrees.
    if not out["actual_model"] and out["actual_executor"] == job.get("executor"):
        out["actual_model"] = job.get("model")
    out["changed"] = bool(out["actual_executor"] and (
        out["actual_executor"] != out["requested_executor"] or
        (out["actual_model"] and out["actual_model"] != out["requested_model"])))
    return out


def run_executions(f, run, seen=None):
    """Read current and completed steps, including child teams, for the task page."""
    seen = set() if seen is None else seen
    if run.get("run_id") in seen:
        return []
    seen.add(run.get("run_id"))
    rows = []
    for step in run.get("steps", []):
        tid = step.get("task_id")
        if tid:
            # IDs were validated at creation; keep this reader inside the task root too.
            folder = Path(f.TASKS) / tid
            if folder.parent == Path(f.TASKS):
                value = execution(read_object(folder / "job_ref.json"))
                if value["actual_executor"]:
                    rows.append(dict(run_id=run["run_id"], step_id=step["id"], bot=step.get("bot"), **value))
        child = step.get("child_run")
        if child:
            folder = Path(f.BOTS).parent / "runs" / child
            if folder.parent == Path(f.BOTS).parent / "runs":
                rows.extend(run_executions(f, read_object(folder / "run.json"), seen))
    return rows
