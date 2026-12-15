# -*- coding: utf-8 -*-
"""teamrun_tick.py - scheduled entry (every minute): advance every running team run once.

One JSON line goes to stdout. Exit code 0 even when another tick holds the lock (busy is normal).
Nothing here reads the dispatch token; dispatch goes through forge.cmd_assign like every other path.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import forge  # noqa: E402
import teamrun  # noqa: E402


def main():
    report = teamrun.tick(forge)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
