# -*- coding: utf-8 -*-
"""Tool-use LoRA engine for llmt (release: tool_v6). Runs on local environment:  <venv python> engine_tool.py <engine_cfg.json>

mode "sft": messages-format trajectories (llmt agent export) -> one row per assistant turn, prompt = chat template of
            the history with add_generation_prompt (what llama-server sends), labels on the assistant turn only
            (same rendering as scripts/tool_v1/prepare_tool_v1.py). Optional init_adapter: start from an existing LoRA
            (tool_v4_orca) instead of zero.
mode "dpo": {prompt (messages), chosen (message), rejected (message), tools} -> rendered prompt / completion strings ->
            TRL DPOTrainer. Policy = LoRA initialised from init_adapter (the SFT result); reference = the same SFT
            weights loaded as a second, frozen adapter ("reference"), so the KL anchor is the SFT model, not the base.
            If TRL/Unsloth refuse the two-adapter setup, falls back to the base model as reference and records it.
Writes <run_dir>/adapter (the trained "default" adapter only) and train_report.json (phase, rows, steps, losses)."""
import json
import math
import os
import sys
import time
import traceback
from pathlib import Path

HEAD = "<|im_start|>assistant\n"


# ------------------------------------------------------------------------------------------------- rendering (no torch)
def norm_messages(messages):
    res = []
    for m in messages:
        m = dict(m)
        tcs = []
        for tc in m.get("tool_calls") or []:
            tc = {**tc, "function": dict(tc["function"])}
            if isinstance(tc["function"].get("arguments"), str):
                tc["function"]["arguments"] = json.loads(tc["function"]["arguments"] or "{}")
            tcs.append(tc)
        if tcs:
            m["tool_calls"] = tcs
        m.setdefault("content", "")
        res.append(m)
    return res


def render_turn(tok, history, turn, tools):
    """(prompt_text, completion_text) for one assistant turn after `history`, as the chat template renders it."""
    prompt = tok.apply_chat_template(history, tools=tools, tokenize=False, add_generation_prompt=True,
                                     enable_thinking=False)
    full = tok.apply_chat_template(history + [turn], tools=tools, tokenize=False, add_generation_prompt=False,
                                   enable_thinking=False)
    k = full.rfind(HEAD)
    if k < 0:
        return None
    comp = full[k + len(HEAD):]
    if "</think>" in comp:
        comp = comp.split("</think>", 1)[1].lstrip("\n")
    end = comp.find("<|im_end|>")
    if end < 0:
        return None
    return prompt, comp[:end + len("<|im_end|>")]


def sft_rows(tok, examples, max_len):
    rows, rep = [], {"examples": 0, "turn_rows": 0, "dropped_long": 0, "dropped_mismatch": 0, "max_tokens": 0}
    for ex in examples:
        msgs, tools = norm_messages(ex["messages"]), ex.get("tools")
        rep["examples"] += 1
        only = set(ex.get("loss_turns") or [])   # release: train only these assistant turns when given
        for i, m in enumerate(msgs):
            if m["role"] != "assistant" or (only and i not in only):
                continue
            r = render_turn(tok, msgs[:i], m, tools)
            if r is None:
                rep["dropped_mismatch"] += 1
                continue
            p_ids = tok(r[0], add_special_tokens=False)["input_ids"]
            c_ids = tok(r[1], add_special_tokens=False)["input_ids"]
            if len(p_ids) + len(c_ids) > max_len:
                rep["dropped_long"] += 1
                continue
            rep["max_tokens"] = max(rep["max_tokens"], len(p_ids) + len(c_ids))
            rows.append({"input_ids": p_ids + c_ids, "attention_mask": [1] * (len(p_ids) + len(c_ids)),
                         "labels": [-100] * len(p_ids) + c_ids})
    rep["turn_rows"] = len(rows)
    return rows, rep


def dpo_rows(tok, pairs, max_len):
    """Pairs are chat-format ({prompt: messages, chosen: message, rejected: message, tools}) or, release, already rendered
    ({prompt_text, chosen_text, rejected_text}: raw continuation prompts that never go through the chat template)."""
    rows, rep = [], {"pairs": 0, "kept": 0, "dropped_long": 0, "dropped_mismatch": 0, "raw": 0}
    for p in pairs:
        rep["pairs"] += 1
        if "prompt_text" in p:
            if not (p.get("chosen_text") and p.get("rejected_text")) or p["chosen_text"] == p["rejected_text"]:
                rep["dropped_mismatch"] += 1
                continue
            n = len(tok(p["prompt_text"], add_special_tokens=False)["input_ids"]) + max(
                len(tok(p["chosen_text"], add_special_tokens=False)["input_ids"]),
                len(tok(p["rejected_text"], add_special_tokens=False)["input_ids"]))
            if n > max_len:
                rep["dropped_long"] += 1
                continue
            rows.append({"prompt": p["prompt_text"], "chosen": p["chosen_text"], "rejected": p["rejected_text"]})
            rep["raw"] += 1
            continue
        hist, tools = norm_messages(p["prompt"]), p.get("tools")
        c = render_turn(tok, hist, norm_messages([p["chosen"]])[0], tools)
        r = render_turn(tok, hist, norm_messages([p["rejected"]])[0], tools)
        if c is None or r is None or c[0] != r[0]:
            rep["dropped_mismatch"] += 1
            continue
        n = len(tok(c[0], add_special_tokens=False)["input_ids"]) + max(
            len(tok(c[1], add_special_tokens=False)["input_ids"]), len(tok(r[1], add_special_tokens=False)["input_ids"]))
        if n > max_len:
            rep["dropped_long"] += 1
            continue
        rows.append({"prompt": c[0], "chosen": c[1], "rejected": r[1]})
    rep["kept"] = len(rows)
    return rows, rep


