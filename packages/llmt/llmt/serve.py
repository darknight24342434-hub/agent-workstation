# -*- coding: utf-8 -*-
"""llmt serve: llama-server on 127.0.0.1:<tryout port> with LoRAs from the registry, serving webui/ (the try-out page).

Replaces scripts/serve_tryout.py. Same webui/styles.json + meta.json format, same logs/tryout_<port>.{json,log}.
Background start goes through the one fixed scheduled task LLM_Tryout whose /tr never changes:
    pythonw <root>/llmt/llmt_run.py serve start --from-file <root>/llmt/serve_request.json
All parameters live in serve_request.json, so the 261-char /tr limit can never truncate them.
"""
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import native, registry, util

TASK = "LLM_Tryout"
TR_LIMIT = 261


def norm(code):
    """serve_tryout.norm(): en_b -> en_b_v1 (names without a version mean v1)."""
    code = code.strip().lower().replace("-", "_")
    return code if re.search(r"_v\d+(_orca)?$", code) else code + "_v1"


def resolve(reg, codes, base):
    """Map user codes to registry entries: exact name, then the old norm() rule, then <norm>_<base>."""
    idx = registry.by_name(reg)
    out, missing = [], []
    for c in codes:
        c = c.strip()
        if not c:
            continue
        cands = [c, norm(c), norm(c) + f"_{base}"]
        hit = next((idx[x] for x in cands if x in idx), None)
        (out if hit else missing).append(hit or c)
    if missing:
        raise SystemExit(f"not in registry: {missing} (run `llmt register --sync` or check names)")
    return out


def select(cfg, reg, base, all_=False, loras=None, really_all=False):
    """really_all: every active LoRA on this base. all_: the [serve].default_loras set. Else the given codes."""
    if really_all:
        ents = [e for e in sorted(reg["loras"], key=lambda e: e["name"]) if e["status"] == "active" and e["base"] == base]
    elif all_:
        default = list(cfg.serve.get("default_loras") or [])
        if not default:
            raise SystemExit("--all loads [serve].default_loras from llmt.toml, which is empty; set it or use --really-all")
        ents = resolve(reg, default, base)
    else:
        ents = resolve(reg, loras or [], base)
    if really_all or all_:  # sets skip products whose GGUF vanished (registry missing_since); explicit --loras still fail
        skipped = [e["name"] for e in ents if e.get("missing_since")]
        if skipped:
            print(f"skipping LoRAs whose GGUF is missing: {skipped}", file=sys.stderr)
        ents = [e for e in ents if not e.get("missing_since")]
    wrong = [e["name"] for e in ents if e["base"] != base]
    if wrong:
        raise SystemExit(f"LoRAs trained on another base than '{base}': {wrong}")
    gone = [e["gguf"] for e in ents if not Path(e["gguf"]).exists()]
    if gone:
        raise SystemExit(f"missing LoRA files: {gone}")
    return ents


def styles_of(ents):
    return [{"id": i, "code": e["name"], "label": e["label"], "instruction": e["instruction"], "lang": e["lang"]}
            for i, e in enumerate(ents)]


def build_cmd(cfg, base_key, ents, port, ctx=None, parallel=None, cache_type=None):
    """ctx / parallel override [serve] for one start (release: the gateway asks for 32768 x 1 slot for Hermes).
    cache_type (release, 11-04): KV cache type for K and V (q8_0 halves the KV memory; needs -fa on, which is set)."""
    b = cfg.base(base_key)
    s = cfg.serve
    if ctx:
        s["ctx"] = int(ctx)
    if parallel:
        s["parallel"] = int(parallel)
    cmd = [str(b["llama_server"]), "-m", str(b["gguf"])]
    if ents:
        # b11429/b11712 keep only the last of repeated --lora flags: all adapters go in one comma-separated value
        cmd += ["--lora", ",".join(str(Path(e["gguf"])) for e in ents), "--lora-init-without-apply"]
    cmd += ["--host", "127.0.0.1", "--port", str(port), "-ngl", "99", "-c", str(s["ctx"]), "-np", str(s["parallel"]),
            "-fa", "on", "--jinja", "--chat-template-kwargs", '{"enable_thinking":false}',
            "--path", str(cfg.webui_dir), "--alias", str(s["alias"])]
    if cache_type:
        cmd += ["--cache-type-k", str(cache_type), "--cache-type-v", str(cache_type)]
    # 2026-12-11 (maintainer): [serve].extra_args, e.g. MTP speculative decoding for the LoRA server
    return cmd + [str(x) for x in s.get("extra_args") or []]


