# -*- coding: utf-8 -*-
"""llmt queue: run line tomls one after another (prep -> train -> gguf -> registry). Successor of train_queue_v2/v3.

queue.toml:
    name = "batch_x"                 # optional
    retries = 3                      # optional, train attempts per item (each resumes from checkpoint)
    gpu_wait_max_min = 600           # optional, overrides llmt.toml [gpu].wait_max_min
    items = ["lines/zh_x_v2.toml"]   # line toml paths (relative = relative to this file), or:
    [[item]]
    line = "lines/zh_y_v1.toml"
    prep_cfg = "<workspace>/.../scripts/cfg/prep_zh_y.json"   # optional: run prep when the train file is missing

Status: <logs>/queue_status.json, same layout as before (one key per LoRA, "_queue" for the runner); old keys kept.
Stop / pause: create <root>/STOP_QUEUE (checked between steps and while waiting for the GPU).
Background: one fixed task LLMTrain_Queue, /tr = pythonw <root>/llmt/llmt_run.py queue run <root>/llmt/queue_current.toml
"""
import shutil
import subprocess
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from pathlib import Path

from . import blind as blind_mod
from . import registry, train, util

PKG_PARENT = Path(__file__).resolve().parent.parent

TASK = "LLMTrain_Queue"


def status_path(cfg):
    return cfg.logs_dir / "queue_status.json"


def stop_flag(cfg):
    return cfg.root / "STOP_QUEUE"


def current_path(cfg):
    return cfg.deploy_dir / "queue_current.toml"


class Status:
    def __init__(self, cfg):
        self.path = status_path(cfg)
        self.d = util.read_json(self.path, {}) or {}

    def save(self, name, **kw):
        self.d.setdefault(name, {}).update(kw, updated=util.now())
        util.write_json(self.path, self.d)

    def state(self, name):
        return (self.d.get(name) or {}).get("state")


def load_queue(path):
    """Items are line tomls (training) or blind tomls (GPU A/B generation): `items = ["a.toml"]` (lines) and/or
    [[item]] tables with `line = ...` (+ optional prep_cfg) or `blind = ...`. Relative paths = relative to the queue file."""
    path = Path(path)
    with open(path, "rb") as f:
        q = tomllib.load(f)
    base = Path(q["base_dir"]) if q.get("base_dir") else path.parent   # set by start_background on the copy
    items = []
    for it in q.get("items", []):
        items.append({"line": it} if isinstance(it, str) else dict(it))
    for it in q.get("item", []):
        items.append(dict(it))
    for it in items:
        for k in ("line", "blind", "prep_cfg"):
            if it.get(k):
                lp = Path(it[k])
                it[k] = str(lp if lp.is_absolute() else (base / lp))
        if not (it.get("line") or it.get("blind")):
            raise SystemExit(f"{path}: queue item needs line= or blind=: {it}")
    q["items"] = items
    return q


def run_prep(cfg, prep_cfg, log):
    """llmt prep engine (copy of scripts/prep_style_data_v2.py + ja), run as a module from the deploy folder."""
    return train.run_logged([cfg.python, "-m", "llmt.engine_prep", prep_cfg], log, cwd=PKG_PARENT)


def run_blind(cfg, blind_toml, log=None):
    """GPU part of a blind set: outputs.json via an exclusive llama-server (eval port), then build the pages next to it."""
    b = blind_mod.load_blind(blind_toml)
    outputs = blind_mod.gen(cfg, b)
    reg = registry.by_name(registry.load(cfg))
    forbid = [x for l in b["lora"] for x in ((reg.get(l["name"]) or {}).get("label"), (reg.get(l["name"]) or {}).get("line")) if x]
    out = Path(outputs).parent
    blind_mod.build(b, outputs, out, forbid=forbid)
    blind_mod.update_index(out.parent, b, out)
    return {"state": "done", "outputs": str(outputs), "page": blind_mod.page_id(b["name"])}


