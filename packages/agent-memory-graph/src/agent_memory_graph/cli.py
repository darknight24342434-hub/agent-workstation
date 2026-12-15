from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agent_memory_graph.db import connect, initialize_db, insert_raw_record, search_raw_events, stats
from agent_memory_graph.importers.codex import import_recent_codex_threads
from agent_memory_graph.importers.files import build_file_record, is_supported_text_file, should_skip_path
from agent_memory_graph.importers.gemini import GeminiImportOptions, import_gemini_factory_roots
from agent_memory_graph.importers.gemini_saved_info import GeminiSavedInfoOptions, import_gemini_saved_info
from agent_memory_graph.importers.gemini_self_report import GeminiSelfReportOptions, import_gemini_self_report
from agent_memory_graph.importers.gemini_takeout import GeminiTakeoutOptions, import_gemini_takeout
from agent_memory_graph.importers.hermes import import_hermes_state
from agent_memory_graph.paths import default_db_path, default_exports_dir
from agent_memory_graph.services.context import build_context_bundle, write_context_bundle
from agent_memory_graph.services.discovery import discover_sources, render_inventory_markdown, write_inventory_report
from agent_memory_graph.services.importance import VALID_SCOPES, importance_stats, rank_events


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="amg", description="AgentMemoryGraph CLI")
    parser.add_argument("--db", type=Path, default=default_db_path(), help="SQLite database path.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("init", help="Initialize the local database.")

    import_file = subparsers.add_parser("import-file", help="Import one local text file.")
    import_file.add_argument("path", type=Path)
    import_file.add_argument("--source", default="local", help="Source name.")

    import_dir = subparsers.add_parser("import-dir", help="Import supported text files from a directory.")
    import_dir.add_argument("path", type=Path)
    import_dir.add_argument("--source", default="local", help="Source name.")
    import_dir.add_argument("--recursive", action="store_true", help="Import files recursively.")

    import_codex = subparsers.add_parser("import-codex", help="Import recent Codex threads from local Codex state.")
    import_codex.add_argument("--state-db", type=Path, default=Path.home() / ".codex" / "state_5.sqlite")
    import_codex.add_argument("--limit", type=int, default=100, help="Max recent threads to import.")
    import_codex.add_argument("--offset", type=int, default=0, help="Offset in recent-thread ordering.")
    import_codex.add_argument("--messages-per-thread", type=int, default=20)
    import_codex.add_argument("--max-message-chars", type=int, default=4000)
    import_codex.add_argument("--commit-every", type=int, default=100)

    import_gemini = subparsers.add_parser("import-gemini-factory", help="Import Gemini factory logs/manifests/reports by account.")
    import_gemini.add_argument("--root", action="append", type=Path, default=[], help="Gemini factory root. Can be repeated.")
    import_gemini.add_argument("--max-files", type=int, default=500)
    import_gemini.add_argument("--max-chars", type=int, default=8000)
    import_gemini.add_argument("--include-profiles", action="store_true", help="Allow browser profile files. Default skips profiles.")
    import_gemini.add_argument("--include-unknown-account", action="store_true", help="Import files without an account label in the path.")
    import_gemini.add_argument("--all-text", action="store_true", help="Import all supported text files instead of only likely logs/manifests/reports.")

    import_gemini_takeout = subparsers.add_parser("import-gemini-takeout", help="Import Google Takeout Gemini Apps/Gems data.")
    import_gemini_takeout.add_argument("path", nargs="+", type=Path, help="Takeout zip or extracted Takeout folder. Can pass multiple paths.")
    import_gemini_takeout.add_argument("--account", required=True, help="Account label, for example source-a.")
    import_gemini_takeout.add_argument("--source-name", help="Override source name. Default: gemini_web_<account>.")
    import_gemini_takeout.add_argument("--max-chars", type=int, default=12000)
    import_gemini_takeout.add_argument("--rank", action="store_true", help="Rank newly imported raw events after import.")

    import_gemini_saved = subparsers.add_parser("import-gemini-saved-info", help="Import browser-captured Gemini Saved info JSON files.")
    import_gemini_saved.add_argument("path", nargs="+", type=Path, help="Capture JSON file or directory containing gemini-saved-info-*.json.")
    import_gemini_saved.add_argument("--source-name", help="Override source name. Default: gemini_web_<account> from each capture.")
    import_gemini_saved.add_argument("--max-chars", type=int, default=12000)
    import_gemini_saved.add_argument("--rank", action="store_true", help="Rank newly imported raw events after import.")

    import_gemini_self = subparsers.add_parser("import-gemini-self-report", help="Import Gemini chat-window self-report memory JSON files.")
    import_gemini_self.add_argument("path", nargs="+", type=Path, help="Capture JSON file or directory containing gemini-self-report-*.json.")
    import_gemini_self.add_argument("--source-name", help="Override source name. Default: gemini_self_report_<account> from each capture.")
    import_gemini_self.add_argument("--max-chars", type=int, default=30000)
    import_gemini_self.add_argument("--rank", action="store_true", help="Rank newly imported raw events after import.")

    import_hermes = subparsers.add_parser("import-hermes", help="Import Hermes sessions/messages from local state.db.")
    import_hermes.add_argument("--state-db", type=Path, default=Path.home() / ".hermes" / "state.db")
    import_hermes.add_argument("--source-name", default="hermes")
    import_hermes.add_argument("--max-message-chars", type=int, default=8000)
    import_hermes.add_argument("--commit-every", type=int, default=500)

    search = subparsers.add_parser("search", help="Search raw events.")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--scope", choices=sorted(VALID_SCOPES), default="important")

    context = subparsers.add_parser("context", help="Export an Agent context bundle from search results.")
    context.add_argument("query")
    context.add_argument("--limit", type=int, default=8)
    context.add_argument("--scope", choices=sorted(VALID_SCOPES), default="important")
    context.add_argument("--exports-dir", type=Path, default=default_exports_dir())

    rank = subparsers.add_parser("rank-importance", help="Rank raw events into core/supporting/archive tiers.")
    rank.add_argument("--profile", default="continuity")
    rank.add_argument("--batch-size", type=int, default=1000)
    rank.add_argument("--only-unranked", action="store_true")
    rank.add_argument("--limit", type=int)

    subparsers.add_parser("importance-stats", help="Show importance tier counts by source.")

    discover = subparsers.add_parser("discover-sources", help="Discover local candidate data sources.")
    discover.add_argument("--include-wsl", action="store_true", help="Also probe known WSL UNC paths.")
    discover.add_argument("--root", action="append", type=Path, default=[], help="Extra root to scan for source keywords.")
    discover.add_argument("--max-files", type=int, default=2500, help="Max files counted per candidate.")
    discover.add_argument("--exports-dir", type=Path, default=default_exports_dir())

    subparsers.add_parser("stats", help="Show database counts.")
    return parser.parse_args(argv)


def ensure_db(db_path: Path) -> None:
    initialize_db(db_path)


def cmd_init(args: argparse.Namespace) -> int:
    initialize_db(args.db)
    print(f"Initialized database: {args.db}")
    return 0


def cmd_import_file(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    path = args.path
    if not path.exists():
        print(f"File not found: {path}", file=sys.stderr)
        return 2
    if not is_supported_text_file(path):
        print(f"Unsupported file type: {path}", file=sys.stderr)
        return 2
    record = build_file_record(path, args.source)
    with connect(args.db) as conn:
        inserted = insert_raw_record(conn, record)
    status = "inserted" if inserted else "skipped"
    print(f"{status}: {path}")
    return 0


def cmd_import_dir(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    root = args.path
    if not root.exists() or not root.is_dir():
        print(f"Directory not found: {root}", file=sys.stderr)
        return 2
    paths = root.rglob("*") if args.recursive else root.glob("*")
    inserted = 0
    skipped = 0
    failed = 0
    with connect(args.db) as conn:
        for path in paths:
            try:
                relative_path = path.relative_to(root)
            except ValueError:
                relative_path = path
            if should_skip_path(relative_path):
                continue
            if not is_supported_text_file(path):
                continue
            try:
                record = build_file_record(path, args.source)
                if insert_raw_record(conn, record):
                    inserted += 1
                else:
                    skipped += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"failed: {path}: {exc}", file=sys.stderr)
    print(f"inserted={inserted} skipped={skipped} failed={failed}")
    return 0 if failed == 0 else 1


def cmd_import_codex(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    if not args.state_db.exists():
        print(f"Codex state database not found: {args.state_db}", file=sys.stderr)
        return 2
    with connect(args.db) as conn:
        result = import_recent_codex_threads(
            conn,
            args.state_db,
            limit=args.limit,
            offset=args.offset,
            messages_per_thread=args.messages_per_thread,
            max_message_chars=args.max_message_chars,
            commit_every=args.commit_every,
        )
    print(f"inserted={result.inserted} skipped={result.skipped} failed={result.failed}")
    for error in result.errors[:10]:
        print(f"warning: {error}", file=sys.stderr)
    return 0 if result.failed == 0 else 1


def cmd_import_gemini_factory(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    roots = args.root or [Path.home() / ".local" / "share" / "gemini-factory"]
    options = GeminiImportOptions(
        max_files=args.max_files,
        max_chars=args.max_chars,
        include_profiles=args.include_profiles,
        require_account=not args.include_unknown_account,
        only_interesting=not args.all_text,
    )
    with connect(args.db) as conn:
        result = import_gemini_factory_roots(conn, roots, options)
    print(f"inserted={result.inserted} skipped={result.skipped} failed={result.failed}")
    for error in result.errors[:10]:
        print(f"warning: {error}", file=sys.stderr)
    return 0 if result.failed == 0 else 1


def cmd_import_gemini_takeout(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    options = GeminiTakeoutOptions(max_chars=args.max_chars, source_name=args.source_name)
    with connect(args.db) as conn:
        result = import_gemini_takeout(conn, args.path, account=args.account, options=options)
        ranked = None
        if args.rank:
            ranked = rank_events(conn, only_unranked=True)
    print(f"inserted={result.inserted} skipped={result.skipped} failed={result.failed}")
    if ranked is not None:
        print(f"ranked={ranked.processed}")
    for error in result.errors[:10]:
        print(f"warning: {error}", file=sys.stderr)
    return 0 if result.failed == 0 else 1


def cmd_import_gemini_saved_info(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    options = GeminiSavedInfoOptions(max_chars=args.max_chars, source_name=args.source_name)
    with connect(args.db) as conn:
        result = import_gemini_saved_info(conn, args.path, options=options)
        ranked = None
        if args.rank:
            ranked = rank_events(conn, only_unranked=True)
    print(f"inserted={result.inserted} skipped={result.skipped} failed={result.failed}")
    if ranked is not None:
        print(f"ranked={ranked.processed}")
    for error in result.errors[:10]:
        print(f"warning: {error}", file=sys.stderr)
    return 0 if result.failed == 0 else 1


def cmd_import_gemini_self_report(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    options = GeminiSelfReportOptions(max_chars=args.max_chars, source_name=args.source_name)
    with connect(args.db) as conn:
        result = import_gemini_self_report(conn, args.path, options=options)
        ranked = None
        if args.rank:
            ranked = rank_events(conn, only_unranked=True)
    print(f"inserted={result.inserted} skipped={result.skipped} failed={result.failed}")
    if ranked is not None:
        print(f"ranked={ranked.processed}")
    for error in result.errors[:10]:
        print(f"warning: {error}", file=sys.stderr)
    return 0 if result.failed == 0 else 1


def cmd_import_hermes(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    if not args.state_db.exists():
        print(f"Hermes state database not found: {args.state_db}", file=sys.stderr)
        return 2
    with connect(args.db) as conn:
        result = import_hermes_state(
            conn,
            args.state_db,
            source_name=args.source_name,
            max_message_chars=args.max_message_chars,
            commit_every=args.commit_every,
        )
    print(f"inserted={result.inserted} skipped={result.skipped} failed={result.failed}")
    for error in result.errors[:10]:
        print(f"warning: {error}", file=sys.stderr)
    return 0 if result.failed == 0 else 1


def cmd_search(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    with connect(args.db) as conn:
        results = search_raw_events(conn, args.query, limit=args.limit, scope=args.scope)
    for result in results:
        print(f"[{result['id']}] {result['title']} | {result['source_name']} | {result['source_ref']}")
        print(f"    {result['snippet']}")
    if not results:
        print("No results.")
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    with connect(args.db) as conn:
        content = build_context_bundle(conn, args.query, limit=args.limit, scope=args.scope)
    path = write_context_bundle(args.exports_dir, args.query, content)
    print(f"Wrote context bundle: {path}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    with connect(args.db) as conn:
        counts = stats(conn)
    for key, value in counts.items():
        print(f"{key}: {value}")
    return 0


def cmd_rank_importance(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    with connect(args.db) as conn:
        result = rank_events(
            conn,
            profile=args.profile,
            batch_size=args.batch_size,
            only_unranked=args.only_unranked,
            limit=args.limit,
        )
    print(f"processed={result.processed}")
    for tier in ["core", "supporting", "archive"]:
        print(f"{tier}: {result.counts[tier]}")
    return 0


def cmd_importance_stats(args: argparse.Namespace) -> int:
    ensure_db(args.db)
    with connect(args.db) as conn:
        rows = importance_stats(conn)
    if not rows:
        print("No ranked events.")
        return 0
    for row in rows:
        print(f"{row['source_name']}\t{row['tier']}\t{row['count']}")
    return 0


def cmd_discover_sources(args: argparse.Namespace) -> int:
    candidates = discover_sources(
        Path.cwd(),
        include_wsl=args.include_wsl,
        extra_roots=args.root,
        max_files_per_candidate=args.max_files,
    )
    report = render_inventory_markdown(candidates)
    path = write_inventory_report(args.exports_dir, report)
    existing = [candidate for candidate in candidates if candidate.exists]
    print(f"Wrote source inventory: {path}")
    print(f"candidates={len(candidates)} existing={len(existing)}")
    for candidate in existing[:12]:
        print(
            f"- {candidate.category}: {candidate.path} "
            f"(text_files={candidate.supported_text_count}, sensitive_names={candidate.sensitive_name_count})"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv if argv is not None else sys.argv[1:])
    handlers = {
        "init": cmd_init,
        "import-file": cmd_import_file,
        "import-dir": cmd_import_dir,
        "import-codex": cmd_import_codex,
        "import-gemini-factory": cmd_import_gemini_factory,
        "import-gemini-saved-info": cmd_import_gemini_saved_info,
        "import-gemini-self-report": cmd_import_gemini_self_report,
        "import-gemini-takeout": cmd_import_gemini_takeout,
        "import-hermes": cmd_import_hermes,
        "search": cmd_search,
        "context": cmd_context,
        "rank-importance": cmd_rank_importance,
        "importance-stats": cmd_importance_stats,
        "discover-sources": cmd_discover_sources,
        "stats": cmd_stats,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
