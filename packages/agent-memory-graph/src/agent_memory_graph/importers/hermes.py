from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from agent_memory_graph.importers.base import ImportResult, RawRecord
from agent_memory_graph.redaction import redact_text


def connect_hermes_state(state_db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{state_db}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def truncate_content(content: str, max_chars: int) -> str:
    content = redact_text(content.strip())
    if len(content) <= max_chars:
        return content
    return content[:max_chars].rstrip() + "\n...[truncated]"


def session_record(row: sqlite3.Row, source_name: str) -> RawRecord:
    title = row["title"] or f"Hermes session {row['id']}"
    content = "\n".join(
        [
            f"Hermes session: {title}",
            f"Session ID: {row['id']}",
            f"Source: {row['source'] or ''}",
            f"Model: {row['model'] or ''}",
            f"CWD: {row['cwd'] or ''}",
            f"Started at epoch: {row['started_at'] or ''}",
            f"Ended at epoch: {row['ended_at'] or ''}",
            f"End reason: {row['end_reason'] or ''}",
            f"Messages: {row['message_count'] or 0}",
            f"Tool calls: {row['tool_call_count'] or 0}",
            f"Handoff state: {row['handoff_state'] or ''}",
            f"Handoff platform: {row['handoff_platform'] or ''}",
            f"Handoff error: {row['handoff_error'] or ''}",
        ]
    )
    metadata = {key: row[key] for key in row.keys() if key != "system_prompt"}
    return RawRecord(
        source_name=source_name,
        source_type="hermes_state",
        event_type="conversation",
        title=title,
        content=redact_text(content),
        source_ref=f"hermes://session/{row['id']}",
        external_id=f"{source_name}-session:{row['id']}",
        metadata=metadata,
    )


def message_record(row: sqlite3.Row, session_title: str | None, max_chars: int, source_name: str) -> RawRecord:
    role = row["role"] or "unknown"
    content = row["content"] or ""
    if row["tool_name"]:
        content = f"Tool: {row['tool_name']}\n{content}"
    title = f"{session_title or row['session_id']} [{role} #{row['id']}]"
    metadata: dict[str, Any] = {
        "message_id": row["id"],
        "session_id": row["session_id"],
        "role": role,
        "tool_call_id": row["tool_call_id"],
        "tool_name": row["tool_name"],
        "timestamp": row["timestamp"],
        "token_count": row["token_count"],
        "finish_reason": row["finish_reason"],
        "observed": row["observed"],
        "active": row["active"],
    }
    return RawRecord(
        source_name=source_name,
        source_type="hermes_state",
        event_type="message",
        title=title,
        content=truncate_content(content, max_chars=max_chars),
        source_ref=f"hermes://session/{row['session_id']}/message/{row['id']}",
        external_id=f"{source_name}-message:{row['id']}",
        occurred_at=str(row["timestamp"]) if row["timestamp"] is not None else None,
        metadata=metadata,
    )


def import_hermes_state(
    target_conn: sqlite3.Connection,
    state_db: Path,
    source_name: str = "hermes",
    max_message_chars: int = 8000,
    commit_every: int = 500,
) -> ImportResult:
    from agent_memory_graph.db import insert_raw_record

    inserted = 0
    skipped = 0
    failed = 0
    errors: list[str] = []

    with connect_hermes_state(state_db) as source_conn:
        session_rows = source_conn.execute("SELECT * FROM sessions ORDER BY started_at").fetchall()
        session_titles = {row["id"]: row["title"] for row in session_rows}

        for index, row in enumerate(session_rows, start=1):
            try:
                record = session_record(row, source_name=source_name)
                if target_conn.execute("SELECT 1 FROM raw_events WHERE external_id = ?", (record.external_id,)).fetchone():
                    skipped += 1
                elif insert_raw_record(target_conn, record):
                    inserted += 1
                else:
                    skipped += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                errors.append(f"session {row['id']}: {type(exc).__name__}: {exc}")
            if commit_every > 0 and index % commit_every == 0:
                target_conn.commit()

        message_rows = source_conn.execute("SELECT * FROM messages ORDER BY timestamp, id").fetchall()
        for index, row in enumerate(message_rows, start=1):
            try:
                if not row["content"]:
                    skipped += 1
                    continue
                record = message_record(
                    row,
                    session_titles.get(row["session_id"]),
                    max_chars=max_message_chars,
                    source_name=source_name,
                )
                if target_conn.execute("SELECT 1 FROM raw_events WHERE external_id = ?", (record.external_id,)).fetchone():
                    skipped += 1
                elif insert_raw_record(target_conn, record):
                    inserted += 1
                else:
                    skipped += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                errors.append(f"message {row['id']}: {type(exc).__name__}: {exc}")
            if commit_every > 0 and index % commit_every == 0:
                target_conn.commit()

    return ImportResult(inserted=inserted, skipped=skipped, failed=failed, errors=errors[:50])
