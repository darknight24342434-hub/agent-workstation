from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any


VALID_SCOPES = {"important", "core", "supporting", "archive", "all"}
VALID_TIERS = {"core", "supporting", "archive"}

CORE_MARKERS = {
    "完成",
    "已完成",
    "驗證",
    "验证",
    "下一步",
    "決策",
    "决定",
    "交接",
    "回報",
    "回报",
    "規劃",
    "规划",
    "架構",
    "架构",
    "成功",
    "建議",
    "建议",
    "handoff",
    "decision",
    "verified",
    "verification",
    "next step",
    "architecture",
    "roadmap",
}

CORE_PATH_MARKERS = {
    "memory",
    "memory.md",
    "agents.md",
    "readme",
    "spec",
    "roadmap",
    "architecture",
    "handoff",
    "_交接",
    "回報",
}

SUPPORTING_MARKERS = {
    "error",
    "failed",
    "failure",
    "timeout",
    "quota",
    "retry",
    "401",
    "locked",
    "traceback",
    "exception",
    "blocked",
    "warning",
    "錯誤",
    "失敗",
    "逾時",
    "重試",
    "配額",
    "例外",
    "警告",
    "manifest",
    "report",
    "qa",
    "download",
    "batch",
    "artifact",
    "產出",
    "下載",
    "批次",
    "報告",
    "檢查",
    "驗收",
}

ARCHIVE_MARKERS = {
    "token_count",
    "rate_limit",
    "rate limits",
    "browsermetrics",
    "shadercache",
    "cache",
}


@dataclass(frozen=True)
class ImportanceDecision:
    tier: str
    score: float
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RankResult:
    processed: int
    counts: Counter[str]


def safe_metadata(metadata_json: str) -> dict[str, Any]:
    try:
        data = json.loads(metadata_json)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def contains_any(text: str, markers: set[str]) -> bool:
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in markers)


def decide_importance(event: dict[str, Any]) -> ImportanceDecision:
    source = str(event.get("source_name") or "")
    event_type = str(event.get("event_type") or "")
    title = str(event.get("title") or "")
    content = str(event.get("content") or "")
    source_ref = str(event.get("source_ref") or "")
    metadata = safe_metadata(str(event.get("metadata_json") or "{}"))
    role = str(metadata.get("role") or "").lower()
    kind = str(metadata.get("kind") or "").lower()
    payload_type = str(metadata.get("payload_type") or "").lower()
    haystack = "\n".join([title, content, source_ref])
    pathish = "\n".join([title, source_ref, str(metadata.get("relative_path") or "")])
    content_len = len(content.strip())

    reasons: list[str] = []

    if source.startswith("gemini_self_report"):
        reasons.append("gemini_chat_window_self_report")
        return ImportanceDecision("core", 92, reasons)

    if source.startswith("gemini_web"):
        if event_type in {"saved_info", "gem"}:
            reasons.append("gemini_saved_memory_or_gem")
            return ImportanceDecision("core", 88, reasons)
        if event_type in {"activity", "conversation"}:
            reasons.append("gemini_web_history")
            return ImportanceDecision("supporting", 65, reasons)

    if event_type == "conversation" and (source == "codex" or source.startswith("hermes")):
        return ImportanceDecision("archive", 5, ["thread_or_session_summary"])

    if content_len < 80 and contains_any(haystack, ARCHIVE_MARKERS | {"count", "counter"}):
        return ImportanceDecision("archive", 10, ["short_status_or_counter"])

    if role == "tool_call" and not contains_any(haystack, SUPPORTING_MARKERS | CORE_MARKERS):
        return ImportanceDecision("archive", 15, ["plain_tool_call_arguments"])

    if contains_any(haystack, ARCHIVE_MARKERS) and content_len < 300:
        return ImportanceDecision("archive", 15, ["low_value_runtime_status"])

    if role == "user":
        reasons.append("user_instruction")
        return ImportanceDecision("core", 95, reasons)

    if contains_any(pathish, CORE_PATH_MARKERS):
        reasons.append("durable_memory_or_handoff_path")
        return ImportanceDecision("core", 90, reasons)

    if contains_any(haystack, CORE_MARKERS):
        reasons.append("task_continuity_marker")
        return ImportanceDecision("core", 85, reasons)

    if source in {"claude", "claude_projects_copy", "agent_memory_graph", "codex_skills", "hermes_skills"}:
        if event_type in {"file", "artifact_log"}:
            reasons.append("durable_document_source")
            return ImportanceDecision("core", 78, reasons)

    if source.startswith(
        (
            "hermes_memory",
            "hermes_skills",
            "hermes_tasks",
            "hermes_reports",
            "hermes_research",
            "hermes_governance",
            "hermes_agent_meta",
        )
    ):
        if event_type == "file":
            reasons.append("hermes_durable_memory_file")
            return ImportanceDecision("core", 82, reasons)

    if contains_any(haystack, SUPPORTING_MARKERS):
        reasons.append("error_artifact_or_execution_marker")
        return ImportanceDecision("supporting", 70, reasons)

    if source in {"gemini_factory", "open_cloud_agent", "playground_agent_logs"}:
        reasons.append("execution_log_source")
        return ImportanceDecision("supporting", 60, reasons)

    if source.startswith("hermes") and event_type == "message":
        if role in {"assistant", "tool"} and content_len >= 160:
            reasons.append("hermes_execution_message")
            return ImportanceDecision("supporting", 55, reasons)

    if source == "codex" and event_type == "message":
        if role == "assistant" and content_len >= 160:
            reasons.append("codex_assistant_message")
            return ImportanceDecision("supporting", 55, reasons)
        if kind == "tool_output" or payload_type == "function_call_output":
            reasons.append("codex_tool_output")
            return ImportanceDecision("supporting", 45, reasons)

    if content_len < 120:
        return ImportanceDecision("archive", 20, ["short_low_signal_text"])

    return ImportanceDecision("supporting", 40, ["default_supporting_text"])


