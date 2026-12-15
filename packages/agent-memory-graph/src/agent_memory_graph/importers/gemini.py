from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from agent_memory_graph.importers.base import ImportResult, RawRecord
from agent_memory_graph.importers.files import TEXT_EXTENSIONS
from agent_memory_graph.redaction import redact_text


ACCOUNT_PATTERN = re.compile(r"source-[a-e]", re.IGNORECASE)

SKIP_DIR_NAMES = {
    ".git",
    "__pycache__",
    "node_modules",
    "profiles",
    "Default",
    "Cache",
    "Code Cache",
    "ShaderCache",
    "Crashpad",
    "Safe Browsing",
    "Session Storage",
    "Local Storage",
    "IndexedDB",
}

INTERESTING_NAME_MARKERS = {
    "manifest",
    "report",
    "handoff",
    "qa",
    "batch",
    "probe",
    "download",
    "login",
    "error",
    "err",
    "out",
    "log",
    "gemini",
    "veo",
}


@dataclass(frozen=True)
class GeminiImportOptions:
    max_files: int = 500
    max_chars: int = 8000
    include_profiles: bool = False
    require_account: bool = True
    only_interesting: bool = True


def account_from_path(path: Path) -> str | None:
    match = ACCOUNT_PATTERN.search(str(path))
    return match.group(0).lower() if match else None


def is_interesting_file(path: Path) -> bool:
    if path.suffix.lower() not in TEXT_EXTENSIONS:
        return False
    lowered = path.name.lower()
    return any(marker in lowered for marker in INTERESTING_NAME_MARKERS)


def should_skip_path(path: Path, include_profiles: bool) -> bool:
    parts = set(path.parts)
    if include_profiles:
        return any(part in SKIP_DIR_NAMES - {"profiles", "Default"} for part in parts)
    for part in path.parts:
        lowered = part.lower()
        if part in SKIP_DIR_NAMES:
            return True
        if "profile" in lowered:
            return True
        if "cache" in lowered:
            return True
        if lowered in {"local state", "local storage", "session storage", "indexeddb"}:
            return True
    return False


def iter_gemini_files(root: Path, options: GeminiImportOptions) -> list[Path]:
    files: list[Path] = []
    if not root.exists():
        return files
    for path in root.rglob("*"):
        if len(files) >= options.max_files:
            break
        if not path.is_file():
            continue
        try:
            relative_path = path.relative_to(root)
        except ValueError:
            relative_path = path
        if should_skip_path(relative_path, include_profiles=options.include_profiles):
            continue
        if path.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        if options.require_account and account_from_path(path) is None:
            continue
        if options.only_interesting and not is_interesting_file(path):
            continue
        files.append(path)
    return files


def build_gemini_record(root: Path, path: Path, max_chars: int) -> RawRecord:
    resolved = path.resolve()
    stat = resolved.stat()
    account = account_from_path(resolved)
    try:
        relative = resolved.relative_to(root.resolve())
    except ValueError:
        relative = resolved
    content = resolved.read_text(encoding="utf-8-sig", errors="replace")
    content = redact_text(content)
    if len(content) > max_chars:
        content = content[:max_chars].rstrip() + "\n...[truncated]"
    title = f"{account or 'unknown'} {relative}"
    return RawRecord(
        source_name="gemini_factory",
        source_type="gemini_factory_file",
        event_type="artifact_log",
        title=title,
        content=content,
        source_ref=str(resolved),
        external_id=f"gemini-factory:{resolved}:{stat.st_mtime_ns}:{stat.st_size}",
        metadata={
            "account": account,
            "root": str(root.resolve()),
            "relative_path": str(relative),
            "extension": resolved.suffix.lower(),
            "size_bytes": stat.st_size,
            "modified_at_epoch": stat.st_mtime,
        },
    )


def import_gemini_factory_roots(
    target_conn: sqlite3.Connection,
    roots: list[Path],
    options: GeminiImportOptions,
) -> ImportResult:
    from agent_memory_graph.db import insert_raw_record

    inserted = 0
    skipped = 0
    failed = 0
    errors: list[str] = []

    for root in roots:
        if not root.exists():
            errors.append(f"Missing root: {root}")
            continue
        for path in iter_gemini_files(root, options):
            try:
                record = build_gemini_record(root, path, max_chars=options.max_chars)
                if target_conn.execute("SELECT 1 FROM raw_events WHERE external_id = ?", (record.external_id,)).fetchone():
                    skipped += 1
                elif insert_raw_record(target_conn, record):
                    inserted += 1
                else:
                    skipped += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                errors.append(f"{path}: {type(exc).__name__}: {exc}")

    return ImportResult(inserted=inserted, skipped=skipped, failed=failed, errors=errors[:50])
