# -*- coding: utf-8 -*-
r"""web/board_api.py - MyBots 三分頁看板的資料層（WO3，2026-10-19 Operator令「派工執行」）。

8791 的 /bots/api/<動詞> 對這幾個動詞改呼叫本檔（其餘動詞照舊走 forge.py json）：
    python web/board_api.py <動詞> --stdin          參數全走標準輸入的一份 UTF-8 JSON 物件
    python web/board_api.py --root <資料樹> <動詞> --stdin   開發與測試用：bots、tasks、runs、jobs、talk 全導到資料樹

輸出約定同 forge.py json：標準輸出只有一份 JSON（UTF-8 無 BOM、中文不跳脫）；成功 {"ok":true,...} 結束碼 0，
失敗 {"ok":false,"code","message"} 結束碼 2。

動詞
  thread       讀取 {run_id} 或 {id: task_id}：任務的對話串（主CEO 想法→對各隊指令→PM 拆分→隊員收到的指令→
               ask／reply→交回成果→品管互驗），加成果區（成品資料夾、結果檔、產物雜湊、品管判定與收據）。
               有 runs/<run>/timeline.jsonl（工單 1 的訊息流）就以它為準，沒有就由 run.json、tasks、Jobs 檔推導。
  monitor      讀取 {}：進度監控（各 run 樹的工單用量、各隊步驟計數、每步執行／品管模型、正在跑的工單與卡住警示）。
  agents       讀取 {}：agent 格的狀態（四態＋注意力分類）。來源＝工單 2 的 Records\Reports\BotForge\monitor\status.json
               （schema mybots.status/1 的 jobs[]＋sessions[]）；沒有這個檔才用 web/fixtures 假資料並標 fake。
  quota        讀取 {}：各引擎額度。來源＝同夾 quota.json（schema mybots.quota/1，engines 物件）；同上可退回假資料。
               兩者真檔讀不到或寫到一半回 STATUS_UNREADABLE（頁面保留上一次資料再重試），不當成零筆。
  peek         讀取 {path}：預覽成品資料夾或檔案（只限成品、報告、Jobs、tasks、runs 底下，不跟連結）。
  frames       讀取 {}：Claude 框清冊（FrameBridge frames.json；沒封存、72 小時內、不含 8791 工單框），附最後一則收到的交代。
  frame-dispatch 讀取 {id?, run_id?, limit?}：框間派工帳（frame_dispatch.jsonl），依框或任務篩。
  settings     讀取 {}：⚙ 設定頁九分類的現值（主 CEO 型號選項、providers.toml 型號、.agents\skills 對 manifest 逐檔校驗、
               成品預設根與最近資料夾、工單上限、ssh 別名）。全部唯讀，寫入留階段 2（2026-10-20 介面改版階段 1）。
  agent-launch 寫入 {engine, bot, cwd?, model?, start?}：開一格 agent，交給工單 1 的 agents.launch（登記
               agents\<id>.json；start 才起程序；--root 開發樹一律只登記）。沒有 agents.py 時回 LAUNCHER_PENDING，
               假資料模式（BOTFORGE_AGENTS_FAKE_WRITABLE=1）只在假狀態檔加一格。

本檔除 agent-launch 的假資料模式外不寫任何檔、不連網、不讀 8791 令牌；不設任何信任名單（Operator 10-18 令全部放行，
peek 的範圍限制只是讓預覽落在成品夾，不是權限）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

WEB = Path(__file__).resolve().parent
PROJECT = WEB.parent
FIXTURES = WEB / "fixtures"
sys.dont_write_bytecode = True  # 讀取動詞連 __pycache__ 都不寫
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

import forge_json  # noqa: E402  (只用它的唯讀判讀、輸出與錯誤型別)
import fusion_client  # noqa: E402
import statestore  # noqa: E402
import teamrun  # noqa: E402
from roundtable import TOP_MODELS, FABLE_MODEL  # noqa: E402

Reject = forge_json.Reject

READ_VERBS = ("thread", "monitor", "agents", "quota", "peek", "settings", "frames", "frame-dispatch")
WRITE_VERBS = ("agent-launch",)
VERBS = READ_VERBS + WRITE_VERBS
FIELDS = {  # verb -> (required, optional)
    "settings": ((), ("retry_request",)),  # 2-F：帶 retry_request＝順便查那一筆設定寫入的帳（request-show）
    "frames": ((), ()),
    "frame-dispatch": ((), ("id", "run_id", "limit")),
    "thread": ((), ("run_id", "id", "view")),
    "monitor": ((), ("limit",)),
    "agents": ((), ("run_id",)),
    "quota": ((), ()),
    "peek": (("path",), ()),
    "agent-launch": (("engine", "bot", "prompt"), ("cwd", "model", "start", "run_id", "step_id")),
}
FIELD_TYPES = dict(limit=int, run_id=str, id=str, path=str, engine=str, bot=str, cwd=str, model=str, start=bool, prompt=str,
                   view=str, step_id=str, retry_request=str)
THREAD_VIEWS = ("boss", "eng", "all")  # 階段 2-C：boss＝主頁（只留Operator事件）、eng＝工程區全貌、all＝舊行為（預設）

QUOTA_ENV, AGENTS_ENV, FAKE_WRITABLE_ENV = "BOTFORGE_QUOTA_FILE", "BOTFORGE_AGENTS_FILE", "BOTFORGE_AGENTS_FAKE_WRITABLE"
QUOTA_FAKE, AGENTS_FAKE = FIXTURES / "quota_fake.json", FIXTURES / "agents_fake.json"
STALL_MIN = 15
LIVE_SEC = 300
STALE_SEC = 600  # 狀態檔／額度檔超過 10 分鐘沒更新就標「過期」
TEXT_CLIP = 60000
PEEK_TEXT_MAX = 400000
PEEK_TAIL = 150 * 1024  # 要小於輸出層 forge_json.TEXT_MAX（每字串 200000 字），免得被截兩次
PEEK_LIST_MAX = 300
TEXT_SUFFIX = {".md", ".txt", ".json", ".jsonl", ".html", ".htm", ".csv", ".log", ".yaml", ".yml", ".toml", ".srt",
               ".py", ".ps1", ".js", ".ts", ".css", ".xml", ".ini"}

AGENT_STATES = ("working", "blocked", "waiting", "done")
ATTENTION = ("guidance", "input", "approval", "failure", "interruption", "stale")
LAUNCH_ENGINES = {  # engine -> toolpaths.json 名稱（pcs_local 走 OpenAI 相容端點，沒有執行檔）
    "claude": "claude", "codex": "codex", "agy": "antigravity-cli", "pcs_local": None,
}
ENGINE_LABEL = {"claude": "Claude Code", "codex": "Codex", "agy": "Gemini（agy）", "pcs_local": "本地模型",
                "minimax": "MiniMax"}
# Orca 九種訊息型別，加本地補充：request（Operator需求）、plan（排單想法）、qc（品管互驗）、reply（回答 ask）、pair（互驗串）
EVENT_TYPES = ("status", "dispatch", "worker_done", "merge_ready", "escalation", "handoff", "decision_gate",
               "question", "heartbeat", "request", "plan", "qc", "reply", "pair")
CONTROL_ACTIONS = ("pause", "resume", "skip", "retry", "add", "cancel")
PENDING_ACTIONS = ("accept", "reply", "gate-resolve")  # 人工判通過、回答 ask、放行閘：等工單 1 的動詞

MODEL_NAMES = {
    "claude-opus-5-5": "Claude Opus 5.5", "opus": "Claude Opus", "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "sonnet": "Claude Sonnet", "claude-haiku-5-5": "Claude Haiku 5.5", "haiku": "Claude Haiku",
    "gpt-6.1-sol": "GPT-6.1 Sol", "gpt-6-astra": "GPT-6 Astra", "MiniMax-M3": "MiniMax-M3",
}
QC_NAMES = {"deepseek": "DeepSeek", "codex": "GPT（Codex）", "claude": "Claude", "minimax": "MiniMax-M3",
            "agy": "Gemini（agy）"}
STEP_KIND = {"plan": "排單", "integrate": "整合", "item": "執行", "team": "交給團隊", "gate": "決策閘"}
STEP_STATE = {"qc_pass": "pass", "skipped": "pass", "dispatched": "running", "failed": "failed", "pending": "pending",
              "waiting": "pending", "approved": "pass", "rejected": "failed"}
WIN_PATH = re.compile(r"[A-Za-z]:\\[^\s｜|`'\"<>*?（）()\[\]【】「」，。、；]+")


# ------------------------------------------------------------------ small helpers
def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        return default


def read_text(path, limit=None):
    try:
        raw = statestore.no_links(Path(path)).read_bytes()
    except (OSError, statestore.StateError):
        return None
    text = raw.decode("utf-8-sig", errors="replace")
    return text if limit is None or len(text) <= limit else text[:limit] + "\n…（以下截斷，全文 %d 字）" % len(text)


def parse_time(value):
    """ISO 字串（含 Z 或時區）→ 有時區的 datetime；不合就 None。沒時區的當本機時間。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        t = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


def iso(t):
    return t.astimezone().isoformat(timespec="seconds") if t else None


def mtime(path):
    try:
        return datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc)
    except OSError:
        return None


def minutes_since(t):
    return None if t is None else round((datetime.now(timezone.utc) - t).total_seconds() / 60, 1)


def bot_name(f, bid, cache={}):
    if not bid:
        return ""
    key = (str(f.BOTS), bid)
    if key not in cache:
        prof = load_json(f.BOTS / bid / "profile.json", {}) or {}
        cache[key] = prof.get("name") if isinstance(prof, dict) and prof.get("name") else bid
    return cache[key]


def bot_profile(f, bid):
    prof = load_json(f.BOTS / bid / "profile.json", None)
    return prof if isinstance(prof, dict) else None


def teams_map(f):
    cfg = load_json(f.BOTS.parent / "teams.json", {}) or {}
    out = {}
    for t in cfg.get("teams", []) if isinstance(cfg, dict) else []:
        if isinstance(t, dict) and t.get("id"):
            out[t["id"]] = dict(name=t.get("name") or t["id"], pm=t.get("pm"))
    return out, (cfg.get("chief") if isinstance(cfg, dict) else None) or "chief"


def target_label(f, teams, value):
    if not isinstance(value, str):
        return ""
    if value.startswith("team:"):
        tid = value[5:]
        return "隊：" + (teams.get(tid, {}).get("name") or tid)
    if value.startswith("bot:"):
        return bot_name(f, value[4:])
    return value


def jobs_dir():
    return Path(fusion_client.JOBS)


def job_files(job):
    j = jobs_dir()
    return dict(job=j / (job + ".job.json"), progress=j / (job + ".progress.json"), result=j / (job + ".result.md"),
                log=j / (job + ".output.log"), steps=j / (job + ".steps.jsonl"))


def model_label(engine, model):
    if model in MODEL_NAMES:
        return MODEL_NAMES[model]
    if engine == "agy":
        return "Gemini " + (model or "").replace("gemini-", "")
    if not model:
        return {"claude": "Claude", "codex": "GPT（Codex）"}.get(engine, engine or "未知")
    return model


def step_models(f, step):
    """(執行模型, 是否為預計值, 品管模型)。有工單看工單檔，沒有看 bot profile。"""
    job = step.get("job_id")
    if job:
        files = job_files(job)
        jj = load_json(files["job"], {}) or {}
        pp = load_json(files["progress"], {}) or {}
        exe = model_label(jj.get("executor") or pp.get("executor"), jj.get("model"))
        qc_raw = pp.get("qc_reviewer") or pp.get("qc_model") or ""
        return exe, False, QC_NAMES.get(qc_raw, qc_raw)
    prof = bot_profile(f, step.get("bot") or "") if step.get("bot") else None
    if not prof:
        return "", True, ""
    return model_label(prof.get("engine"), prof.get("model")), True, ""


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return bool(ok) and code.value == 259  # STILL_ACTIVE


def age_sec(path):
    try:
        return int(time.time() - Path(path).stat().st_mtime)
    except OSError:
        return None


# ------------------------------------------------------------------ result text
def section(text, names):
    """取 markdown 某個 ## 標題底下的內容（第一個符合的）。"""
    if not text:
        return ""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^#{2,3}\s*(.+?)\s*$", line)
        if m and any(n in m.group(1) for n in names):
            out = []
            for nxt in lines[i + 1:]:
                if re.match(r"^#{1,3}\s", nxt):
                    break
                out.append(nxt)
            return "\n".join(out).strip()
    return ""


def summary_of(text, limit=900):
    """交回成果摘要：worker_done 的三句摘要（工單 1 定）→「結論」段→開頭幾行。"""
    if not text:
        return ""
    s = section(text, ("三句摘要", "摘要", "結論", "Summary", "結果"))
    if not s:
        body = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        s = "\n".join(body[:8])
    return s if len(s) <= limit else s[:limit] + "…"


def plan_thinking(text):
    """排單結果在 ```json 區塊前的文字＝主CEO／PM 的想法。"""
    if not text:
        return ""
    head = re.split(r"^```json", text, maxsplit=1, flags=re.M)[0]
    return head.strip()[:TEXT_CLIP]


def paths_in(text):
    return [m.group(0).rstrip(".，。、") for m in WIN_PATH.finditer(text or "")]


# ------------------------------------------------------------------ outputs (成果區)
def output_roots(f):
    """成品可能落的根：deliverables（10-17 定）、Records\\Reports\\BotForge（舊成品，10-17 前）。"""
    roots = [("deliverables", f.BOTS.parent / "deliverables")]
    live = Path(getattr(f, "LIVE_ROOT", f.BOTS.parent / "reports"))
    roots.append(("reports", live))
    return roots


def deliver_dir_of(f, path):
    """路徑屬於哪個成品資料夾（deliverables\\<名> 或 Reports\\BotForge\\<名>）；10-17 搬家的舊路徑改指新位置。"""
    p = Path(path)
    roots = output_roots(f)
    for kind, root in roots:
        try:
            rel = p.relative_to(root)
        except ValueError:
            continue
        if not rel.parts:
            return None
        top = root / rel.parts[0]
        if kind == "reports" and not top.exists():
            moved = roots[0][1] / rel.parts[0]
            if moved.exists():
                return moved
        return top
    return None