def item_key(cfg, it):
    if it.get("blind"):
        return "blind:" + blind_mod.load_blind(it["blind"])["name"]
    return train.load_line(cfg, it["line"])["name"]


def run_queue(cfg, qpath, train_fn=None, wait_fn=None, prep_fn=None, blind_fn=None):
    """Runs items in order; the queue file is re-read before every item, so `llmt queue add` can append while it runs.
    Returns the final _queue state string."""
    train_fn = train_fn or train.train_line
    wait_fn = wait_fn or util.wait_gpu
    prep_fn = prep_fn or run_prep
    blind_fn = blind_fn or run_blind
    st = Status(cfg)
    flag = stop_flag(cfg)
    st.save("_queue", state="running", file=str(qpath), started=util.now())
    final, attempted = "finished", set()
    while True:
        q = load_queue(qpath)
        retries = int(q.get("retries", 3))
        if retries < 1:  # REVIEW_01 item 2: retries=0 used to crash on res=None
            raise SystemExit(f"{qpath}: retries must be >= 1 (got {retries})")
        wait_max = q.get("gpu_wait_max_min")
        nxt = None
        for it in q["items"]:
            try:
                key = item_key(cfg, it)
            except BaseException as e:  # unreadable item (missing/garbled toml): record it, never kill the runner
                key = "bad:" + str(it.get("line") or it.get("blind"))
                if key not in attempted:
                    attempted.add(key)
                    st.save(key, state=f"error {type(e).__name__}: {str(e)[:200]}")
                continue
            if key not in attempted and st.state(key) != "done":
                nxt = (it, key)
                break
        if nxt is None:
            break
        it, name = nxt
        attempted.add(name)
        if flag.exists():
            st.save(name, state="stopped_by_flag")
            final = "stopped_by_flag"
            break
        st.save("_queue", state="running", current=name)
        log = cfg.logs_dir / f"queue_{name.replace(':', '_')}.log"
        if it.get("blind"):
            ok = wait_fn(cfg, on_wait=lambda why, n=name: st.save(n, state=f"waiting_gpu ({why})"),
                         stop_flag=flag, max_min=wait_max)
            if not ok:
                final = "stopped_by_flag" if flag.exists() else "gpu_wait_timeout"
                st.save(name, state=final)
                break
            st.save(name, state="blind_gen", started=util.now(), blind_toml=it["blind"])
            try:
                res = blind_fn(cfg, it["blind"], log)
            except BaseException as e:  # SystemExit from a leak guard must not kill the queue either
                res = {"state": f"error {type(e).__name__}: {str(e)[:200]}"}
            st.save(name, **res)
            continue
        line = train.load_line(cfg, it["line"])
        if it.get("prep_cfg") and not Path(line["train"]).exists():
            st.save(name, state="prep")
            if prep_fn(cfg, it["prep_cfg"], log) != 0 or not Path(line["train"]).exists():
                st.save(name, state="failed_prep")
                continue
        res = None
        stopped = False
        for attempt in range(retries):
            ok = wait_fn(cfg, on_wait=lambda why, n=name: st.save(n, state=f"waiting_gpu ({why})"),
                         stop_flag=flag, max_min=wait_max)
            if not ok:
                stopped = True
                st.save(name, state="stopped_by_flag" if flag.exists() else "gpu_wait_timeout")
                break
            st.save(name, state="training" if not attempt else f"training (retry {attempt}, resumes from checkpoint)",
                    started=util.now(), line_toml=it["line"])
            try:
                res = train_fn(cfg, line, log=log)
            except Exception as e:  # keep the queue alive; next attempt resumes from checkpoint
                res = {"state": f"error {type(e).__name__}: {str(e)[:200]}"}
            if res["state"] in ("done", "failed_gguf", "stopped_eval_up"):  # release: eval-up stop is a result, not a crash
                break
        if stopped:
            final = "stopped_by_flag" if flag.exists() else "gpu_wait_timeout"
            break
        if res is None:  # defensive: no attempt ran
            res = {"state": "not_run"}
        extra = {k: res[k] for k in ("train", "loss", "lora_gguf", "lora_mb", "run_dir", "stopped") if k in res}
        st.save(name, state=res["state"], **extra)
    st.save("_queue", state=final, current=None)
    return final


