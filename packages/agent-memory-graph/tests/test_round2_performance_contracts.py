from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.mark.xfail(
    reason="saved-info import still does a pre-insert SELECT per generated record instead of relying on INSERT OR IGNORE/bulk dedupe",
    strict=True,
)
def test_saved_info_import_avoids_per_record_existence_queries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_memory_graph.importers import gemini_saved_info

    capture_path = tmp_path / "gemini-saved-info-source-a.json"
    capture_path.write_text(
        json.dumps(
            {
                "account": "source-a",
                "captured_at": "2026-07-03T00:00:00",
                "items": [{"text": "alpha"}, {"text": "beta"}],
            }
        ),
        encoding="utf-8",
    )

    class EmptyCursor:
        def fetchone(self) -> None:
            return None

    class SpyConnection:
        def __init__(self) -> None:
            self.existence_queries = 0

        def execute(self, sql: str, params: object = ()) -> EmptyCursor:
            if "SELECT 1 FROM raw_events" in sql:
                self.existence_queries += 1
            return EmptyCursor()

    conn = SpyConnection()

    monkeypatch.setattr("agent_memory_graph.db.insert_raw_record", lambda _conn, _record: True)

    result = gemini_saved_info.import_gemini_saved_info(conn, [capture_path])

    assert result.inserted == 2
    assert conn.existence_queries == 0


@pytest.mark.xfail(
    reason="context bundle hydration still calls get_raw_event once per search result, creating an N+1 query pattern",
    strict=True,
)
def test_context_bundle_batches_result_hydration(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_memory_graph.services import context

    monkeypatch.setattr(
        context,
        "search_raw_events",
        lambda _conn, _query, limit, scope: [{"id": index} for index in range(1, limit + 1)],
    )

    calls: list[int] = []

    def fake_get_raw_event(_conn: object, event_id: int) -> dict[str, object]:
        calls.append(event_id)
        return {
            "id": event_id,
            "title": f"title {event_id}",
            "source_name": "source",
            "source_type": "test",
            "importance_tier": "core",
            "importance_score": 1,
            "source_ref": f"ref:{event_id}",
            "imported_at": "2026-07-03T00:00:00",
            "content": "content",
        }

    monkeypatch.setattr(context, "get_raw_event", fake_get_raw_event)

    bundle = context.build_context_bundle(object(), "query", limit=5)

    assert "Result count: 5" in bundle
    assert len(calls) <= 1