def list_dir(path, limit=80):
    out = []
    try:
        base = statestore.no_links(Path(path))
        if not base.is_dir():
            return None
        files = []
        for p in base.rglob("*"):
            if p.is_symlink():
                continue
            if p.is_file():
                files.append(p)
            if len(files) >= 2000:
                break
        files.sort(key=lambda x: str(x.relative_to(base)).lower())
        for p in files[:limit]:
            st = p.stat()
            out.append(dict(name=str(p.relative_to(base)), path=str(p), bytes=st.st_size,
                            at=iso(datetime.fromtimestamp(st.st_mtime, timezone.utc))))
        return dict(path=str(base), files=out, total=len(files), exists=True)
    except (OSError, statestore.StateError):
        return None


class Collector:
    """走過整棵 run 樹時收集事件與成果。"""

    def __init__(self, f):
        self.f = f
        self.events = []
        self.results = []
        self.artifacts = []
        self.qc = []
        self.texts = []  # 掃成品路徑用
        self.ids = set()  # run／task／job 編號，用來找相關互驗串
        self.teams, self.chief = teams_map(f)
        self.order = 0

    def add(self, typ, at, who, to, title, text="", **extra):
        self.order += 1
        ev = dict(seq=self.order, type=typ, at=iso(at) if isinstance(at, datetime) else at, sort=at, **{"from": who},
                  to=to, title=title, text=text or "")
        ev.update({k: v for k, v in extra.items() if v is not None})
        self.events.append(ev)
        return ev


def qc_rounds(job):
    """品管各輪報告：job.qc.r<N>.md，回 [(輪次, 路徑, 總判, 品管模型)]。"""
    out = []
    for p in sorted(jobs_dir().glob(job + ".qc.r*.md")):
        m = re.search(r"\.qc\.r(\d+)\.md$", p.name)
        if not m:
            continue
        head = read_text(p, 4000) or ""
        verdict = re.search(r"總判[：:]\s*([A-Za-z_]+|[^\s\n]+)", head)
        reviewer = re.search(r"品管[：:]\s*([A-Za-z0-9_.-]+)", head)
        out.append((int(m.group(1)), p, verdict.group(1) if verdict else None, reviewer.group(1) if reviewer else None))
    return sorted(out)


def task_events(c, step, run, who_from, label):
    """一張工單：收到的指令 → 交回成果 → 品管互驗各輪 → 人工判通過。step 可以是 run 步驟或單一任務的假步驟。"""
    f = c.f
    tid, job = step.get("task_id"), step.get("job_id")
    bot = step.get("bot")
    bname = bot_name(f, bot)
    if tid:
        c.ids.add(tid)
    if job:
        c.ids.add(job)
    row, detail = None, None
    if tid:
        try:
            row, detail, _ = forge_json.judge(f, tid)
        except Exception:  # 單張壞檔不拖垮整串
            row, detail = None, None
    progress = load_json(job_files(job)["progress"], {}) if job else {}
    progress = progress if isinstance(progress, dict) else {}
    sent_at = parse_time(step.get("dispatched_at")) or parse_time(progress.get("created_at"))
    if sent_at is None and tid:
        sent_at = mtime(f.TASKS / tid / "task.md")
    instr = read_text(f.TASKS / tid / "task.md", TEXT_CLIP) if tid else None
    run_id = run.get("run_id") if run else None
    exe, _, qcm = step_models(f, step)
    if instr is not None:
        c.add("dispatch", sent_at, who_from, bname, "%s 收到的指令（%s）" % (bname, label), instr,
              run_id=run_id, step=step.get("id"), task_id=tid, job_id=job, model=exe or None, collapsed=True)
    if step.get("ignore_result"):
        return  # retain dispatch evidence, never project post-cancel results as accepted work
    result_text = (detail or {}).get("result_text")
    state = (row or {}).get("state") or step.get("state")
    if result_text:
        c.texts.append(result_text)
        done_at = parse_time(progress.get("finished_at")) or mtime(job_files(job)["result"] if job else "")
        outcome = "succeeded" if state in ("qc_pass", "executed") or step.get("status") == "qc_pass" else (
            "failed" if state == "failed" or step.get("status") == "failed" else "running")
        if step.get("type") == "plan":
            thinking = plan_thinking(result_text)
            c.add("plan", done_at, bname, None, "%s的想法與分工" % bname, thinking, run_id=run_id, step=step.get("id"),
                  task_id=tid, job_id=job, result_path=(detail or {}).get("result_path"))
        else:
            c.add("worker_done", done_at, bname, who_from, "%s 交回成果" % bname, summary_of(result_text),
                  run_id=run_id, step=step.get("id"), task_id=tid, job_id=job, outcome=outcome,
                  result_path=(detail or {}).get("result_path"),
                  artifacts=[a.get("path") for a in (detail or {}).get("artifacts", [])])
    if detail is not None:
        rp = detail.get("result_path")
        c.results.append(dict(run_id=run_id, step=step.get("id"), who=bname, task_id=tid, job_id=job, result_path=rp,
                              exists=bool(rp) and Path(rp).is_file(), state=state, model=exe))
        for a in detail.get("artifacts", []):
            c.artifacts.append(dict(a, step=step.get("id"), who=bname, run_id=run_id))
    if job:
        rounds = qc_rounds(job)
        for n, path, verdict, reviewer in rounds:
            name = QC_NAMES.get(reviewer or "", reviewer or "品管")
            c.add("qc", mtime(path), name, bname, "品管第 %d 輪（%s）：%s" % (n, name, verdict or "未判"),
                  qc_gist(path), run_id=run_id, step=step.get("id"), job_id=job, verdict=verdict, path=str(path))
        c.qc.append(dict(run_id=run_id, step=step.get("id"), who=bname, job_id=job, status=progress.get("qc_status"),
                         verdict=progress.get("qc_verdict"),
                         reviewer=QC_NAMES.get(progress.get("qc_reviewer") or (rounds[-1][3] if rounds else "") or "",
                                               progress.get("qc_reviewer") or (rounds[-1][3] if rounds else None)),
                         rounds=len(rounds), receipt_path=progress.get("qc_receipt_path"),
                         report_path=progress.get("qc_last_path"),
                         receipt_verified=bool((row or {}).get("qc_receipt_verified")),
                         human=(step.get("qc_status") or "人工判通過") if step.get("human_accepted") or
                         step.get("manual_pass") else None,
                         manual_pass=step.get("manual_pass") if isinstance(step.get("manual_pass"), dict) else None,
                         step_status=step.get("status"), run_status=(run or {}).get("status"),
                         # 人工判通過（工單 1 run-control approve）：只准失敗的隊員／排單／整合步驟，run 沒完成才給按鈕
                         can_approve=bool(run) and (run or {}).get("status") not in teamrun.TERMINAL_STATUS and
                         step.get("status") == "failed" and step.get("type") in ("item", "plan", "integrate")
                         and not step.get("manual_pass") and approve_result_readable(f, step),
                         approve_blocker=None if not (step.get("status") == "failed" and run) or
                         approve_result_readable(f, step) else "沒有讀得到的結果檔，不能人工判通過（要重派）"))
    for h in step.get("history") or []:
        if isinstance(h, dict) and h.get("human_accept"):
            c.add("decision_gate", parse_time(step.get("updated_at")) or (mtime(job_files(job)["progress"]) if job else None),
                  "Operator", bname, "Operator人工判通過", h["human_accept"], run_id=run_id, step=step.get("id"), job_id=job,
                  resolved=True, human=True)
    if step.get("error"):
        c.add("escalation", None, "MyBots 引擎", None, "%s 出錯" % (bname or step.get("id")), str(step["error"]),
              run_id=run_id, step=step.get("id"))


def qc_gist(path):
    """品管報告的重點：總判、判定來源、問題清單開頭；全文由 peek 讀 path。"""
    text = read_text(path, 30000) or ""
    keep = [ln for ln in text.splitlines() if re.match(r"^- (總判|判定來源|品管|執行者)[：:]", ln)]
    for name in ("問題", "退回", "缺失", "不符", "理由", "結論", "判定"):
        sec = section(text, (name,))
        if sec:
            keep.append(sec[:700] + ("…" if len(sec) > 700 else ""))
            break
    return "\n".join(keep)


def item_brief_text(item):
    parts = []
    for key, name in (("brief", ""), ("task", "任務："), ("deliverable", "交付物："), ("acceptance", "驗收標準：")):
        if item.get(key):
            parts.append(name + str(item[key]))
    return "\n".join(parts)


def upd_or(run):
    return parse_time(run.get("updated_at")) or parse_time(run.get("created_at"))


def run_events(c, run, depth=0, boss_from="Operator"):
    import teamrun
    f = c.f
    c.ids.add(run["run_id"])
    created = parse_time(run.get("created_at"))
    is_chief = run.get("kind") == "chief"
    leader_bot = None
    plan_step = next((s for s in reversed(run.get("steps") or []) if s.get("type") == "plan"), None)
    if plan_step:
        leader_bot = plan_step.get("bot")
    leader = bot_name(f, leader_bot) if leader_bot else ("主CEO" if is_chief else "PM")
    if depth == 0:
        c.add("request", created, boss_from, leader, "Operator的需求", run.get("request") or "", run_id=run["run_id"])
    if run.get("integrate_note"):
        c.texts.append(run["integrate_note"])
    steps = run.get("steps") or []
    items = {i.get("id"): i for i in run.get("items") or [] if isinstance(i, dict)}
    for s in steps:
        if s.get("type") == "plan":
            task_events(c, s, run, "MyBots 引擎", "排單")
            done = [e for e in c.events if e["type"] == "plan" and e.get("step") == s.get("id")
                    and e.get("run_id") == run["run_id"]]
            if done:
                at = done[-1]["sort"]
                for item in run.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    to = target_label(f, c.teams, item.get("to")) if item.get("to") else bot_name(f, item.get("bot"))
                    deps = item.get("depends_on") or []
                    c.add("dispatch", at, leader, to, "%s → %s：%s" % (leader, to, item.get("id")),
                          item_brief_text(item), run_id=run["run_id"], step=item.get("id"),
                          depends_on=deps or None, brief=True)
                if run.get("integrate_note"):
                    c.add("plan", at, leader, None, "%s的整合方式" % leader, run["integrate_note"], run_id=run["run_id"],
                          step="integrate")
        elif s.get("type") == "gate":  # 工單 1 的決策閘：等Operator gate-resolve
            res = s.get("resolution") if isinstance(s.get("resolution"), dict) else {}
            c.add("decision_gate", parse_time(res.get("at")) or upd_or(run), bot_name(f, s.get("created_by")) or leader,
                  "Operator", "決策閘 %s：%s" % (s.get("id"), s.get("question") or ""),
                  ("決定：%s %s" % ({"approve": "放行", "reject": "駁回"}.get(res.get("decision"), res.get("decision")),
                                  res.get("answer") or "")) if res else "",
                  run_id=run["run_id"], step=s.get("id"), gate_id=s.get("id"), options=s.get("options") or None,
                  before=s.get("before") or None, resolved=run.get("status") in teamrun.TERMINAL_STATUS or s.get("status") not in ("waiting", "pending"))
        elif s.get("type") == "team":
            child = None
            if s.get("child_run"):
                try:
                    import teamrun
                    child = teamrun.load_run(f, s["child_run"])
                except Exception:
                    child = None
            team = c.teams.get(s.get("team"), {}).get("name") or s.get("team") or "隊"
            c.add("handoff", parse_time(s.get("dispatched_at")), leader, "隊：" + team,
                  "交給%s（子任務 %s）" % (team, s.get("child_run") or "未建立"), item_brief_text(items.get(s.get("id"), {})),
                  run_id=run["run_id"], step=s.get("id"), child_run=s.get("child_run"))
            if child and depth < 4:
                run_events(c, child, depth + 1)
        else:
            label = "整合" if s.get("type") == "integrate" else "分工項 " + str(s.get("id"))
            if s.get("status") == "skipped":
                c.add("status", None, "Operator", bot_name(f, s.get("bot")), "略過 %s" % s.get("id"), "", run_id=run["run_id"],
                      step=s.get("id"))
            task_events(c, s, run, leader, label)
    upd = parse_time(run.get("updated_at"))
    if run.get("status") == "paused" and run.get("pause_reason"):
        c.add("escalation", upd, "MyBots 引擎", "Operator", "暫停：" + str(run["pause_reason"]), "", run_id=run["run_id"],
              needs="Operator")
    if run.get("status") == "done":
        final = run.get("final_result")
        if final:
            c.texts.append(final)
        c.add("merge_ready", upd, leader, boss_from if depth == 0 else None,
              "完成" + ("，最終交付：" + final if final else ""), "", run_id=run["run_id"], result_path=final)
    if run.get("status") == "cancelled":
        from run_text import TEXT
        c.add("status", parse_time(run.get("cancelled_at")), "Operator", None, TEXT["cancelled"],
              run.get("cancel_reason") or "", run_id=run["run_id"], kind="run_cancelled")


PROMOTED = ("step", "task_id", "job_id", "outcome", "result_path", "artifacts", "question_id", "gate_id", "resolved",
            "options", "model", "verdict", "path", "child_run", "round")


# 工單 1 事件流的型別 → 頁面型別（原型別留在 kind）。見 bots/_schema.md「timeline.jsonl」、protocol.append_event。
TIMELINE_TYPE = {"run_start": "request", "plan": "plan", "instruction": "dispatch", "instruct": "dispatch",
                 "child_run": "handoff", "step_completed": "status", "run_control": "status", "run_cancelled": "status",
                 "step_failed": "escalation", "dispatch_failed": "escalation", "plan_invalid": "escalation",
                 "run_paused": "escalation", "run_done": "merge_ready", "gate_created": "decision_gate",
                 "gate_resolved": "decision_gate", "worker_done": "worker_done", "question": "question",
                 "reply": "reply"}


