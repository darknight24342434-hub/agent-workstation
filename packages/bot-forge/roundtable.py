"""RT: Fusion roundtable transport, run-local model policy and background worker."""
from __future__ import annotations

import copy
import http.client
from contextvars import ContextVar
from types import SimpleNamespace
import json
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta
import os

import fusion_client
import statestore
import toolpath
from rt_runtime import TEXT, read_object, epoch
from run_text import TEXT as CANCEL_TEXT

TOP_MODELS = {"claude": "claude-opus-5-5", "codex": "gpt-6.1-sol"}
FABLE_MODEL = "claude-fable-5-1"
DEFAULT_RANK = [TOP_MODELS["codex"], TOP_MODELS["claude"]]
TIMEOUT = 40 * 60
CACHE_SECONDS = 600
_cache = None
_cache_at = 0
_cache_lock = threading.Lock()
_submission_run = ContextVar("roundtable_submission_run", default=None)


class SubmissionStopped(RuntimeError):
    pass


def submission_owner(run):
    return SimpleNamespace(BOTS=Path(run["_roundtable_dir"]).parent.parent / "bots")


def check_submission(run):
    """The worker's cached run may predate cancellation; always read storage."""
    import teamrun
    f = submission_owner(run)
    current = teamrun.load_run(f, run["run_id"])
    if current["status"] in teamrun.TERMINAL_STATUS or any(
            up["status"] in teamrun.TERMINAL_STATUS for up in teamrun.ancestors(f, {}, current)):
        raise SubmissionStopped(CANCEL_TEXT["terminal"])


def guarded_connection(base, run):
    """Serialize the actual HTTP send with cancel, never the long response wait."""
    class Connection(base):
        def request(self, *args, **kwargs):
            import teamrun
            original_timeout = self.timeout
            self.timeout = min(original_timeout, 10)
            try:
                check_submission(run)
                if self.sock is None:
                    self.connect()  # connection setup sends no Fusion job; outside the run lock
                with teamrun.run_lock(submission_owner(run)):
                    check_submission(run)
                    self.sock.settimeout(self.timeout)
                    return super().request(*args, **kwargs)
            finally:
                self.timeout = original_timeout
                if self.sock is not None:
                    self.sock.settimeout(original_timeout)
    return Connection


def submission_handlers(run):
    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(guarded_connection(http.client.HTTPConnection, run), req)

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(guarded_connection(http.client.HTTPSConnection, run), req,
                                context=self._context)
    return [HTTP(), HTTPS()]


