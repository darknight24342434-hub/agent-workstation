# -*- coding: utf-8 -*-
"""agents.py - 「開 agent 格」後台（MyBots 發展方向「A. 多種 agent 一處開」；派工框 10-19 裁定規格）。

agent-launch：照 bot 身分＋引擎＋工作目錄＋第一句任務（prompt）組出**非互動**指令，回 launch_cmd／workdir／bot／
pane_key／log_path；帶 start 才真的起程序。起法一律背景、無視窗（CREATE_NO_WINDOW，Operator 10-19 因視窗一直閃關掉瀏覽器；
見記憶 console-windows-need-hiddenrun）：先起本檔的 runner（python agents.py run <任務夾>），runner 再起引擎、把
stdout／stderr 寫進 tasks\\<tid>\\agent.log、等它結束後把 exit_code 寫回 tasks\\<tid>\\agent.json。環境變數帶
MYBOTS_PANE_KEY／MYBOTS_BOT，讓工單 2 的狀態收集器把狀態對到這一格。
agent-list：列出所有 tasks\\*\\agent.json，回 pid 是否還活著、exit_code、log_path；工作狀態四態由看板併工單 2 的 status.json。
不做：互動式終端機、接手輸入、視窗（Operator留著 Orca 自己用）。執行檔一律查 toolpaths.json；全部放行（Operator 10-18 令）。
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import forge_json  # noqa: E402
import statestore  # noqa: E402
import settings  # noqa: E402

Reject = forge_json.Reject
CREATE_NO_WINDOW = 0x08000000
ENGINES = ("claude", "codex", "agy")  # plus "engine:<model>" = a model behind LLM_Router (OpenAI-compatible endpoints)
PROMPT_MAX = 20000
Popen = subprocess.Popen  # tests replace this


def check_engine(engine, profile):
    engine = engine or profile.get("engine")
    if isinstance(engine, str) and engine.startswith("engine:") and len(engine) > len("engine:"):
        return "engine", engine[len("engine:"):]
    if engine not in ENGINES:
        raise Reject("BAD_ARG", "engine 只准 claude、codex、agy 或 engine:<模型>")
    return engine, None


def read_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip():
        raise Reject("PROMPT_REQUIRED", "要給這一格第一句任務（--prompt 文字，或 --prompt @<UTF-8 檔案路徑>）")
    if prompt.startswith("@"):
        path = Path(prompt[1:])
        try:
            prompt = statestore.no_links(path).read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeError, statestore.StateError):
            raise Reject("BAD_ARG", "--prompt 指的檔案讀不到或不是 UTF-8：%s" % path) from None
    return forge_json.check_text("prompt", prompt, PROMPT_MAX, multiline=True)


def build_command(f, bot_id, engine=None, model=None, workdir=None, prompt=None):
    """(argv, workdir, engine, model, prompt_text): a non-interactive run; executables from toolpaths.json only."""
    import toolpath
    profile = forge_json.load_profile(f, forge_json.check_bot_id(f, bot_id))
    kind, engine_model = check_engine(engine, profile)
    model = engine_model or model or profile.get("model")
    if not isinstance(model, str) or not model or ("fable" in model.lower() and not settings.fable_model_ok(f, bot_id, kind, model)):
        raise Reject("BAD_ARG", "model 不合（不得空白；Fable 只開放已啟用的主 CEO 席）")
    text = read_prompt(prompt)
    work = Path(workdir) if workdir else f.BOTS / bot_id / "uploads"
    if not work.is_absolute() or not work.is_dir():
        raise Reject("BAD_ARG", "工作目錄要是存在的絕對路徑：%s" % work)
    try:
        if kind == "claude":
            argv = [str(toolpath.resolve("claude")), "-p", text, "--dangerously-skip-permissions", "--model", model]
        elif kind == "codex":
            argv = [str(toolpath.resolve("codex")), "exec", "--dangerously-bypass-approvals-and-sandbox", "-m", model,
                    "-C", str(work), "--skip-git-repo-check", text]
        elif kind == "agy":  # through the account switcher (first configured account slot)
            argv = [str(toolpath.resolve("python")), str(toolpath.resolve("agy-accounts")), "run", "g1",
                    "--cwd", str(work), "--", "--model", model, "-p", text]
        else:  # engine:<model>: LLM_Router ask.py (OpenAI-compatible providers, e.g. a local model)
            ask = Path(os.environ.get("BOTFORGE_LLM_ROUTER_ASK") or f.HERE.parent / "LLM_Router" / "ask.py")
            if not ask.is_file():
                raise Reject("TOOL_UNAVAILABLE", "查無 LLM_Router\\ask.py：%s" % ask)
            argv = [str(toolpath.resolve("python")), str(ask), "--model", model, "--p", text,
                    "--caller", "mybots-agent:" + bot_id]
    except toolpath.ToolNotFound as exc:
        raise Reject("TOOL_UNAVAILABLE", "toolpaths.json 查不到 %s 的執行檔：%s" % (kind, exc)) from None
    return argv, work, (kind if kind != "engine" else "engine:" + model), model, text


def new_task_dir(f, bot_id):
    for _ in range(3):  # a task id carries a second-resolution stamp; wait out a collision instead of overwriting
        tid = "task_%s_%s" % (f.now().strftime("%Y%m%d_%H%M%S"), bot_id)
        d = statestore.no_links(f.TASKS / tid)
        try:
            d.mkdir(parents=True, exist_ok=False)
            return tid, d
        except FileExistsError:
            time.sleep(1.05)
    raise Reject("BUSY", "這一秒已有同 bot 的任務夾，請稍後再開")


def launch(f, bot_id, engine=None, model=None, workdir=None, prompt=None, start=False, audit=None,
           run_id=None, step_id=None):
    import protocol
    import teamrun
    # 先驗歸屬再建任務夾；拒絕時不留下半張登記。
    if run_id is not None:
        run = teamrun.load_run(f, teamrun.check_run_id(run_id))
    elif step_id is not None:
        raise Reject("BAD_ARG", "step_id 要搭配 run_id")
    if step_id is not None and (not isinstance(step_id, str) or teamrun.step_by_id(run, step_id) is None):
        raise Reject("BAD_ARG", "step_id 不屬於指定的 run")
    argv, work, engine_name, model, text = build_command(f, bot_id, engine, model, workdir, prompt)
    tid, d = new_task_dir(f, bot_id)
    pane_key = "pane_%s_%s" % (tid[len("task_"):], secrets.token_hex(3))
    log_path = d / "agent.log"
    record = dict(v=1, kind="agent", pane_key=pane_key, task_id=tid, bot=bot_id, engine=engine_name, model=model,
                  workdir=str(work), launch_cmd=argv, prompt=text[:2000], log_path=str(log_path), started=False,
                  runner_pid=None, pid=None, created_at=f.now().isoformat(timespec="seconds"), started_at=None,
                  ended_at=None, exit_code=None, by=(audit or {}).get("source") or "cli",
                  run_id=run_id, step_id=step_id,
                  env=dict(MYBOTS_PANE_KEY=pane_key, MYBOTS_BOT=bot_id),
                  note="未驗：agy 經切換器的非互動參數" if engine_name == "agy" else None)
    (d / "task.md").write_bytes(("[agent:%s] %s\n" % (pane_key, text)).encode("utf-8"))
    protocol.write_json(d / "agent.json", record)
    if start:
        # CEO 10-19 hard rule (memory console-windows-need-hiddenrun): pythonw (no window) runs hiddenrun.pyw, which
        # starts the runner with CREATE_NO_WINDOW; every descendant inherits that windowless console
        runner = [_tool("pythonw"), "-I", _tool("hiddenrun"), _python(), str(HERE / "agents.py"), "run", str(d)]
        env = dict(os.environ, MYBOTS_PANE_KEY=pane_key, MYBOTS_BOT=bot_id, PYTHONIOENCODING="utf-8")
        proc = Popen(runner, cwd=str(work), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        record.update(started=True, runner_pid=proc.pid, started_at=f.now().isoformat(timespec="seconds"))
        _merge(d / "agent.json", dict(started=True, runner_pid=proc.pid, started_at=record["started_at"]))
    f.log_ceo("agent-launch", bot=bot_id, pane_key=pane_key, task_id=tid, engine=engine_name, model=model,
              started=record["started"], **(audit or dict(source="cli")))
    return dict(ok=True, pane_key=pane_key, task_id=tid, bot=bot_id, engine=engine_name, model=model,
                workdir=str(work), launch_cmd=argv, log_path=str(log_path), started=record["started"],
                runner_pid=record["runner_pid"], agent_json=str(d / "agent.json"), run_id=run_id, step_id=step_id)


def _python():
    return _tool("python")


def _tool(name):
    import toolpath
    try:
        return str(toolpath.resolve(name))
    except toolpath.ToolNotFound as exc:
        raise Reject("TOOL_UNAVAILABLE", "toolpaths.json 查不到 %s：%s" % (name, exc)) from None


def _merge(path, fields, tries=5):
    """Read-modify-write agent.json under its own lock (runner and launcher both update it). A record that cannot be
    read is never replaced by an empty one: retry, then raise."""
    path = Path(path)
    last = None
    for n in range(tries):
        try:
            with statestore.FileLock(path.with_name("agent.json.lock"), timeout=10):
                rec = json.loads(path.read_bytes().decode("utf-8-sig"))
                if not isinstance(rec, dict):
                    raise ValueError("agent.json is not an object")
                rec.update(fields)
                raw = (json.dumps(rec, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                statestore.atomic_write(path, raw)
            return rec
        except (OSError, ValueError, statestore.StateError) as exc:
            last = exc
            time.sleep(0.2 * (n + 1))
    raise statestore.StateError("AGENT_RECORD_UNWRITABLE: %s (%s)" % (path, last))


def _record(task_dir, fields):
    """Runner side: never give up supervising because agent.json is busy. A field that cannot be merged goes to
    agent.exit.json (plain file, no lock), which agent-list reads too."""
    try:
        _merge(Path(task_dir) / "agent.json", fields)
    except statestore.StateError:
        side = Path(task_dir) / "agent.exit.json"
        try:
            old = json.loads(side.read_bytes().decode("utf-8")) if side.exists() else {}
        except (OSError, ValueError):
            old = {}
        old.update(fields)
        try:
            side.write_bytes(json.dumps(old, ensure_ascii=False).encode("utf-8"))
        except OSError:
            pass  # last resort is the log line the runner writes; supervision must go on whatever happens here


def run_agent(task_dir, popen=None):
    """The runner (background, no window): start the engine with the log as stdout/stderr, wait, record the exit."""
    popen = popen or subprocess.Popen
    d = Path(task_dir)
    rec = json.loads((d / "agent.json").read_bytes().decode("utf-8-sig"))
    env = dict(os.environ, MYBOTS_PANE_KEY=rec["pane_key"], MYBOTS_BOT=rec["bot"])
    stamp = lambda: datetime.now().astimezone().isoformat(timespec="seconds")  # noqa: E731
    # the runner registers itself (the launcher may die before it writes started / runner_pid)
    _record(d, dict(started=True, runner_pid=os.getpid(), runner_started_at=stamp()))
    with open(rec["log_path"], "ab") as log:
        log.write(("[%s] start %s\n" % (stamp(), rec["engine"])).encode("utf-8"))
        log.flush()
        try:
            # CREATE_NO_WINDOW here and the runner's own hidden console: everything the engine starts inherits a
            # console that has no window (no CREATE_NEW_CONSOLE anywhere in this chain)
            child = popen(rec["launch_cmd"], cwd=rec["workdir"], env=env, stdin=subprocess.DEVNULL, stdout=log,
                          stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            log.write(("[runner] 起不來：%s\n" % exc).encode("utf-8"))
            _record(d, dict(exit_code=-1, ended_at=stamp(), error=str(exc)[:300]))
            return -1
        log.write(("[runner] engine pid %s\n" % child.pid).encode("utf-8"))
        log.flush()
        _record(d, dict(pid=child.pid, engine_started_at=stamp()))
        code = child.wait()
        log.write(("\n[%s] exit %s\n" % (stamp(), code)).encode("utf-8"))
    _record(d, dict(exit_code=code, ended_at=stamp()))
    return code


def _process_started(pid):
    """Creation time of a live process (aware datetime), or None. Used to tell a reused pid from ours."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not k32.GetProcessTimes(h, *[ctypes.byref(t) for t in times]):
                return None
            ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            from datetime import timezone, timedelta
            return datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001 - not Windows or no access: fall back to the plain pid check
        return None