def actor_label(f, a):
    """事件流的 actor（{kind, id}）或字串 → 畫面上的名字。"""
    if isinstance(a, dict):
        kind, ident = a.get("kind"), a.get("id")
        if kind == "boss":
            return "Operator"
        if kind == "system":
            return "MyBots 引擎" + ("（%s）" % ident if ident else "")
        if ident:
            return bot_name(f, str(ident))  # 沒有這個 bot 就照原字樣
        return str(kind or "")
    return "" if a is None else str(a)


def timeline_events(f, path, run_id=None, task_id=None, view="all"):
    """工單 1 的事件流（runs/<根 run>/timeline.jsonl 或 tasks/<tid>/timeline.jsonl），一行一則；壞行略過。
    舊式欄位（at／from／summary 陣列…）也收，未知欄位放 meta。task_id 有給就只留這張工單的事件。
    view="boss" 只留 protocol.OWNER_EVENTS，並在投影時剝工程欄位（boss_projection）；eng／all 照舊。"""
    import protocol
    out = []
    run_cache = {}
    try:
        lines = statestore.no_links(path).read_bytes().decode("utf-8-sig", errors="replace").splitlines()
    except (OSError, statestore.StateError):
        return None
    for line in lines:
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        if task_id and o.get("task_id") != task_id:
            continue
        raw = dict(o, type=o.get("type") or o.get("kind") or "status")
        if raw.get("run_id"):
            try:
                rid = raw["run_id"]
                if rid not in run_cache:
                    run_cache[rid] = teamrun.load_run(f, rid)
                if teamrun.ignores_result_event(run_cache[rid], raw):
                    continue
            except (Reject, statestore.StateError, OSError):
                pass
        if not protocol.filter_view([raw], view):
            continue
        if view == "boss":
            o = protocol.boss_event(raw)  # 淺拷貝，來源事件不變
        data = o.get("data") if isinstance(o.get("data"), dict) else {}
        raw_type = str(o.get("type") or o.get("kind") or "status")
        at = parse_time(o.get("at") or o.get("ts") or o.get("time"))
        text = o.get("text") or o.get("body") or o.get("message") or ""
        summ = o.get("summary")
        if isinstance(summ, list):
            summ = "\n".join(str(x) for x in summ)
        known = {"type", "kind", "at", "ts", "time", "from", "sender", "to", "recipient", "title", "text", "body",
                 "message", "summary", "run_id", "data", "actor", "v", "seq", "event_id", "root_run_id",
                 "step_id", "attempt_id", "retry_request"} | set(PROMOTED)
        ev = dict(type=TIMELINE_TYPE.get(raw_type, raw_type if raw_type in EVENT_TYPES else "status"), kind=raw_type,
                  at=iso(at), sort=at, title=o.get("title") or "", text=summ or text,
                  to=actor_label(f, o.get("to") or o.get("recipient")) or None, run_id=o.get("run_id") or run_id,
                  meta={k: v for k, v in o.items() if k not in known}, source="timeline")
        ev["from"] = actor_label(f, o.get("actor") or o.get("from") or o.get("sender"))
        if o.get("step_id"):
            ev["step"] = o["step_id"]
        if summ and text and text != summ:
            ev["full"] = text
        for k in PROMOTED:
            if k in o:
                ev[k] = o[k]
            elif k in data:
                ev[k] = data[k]
        if data.get("child_run_id"):
            ev["child_run"] = data["child_run_id"]
        if data.get("gate_id"):
            ev["gate_id"] = data["gate_id"]
        if data.get("decision"):
            ev["decision"] = data["decision"]
        if isinstance(data.get("summary"), dict):  # worker_done 三句摘要
            s = data["summary"]
            ev["summary3"] = dict(changed=s.get("changed"), found=s.get("found"), left=s.get("left"))
        if ev.get("outcome") is None and raw_type in ("step_failed", "dispatch_failed"):
            ev["outcome"] = "failed"
        if view == "boss":
            ev = boss_projection(ev, o)
        out.append(ev)
    # 已回覆的問題、已決定的閘標成 resolved（頁面就不再給按鈕）
    answered = {(e.get("task_id"), e.get("question_id")) for e in out if e["kind"] == "reply"}
    decided = {(e.get("run_id"), e.get("gate_id")) for e in out if e["kind"] == "gate_resolved"}
    cancelled = {e.get("run_id") for e in out if e["kind"] == "run_cancelled"}
    for e in out:
        if e["kind"] == "question":
            e["resolved"] = e.get("run_id") in cancelled or (e.get("task_id"), e.get("question_id")) in answered
        elif e["kind"] == "gate_created":
            e["resolved"] = e.get("run_id") in cancelled or (e.get("run_id"), e.get("gate_id")) in decided
        elif e["kind"] == "gate_resolved":
            e["resolved"] = True
    return out


def root_of(f, run_id, limit=12):
    """沿 parent 往上找根 run（事件流只寫在根 run 的資料夾）。唯讀；壞連結停在最後讀得到的那層。"""
    import teamrun
    seen, cur = set(), run_id
    for _ in range(limit):
        if cur in seen:
            break
        seen.add(cur)
        run = load_json(teamrun.runs_dir(f) / cur / "run.json")
        if not isinstance(run, dict):
            break
        if run.get("root_run_id"):
            return run["root_run_id"]
        parent = (run.get("parent") or {}).get("run_id") if isinstance(run.get("parent"), dict) else None
        if not parent:
            return cur
        cur = parent
    return cur


# 事件流與推導合併：事件流有的就用事件流；品管互驗、人工判通過、舊式結果檔的交回成果事件流沒有，由工單檔補上。
def timeline_keys(e):
    """一則事件流事件「涵蓋」了哪些推導事件（同一件事的穩定複合鍵）。"""
    k, rid = e.get("kind"), e.get("run_id")
    keys = set()
    if k == "run_start":
        keys.add(("request", rid))
    elif k == "plan":
        keys.update({("plan", rid, e.get("step")), ("integrate", rid)})
    elif k in ("instruction", "instruct") and e.get("task_id"):
        keys.add(("dispatch", e["task_id"]))
    elif k == "child_run" and e.get("child_run"):
        keys.add(("handoff", e["child_run"]))
    elif k == "worker_done" and e.get("task_id"):
        keys.add(("worker_done", e["task_id"]))
    elif k == "run_done":
        keys.add(("merge_ready", rid))
    elif k == "run_paused":
        keys.add(("paused", rid))
    elif k in ("gate_created", "gate_resolved") and e.get("gate_id"):
        keys.add(("gate", rid, e["gate_id"]))
    elif k == "step_failed":
        keys.add(("error", rid, e.get("step")))
    if e.get("type") == "qc" and e.get("job_id"):  # 若日後事件流也寫品管：同一張、同一輪才算涵蓋，其他輪照樣從 Jobs 補
        n = qc_round_of(e)
        if n is not None:
            keys.add(("qc", e["job_id"], n))
    return keys


def qc_round_of(e):
    """事件的品管輪次：path 的 .qc.rN.md、或 round／qc_round 欄（直接或在 meta）。查不到回 None（不去重，保留歷史）。"""
    m = re.search(r"\.qc\.r(\d+)\.md$", str(e.get("path") or ""))
    if m:
        return int(m.group(1))
    for src in (e, e.get("meta") or {}):
        for k in ("round", "qc_round"):
            if isinstance(src.get(k), int) and not isinstance(src.get(k), bool):
                return src[k]
    return None


def derived_key(e):
    t, rid = e["type"], e.get("run_id")
    if t == "request":
        return ("request", rid)
    if t == "plan":
        return ("integrate", rid) if e.get("step") == "integrate" else ("plan", rid, e.get("step"))
    if t == "dispatch" and e.get("task_id"):
        return ("dispatch", e["task_id"])
    if t == "handoff":
        return ("handoff", e.get("child_run"))
    if t == "worker_done":
        return ("worker_done", e.get("task_id"))
    if t == "merge_ready":
        return ("merge_ready", rid)
    if t == "escalation" and e.get("needs") == "Operator":
        return ("paused", rid)
    if t == "escalation":
        return ("error", rid, e.get("step"))
    if t == "decision_gate" and e.get("gate_id"):
        return ("gate", rid, e["gate_id"])
    if t == "qc":
        return ("qc", e.get("job_id"), qc_round_of(e))
    return None  # 分工單的交代（brief）、人工判通過、略過：事件流沒有，永遠保留


def merge_events(derived, timeline):
    """事件流有的用事件流；推導事件只在事件流沒涵蓋同一件事時補上（舊 run 中途才開始記事件也不會掉訊息）。"""
    if not timeline:
        return derived, "derived"
    covered = set()
    for e in timeline:
        covered |= timeline_keys(e)
    keep = [e for e in derived if derived_key(e) is None or derived_key(e) not in covered]
    return timeline + keep, "timeline+derived"


def related_pairs(c):
    f = c.f
    out = []
    root = Path(f.TALK_ROOT)
    if not c.ids:
        return out
    try:
        dirs = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return out
    for d in dirs:
        raw = read_text(d / "thread.json", 20000)
        if not raw:
            continue
        if not any(i in raw for i in c.ids):
            continue
        meta = load_json(d / "thread.json", {}) or {}
        turns = len([p for p in d.glob("*.md") if re.match(r"^\d{3,}_", p.name)])
        out.append(dict(name=d.name, topic=meta.get("topic"), status="closed" if (d / "_CLOSED").exists() else
                        meta.get("status"), turns=turns))
    return sorted(out, key=lambda x: x["name"])


def finish_events(events):
    def key(e):
        t = e.get("sort")
        return (0 if t else 1, t.timestamp() if t else 0, e.get("seq", 0))
    # 沒有時間的事件跟在前一則後面（保留原順序）
    last = None
    for e in events:
        if e.get("sort") is None and last is not None:
            e["sort"] = last
        elif e.get("sort") is not None:
            last = e["sort"]
    events.sort(key=key)
    for i, e in enumerate(events, 1):
        e.pop("sort", None)
        e["seq"] = i
    return events


def outputs_of(c, final=None):
    f = c.f
    dirs, seen = [], set()
    for text in c.texts + [r.get("result_path") or "" for r in c.results] + [a.get("path") or "" for a in c.artifacts]:
        for p in paths_in(text):
            d = deliver_dir_of(f, p)
            if d and str(d).lower() not in seen:
                seen.add(str(d).lower())
                listing = list_dir(d)
                dirs.append(listing or dict(path=str(d), files=[], total=0, exists=False))
    return dict(deliver_dirs=dirs, results=c.results, artifacts=c.artifacts, qc=c.qc, final_result=final)


# 階段 2-C Operator層投影（後端 D 框 board_patch.md 原樣）：boss 必留欄位依型別補回，工程欄位剝掉；來源事件不變。
OWNER_FIELDS = {
    "run_start": ("kind", "team", "require", "attach"),
    "plan": ("items", "integrate"),
    "analysis": ("analysis",),
    "analysis_confirmed": ("groups", "removed", "added", "deliver_dir", "answer", "team_models"),
    "roundtable": ("summary", "path", "fusion_record_path", "parse_error"),
    "ceo_chosen": ("chief_engine", "chief_model"),
    "gate_created": ("gate_id", "question", "options", "before", "from_plan"),
    "gate_resolved": ("gate_id", "decision", "question", "answer"),
    "child_run": ("child_run_id", "team", "inputs"),
    "question": ("question_id", "question", "options", "answer"),
    "reply": ("question_id", "question", "options", "answer"),
    "worker_done": ("outcome", "summary", "result_path", "revision"),
    "step_failed": ("reason", "error", "errors", "step"),
    "run_done": ("final_result",),
    "run_paused": ("reason", "kind"),
    "run_cancelled": ("cancelled_at", "cancel_reason"),
}
OWNER_TOP = {"gate_id", "decision", "options", "child_run_id", "question_id", "outcome", "result_path", "step"}
ENGINEERING_FIELDS = {"artifacts", "evidence", "report", "receipts", "pairs", "heartbeat", "attempts",
                      "qc", "qc_receipt", "qc_receipts", "qc_receipt_path", "qc_report", "qc_report_path", "full"}


def strip_engineering(v):
    """遞迴剝工程欄位（原始事件自帶的 meta、data 可能巢狀帶 report 等）；回新物件，不改來源。"""
    if isinstance(v, dict):
        return {k: strip_engineering(x) for k, x in v.items() if k not in ENGINEERING_FIELDS}
    if isinstance(v, list):
        return [strip_engineering(x) for x in v]
    return v


def boss_projection(ev, raw):
    """raw 是原始協定事件；ev 是已投影的頁面事件。回新字典，不改 ev／raw。
    工程欄位逐層剝掉；只有 meta.analysis（分析本體）原樣保留，不刪其中的合法業務欄位。"""
    kind = raw.get("type")
    row = {k: strip_engineering(v) for k, v in ev.items() if k not in ENGINEERING_FIELDS and k != "meta"}
    meta = {k: (v if k == "analysis" else strip_engineering(v)) for k, v in (ev.get("meta") or {}).items()
            if k not in ENGINEERING_FIELDS}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    for key in OWNER_FIELDS.get(kind, ()):
        if kind == "analysis" and key == "analysis":
            value = data.get("analysis", data) if data else raw.get("analysis", meta.get("analysis", {}))
        elif key in data:
            value = data[key]
        elif key in meta:
            value = meta[key]
        elif key == "kind":
            continue  # raw.kind／ev.kind 是原事件型別，不能當成暫停種類
        elif key in raw:
            value = raw[key]
        elif key in row:
            value = row[key]
        else:
            continue
        if not (kind == "analysis" and key == "analysis"):
            value = strip_engineering(value)
        (row if key in OWNER_TOP else meta)[key] = value
    if kind == "step_failed":
        row.setdefault("step", raw.get("step_id") or ev.get("step"))
        meta.setdefault("reason", raw.get("text") or ev.get("text") or "")
    if kind == "run_paused":
        meta.setdefault("reason", raw.get("text") or ev.get("text") or "")
    if kind == "run_done" and "final_result" not in meta and row.get("result_path"):
        meta["final_result"] = row["result_path"]
    if kind == "child_run":
        cid = row.get("child_run_id") or row.get("child_run")
        if cid:
            row.update(child_run_id=cid, child_run=cid)
    if kind == "worker_done" and isinstance(meta.get("summary"), dict):
        row["summary3"] = {k: meta["summary"].get(k) for k in ("changed", "found", "left")}
    if isinstance(row.get("data"), dict):  # 推導事件可能帶 data：只剝工程欄位
        row["data"] = {k: v for k, v in row["data"].items() if k not in ENGINEERING_FIELDS}
    row["meta"] = meta
    return row