def rank_events(
    conn: sqlite3.Connection,
    profile: str = "continuity",
    batch_size: int = 1000,
    only_unranked: bool = False,
    limit: int | None = None,
) -> RankResult:
    if profile != "continuity":
        raise ValueError(f"Unsupported importance profile: {profile}")

    processed = 0
    counts: Counter[str] = Counter()
    last_id = 0
    while True:
        where = "raw_events.id > ?"
        params: list[Any] = [last_id]
        join = "JOIN sources ON sources.id = raw_events.source_id"
        if only_unranked:
            join += " LEFT JOIN event_importance ON event_importance.event_id = raw_events.id"
            where += " AND event_importance.event_id IS NULL"
        if limit is not None:
            remaining = limit - processed
            if remaining <= 0:
                break
            current_batch = min(batch_size, remaining)
        else:
            current_batch = batch_size
        rows = conn.execute(
            f"""
            SELECT
                raw_events.id,
                raw_events.event_type,
                raw_events.title,
                raw_events.content,
                raw_events.source_ref,
                raw_events.metadata_json,
                sources.name AS source_name
            FROM raw_events
            {join}
            WHERE {where}
            ORDER BY raw_events.id
            LIMIT ?
            """,
            (*params, current_batch),
        ).fetchall()
        if not rows:
            break
        payloads = []
        for row in rows:
            event = dict(row)
            decision = decide_importance(event)
            if decision.tier not in VALID_TIERS:
                raise ValueError(f"Invalid tier: {decision.tier}")
            payloads.append(
                (
                    int(row["id"]),
                    decision.tier,
                    decision.score,
                    json.dumps(decision.reasons, ensure_ascii=False),
                )
            )
            counts[decision.tier] += 1
        conn.executemany(
            """
            INSERT INTO event_importance(event_id, tier, score, reasons_json, ranked_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(event_id) DO UPDATE SET
                tier = excluded.tier,
                score = excluded.score,
                reasons_json = excluded.reasons_json,
                ranked_at = excluded.ranked_at
            """,
            payloads,
        )
        commit_with_retry(conn)
        processed += len(rows)
        last_id = int(rows[-1]["id"])
    return RankResult(processed=processed, counts=counts)


def commit_with_retry(conn: sqlite3.Connection, attempts: int = 5, delay_seconds: float = 2.0) -> None:
    last_error: sqlite3.OperationalError | None = None
    for attempt in range(attempts):
        try:
            conn.commit()
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            last_error = exc
            time.sleep(delay_seconds * (attempt + 1))
    if last_error is not None:
        raise last_error


def importance_stats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            sources.name AS source_name,
            event_importance.tier,
            COUNT(*) AS count
        FROM event_importance
        JOIN raw_events ON raw_events.id = event_importance.event_id
        JOIN sources ON sources.id = raw_events.source_id
        GROUP BY sources.name, event_importance.tier
        ORDER BY sources.name, event_importance.tier
        """
    ).fetchall()
    return [dict(row) for row in rows]
