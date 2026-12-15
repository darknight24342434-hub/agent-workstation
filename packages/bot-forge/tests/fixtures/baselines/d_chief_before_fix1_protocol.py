def closure_block(record, record_path, existing_text):
    """

"""
    have = artifact_lines(existing_text)
    lines = ["", CLOSURE_HEADER, "結果：" + record["outcome"]]
    for key, prefix in CLOSURE_KEYS:
        lines.append(prefix + " ".join(record["summary"][key].split()))
    for art in record["artifacts"]:
        lines.append("產物：%s｜%d｜%s" % (art["path"], art["bytes"], art["sha256"]))
    lines.append("報告：" + (record.get("report") or "無"))
    lines.append("結案紀錄：" + str(record_path))
    evidence = record.get("evidence")
    if evidence:
        lines.append("協定紀錄：" + evidence["path"])
        lines.append("結案收據：" + str(receipt_path(record)))
    for art in record["artifacts"] + ([evidence] if evidence else []):
        seen = have.get(art["path"].casefold())
        if seen is None:
            lines.append("檔案：%s｜%d｜%s" % (art["path"], art["bytes"], art["sha256"]))
        elif seen != (art["bytes"], art["sha256"]):
            raise Reject("ARTIFACT_MISMATCH", "結果檔「檔案：」行與實檔不符（%s）：先改正那一行再結案" % art["path"])
    return "\n".join(lines) + "\n"


def write_result(result_path, record, record_path, body=None):
    """
"""
    path = statestore.no_links(Path(result_path))
    if body is None:
        try:
            existing = path.read_bytes().decode("utf-8-sig")
        except FileNotFoundError:
            existing = ""
        evidence = record.get("evidence")
        marker = ("協定紀錄：" + evidence["path"]) if evidence else ("結案紀錄：" + str(record_path))
        if marker in existing:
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


def evidence_snapshot(f, d, record, body_text):
    """
"""
    uploads = f.BOTS / record["bot_id"] / "uploads"
    folder = statestore.no_links(uploads if uploads.is_dir() else d)
    ref = task_ref(d)
    events = read_timeline(f, run_id=ref.get("run_id"), task_id=d.name, limit=None, only_task=d.name)
    baseline = d / "protected_before.json"
    snap = dict(v=1, note="forge.py worker-done 寫的協定紀錄快照；結果檔＝--body 草稿＋結案區塊（worker-done 一次寫入並讀回）",
                task_id=d.name, revision=record.get("revision", 1), worker_done=record,

                protected_before=artifact_record(str(baseline)) if baseline.is_file() else None,
                protocol=protocol_state(d), timeline=events,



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
    progress = job_progress_or_empty(ref.get("job_id"))
    revision, previous = 1, []
    with statestore.FileLock(d / ".protocol.lock"):
        old = read_json(path, None)
        if isinstance(old, dict):
            redo = progress.get("qc_status") == "FAIL 重做中" and progress.get("qc_round") != old.get("qc_round")
            if retry_request and old.get("retry_request") == retry_request and old.get("result_path"):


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
        if result_path:
            closure_block(record, path, body_text if body_text is not None else _read_or_empty(result_path))
            record["evidence"] = evidence_snapshot(f, d, record, body_text)
            body_now = body_text if body_text is not None else _read_or_empty(result_path)
            record["evidence_body"] = dict(bytes=len(body_now.encode("utf-8")),
                                           sha256=hashlib.sha256(body_now.encode("utf-8")).hexdigest(),
                                           core_sha256=hashlib.sha256(body_now.rstrip("\n").encode("utf-8")).hexdigest(),
                                           from_body=body_text is not None)
        write_json(path, record)
        result_sha = write_result(result_path, record, path, body_text) if result_path else None
        if result_path:
            write_receipt(f, record, path, result_sha)
    f.log_ceo("worker-done", task_id=d.name, outcome=outcome, run_id=record["run_id"], step_id=record["step_id"],
              **(audit or dict(source="protocol")))
    task_event(f, d, "worker_done", who=actor("bot", record["bot_id"]),
               title="%s 結案：%s%s" % (record["bot_id"], outcome, "（第 %d 版）" % revision if revision > 1 else ""),
               text="改了什麼：%s\n發現什麼：%s\n還剩什麼：%s" % (summary["changed"], summary["found"], summary["left"]),
               data=dict(outcome=outcome, summary=summary, artifacts=arts, report=report, result_path=result_path,
                         revision=revision, evidence=(record.get("evidence") or {}).get("path")),
               retry_request=retry_request)
    return dict(ok=True, task_id=d.name, outcome=outcome, worker_done_path=str(path), result_path=result_path,
                result_written=bool(result_path), result_sha256=result_sha, artifacts=arts, revision=revision,
                evidence=record.get("evidence"))