def boss_final_clean(row):
    """Operator層出門前最後一道：整則逐層剝工程欄位，只有 meta.analysis（分析本體）原樣留著。"""
    analysis = (row.get("meta") or {}).get("analysis") if isinstance(row.get("meta"), dict) else None
    out = strip_engineering(row)
    if analysis is not None:
        out["meta"]["analysis"] = analysis
    return out


DERIVED_OWNER_KIND = {"request": "run_start", "plan": "plan", "handoff": "child_run", "decision_gate": "gate_created",
                     "worker_done": "worker_done", "question": "question", "reply": "reply", "merge_ready": "run_done"}


def thread_boss_events(f, events):
    """合併後（事件流＋推導）再過一次Operator層：推導事件以原型別判層；escalation 只有 needs Operator且非工程原型別才留。
    推導 worker_done 讀 tasks\\<tid>\\worker_done.json 的三行摘要；壞資料只略過該則。"""
    import protocol
    out = []
    for e in events:
        try:
            if not isinstance(e, dict):
                continue
            if e.get("source") == "timeline":
                kind = e.get("kind")
            elif e.get("type") == "escalation":
                original = e.get("kind")
                if e.get("needs") != "Operator" or (original and original not in protocol.OWNER_EVENTS):
                    continue
                kind = original or "run_paused"
            else:
                kind = e.get("kind") or DERIVED_OWNER_KIND.get(e.get("type"))
            if not protocol.filter_view([dict(type=kind)], "boss"):
                continue
            row = boss_projection(e, dict(e, type=kind))
            if kind == "worker_done" and e.get("source") != "timeline":
                tid = forge_json.check_task_id(f, e.get("task_id"))
                path = statestore.no_links(f.TASKS / tid / "worker_done.json")
                rec = json.loads(path.read_bytes().decode("utf-8-sig"))
                if not isinstance(rec, dict):
                    raise ValueError("worker_done 必須是物件")
                summary = rec.get("summary")
                if isinstance(summary, dict):
                    summary = strip_engineering(summary)  # 先剝工程欄位，再組三行摘要與文字
                    row["summary3"] = {k: summary.get(k) for k in ("changed", "found", "left")}
                    row["meta"].update(summary=dict(summary))
                    row["text"] = "\n".join("%s：%s" % (label, summary.get(k) or "") for k, label in (
                        ("changed", "改了什麼"), ("found", "發現什麼"), ("left", "還剩什麼")))
                else:
                    row["text"] = "（舊資料沒有三行摘要）"
                for key in ("outcome", "result_path", "revision"):  # 只收純量；型別不對的整欄不帶（不把物件搬上主頁）
                    v = rec.get(key)
                    if isinstance(v, str) or (key == "revision" and isinstance(v, int) and not isinstance(v, bool)):
                        (row if key in OWNER_TOP else row["meta"])[key] = v
            out.append(boss_final_clean(row))
        except (forge_json.Reject, statestore.StateError, OSError, ValueError, TypeError):
            continue
    return out


def verb_thread(f, p):
    import rt_runtime
    import teamrun
    run_id, task_id = p.get("run_id"), p.get("id")
    view = p.get("view", "all")
    if view not in THREAD_VIEWS:
        raise Reject("BAD_ARG", "view 只准 boss、eng 或 all")
    if bool(run_id) == bool(task_id):
        raise Reject("BAD_ARG", "thread 要帶 run_id 或 id（任務編號）其中一個")
    c = Collector(f)
    if run_id:
        import teamrun
        run = teamrun.load_run(f, teamrun.check_run_id(run_id))
        run_events(c, run)
        root = root_of(f, run_id)
        tl = timeline_events(f, teamrun.runs_dir(f) / root / "timeline.jsonl", view=view)
        if tl and root != run_id:  # 看子 run 時只留這棵子樹的事件
            mine = {run_id} | {e.get("run_id") for e in c.events}
            tl = [e for e in tl if e.get("run_id") in mine]
        c.events, source = merge_events(c.events, tl)
        head = dict(kind="run", run_id=run_id, run_kind=run.get("kind"), status=run.get("status"),
                    executions=rt_runtime.run_executions(f, run),
                    request=run.get("request"), created_at=run.get("created_at"), updated_at=run.get("updated_at"),
                    pause_reason=run.get("pause_reason"), final_result=run.get("final_result"),
                    **{k: run[k] for k in ("cancelled_at", "cancel_reason") if k in run},
                    dispatched=run.get("dispatched"), max_tasks=run.get("max_tasks"),
                    deliver_dir=run.get("deliver_dir"))  # 後端 E 的成品資料夾（主頁「成果」用，不重掃工程正文）
        final = run.get("final_result")
        index = {r["run_id"]: r for r in teamrun.load_all(f)}
        cancelled = {rid for rid, value in index.items() if value.get("status") == "cancelled"}
        for ev in c.events:
            if ev.get("run_id") in cancelled and ev.get("type") in ("question", "decision_gate"):
                ev["resolved"] = True
    else:
        tid = forge_json.check_task_id(f, task_id)
        d = statestore.no_links(f.TASKS / tid)
        if not d.is_dir():
            raise Reject("NOT_FOUND", "查無任務 " + tid)
        ref = load_json(d / "job_ref.json", {}) or {}
        step = dict(id="task", type="item", bot=forge_json.task_bot(tid), task_id=tid, job_id=ref.get("job_id"),
                    status=None)
        if ref.get("run_id"):
            try:
                owner = teamrun.load_run(f, ref["run_id"])
                step["ignore_result"] = owner.get("ignore_results", False)
            except Reject:
                pass
        task_events(c, step, None, "Operator", "單一 bot 任務")
        tool_steps(c, step)
        if ref.get("run_id"):  # run 派出的工單：事件在根 run 的事件流裡，只取這張的
            import teamrun
            tl = timeline_events(f, teamrun.runs_dir(f) / root_of(f, ref["run_id"]) / "timeline.jsonl", task_id=tid,
                                 view=view)
        else:
            tl = timeline_events(f, d / "timeline.jsonl", view=view)
        c.events, source = merge_events(c.events, tl)  # 工具步驟（heartbeat）沒有鍵，merge 本來就保留，不再另外加
        if step.get("ignore_result"):
            for ev in c.events:
                if ev.get("type") in ("question", "decision_gate"):
                    ev["resolved"] = True
        head = dict(kind="task", task_id=tid, bot=step["bot"], bot_name=bot_name(f, step["bot"]),
                    executions=[dict(step_id="task", bot=step["bot"], **rt_runtime.execution(ref))],
                    job_id=step["job_id"], title=(read_text(d / "task.md", 2000) or "").splitlines()[0][:80]
                    if read_text(d / "task.md", 2000) else "")
        final = None if step.get("ignore_result") else ref.get("result_path")
    if view == "boss":
        c.events = thread_boss_events(f, c.events)
    events = finish_events(c.events)
    out = dict(ok=True, head=head, source=source, view=view, events=events, event_types=list(EVENT_TYPES), caps=caps())
    if view == "boss":  # 主頁不帶互驗串、品管收據、嘗試與產物清單
        out["outputs"] = dict(final_result=final)
    else:
        out.update(outputs=outputs_of(c, final), pairs=related_pairs(c))
    return out


def approve_result_readable(f, step):
    """跟工單 1 teamrun.control(approve) 同一套：步驟的 result_path，沒有就退回 tasks\\<task_id>\\job_ref.json 的；
    要讀得到才可能判通過（沒有結果檔可交給下一步就會被拒）。"""
    path = step.get("result_path")
    if not path and step.get("task_id"):
        ref = load_json(f.TASKS / step["task_id"] / "job_ref.json", {}) or {}
        path = ref.get("result_path") if isinstance(ref, dict) else None
    if not path:
        return False
    try:
        with open(statestore.no_links(Path(path)), "rb") as fh:
            fh.read(1)
        return True
    except (OSError, statestore.StateError):
        return False


def approve_supported():
    """工單 1 的 run-control 有沒有 approve 動作（看 forge_json 的實作原始碼；只讀）。"""
    import inspect
    try:
        return "approve" in inspect.getsource(forge_json.verb_run_control)
    except (OSError, TypeError, AttributeError):
        return False


def launcher_module():
    """工單 1 的 agents.py（agent-launch／agent-list）；沒有就 None。"""
    try:
        import agents
    except ImportError:
        return None
    return agents if callable(getattr(agents, "launch", None)) and callable(getattr(agents, "list_agents", None)) else None


def caps():
    """頁面上哪些人機介入鈕能真的送出：看後端（工單 1）實際有沒有這些動作。8791 白名單另計（頁面遇 BAD_VERB 會說）。"""
    try:
        import teamrun
    except ImportError:
        teamrun = None
    actions = {"reply": callable(forge_json.__dict__.get("verb_reply")),
               "gate-resolve": callable(getattr(teamrun, "gate_resolve", None)),
               "accept": approve_supported(),  # 人工判通過＝run-control action approve（工單 1 WO1 收尾）
               "agent-launch": launcher_module() is not None}
    return dict(control=list(CONTROL_ACTIONS), actions=actions,
                pending=[k for k in PENDING_ACTIONS if not actions.get(k)])


def tool_steps(c, step):
    """引擎層代理（agy 等）的逐步工具紀錄 job.steps.jsonl：收成一則 heartbeat，全文可展開。"""
    job = step.get("job_id")
    if not job:
        return
    raw = read_text(job_files(job)["steps"], 200000)
    if not raw:
        return
    rows, first = [], None
    for line in raw.splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        first = first or parse_time(o.get("time"))
        rows.append("%s %s %s" % ((o.get("time") or "")[11:19], o.get("tool_label") or o.get("tool") or "",
                                  o.get("status") or ""))
    if rows:
        c.add("heartbeat", first, bot_name(c.f, step.get("bot")), None, "工具步驟 %d 筆" % len(rows),
              "\n".join(rows[:400]), job_id=job, collapsed=True)


