from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_memory_graph.importers.base import ImportResult, RawRecord
from agent_memory_graph.redaction import redact_text


@dataclass(frozen=True)
class GeminiSavedInfoOptions:
    max_chars: int = 12000
    source_name: str | None = None


def source_name_for_account(account: str, override: str | None = None) -> str:
    return override or f"gemini_web_{account}"


def truncate_content(content: str, max_chars: int) -> str:
    if len(content) <= max_chars:
        return content
    return content[:max_chars].rstrip() + "\n...[truncated]"


def stable_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def load_capture(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError(f"Saved info capture must be a JSON object: {path}")
    return data


def records_from_capture(path: Path, options: GeminiSavedInfoOptions) -> list[RawRecord]:
    capture = load_capture(path)
    account = str(capture.get("account") or "unknown").lower()
    source_name = source_name_for_account(account, options.source_name)
    captured_at = capture.get("captured_at") if isinstance(capture.get("captured_at"), str) else None
    url = str(capture.get("url") or "https://gemini.google.com/saved-info")
    status = str(capture.get("status") or "unknown")
    title = str(capture.get("title") or "Gemini Saved info")
    profile_path = str(capture.get("profile_path") or "")
    page_text = str(capture.get("page_text") or "")
    items = capture.get("items")

    records: list[RawRecord] = []
    if isinstance(items, list) and items:
        for index, item in enumerate(items):
            if isinstance(item, dict):
                item_text = str(item.get("text") or item.get("content") or json.dumps(item, ensure_ascii=False))
            else:
                item_text = str(item)
            item_text = item_text.strip()
            if not item_text:
                continue
            content = truncate_content(redact_text(item_text), options.max_chars)
            digest = stable_hash(content)
            records.append(
                RawRecord(
                    source_name=source_name,
                    source_type="gemini_saved_info_browser",
                    event_type="saved_info",
                    title=f"Gemini Saved info {account} #{index + 1}",
                    content=content,
                    source_ref=f"{path.resolve()}#item-{index}",
                    external_id=f"gemini-saved-info:{account}:item:{index}:{digest}",
                    occurred_at=captured_at,
                    metadata={
                        "account": account,
                        "capture_path": str(path.resolve()),
                        "profile_path": profile_path,
                        "url": url,
                        "status": status,
                        "item_index": index,
                    },
                )
            )

    if page_text.strip() or not records:
        content = "\n".join(
            [
                f"Status: {status}",
                f"Title: {title}",
                f"URL: {url}",
                "Page text:",
                page_text,
            ]
        )
        content = truncate_content(redact_text(content), options.max_chars)
        digest = stable_hash(content)
        records.append(
            RawRecord(
                source_name=source_name,
                source_type="gemini_saved_info_browser",
                event_type="saved_info",
                title=f"Gemini Saved info {account} snapshot",
                content=content,
                source_ref=str(path.resolve()),
                external_id=f"gemini-saved-info:{account}:snapshot:{digest}",
                occurred_at=captured_at,
                metadata={
                    "account": account,
                    "capture_path": str(path.resolve()),
                    "profile_path": profile_path,
                    "url": url,
                    "status": status,
                    "parser": "snapshot",
                },
            )
        )

    return records


def iter_capture_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved.is_file() and resolved.suffix.lower() == ".json":
            if "manifest" not in resolved.name.lower():
                files.append(resolved)
        elif resolved.is_dir():
            files.extend(
                file_path
                for file_path in sorted(resolved.glob("gemini-saved-info-*.json"))
                if "manifest" not in file_path.name.lower()
            )
        else:
            raise FileNotFoundError(f"Saved info capture path not found: {path}")
    return files


def import_gemini_saved_info(
    target_conn: sqlite3.Connection,
    paths: list[Path],
    options: GeminiSavedInfoOptions | None = None,
) -> ImportResult:
    from agent_memory_graph.db import insert_raw_record

    options = options or GeminiSavedInfoOptions()
    inserted = 0
    skipped = 0
    failed = 0
    errors: list[str] = []

    try:
        files = iter_capture_files(paths)
    except Exception as exc:  # noqa: BLE001
        return ImportResult(inserted=0, skipped=0, failed=1, errors=[f"{type(exc).__name__}: {exc}"])

    for path in files:
        try:
            for record in records_from_capture(path, options):
                if target_conn.execute(
                    """
                    SELECT 1 FROM raw_events
                    JOIN sources ON sources.id = raw_events.source_id
                    WHERE sources.name = ? AND raw_events.external_id = ?
                    """,
                    (record.source_name, record.external_id),
                ).fetchone():
                    skipped += 1
                elif insert_raw_record(target_conn, record):
                    inserted += 1
                else:
                    skipped += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            errors.append(f"{path}: {type(exc).__name__}: {exc}")

    return ImportResult(inserted=inserted, skipped=skipped, failed=failed, errors=errors[:50])
