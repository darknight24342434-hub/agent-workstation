# -*- coding: utf-8 -*-
"""Small shared helpers: time stamps, atomic json, a minimal TOML writer, GPU probes."""
import json
import os
import subprocess
import time
from pathlib import Path

NOWIN = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW: children of pythonw must not pop consoles


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def read_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(path, obj, indent=1):
    """Atomic UTF-8 (no BOM), LF newlines."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False, indent=indent))
    os.replace(tmp, p)


def write_text(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


# --- minimal TOML writer (flat tables of scalars / lists of scalars) -------
def _tv(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_tv(x) for x in v) + "]"
    if v is None:
        raise ValueError("TOML has no null")
    s = str(v)
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return '"' + s + '"'


def dump_toml(d, header=None):
    """Top-level scalars first, then [tables] of scalars. None values are dropped."""
    lines = []
    if header:
        lines += ["# " + h for h in header.splitlines()]
    for k, v in d.items():
        if v is None or isinstance(v, dict):
            continue
        lines.append(f"{k} = {_tv(v)}")
    for k, v in d.items():
        if isinstance(v, dict):
            lines.append("")
            lines.append(f"[{k}]")
            for k2, v2 in v.items():
                if v2 is not None:
                    lines.append(f"{k2} = {_tv(v2)}")
    return "\n".join(lines) + "\n"


# --- GPU --------------------------------------------------------------------
def gpu_query(runner=None):
    """(used MiB, utilization %) on GPU 0, or (None, None) if nvidia-smi is unavailable."""
    run = runner or subprocess.run
    try:
        out = run(["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits"],
                  capture_output=True, text=True, creationflags=NOWIN, timeout=30).stdout.strip().splitlines()[0]
        parts = [x.strip() for x in out.split(",")]
        return int(parts[0]), int(parts[2])
    except Exception:
        return None, None


def gpu_used_mb(runner=None):
    """Used VRAM in MiB on GPU 0, or None if nvidia-smi is unavailable."""
    return gpu_query(runner)[0]


def gpu_snapshot(runner=None):
    run = runner or subprocess.run
    try:
        return run(["nvidia-smi", "--query-gpu=timestamp,memory.used,memory.total,utilization.gpu", "--format=csv,noheader"],
                   capture_output=True, text=True, creationflags=NOWIN, timeout=30).stdout.strip()
    except Exception as e:
        return f"nvidia-smi unavailable ({type(e).__name__})"


def python_trainers(runner=None):
    """PIDs of python processes whose command line looks like LLM training (train_lora / engine_sft / train_*)."""
    run = runner or subprocess.run
    if os.name != "nt":
        return []
    try:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
              "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }")
        out = run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                  creationflags=NOWIN, timeout=60).stdout
    except Exception:
        return []
    hits = []
    for line in out.splitlines():
        pid, _, cmd = line.partition("\t")
        c = cmd.lower()
        if any(t in c for t in ("train_lora", "engine_sft", "train_tool", "train_router", "train_queue", "batch_train")):
            hits.append(int(pid))
    return hits


# 2026-12-10 (maintainer): Check total free VRAM for profile admission while preserving the training-queue guard.
def gpu_free(cfg, runner=None, query=None, trainers=None, required_vram_mib=None):
    """Profile loads use actual free VRAM; unprofiled callers keep the legacy idle-card check."""
    used, util_pct = (query or (lambda: gpu_query(runner)))()
    lim = int(cfg.gpu["free_below_mb"])
    max_util = int(cfg.gpu.get("max_util_pct", 100))
    if used is None:
        return False, "nvidia-smi unavailable"
    tr = (trainers or (lambda: python_trainers(runner)))()
    if tr:
        return False, f"python trainer running (pid {tr})"
    if required_vram_mib is not None:
        run = runner or subprocess.run
        try:
            out = run(["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                      capture_output=True, text=True, creationflags=NOWIN, timeout=30).stdout.strip().splitlines()[0]
            used_now, total = (int(x.strip()) for x in out.split(","))
        except Exception:
            return False, "nvidia-smi memory.total unavailable"
        free = total - used_now
        if free < int(required_vram_mib): return False, f"顯卡放不下：可用 {free} MiB，需要 {int(required_vram_mib)} MiB"
        return True, f"VRAM free {free} MiB >= required {int(required_vram_mib)} MiB; no trainer"
    if util_pct is not None and util_pct >= max_util:
        return False, f"GPU utilization {util_pct}% >= {max_util}%"
    if used >= lim:
        return False, f"GPU used {used} MiB >= {lim} MiB"
    return True, f"GPU used {used} MiB < {lim} MiB, utilization {util_pct}% < {max_util}%, no trainer"


def wait_gpu(cfg, on_wait=None, stop_flag=None, max_min=None, sleep=time.sleep, probe=None):
    """Block until gpu_free. Returns True when free, False on timeout or stop flag."""
    probe = probe or (lambda: gpu_free(cfg))
    max_min = cfg.gpu["wait_max_min"] if max_min is None else max_min
    poll = int(cfg.gpu["poll_s"])
    t0 = time.monotonic()
    while True:
        ok, why = probe()
        if ok:
            return True
        if stop_flag is not None and Path(stop_flag).exists():
            return False
        if (time.monotonic() - t0) / 60 >= max_min:
            return False
        if on_wait:
            on_wait(why)
        sleep(poll)