# ------------------------------------------------------------------ monitor (進度監控)
def job_evidence(job):
    p = load_json(job_files(job)["progress"], {}) or {}
    alive = pid_alive(p.get("pid"))
    log_age = age_sec(job_files(job)["log"])
    qc, st = p.get("qc_status") or "", p.get("status") or ""
    if alive and log_age is not None and log_age <= LIVE_SEC:
        verdict, k = "真的在跑", "running"
    elif alive:
        verdict, k = "程序還在但 %s 分鐘沒新輸出" % (log_age // 60 if log_age else "?"), "running"
    elif qc == "PASS":
        verdict, k = "已做完、品管通過，等下一步", "pass"
    elif st == "完成" and qc in ("", "未啟動", "進行中", "審查中", "RUNNING"):
        verdict, k = "做完了，品管審查中", "running"
    elif qc == "FAIL" or st in ("失敗", "錯誤"):
        verdict, k = "失敗（品管不過或執行出錯）", "failed"
    else:
        verdict, k = "沒有在動（程序已結束）", "failed"
    return dict(alive=alive, log_age=log_age, verdict=verdict, state=k, pid=p.get("pid"), progress=p)


def effective_status(run, runs):
    if run.get("status") != "running":
        return run.get("status")
    par = run.get("parent")
    while par:
        pid = par.get("run_id") if isinstance(par, dict) else par
        up = runs.get(pid)
        if not up:
            break
        if up.get("status") != "running":
            return "blocked"
        par = up.get("parent")
    return "running"


def run_row(f, run, label, teams, runs):
    counts = dict(passed=0, running=0, failed=0, pending=0)
    steps, current = [], []
    for s in run.get("steps") or []:
        k = STEP_STATE.get(s.get("status"), "pending")
        ev = job_evidence(s["job_id"]) if s.get("status") == "dispatched" and s.get("job_id") else None
        if run.get("status") == "cancelled" or s.get("status") == "cancelled":
            k, ev = (k if s.get("status") in ("qc_pass", "skipped", "failed") else "pending"), None
        if ev:
            k = ev["state"]
        elif s.get("type") == "team" and s.get("status") == "dispatched" and s.get("child_run") in runs:
            k = {"running": "running", "done": "pass", "paused": "failed", "blocked": "failed"}.get(
                effective_status(runs[s["child_run"]], runs), "pending")
        counts["passed" if k == "pass" else k] += 1
        if s.get("type") == "team":
            who = "隊：" + teams.get(s.get("team"), {}).get("name", s.get("team") or "")
        elif s.get("type") == "gate":
            who = "決策閘（%s）" % ("等Operator" if s.get("status") == "waiting" else "已決定")
        else:
            who = bot_name(f, s.get("bot"))
        exe, planned, qc = ("", True, "") if s.get("type") == "team" else step_models(f, s)
        steps.append(dict(id=s.get("id"), kind=STEP_KIND.get(s.get("type"), s.get("type")), who=who, state=k,
                          job=s.get("job_id"), human=bool(s.get("human_accepted")), skipped=s.get("status") == "skipped",
                          model=exe, planned=planned, qc_model=qc))
        if ev:
            p = ev["progress"]
            idle = minutes_since(parse_time(p.get("last_output_growth_at")))
            current.append(dict(run_id=run["run_id"], step=s.get("id"), who=who, job=s["job_id"], status=p.get("status"),
                                qc=p.get("qc_status"), model=exe, qc_model=qc, qc_round=p.get("qc_round"),
                                minutes=minutes_since(parse_time(p.get("started_at") or p.get("created_at"))),
                                idle=idle, stall=bool(p.get("status") == "進行中" and idle is not None and idle > STALL_MIN),
                                alive=ev["alive"], log_age=ev["log_age"], verdict=ev["verdict"]))
    return dict(run_id=run["run_id"], label=label, status=effective_status(run, runs), reason=run.get("pause_reason"),
                **{k: run[k] for k in ("cancelled_at", "cancel_reason") if k in run},
                dispatched=run.get("dispatched", 0), counts=counts, steps=steps, current=current)


def health_unknown(note):
    return dict(ok=True, overall="unknown", summary="後勤：尚無巡檢資料", generated_at=None, checks=[], anomalies=[],
                age_seconds=None, stale=True, note=note)


def read_health(f):
    """2-G 後勤巡檢快照（monitor\\health.json，MyBotsMonitor 每 5 分鐘寫）：只讀檔、不在看板請求裡啟動任何探測。
    路徑照後端 health_collector.health_path（MYBOTS_HEALTH_PATH > MYBOTS_MONITOR_OUT > forge.LIVE_ROOT\\monitor）；
    缺檔、壞檔、連結或重解析點一律回 unknown＋過時，不退假資料假裝健康。過時＝超過 900 秒（後端 read_snapshot 判）。"""
    try:
        from monitor import health_collector as hc
    except ImportError:
        return health_unknown("巡檢模組（monitor\\health_collector.py）還沒有")
    path = hc.health_path(Path(getattr(f, "LIVE_ROOT", PROJECT / "reports")) / "monitor")
    try:
        if path.exists():
            statestore.no_links(path)
        data = hc.read_snapshot(path=path)
    except statestore.StateError:
        return health_unknown("巡檢檔是連結或重解析點，拒讀")
    except (OSError, ValueError):
        return health_unknown("巡檢檔讀不了")
    if not isinstance(data, dict):
        return health_unknown("巡檢檔格式不對")
    out = dict(data)
    for k in ("checks", "anomalies"):  # 不截斷：告警列的每一項都要在明細查得到，+N 也要算全
        rows = out.get(k)
        out[k] = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    if out.get("age_seconds") is None and (out.get("generated_at") is not None or out.get("overall") != "unknown"):
        # 時間戳無效或缺少：整體一律當未知（明細照留）。G fix2 起後端 read_snapshot 自己就回 unknown＋note「健康檔時間戳無效」，
        # 這裡只在後端沒標時補上同一句，不蓋掉後端的 note
        out.update(overall="unknown", stale=True)
        out.setdefault("note", "健康檔時間戳無效")
    out["path"] = str(path)
    return out


def verb_monitor(f, p):
    import teamrun
    teams, _ = teams_map(f)
    # 2-C：任務清單以後端 teamrun.load_all 驗證過的 run 為準（連結／重解析點、壞 JSON、內部 run_id 與資料夾不符
    # 等都由後端判成 broken 替身），正常清單只放沒被判壞的；判壞的另列「錯誤」、數字為零。後端整個讀不了才退回舊的自讀。
    runs, broken, attention, attention_error, loaded = {}, [], None, None, None
    try:
        loaded = teamrun.load_all(f)
    except Exception as exc:  # 讀全部 run 失敗：數字與壞 run 列都拿不到，任務清單照舊自讀
        attention_error = "%s：%s" % (type(exc).__name__, str(exc)[:200])
    if loaded is not None:
        for r in loaded:
            if not isinstance(r, dict) or not r.get("run_id"):
                continue
            if r.get("broken"):
                broken.append(r)
            else:
                runs[r["run_id"]] = r
    else:
        try:
            dirs = list(teamrun.runs_dir(f).glob("run_*"))
        except OSError:
            dirs = []
        for d in dirs:
            r = load_json(d / "run.json")
            if isinstance(r, dict) and r.get("run_id"):
                runs[r["run_id"]] = r
        loaded = []
    if attention_error is None:
        try:  # 左欄「要你處理」徽章：跟 runs／run 同一套整棵樹計數（含子孫 run 的確認閘、決策閘、待答問題）
            attention = teamrun.needs_boss_index(f, {r["run_id"]: r for r in loaded})
        except Exception as exc:  # 計數失敗不拖垮任務清單；頁面看到 null 就不顯示數字
            attention_error = "%s：%s" % (type(exc).__name__, str(exc)[:200])
    roots = sorted([r for r in runs.values() if not r.get("parent")], key=lambda r: r.get("order", 0), reverse=True)
    active = [r for r in roots if r.get("status") in ("running", "paused")]
    limit = p.get("limit") if isinstance(p.get("limit"), int) and not isinstance(p.get("limit"), bool) else 6
    limit = max(1, min(limit, 40))  # 新頁左欄任務清單要多一點（20）；舊頁沿用 6
    shown = active + [r for r in roots if r not in active][:max(0, limit - len(active))]
    trees, warnings = [], []
    for r in broken:  # 錯誤狀態保留、數字為零；排在進行中／暫停的後面
        trees.append(dict(run_id=r["run_id"], request="（這個任務的 run.json 讀不了）", status="error",
                          reason=r.get("pause_reason"), created=None, used=0, cap=r.get("max_tasks"), rows=[], live=0,
                          broken=True, needs_boss=0, needs_boss_detail=dict(confirms=0, gates=0, questions=0)))
        warnings.append(dict(level="bad", run_id=r["run_id"], text="任務讀不了：%s" % (r.get("pause_reason") or "")))
    broken_trees, trees = trees, []
    for root in shown:
        label = "主CEO" if root.get("kind") == "chief" else "團隊：" + teams.get(root.get("team"), {}).get(
            "name", root.get("team") or "")
        rows = [run_row(f, root, label, teams, runs)]
        used = root.get("dispatched", 0)
        for s in root.get("steps") or []:
            child = runs.get(s.get("child_run") or "")
            if child:
                rows.append(run_row(f, child, teams.get(child.get("team"), {}).get("name", child.get("team") or "子任務"),
                                    teams, runs))
                used += child.get("dispatched", 0)
        cap = root.get("max_tasks", 15)
        tree = dict(run_id=root["run_id"], request=(root.get("request") or "")[:160], status=root.get("status"),
                    **{k: root[k] for k in ("cancelled_at", "cancel_reason") if k in root},
                    reason=root.get("pause_reason"), created=root.get("created_at"), used=used, cap=cap, rows=rows,
                    live=sum(1 for r in rows for x in r["current"] if x["verdict"] == "真的在跑"))
        if attention is not None:
            tree.update(teamrun.boss_attention(root, attention=attention))
        else:
            tree.update(needs_boss=None, needs_boss_detail=None)
        trees.append(tree)
        for r in rows:
            for x in r["current"]:
                if x["stall"] or not x["alive"] and (x["status"] == "進行中" or x["verdict"].startswith("沒有在動")):
                    warnings.append(dict(level="bad", run_id=r["run_id"], step=x["step"], job=x["job"],
                                         text="%s／%s：%s（%s 分鐘沒新輸出）" % (r["label"], x["who"], x["verdict"],
                                                                         x["idle"] if x["idle"] is not None else "?")))
            if r["status"] == "paused":
                warnings.append(dict(level="warn", run_id=r["run_id"], text="%s 暫停：%s" % (r["label"], r["reason"] or "")))
        if used >= cap and root.get("status") not in teamrun.TERMINAL_STATUS:
            warnings.append(dict(level="warn", run_id=root["run_id"], text="工單用量到上限 %d／%d" % (used, cap)))
    n_active = sum(1 for t in trees if t.get("status") in ("running", "paused"))
    trees[n_active:n_active] = broken_trees
    running = [x for t in trees for r in t["rows"] for x in r["current"]]
    health = read_health(f)  # 2-G：每次輪詢只讀一份快照，左欄、任務展開、工程區都用這一份
    logistics = {k: health.get(k) for k in ("overall", "summary", "generated_at", "stale")}
    logistics["anomalies"] = [a.get("id") for a in health.get("anomalies") or []]
    if health.get("note"):  # G fix2：有 note 才帶（正常資料的鍵集合不變）
        logistics["note"] = health["note"]
    return dict(ok=True, generated_at=iso(datetime.now(timezone.utc)), stall_minutes=STALL_MIN, poll_seconds=15,
                trees=trees, running=running, warnings=warnings, needs_boss_error=attention_error,
                health=health, logistics=logistics)


# ------------------------------------------------------------------ agents (開 agent 格) and quota (額度)
def status_file(f, env, name, fake):
    """真狀態檔：環境變數 > 工單 2 的輸出位置（forge.LIVE_ROOT\\monitor\\<name>，即 Records\\Reports\\BotForge\\monitor）
    > web\\fixtures 假資料。回 (路徑, live|fake)。"""
    if os.environ.get(env):
        real = Path(os.environ[env])
    else:
        real = Path(getattr(f, "LIVE_ROOT", PROJECT / "reports")) / "monitor" / name
    if real.is_file():
        return real, "live"
    return fake, "fake"


def load_status(path, source):
    """讀狀態／額度檔。真檔讀不到或不是完整 JSON（可能正寫到一半）就明確報錯，頁面保留上一次的資料再重試，
    不把失敗當成「零筆」。"""
    try:
        raw = statestore.no_links(Path(path)).read_bytes()
        data = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, statestore.StateError) as exc:
        raise Reject("STATUS_UNREADABLE", "%s檔讀不了（%s）：%s" % ("狀態" if "status" in str(path) or "agents" in str(path)
                                                              else "額度", type(exc).__name__, path)) from None
    if not isinstance(data, dict):
        raise Reject("STATUS_UNREADABLE", "檔案頂層不是 JSON 物件：%s" % path)
    return data


def staleness(generated):
    t = parse_time(generated)
    return None if t is None else int((datetime.now(timezone.utc) - t).total_seconds())


def engine_key(raw):
    """工單 2 的 engine 欄（claude／codex／claude-cloud／agy／engine:<model>／pending）→ 頁面的引擎鍵。"""
    raw = str(raw or "")
    if raw.startswith("engine:"):
        return "engine"
    return raw or "unknown"


def engine_text(raw, model=None):
    raw = str(raw or "")
    if raw.startswith("engine:"):
        return "引擎層 " + raw.split(":", 1)[1]
    return ENGINE_LABEL.get(raw, {"claude-cloud": "Claude（雲端）", "pending": "待派"}.get(raw, raw or "?"))


def norm_agent(f, a):
    if not isinstance(a, dict):
        return None
    state = a.get("state") if a.get("state") in AGENT_STATES else "unknown"
    att = a.get("attention") if a.get("attention") in ATTENTION else None
    bot = a.get("bot") if isinstance(a.get("bot"), str) and a.get("bot") else None
    return dict(id=str(a.get("id") or ""), engine=engine_key(a.get("engine")), engine_label=engine_text(a.get("engine")),
                bot=bot, bot_name=bot_name(f, bot) if bot else "", title=a.get("title") or "",
                cwd=a.get("cwd"), state=state, attention=att, last_line=a.get("last_line") or "",
                updated_at=a.get("updated_at"), model=a.get("model"), pid=a.get("pid"), fake=bool(a.get("fake")),
                kind=a.get("kind") or "cell", job_id=a.get("job_id"), run_id=a.get("run_id"), phase=a.get("phase"))


STATE_ORDER = {"blocked": 0, "waiting": 1, "working": 2, "done": 3, "unknown": 4}
AGENTS_MAX = 40


def agents_from_status(data):
    """工單 2 的 status.json（schema mybots.status/1）：jobs[]＝8791 工單、sessions[]＝沒對到工單的 agent 會話 → 格子。"""
    cells = []
    for j in data.get("jobs") or []:
        if isinstance(j, dict):
            cells.append(dict(id=j.get("job_id"), kind="job", job_id=j.get("job_id"), run_id=j.get("run_id"),
                              engine=j.get("engine"), bot=j.get("bot"), model=j.get("model"),
                              title=j.get("title") or j.get("job_id"), cwd=j.get("work_dir"), state=j.get("state"),
                              attention=j.get("attention"), last_line=j.get("detail"), phase=j.get("phase"),
                              updated_at=j.get("last_event_at") or j.get("since")))
    for s in data.get("sessions") or []:
        if isinstance(s, dict):
            cwd = s.get("cwd") or ""
            where = Path(cwd).name if cwd else (s.get("account") or "")
            cells.append(dict(id=s.get("session_id") or s.get("file") or s.get("log_file"), kind="session",
                              job_id=s.get("job_id"), engine=s.get("engine"),
                              title="%s 會話%s" % (engine_text(s.get("engine")), "（%s）" % where if where else ""),
                              cwd=cwd or None, state=s.get("state"), attention=s.get("attention"),
                              last_line=s.get("detail"), updated_at=s.get("last_event_at")))
    return cells


def sort_cells(cells):
    def key(c):
        t = parse_time(c.get("updated_at"))
        return (STATE_ORDER.get(c["state"], 4), -(t.timestamp() if t else 0))
    return sorted(cells, key=key)


LOCAL_DOWN_NOTE = "本地模型未開（要 CEO／Operator准才開服務）"


def local_model_up(f):
    """quota.json 的 engines.pcs.services.tryout_8098.up：True／False；檔不在或沒有這一欄回 None（不擋）。"""
    if f is None:
        return None
    path, source = status_file(f, QUOTA_ENV, "quota.json", QUOTA_FAKE)
    if source != "live":
        return None
    try:
        data = load_status(path, source)
    except Reject:
        return None
    eng = data.get("engines")
    pcs = eng.get("pcs") if isinstance(eng, dict) else None
    svc = pcs.get("services") if isinstance(pcs, dict) else None
    t = svc.get("tryout_8098") if isinstance(svc, dict) else None
    return (t.get("up") is True) if isinstance(t, dict) else None


