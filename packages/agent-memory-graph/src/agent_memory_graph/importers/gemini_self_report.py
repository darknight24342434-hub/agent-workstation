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
class GeminiSelfReportOptions:
    max_chars: int = 30000
    source_name: str | None = None


def source_name_for_account(account: str, override: str | None = None) -> str:
    return override or f"gemini_self_report_{account}"


def truncate_content(content: str, max_chars: int) -> str:
    if len(content) <= max_chars:
        return content
    return content[:max_chars].rstrip() + "\n...[truncated]"


def stable_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def load_capture(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError(f"Self-report capture must be a JSON object: {path}")
    return data


def record_from_capture(path: Path, options: GeminiSelfReportOptions) -> RawRecord:
    capture = load_capture(path)
    account = str(capture.get("account") or "unknown").lower()
    status = str(capture.get("status") or "unknown")
    prompt = str(capture.get("prompt") or "")
    response_text = str(capture.get("response_text") or "")
    captured_at = capture.get("captured_at") if isinstance(capture.get("captured_at"), str) else None
    url = str(capture.get("url") or "https://gemini.google.com/app")
    profile_path = str(capture.get("profile_path") or "")

    content = "\n".join(
        [
            f"Status: {status}",
            f"Account: {account}",
            f"URL: {url}",
            "",
            "Prompt:",
            prompt,
            "",
            "Gemini self-report response:",
            response_text,
        ]
    )
    content = truncate_content(redact_text(content), options.max_chars)
    digest = stable_hash(content)
    return RawRecord(
        source_name=source_name_for_account(account, options.source_name),
        source_type="gemini_self_report_browser",
        event_type="self_report_memory",
        title=f"Gemini self-report memory {account}",
        content=content,
        source_ref=str(path.resolve()),
        external_id=f"gemini-self-report:{account}:{digest}",
        occurred_at=captured_at,
        metadata={
            "account": account,
            "capture_path": str(path.resolve()),
            "profile_path": profile_path,
            "url": url,
            "status": status,
            "kind": "self_report",
            "model_reported": True,
        },
    )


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
                for file_path in sorted(resolved.glob("gemini-self-report-*.json"))
                if "manifest" not in file_path.name.lower()
            )
        else:
            raise FileNotFoundError(f"Self-report capture path not found: {path}")
    return files


def import_gemini_self_report(
    target_conn: sqlite3.Connection,
    paths: list[Path],
    options: GeminiSelfReportOptions | None = None,
) -> ImportResult:
    from agent_memory_graph.db import insert_raw_record

    options = options or GeminiSelfReportOptions()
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
            record = record_from_capture(path, options)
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