def state_path(cfg, port):
    return cfg.logs_dir / f"tryout_{port}.json"


def log_path(cfg, port):
    return cfg.logs_dir / f"tryout_{port}.log"


def health(port, timeout=3):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            raw = r.read()
            try:
                obj = json.loads(raw.decode("utf-8"))
            except ValueError:
                obj = None   # native engines (SGLang) answer 200 with an empty / plain body
            if isinstance(obj, dict) and obj.get("status") is not None:
                return obj.get("status")
            return "ok" if r.status == 200 else f"http {r.status}"
    except Exception as e:
        return f"down ({type(e).__name__})"


# == gateway.DEFAULTS ctx / parallel / cache_type (test_release checks they agree). 11-04 11:4x Fable: one 64k slot with
# a q8_0 KV cache, matching Hermes' local-local context_length 65536 (32k slots made client-a's long chats overflow).
GATEWAY_PROFILE = {"ctx": 65536, "parallel": 1, "cache_type": "q8_0"}


def gateway_profile(cfg):
    """release (Fable 11-04): every 8098 start uses the gateway's slot profile unless the caller says otherwise, so a
    `serve start --all` from another frame no longer leaves small slots that make Hermes' long prompts fail (400).
    -> (ctx, parallel, cache_type) from [gateway] in llmt.toml, else the gateway defaults. cache_type "" = f16."""
    g = dict(cfg.raw.get("gateway", {}) or {})
    ct = g.get("cache_type", GATEWAY_PROFILE["cache_type"])
    return (int(g.get("ctx") or GATEWAY_PROFILE["ctx"]), int(g.get("parallel") or GATEWAY_PROFILE["parallel"]),
            str(ct or ""))


def make_request(cfg, base=None, all_=False, loras=None, port=None, really_all=False, ctx=None, parallel=None,
                 cache_type=None):
    pc, pp, pt = gateway_profile(cfg)
    return {"base": base or cfg.default_base, "all": bool(all_), "really_all": bool(really_all), "loras": list(loras or []),
            "port": int(port or cfg.ports["tryout"]), "ctx": int(ctx or pc), "parallel": int(parallel or pp),
            "cache_type": pt if cache_type is None else str(cache_type), "requested": util.now()}


def request_path(cfg):
    return cfg.deploy_dir / "serve_request.json"


def tr_string(cfg):
    return f'"{cfg.pythonw}" "{cfg.deploy_dir / "llmt_run.py"}" serve start --from-file "{request_path(cfg)}"'


def task_tr(cfg):
    tr = tr_string(cfg)
    if len(tr) >= TR_LIMIT:
        raise SystemExit(f"/tr would be {len(tr)} chars (limit {TR_LIMIT}); shorten root")
    return tr


def make_model_request(cfg, name, prof, port=None):
    """release (11-04, maintainer: every Hermes gets the 3 local models): a whole-model profile from [gateway.models.<name>]
    (e.g. Flash-Next model-b / Qwen-Strata / DS) on the same 8098 port: no LoRAs, MoE experts on the CPU (--n-cpu-moe
    or custom extra_args), the gateway slot profile unless the profile says otherwise."""
    pc, pp, pt = gateway_profile(cfg)
    if prof.get("kind"):   # native engine (Strata / SGLang): no gguf, no llama-server
        return native.make_request(cfg, name, prof, port or cfg.ports["tryout"], (pc, pp, pt))
    return {"model": name, "gguf": str(prof["gguf"]), "llama_server": str(prof.get("llama_server") or cfg.llama_server),
            "n_cpu_moe": int(prof["n_cpu_moe"]) if "n_cpu_moe" in prof and prof["n_cpu_moe"] is not None else 48,
            "n_gpu_layers": str(prof.get("n_gpu_layers", 99)),
            "fa": str(prof.get("fa", "on") or "on"),
            "chat_template_kwargs": str(prof.get("chat_template_kwargs", '{"enable_thinking":false}')),
            "alias": str(prof.get("alias") or name),
            "extra_args": [str(x) for x in prof.get("extra_args") or []],
            # 11-04: with experts kept on the CPU, mmap made Qwen-Strata take 166 s to load; llama.cpp itself says
            # "consider --load-mode none". Profile load_mode = "" keeps llama.cpp's default (auto = mmap).
            "load_mode": str(prof.get("load_mode", "none") or ""),
            "base": cfg.default_base, "all": False, "really_all": False, "loras": [],
            "port": int(port or cfg.ports["tryout"]), "ctx": int(prof.get("ctx") or pc),
            "parallel": int(prof.get("parallel") or pp),
            "cache_type": str(prof["cache_type"]) if "cache_type" in prof else pt, "requested": util.now()}