def add(cfg, toml_path, kind="line", prep_cfg=None, qpath=None, run=subprocess.run, kick=True, dry_run=False):
    """Append one item to queue_current.toml; if the runner is not running, (re)start the fixed task.
    dry_run (release): validate and print what would be appended / whether the task would be kicked; write nothing."""
    qpath = Path(qpath or current_path(cfg))
    if not qpath.exists():
        raise SystemExit(f"no {qpath}; use `llmt queue start <queue.toml>` first")
    key = "blind" if kind == "blind" else "line"
    target = Path(toml_path)
    if not target.is_file():  # 11-03: a shell-mangled path was appended unchecked; refuse instead
        raise SystemExit(f"queue add: no such file {target}")
    try:
        blind_mod.load_blind(target) if key == "blind" else train.load_line(cfg, target)
    except Exception as e:
        raise SystemExit(f"queue add: {target} does not load as a {key} toml: {type(e).__name__}: {e}")
    if prep_cfg and not Path(prep_cfg).is_file():
        raise SystemExit(f"queue add: no such prep cfg {prep_cfg}")
    NL = "\n"
    block = f"{NL}[[item]]{NL}{key} = {util._tv(str(Path(toml_path).resolve()))}{NL}"
    if prep_cfg:
        block += f"prep_cfg = {util._tv(str(Path(prep_cfg).resolve()))}{NL}"
    if dry_run:
        state = ((Status(cfg).d.get("_queue") or {}).get("state"))
        print(f"DRY RUN (nothing written, no task touched): would append to {qpath}:{block}")
        print(f"runner state now: {state}; " + (f"would remove {stop_flag(cfg)} if present and run schtasks /run /tn {TASK}"
                                                  if kick and state != "running" else "would not kick the task"))
        return 0
    with open(qpath, "a", encoding="utf-8", newline=NL) as f:
        f.write(block)
    load_queue(qpath)  # validate
    state = ((Status(cfg).d.get("_queue") or {}).get("state"))
    print(f"appended {key} {toml_path} -> {qpath} (runner state: {state})")
    if kick and state != "running":
        if stop_flag(cfg).exists():
            stop_flag(cfg).unlink()
        r = run(["schtasks", "/run", "/tn", TASK], capture_output=True, text=True, creationflags=util.NOWIN)
        print(f"{TASK} run rc={r.returncode}")
    return 0


# --- background control ------------------------------------------------------------
TR_LIMIT = 261


def tr_string(cfg):
    return f'"{cfg.pythonw}" "{cfg.deploy_dir / "llmt_run.py"}" queue run "{current_path(cfg)}"'


def task_tr(cfg):
    tr = tr_string(cfg)
    if len(tr) >= TR_LIMIT:
        raise SystemExit(f"/tr would be {len(tr)} chars (limit {TR_LIMIT})")
    return tr


def is_default_config(cfg):
    from . import paths as P
    try:
        return Path(cfg.source).resolve() == Path(P.DEFAULT_CONFIG).resolve()
    except Exception:
        return False


def queue_copy_text(cfg, qpath):
    """queue_current.toml text: base_dir (where relative items point; 11-03 release) and, when a non-default llmt.toml is
    in use (`llmt --config X queue start`), llmt_config = X so the background `queue run` loads that config (release)."""
    src = Path(qpath).read_text(encoding="utf-8")
    d = tomllib.loads(src)
    head = ""
    if not d.get("base_dir"):
        head += f'base_dir = "{Path(qpath).resolve().parent.as_posix()}"\n'
    if not d.get("llmt_config") and getattr(cfg, "source", None) and not is_default_config(cfg):
        head += f'llmt_config = "{Path(cfg.source).resolve().as_posix()}"\n'
    return head + src


