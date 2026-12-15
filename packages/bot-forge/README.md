# BotForge

BotForge is a Python agent orchestration engine. It combines configurable model engines, durable task state, multi-team plans, execution and review receipts, untrusted-content fencing, a bundled TalkBox dialogue protocol, and a live development dashboard.

## Requirements

- Python 3.11 or newer
- `pytest` to run the included offline regression suites
- Optional model CLIs and local services configured by the operator

The core package has no mandatory third-party runtime dependencies. It uses the Python standard library and invokes configured tools only when a workflow requires them.

## Quick start

Run commands from this directory. The engine stores its working data under the selected BotForge home. Set `BOTFORGE_HOME` to use a different data root, `BOTFORGE_REPORTS_DIR` for live reports, and `TOOLPATHS_JSON` for an explicit tool registry.

```console
python forge.py --help
python forge.py status
python forge.py bot-list
python forge.py tas\x6b-list
```

The CLI is implemented in `forge.py`; `forge_json.py` supplies structured JSON operations for automation. `agents.py` manages external agent sessions, `settings.py` validates configuration, and `toolpath.py` resolves installed executables. Tool lookup honors an explicitly supplied `TOOLPATHS_JSON` registry, then falls back to `BOTFORGE_<NAME>_BIN` or the executable on `PATH`. See `toolpaths.example.json` for the registry shape.

## Orchestration

- `chief.py` analyzes requests, chooses an execution plan, and coordinates the primary workflow.
- `teamrun.py` validates and runs multi-team plans, task dependencies, decision gates, cancellation, and final receipts.
- `roundtable.py` provides multi-engine discussion and model selection helpers.
- `routine_runner.py` and `cronlite.py` support scheduled routines.
- `protocol.py`, `statestore.py`, and `stateops.py` implement event, persistence, and state transition behavior.
- `protected_compare.py` checks protected files and baseline changes.

The orchestration layer treats model output as untrusted input. `fence.py` marks and checks untrusted content boundaries before downstream use; task plans and tool execution still pass through their normal validation paths.

## JSON interface (`forge.py json`)

`python forge.py json <verb>` is the structured entry used by the web board and other automation. stdout carries exactly one UTF-8 JSON document; success exits 0, a refusal prints `{"ok": false, "code", "message", "nextSteps"}` and exits 2.

- Read verbs (`bots`, `bot`, `tasks`, `task`, `pairs`, `pair`, `runs`, `run`, `status`, `timeline`, `request-show`, ...) write no file, take no lock and never touch the network.
- Write verbs (`create`, `assign`, `memory-add`, `memory-forget`, `routine-set`, `upload`, `run-start`, `run-control`, `reply`, `instruct`, `gate-create`, `gate-resolve`, ...) read one JSON object from standard input (`--stdin`), go through the locked, audited state layer, and accept an optional `retry_request` idempotency key.
- There is deliberately no verb that deletes anything. Design rules are recorded in `DECISIONS.md`.

## TalkBox dialogue protocol

`talkbox/talk.py` is the bundled TalkBox protocol module used for paired execution and review dialogue. It defines the supported engine and model table and the turn, timeout, and closure rules consumed by BotForge. The copy is included so the public package does not depend on an adjacent private checkout. `TALKBOX_ROOT` can point to an alternate compatible data root when needed.

## Live Web Board

The development dashboard lives under `web/`. Start it with:

```console
python web/dev_server.py --help
```

`web/board_api.py` adapts engine state for the board, `web/dev_forge_entry.py` connects the development entry point, and `web/index.html` is the dashboard. Fixture JSON is explicitly sample data. The server is intended for local development and testing; configure network exposure and authentication in a deployment environment before making it reachable to other users.

## Tests

Install the test extra and run the upstream offline regression suites:

```console
python -m pip install -e ".[test]"
python -m pytest tests web/tests
```

The web suite includes an offline network guard and local fixtures. Tests requiring unavailable external services should be reported as skipped rather than treated as passing.

## Configuration

- `BOTFORGE_HOME`: data and workspace root; defaults to the package directory.
- `BOTFORGE_REPORTS_DIR`: live report directory; defaults to `<BOTFORGE_HOME>/reports`.
- `LOCAL_LLM_BASE_URL`: local OpenAI-compatible endpoint; defaults to `http://127.0.0.1:8099/v1`.
- `TOOLPATHS_JSON`: optional executable registry. An explicitly supplied fixture remains authoritative for its listed tools.
- `BOTFORGE_<TOOL_NAME>_BIN`: per-tool executable override when a registry has no matching entry.

## License

MIT. See [LICENSE](LICENSE).
