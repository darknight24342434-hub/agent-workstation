"""BotForge 網頁入口的開發用本機伺服器（只用標準函式庫，只綁 127.0.0.1）。

端點：
  GET  /bots                 回 web/index.html
  GET  /agent/api/session    回假令牌 {"token": "..."}
  POST /bots/api/<動詞>      驗令牌與 JSON 型別後，不經 shell 執行 forge.py json <動詞> --stdin；
                             看板動詞（thread、monitor、agents、quota、peek、settings、frames、frame-dispatch、agent-launch）改執行
                             board_api.py --root <資料樹> <動詞> --stdin（WO3）。agents／quota 讀
                             BOTFORGE_AGENTS_FILE／BOTFORGE_QUOTA_FILE，沒設也沒有真實狀態檔就回 web/fixtures 假資料。
                             runs fixture 模式下 thread 讀該資料夾的 thread_<run_id>.json。

環境變數：
  BOTFORGE_DEV_ROOT            必填。指定要操作的資料樹（底下用 bots、tasks、talk、jobs）。
                               沒設就拒絕啟動；指向真實專案樹也拒絕。
  BOTFORGE_DEV_TEAMS_FIXTURE   選填。一個 JSON 檔，其 shared_qa 與 teams 會併進 bots 回覆的 teams 欄位。
                               只有開發用；真實 8791 沒有這個行為。
  BOTFORGE_DEV_RUNS_FIXTURE    選填。一個資料夾，放 runs.json 與 run_<id>.json；有設時 runs、run 直接回 fixture，
                               run-start、run-control 回假成功並把呼叫參數記到該資料夾的 calls.jsonl（不轉 forge.py）。
                               沒設就照常轉 forge.py。只有開發用；真實 8791 沒有這個行為。
  BOTFORGE_DEV_NO_BOARD        選填。設成 1 就模擬「8791 還沒接上 board_api」：看板動詞一律回 BAD_VERB（WO3）。
  BOTFORGE_DEV_ALLOW_ASSIGN    選填。設成 1 才讓 assign 真的送去 8791；沒設時 assign 在這裡就被擋下，
                               回 REJECTED_BEFORE_SUBMIT，不連真實 8791。

用法：python dev_server.py --port 8799
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent
PROJECT = WEB.parent
ENTRY = WEB / "dev_forge_entry.py"
INDEX = WEB / "index.html"
HOST = "127.0.0.1"

VERBS = ("bots", "bot", "tasks", "task", "pairs", "pair", "runs", "run",
         "create", "assign", "memory-add", "memory-forget", "routine-set", "upload", "run-start", "run-control")
READ_VERBS = ("bots", "bot", "tasks", "task", "pairs", "pair", "runs", "run")
# WO3（2026-10-19）：三分頁看板的動詞另成一張表，由 web/board_api.py 回答、不經 forge.py
# （8791 的 bots-bridge 要照同一張表分流，見 artifacts\WO3_board_20261019\wiring_patch.md）。
BOARD_VERBS = ("thread", "monitor", "agents", "quota", "peek", "settings", "frames", "frame-dispatch", "agent-launch")
BOARD_READ_VERBS = ("thread", "monitor", "agents", "quota", "peek", "settings", "frames", "frame-dispatch")
BOARD = WEB / "board_api.py"
# 工單 1 的人機介入寫入動詞（回答 ask、決定決策閘），照常轉 forge.py json；8791 也要放行同一張表。
PROTOCOL_VERBS = ("reply", "gate-resolve")
# 2026-10-20 後端 D 主 CEO 對話席（8791 BOT_VERBS 同步加了這兩個）：照常轉 forge.py json；開發樹不起 worker（dev_forge_entry）
CHIEF_VERBS = ("chief-say", "chief-log")
CHIEF_READ_VERBS = ("chief-log",)
# 2026-10-20 後端 2-F 設定寫入（8791 BOT_VERBS 同步加了 settings-get: read、settings-set: write）：照常轉 forge.py json，
# 開發樹的 settings.json／bots／teams.json 都在 --root 底下；providers.toml、技能 manifest 用 BOTFORGE_PROVIDERS_FILE／
# BOTFORGE_SKILLS_DIR 指到臨時副本（沒指時 providers.toml 落在資料樹上一層的 LLM_Router，不存在就拒絕寫）
SETTINGS_VERBS = ("settings-get", "settings-set")
SETTINGS_READ_VERBS = ("settings-get",)
RUN_FIXTURE_VERBS = ("runs", "run", "run-start", "run-control")
FIXTURE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FIXTURE_LOCK = threading.Lock()
TOKEN_HEADER = "X-Agent-Loop-Token"
BODY_MAX = 2097152  # same 2 MB per-request cap as 8791; one upload segment is about 1.33 MB of base64
TOKEN_ERROR = "agent loop token required"
TIMEOUT_READ, TIMEOUT_WRITE = 30, 90

# 與 Project.Fusion 的 bots-bridge.ts 同一張表；其餘代碼一律 422。
STATUS_BY_CODE = {"BAD_ARG": 400, "BAD_ID": 400, "NOT_FOUND": 404, "EXISTS": 409,
                  "CONFIRM_REQUIRED": 409, "REJECTED_BY_8791": 409, "REJECTED_BEFORE_SUBMIT": 409,
                  "CONFLICT": 409, "LAUNCHER_PENDING": 409}


class DevConfigError(Exception):
    pass


def status_for(body):
    code = body.get("code") if isinstance(body.get("code"), str) else ""
    if code.startswith("ENGINE_UNSUPPORTED_ON_8791"):
        return 400
    return STATUS_BY_CODE.get(code, 422)


def check_root(value):
    """沒設或指向真實專案樹就拒絕；通過時建立 bots、tasks 並回傳 Path。"""
    if not value:
        raise DevConfigError("BOTFORGE_DEV_ROOT 未設定：dev_server 預設不指向真實樹，請指定一個臨時資料夾")
    root = Path(value).resolve()
    real_bots = (PROJECT / "bots").resolve()
    if root == PROJECT.resolve() or (root / "bots").resolve() == real_bots:
        raise DevConfigError("BOTFORGE_DEV_ROOT 不可指向真實專案樹：" + str(root))
    if root in PROJECT.resolve().parents:
        raise DevConfigError("BOTFORGE_DEV_ROOT 不可是真實專案樹的上層：" + str(root))
    (root / "bots").mkdir(parents=True, exist_ok=True)
    (root / "tasks").mkdir(parents=True, exist_ok=True)
    return root


def load_teams_fixture(path):
    """讀測試用分隊資料，只留 shared_qa 與 teams；沒設回 None。"""
    if not path:
        return None
    data = json.loads(Path(path).read_bytes().decode("utf-8-sig"))
    return {k: data[k] for k in ("shared_qa", "teams", "chief") if k in data}


def make_subprocess_runner(root, python):
    """回傳 run(verb, body_bytes) -> (結束碼, stdout 位元組)；固定參數陣列、不經 shell。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    # 2-F：開發樹的設定寫入不能碰正式 providers.toml。沒指定、或指到正式那份時，一律改指資料樹裡的副本位置
    # （不存在就由後端拒絕寫；資料樹跟專案同層時，後端的預設推導會剛好落在正式檔，所以這裡一定要蓋掉）
    real_prov = (PROJECT.parent / "LLM_Router" / "providers.toml").resolve()
    prov = env.get("BOTFORGE_PROVIDERS_FILE")
    if not prov or Path(prov).resolve() == real_prov:
        env["BOTFORGE_PROVIDERS_FILE"] = str(Path(root) / "LLM_Router" / "providers.toml")
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW

    def run(verb, body):
        if verb in BOARD_VERBS:
            argv = [str(python), str(BOARD), "--root", str(root), verb, "--stdin"]
        else:
            argv = [str(python), str(ENTRY), str(root), verb, "--stdin"]
        timeout = TIMEOUT_READ if verb in READ_VERBS or verb in BOARD_READ_VERBS or verb in CHIEF_READ_VERBS or verb in SETTINGS_READ_VERBS else TIMEOUT_WRITE
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd=str(PROJECT), env=env,
                                shell=False, creationflags=flags)
        try:
            out, _ = proc.communicate(body, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return None, b""
        return proc.returncode, out
    return run


class Context:
    def __init__(self, runner, token=None, teams_fixture=None, allow_assign=False, index_path=INDEX, runs_fixture=None,
                 board=True):
        self.runner = runner
        self.board = board  # False＝模擬 8791 還沒接上 board_api：看板動詞一律 BAD_VERB
        self.runs_fixture = Path(runs_fixture) if runs_fixture else None  # 資料夾或 None；每次請求重讀
        self.token = token or "dev-" + secrets.token_hex(12)
        self.teams_fixture = teams_fixture  # 檔案路徑字串或 None；每次請求重讀，方便邊改邊看
        self.allow_assign = allow_assign
        self.index_path = Path(index_path)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def err(status, code, message):
    return status, json_bytes({"ok": False, "code": code, "message": message})


def merge_teams(ctx, out):
    """bots 回覆併入 teams 欄位（只在設了 fixture 且回覆是成功的 JSON 物件時）。"""
    if not ctx.teams_fixture:
        return out
    try:
        body = json.loads(out.decode("utf-8"))
        if isinstance(body, dict) and body.get("ok") is True:
            body["teams"] = load_teams_fixture(ctx.teams_fixture)
            return json_bytes(body)
    except (ValueError, OSError):
        pass
    return out


def read_fixture_json(path):
    return json.loads(Path(path).read_bytes().decode("utf-8-sig"))


def fixture_call(ctx, verb, body):
    """runs fixture 模式：runs、run 讀資料夾；run-start、run-control 回假成功並記錄參數。回 (狀態碼, 位元組)。"""
    folder = ctx.runs_fixture
    try:
        args = json.loads(body.decode("utf-8-sig"))
    except ValueError:
        args = {}
    if verb == "runs":
        try:
            data = read_fixture_json(folder / "runs.json")
        except (OSError, ValueError):
            return err(404, "NOT_FOUND", "fixture 資料夾裡沒有可讀的 runs.json")
        runs = data.get("runs") if isinstance(data, dict) else data
        if not isinstance(runs, list):
            return err(502, "BRIDGE_BAD_OUTPUT", "runs.json 必須是陣列或 {runs: [...]}")
        return 200, json_bytes({"ok": True, "runs": runs})
    if verb == "run":
        run_id = args.get("run_id")
        if not isinstance(run_id, str) or not FIXTURE_ID_RE.match(run_id):
            return err(400, "BAD_ID", "run_id 格式不合")
        name = run_id if run_id.startswith("run_") else "run_" + run_id
        try:
            data = read_fixture_json(folder / (name + ".json"))
        except (OSError, ValueError):
            return err(404, "NOT_FOUND", "fixture 裡沒有這個 run：" + run_id)
        view = data.get("run") if isinstance(data, dict) and isinstance(data.get("run"), dict) else data
        return 200, json_bytes({"ok": True, "run": view})
    if verb == "run-start" and args.get("confirm") != "RUN":
        return err(409, "CONFIRM_REQUIRED", "run-start 必須帶 confirm=RUN，未建立任何 run")
    with FIXTURE_LOCK:
        calls = folder / "calls.jsonl"
        count = len(calls.read_bytes().splitlines()) if calls.exists() else 0
        line = json.dumps({"verb": verb, "body": args, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}, ensure_ascii=False)
        with open(calls, "ab") as fh:
            fh.write(line.encode("utf-8") + b"\n")
    if verb == "run-start":
        return 200, json_bytes({"ok": True, "run_id": "run_fixture_%d" % (count + 1), "max_tasks": 15, "audit_id": "fixture"})
    return 200, json_bytes({"ok": True, "run_id": args.get("run_id"), "status": "running", "audit_id": "fixture"})


def thread_fixture(ctx, body):
    """runs fixture 模式下的 thread：讀 thread_<run_id>.json；沒有就 NOT_FOUND（頁面只顯示讀不到，不另外組串）。"""
    try:
        args = json.loads(body.decode("utf-8-sig"))
    except ValueError:
        args = {}
    key = args.get("run_id") or args.get("id")
    if not isinstance(key, str) or not FIXTURE_ID_RE.match(key):
        return err(400, "BAD_ID", "run_id 格式不合")
    try:
        data = read_fixture_json(ctx.runs_fixture / ("thread_%s.json" % key))
    except (OSError, ValueError):
        return err(404, "NOT_FOUND", "fixture 裡沒有這個對話串：" + key)
    return 200, json_bytes(dict(data, ok=True))


def call_verb(ctx, verb, body):
    if ctx.runs_fixture is not None and verb in RUN_FIXTURE_VERBS:
        return fixture_call(ctx, verb, body)
    if ctx.runs_fixture is not None and verb == "thread":
        return thread_fixture(ctx, body)
    if verb in PROTOCOL_VERBS and not ctx.board:
        return err(400, "BAD_VERB", "不支援的動詞：" + verb)
    if verb == "assign" and not ctx.allow_assign:
        return err(409, "REJECTED_BEFORE_SUBMIT",
                   "dev_server 預設不向 8791 派單（BOTFORGE_DEV_ALLOW_ASSIGN 未設為 1）；沒有建立任何工單")
    code, out = ctx.runner(verb, body)
    if code is None:
        kind = "讀取逾時" if verb in READ_VERBS or verb in BOARD_READ_VERBS or verb in CHIEF_READ_VERBS or verb in SETTINGS_READ_VERBS else "逾時；可能已提交，請核對，不要重送"
        return err(504, "TIMEOUT", kind)
    try:
        parsed = json.loads(out.decode("utf-8-sig"))
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return err(502, "BRIDGE_BAD_OUTPUT", "forge.py 沒有回傳單一 JSON（結束碼 %s）" % code)
    if code == 0 and parsed.get("ok") is True:
        return 200, (merge_teams(ctx, out) if verb == "bots" else out)
    if code == 2 and parsed.get("ok") is False:
        return status_for(parsed), out
    return err(502, "BRIDGE_BAD_OUTPUT", "結束碼 %s 與 ok 欄位不一致" % code)


def handle(ctx, method, path, headers, body):
    """純函式式的請求處理：回 (狀態碼, 內容型別, 位元組)。headers 的鍵一律小寫。"""
    route = path.split("?", 1)[0]
    if method == "GET" and route in ("/bots", "/bots/"):
        try:
            return 200, "text/html; charset=utf-8", ctx.index_path.read_bytes()
        except OSError:
            status, out = err(500, "NO_INDEX", "找不到 web/index.html")
            return status, "application/json; charset=utf-8", out
    if method == "GET" and route == "/agent/api/session":
        return 200, "application/json; charset=utf-8", json_bytes({"token": ctx.token})
    prefix = "/bots/api/"
    if method == "POST" and route.startswith(prefix):
        verb = route[len(prefix):]
        if headers.get(TOKEN_HEADER.lower()) != ctx.token:
            return 403, "application/json; charset=utf-8", json_bytes({"error": TOKEN_ERROR})
        ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            status, out = err(415, "BAD_CONTENT_TYPE", "Content-Type 必須是 application/json")
            return status, "application/json; charset=utf-8", out
        if (verb not in VERBS and verb not in PROTOCOL_VERBS and verb not in CHIEF_VERBS and verb not in SETTINGS_VERBS
                and (verb not in BOARD_VERBS or not ctx.board)):
            status, out = err(400, "BAD_VERB", "不支援的動詞：" + verb[:40])
            return status, "application/json; charset=utf-8", out
        try:
            parsed = json.loads(body.decode("utf-8-sig"))
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            status, out = err(400, "BAD_ARG", "請求本體必須是 JSON 物件")
            return status, "application/json; charset=utf-8", out
        status, out = call_verb(ctx, verb, body)
        return status, "application/json; charset=utf-8", out
    status, out = err(404, "NOT_FOUND", "沒有這個路徑")
    return status, "application/json; charset=utf-8", out


def make_handler(ctx):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "BotForgeDev/1"

        def log_message(self, fmt, *args):  # 不把請求內容印到終端機
            return

        def reply(self, status, ctype, payload):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True

        def run(self, method):
            headers = {k.lower(): v for k, v in self.headers.items()}
            body = b""
            if method == "POST":
                try:
                    length = int(headers.get("content-length", "0"))
                except ValueError:
                    length = -1
                if length > BODY_MAX:
                    left = min(length, 4 * BODY_MAX)  # read and drop the body so the client sees the 413, not a reset
                    while left > 0:
                        chunk = self.rfile.read(min(65536, left))
                        if not chunk:
                            break
                        left -= len(chunk)
                    status, out = err(413, "TOO_LARGE", "請求本體超過 %d 位元組" % BODY_MAX)
                    return self.reply(status, "application/json; charset=utf-8", out)
                if length < 0:
                    status, out = err(400, "BAD_ARG", "請求本體長度不合")
                    return self.reply(status, "application/json; charset=utf-8", out)
                body = self.rfile.read(length)
            self.reply(*handle(ctx, method, self.path, headers, body))

        def do_GET(self):
            self.run("GET")

        def do_POST(self):
            self.run("POST")
    return Handler


def make_server(ctx, port):
    return ThreadingHTTPServer((HOST, port), make_handler(ctx))


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    ap = argparse.ArgumentParser(description="BotForge 網頁入口開發伺服器（只綁 127.0.0.1）")
    ap.add_argument("--port", type=int, required=True)
    args = ap.parse_args(argv)
    try:
        root = check_root(environ.get("BOTFORGE_DEV_ROOT"))
        fixture = environ.get("BOTFORGE_DEV_TEAMS_FIXTURE") or None
        if fixture:
            load_teams_fixture(fixture)  # 啟動時先驗一次，壞檔直接拒絕
        runs_fixture = environ.get("BOTFORGE_DEV_RUNS_FIXTURE") or None
        if runs_fixture and not Path(runs_fixture).is_dir():
            raise DevConfigError("BOTFORGE_DEV_RUNS_FIXTURE 必須是存在的資料夾：" + str(runs_fixture))
    except (DevConfigError, OSError, ValueError) as exc:
        sys.stderr.write("dev_server 拒絕啟動：%s\n" % exc)
        return 2
    sys.path.insert(0, str(PROJECT))
    import toolpath
    python = toolpath.resolve("python")
    ctx = Context(make_subprocess_runner(root, python), teams_fixture=fixture,
                  allow_assign=environ.get("BOTFORGE_DEV_ALLOW_ASSIGN") == "1", runs_fixture=runs_fixture,
                  board=environ.get("BOTFORGE_DEV_NO_BOARD") != "1")
    server = make_server(ctx, args.port)
    sys.stdout.write("dev_server http://%s:%d/bots  資料樹=%s  teams_fixture=%s  runs_fixture=%s  assign=%s\n" % (
        HOST, server.server_address[1], root, bool(fixture), bool(runs_fixture), "放行" if ctx.allow_assign else "擋下"))
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
