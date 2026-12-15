from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

from agent_memory_graph.importers.base import ImportResult, RawRecord
from agent_memory_graph.redaction import redact_text


ACCOUNT_PATTERN = re.compile(r"source-[a-e]", re.IGNORECASE)
TEXT_SUFFIXES = {".json", ".html", ".htm", ".txt", ".csv", ".md"}
RELEVANT_PATH_MARKERS = {
    "gemini",
    "gemini apps",
    "bard",
    "saved info",
    "saved_info",
    "my activity",
    "myactivity",
}


@dataclass(frozen=True)
class GeminiTakeoutOptions:
    max_chars: int = 12000
    source_name: str | None = None


@dataclass(frozen=True)
class TakeoutEntry:
    archive_path: Path
    entry_name: str
    data: bytes


class PlainTextHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        cleaned = data.strip()
        if cleaned:
            self.parts.append(cleaned)

    def text(self) -> str:
        return "\n".join(self.parts)


def account_from_value(value: str | Path) -> str | None:
    match = ACCOUNT_PATTERN.search(str(value))
    return match.group(0).lower() if match else None


def source_name_for_account(account: str, override: str | None = None) -> str:
    return override or f"gemini_web_{account}"


def is_relevant_takeout_path(entry_name: str) -> bool:
    lowered = entry_name.replace("\\", "/").lower()
    return any(marker in lowered for marker in RELEVANT_PATH_MARKERS)


def iter_takeout_entries(path: Path) -> Iterable[TakeoutEntry]:
    resolved = path.resolve()
    if resolved.is_file() and resolved.suffix.lower() == ".zip":
        with zipfile.ZipFile(resolved) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                suffix = Path(info.filename).suffix.lower()
                if suffix not in TEXT_SUFFIXES:
                    continue
                if not is_relevant_takeout_path(info.filename):
                    continue
                yield TakeoutEntry(resolved, info.filename, archive.read(info))
        return

    if resolved.is_dir():
        for file_path in resolved.rglob("*"):
            if not file_path.is_file():
                continue
            if file_path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            try:
                relative = file_path.relative_to(resolved)
            except ValueError:
                relative = file_path
            if not is_relevant_takeout_path(str(relative)):
                continue
            yield TakeoutEntry(resolved, str(relative), file_path.read_bytes())
        return

    raise FileNotFoundError(f"Takeout path is not a zip or directory: {path}")


def decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def strip_tags(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def truncate_content(content: str, max_chars: int) -> str:
    if len(content) <= max_chars:
        return content
    return content[:max_chars].rstrip() + "\n...[truncated]"


def event_type_from_path(entry_name: str, parsed_activity: bool = False) -> str:
    lowered = entry_name.replace("\\", "/").lower()
    if "saved info" in lowered or "saved_info" in lowered:
        return "saved_info"
    if re.search(r"(^|/)gems?(/|$)", lowered):
        return "gem"
    if "conversation" in lowered or "chat" in lowered:
        return "conversation"
    if "upload" in lowered:
        return "upload"
    if "media" in lowered or "image" in lowered or "video" in lowered:
        return "generated_media"
    if parsed_activity or "my activity" in lowered or "myactivity" in lowered or "gemini apps" in lowered:
        return "activity"
    return "takeout_file"


def value_lines(label: str, value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        cleaned = strip_tags(value)
        return [f"{label}: {cleaned}"] if cleaned else []
    if isinstance(value, list):
        lines: list[str] = []
        for item in value:
            if isinstance(item, dict):
                text = item.get("name") or item.get("title") or item.get("text") or item.get("url") or compact_json(item)
            else:
                text = str(item)
            cleaned = strip_tags(text)
            if cleaned:
                lines.append(f"{label}: {cleaned}")
        return lines
    if isinstance(value, dict):
        return [f"{label}: {compact_json(value)}"]
    return [f"{label}: {value}"]


def looks_like_activity_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    keys = set(item)
    return bool({"header", "title", "time", "titleUrl", "products", "subtitles", "details"} & keys)


def activity_item_content(item: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, label in [
        ("header", "Header"),
        ("title", "Title"),
        ("time", "Time"),
        ("titleUrl", "URL"),
        ("description", "Description"),
    ]:
        lines.extend(value_lines(label, item.get(key)))
    for key, label in [
        ("products", "Product"),
        ("subtitles", "Subtitle"),
        ("details", "Detail"),
        ("attachments", "Attachment"),
    ]:
        lines.extend(value_lines(label, item.get(key)))
    lines.append("Raw JSON:")
    lines.append(json.dumps(item, ensure_ascii=False, indent=2, sort_keys=True))
    return "\n".join(lines)


def title_from_activity_item(item: dict[str, Any], fallback: str) -> str:
    title = strip_tags(str(item.get("title") or ""))
    header = strip_tags(str(item.get("header") or ""))
    time = strip_tags(str(item.get("time") or ""))
    if title and time:
        return f"{title} ({time})"
    if title:
        return title
    if header and time:
        return f"{header} ({time})"
    return fallback


def parse_json_records(entry: TakeoutEntry, account: str, options: GeminiTakeoutOptions) -> list[RawRecord]:
    text = decode_text(entry.data)
    payload = json.loads(text)
    source_name = source_name_for_account(account, options.source_name)
    fallback_title = Path(entry.entry_name).name

    if isinstance(payload, list) and all(looks_like_activity_item(item) for item in payload):
        records: list[RawRecord] = []
        for index, item in enumerate(payload):
            content = truncate_content(redact_text(activity_item_content(item)), options.max_chars)
            stable = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
            records.append(
                RawRecord(
                    source_name=source_name,
                    source_type="gemini_takeout",
                    event_type=event_type_from_path(entry.entry_name, parsed_activity=True),
                    title=title_from_activity_item(item, fallback=f"{fallback_title} #{index + 1}"),
                    content=content,
                    source_ref=f"{entry.archive_path}!{entry.entry_name}#{index}",
                    external_id=f"gemini-takeout:{account}:{entry.entry_name}:{index}:{stable}",
                    occurred_at=item.get("time") if isinstance(item.get("time"), str) else None,
                    metadata={
                        "account": account,
                        "takeout_path": str(entry.archive_path),
                        "entry_name": entry.entry_name,
                        "item_index": index,
                        "parser": "my_activity_json",
                    },
                )
            )
        return records

    content = truncate_content(redact_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)), options.max_chars)
    stable = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    title = fallback_title
    if isinstance(payload, dict):
        title = strip_tags(str(payload.get("title") or payload.get("name") or fallback_title))
    return [
        RawRecord(
            source_name=source_name,
            source_type="gemini_takeout",
            event_type=event_type_from_path(entry.entry_name),
            title=title,
            content=content,
            source_ref=f"{entry.archive_path}!{entry.entry_name}",
            external_id=f"gemini-takeout:{account}:{entry.entry_name}:file:{stable}",
            metadata={
                "account": account,
                "takeout_path": str(entry.archive_path),
                "entry_name": entry.entry_name,
                "parser": "json_file",
            },
        )
    ]


def parse_html_record(entry: TakeoutEntry, account: str, options: GeminiTakeoutOptions) -> RawRecord:
    parser = PlainTextHTMLParser()
    parser.feed(decode_text(entry.data))
    content = truncate_content(redact_text(parser.text()), options.max_chars)
    stable = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    title = Path(entry.entry_name).name
    return RawRecord(
        source_name=source_name_for_account(account, options.source_name),
        source_type="gemini_takeout",
        event_type=event_type_from_path(entry.entry_name),
        title=title,
        content=content,
        source_ref=f"{entry.archive_path}!{entry.entry_name}",
        external_id=f"gemini-takeout:{account}:{entry.entry_name}:html:{stable}",
        metadata={
            "account": account,
            "takeout_path": str(entry.archive_path),
            "entry_name": entry.entry_name,
            "parser": "html_text",
        },
    )


def parse_text_record(entry: TakeoutEntry, account: str, options: GeminiTakeoutOptions) -> RawRecord:
    content = truncate_content(redact_text(decode_text(entry.data)), options.max_chars)
    stable = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    return RawRecord(
        source_name=source_name_for_account(account, options.source_name),
        source_type="gemini_takeout",
        event_type=event_type_from_path(entry.entry_name),
        title=Path(entry.entry_name).name,
        content=content,
        source_ref=f"{entry.archive_path}!{entry.entry_name}",
        external_id=f"gemini-takeout:{account}:{entry.entry_name}:text:{stable}",
        metadata={
            "account": account,
            "takeout_path": str(entry.archive_path),
            "entry_name": entry.entry_name,
            "parser": "text_file",
        },
    )


def records_from_entry(entry: TakeoutEntry, account: str, options: GeminiTakeoutOptions) -> list[RawRecord]:
    suffix = Path(entry.entry_name).suffix.lower()
    if suffix == ".json":
        return parse_json_records(entry, account, options)
    if suffix in {".html", ".htm"}:
        return [parse_html_record(entry, account, options)]
    return [parse_text_record(entry, account, options)]


def import_gemini_takeout(
    target_conn: sqlite3.Connection,
    paths: list[Path],
    account: str,
    options: GeminiTakeoutOptions | None = None,
) -> ImportResult:
    from agent_memory_graph.db import insert_raw_record

    normalized_account = account.lower()
    options = options or GeminiTakeoutOptions()
    inserted = 0
    skipped = 0
    failed = 0
    errors: list[str] = []

    for path in paths:
        try:
            entries = list(iter_takeout_entries(path))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            errors.append(f"{path}: {type(exc).__name__}: {exc}")
            continue

        for entry in entries:
            try:
                for record in records_from_entry(entry, normalized_account, options):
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
                errors.append(f"{entry.archive_path}!{entry.entry_name}: {type(exc).__name__}: {exc}")

    return ImportResult(inserted=inserted, skipped=skipped, failed=failed, errors=errors[:50])
