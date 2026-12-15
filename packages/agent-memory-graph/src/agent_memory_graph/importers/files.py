from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.redaction import redact_text


TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".jsonl",
    ".csv",
    ".log",
    ".yaml",
    ".yml",
    ".toml",
}

SKIP_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "profiles",
    "Default",
    "Cache",
    "Code Cache",
    "ShaderCache",
    "Crashpad",
    "Local Storage",
    "Session Storage",
    "IndexedDB",
}


def read_text_file(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")


def build_file_record(path: Path, source_name: str) -> RawRecord:
    resolved = path.resolve()
    stat = resolved.stat()
    content = redact_text(read_text_file(resolved))
    metadata = {
        "file_name": resolved.name,
        "extension": resolved.suffix.lower(),
        "size_bytes": stat.st_size,
        "modified_at_epoch": stat.st_mtime,
    }
    external_id = f"file:{resolved}:{stat.st_mtime_ns}:{stat.st_size}"
    return RawRecord(
        source_name=source_name,
        source_type="local_file",
        event_type="file",
        title=resolved.name,
        content=content,
        source_ref=str(resolved),
        external_id=external_id,
        metadata=metadata,
    )


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def metadata_json(metadata: dict) -> str:
    return json.dumps(metadata, ensure_ascii=False, sort_keys=True)


def is_supported_text_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in TEXT_EXTENSIONS


def should_skip_path(path: Path) -> bool:
    for part in path.parts:
        lowered = part.lower()
        if part in SKIP_DIR_NAMES:
            return True
        if "profile" in lowered:
            return True
        if lowered in {"cache", "local state", "local storage", "session storage", "indexeddb"}:
            return True
    return False
