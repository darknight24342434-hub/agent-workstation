"""llmt engine: QLoRA SFT for one LoRA. Copy of scripts/train_lora.py (training logic unchanged) plus:
  - fused-CE fixed memory budget (CE 2 GB / tiled MLP 4 GB), the tool_v1 fix for "No or negligible GPU memory";
  - torch.cuda.empty_cache() every 5 optimizer steps (tool_v5: stops the caching allocator from spilling);
  - optional "max_steps" / "smoke_rows" in the config (llmt train --smoke N);
  - progress bars off (runs detached under pythonw / redirected logs);
  - release (sample_style recipe; all optional, defaults = old behaviour):
      "full_text_loss": true      raw continuation rows, loss on every token (no train_on_responses_only);
      "scheduler" / "warmup_ratio" / "eval_steps" / "save_total_limit"   cosine, step evals, checkpoints kept;
      "init_adapter": "<dir>"      start from an existing LoRA (same r / targets) instead of zero;
      "stop_if_eval_above": x      stop at the first eval with eval_loss > x and do NOT write <run_dir>/adapter
                                   (weights go to adapter_eval_up/, marker STOPPED_EVAL_UP; train.py reports
                                   state "stopped_eval_up" and the queue does not retry it).

usage: python engine_sft.py <config.json>     (written by `llmt train`; same keys as the old train cfg json)
Writes <run_dir>/adapter, <run_dir>/train_report.json.
"""
import json, os, sys, time
from pathlib import Path

# Run as a script, sys.path[0] is this package folder: its util.py / metrics.py / train.py could shadow third-party
# top-level modules. Swap it for the deploy folder so only `llmt.<x>` is importable from here.
_here = str(Path(__file__).resolve().parent)
sys.path = [p for p in sys.path if os.path.abspath(p or ".") != _here]
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from llmt import metrics  # noqa: E402  (torch-free helpers)

os.environ.setdefault("HF_HOME", str(Path.home() / ".cache" / "huggingface"))
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TQDM_DISABLE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
from unsloth import FastModel
from unsloth.chat_templates import train_on_responses_only
import torch
from datasets import load_dataset
from trl import SFTTrainer, SFTConfig
from transformers import TrainerCallback

# Unsloth sizes fused-CE chunks from torch.cuda.mem_get_info(); mid-run the caching allocator holds nearly all VRAM,
# "free" reads ~0 and it raises "No or negligible GPU memory" (tool_v1 step 25, tool_v2 step 105). Fixed budget instead.
CE_PATCH = "not applied"
try:
    import unsloth_zoo.fused_losses.cross_entropy_loss as _ce
    import unsloth_zoo.tiled_mlp as _tm
    _ce._free_target_gb = lambda: 2.0
    _tm._default_target_gb = lambda: 4.0
    _ce._get_chunk_multiplier.cache_clear()
    CE_PATCH = "CE 2GB / tiled 4GB"
except Exception as e:  # older/newer unsloth_zoo layout: train anyway, record it
    CE_PATCH = f"failed: {type(e).__name__}: {e}"

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
run = Path(cfg["run_dir"]); run.mkdir(parents=True, exist_ok=True)
try:  # release: line-buffered stdout so a killed run still leaves its loss lines in the log
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass
report = {"config": cfg, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "engine": "llmt.engine_sft", "ce_patch": CE_PATCH}
# release: a resumed run keeps the earlier run(s) as segments instead of overwriting their loss curve
_prev_report = None
if (run / "train_report.json").exists():
    try:
        _prev_report = json.loads((run / "train_report.json").read_text(encoding="utf-8"))
    except Exception:
        _prev_report = None
_segs = metrics.carry_segments(_prev_report, any((run / "trainer").glob("checkpoint-*")))
if _segs:
    report["segments"] = _segs
def dump():
    tmp = run / "train_report.json.tmp"
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, run / "train_report.json")

