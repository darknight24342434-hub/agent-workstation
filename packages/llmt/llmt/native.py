"""One native backend at a time, on the existing loopback tryout port."""
from functools import lru_cache
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from . import util

KINDS = ("native_strata", "native_sglang")
ROOT = Path("models/native")
REFERENCE = ROOT.with_name("20261205_Qwen4_Test")
STRATA = Path("tools/strata")
CONTROL = STRATA / "control"
PYTHON = CONTROL / "python/python.exe"
MODELS = Path("models/main")
WSL_PYTHON = "python"
SG_TEMPLATE = "resume_nvfp4_original_4096_mtp0_cuda130_prefill_eager_heartbeat_quietgap_linux.json"
LOAD_LIMIT = 1200
STOP_GRACE_S = 25
PLE = dict(kind="nvfp4", backend="pinned", owner="owned_wsl_tree",
           expected_bytes=20_480_458_752, tensor_count=128)
RUN_MARK = "20261205_modelmenu/native_runs/"
STRATA_CONTEXTS = (4096, 32768, 262144)
STRATA_FIXED_EXPERT_FLAGS = ("--vram-budget", "18.25", "--elastic", "kv", "--kv-init-cells", "256")
SG_TEMPLATE_STABLE = ("python", "-m", "sglang.launch_server",
                      "--trust-remote-code", "--host", "127.0.0.1", "--port", "18197",
                      "--max-running-requests", "1", "--mem-fraction-static", "0.90",
                      "--chunked-prefill-size", "4096", "--cuda-graph-max-bs-decode", "1",
                      "--ple-offload-embedding", "--qsa-indexer-dtype", "fp8_e4m3",
                      "--linear-attn-prefill-backend", "flashinfer", "--linear-attn-decode-backend", "flashinfer",
                      "--mamba-ssm-dtype", "bfloat16", "--reasoning-parser", "qwen4",
                      "--tool-call-parser", "qwen4", "--disable-prefill-cuda-graph")


@lru_cache(maxsize=1)
def strata_text_tokenizer():
    from tokenizers import Tokenizer

    return Tokenizer.from_file(str(MODELS / "strata/tokenizer/tokenizer.json"))


def is_native(req):
    return (req or {}).get("kind") in KINDS

def make_request(cfg, name, prof, port, slot):
    kind, ctx = prof.get("kind"), prof.get("ctx")
    # 2026-12-09 (maintainer): Hermes needs a 64K window, so the two candidate models (own model path) may also run 65536.
    if kind == "native_strata":
        # 2026-12-14 (maintainer): the original Strata model may run 65536 too (Hermes keeps only OrcaC6 and the Q4 original).
        allowed_contexts = STRATA_CONTEXTS + (65536,)
    else:
        allowed_contexts = (4096, 32768, 65536) if prof.get("model_path_wsl") else (4096,)
    # 2026-12-09 (maintainer): Only SGLang candidates with an explicit WSL model path may request multiple slots.
    candidate = kind == "native_sglang" and bool(prof.get("model_path_wsl"))
    parallel = prof.get("parallel")
    if (kind not in KINDS or ctx not in allowed_contexts or not prof.get("alias")
            or (candidate and (not isinstance(parallel, int) or not 1 <= parallel <= 4))
            or (not candidate and parallel != 1)):
        raise ValueError("native backend requires a verified context and parallel profile")
    req = dict(model=name, kind=kind, alias=prof["alias"], port=int(port),
               ctx=ctx, parallel=parallel, cache_type="", base=cfg.default_base,
               all=False, really_all=False, loras=[], requested=util.now())
    # 2026-12-09 (maintainer): Carry the candidate SGLang KV budget without changing other profiles.
    if candidate and prof.get("kv_tokens") is not None:
        req["kv_tokens"] = prof["kv_tokens"]
    # 2026-12-09 (maintainer): Carry an explicit Strata VRAM budget only when the profile sets one.
    if prof.get("vram_budget") is not None:
        req["vram_budget"] = float(prof["vram_budget"])
    # 2026-12-10 (maintainer): Pass the configured profile VRAM requirement and video policy to its supervisor.
    guard_cfg = (cfg.raw.get("gateway", {}).get("guard") or {})
    defaults = {"base-model": 28000, "base-model-128k": 10000, "Hy4": 10000, "GLMhui": 10000,
                "gpt-oss-120b": 10000, "q4-str-sc117": 27000, "q4-str-sc117-lite": 9000,
                "q4-sg-heretic": 30000}
    defaults.update(guard_cfg.get("vram_need_mib") or {})
    req["vram_need_mib"] = int(prof.get("vram_need_mib", defaults.get(name, guard_cfg.get("vram_need_default_mib", 30000))))
    req["editors_block"] = bool(guard_cfg.get("editors_block", False))
    req["mic_blocks"] = bool(guard_cfg.get("mic_blocks", False))
    req["video_keywords"] = list(guard_cfg.get("video_keywords") or
                                  ["video", "影片", "h3", "minimax_h3", "fl2va", "ref2va", "t2v", "i2v", "wan", "ltx", "hunyuanvideo", "animatediff"])
    req["image_exclude_keywords"] = list(guard_cfg.get("image_exclude_keywords") or ["h3_image", "minimax_h3_image", "image"])
    req["comfy_ports"] = list(guard_cfg.get("comfy_ports") or [8188, 8191])
    if prof.get("share_gpu") and kind == "native_strata":   # 2026-12-09 (maintainer): lite Strata shares the card
        req["share_gpu"] = True
    # 2026-12-09 (maintainer): optional candidate paths travel with the request; absent paths preserve original profiles.
    for key in ("model_path", "model_path_wsl"):
        if prof.get(key):
            req[key] = str(prof[key])
    return req