def start_background(cfg, qpath, run=subprocess.run, dry_run=False):
    q = load_queue(qpath)  # validate
    src = queue_copy_text(cfg, qpath)
    if dry_run:  # release: show everything, change nothing
        tr = tr_string(cfg)
        print(f"DRY RUN (nothing written, no task touched). Queue {qpath} is valid: {len(q['items'])} item(s)")
        for it in q["items"]:
            print(f"  - {it.get('line') or ('blind ' + str(it.get('blind')))}")
        print(f"would write {current_path(cfg)}:\n{src}")
        print(f"would remove {stop_flag(cfg)}" if stop_flag(cfg).exists() else f"STOP flag absent: {stop_flag(cfg)}")
        print(f"would run: schtasks /create /tn {TASK} /ru SYSTEM /rl HIGHEST /tr <below> /sc once /st 00:00 /f")
        print(f"would run: schtasks /run /tn {TASK}")
        print(f"/tr ({len(tr)} chars{'' if len(tr) < TR_LIMIT else ', TOO LONG'}): {tr}")
        return 0
    util.write_text(current_path(cfg), src)
    if stop_flag(cfg).exists():
        stop_flag(cfg).unlink()
    tr = task_tr(cfg)
    r1 = run(["schtasks", "/create", "/tn", TASK, "/ru", "SYSTEM", "/rl", "HIGHEST", "/tr", tr, "/sc", "once",
              "/st", "00:00", "/f"], capture_output=True, text=True, creationflags=util.NOWIN)
    r2 = run(["schtasks", "/run", "/tn", TASK], capture_output=True, text=True, creationflags=util.NOWIN)
    print(f"{TASK}: create rc={r1.returncode} run rc={r2.returncode}; queue {qpath} -> {current_path(cfg)}")
    print(f"/tr ({len(tr)} chars): {tr}")
    return r1.returncode or r2.returncode


def pause(cfg, dry_run=False):
    if dry_run:
        print(f"DRY RUN: would write {stop_flag(cfg)} (now {'present' if stop_flag(cfg).exists() else 'absent'}); "
              "the queue would stop before its next step, a running train would finish its attempt")
        return 0
    util.write_text(stop_flag(cfg), f"paused {util.now()}\n")
    print(f"STOP flag written: {stop_flag(cfg)} (queue stops before its next step; a running train finishes its attempt)")
    return 0


def resume(cfg, run=subprocess.run, dry_run=False):
    if dry_run:
        print(f"DRY RUN: would remove {stop_flag(cfg)} (now {'present' if stop_flag(cfg).exists() else 'absent'}) and run "
              f"schtasks /run /tn {TASK} on {current_path(cfg)} "
              f"({'exists' if current_path(cfg).exists() else 'MISSING: resume would stop with an error'})")
        return 0
    if stop_flag(cfg).exists():
        stop_flag(cfg).unlink()
    if not current_path(cfg).exists():
        raise SystemExit(f"no {current_path(cfg)}; use `llmt queue start <queue.toml>`")
    r = run(["schtasks", "/run", "/tn", TASK], capture_output=True, text=True, creationflags=util.NOWIN)
    print(f"{TASK} run rc={r.returncode}")
    return r.returncode


def show(cfg):
    d = util.read_json(status_path(cfg), {}) or {}
    print(f"STOP flag: {'present' if stop_flag(cfg).exists() else 'absent'}")
    print(f"_queue: {d.get('_queue')}")
    for k, v in d.items():
        if k != "_queue" and isinstance(v, dict) and v.get("state") != "done":
            print(f"  {k}: {v.get('state')} ({v.get('updated')})")
    print(f"done: {sum(1 for k, v in d.items() if isinstance(v, dict) and v.get('state') == 'done')}")
    return 0