def engine_choices(f=None):
    out = []
    local_up = local_model_up(f)
    try:
        import toolpath
    except ImportError:
        toolpath = None
    for eng, tool in LAUNCH_ENGINES.items():
        ok, why = True, ""
        if tool and toolpath:
            try:
                toolpath.resolve(tool)
            except Exception as exc:  # 找不到就照實回報，不猜路徑
                ok, why = False, str(exc)[:200]
        mod = launcher_module()
        if ok and mod is not None and launch_engine(eng) not in mod.ENGINES and not launch_engine(eng).startswith("engine:"):
            ok, why = False, "開格後端（工單 1 agents.py）還沒支援這個引擎"
        if ok and launch_engine(eng).startswith("engine:") and not router_has(launch_engine(eng)[len("engine:"):]):
            ok, why = False, "LLM_Router providers.toml 還沒有 [%s] 段（工單 2）" % launch_engine(eng)[len("engine:"):]
        if ok and eng == "pcs_local" and local_up is False:
            ok, why = False, LOCAL_DOWN_NOTE
        out.append(dict(engine=eng, label=ENGINE_LABEL[eng], tool=tool, available=ok, why=why or None))
    return out


LAUNCHED_KEEP_HOURS = 12
MYBOTS_MAX = 200


def router_has(provider):
    """LLM_Router\\providers.toml 有沒有 [<provider>] 段（engine:<模型> 開格要靠它；只讀）。"""
    path = Path(os.environ.get(PROVIDERS_ENV) or PROJECT.parent / "LLM_Router" / "providers.toml")
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return False
    return re.search(r"^\[%s\]\s*$" % re.escape(provider), text, re.M) is not None


def launch_engine(eng):
    """頁面的引擎鍵 → 工單 1 agents.py 的 engine：本地模型走 LLM_Router 的 engine:pcs_local（provider 名）。"""
    return "engine:pcs_local" if eng == "pcs_local" else eng


def log_tail(path, limit=4000):
    """agent.log 最後一行非空白輸出（只讀尾端 4 KB）。"""
    try:
        p = statestore.no_links(Path(path))
        size = p.stat().st_size
        with open(p, "rb") as fh:
            fh.seek(max(0, size - limit))
            raw = fh.read()
    except (OSError, statestore.StateError, TypeError):
        return ""
    lines = [ln.strip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    # 跳過執行器自己的「[時間] start …／exit …」標記，取真正的最後一行輸出
    real = [ln for ln in lines if not re.match(r"^\[\d{4}-\d\d-\d\dT[^\]]*\] (start|exit)\b", ln)]
    return (real or lines)[-1][:300] if lines else ""


LAUNCHED_STATE = {  # 工單 1 list_agents 的 state → 四態＋注意力
    "running": ("working", None), "not_started": ("waiting", "input"), "lost": ("blocked", "interruption")}


def launched_cells(f, run_id=None):
    """工單 1 從看板開的格（tasks\\<tid>\\agent.json，背景無視窗執行、輸出 agent.log）→ 格子：running＝工作中、
    exited＝完成（結束碼非 0 加「失敗」）、not_started＝只登記、lost＝起了但程序不見也沒結束碼。只列近 12 小時。
    run_id 有給：只列這棵 run 子樹的格（歸屬由 agents.list_agents 決定）；查無／壞編號照實拒絕，不吞成零格。"""
    mod = launcher_module()
    if mod is None:
        return []
    try:
        listed = mod.list_agents(f, run_id=run_id) if run_id is not None else mod.list_agents(f)
    except Reject:
        if run_id is not None:
            raise
        return []
    except Exception:  # 登記檔壞了不拖垮整列
        if run_id is not None:
            raise
        return []
    out = []
    for r in listed.get("agents") or []:
        if not isinstance(r, dict):
            continue
        raw = r.get("state")
        age = staleness(r.get("ended_at") or r.get("started_at") or r.get("created_at"))
        if raw in ("exited", "not_started") and age is not None and age > LAUNCHED_KEEP_HOURS * 3600:
            continue  # 只有已結束／沒起的舊格才淘汰；還在跑或下落不明（lost）的永遠留著
        if raw == "exited":
            state, att = "done", (None if r.get("exit_code") == 0 else "failure")
        elif raw == "lost" and r.get("engine_alive"):
            state, att = "working", "interruption"  # 監工程序沒了、引擎還在跑：結果可能收不回來
        else:
            state, att = LAUNCHED_STATE.get(raw, ("unknown", None))
        line = log_tail(r.get("log_path")) or {"not_started": "只登記、還沒啟動", "lost": "程序不見了，也沒有結束碼"}.get(
            raw, "（還沒有輸出）")
        if raw == "lost" and r.get("engine_alive"):
            line = "監工程序不見了，引擎還在跑｜" + line
        if raw == "exited":
            line = "結束碼 %s｜%s" % (r.get("exit_code"), line)
        cell = norm_agent(f, dict(id=r.get("pane_key") or r.get("task_id"), kind="launched", engine=r.get("engine"),
                                  bot=r.get("bot"), model=r.get("model"), title=(r.get("prompt") or "")[:80] or "從看板開的格",
                                  cwd=r.get("workdir"), state=state, attention=att, last_line=line,
                                  pid=r.get("pid") or r.get("runner_pid"),
                                  updated_at=r.get("ended_at") or r.get("started_at") or r.get("created_at")))
        if cell:
            cell.update(task_id=r.get("task_id"), log_path=r.get("log_path"), launch_state=raw,
                        run_id=r.get("run_id"), step_id=r.get("step_id"))
            out.append(cell)
    return out


def verb_agents(f, p):
    if p.get("run_id") is not None:  # 只列這棵 run 子樹從看板開的格；不混全域工單／會話、其他 run、舊無歸屬格
        if launcher_module() is None:
            raise Reject("LAUNCHER_PENDING", "agent 歸屬後端尚未接上")
        cells = launched_cells(f, run_id=p["run_id"])
        return dict(ok=True, source="launched", path=None, schema="mybots.run-agents/1", run_id=p["run_id"],
                    generated_at=None, stale_sec=None, agents=cells[:AGENTS_MAX], total=len(cells),
                    counts={k: sum(1 for a in cells if a["state"] == k) for k in AGENT_STATES}, errors=[],
                    mybots=cells[:MYBOTS_MAX], engines=engine_choices(f), states=list(AGENT_STATES),
                    attention=list(ATTENTION), launcher=True)
    path, source = status_file(f, AGENTS_ENV, "status.json", AGENTS_FAKE)
    data = load_status(path, source)
    if "jobs" in data or "sessions" in data or str(data.get("schema") or "").startswith("mybots.status"):
        for k in ("jobs", "sessions"):  # 工單 2 每輪都寫這兩個集合；缺了就是壞檔，不當成零格
            if not isinstance(data.get(k), list):
                raise Reject("STATUS_UNREADABLE", "狀態檔格式不符：缺 %s 陣列（%s）" % (k, path))
        raw = agents_from_status(data)
    elif isinstance(data.get("agents"), list):
        raw = data["agents"]
    else:
        raise Reject("STATUS_UNREADABLE", "狀態檔格式不符：沒有 jobs／sessions（mybots.status/1）也沒有 agents 陣列（%s）" % path)
    agents = sort_cells([x for x in (norm_agent(f, a) for a in raw) if x])
    if source == "fake":
        for a in agents:
            a["fake"] = True
    agents = launched_cells(f) + agents  # 從看板開的格放最前面（還沒被狀態檔收進來也看得到）
    total = len(agents)
    counts = {k: sum(1 for a in agents if a["state"] == k) for k in AGENT_STATES}
    return dict(ok=True, source=source, path=str(path), schema=data.get("schema"), generated_at=data.get("generated_at"),
                stale_sec=staleness(data.get("generated_at")) if source == "live" else None,
                agents=agents[:AGENTS_MAX], total=total, counts=counts, errors=data.get("errors") or [],
                # 新頁中間只放 MyBots 的格：另給完整一份（不受 40 格上限擠掉；開發會話很多時也不會漏掉 bot 工單）
                mybots=[a for a in agents if a.get("kind") == "launched" or (a.get("kind") == "job" and a.get("bot"))][:MYBOTS_MAX],
                engines=engine_choices(f), states=list(AGENT_STATES), attention=list(ATTENTION),
                launcher=launcher_module() is not None)


def level_for(left_pct, th):
    if left_pct is None:
        return "unknown"
    if left_pct < th["bad_left"]:
        return "bad"
    if left_pct < th["warn_left"]:
        return "warn"
    return "ok"


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


WINDOW_NAME = {"five_hour": "5h", "seven_day": "7d"}
GATE_LEVEL = {"exhausted": "bad", "near": "bad", "unknown": "unknown"}  # ok 另看各窗剩餘（<20% 黃）


def dispatch_gate():
    """唯讀載入派工端的 LLM_Router\\quota_gate.py（8791 與 qc.py 同一套規則），讓看板的紅黃與派工判斷一致：
    重置時間依現在重算、廠商撞限看對應的窗、假值到期當查無、沒時間戳或超過 6 小時當查無。找不到就回 None（退回本檔規則）。"""
    import importlib.util
    path = Path(os.environ.get("BOTFORGE_QUOTA_GATE_FILE") or PROJECT.parent / "LLM_Router" / "quota_gate.py")
    try:
        spec = importlib.util.spec_from_file_location("mybots_quota_gate", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod if callable(getattr(mod, "engine_verdict", None)) else None
    except Exception:  # 派工端模組壞掉不拖垮看板；頁面照本檔規則顯示
        return None


def quota_rows_from_wo2(data):
    """工單 2 的 quota.json（schema mybots.quota/1，engines 是物件）→ 與假資料同形的引擎列（engines 陣列）。
    有額度窗或撞限欄位的引擎（claude、codex）另附派工端 engine_verdict 的判定（gate）。"""
    rows = []
    gate = dispatch_gate()
    for key, e in (data.get("engines") or {}).items():
        if not isinstance(e, dict):
            continue
        row = dict(engine="pcs_local" if key == "pcs" else key, status=e.get("status"), note=e.get("note"),
                   updated_at=e.get("source_at"), source=e.get("source"))
        if gate and (e.get("windows") or e.get("limit_reached")):
            v = gate.engine_verdict(data, key)
            row["gate"] = dict(level=v.get("level"), reason=v.get("reason"), window=v.get("window"),
                               max_percent=v.get("max_percent"))
        if e.get("limit_reached"):
            row["limit_reached"] = e["limit_reached"]
        wins = []
        for w in e.get("windows") or []:
            if isinstance(w, dict):
                wins.append(dict(name=WINDOW_NAME.get(w.get("id"), w.get("id")), label=w.get("label"),
                                 used_pct=0 if w.get("reset_passed") else w.get("used_percent"),
                                 resets_at=w.get("resets_at"), reset_passed=w.get("reset_passed")))
        if wins:
            row["windows"] = wins
        accs = []
        for a in e.get("accounts") or []:
            if isinstance(a, dict):
                accs.append(dict(id=a.get("slot"), label=" ".join(x for x in (a.get("slot"), a.get("tier")) if x),
                                 calls_today=a.get("calls_today"), limit=a.get("limit"), logged_in=a.get("logged_in"),
                                 needs_login=a.get("needs_login"), state=a.get("state"),
                                 cooldown_until=a.get("cooldown_until"), models=a.get("models") or []))
        if accs:
            row["accounts"] = accs
        gpus = [g for g in e.get("gpus") or [] if isinstance(g, dict)]
        if gpus or "reachable" in e:
            g = gpus[0] if gpus else {}
            row["gpu"] = dict(name=g.get("name"), util_pct=g.get("util_percent"), mem_used_mb=g.get("mem_used_mb"),
                              mem_total_mb=g.get("mem_total_mb"))
            row["queue"] = e.get("queue_total")
            row["health"] = "ok" if e.get("reachable") is True else ("down" if e.get("reachable") is False else None)
            svc = e.get("services") if isinstance(e.get("services"), dict) else {}
            names = {"comfyui_8191": "ComfyUI 8191", "llama_8089": "llama 8089", "tryout_8098": "試寫台 8098"}
            parts = ["%s %s" % (names.get(k, k), "開" if (v or {}).get("up") else "關") for k, v in svc.items()]
            if parts:
                row["services"] = "服務：" + "、".join(parts)
            if isinstance(svc.get("tryout_8098"), dict):  # 本地模型（試寫台 8098）開了沒；false 時開格選單不可選
                row["local_up"] = svc["tryout_8098"].get("up") is True
        cr = e.get("credits")
        if isinstance(cr, dict) and cr.get("balance") is not None:
            row["credits"] = "餘額 %s" % cr["balance"] if not cr.get("unlimited") else "無上限"
        if e.get("calls_today") is not None and not accs:
            row["calls_today"] = e.get("calls_today")
        rows.append(row)
    return rows


def verb_quota(f, p):
    path, source = status_file(f, QUOTA_ENV, "quota.json", QUOTA_FAKE)
    data = load_status(path, source)
    th_in = data.get("thresholds") if isinstance(data.get("thresholds"), dict) else {}
    warn, bad = num(th_in.get("warn_left")), num(th_in.get("bad_left"))
    switch = num(th_in.get("switch_at_percent"))
    if bad is None and switch is not None and 0 <= switch <= 100:
        bad = 100 - switch  # 工單 2：用到 switch_at_percent（90%）派工就換家 → 剩餘低於 10% 標紅
    th = dict(warn_left=20 if warn is None or not 0 <= warn <= 100 else warn,
              bad_left=10 if bad is None or not 0 <= bad <= 100 else bad)
    max_age = num(th_in.get("max_age_seconds"))
    if str(data.get("schema") or "").startswith("mybots.status") or not isinstance(data.get("engines"), (dict, list)):
        raise Reject("STATUS_UNREADABLE", "額度檔格式不符：沒有 engines（物件或陣列）（%s）" % path)
    raw_rows = quota_rows_from_wo2(data) if isinstance(data.get("engines"), dict) else data["engines"]
    now = datetime.now(timezone.utc)
    engines = []
    for e in raw_rows:
        if not isinstance(e, dict) or not e.get("engine"):
            continue
        row = dict(engine=e["engine"], label=e.get("label") or ENGINE_LABEL.get(e["engine"], e["engine"]),
                   status=e.get("status") or ("ok" if e.get("windows") or e.get("accounts") or e.get("gpu") else "unknown"),
                   note=e.get("note"), updated_at=e.get("updated_at"), source=e.get("source"))
        for k in ("services", "calls_today", "gate", "limit_reached", "local_up"):
            if e.get(k) is not None:
                row[k] = e[k]
        if row.get("local_up") is False:
            row["local_note"] = LOCAL_DOWN_NOTE
        wins = []
        for w in e.get("windows") or []:
            if not isinstance(w, dict):
                continue
            used = num(w.get("used_pct"))
            if used is not None and not 0 <= used <= 100:
                used = None  # 超出 0–100 視為壞資料，當未知
            reset_at = parse_time(w.get("resets_at"))
            passed = bool(w.get("reset_passed")) or (reset_at is not None and reset_at <= now)
            if passed:
                used = 0  # 依現在時間重算：重置時間已過的窗不算（與派工端 quota_gate 同規則）
            left = None if used is None else max(0, round(100 - used, 1))
            name = w.get("name") or ""
            wins.append(dict(name=name, label=w.get("label") or {"5h": "5 小時窗", "7d": "7 天窗"}.get(name, name),
                             used_pct=used, left_pct=left, resets_at=w.get("resets_at"),
                             reset_passed=passed, level=level_for(left, th)))
        if wins:
            row["windows"] = wins
        accs = []
        for a in e.get("accounts") or []:
            if isinstance(a, dict):
                calls, limit = num(a.get("calls_today")), num(a.get("limit"))
                left = None
                if calls is not None and limit:  # 有上限才算得出剩幾 %
                    left = max(0, round(100 * (limit - calls) / limit, 1))
                if a.get("logged_in") is False or a.get("needs_login") is True:
                    lv = "bad"
                elif limit and calls is None:
                    lv = "unknown"  # 有上限卻沒有計數：算不出來，不標正常
                elif left is not None:
                    lv = level_for(left, th)
                elif a.get("logged_in") is True:
                    lv = "warn" if a.get("state") not in (None, "可用") else "ok"
                else:
                    lv = "unknown"
                accs.append(dict(id=a.get("id"), label=a.get("label") or a.get("id"), calls_today=calls,
                                 limit=limit, left_pct=left, logged_in=a.get("logged_in"), state=a.get("state"),
                                 models=a.get("models") or [], level=lv))
        if accs:
            row["accounts"] = accs
        if isinstance(e.get("gpu"), dict):
            g = e["gpu"]
            row["gpu"] = dict(name=g.get("name"), util_pct=num(g.get("util_pct")), mem_used_mb=num(g.get("mem_used_mb")),
                              mem_total_mb=num(g.get("mem_total_mb")))
            row["queue"] = num(e.get("queue"))
            row["health"] = e.get("health")
        if e.get("credits") is not None:
            row["credits"] = e["credits"]
        levels = [w["level"] for w in wins] + [a["level"] for a in accs]
        if row.get("gpu"):  # 本地模型：/health 或連線不通標紅；沒有健康資料就查無
            levels.append({"ok": "ok", None: "unknown"}.get(row.get("health"), "bad"))
        if row["status"] in ("near", "exhausted") and not wins:
            levels.append("bad")  # 沒有窗可重算時才信收集器的快滿／用光（有窗就照上面依現在時間重算）
        age = staleness(row.get("updated_at"))
        g = row.get("gate") if isinstance(row.get("gate"), dict) else None
        if g and g.get("level") in ("ok", "near", "exhausted", "unknown"):
            # 有派工端判定就以它為準（紅＝快滿或用光、查無＝沒時間／過期／假值到期）；ok 時各窗剩 <20% 仍標黃
            if g["level"] == "ok":
                levels = [lv for lv in ([w["level"] for w in wins] or ["ok"]) if lv != "bad"] or ["ok"]
                levels += [a["level"] for a in accs]
            else:
                levels = [GATE_LEVEL[g["level"]]]
                if g["level"] == "unknown":
                    row["stale"], row["stale_reason"] = True, g.get("reason") or "查無"
        elif wins and age is None:
            row["stale"] = True
            row["stale_reason"] = "沒有資料時間"
            levels = ["unknown"]  # 派工端（quota_gate）沒有來源時間也當 unknown
        elif max_age and age is not None and age > max_age:
            row["stale"] = True
            row["stale_reason"] = "資料超過 %s 小時" % round(max_age / 3600, 1)
            levels = ["unknown"]  # 資料太舊，派工端也當 unknown
        if "bad" in levels:
            row["level"] = "bad"
        elif "warn" in levels:
            row["level"] = "warn"
        elif row["status"] == "unknown" or "unknown" in levels or not levels:
            row["level"] = "unknown"  # 有任何一格查無就不標正常
        else:
            row["level"] = "ok"
        engines.append(row)
    return dict(ok=True, source=source, path=str(path), schema=data.get("schema"), generated_at=data.get("generated_at"),
                stale_sec=staleness(data.get("generated_at")) if source == "live" else None,
                thresholds=th, poll_seconds=15, engines=engines, errors=data.get("errors") or [])


def verb_agent_launch(f, p):
    engine, bot = p["engine"], p["bot"]
    if engine not in LAUNCH_ENGINES:
        raise Reject("BAD_ARG", "引擎只能是：" + "、".join(LAUNCH_ENGINES))
    bid = forge_json.check_bot_id(f, bot)
    if not bot_profile(f, bid):
        raise Reject("NOT_FOUND", "查無 bot " + bid)
    cwd = p.get("cwd")
    if cwd is not None:
        cwd = forge_json.check_text("cwd", cwd, 400)
        if not Path(cwd).is_absolute():
            raise Reject("BAD_ARG", "工作目錄要是絕對路徑")
    model = forge_json.check_text("model", p["model"], 80) if p.get("model") else None
    prompt = p.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise Reject("PROMPT_REQUIRED", "要給這一格第一句任務")
    if prompt.lstrip().startswith("@"):
        raise Reject("BAD_ARG", "看板只收文字任務，不收 @檔案路徑（那是命令列用法）")
    prompt = forge_json.check_text("prompt", prompt, 20000, multiline=True)
    if engine == "pcs_local" and p.get("start") and local_model_up(f) is False:
        raise Reject("LOCAL_MODEL_DOWN", LOCAL_DOWN_NOTE)  # 看板不自己開服務
    mod = launcher_module()
    if mod is not None:  # 工單 1 的 agents.launch：建 tasks\<tid>\agent.json，start 才在背景無視窗執行
        eng = launch_engine(engine)
        if eng not in mod.ENGINES and not eng.startswith("engine:"):
            raise Reject("ENGINE_UNSUPPORTED", "%s 開格後端還沒支援（工單 1 agents.py 只認 %s）"
                         % (ENGINE_LABEL[engine], "、".join(mod.ENGINES)))
        start = bool(p.get("start"))
        held = start and DEV_ROOT and os.environ.get("BOTFORGE_DEV_ALLOW_START") != "1"
        audit = forge_json.new_audit()
        result = mod.launch(f, bid, engine=eng, model=model, workdir=cwd, prompt=prompt, start=start and not held,
                            audit=audit, run_id=p.get("run_id"), step_id=p.get("step_id"))
        out = dict(result, audit_id=forge_json.audit_confirmed(f, audit))
        if held:
            out["start_held"] = "開發／測試資料樹不真的起程序（BOTFORGE_DEV_ALLOW_START 未設 1），只登記"
        return out
    if p.get("run_id") is not None or p.get("step_id") is not None:  # 假資料不得繞過歸屬驗證
        raise Reject("LAUNCHER_PENDING", "agent 歸屬後端尚未接上，不能登記帶 run／步驟歸屬的格")
    path, source = status_file(f, AGENTS_ENV, "status.json", AGENTS_FAKE)
    if os.environ.get(FAKE_WRITABLE_ENV) == "1" and os.environ.get(AGENTS_ENV) and source == "live":
        # 只給開發與測試：在指定的「假狀態檔副本」（agents 陣列格式）裡加一格，不起任何程序；工單 2 的真檔不碰
        data = load_status(path, source)
        if "jobs" in data or "sessions" in data:
            raise Reject("BAD_ARG", "假資料模式只寫 agents 陣列格式的副本，不寫工單 2 的狀態檔")
        agents = data.get("agents") if isinstance(data.get("agents"), list) else []
        cell = dict(id="cell_%s_%d" % (bid, int(time.time() * 1000) % 10 ** 9), engine=engine, bot=bid, cwd=cwd,
                    title=(prompt or "（尚未給指令）")[:80], state="working", attention=None,
                    last_line="假資料：已開格，等第一則輸出", updated_at=iso(datetime.now(timezone.utc)), fake=True)
        agents.append(cell)
        data["agents"] = agents
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))
        os.replace(tmp, path)
        return dict(ok=True, agent=norm_agent(f, cell), fake=True)
    raise Reject("LAUNCHER_PENDING", "開 agent 的後端（forge.py agent-launch，工單 1）還沒接上；參數已驗過：%s／%s"
                 % (ENGINE_LABEL[engine], bot_name(f, bid)))


