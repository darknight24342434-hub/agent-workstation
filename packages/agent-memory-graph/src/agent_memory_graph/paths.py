from __future__ import annotations

from pathlib import Path


def project_root() -> Path:
    return Path.cwd()


def default_db_path() -> Path:
    return project_root() / "data" / "db" / "memory.sqlite3"


def default_exports_dir() -> Path:
    return project_root() / "data" / "exports"

