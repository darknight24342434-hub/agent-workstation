from __future__ import annotations

import json
import tempfile
import zipfile
from pathlib import Path

import pytest

from agent_memory_graph.db import connect, initialize_db, search_raw_events
from agent_memory_graph.importers.gemini_takeout import import_gemini_takeout
from agent_memory_graph.redaction import redact_text


@pytest.mark.xfail(reason="Gemini Takeout importer has no per-entry or total decompressed-size limit yet", strict=True)
def test_gemini_takeout_rejects_oversized_zip_entry() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        archive_path = root / "takeout-source-a.zip"
        large_text = "quota timeout retry " * 200_000
        payload = [
            {
                "header": "Gemini Apps",
                "title": "Prompt",
                "time": "2026-07-03T00:00:00Z",
                "details": [{"name": "Prompt", "text": large_text}],
            }
        ]
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("Takeout/Gemini Apps/My Activity.json", json.dumps(payload))

        db_path = root / "memory.sqlite3"
        initialize_db(db_path)
        with connect(db_path) as conn:
            result = import_gemini_takeout(conn, [archive_path], account="source-a")
            matches = search_raw_events(conn, "quota timeout retry", limit=10, scope="all")

        assert result.inserted == 0
        assert result.failed == 1
        assert matches == []


@pytest.mark.xfail(reason="Authorization/Cookie header forms are not fully redacted yet", strict=True)
def test_redacts_authorization_and_cookie_headers() -> None:
    bearer = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.signature"
    cookie = "sessionid=abc123; refresh_token=def456"
    text = f"Authorization: Bearer {bearer}\nCookie: {cookie}"

    redacted = redact_text(text)

    assert bearer not in redacted
    assert "abc123" not in redacted
    assert "def456" not in redacted
