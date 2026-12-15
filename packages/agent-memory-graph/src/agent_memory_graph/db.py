from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from agent_memory_graph.importers.base import RawRecord
from agent_memory_graph.importers.files import content_hash


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS raw_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id),
    external_id TEXT,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    occurred_at TEXT,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_id, external_id),
    UNIQUE(source_id, content_hash)
);

CREATE INDEX IF NOT EXISTS idx_raw_events_source_event_type
ON raw_events(source_id, event_type);

CREATE VIRTUAL TABLE IF NOT EXISTS raw_events_fts
USING fts5(title, content, source_ref, content='raw_events', content_rowid='id');

CREATE TRIGGER IF NOT EXISTS raw_events_ai AFTER INSERT ON raw_events BEGIN
    INSERT INTO raw_events_fts(rowid, title, content, source_ref)
    VALUES (new.id, new.title, new.content, new.source_ref);
END;

CREATE TRIGGER IF NOT EXISTS raw_events_ad AFTER DELETE ON raw_events BEGIN
    INSERT INTO raw_events_fts(raw_events_fts, rowid, title, content, source_ref)
    VALUES ('delete', old.id, old.title, old.content, old.source_ref);
END;

CREATE TRIGGER IF NOT EXISTS raw_events_au AFTER UPDATE ON raw_events BEGIN
    INSERT INTO raw_events_fts(raw_events_fts, rowid, title, content, source_ref)
    VALUES ('delete', old.id, old.title, old.content, old.source_ref);
    INSERT INTO raw_events_fts(rowid, title, content, source_ref)
    VALUES (new.id, new.title, new.content, new.source_ref);
