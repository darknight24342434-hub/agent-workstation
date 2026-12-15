from __future__ import annotations

from pathlib import Path

import pytest

from agent_memory_graph.paths import default_db_path, default_exports_dir


@pytest.mark.xfail(
    reason="default paths are bound to the caller cwd instead of the installed/project root",
    strict=True,
)
def test_default_paths_do_not_change_when_called_from_an_unrelated_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    expected_db = project_root / "data" / "db" / "memory.sqlite3"
    expected_exports = project_root / "data" / "exports"

    monkeypatch.chdir(tmp_path)

    assert default_db_path() == expected_db
    assert default_exports_dir() == expected_exports
