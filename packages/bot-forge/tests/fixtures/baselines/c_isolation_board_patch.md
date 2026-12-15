# Board patch (frozen baseline)

The helper below is compiled as-is by tests/test_c_isolation.py.

```python
OWNER_FIELDS = {
    "run_start": ("kind", "team", "require", "attach"),
    "plan": ("items", "integrate"),
    "analysis": ("analysis",),
    "analysis_confirmed": ("groups", "removed", "added", "deliver_dir", "answer"),
    "gate_created": ("gate_id", "question", "options", "before", "from_plan"),
    "gate_resolved": ("gate_id", "decision", "question", "answer"),
    "child_run": ("child_run_id", "team", "inputs"),
    "question": ("question_id", "question", "options", "answer"),
    "reply": ("question_id", "question", "options", "answer"),
    "worker_done": ("outcome", "summary", "result_path", "revision"),
    "step_failed": ("reason", "error", "errors", "step"),
    "run_done": ("final_result",),
    "run_paused": ("reason", "kind"),
}
OWNER_TOP = {"gate_id", "decision", "options", "child_run_id", "question_id", "outcome", "result_path", "step"}
ENGINEERING_FIELDS = {"artifacts", "evidence", "report", "receipts", "pairs", "heartbeat", "attempts",
                      "qc", "qc_receipt", "qc_receipts", "qc_receipt_path", "qc_report", "qc_report_path", "full"}


def boss_projection(ev, raw):

    kind = raw.get("type")
    row = {k: v for k, v in ev.items() if k not in ENGINEERING_FIELDS}
    meta = {k: v for k, v in (ev.get("meta") or {}).items() if k not in ENGINEERING_FIELDS}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}

    for key in OWNER_FIELDS.get(kind, ()):
        if kind == "analysis" and key == "analysis":
            value = data.get("analysis", data) if data else raw.get("analysis", meta.get("analysis", {}))
        elif key in data:
            value = data[key]
        elif key in meta:
            value = meta[key]
        elif key == "kind":
            continue
        elif key in raw:
            value = raw[key]
        elif key in row:
            value = row[key]
        else:
            continue
        (row if key in OWNER_TOP else meta)[key] = value
    if kind == "step_failed":
        row.setdefault("step", raw.get("step_id") or ev.get("step"))
        meta.setdefault("reason", raw.get("text") or ev.get("text") or "")
    if kind == "run_paused":
        meta.setdefault("reason", raw.get("text") or ev.get("text") or "")
    if kind == "run_done" and "final_result" not in meta and row.get("result_path"):
        meta["final_result"] = row["result_path"]
    if kind == "child_run":
        cid = row.get("child_run_id") or row.get("child_run")
        if cid:
            row.update(child_run_id=cid, child_run=cid)
    if kind == "worker_done" and isinstance(meta.get("summary"), dict):
        row["summary3"] = {k: meta["summary"].get(k) for k in ("changed", "found", "left")}

    if isinstance(row.get("data"), dict):
        row["data"] = {k: v for k, v in row["data"].items() if k not in ENGINEERING_FIELDS}
    row["meta"] = meta
    return row


def thread_boss_events(f, events):
    import protocol
    derived = {
        "request": "run_start", "plan": "plan", "handoff": "child_run",
        "decision_gate": "gate_created", "worker_done": "worker_done",
        "question": "question", "reply": "reply", "merge_ready": "run_done",
    }
    out = []
    for e in events:
        try:
            if not isinstance(e, dict):
                continue
            if e.get("source") == "timeline":
                kind = e.get("kind")
            elif e.get("type") == "escalation":
                original = e.get("kind")
                if e.get("needs") != "Operator" or (original and original not in protocol.OWNER_EVENTS):
                    continue
                kind = original or "run_paused"
            else:

                kind = e.get("kind") or derived.get(e.get("type"))
            if not protocol.filter_view([dict(type=kind)], "boss"):
                continue
            row = boss_projection(e, dict(e, type=kind))
            if kind == "worker_done" and e.get("source") != "timeline":

                tid = forge_json.check_task_id(f, e.get("task_id"))
                path = statestore.no_links(f.TASKS / tid / "worker_done.json")
                rec = json.loads(path.read_bytes().decode("utf-8-sig"))
                if not isinstance(rec, dict):
                    raise ValueError("worker_done 必須是物件")
                summary = rec.get("summary")
                if isinstance(summary, dict):
                    row["summary3"] = {k: summary.get(k) for k in ("changed", "found", "left")}
                    row["meta"].update(summary=dict(summary))
                    row["text"] = "\n".join("%s：%s" % (label, summary.get(k) or "") for k, label in (
                        ("changed", "改了什麼"), ("found", "發現什麼"), ("left", "還剩什麼")))
                else:
                    row["text"] = "（舊資料沒有三行摘要）"
                for key in ("outcome", "result_path", "revision"):
                    if key in rec:
                        (row if key in OWNER_TOP else row["meta"])[key] = rec[key]
            out.append(row)
        except (forge_json.Reject, statestore.StateError, OSError, ValueError, TypeError):
            continue
    return out
```
