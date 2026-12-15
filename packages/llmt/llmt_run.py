# -*- coding: utf-8 -*-
"""Launcher for scheduled tasks: `pythonw <root>/llmt/llmt_run.py <llmt args>`.

Scheduled tasks start in System32, where `python -m llmt` cannot find the package; this file puts its own folder on
sys.path first. Under pythonw there is no console: uncaught errors go to llmt_launcher.log next to this file.
"""
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TQDM_DISABLE", "1")

if __name__ == "__main__":
    def note(msg):
        with open(os.path.join(HERE, "llmt_launcher.log"), "a", encoding="utf-8") as f:
            f.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {sys.argv[1:]}\n{msg}\n")
    try:
        from llmt.__main__ import main
        rc = main(sys.argv[1:])
        if rc:
            note(f"exit code {rc}")
        sys.exit(rc)
    except SystemExit as e:
        if e.code not in (0, None):
            note(f"SystemExit: {e.code}")
        raise
    except BaseException:
        note(traceback.format_exc())
        raise