t0 = time.time()
model, proc = FastModel.from_pretrained(cfg["base_model"], max_seq_length=cfg.get("max_len", 3300), load_in_4bit=True)
tok = getattr(proc, "tokenizer", proc)
report["load_s"] = round(time.time() - t0, 1)
model = FastModel.get_peft_model(
    model, r=cfg.get("r", 16), lora_alpha=cfg.get("alpha", 32), lora_dropout=0, bias="none",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    finetune_vision_layers=False, finetune_language_layers=True,
    use_gradient_checkpointing="unsloth", random_state=3407,
)
if cfg.get("init_adapter"):  # release: continue an existing LoRA (sample_style_v1 -> v2); same loader as engine_tool
    from peft import set_peft_model_state_dict
    from safetensors.torch import load_file
    _ia = Path(cfg["init_adapter"])
    _ic = json.loads((_ia / "adapter_config.json").read_text(encoding="utf-8"))
    if int(_ic.get("r", -1)) != int(cfg.get("r", 16)):
        raise SystemExit(f"init_adapter r={_ic.get('r')} but this run asks r={cfg.get('r', 16)}")
    _sd = load_file(str(_ia / "adapter_model.safetensors"))
    _res = set_peft_model_state_dict(model, _sd)
    _missing = [k for k in (getattr(_res, "missing_keys", []) or []) if "lora_" in k]
    report["init_adapter_loaded"] = {"path": str(_ia), "tensors": len(_sd), "missing_lora_keys": len(_missing),
                                     "unexpected": len(getattr(_res, "unexpected_keys", []) or [])}
    if _missing:
        raise SystemExit(f"init adapter left LoRA weights unset: {report['init_adapter_loaded']}")
    dump()
train = load_dataset("json", data_files=cfg["train"], split="train")
evals = load_dataset("json", data_files=cfg["eval"], split="train") if cfg.get("eval") else None
if cfg.get("smoke_rows"):
    train = train.select(range(min(len(train), int(cfg["smoke_rows"]))))
    if evals is not None:
        evals = evals.select(range(min(len(evals), 4)))
# release: count rows longer than max_len (same idea as the tool engine's dropped_long). Default "truncate" keeps the old
# behaviour (the trainer cuts the tail); over_len = "drop" leaves them out. Shown in the log and in train_report.
_ML, _MODE = int(cfg.get("max_len", 3300)), cfg.get("over_len", "truncate")
report["long_rows"] = {}
for _part, _ds in (("train", train), ("eval", evals)):
    if _ds is None:
        continue
    _keep, _st = metrics.long_rows([len(tok(r["text"])["input_ids"]) for r in _ds], _ML, _MODE)
    if len(_keep) != len(_ds):
        _ds = _ds.select(_keep)
        if _part == "train":
            train = _ds
        else:
            evals = _ds
    report["long_rows"][_part] = _st
    print(f"LONG_ROWS {_part}: rows {_st['rows']}, longer than max_len {_ML}: {_st['over_len']} "
          f"(truncated {_st['truncated']}, dropped {_st['dropped_long']}), longest {_st['longest']} tokens, mode {_MODE}",
          flush=True)
dump()
eval_strategy = "no" if evals is None else ("steps" if cfg.get("eval_steps") else "epoch")
base = dict(dataset_text_field="text", per_device_train_batch_size=1, gradient_accumulation_steps=cfg.get("grad_accum", 8),
            num_train_epochs=cfg.get("epochs", 2), learning_rate=cfg.get("lr", 2e-4),
            warmup_ratio=float(cfg.get("warmup_ratio", 0.03)), lr_scheduler_type=cfg.get("scheduler", "linear"),
            logging_steps=1 if cfg.get("max_steps") else 5, optim="adamw_8bit", bf16=True,
            output_dir=str(run / "trainer"), dataset_num_proc=1, report_to="none", save_steps=cfg.get("save_steps", 200),
            save_total_limit=int(cfg.get("save_total_limit", 2)), eval_strategy=eval_strategy,
            per_device_eval_batch_size=1, disable_tqdm=True)
if eval_strategy == "steps":
    base["eval_steps"] = int(cfg["eval_steps"])