def build_model_cmd(req):
    cmd = [req["llama_server"], "-m", req["gguf"], "--host", "127.0.0.1", "--port", str(req["port"]),
           "-ngl", req.get("n_gpu_layers", "99")]
    if int(req.get("n_cpu_moe", 48)) > 0:
        cmd += ["--n-cpu-moe", str(req["n_cpu_moe"])]
    cmd += ["-c", str(req["ctx"]), "-np", str(req["parallel"]), "-fa", str(req.get("fa") or "on"), "--jinja"]
    if req.get("chat_template_kwargs"):
        cmd += ["--chat-template-kwargs", str(req["chat_template_kwargs"])]
    cmd += ["--alias", req["alias"]]
    if req.get("cache_type"):
        cmd += ["--cache-type-k", req["cache_type"], "--cache-type-v", req["cache_type"]]
    if req.get("load_mode"):
        cmd += ["--load-mode", req["load_mode"]]
    return cmd + list(req.get("extra_args") or [])


def loaded_model(st):
    """Which profile a running 8098 serves: the request's "model", else the LoRA setup (base-model)."""
    return ((st or {}).get("request") or {}).get("model") or "base-model"


def prepare(cfg, req, write=True):
    """Resolve the request, return (cmd, ents); write styles.json/meta.json only when write=True. No process is started."""
    if req.get("kind") in native.KINDS:   # native engine under the tested supervisors
        return native.prepare(cfg, req, write), []
    if req.get("model") and req.get("gguf"):   # release whole-model profile: nothing to resolve, try-out page untouched
        if not Path(req["gguf"]).is_file():
            raise SystemExit(f"model file missing: {req['gguf']}")
        return build_model_cmd(req), []
    reg = registry.load(cfg)
    ents = select(cfg, reg, req["base"], req.get("all"), req.get("loras"), req.get("really_all", False))
    b = cfg.base(req["base"])
    if write:
        util.write_json(cfg.webui_dir / "styles.json", styles_of(ents))
        util.write_text(cfg.webui_dir / "meta.json", json.dumps({"base": req["base"], "base_label": b["label"]}, ensure_ascii=False))
    return build_cmd(cfg, req["base"], ents, req["port"], req.get("ctx"), req.get("parallel"), req.get("cache_type")), ents


def run_foreground(cfg, req, popen=subprocess.Popen):
    """What the LLM_Tryout task runs: start llama-server and stay alive while it runs."""
    port = req["port"]
    if health(port) == "ok":
        return 0
    cmd, ents = prepare(cfg, req)
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    with open(log_path(cfg, port), "w", encoding="utf-8") as logf:
        proc = popen(cmd, stdout=logf, stderr=subprocess.STDOUT, creationflags=util.NOWIN)
        util.write_json(state_path(cfg, port), {"pid": proc.pid, "base": req["base"], "codes": [e["name"] for e in ents],
                                                "n_loras": len(ents), "port": port, "started": util.now(),
                                                "request": req})
        return proc.wait()


def _out(r):
    return " ".join(str(getattr(r, k, "") or "").strip() for k in ("stdout", "stderr")).strip()


def start_background(cfg, req, run=subprocess.run):
    """Write serve_request.json and (re)create + run the one fixed task LLM_Tryout."""
    if health(req["port"]) == "ok":
        print("already running:", util.read_json(state_path(cfg, req["port"]), {}))
        return 0
    if native.is_native(req):
        if port_listeners(req["port"], run):
            return 1
        return native.start(cfg, req, state_path(cfg, req["port"]))
    cmd, ents = prepare(cfg, req, write=False)  # validate before touching the task; the task itself writes the page files
    util.write_json(request_path(cfg), req)
    tr = task_tr(cfg)
    # one-shot trigger at 00:00 (already past): only /run starts it, it never refires by itself (10-17 incident)
    r1 = run(["schtasks", "/create", "/tn", TASK, "/tr", tr, "/sc", "once", "/st", "00:00", "/f"],
             capture_output=True, text=True, creationflags=util.NOWIN)
    r2 = run(["schtasks", "/run", "/tn", TASK], capture_output=True, text=True, creationflags=util.NOWIN)
    print(f"{TASK}: create rc={r1.returncode} run rc={r2.returncode}; {len(ents)} LoRAs, base {req['base']}, port {req['port']}")
    print(f"/tr ({len(tr)} chars): {tr}")
    # release 11-04: a non-elevated caller (the gateway task) cannot /create over a task registered from an elevated ssh
    # session, but /run of the existing task works and the fixed /tr reads the request file just written. So a failed
    # /create only counts when the task does not exist; the result is the /run's. Outputs go to a small log either way.
    exists = r1.returncode == 0 or run(["schtasks", "/query", "/tn", TASK], capture_output=True, text=True,
                                       creationflags=util.NOWIN).returncode == 0
    try:
        util.write_text(cfg.logs_dir / f"tryout_{req['port']}_start.txt",
                        f"{util.now()} create rc={r1.returncode} {_out(r1)}\nrun rc={r2.returncode} {_out(r2)}\n"
                        f"task exists={exists}\n")
    except OSError:
        pass
    if r1.returncode and exists:
        print(f"{TASK}: /create failed (rc={r1.returncode}) but the task exists; using /run's result")
        return r2.returncode
    return r1.returncode or r2.returncode