def wsl_path(path):
    path = Path(path)
    if not path.drive or not path.is_absolute():
        raise ValueError(f"not an absolute drive path: {path}")
    return f"/mnt/{path.drive[0].lower()}/{path.as_posix()[3:]}"

def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

def verify_identity(kind):
    receipt = read(ROOT / "native/identity_receipt.json")
    entry = receipt.get("variants", {}).get(kind) or {}
    if entry.get("status") != "PASS" or not entry.get("files"):
        raise ValueError(f"fixed source identity is missing for {kind}")
    for record in entry["files"]:
        path = Path(record["path"])
        info = path.stat()
        if (not path.is_file() or info.st_size != record["bytes"]
                or info.st_mtime_ns != record["mtime_ns"]):
            raise ValueError(f"fixed source changed after verification: {path}")

def verify_extra_identity(kind, model_path=None):
    entry = (read(ROOT / "native/identity_extra.json").get("models", {}).get(kind) or {})
    expected = entry.get("path") or entry.get("path_wsl")
    if model_path and str(model_path).replace("\\", "/") != str(expected).replace("\\", "/"):
        raise ValueError(f"extra model path differs from its identity record for {kind}")
    records = entry.get("files") or ([entry] if entry.get("path") else [])
    if not records:
        raise ValueError(f"extra model identity is missing for {kind}")
    for record in records:
        path = Path(record["path"])
        info = path.stat()
        if not path.is_file() or info.st_size != record["bytes"] or info.st_mtime_ns != record["mtime_ns"]:
            raise ValueError(f"extra model source changed after verification: {path}")