# ------------------------------------------------------------------ peek (成果預覽)
def peek_roots(f):
    roots = [r for _, r in output_roots(f)]
    live = Path(getattr(f, "LIVE_ROOT", ""))
    if live.parent.name == "Reports":
        roots.append(live.parent)
    roots += [jobs_dir(), Path(f.TASKS), f.BOTS.parent / "runs"]
    return [Path(r) for r in roots if str(r)]


def verb_peek(f, p):
    raw = forge_json.check_text("path", p["path"], 1000)
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise Reject("BAD_ARG", "要給絕對路徑，不可含 ..")
    inside = False
    for root in peek_roots(f):
        try:
            path.relative_to(root)
            inside = True
            break
        except ValueError:
            continue
    if not inside:
        raise Reject("BAD_ARG", "只能預覽成品、報告、Jobs、tasks、runs 底下的檔案")
    try:
        target = statestore.no_links(path)
    except statestore.StateError:
        raise Reject("BAD_ARG", "路徑含連結，不預覽") from None
    if target.is_dir():
        entries = []
        try:
            for child in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:PEEK_LIST_MAX]:
                if child.is_symlink():
                    continue
                st = child.stat()
                entries.append(dict(name=child.name, path=str(child), dir=child.is_dir(),
                                    bytes=None if child.is_dir() else st.st_size,
                                    at=iso(datetime.fromtimestamp(st.st_mtime, timezone.utc))))
        except OSError as exc:
            raise Reject("NOT_FOUND", "讀不了資料夾：%s" % exc) from None
        return dict(ok=True, kind="dir", path=str(target), entries=entries, parent=str(target.parent))
    if not target.is_file():
        raise Reject("NOT_FOUND", "查無：" + raw)
    size = target.stat().st_size
    out = dict(ok=True, kind="file", path=str(target), bytes=size, parent=str(target.parent),
               at=iso(datetime.fromtimestamp(target.stat().st_mtime, timezone.utc)))
    if target.suffix.lower() in TEXT_SUFFIX and size <= PEEK_TEXT_MAX:
        out["text"] = read_text(target)
    elif target.suffix.lower() in TEXT_SUFFIX:
        # 大的文字檔（例如跑很久的 agent.log）：只讀尾端，標示前面省略
        try:
            with open(target, "rb") as fh:
                fh.seek(size - PEEK_TAIL)
                tail = fh.read().decode("utf-8", errors="replace")
        except OSError as exc:
            raise Reject("NOT_FOUND", "讀不了：%s" % exc) from None
        parts = tail.split("\n", 1)  # 第一行多半從中間截斷，丟掉；但丟了就沒內容（單一長行）時保留原段
        body = parts[1] if len(parts) == 2 and parts[1].strip() else tail
        out["text"] = "…（前面省略；全檔 %d bytes，只顯示最後 %d KB）\n" % (size, PEEK_TAIL // 1024) + body
        out["truncated"] = True
    else:
        out["binary"] = target.suffix.lower() not in TEXT_SUFFIX
        out["too_large"] = size > PEEK_TEXT_MAX
    return out


# ---- 階段 1（2026-10-20 Operator定案）⚙ 設定頁的唯讀資料；寫入留階段 2（settings-set） ----
SKILLS_ENV, PROVIDERS_ENV, SSH_ENV = "BOTFORGE_SKILLS_DIR", "BOTFORGE_PROVIDERS_FILE", "BOTFORGE_SSH_CONFIG"
CHIEF_MODELS = [  # Operator 10-20 §5：預設 Opus 5.5；保留 Fable 5.1 可切（切了才花點數，閘門只放主 CEO 席）
    dict(id=TOP_MODELS["claude"], label="Claude Opus 5.5", engine="claude", default=True, note="預設"),
    dict(id=FABLE_MODEL, label="Claude Fable 5.1", engine="claude", default=False,
         note="切過去會花點數；只放主 CEO 席（階段 2 才能切）"),
    dict(id=TOP_MODELS["codex"], label="Codex GPT-6.1 Sol", engine="codex", default=False, note="RT9 主 CEO 對話席可選"),
]
PROVIDER_KEYS = ("protocol", "default_model", "models", "account", "server_model", "ssh_tunnel", "timeout_seconds")


def ai_root():
    return PROJECT.parents[2]  # Project.BotForge → 09.Harness → Projects → 工作區根


def settings_skills():
    """共用技能正本（.agents\\skills）逐一比對 current-manifest.json：每個檔的大小與 sha256 都相符才打綠勾。"""
    import hashlib
    root = Path(os.environ.get(SKILLS_ENV) or ai_root() / ".agents" / "skills")
    man_path = root / "current-manifest.json"
    out = dict(root=str(root), manifest=str(man_path), generated_at=None, count=0, ok_count=0, skills=[], error=None)
    try:
        man = json.loads(statestore.no_links(man_path).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, statestore.StateError) as exc:
        out["error"] = "manifest 讀不了（%s）" % type(exc).__name__
        return out
    skills = man.get("skills") if isinstance(man.get("skills"), dict) else {}
    out["generated_at"] = man.get("generatedAt")
    on_disk = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))) if root.is_dir() else []
    for name in sorted(set(skills) | set(on_disk)):
        s = skills.get(name)
        row = dict(name=name, linked=bool(s and s.get("linked")), lines=(s or {}).get("lines"), ok=False, why=None)
        if s is None:
            row["why"] = "manifest 沒有這個技能（新加的？要重跑 skills_manifest.py）"
        elif name not in on_disk:
            row["why"] = "資料夾不見了"
        else:
            bad = []
            for fe in s.get("files") or []:
                rel = fe.get("path") if isinstance(fe, dict) else None
                if not rel:
                    bad.append("manifest 條目缺路徑")
                    continue
                fp = root / name / rel
                try:
                    raw = fp.read_bytes()
                except OSError:
                    bad.append(rel + " 不見了")
                    continue
                if len(raw) != fe.get("size") or hashlib.sha256(raw).hexdigest() != fe.get("sha256"):
                    bad.append(rel + " 內容變了")
            row["ok"] = not bad and bool(s.get("files"))
            row["why"] = ("、".join(bad[:3]) + ("…等 %d 個" % len(bad) if len(bad) > 3 else "")) if bad else None
            if s.get("lines") and s["lines"] > 500:
                row["lint"] = "SKILL.md 有 %d 行，超過 500 行，建議拆 references" % s["lines"]
        out["skills"].append(row)
    out["count"] = len(out["skills"])
    out["ok_count"] = sum(1 for r in out["skills"] if r["ok"])
    return out


