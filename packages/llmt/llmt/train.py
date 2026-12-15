# -*- coding: utf-8 -*-
"""llmt train <line.toml>: engine_sft (QLoRA) -> adapter -> GGUF LoRA -> registry.  --smoke N: N steps, no GGUF/registry.

line.toml keys (same names as the old scripts/cfg/train_*.json):
  name, base, train, eval, run_dir, r, alpha, max_len, epochs, lr, grad_accum, save_steps, label, instruction, lang
  optional: line, prep_cfg, status, user_prefix, assistant_prefix
`base` is a base key from llmt.toml ([base.orca] -> "orca") or an HF model path.
"""
import json
import os
import subprocess
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from pathlib import Path

from . import registry, util

ENGINE = Path(__file__).resolve().parent / "engine_sft.py"
ENGINE_TOOL = Path(__file__).resolve().parent / "engine_tool.py"   # release: tool_sft / tool_dpo lines
LINE_KEYS = ("name", "base", "train", "eval", "run_dir", "r", "alpha", "max_len", "epochs", "lr", "grad_accum",
             "save_steps", "label", "instruction", "lang")
ENGINE_KEYS = ("name", "base_model", "train", "eval", "run_dir", "r", "alpha", "max_len", "epochs", "lr", "grad_accum",
               "save_steps", "user_prefix", "assistant_prefix", "init_adapter", "beta",
               # release: sample_style recipe (engine_sft) and DPO against the base (engine_tool)
               "full_text_loss", "scheduler", "warmup_ratio", "eval_steps", "save_total_limit", "stop_if_eval_above",
               "dpo_ref",
               # release: rows longer than max_len -> "truncate" (default, unchanged) or "drop"; counted either way
               "over_len")
STOPPED_EVAL_UP = "STOPPED_EVAL_UP"   # engine_sft marker: eval rose above stop_if_eval_above, no adapter delivered
ENGINES = ("sft", "tool_sft", "tool_dpo")


def load_line(cfg, path):
    with open(path, "rb") as f:
        d = tomllib.load(f)
    return normalize_line(cfg, d)


def normalize_line(cfg, d):
    if not d.get("name"):
        raise SystemExit("line toml: 'name' is required")
    if not d.get("train"):
        raise SystemExit("line toml: 'train' is required")
    d = dict(d)
    base = d.get("base") or cfg.default_base
    if base in cfg.bases():
        d["base_key"], d["base_model"] = base, str(cfg.base(base)["hf"]).replace("\\", "/")
    else:
        d["base_key"] = cfg.base_key_for_path(base) or ("orca" if "orca" in str(base).lower() else "custom")
        d["base_model"] = str(base)
    d["train"] = str(cfg.p(d["train"])).replace("\\", "/")
    if d.get("eval"):
        d["eval"] = str(cfg.p(d["eval"])).replace("\\", "/")
    d["run_dir"] = str(cfg.p(d.get("run_dir") or (cfg.runs_dir / d["name"]))).replace("\\", "/")
    d["engine"] = d.get("engine", "sft")
    if d["engine"] not in ENGINES:
        raise SystemExit(f"line toml: engine must be one of {ENGINES}")
    if d.get("init_adapter"):
        d["init_adapter"] = str(cfg.p(d["init_adapter"])).replace("\\", "/")
    if d.get("over_len") not in (None, "truncate", "drop"):
        raise SystemExit("line toml: over_len must be 'truncate' (default) or 'drop'")
    if d.get("dpo_ref") not in (None, "base", "init_adapter"):
        raise SystemExit("line toml: dpo_ref must be 'base' or 'init_adapter'")
    if d["engine"] == "tool_dpo" and not d.get("init_adapter") and d.get("dpo_ref") != "base":
        raise SystemExit("line toml: tool_dpo needs init_adapter (the SFT adapter it starts from and is anchored to), "
                         "or dpo_ref = \"base\" (fresh LoRA, reference = the base model)")
    return d


def engine_cfg(line, smoke=None, runs_dir=None):
    c = {k: line[k] for k in ENGINE_KEYS if line.get(k) is not None}
    if line.get("engine", "sft") != "sft":
        c["mode"] = "dpo" if line["engine"] == "tool_dpo" else "sft"
    if smoke:
        c["name"] = line["name"] + "_smoke"
        c["run_dir"] = str(Path(runs_dir) / c["name"]).replace("\\", "/") if runs_dir else line["run_dir"] + "_smoke"
        c["max_steps"] = int(smoke)
        c["smoke_rows"] = int(smoke) * int(line.get("grad_accum", 8))
        c["save_steps"] = 10 ** 6
    return c


def gguf_out(cfg, name):
    return cfg.gguf_dir / f"{name}-lora-f16.gguf"


def run_logged(cmd, log, cwd=None):
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as f:
        f.write(f"\n=== {util.now()} {' '.join(map(str, cmd))}\n".encode("utf-8"))
        f.flush()
        # release: PYTHONUNBUFFERED so a run that gets killed still leaves everything it printed in the log
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "HF_HUB_DISABLE_PROGRESS_BARS": "1",
               "TQDM_DISABLE": "1"}
        return subprocess.run([str(c) for c in cmd], stdout=f, stderr=subprocess.STDOUT, creationflags=util.NOWIN,
                              env=env, cwd=str(cwd) if cwd else None).returncode


