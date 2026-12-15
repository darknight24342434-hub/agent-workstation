#!/usr/bin/env python3
"""Run test suites across all three packages in the agent-workstation monorepo."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

PACKAGES = [
    ("llmt", ROOT / "packages" / "llmt", ["tests"], None),
    ("agent-memory-graph", ROOT / "packages" / "agent-memory-graph", ["tests"], "src"),
    ("bot-forge", ROOT / "packages" / "bot-forge", ["tests", "web/tests"], None),
]


def main() -> int:
    overall_rc = 0
    for name, pkg_dir, test_dirs, py_sub in PACKAGES:
        if not pkg_dir.exists():
            print(f"[SKIP] {name}: {pkg_dir} not found")
            continue
        existing_dirs = [d for d in test_dirs if (pkg_dir / d).exists()]
        if not existing_dirs:
            print(f"[SKIP] {name}: no test directories found")
            continue
        env = os.environ.copy()
        if py_sub:
            extra = str(pkg_dir / py_sub)
            env["PYTHONPATH"] = extra + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        else:
            extra = str(pkg_dir)
            env["PYTHONPATH"] = extra + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

        print(f"\n{'=' * 64}\nRunning pytest for {name} ({', '.join(existing_dirs)})\n{'=' * 64}")
        cmd = [sys.executable, "-m", "pytest", "-q", *existing_dirs]
        rc = subprocess.run(cmd, cwd=pkg_dir, env=env).returncode
        if rc != 0:
            overall_rc = rc
    return overall_rc


if __name__ == "__main__":
    raise SystemExit(main())
