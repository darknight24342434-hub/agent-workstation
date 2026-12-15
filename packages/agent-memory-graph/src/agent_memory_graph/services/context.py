from __future__ import annotations

from datetime import datetime
from pathlib import Path

from agent_memory_graph.db import get_raw_event, search_raw_events


def build_context_bundle(conn, query: str, limit: int = 8, scope: str = "important") -> str:
    results = search_raw_events(conn, query, limit=limit, scope=scope)
    now = datetime.now().isoformat(timespec="seconds")
    lines = [
        "# Agent Context Bundle",
        "",
        f"- Query: `{query}`",
        f"- Scope: `{scope}`",
        f"- Generated at: {now}",
        f"- Result count: {len(results)}",
        "",
    ]
    for index, result in enumerate(results, start=1):
        event = get_raw_event(conn, int(result["id"]))
        if not event:
            continue
        content = event["content"].strip()
        if len(content) > 4000:
            content = content[:4000].rstrip() + "\n...[truncated]"
        lines.extend(
            [
                f"## {index}. {event['title']}",
                "",
                f"- Event ID: {event['id']}",
                f"- Source: {event['source_name']} ({event['source_type']})",
                f"- Importance: {event.get('importance_tier') or 'unranked'} ({event.get('importance_score') or 0})",
                f"- Source ref: `{event['source_ref']}`",
                f"- Imported at: {event['imported_at']}",
                "",
                "```text",
                content,
                "```",
                "",
            ]
        )
    return "\n".join(lines)


def write_context_bundle(exports_dir: Path, query: str, content: str) -> Path:
    exports_dir.mkdir(parents=True, exist_ok=True)
    safe_name = "".join(ch if ch.isalnum() else "-" for ch in query).strip("-")[:48] or "context"
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = exports_dir / f"context-{timestamp}-{safe_name}.md"
    path.write_text(content, encoding="utf-8")
    return path