END;

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER REFERENCES projects(id),
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'todo',
    source_event_id INTEGER REFERENCES raw_events(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    canonical_name TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    source_event_id INTEGER REFERENCES raw_events(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_type TEXT NOT NULL,
    subject_id INTEGER NOT NULL,
    predicate TEXT NOT NULL,
    object_type TEXT NOT NULL,
    object_id INTEGER NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    source_event_id INTEGER REFERENCES raw_events(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS event_importance (
    event_id INTEGER PRIMARY KEY REFERENCES raw_events(id) ON DELETE CASCADE,
    tier TEXT NOT NULL CHECK (tier IN ('core', 'supporting', 'archive')),
    score REAL NOT NULL,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    ranked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_event_importance_tier_event_id
ON event_importance(tier, event_id);

CREATE INDEX IF NOT EXISTS idx_event_importance_score
ON event_importance(score DESC);
"""


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        try:
            super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()
        return False


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=60, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 60000")
    return conn


def initialize_db(db_path: Path) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)


def get_or_create_source(conn: sqlite3.Connection, name: str, source_type: str) -> int:
    row = conn.execute("SELECT id FROM sources WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO sources(name, type) VALUES (?, ?)",
        (name, source_type),
    )
    return int(cur.lastrowid)


def insert_raw_record(conn: sqlite3.Connection, record: RawRecord) -> bool:
    source_id = get_or_create_source(conn, record.source_name, record.source_type)
    digest = content_hash(record.content)
    metadata = json.dumps(record.metadata, ensure_ascii=False, sort_keys=True)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO raw_events(
            source_id, external_id, event_type, title, content, content_hash,
            source_ref, metadata_json, occurred_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source_id,
            record.external_id,
            record.event_type,
            record.title,
            record.content,
            digest,
            record.source_ref,
            metadata,
            record.occurred_at,
        ),
    )
    return cur.rowcount == 1


def fts_query(query: str) -> str:
    terms = re.findall(r"[\w\u4e00-\u9fff]+", query, flags=re.UNICODE)
    return " AND ".join(terms) if terms else query


def has_cjk(query: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", query))


def scope_filter_sql(scope: str) -> tuple[str, str]:
    if scope == "all":
        return "LEFT JOIN event_importance ON event_importance.event_id = raw_events.id", ""
    if scope == "important":
        return (
            "JOIN event_importance ON event_importance.event_id = raw_events.id",
            "AND event_importance.tier IN ('core', 'supporting')",
        )
    if scope in {"core", "supporting", "archive"}:
        return (
            "JOIN event_importance ON event_importance.event_id = raw_events.id",
            "AND event_importance.tier = ?",
        )
    raise ValueError(f"Unsupported search scope: {scope}")


def like_search_raw_events(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    importance_join: str,
    scope_clause: str,
    scope_params: tuple[str, ...],
) -> list[sqlite3.Row]:
    like = f"%{query}%"
    return conn.execute(
        f"""
        SELECT
            raw_events.id,
            raw_events.title,
            raw_events.source_ref,
            raw_events.imported_at,
            sources.name AS source_name,
            event_importance.tier AS importance_tier,
            event_importance.score AS importance_score,
            substr(raw_events.content, 1, 240) AS snippet
        FROM raw_events
        JOIN sources ON sources.id = raw_events.source_id
        {importance_join}
        WHERE (raw_events.title LIKE ? OR raw_events.content LIKE ? OR raw_events.source_ref LIKE ?)
        {scope_clause}
        ORDER BY
            CASE COALESCE(event_importance.tier, '')
                WHEN 'core' THEN 0
                WHEN 'supporting' THEN 1
                WHEN 'archive' THEN 2
                ELSE 3
            END,
            COALESCE(event_importance.score, 0) DESC,
            raw_events.imported_at DESC
        LIMIT ?
        """,
        (like, like, like, *scope_params, limit),
    ).fetchall()


def search_raw_events(conn: sqlite3.Connection, query: str, limit: int = 10, scope: str = "important") -> list[dict[str, Any]]:
    match_query = fts_query(query)
    if not match_query:
        return []
    importance_join, scope_clause = scope_filter_sql(scope)
    scope_params: tuple[str, ...] = (scope,) if scope in {"core", "supporting", "archive"} else ()
    try:
        rows = conn.execute(
            f"""
            SELECT
                raw_events.id,
                raw_events.title,
                raw_events.source_ref,
                raw_events.imported_at,
                sources.name AS source_name,
                event_importance.tier AS importance_tier,
                event_importance.score AS importance_score,
                snippet(raw_events_fts, 1, '[', ']', '...', 18) AS snippet
            FROM raw_events_fts
            JOIN raw_events ON raw_events.id = raw_events_fts.rowid
            JOIN sources ON sources.id = raw_events.source_id
            {importance_join}
            WHERE raw_events_fts MATCH ?
            {scope_clause}
            ORDER BY
                CASE COALESCE(event_importance.tier, '')
                    WHEN 'core' THEN 0
                    WHEN 'supporting' THEN 1
                    WHEN 'archive' THEN 2
                    ELSE 3
                END,
                bm25(raw_events_fts),
                COALESCE(event_importance.score, 0) DESC
            LIMIT ?
            """,
            (match_query, *scope_params, limit),
        ).fetchall()
        if not rows and has_cjk(query):
            rows = like_search_raw_events(conn, query, limit, importance_join, scope_clause, scope_params)
    except sqlite3.OperationalError:
        rows = like_search_raw_events(conn, query, limit, importance_join, scope_clause, scope_params)
    return [dict(row) for row in rows]


def get_raw_event(conn: sqlite3.Connection, event_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT
            raw_events.*,
            sources.name AS source_name,
            sources.type AS source_type,
            event_importance.tier AS importance_tier,
            event_importance.score AS importance_score
        FROM raw_events
        JOIN sources ON sources.id = raw_events.source_id
        LEFT JOIN event_importance ON event_importance.event_id = raw_events.id
        WHERE raw_events.id = ?
        """,
        (event_id,),
    ).fetchone()
    return dict(row) if row else None


def stats(conn: sqlite3.Connection) -> dict[str, int]:
    result: dict[str, int] = {}
    for table in ["sources", "raw_events", "event_importance", "projects", "tasks", "entities", "relations"]:
        result[table] = int(conn.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()["count"])
    return result