def settings_providers():
    import tomllib
    path = Path(os.environ.get(PROVIDERS_ENV) or PROJECT.parent / "LLM_Router" / "providers.toml")
    try:
        data = tomllib.loads(statestore.no_links(path).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, statestore.StateError) as exc:
        return dict(path=str(path), providers=[], error="providers.toml 讀不了（%s）" % type(exc).__name__)
    rows = []
    for key, v in data.items():
        if isinstance(v, dict):  # 只列不含祕密的欄位（金鑰變數名、網址都不給頁面）
            rows.append(dict(id=key, **{k: v[k] for k in PROVIDER_KEYS if k in v}))
    return dict(path=str(path), providers=rows, error=None)


def settings_deliver(f):
    root = Path(getattr(f, "BOTS", PROJECT / "bots")).parent / "deliverables"  # 正式＝Project.BotForge；--root＝資料樹
    recent = []
    if root.is_dir():
        dirs = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        recent = [dict(name=p.name, path=str(p)) for p in dirs[:8]]
    return dict(root=str(root), recent=recent)


def settings_machines():
    path = Path(os.environ.get(SSH_ENV) or Path.home() / ".ssh" / "config")
    hosts = []
    try:
        for ln in path.read_bytes().decode("utf-8", errors="replace").splitlines():
            m = re.match(r"(?i)^\s*Host\s+(.+)$", ln)
            if m:
                hosts += [h for h in m.group(1).split() if "*" not in h and "?" not in h]
    except OSError:
        pass
    return dict(ssh_config=str(path), hosts=list(dict.fromkeys(hosts))[:40])


FABLE_NOTE = "會花點數；只開放主 CEO 席"


def settings_backend(f):
    """階段 2-F：後端正本（forge_json settings-get＝settings.get）的 sections＋etags。讀不到回 (None, 錯誤字)。"""
    try:
        import settings as backend
    except ImportError:
        return None, "設定寫入後端（settings.py，2-F）還沒有"
    try:
        got = backend.get(f)
    except Reject as exc:
        return None, "%s：%s" % (exc.code, exc.message)
    except Exception as exc:  # 後端壞了不拖垮唯讀現值
        return None, "%s：%s" % (type(exc).__name__, str(exc)[:200])
    if not isinstance(got, dict) or not isinstance(got.get("sections"), dict) or not isinstance(got.get("etags"), dict):
        return None, "設定後端回應格式不對"
    return got, None


def verb_settings(f, p):
    """⚙ 設定頁九分類的現值。2-F：後端 settings-get 讀得到就附 sections／etags、writable=true（machines 永遠唯讀），
    主 CEO 現值與選項改讀後端（只有 claude 引擎；Fable 標會花點數）；讀不到就退回唯讀現值、writable=false。"""
    try:
        import teamrun
        max_tasks = getattr(teamrun, "MAX_TASKS", None)
    except Exception:
        max_tasks = None
    got, why = settings_backend(f)
    chief = dict(models=list(CHIEF_MODELS), current="claude-opus-5-5")
    out = dict(ok=True, writable=False, providers=settings_providers(), skills=settings_skills(),
               deliver=settings_deliver(f), rules=dict(max_tasks=max_tasks), machines=settings_machines(),
               notify=dict(enabled=False, note="手機推送暫不做（Operator 2026-10-20 定案）"),
               local_model=dict(up=local_model_up(f), note=LOCAL_DOWN_NOTE), sections=None, etags=None,
               backend_error=why)
    if got is not None:
        sec = got["sections"]
        c = sec.get("chief") if isinstance(sec.get("chief"), dict) else {}
        choices = [x for x in c.get("choices") or [] if isinstance(x, dict) and x.get("engine") in ("claude", "codex")]
        if choices:
            chief = dict(models=[dict(id=x.get("id"), label=x.get("label"), engine=x.get("engine"), paid=bool(x.get("paid")),
                                      default=x.get("id") == "claude-opus-5-5",
                                      note=FABLE_NOTE if x.get("paid") else "預設") for x in choices],
                         current=c.get("model") or "claude-opus-5-5")
        out.update(writable=True, sections=sec, etags=got["etags"],
                   read_only_sections=["machines"])
    out["chief"] = chief
    if p.get("retry_request") is not None:  # 結果不明時頁面來查：只回設定寫入那一類的帳（state／result／refusal）
        import protocol
        req = protocol.request_show(f, p["retry_request"])
        if req.get("verb") not in (None, "json:settings-set"):
            raise Reject("BAD_ARG", "只查設定寫入（settings-set）的請求")
        out["request"] = {k: req.get(k) for k in ("retry_request", "state", "verb", "started_at", "finished_at", "result",
                                                    "refusal") if k in req}
    return out


# ---- 1.10（計畫 §6，Operator 10-20「第 1 層 Claude 框之間的派工要放進去」）：框清冊＋框間派工帳，全部唯讀 ----
FRAMES_ENV, FRAME_LOG_ENV = "BOTFORGE_FRAMES_FILE", "BOTFORGE_FRAME_DISPATCH_FILE"
FRAME_JOB_RE = re.compile(r"^工單 job_\d")  # 8791 工單自己開的框（bot 在跑），已在中間格，不列在 Claude 框
FRAME_KEEP_HOURS = 72
FRAME_LOG_MAX = 2000  # 只讀派工帳最後這麼多行
FRAME_BODY_MAX = 800
# 「在 App 開」：桌面 App get_session 回的 link 欄＝claude://claude.ai/epitaxy/<session_id>（派工框 10-20 查證）；清冊有 link 就用，沒有照此拼
FRAME_LINK_PREFIX = "claude://claude.ai/epitaxy/"
FRAME_ID_RE = re.compile(r"^local_[0-9A-Za-z-]{1,64}$")


def frame_link(fr):
    sid = fr.get("session_id")
    link = fr.get("link")
    if isinstance(link, str) and link.startswith(FRAME_LINK_PREFIX) and FRAME_ID_RE.match(link[len(FRAME_LINK_PREFIX):]):
        return link
    return FRAME_LINK_PREFIX + sid if isinstance(sid, str) and FRAME_ID_RE.match(sid) else None


def frames_path():
    return Path(os.environ.get(FRAMES_ENV) or PROJECT.parent / "dispatch" / "FrameBridge" / "frames.json")


def frame_log_path(f):
    return Path(os.environ.get(FRAME_LOG_ENV) or Path(getattr(f, "LIVE_ROOT", PROJECT / "reports")) / "frame_dispatch.jsonl")


def read_frame_log(f):
    path = frame_log_path(f)
    try:
        raw = statestore.no_links(path).read_bytes()
    except (OSError, statestore.StateError):
        return path, [], path.exists()
    rows = []
    for ln in raw.decode("utf-8", errors="replace").splitlines()[-FRAME_LOG_MAX:]:
        try:
            r = json.loads(ln)
        except ValueError:
            continue  # 寫到一半或壞行跳過
        if not isinstance(r, dict):
            continue
        rows.append(dict(at=r.get("at"), from_id=r.get("from_id"), from_title=r.get("from_title"), to_id=r.get("to_id"),
                         to_title=r.get("to_title"), action=r.get("action"), ok=r.get("ok"), summary=r.get("summary"),
                         body=(r.get("body") or "")[:FRAME_BODY_MAX] if isinstance(r.get("body"), str) else None,
                         run_id=r.get("run_id"), id=r.get("id")))
    return path, rows, True


def verb_frames(f, p):
    """FrameBridge 框清冊（桌面 App 的 Claude 框）：只列沒封存、72 小時內有動靜的框；8791 工單框不列（已在中間格）。
    每框附最後一則收到的交代（派工帳）。樹狀由頁面用 parent 排。"""
    path = frames_path()
    try:
        data = json.loads(statestore.no_links(path).read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, statestore.StateError) as exc:
        raise Reject("STATUS_UNREADABLE", "框清冊讀不了（%s）：%s" % (type(exc).__name__, path)) from None
    frames = data.get("frames") if isinstance(data, dict) else None
    if not isinstance(frames, list):
        raise Reject("STATUS_UNREADABLE", "框清冊格式不符：沒有 frames 陣列（%s）" % path)
    _, log, _ = read_frame_log(f)
    last_to = {}
    for r in log:
        if r.get("to_id"):
            last_to[r["to_id"]] = r
    out, hidden = [], 0
    for fr in frames:
        if not isinstance(fr, dict) or not fr.get("session_id"):
            continue
        idle = fr.get("idle_minutes")
        title = str(fr.get("title") or "")
        if fr.get("archived") or FRAME_JOB_RE.match(title) or not isinstance(idle, (int, float)) or idle > FRAME_KEEP_HOURS * 60:
            hidden += 1
            continue
        got = last_to.get(fr["session_id"])
        out.append(dict(id=fr["session_id"], link=frame_link(fr), title=title or "（沒有標題）", model=fr.get("model"), last_active=fr.get("last_active"),
                        idle_minutes=idle, state="working" if idle <= 2 else "idle", parent=fr.get("parent"),
                        cwd=fr.get("cwd"), last_order=dict(at=got["at"], from_title=got["from_title"], summary=got["summary"])
                        if got else None))
    out.sort(key=lambda x: x["idle_minutes"])
    return dict(ok=True, path=str(path), generated_at=data.get("generated_at"), stale_sec=staleness(data.get("generated_at")),
                frames=out, hidden=hidden, total=len(frames))


def verb_frame_dispatch(f, p):
    """框間派工帳（鉤子自動寫的 frame_dispatch.jsonl）：可依框 id（發出或收件）或 run_id 篩，新的在後。"""
    path, rows, exists = read_frame_log(f)
    fid, rid = p.get("id"), p.get("run_id")
    if fid:
        rows = [r for r in rows if fid in (r.get("from_id"), r.get("to_id"))]
    if rid:
        rows = [r for r in rows if r.get("run_id") == rid or rid in (r.get("body") or "")]
    limit = p.get("limit") if isinstance(p.get("limit"), int) and not isinstance(p.get("limit"), bool) else 200
    limit = max(1, min(limit, 500))
    return dict(ok=True, path=str(path), exists=exists, entries=rows[-limit:], total=len(rows))


HANDLERS = {"thread": verb_thread, "monitor": verb_monitor, "agents": verb_agents, "quota": verb_quota,
            "peek": verb_peek, "agent-launch": verb_agent_launch, "settings": verb_settings,
            "frames": verb_frames, "frame-dispatch": verb_frame_dispatch}


# ------------------------------------------------------------------ entry
def parse_stdin(verb):
    data = forge_json.read_stdin_object()
    required, optional = FIELDS[verb]
    extra = sorted(set(data) - set(required) - set(optional))
    if extra:
        raise Reject("BAD_ARG", "表外欄位：" + "、".join(extra))
    missing = [k for k in required if k not in data]
    if missing:
        raise Reject("BAD_ARG", "缺少欄位：" + "、".join(missing))
    for k, v in data.items():
        if not isinstance(v, FIELD_TYPES[k]):
            raise Reject("BAD_ARG", "欄位 %s 型別錯誤" % k)
    return data


DEV_ROOT = False  # --root（開發／測試資料樹）時為 True：開格只登記、不真的起程序


def load_forge(root=None):
    global DEV_ROOT
    if root:
        DEV_ROOT = True
        sys.path.insert(0, str(WEB))
        import dev_forge_entry
        return dev_forge_entry.point_at(root)
    import forge
    return forge


def call(f, verb, payload):
    """給測試與 dev_server 用：直接呼叫，回 (結束碼, 回覆物件)。"""
    try:
        result, code = HANDLERS[verb](f, payload), 0
    except Reject as exc:
        result, code = dict(ok=False, code=exc.code, message=exc.message, **exc.extra), 2
    except (OSError, ValueError, statestore.StateError) as exc:
        result, code = dict(ok=False, code="NOT_FOUND", message=str(exc)), 2
    except Exception as exc:  # 守住「一份 JSON」約定
        result, code = dict(ok=False, code="INTERNAL", message=type(exc).__name__ + ": " + str(exc)[:300]), 2
    return code, result


def main(argv):
    args = list(argv)
    root = None
    if args[:1] == ["--root"]:
        if len(args) < 2:
            forge_json.emit(dict(ok=False, code="BAD_ARG", message="--root 後面要接資料樹"))
            return 2
        root, args = args[1], args[2:]
    rest = [a for a in args if a != "--stdin"]
    if args.count("--stdin") != 1 or len(rest) != 1 or rest[0] not in HANDLERS:
        forge_json.emit(dict(ok=False, code="BAD_ARG", message="用法：board_api.py [--root 資料樹] <%s> --stdin"
                             % "|".join(VERBS)))
        return 2
    verb = rest[0]
    try:
        payload = parse_stdin(verb)
    except Reject as exc:
        forge_json.emit(dict(ok=False, code=exc.code, message=exc.message))
        return 2
    f = load_forge(root)
    code, result = call(f, verb, payload)
    forge_json.emit(result)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