def read_jsonl(path):
    return [json.loads(s) for s in Path(path).read_text(encoding="utf-8").splitlines() if s.strip()]


# ------------------------------------------------------------------------------------------------- training
def main(cfg_path):
    cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    run = Path(cfg["run_dir"])
    run.mkdir(parents=True, exist_ok=True)
    mode = cfg.get("mode", "sft")
    report = {"name": cfg["name"], "mode": mode, "base": cfg["base_model"], "init_adapter": cfg.get("init_adapter"),
              "started": time.strftime("%Y-%m-%d %H:%M:%S"), "phase": "loading",
              "config": {k: cfg.get(k) for k in ("r", "alpha", "lr", "epochs", "grad_accum", "max_len", "beta")}}

    def save():
        tmp = run / "train_report.tmp"
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, run / "train_report.json")
    save()
    try:
        _train(cfg, run, mode, report, save)
    except Exception:
        report.update(phase="failed", error=traceback.format_exc()[-3000:])
        save()
        raise


def _load_lora(model_path, cfg, report):
    root = Path(model_path).resolve()
    while root.name and root.name != "llm_train":
        root = root.parent
    os.environ.setdefault("HF_HOME", str(root / "hf_cache") if root.name else os.environ.get("HF_HOME", ""))
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false")
    from unsloth import FastModel
    import unsloth_zoo.fused_losses.cross_entropy_loss as _ce
    import unsloth_zoo.tiled_mlp as _tm
    _ce._free_target_gb = lambda: 2.0          # same fixed budget as tool_v1..v4 (see train_tool_v1.py)
    _tm._default_target_gb = lambda: 4.0
    _ce._get_chunk_multiplier.cache_clear()
    t0 = time.monotonic()
    model, proc = FastModel.from_pretrained(str(model_path), max_seq_length=int(cfg.get("max_len", 6144)),
                                            load_in_4bit=True, local_files_only=True)
    tok = getattr(proc, "tokenizer", proc)
    model = FastModel.get_peft_model(model, r=int(cfg.get("r", 16)), lora_alpha=int(cfg.get("alpha", 32)),
                                     lora_dropout=0, bias="none",
                                     target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj",
                                                     "down_proj"],
                                     finetune_vision_layers=False, finetune_language_layers=True,
                                     use_gradient_checkpointing="unsloth", random_state=3407)
    if cfg.get("init_adapter"):
        from peft import set_peft_model_state_dict
        from safetensors.torch import load_file
        sd = load_file(str(Path(cfg["init_adapter"]) / "adapter_model.safetensors"))
        res = set_peft_model_state_dict(model, sd)
        missing = [k for k in (getattr(res, "missing_keys", []) or []) if "lora_" in k]
        report["init_adapter_loaded"] = {"tensors": len(sd), "missing_lora_keys": len(missing),
                                         "unexpected": len(getattr(res, "unexpected_keys", []) or [])}
        if missing:
            raise RuntimeError(f"init adapter left {len(missing)} LoRA weights unset (shape/name mismatch)")
    if tok.pad_token_id is None:
        tok.pad_token = tok.eos_token
    report["load_s"] = round(time.monotonic() - t0, 1)
    return model, tok