def prepare(cfg, req, write=True):
    kind, port = req["kind"], str(req["port"])
    runner = ROOT / "native/supervisor.py"
    if not PYTHON.is_file() or not runner.is_file():
        raise ValueError("native Windows runtime is missing")
    verify_identity(kind)
    run = ROOT / "native_runs" / (time.strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex)
    stop = run / "STOP_MODEL"
    spec_path = run / "supervisor_config.json"
    spec = dict(kind=kind, result_dir=str(run), stop_file=str(stop),
                owner_pid=os.getpid(), port=int(port))
    # 2026-12-10 (maintainer): Carry the same VRAM and video/editor policy into native supervision.
    spec["vram_need_mib"] = int(req.get("vram_need_mib", 30000))
    spec["editors_block"] = bool(req.get("editors_block", False))
    spec["mic_blocks"] = bool(req.get("mic_blocks", False))
    spec["video_keywords"] = list(req.get("video_keywords") or ["video", "影片", "h3", "minimax_h3", "fl2va", "ref2va", "t2v", "i2v", "wan", "ltx", "hunyuanvideo", "animatediff"])
    spec["image_exclude_keywords"] = list(req.get("image_exclude_keywords") or ["h3_image", "minimax_h3_image", "image"])
    spec["comfy_ports"] = list(req.get("comfy_ports") or [8188, 8191])
    if kind == "native_strata":
        cfg_path = run / "strata_config.json"
        template = read(REFERENCE / "configs/strata_original_4096_mtp0.json")
        args = template["args"]
        if (args[args.index("--max-ctx") + 1] != "4096"
                or template.get("qwen4_mtp_mode") != "off"
                or template.get("model_name") != req["alias"]
                or Path(args[args.index("--model") + 1]) != MODELS / "strata/Qwen4-35B-A3B-Balanced.strata"
                or Path(args[args.index("--ple-gguf") + 1]) != MODELS / "strata/Qwen4-35B-A3B-PLE-Q8_0.gguf"):
            raise ValueError("Strata template differs from the verified original profile")
        # 2026-12-09 (maintainer): keep the verified SC117 model identity while retaining the original PLE and tokenizer.
        if req.get("model_path"):
            verify_extra_identity("q4-strata-sc117", req["model_path"])
            args[args.index("--model") + 1] = str(Path(req["model_path"]))
        args[args.index("--max-ctx") + 1] = str(req["ctx"])
        entry = [str(CONTROL / "serve/server.py")]
        if req["ctx"] == 262144:
            args[args.index("--kv") + 1] = "q4_0"
        # 2026-12-09 (maintainer): Explicit budgets override the fixed high-context flags for shared-GPU Strata profiles.
        if req.get("vram_budget") is not None:
            args.extend(("--vram-budget", str(req["vram_budget"]), "--elastic", "kv", "--kv-init-cells", "256"))
            # 2026-12-09 (maintainer): Estimate intentional system-RAM expert residency as model size plus 2 GiB buffer minus VRAM budget.
            model_file = Path(req.get("model_path") or args[args.index("--model") + 1])
            planned_shared_mib = max(0.0, model_file.stat().st_size / (1024 ** 2) + 2048 - float(req["vram_budget"]) * 1024)
            spec["planned_shared_mib"] = planned_shared_mib
        if req.get("share_gpu"):   # 2026-12-10 (maintainer): retain planned shared-RAM accounting for the supervisor.
            spec["share_gpu"] = True
            entry.insert(0, str(Path(__file__).with_name("strata_flags.py")))
        # 2026-12-09 (maintainer): Keep existing fixed flags unchanged for profiles without an explicit budget.
        elif req["ctx"] > 32768 or (req["ctx"] >= 32768 and not req.get("model_path")):
            args.extend(STRATA_FIXED_EXPERT_FLAGS)
            entry.insert(0, str(Path(__file__).with_name("strata_flags.py")))
        template.update(host="127.0.0.1", port=int(port), parallel=1, max_queue=0,
                        log=str(run / "native_engine.log"))
        spec.update(cwd=str(CONTROL), command=[
            str(PYTHON), *entry, "--engine", "strata",
            "--config", str(cfg_path), "--host", "127.0.0.1", "--port", port,
            "--parallel", "1", "--max-queue", "0", "--offline",
            "--tokenizer", str(MODELS / "strata/tokenizer"), "--no-fit-max-tokens",
        ])
    else:
        cfg_path = run / "sglang_linux_config.json"
        template = read(REFERENCE / "resume_both/configs" / SG_TEMPLATE)
        command = template["command"]
        path_wsl = req.get("model_path_wsl")
        # 2026-12-09 (maintainer): Only candidate SGLang templates may vary the request concurrency flag.
        replaceable = {"--model-path", "--served-model-name", "--context-length", "--max-total-tokens"}
        if path_wsl:
            replaceable.add("--max-running-requests")
        stable = []
        i = 0
        while i < len(command):
            if command[i] in replaceable:
                i += 2
            else:
                stable.append(command[i]); i += 1
        expected_stable = SG_TEMPLATE_STABLE
        if path_wsl:
            # 2026-12-09 (maintainer): Candidate comparison ignores the template slot value, while the original stays exact.
            expected_stable = tuple(v for i, v in enumerate(SG_TEMPLATE_STABLE)
                                    if i not in (SG_TEMPLATE_STABLE.index("--max-running-requests"),
                                                 SG_TEMPLATE_STABLE.index("--max-running-requests") + 1))
        if (tuple(stable) != expected_stable or "--speculative-algorithm" in command
                or template["env"]["CUDA_HOME"] != "/usr/local/cuda-13.0"):
            raise ValueError("SGLang template differs from the verified CUDA 13.0 original profile")
        original_options = {"--model-path": wsl_path(MODELS / "nvfp4"),
                            "--served-model-name": "qwen4-nvfp4-original",
                            "--context-length": "4096", "--max-total-tokens": "4096"}
        if any(command[command.index(k) + 1] != v for k, v in original_options.items()):
            raise ValueError("SGLang template differs from the verified original profile")
        # 2026-12-09 (maintainer): candidate context is restricted to 32K; the original profile stays at 4K.
        if req["ctx"] not in ((4096, 32768, 65536) if path_wsl else (4096,)):
            raise ValueError("SGLang context is not verified for this model path")
        if path_wsl:
            verify_extra_identity("q4-sglang-heretic", path_wsl)
        # 2026-12-09 (maintainer): Candidate SGLang reserves a full context per request; total KV tokens must fit one context.
        parallel = int(req.get("parallel") or 1) if path_wsl else 1
        kv_tokens = int(req["kv_tokens"] if req.get("kv_tokens") is not None else req["ctx"]) if path_wsl else req["ctx"]
        if path_wsl and (not 1 <= parallel <= 4 or kv_tokens < int(req["ctx"])):
            raise ValueError("SGLang candidate parallel must be 1..4 and kv_tokens must be >= context-length")
        options = {"--model-path": path_wsl or original_options["--model-path"],
                   "--served-model-name": req["alias"], "--context-length": str(req["ctx"]),
                   "--max-total-tokens": str(kv_tokens), "--max-running-requests": str(parallel)}
        for key, value in options.items():
            command[command.index(key) + 1] = value
        if parallel > 1:
            # 2026-12-09 (maintainer): 3 concurrent Hermes at 0.90 spilled to shared memory (prefill batched 3 prompts at once);
            # cap a prefill batch at one chunk, as in the single-request run, and leave more headroom.
            command[command.index("--mem-fraction-static") + 1] = "0.86"
            command += ["--max-prefill-tokens", "4096"]
        command[command.index("--port") + 1] = port
        # The model is governed by the gateway's idle policy and the Windows heartbeat.
        # A distinct local acceptance window, if staged, keeps the same absolute deadline across starts.
        deadline = validation_deadline()
        heartbeat = run / "heartbeat.json"
        template.update(result_dir=wsl_path(run / "linux"), heartbeat=wsl_path(heartbeat),
                        stop_file=wsl_path(stop), deadline=deadline or 2**40)
        spec.update(cwd=str(REFERENCE), linux_heartbeat=str(heartbeat), ple=PLE,
                    command=["wsl.exe", "-d", "Ubuntu-24.04", "--", WSL_PYTHON,
                             wsl_path(REFERENCE / "scripts/supervise_linux.py"), wsl_path(cfg_path)])
    spec["deadline"] = validation_deadline()
    if write:
        run.mkdir(parents=True, exist_ok=False)
        util.write_json(cfg_path, template)
        util.write_json(spec_path, spec)
        req["native_run"] = str(run)
    return [str(PYTHON), "-B", str(runner), str(spec_path)]

