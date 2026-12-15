"""Pass verified flags to the pinned Strata engine without editing the installed Control."""
from pathlib import Path
import runpy
import sys

server = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(server.parent.parent))
from strata_control import qwen4_family

qwen4_family.STRATA_SERVE_FLAGS = {
    **qwen4_family.STRATA_SERVE_FLAGS,
    "--elastic": 1,
    "--kv-init-cells": 1,
    "--ram-budget-mib": 1,
    "--ring-slots": 1,
}
runpy.run_path(str(server), run_name="__main__")