def _train(cfg, run, mode, report, save):
    import torch
    from datasets import Dataset
    from transformers import TrainerCallback
    model, tok = _load_lora(cfg["base_model"], cfg, report)
    max_len = int(cfg.get("max_len", 6144))
    smoke = cfg.get("max_steps")

    class Progress(TrainerCallback):
        def on_step_end(self, a, state, control, **kw):
            if state.global_step % 5 == 0:
                torch.cuda.empty_cache()
                report["vram_reserved_gb"] = round(torch.cuda.memory_reserved() / 2 ** 30, 2)

        def on_log(self, a, state, control, logs=None, **kw):
            report.update(global_step=state.global_step, log=state.log_history[-60:],
                          vram_peak_gb=round(torch.cuda.max_memory_allocated() / 1e9, 2))
            save()

    common = dict(per_device_train_batch_size=1, per_device_eval_batch_size=1,
                  gradient_accumulation_steps=int(cfg.get("grad_accum", 8)), num_train_epochs=float(cfg.get("epochs", 1)),
                  max_steps=int(smoke) if smoke else -1, learning_rate=float(cfg.get("lr", 1e-4)),
                  lr_scheduler_type="linear", logging_steps=1, optim="adamw_8bit", bf16=True, report_to="none",
                  save_strategy="no", dataloader_num_workers=0, dataloader_pin_memory=False, seed=3407, data_seed=3407,
                  remove_unused_columns=False, output_dir=str(run / "trainer"))
    if mode == "sft":
        from transformers import Trainer, TrainingArguments, DataCollatorForSeq2Seq
        train_rows, trep = sft_rows(tok, read_jsonl(cfg["train"]), max_len)
        eval_rows, erep = sft_rows(tok, read_jsonl(cfg["eval"]), max_len) if cfg.get("eval") else ([], {})
        if smoke:
            train_rows = sorted(train_rows, key=lambda r: len(r["input_ids"]), reverse=True)[:int(smoke) * 8]
            eval_rows = eval_rows[:4]
        report.update(prep={"train": trep, "eval": erep}, train_rows=len(train_rows), eval_rows=len(eval_rows),
                      planned_steps=int(smoke) if smoke else math.ceil(len(train_rows) / int(cfg.get("grad_accum", 8))),
                      phase="training")
        save()
        steps = report["planned_steps"]
        args = TrainingArguments(warmup_steps=max(1, math.ceil(steps * .03)),
                                 eval_strategy="epoch" if eval_rows else "no", **common)
        trainer = Trainer(model=model, args=args, train_dataset=Dataset.from_list(train_rows),
                          eval_dataset=Dataset.from_list(eval_rows) if eval_rows else None, processing_class=tok,
                          callbacks=[Progress()],
                          data_collator=DataCollatorForSeq2Seq(tok, padding=True, pad_to_multiple_of=8,
                                                               label_pad_token_id=-100, return_tensors="pt"))
    else:
        from trl import DPOConfig, DPOTrainer
        try:
            from unsloth import PatchDPOTrainer
            PatchDPOTrainer()
            report["unsloth_dpo_patch"] = True
        except Exception as e:
            report["unsloth_dpo_patch"] = f"not applied: {e}"[:200]
        rows, drep = dpo_rows(tok, read_jsonl(cfg["train"]), max_len)
        if smoke:
            rows = rows[:int(smoke) * 2]
        if not cfg.get("init_adapter") or cfg.get("dpo_ref") == "base":
            # release pref_dpo: fresh LoRA on the base; TRL uses the PEFT model with its adapter disabled as reference
            ref_mode = "base (dpo_ref=base: adapter disabled = reference)"
        else:
            ref_mode = "sft_adapter"
            try:
                model.load_adapter(str(cfg["init_adapter"]), adapter_name="reference", is_trainable=False)
                model.set_adapter("default")
            except Exception as e:
                ref_mode = f"base (two-adapter setup failed: {type(e).__name__}: {e})"[:300]
        report.update(prep={"dpo": drep}, train_rows=len(rows), ref_model=ref_mode, phase="training",
                      planned_steps=int(smoke) if smoke else math.ceil(len(rows) / int(cfg.get("grad_accum", 8))))
        save()
        dcfg = DPOConfig(beta=float(cfg.get("beta", 0.1)), max_length=max_len,
                         **({"model_adapter_name": "default", "ref_adapter_name": "reference"}
                            if ref_mode == "sft_adapter" else {}),
                         warmup_steps=1, **common)
        trainer = DPOTrainer(model=model, ref_model=None, args=dcfg, train_dataset=Dataset.from_list(rows),
                             processing_class=tok, callbacks=[Progress()])
    t1 = time.monotonic()
    trainer.train()
    losses = [x["loss"] for x in trainer.state.log_history if "loss" in x]
    if not losses or not all(math.isfinite(x) for x in losses):
        raise RuntimeError("no finite training loss")
    report.update(train_s=round(time.monotonic() - t1, 1), log=trainer.state.log_history[-200:],
                  optimizer_steps=trainer.state.global_step, phase="saving")
    save()
    out = run / "adapter"
    try:
        model.save_pretrained(str(out), selected_adapters=["default"])
    except TypeError:
        model.save_pretrained(str(out))
    tok.save_pretrained(str(out))
    report.update(phase="complete_smoke" if smoke else "complete", finished=time.strftime("%Y-%m-%d %H:%M:%S"))
    save()


if __name__ == "__main__":
    main(sys.argv[1])