def validation_deadline():
    path = ROOT / "native/validation_window.json"
    if not path.is_file():
        return None
    deadline = read(path)["deadline_epoch"]
    if not isinstance(deadline, (int, float)) or not 0 < deadline - time.time() <= 7200:
        raise ValueError("native acceptance window closed; no GPU was started")
    return deadline

def _run(req):
    if not is_native(req) or not req.get("native_run"):
        raise ValueError("missing native ownership record")
    run = Path(req["native_run"]).resolve()
    run.relative_to((ROOT / "native_runs").resolve())
    return run

def request_stop(req):
    (_run(req) / "STOP_MODEL").touch()

def cleanup_confirmed(req):
    try:
        run = _run(req)
        win = read(run / "watchdog_result.json")
        if not win.get("cleanup_verified") or win["owned_alive"]:
            return False
        if req["kind"] == "native_sglang" and win["backend_spawned"]:
            return read(run / "linux/linux_watchdog_result.json")["owned_alive"] == []
        return True
    except (OSError, KeyError, ValueError):
        return False

def start(cfg, req, state_path):
    command = prepare(cfg, req)
    run = _run(req)
    with (run / "supervisor.log").open("xb") as logfile:
        process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=logfile,
                                   stderr=subprocess.STDOUT, creationflags=util.NOWIN)
    try:
        util.write_json(state_path, dict(pid=process.pid, base=req["base"], codes=[], n_loras=0,
                                        port=req["port"], started=util.now(), request=req))
        (run / "START_PERMIT").touch()
    except BaseException:
        request_stop(req)
        raise
    return 0
