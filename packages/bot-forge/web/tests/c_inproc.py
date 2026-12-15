"""階段 2-C 測試輔助（子程序裡跑）：把指定的 board_api 原始碼（現版或改前備份）當成 web\\board_api.py 載入，
指向臨時樹，做一個動作後把結果印成 JSON。用法：python c_inproc.py <board_api 原始碼> <樹根> <動作 JSON>
動作：{"op":"call","verb":..,"payload":..}／{"op":"inject","exc":Reject|StateError|OSError|ValueError,"tid":..,"payload":..}
（讓 forge_json.check_task_id 遇到 tid 就丟該例外，再跑 thread）／{"op":"boss_events","events":[..]}（直接過 thread_boss_events）／{"op":"count_fails"}（needs_boss_index 丟例外後跑 monitor）／{"op":"reject_run","run_id":..}（後端判該 run 不可信後跑 monitor）／{"op":"load_all_fails"}（load_all 丟例外後跑 monitor）。
只讀臨時樹，不連 8791。"""
import json
import sys
from pathlib import Path

src, root, op = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
web = Path(__file__).resolve().parent.parent
ns = {"__name__": "board_api_under_test", "__file__": str(web / "board_api.py")}
exec(compile(Path(src).read_bytes().decode("utf-8"), str(web / "board_api.py"), "exec"), ns)
f = ns["load_forge"](root)
if op["op"] == "call":
    out = ns["call"](f, op["verb"], op["payload"])
elif op["op"] == "inject":
    fj, st = ns["forge_json"], ns["statestore"]
    make = {"Reject": lambda: fj.Reject("BAD_ID", "注入"), "StateError": lambda: st.StateError("注入"),
            "OSError": lambda: OSError("注入"), "ValueError": lambda: ValueError("注入")}[op["exc"]]
    orig = fj.check_task_id

    def patched(f_, tid, *a, **k):
        if tid == op["tid"]:
            raise make()
        return orig(f_, tid, *a, **k)

    fj.check_task_id = patched
    out = ns["call"](f, "thread", op["payload"])
elif op["op"] == "count_fails":  # 讓 teamrun.needs_boss_index 丟例外，再跑 monitor
    import teamrun

    def boom(*a, **k):
        raise ValueError("注入：計數失敗")

    teamrun.needs_boss_index = boom
    out = ns["call"](f, "monitor", op.get("payload") or {})
elif op["op"] == "reject_run":  # 後端 load_run 判某 run 不可信（看板自己仍讀得到 run.json），再跑 monitor
    import teamrun
    orig_load = teamrun.load_run

    def load(f_, rid, *a, **k):
        if rid == op["run_id"]:
            raise teamrun.RunUnreadable(rid, teamrun.runs_dir(f_) / rid / "run.json", "注入：重解析點被拒絕")
        return orig_load(f_, rid, *a, **k)

    teamrun.load_run = load
    out = ns["call"](f, "monitor", op.get("payload") or {})
elif op["op"] == "load_all_fails":  # 後端 load_all 整個讀不了，再跑 monitor（看板退回自讀）
    import teamrun

    def boom_all(*a, **k):
        raise OSError("注入：load_all 失敗")

    teamrun.load_all = boom_all
    out = ns["call"](f, "monitor", op.get("payload") or {})
elif op["op"] == "settings_backend_fails":  # 2-F：後端 settings.get 丟例外，再跑看板 settings
    import settings as backend

    def boom_get(*a, **k):
        raise OSError("注入：settings.get 失敗")

    backend.get = boom_get
    out = ns["call"](f, "settings", {})
elif op["op"] == "health_guarded":  # 2-G：monitor 只讀一份快照、不跑任何探測（網路、程序、巡檢）
    import os
    import socket
    import subprocess
    import urllib.request
    from monitor import health_collector as hc
    os.environ.pop("MYBOTS_HEALTH_PATH", None)
    os.environ.pop("MYBOTS_MONITOR_OUT", None)
    count = {"reads": 0, "probes": 0}
    real_read = hc.read_snapshot

    def counted(*a, **k):
        count["reads"] += 1
        return real_read(*a, **k)

    def forbidden(*a, **k):
        count["probes"] += 1
        raise RuntimeError("看板請求不准探測")

    hc.read_snapshot = counted
    for mod, name in ((hc, "run_once"), (hc, "collect"), (hc, "start_if_due"), (socket, "create_connection"),
                      (urllib.request, "urlopen"), (subprocess, "run"), (subprocess, "Popen")):
        setattr(mod, name, forbidden)
    code, m = ns["call"](f, "monitor", {})
    out = [code, dict(count, ok=m.get("ok"), overall=(m.get("health") or {}).get("overall"))]
elif op["op"] == "boss_events":
    out = [0, ns["thread_boss_events"](f, op["events"])]
else:
    raise SystemExit("unknown op")
sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False, default=str).encode("utf-8"))