if cfg.get("max_steps"):
    base["max_steps"] = int(cfg["max_steps"])
try:
    args = SFTConfig(max_length=cfg.get("max_len", 3300), **base)
except TypeError:
    args = SFTConfig(max_seq_length=cfg.get("max_len", 3300), **base)

class Speed(TrainerCallback):
    def on_step_end(self, a, state, control, **kw):
        if state.global_step % 5 == 0:
            torch.cuda.empty_cache()
            report["vram_reserved_gb"] = round(torch.cuda.memory_reserved() / 2**30, 2)

    def on_log(self, a, state, control, logs=None, **kw):
        if logs and "loss" in logs:
            report.setdefault("log", []).append({"step": state.global_step, "loss": logs["loss"],
                                                 "elapsed_s": round(time.time() - t1, 1),
                                                 "vram_peak_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2)})
            dump()

    def on_evaluate(self, a, state, control, metrics=None, **kw):
        # release "eval 若比 v1 升就停": stop at the first eval above the bar (the previous LoRA's final eval_loss)
        lim = cfg.get("stop_if_eval_above")
        ev = (metrics or {}).get("eval_loss")
        report.setdefault("evals_seen", []).append({"step": state.global_step, "eval_loss": ev})
        if lim is not None and ev is not None and float(ev) > float(lim) and "stopped_eval_up" not in report:
            report["stopped_eval_up"] = {"step": state.global_step, "eval_loss": ev, "limit": float(lim)}
            control.should_training_stop = True
        dump()

try:
    trainer = SFTTrainer(model=model, processing_class=tok, train_dataset=train, eval_dataset=evals, args=args, callbacks=[Speed()])
except TypeError:
    trainer = SFTTrainer(model=model, tokenizer=tok, train_dataset=train, eval_dataset=evals, args=args, callbacks=[Speed()])
FULL_TEXT = bool(cfg.get("full_text_loss") or cfg.get("completion_only_full_text"))
if not FULL_TEXT:
    trainer = train_on_responses_only(trainer, instruction_part=cfg.get("user_prefix", "<|im_start|>user\n"),
                                      response_part=cfg.get("assistant_prefix", "<|im_start|>assistant\n<think>\n\n</think>\n\n"))
report["loss_on"] = "full_text" if FULL_TEXT else "responses_only"

torch.cuda.reset_peak_memory_stats()
t1 = time.time()
resume = any((run / "trainer").glob("checkpoint-*"))
report["resumed"] = bool(resume)
trainer.train(resume_from_checkpoint=True if resume else None)
report["train_s"] = round(time.time() - t1, 1)
report["vram_peak_gb"] = round(torch.cuda.max_memory_allocated() / 1e9, 2)
epoch_tokens = sum(len(tok(r["text"])["input_ids"]) for r in train)
ntok = metrics.tokens_seen(epoch_tokens, len(train), trainer.state.global_step, cfg.get("grad_accum", 8),
                           epochs=cfg.get("epochs", 2))
report["epoch_tokens"] = epoch_tokens
report["train_tokens"] = ntok  # tokens actually consumed (steps x grad_accum rows), not dataset x epochs
report["tokens_per_s"] = metrics.tokens_per_s(ntok, report["train_s"])
report["train_tokens_basis"] = "global_step x grad_accum x avg row tokens (REVIEW_01 item 5)"
report["eval"] = [h for h in trainer.state.log_history if "eval_loss" in h]
report["global_step"] = trainer.state.global_step
if report.get("stopped_eval_up"):  # keep the weights for inspection, never where train.py looks for a result
    model.save_pretrained(str(run / "adapter_eval_up")); tok.save_pretrained(str(run / "adapter_eval_up"))
    (run / "STOPPED_EVAL_UP").write_text(json.dumps(report["stopped_eval_up"]), encoding="utf-8")
else:
    model.save_pretrained(str(run / "adapter")); tok.save_pretrained(str(run / "adapter"))
report["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
dump()
print(json.dumps({k: v for k, v in report.items() if k not in ("config", "log")}, ensure_ascii=False))
