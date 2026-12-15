# Agent Workstation

Tools for running a single-person, multi-agent AI workstation: local language models on one GPU, and a shared memory layer for coding agents.

| Package | What it does |
| --- | --- |
| [`packages/llmt`](packages/llmt) | One OpenAI-compatible gateway in front of several local model backends, a GPU guard that yields VRAM to active workloads, and a local LoRA SFT queue with blind A/B evaluation. |
| [`packages/agent-memory-graph`](packages/agent-memory-graph) | A local-first SQLite store that unifies event histories from Codex, Claude Code, Gemini and project files, with tiered retrieval and credential redaction. |

Each package is independent and has its own README, `pyproject.toml`, and tests.

## Requirements

- Python 3.11 or newer
- `pytest` to run the test suites

## Running the tests

```
python run_all_tests.py
```

This runs every package's suite in turn and exits non-zero if any fail.

## License

MIT. See [LICENSE](LICENSE).
