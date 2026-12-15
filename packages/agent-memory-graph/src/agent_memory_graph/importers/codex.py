from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_memory_graph.importers.base import ImportResult, RawRecord
from agent_memory_graph.redaction import redact_text


@dataclass(frozen=True)
class CodexThread:
    id: str
    title: str
    cwd: str | None
    source: str | None
    model_provider: str | None
    rollout_path: str | None
    created_at: int | None
    updated_at: int | None
    tokens_used: int | None
    has_user_event: int | None


@dataclass(frozen=True)
class CodexContentItem:
    line_number: int
    role: str
    kind: str
    content: str
    timestamp: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def connect_codex_state(state_db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_recent_threads(state_db: Path, limit: int, offset: int = 0) -> list[CodexThread]:
    with connect_codex_state(state_db) as conn:
        rows = conn.execute(
            """
            SELECT
                id, title, cwd, source, model_provider, rollout_path,
                created_at, updated_at, tokens_used, has_user_event
            FROM threads
            WHERE rollout_path IS NOT NULL AND rollout_path != ''
            ORDER BY updated_at DESC
            LIMIT ?
            OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return [CodexThread(**dict(row)) for row in rows]


def normalize_rollout_path(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    path = raw_path
    if path.startswith("\\\\?\\"):
        path = path[4:]
    return Path(path)


def thread_record(thread: CodexThread) -> RawRecord:
    content = "\n".join(
        [
            f"Codex thread: {thread.title}",
            f"Thread ID: {thread.id}",
            f"CWD: {thread.cwd or ''}",
            f"Source: {thread.source or ''}",
            f"Model provider: {thread.model_provider or ''}",
            f"Rollout path: {thread.rollout_path or ''}",
            f"Created at epoch: {thread.created_at or ''}",
            f"Updated at epoch: {thread.updated_at or ''}",
            f"Tokens used: {thread.tokens_used or 0}",
        ]
    )
    return RawRecord(
        source_name="codex",
        source_type="codex_state",
        event_type="conversation",
        title=thread.title or thread.id,
        content=redact_text(content),
        source_ref=f"codex://thread/{thread.id}",
        external_id=f"codex-thread:{thread.id}",
        metadata={
            "thread_id": thread.id,
            "cwd": thread.cwd,
            "source": thread.source,
            "model_provider": thread.model_provider,
            "rollout_path": thread.rollout_path,
            "created_at_epoch": thread.created_at,
            "updated_at_epoch": thread.updated_at,
            "tokens_used": thread.tokens_used,
            "has_user_event": thread.has_user_event,
        },
    )


def content_text_from_parts(parts: Any) -> str:
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
        elif isinstance(part, str):
            texts.append(part)
    return "\n".join(texts).strip()


def truncate_content(content: str, max_chars: int) -> str:
    content = redact_text(content.strip())
    if len(content) <= max_chars:
        return content
    return content[:max_chars].rstrip() + "\n...[truncated]"


def extract_content_item(line_number: int, obj: dict[str, Any], max_chars: int) -> CodexContentItem | None:
    event_type = obj.get("type")
    timestamp = obj.get("timestamp")
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return None

    payload_type = payload.get("type")
    metadata = {
        "rollout_type": event_type,
        "payload_type": payload_type,
    }

    if event_type == "event_msg" and payload_type == "user_message":
        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return CodexContentItem(
                line_number=line_number,
                role="user",
                kind="message",
                content=truncate_content(message, max_chars),
                timestamp=timestamp,
                metadata=metadata,
            )

    if event_type == "event_msg" and payload_type == "agent_message":
        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return CodexContentItem(
                line_number=line_number,
                role="assistant",
                kind="message",
                content=truncate_content(message, max_chars),
                timestamp=timestamp,
                metadata=metadata,
            )

    if event_type == "response_item" and payload_type == "message":
        role = payload.get("role")
        if role not in {"user", "assistant"}:
            return None
        content = content_text_from_parts(payload.get("content"))
        if content:
            return CodexContentItem(
                line_number=line_number,
                role=str(role),
                kind="message",
                content=truncate_content(content, max_chars),
                timestamp=timestamp,
                metadata=metadata,
            )

    if event_type == "response_item" and payload_type == "function_call":
        name = payload.get("name")
        arguments = payload.get("arguments")
        if isinstance(arguments, str) and arguments.strip():
            content = f"Tool call: {name or ''}\nArguments:\n{arguments}"
            return CodexContentItem(
                line_number=line_number,
                role="tool_call",
                kind="tool_call",
                content=truncate_content(content, max_chars),
                timestamp=timestamp,
                metadata={**metadata, "tool_name": name},
            )

    if event_type == "response_item" and payload_type == "function_call_output":
        output = payload.get("output")
        if isinstance(output, str) and output.strip():
            return CodexContentItem(
                line_number=line_number,
                role="tool",
                kind="tool_output",
                content=truncate_content(output, max_chars),
                timestamp=timestamp,
                metadata=metadata,
            )

    return None


def parse_rollout_items(
    rollout_path: Path,
    max_items: int,
    max_chars: int,
) -> tuple[list[CodexContentItem], list[str]]:
    items: list[CodexContentItem] = []
    errors: list[str] = []
    seen_content: set[tuple[str, str, str]] = set()
    try:
        with rollout_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, start=1):
                if len(items) >= max_items:
                    break
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as exc:
                    errors.append(f"{rollout_path}:{line_number}: {exc}")
                    continue
                item = extract_content_item(line_number, obj, max_chars=max_chars)
                if item is None:
                    continue
                dedupe_key = (item.role, item.kind, item.content)
                if dedupe_key in seen_content:
                    continue
                seen_content.add(dedupe_key)
                items.append(item)
    except OSError as exc:
        errors.append(f"{rollout_path}: {exc}")
    return items, errors


def message_record(thread: CodexThread, item: CodexContentItem) -> RawRecord:
    title = f"{thread.title or thread.id} [{item.role} #{item.line_number}]"
    return RawRecord(
        source_name="codex",
        source_type="codex_rollout",
        event_type="message",
        title=title,
        content=item.content,
        source_ref=f"{thread.rollout_path or ''}#L{item.line_number}",
        external_id=f"codex-message:{thread.id}:{item.line_number}:{item.role}:{item.kind}",
        occurred_at=item.timestamp,
        metadata={
            "thread_id": thread.id,
            "thread_title": thread.title,
            "role": item.role,
            "kind": item.kind,
            "line_number": item.line_number,
            **item.metadata,
        },
    )


def import_recent_codex_threads(
    target_conn: sqlite3.Connection,
    state_db: Path,
    limit: int = 100,
    offset: int = 0,
    messages_per_thread: int = 20,
    max_message_chars: int = 4000,
    commit_every: int = 100,
) -> ImportResult:
    inserted = 0
    skipped = 0
    failed = 0
    errors: list[str] = []

    threads = fetch_recent_threads(state_db, limit=limit, offset=offset)
    for index, thread in enumerate(threads, start=1):
        try:
            if target_conn.execute("SELECT 1 FROM raw_events WHERE external_id = ?", (f"codex-thread:{thread.id}",)).fetchone():
                skipped += 1
            elif __import_record(target_conn, thread_record(thread)):
                inserted += 1
            else:
                skipped += 1

            rollout_path = normalize_rollout_path(thread.rollout_path)
            if rollout_path is None or not rollout_path.exists():
                errors.append(f"Missing rollout for thread {thread.id}: {thread.rollout_path}")
                continue
            items, parse_errors = parse_rollout_items(
                rollout_path,
                max_items=messages_per_thread,
                max_chars=max_message_chars,
            )
            errors.extend(parse_errors[:5])
            for item in items:
                record = message_record(thread, item)
                if target_conn.execute("SELECT 1 FROM raw_events WHERE external_id = ?", (record.external_id,)).fetchone():
                    skipped += 1
                elif __import_record(target_conn, record):
                    inserted += 1
                else:
                    skipped += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            errors.append(f"Thread {thread.id}: {type(exc).__name__}: {exc}")
        if commit_every > 0 and index % commit_every == 0:
            target_conn.commit()

    return ImportResult(inserted=inserted, skipped=skipped, failed=failed, errors=errors[:50])


def __import_record(conn: sqlite3.Connection, record: RawRecord) -> bool:
    from agent_memory_graph.db import insert_raw_record

    return insert_raw_record(conn, record)
