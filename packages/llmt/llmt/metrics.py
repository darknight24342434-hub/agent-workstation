# -*- coding: utf-8 -*-
"""Torch-free training metrics (used by engine_sft, unit-tested on CPU)."""


def tokens_seen(epoch_tokens, n_rows, global_step, grad_accum, batch_size=1, epochs=None):
    """Tokens the trainer actually consumed: average row length x rows seen (global_step x grad_accum x batch).

    The old train_lora.py reported epoch_tokens x epochs even for a 4-step smoke run (REVIEW_01 item 5: 70,244 tokens
    and 1,374.6 tok/s for 4 steps). Capped at epoch_tokens x epochs when epochs is given."""
    if n_rows <= 0 or global_step <= 0:
        return 0
    rows_seen = int(global_step) * int(grad_accum) * int(batch_size)
    est = round(epoch_tokens / n_rows * rows_seen)
    if epochs is not None:
        est = min(est, int(round(epoch_tokens * epochs)))
    return est


def tokens_per_s(tokens, seconds):
    return round(tokens / max(1e-9, seconds), 1) if seconds and seconds > 0 else 0.0


# --- release (2026-11-10) ------------------------------------------------------------------------------------------
OVER_LEN_MODES = ("truncate", "drop")


def long_rows(lengths, max_len, mode="truncate"):
    """Rows longer than max_len (token counts). Returns (keep_indices, stats).

    mode "truncate" (engine_sft default, unchanged behaviour): keep every row, the trainer cuts the tail of long ones;
    mode "drop": leave long rows out (what the tool engine does, counted there as dropped_long)."""
    if mode not in OVER_LEN_MODES:
        raise ValueError(f"over_len must be one of {OVER_LEN_MODES}, got {mode!r}")
    lengths = [int(n) for n in lengths]
    over = [i for i, n in enumerate(lengths) if n > int(max_len)]
    keep = list(range(len(lengths))) if mode == "truncate" else [i for i, n in enumerate(lengths) if n <= int(max_len)]
    return keep, {"rows": len(lengths), "max_len": int(max_len), "mode": mode, "over_len": len(over),
                  "truncated": len(over) if mode == "truncate" else 0,
                  "dropped_long": len(over) if mode == "drop" else 0,
                  "longest": max(lengths) if lengths else 0}


SEGMENT_KEYS = ("started", "finished", "resumed", "load_s", "train_s", "vram_peak_gb", "global_step", "log", "evals_seen")


def carry_segments(prev, resuming):
    """train_report segments to keep when a run starts again from a checkpoint: the earlier report's own segments plus
    the earlier run itself (its loss log survives instead of being overwritten). A fresh start keeps nothing."""
    if not resuming or not prev:
        return []
    segs = list(prev.get("segments") or [])
    seg = {k: prev[k] for k in SEGMENT_KEYS if prev.get(k) is not None}
    if seg.get("log") or seg.get("started"):
        segs.append(seg)
    return segs


def full_log(report):
    """Every loss entry of a report across its segments, in order (earlier segments first)."""
    out = []
    for s in (report.get("segments") or []):
        out += list(s.get("log") or [])
    return out + list(report.get("log") or [])
