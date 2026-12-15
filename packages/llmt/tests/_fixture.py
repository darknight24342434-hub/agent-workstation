# -*- coding: utf-8 -*-
"""Fake llm_train tree for CPU tests (no GPU, no real models)."""
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from llmt import paths as P  # noqa: E402

FIX = HERE / "fixtures"


def touch(p, data=b"x" * 1024):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def wjson(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return p


def report(name, base="models/base-model", evals=(3.0, 2.5)):
    return {"config": {"name": name, "base_model": base}, "started": "2026-10-20 01:00:00",
            "finished": "2026-10-20 02:00:00", "eval": [{"eval_loss": x, "step": i} for i, x in enumerate(evals)]}


class Tree:
    """Temp root with a minimal llm_train layout and a matching llmt.toml."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "llm_train"
        r = self.root
        for d in ("models/Qwen3.8-27B-base-model", "gguf", "runs", "data", "logs", "webui", "scripts/cfg", "llmt",
                  "tools/llama.cpp-src", "venv/Scripts"):
            (r / d).mkdir(parents=True, exist_ok=True)
        touch(r / "venv/Scripts/python.exe")
        touch(r / "venv/Scripts/pythonw.exe")
        touch(r / "tools/llama.cpp-src/convert_lora_to_gguf.py")
        self.server = touch(Path(self.tmp.name) / "LlamaCpp/llama-server.exe")
        self.base_gguf = touch(Path(self.tmp.name) / "models/llm/orca-Q6_K_L.gguf")
        # products
        touch(r / "gguf/zh_a_v2_orca-lora-f16.gguf")
        touch(r / "gguf/zh_b_v1_orca-lora-f16.gguf")
        touch(r / "gguf/zh_c_v2_orca-lora-f16.gguf")
        touch(r / "gguf/en_b_v1-lora-f16.gguf")                       # qwen-era
        touch(r / "gguf/task_router_v2_orca-step50-f16.gguf")         # odd name
        touch(r / "gguf/task_router_v2_orca-step50-f16.conversion.json")
        touch(r / "gguf/zh_a_sodom-lora-f16.gguf")                    # no run folder
        touch(r / "gguf/tool_v5_orca-lora-f16.gguf")
        touch(r / "gguf/zh_q1_v1_orca-lora-f16.gguf")
        touch(r / "runs/zh_sample_v1_orca/gguf/zh_sample_v1_orca-lora-f16.gguf")
        side = r / "sample_style/out/sample_style_v1"
        touch(side / "sample_style_v1_orca-lora-f16.gguf")
        wjson(side / "train_report.json", report("sample_style_v1", evals=(2.2, 2.0)))
        touch(side / "adapter/adapter_config.json", b"{}")
        for n in ("zh_a_v2_orca", "zh_b_v1_orca", "zh_c_v2_orca", "zh_sample_v1_orca", "zh_q1_v1_orca"):
            wjson(r / "runs" / n / "train_report.json", report(n))
            touch(r / "runs" / n / "adapter/adapter_config.json", b"{}")
        wjson(r / "runs/en_b_v1/train_report.json", report("en_b_v1", base="models/qwen-base"))
        wjson(r / "runs/task_router_v2_orca/train_report.json",
              {"name": "task_router_v2_orca", "base_path": "models/base-model", "finished": "2026-10-24 16:19:19",
               "logs": [{"loss": 1.0}, {"eval_loss": 0.8}]})
        wjson(r / "runs/tool_v5_orca/train_report.json", {"base": "models/base-model", "logs": [{"eval_loss": 0.5}]})
        # label sources
        zh_t = "以{style}的文風，接著下面的前文續寫一段。\n\n前文：{ctx}"
        wjson(r / "scripts/cfg/prep_zh_a_v2_sample_style.json", {"style_label": "樣本式黑暗情色", "lang": "zh"})
        wjson(r / "scripts/cfg/prep_zh_b.json", {"style_label": "文言筆記志怪", "lang": "zh", "instruction": zh_t})
        wjson(r / "scripts/cfg/prep_zh_c.json", {"style_label": "章回白話世情小說（明清）", "lang": "zh"})
        wjson(r / "scripts/cfg/prep_en_b.json", {"style_label": "Gothic horror", "lang": "en",
                                                 "instruction": "Continue the passage below in the style of {style}.\n\nPreceding text: {ctx}"})
        wjson(r / "scripts/cfg/queue_sample_style4.json", [{"name": "zh_a_sodom", "train_cfg": "D:/x/scripts/cfg/train_zh_a_sodom_v1_orca.json",
                                                    "base_hf": "models/orca-base"}])
        root_s = str(r).replace("\\", "/")
        self.config = Path(self.tmp.name) / "llmt.toml"
        self.config.write_text(f'''root = "{root_s}"
llama_server = "{str(self.server).replace(chr(92), "/")}"
side_dirs = ["sample_style/out", "asoiaf_style/out"]
[ports]
tryout = 18098
rate = 18099
eval = 18104
[gpu]
free_below_mb = 6144
max_util_pct = 5
wait_max_min = 0
poll_s = 0
[serve]
default_loras = ["zh_b", "zh_sample_v1_orca", "sample_style_v1_orca"]
[base.orca]
hf = "models/Qwen3.8-27B-base-model"
gguf = "{str(self.base_gguf).replace(chr(92), "/")}"
label = "orca 測試底座"
[base.qwen]
hf = "models/Qwen3.8-27B"
gguf = "gguf/Qwen3.8-27B-Q6_K.gguf"
label = "qwen"
required = false
''', encoding="utf-8")
        self.cfg = P.load(self.config)

    def cleanup(self):
        self.tmp.cleanup()