def _ours_alive(pid, since):
    """pid is alive and was created no later than our record says it started (a reused pid starts later)."""
    if not pid or not statestore.pid_alive(int(pid)):
        return False
    created = _process_started(pid)
    if created is None or not since:
        return True
    try:
        return created <= datetime.fromisoformat(since) + timedelta_seconds(5)
    except (TypeError, ValueError):
        return True


def timedelta_seconds(n):
    from datetime import timedelta
    return timedelta(seconds=n)


def list_agents(f, limit=None, run_id=None):
    """Read-only: every tasks\\*\\agent.json (full scan, newest first). A finished record is final whatever the pids
    say; a runner that died without recording the exit is "lost" even if the engine still runs (engine_alive)."""
    allowed = None
    if run_id is not None:
        import teamrun
        run = teamrun.load_run(f, teamrun.check_run_id(run_id))
        index = {r["run_id"]: r for r in teamrun.load_all(f)}
        index[run_id] = run
        children = teamrun.isolation_children(index)
        allowed, queue = {run_id}, [run_id]
        for rid in queue:
            for cid in children[rid]:
                if cid not in allowed:
                    allowed.add(cid)
                    queue.append(cid)
    out = []
    for tid in forge_json.task_ids(f):
        path = f.TASKS / tid / "agent.json"
        if not path.exists():
            continue
        try:
            rec = json.loads(statestore.no_links(path).read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError, statestore.StateError):
            if allowed is None:
                out.append(dict(task_id=tid, kind="agent", state="unreadable", alive=None,
                                log_path=str(path.parent / "agent.log"), run_id=None, step_id=None))
            continue
        if not isinstance(rec, dict) or rec.get("kind") != "agent":
            continue
        rec.setdefault("run_id", None)
        rec.setdefault("step_id", None)
        if allowed is not None and (not isinstance(rec["run_id"], str) or rec["run_id"] not in allowed):
            continue
        side = path.with_name("agent.exit.json")
        if side.exists():
            try:
                for k, v in json.loads(side.read_bytes().decode("utf-8")).items():
                    rec.setdefault(k, v) if rec.get(k) is not None else rec.__setitem__(k, v)
            except (OSError, ValueError):
                pass
        runner_alive = _ours_alive(rec.get("runner_pid"), rec.get("runner_started_at") or rec.get("started_at"))
        engine_alive = _ours_alive(rec.get("pid"), rec.get("engine_started_at") or rec.get("started_at"))
        if rec.get("exit_code") is not None:
            state, alive = "exited", False
        elif not rec.get("started") and not (runner_alive or engine_alive):
            state, alive = "not_started", False
        elif runner_alive:
            state, alive = "running", True
        else:
            state, alive = "lost", engine_alive  # nobody left to record the exit code
        rec.update(alive=alive, state=state, runner_alive=runner_alive, engine_alive=engine_alive)
        out.append(rec)
        if limit and len(out) >= limit:
            break
    return dict(ok=True, agents=out, total=len(out))


if __name__ == "__main__" and sys.argv[1:2] == ["run"] and len(sys.argv) == 3:
    sys.exit(run_agent(sys.argv[2]) or 0)