def wait_health(port, timeout_s=900, sleep=time.sleep):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        h = health(port)
        if h == "ok":
            return True
        sleep(5)
    return False


def pid_alive(pid):
    """True while a process with this pid exists and has not exited (Windows OpenProcess; no extra dependency)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform != "win32":
        import os
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def port_listeners(port, run=subprocess.run):
    """PIDs LISTENING on TCP <port> (any local address), from `netstat -ano -p tcp`."""
    try:
        out = run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, errors="replace", creationflags=util.NOWIN, timeout=30).stdout
    except Exception:
        return []
    pids = set()
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING" \
                and parts[1].rsplit(":", 1)[-1] == str(port):
            try:
                pids.add(int(parts[4]))
            except ValueError:
                pass
    return sorted(pids)


def native_pending(st):
    req = (st or {}).get("request") or {}
    return native.is_native(req) and (not native.cleanup_confirmed(req) or pid_alive(st.get("pid")))


def stop(cfg, port=None, run=subprocess.run, sleep=time.sleep, owned_only=False):
    """Kill the server tree from the state file, then anything still LISTENING on the port.
    Returns 0 only when nothing listens on the port afterwards (REVIEW_01 item 4)."""
    port = int(port or cfg.ports["tryout"])
    st = util.read_json(state_path(cfg, port))
    req = (st or {}).get("request") or {}
    if native.is_native(req):
        if req.get("by") != "gateway":
            return 1
        native.request_stop(req)
        deadline = time.monotonic() + native.STOP_GRACE_S
        while time.monotonic() < deadline and (pid_alive(st.get("pid")) or port_listeners(port, run)):
            sleep(0.25)
        clean = not native_pending(st) and not port_listeners(port, run)
        print("native stop:", req["model"], "verified" if clean else "cleanup unverified")
        return 0 if clean else 1
    if owned_only:
        # The gateway may stop its own llama-server only, even if an unrelated listener
        # raced onto the same port. Preserve the separate explicit CLI stop behavior.
        from . import guard
        owned = guard.Probe(guard.settings(None), port=port).llama()
        if req.get("by") != "gateway" or (st or {}).get("pid") not in owned:
            return 1 if owned or port_listeners(port, run) else 0
    if st and (not owned_only or pid_alive(st.get("pid"))):
        r = run(["taskkill", "/pid", str(st["pid"]), "/t", "/f"], capture_output=True, text=True, errors="replace", creationflags=util.NOWIN)
        print("taskkill /t", st["pid"], r.returncode)
        sleep(2)
    else:
        print("no state file")
    left = port_listeners(port, run)
    if left and not owned_only:
        print(f"port {port} still has listeners {left}; killing their trees")
        for pid in left:
            r = run(["taskkill", "/pid", str(pid), "/t", "/f"], capture_output=True, text=True, creationflags=util.NOWIN)
            print("taskkill /t", pid, r.returncode)
        sleep(2)
        left = port_listeners(port, run)
    print("health after stop:", health(port), "| listeners:", left)
    if left:
        print(f"FAILED: port {port} still LISTENING by {left}")
        return 1
    return 0


def status(cfg, port=None):
    port = int(port or cfg.ports["tryout"])
    st = util.read_json(state_path(cfg, port))
    reg = registry.load(cfg)
    n_active = sum(1 for e in reg["loras"] if e["status"] == "active" and e["base"] == cfg.default_base)
    styles = util.read_json(cfg.webui_dir / "styles.json", [])
    print("health:", health(port))
    print("state:", json.dumps(st, ensure_ascii=False) if st else "no state file")
    print(f"styles.json: {len(styles)} entries; [serve].default_loras: {len(cfg.serve.get('default_loras') or [])}; "
          f"registry active ({cfg.default_base}): {n_active}")
    return 0
