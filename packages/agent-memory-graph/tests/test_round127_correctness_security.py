from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pytest

from agent_memory_graph.cli import cmd_import_dir


def test_import_dir_does_not_follow_symlink_outside_import_root(tmp_path: Path) -> None:
    outside = tmp_path / "outside_secret.md"
    outside.write_text("outside secret should not be imported", encoding="utf-8")

    root = tmp_path / "import_root"
    root.mkdir()
    link = root / "benign.md"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation is not available on this platform: {exc}")

    db_path = tmp_path / "memory.sqlite3"
    args = argparse.Namespace(db=db_path, path=root, source="local", recursive=False)

    exit_code = cmd_import_dir(args)

    assert exit_code == 0
    with sqlite3.connect(db_path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM raw_events WHERE source_ref = ?",
            (str(outside.resolve()),),
        ).fetchone()[0]
    assert count == 0