def request_json(path, body=None, timeout=10):
    """No token, redirects or retries. Tests replace this transport."""
    req = urllib.request.Request(fusion_client.BASE + path,
                                 data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    run = _submission_run.get() if path == "/fusion" else None
    opener = urllib.request.build_opener(fusion_client.NoRedirect(), *(submission_handlers(run) if run else []))
    with opener.open(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def lineups(cache_path=None):
    global _cache, _cache_at
    # chief-log normally runs in a fresh CLI process; persist the TTL there too.
    if cache_path is not None:
        path = statestore.no_links(Path(cache_path))
        with statestore.FileLock(path.with_suffix(".lock")):
            try:
                cached = json.loads(path.read_bytes().decode("utf-8"))
                if (cached.get("base") == fusion_client.BASE and
                        0 <= time.time() - cached["at"] < CACHE_SECONDS and
                        isinstance(cached["value"]["lineups"], list)):
                    return cached["value"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
            value = lineups()
            statestore.atomic_write(path, json.dumps(dict(at=time.time(), base=fusion_client.BASE, value=value),
                                                     ensure_ascii=False).encode("utf-8"))
            return value
    with _cache_lock:
        if _cache is not None and time.monotonic() - _cache_at < CACHE_SECONDS:
            return copy.deepcopy(_cache)
        try:
            value = request_json("/lineups")
            rows = value["lineups"]
            if value.get("ok") is False or not isinstance(rows, list) or any(
                    not isinstance(row, dict) or not isinstance(row.get("name"), str) or
                    not isinstance(row.get("seats"), dict) for row in rows):
                raise ValueError("陣容格式不合")
            _cache = dict(lineups=rows, reason=None)
        except Exception as exc:
            _cache = dict(lineups=[], reason="讀不到圓桌陣容：" + type(exc).__name__)
        _cache_at = time.monotonic()
        return copy.deepcopy(_cache)


def ceo_options(rank, allow_fable=False):
    rank = rank if isinstance(rank, list) else []
    result = []
    for model in rank + DEFAULT_RANK:
        if model in DEFAULT_RANK and model not in result:
            result.append(model)
    if allow_fable:
        result.append(FABLE_MODEL)
    return result


def engine_for(model):
    return "codex" if model == TOP_MODELS["codex"] else "claude"


def parse_final(final):
    """Find the terminal JSON object (fenced or plain), never execute model text."""
    defaults = dict(plan="圓桌未提供可解析的計畫，請 CEO 重新分析。", groups=[],
                    ceo_rank=list(DEFAULT_RANK), team_models=[])
    try:
        tail = re.sub(r"\s*```\s*$", "", final).rstrip()
        decoder = json.JSONDecoder()
        value = None
        for match in re.finditer(r"\{", tail):
            try:
                candidate, end = decoder.raw_decode(tail[match.start():])
                if match.start() + end == len(tail) and isinstance(candidate, dict):
                    value = candidate
                    break
            except ValueError:
                continue
        if value is None or not isinstance(value.get("plan"), str) or not value["plan"].strip() or any(
                not isinstance(value.get(k), list) for k in ("groups", "ceo_rank", "team_models")):
            raise ValueError("結論末尾沒有完整的計畫 JSON")
        value = {k: value[k] for k in defaults}
        value["ceo_rank"] = ceo_options(value["ceo_rank"])
        return value, None
    except (ValueError, TypeError) as exc:
        return defaults, str(exc)


def result_path(run):
    return statestore.no_links(Path(run["_roundtable_dir"]) / "roundtable.json")


def find_record(run, response, prompt, started, ended):
    """Match real Fusion archives by time window and identity, never trust response paths."""
    config = Path(os.environ.get("FUSION_CONFIG_PATH") or
                  (Path(run["_roundtable_dir"]).parents[1].parent / "Project.Fusion" / "fusion.config.json"))
    root_value = read_object(config).get("recordsRoot")
    tolerance = 120  # archive folder names have minute resolution
    search = dict(config_path=str(config), records_root=root_value or TEXT["missing_record"],
                  started_at=started, ended_at=ended, tolerance_seconds=tolerance,
                  session_id=response.get("sessionId"), months=[], candidates=[], matches=[])
    if not isinstance(root_value, str) or not root_value.strip():
        search["reason"] = "Fusion 設定沒有 recordsRoot"
        return TEXT["missing_record"], search
    root = Path(root_value)
    if not root.is_absolute():
        root = config.parent / root
    lo, hi = started - tolerance, ended + tolerance
    cursor = datetime.fromtimestamp(lo).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while cursor.timestamp() <= hi:
        search["months"].append(cursor.strftime("%Y-%m"))
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
    try:
        for month in search["months"]:
            folder = statestore.no_links(root / month)
            if not folder.is_dir():
                continue
            for directory in folder.iterdir():
                directory = statestore.no_links(directory)
                if not directory.is_dir():
                    continue
                raw = read_object(directory / "原始資料.json")
                at = epoch(raw.get("startedAt"))
                if at is None:
                    try:
                        at = datetime.strptime(directory.name[:15], "%Y-%m-%d_%H%M").timestamp()
                    except ValueError:
                        continue
                if not lo <= at <= hi:
                    continue
                search["candidates"].append(str(directory))
                session = response.get("sessionId")
                if ((session and raw.get("sessionId") == session) or
                        (raw.get("prompt") == prompt and raw.get("final") == response.get("final") and
                         (not session or not raw.get("sessionId")))):
                    search["matches"].append(str(directory))
        if len(search["matches"]) == 1:
            return search["matches"][0], search
        search["reason"] = "符合的紀錄不唯一" if search["matches"] else "時間窗與會議內容查無符合紀錄"
    except (OSError, statestore.StateError) as exc:
        search["reason"] = type(exc).__name__ + "：" + str(exc)
    return TEXT["missing_record"], search


def run_roundtable(run, lineup_name):
    """Single POST. Persist the full response including failed judge evidence."""
    path = result_path(run)
    started = time.time()
    record = dict(run_id=run["run_id"], lineup=lineup_name, ok=False, fusion_record_path=TEXT["missing_record"])
    response, prompt = {}, ""
    try:
        check_submission(run)
        catalog = lineups(Path(run["_roundtable_dir"]).parent / "_chief" / "lineups_cache.json")
        lineup = next((r for r in catalog["lineups"] if r["name"] == lineup_name), None)
        if lineup is None:
            raise ValueError(catalog["reason"] or "查無陣容：" + lineup_name)
        seats = {p: s for p, s in lineup["seats"].items() if isinstance(s, dict) and s.get("enabled") is True}
        if not seats or any(not isinstance(s.get("model"), str) or not s["model"] for s in seats.values()):
            raise ValueError("陣容沒有可用的啟用席")
        prompt = (run["request"] + "\n\n請以中文討論Operator需求，提出怎麼做、需要哪幾隊、CEO 候選排名與各隊模型及理由。\n"
                  "可派隊伍（teams.json）：\n" + json.dumps(run["_roundtable_teams"], ensure_ascii=False) +
                  "\nCEO 與隊伍候選最高模型：" + json.dumps(TOP_MODELS, ensure_ascii=False) +
                  "\n裁判結論末尾必須輸出完整 JSON：" +
                  '{"plan":"計畫摘要","groups":["team:video"],"ceo_rank":' +
                  json.dumps(DEFAULT_RANK) + ',"team_models":[{"team":"team:video","engine":"codex",' +
                  '"model":"' + TOP_MODELS["codex"] + '","why":"理由"}]}')
        body = dict(prompt=prompt, providers=list(seats), models={p: s["model"] for p, s in seats.items()},
                    judge=lineup["judge"], webSearch=lineup["webSearch"], timeoutMs=TIMEOUT * 1000)
        record["request"] = body
        check_submission(run)
        token = _submission_run.set(run)
        try:
            response = request_json("/fusion", body, TIMEOUT)
        finally:
            _submission_run.reset(token)
        record["response"] = response
        if not isinstance(response, dict) or response.get("judgeFailed") or not isinstance(response.get("final"), str) or not response["final"].strip():
            raise ValueError("圓桌裁判失敗或沒有結論")
        conclusion, parse_error = parse_final(response["final"])
        record.update(ok=True, summary=conclusion["plan"], conclusion=conclusion, parse_error=parse_error)
    except SubmissionStopped:
        return dict(record, cancelled=True, ignore_result=True)
    except Exception as exc:
        record["error"] = type(exc).__name__ + "：" + str(exc)[:500]
    record["fusion_record_path"], record["fusion_record_search"] = find_record(
        run, response if isinstance(response, dict) else {}, prompt, started, time.time())
    statestore.atomic_write(path, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return record


def spawn(f, run_id):
    if hasattr(f, "roundtable_spawn"):
        return f.roundtable_spawn(f, run_id)
    subprocess.Popen([str(toolpath.resolve("python")), str(Path(__file__).resolve()),
                      "--root", str(f.BOTS.parent), "--run", run_id],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), cwd=str(Path(__file__).parent))


if __name__ == "__main__":
    import argparse
    import forge
    import teamrun
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--run", required=True)
    args = parser.parse_args()
    forge.BOTS = Path(args.root) / "bots"
    run = teamrun.load_run(forge, args.run)
    run_roundtable(run, run["lineup"])
