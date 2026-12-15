# Architecture

Agent Memory Graph is a local-first package for collecting, searching, and ranking agent event history. Importers normalize source records and redact common credentials before writing them to SQLite. The query and context services read those records without removing the source history.

```mermaid
flowchart LR
    A[Agent and project histories] --> B[Importers]
    B --> C[Redaction and normalization]
    C --> D[(SQLite raw events)]
    D --> E[Search and context]
    D --> F[Importance tiers]
    E --> G[CLI output and context bundle]
```

The package is designed to unify histories from Codex, Claude Code, Gemini, Hermes, and local project files. Source-specific importers can be added without changing the event storage model. SQLite is the only runtime dependency; all data remains on the local machine unless a caller explicitly exports it.

## Main components

- `importers/` reads source formats and creates normalized raw records.
- `redaction.py` removes common credential patterns before persistence.
- `db.py` manages the SQLite schema, inserts, search, and statistics.
- `services/importance.py` assigns `core`, `supporting`, or `archive` tiers.
- `services/context.py` builds a compact context bundle from search results.
- `cli.py` exposes database, import, search, context, and ranking commands.

See [DATA_MODEL.md](DATA_MODEL.md), [INGESTION_CONTRACT.md](INGESTION_CONTRACT.md), and [SECURITY.md](SECURITY.md) for the related contracts.