def run_engine(cfg, ecfg, log):
    p = Path(ecfg["run_dir"]) / "llmt_engine_cfg.json"
    util.write_json(p, ecfg)
    return run_logged([cfg.python, ENGINE_TOOL if ecfg.get("mode") else ENGINE, p], log)


def convert_gguf(cfg, adapter, base_hf, out, log):
    Path(out).parent.mkdir(parents=True, exist_ok=True)  # release: the converter does not create the folder itself
    return run_logged([cfg.python, cfg.convert_lora, adapter, "--base", base_hf, "--outtype", "f16", "--outfile", out], log)


def register_line(cfg, line, gguf):
    """Registry entry for a freshly trained LoRA; label/instruction/lang come from the line toml when given."""
    e = registry.build_entry(cfg, Path(gguf), "gguf_dir", None, {})
    e["base"] = line.get("base_key", e["base"])
    if line.get("line"):
        e["line"] = line["line"]
    if line.get("label"):
        e["label"] = registry.strip_parens(line["label"])
        e["instruction"] = line.get("instruction") or e["instruction"]
        e["lang"] = line.get("lang") or e["lang"]
        e["label_source"] = "line_toml"
    if line.get("status") in registry.STATUSES:
        e["status"] = line["status"]
    return registry.upsert(cfg, e)


def train_line(cfg, line, smoke=None, engine=None, convert=None, log=None):
    """One attempt: engine -> (gguf -> registry). Returns dict(state=..., ...). Engine resumes from checkpoints itself."""
    engine = engine or run_engine
    convert = convert or convert_gguf
    log = log or (cfg.logs_dir / f"train_{line['name']}{'_smoke' if smoke else ''}.log")
    ec = engine_cfg(line, smoke, cfg.runs_dir)
    run_dir = Path(ec["run_dir"])
    adapter = run_dir / "adapter"
    rc = 0
    if not (adapter / "adapter_config.json").exists() and not (run_dir / STOPPED_EVAL_UP).exists():
        rc = engine(cfg, ec, log)
    if (run_dir / STOPPED_EVAL_UP).exists() and not (adapter / "adapter_config.json").exists():
        rep = util.read_json(run_dir / "train_report.json", {}) or {}
        return {"state": "stopped_eval_up", "run_dir": str(run_dir), "log": str(log),
                "stopped": rep.get("stopped_eval_up"),
                "train": {k: rep.get(k) for k in ("train_s", "vram_peak_gb", "train_tokens", "tokens_per_s", "eval")}}
    if not (adapter / "adapter_config.json").exists():
        return {"state": f"failed_train rc={rc}", "run_dir": str(run_dir), "log": str(log)}
    rep = util.read_json(run_dir / "train_report.json", {}) or {}
    out = {"state": "trained", "run_dir": str(run_dir), "log": str(log),
           "train": {k: rep.get(k) for k in ("train_s", "vram_peak_gb", "train_tokens", "tokens_per_s", "eval")},
           "loss": [x["loss"] for x in rep.get("log", []) if "loss" in x][:: max(1, len(rep.get("log", [])) // 8)]}
    if smoke:
        out["state"] = "smoke_done"
        return out
    g = gguf_out(cfg, line["name"])
    if not g.exists():
        convert(cfg, adapter, line["base_model"], g, log)
    if not g.exists():
        out["state"] = "failed_gguf"
        return out
    e = register_line(cfg, line, g)
    out.update(state="done", lora_gguf=str(g), lora_mb=round(g.stat().st_size / 2 ** 20, 1), registry=e["name"])
    return out


# --- convert-cfg ---------------------------------------------------------------------
def convert_cfg(cfg, old_json, prep_json=None):
    """Old scripts/cfg/train_*.json -> line toml text. Label/instruction/lang from the prep cfg (explicit or style_of)."""
    old = json.loads(Path(old_json).read_text(encoding="utf-8"))
    d = {k: old.get(k) for k in ("name",)}
    base = old.get("base_model")
    key = cfg.base_key_for_path(base) if (cfg and base) else None
    d["base"] = key or base
    for k in ("train", "eval", "run_dir", "r", "alpha", "max_len", "epochs", "lr", "grad_accum", "save_steps"):
        d[k] = old.get(k)
    label = instr = lang = None
    src = None
    if prep_json:
        p = json.loads(Path(prep_json).read_text(encoding="utf-8"))
        label, instr, lang, src = p.get("style_label"), p.get("instruction"), p.get("lang"), str(prep_json)
    elif cfg is not None:
        label, instr, lang, lsrc, lcfg = registry.style_of(cfg, old.get("name", ""))
        src = lcfg or "fallback (name)"
    d["label"] = registry.strip_parens(label) if label else None
    d["instruction"] = instr
    d["lang"] = lang
    for k in ("user_prefix", "assistant_prefix"):
        if old.get(k):
            d[k] = old[k]
    head = f"line toml converted by `llmt convert-cfg` at {util.now()}\nfrom {old_json}\nlabel source: {src}"
    return util.dump_toml(d, header=head)
