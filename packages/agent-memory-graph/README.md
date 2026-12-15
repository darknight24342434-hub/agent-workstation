# Agent Memory Graph

Agent Memory Graph is a local-first Python package for unifying event histories from Codex, Claude Code, Gemini, Hermes, and local project files. It stores normalized events in SQLite and organizes retrieval into three tiers: `core`, `supporting`, and `archive`.

## Features

- Import and search local agent and project history.
- Keep source events in SQLite while ranking them for focused retrieval.
- Build compact context bundles from search results.
- Redact common credential patterns before persistence.
- Run locally with Python 3.11 or newer; SQLite is included with Python.

## Install

```powershell
python -m pip install .
```

The installation provides the `amg` command. To run from a source checkout:

```powershell
$env:PYTHONPATH = "src"
python -m agent_memory_graph.cli stats
```

## CLI

Initialize the local database and inspect it:

```text
amg init
amg stats
```

Search events and create a context bundle:

```text
amg search "deployment decision"
amg context "current project priorities"
```

Importers accept local input paths or state databases. Examples:

```text
amg import-file path/to/notes.md
amg import-dir path/to/project --recursive
amg import-codex --state-db ~/.codex/state_5.sqlite
amg import-gemini-takeout path/to/takeout.zip --account source-a
amg import-hermes --state-db ~/.hermes/state.db
```

Use `amg --help` and `amg <command> --help` for available options. Importer availability depends on the source adapter included in this package version.

## Configuration

By default, the SQLite database is stored at `data/db/memory.sqlite3` under the current working directory, and context bundles are written beneath `data/exports`. Override the database path with `amg --db path/to/memory.sqlite3`. Supported local state defaults use `Path.home()`; pass explicit paths when your source data lives elsewhere. `config.example.toml` documents the storage, ingestion, search, and context settings for deployments that add a configuration loader.

## Development and tests

Install pytest and run the test suite from the package directory:

```powershell
python -m pip install pytest
$env:PYTHONPATH = "src"
python -m pytest
```

See `docs/` for the architecture, data model, ingestion contract, and security notes.
