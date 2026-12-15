# -*- coding: utf-8 -*-
"""llmt blind: one blind A/B tool (replaces blind_gen_local / local_blind_gen / blind_gen_v5 / build_blind).

blind.toml:
    name = "sample_check"                 # internal name; pages show only the neutral id page_id(name), e.g. "B-3F9A1C"
    base = "orca"                      # base key in llmt.toml, or give base_gguf = "<workspace>/.../x.gguf"
    port = 8104                        # optional, default llmt.toml [ports].eval
    out_dir = "eval/blind/sample_check"   # optional, default <root>/eval/blind/<name>
    max_tokens = 1400
    temperature = 0.8
    top_p = 0.9
    repeat_penalty = 1.05
    rate_endpoint = "http://127.0.0.1:8099"   # where rate.html posts (workstation browser -> collector)
    lora = ["zh_sample_v1_orca"]          # registry names or GGUF paths; or [[lora]] name=..., alias="sample"
    [[questions]]
    id = 1
    type = "scifi"
    prompt = "..."
    seed = 6101

gen   -> <out_dir>/outputs.json  {"<group>_<qid>": {text, finish, tokens, sec}}  (text never printed or logged)
build -> blind.html (A/B shuffled, no identities), key.html, key.json, rate.html, questions.json
serve-rate -> 127.0.0.1:<rate port>; POST /rate, GET /state, GET /ping, POST /mixlog; writes ratings.jsonl and
              preferences.jsonl (question_id, prompt, chosen, rejected, chosen_model, rejected_model, rater, ts)
"""
import html
import json
import random
import re
import subprocess
import threading
import time
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import registry, util

LABELS = "ABCDEFGH"


# --- config ------------------------------------------------------------------------
def load_blind(path):
    with open(path, "rb") as f:
        b = tomllib.load(f)
    if not b.get("name"):
        raise SystemExit("blind toml: 'name' is required")
    qs = b.get("questions") or []
    if not qs:
        raise SystemExit("blind toml: at least one [[questions]] is required")
    for q in qs:
        for k in ("id", "prompt"):
            if k not in q:
                raise SystemExit(f"blind toml: question missing '{k}': {q}")
        q.setdefault("type", "")
        q.setdefault("seed", 1000 + int(q["id"]))
    loras = []
    for x in b.get("lora", []):
        loras.append({"name": x, "alias": None} if isinstance(x, str) else {"name": x["name"], "alias": x.get("alias")})
    b["lora"] = loras
    b["_path"] = str(path)
    return b


def groups_of(b):
    """['base', <alias or name>...]; include_base = false (release: old LoRA vs new LoRA) drops the base group."""
    loras = [l["alias"] or Path(l["name"]).name.replace("-lora-f16.gguf", "") for l in b["lora"]]
    return ([b.get("base_group", "base")] if b.get("include_base", True) else []) + loras


def out_dir_of(cfg, b, override=None):
    if override:
        return Path(override)
    if b.get("out_dir"):
        return cfg.p(b["out_dir"]) if cfg else Path(b["out_dir"])
    return neutral_dir(cfg.root / "eval" / "blind", b)


# --- gen (GPU) ------------------------------------------------------------------------
def _post(base, path, body, timeout=1800):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))


def _get(base, path, timeout=30):
    return json.loads(urllib.request.urlopen(base + path, timeout=timeout).read().decode("utf-8"))


def request_for(b, q):
    """(path, body) for one sample. format="chat" (default): /v1/chat/completions with the prompt as the user turn.
    format="raw": /completion with the prompt as plain text to continue — for LoRAs trained on raw text
    (sample_style / fireblood_zh: book title + chapter header + passage), base and LoRA get the same raw prompt."""
    common = {"temperature": float(b.get("temperature", 0.8)), "top_p": float(b.get("top_p", 0.9)),
              "repeat_penalty": float(b.get("repeat_penalty", 1.05)), "seed": int(q["seed"])}
    if b.get("format", "chat") == "raw":
        return "/completion", {"prompt": q["prompt"], "n_predict": int(b.get("max_tokens", 1200)), "cache_prompt": False,
                               **common}
    return "/v1/chat/completions", {"messages": [{"role": "user", "content": q["prompt"]}],
                                    "max_tokens": int(b.get("max_tokens", 1200)),
                                    "chat_template_kwargs": {"enable_thinking": False}, **common}


def parse_response(b, r):
    """(text, finish, completion tokens); finish is "length" when the token limit cut the sample."""
    if b.get("format", "chat") == "raw":
        limit = r.get("stop_type") == "limit" or bool(r.get("stopped_limit"))
        return r.get("content", ""), ("length" if limit else "stop"), r.get("tokens_predicted")
    ch = r["choices"][0]
    return ch["message"]["content"], ch.get("finish_reason"), r.get("usage", {}).get("completion_tokens")


def gen_cmd(cfg, b):
    reg = registry.by_name(registry.load(cfg))
    paths = []
    for l in b["lora"]:
        if l["name"] in reg:
            paths.append(reg[l["name"]]["gguf"])
        elif Path(l["name"]).exists():
            paths.append(l["name"])
        else:
            raise SystemExit(f"LoRA not in registry and not a file: {l['name']}")
    base = cfg.base(b.get("base", cfg.default_base))
    gguf = b.get("base_gguf") or str(base["gguf"])
    server = b.get("llama_server") or str(base["llama_server"])
    port = int(b.get("port") or cfg.ports["eval"])
    cmd = [server, "-m", gguf]
    if paths:
        cmd += ["--lora", ",".join(str(Path(p)) for p in paths), "--lora-init-without-apply"]
    cmd += ["--host", "127.0.0.1", "--port", str(port), "-ngl", "99", "-c", "8192", "-np", "1", "-fa", "on", "--jinja",
            "--chat-template-kwargs", '{"enable_thinking":false}']
    return cmd, port, len(paths)


def gen(cfg, b, out_dir=None):
    out = out_dir_of(cfg, b, out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cmd, port, n = gen_cmd(cfg, b)
    url = f"http://127.0.0.1:{port}"
    log = open(cfg.logs_dir / f"blind_{port}_{b['name']}.log", "wb")
    proc = subprocess.Popen([str(c) for c in cmd], stdout=log, stderr=subprocess.STDOUT, creationflags=util.NOWIN)
    res = {}
    try:
        for _ in range(300):
            try:
                if _get(url, "/health", 5).get("status") == "ok":
                    break
            except Exception:
                pass
            time.sleep(3)
        ids = _get(url, "/lora-adapters") if n else []
        assert len(ids) == n, f"server loaded {len(ids)} adapters, expected {n}"
        gs = groups_of(b)
        off = 1 if b.get("include_base", True) else 0   # group gi uses adapter gi - off (base group: none)
        for gi, g in enumerate(gs):
            if n:
                _post(url, "/lora-adapters", [{"id": i, "scale": 1.0 if i == gi - off else 0.0} for i in range(n)], 60)
            for q in b["questions"]:
                t0 = time.time()
                path, body = request_for(b, q)
                text, finish, tokens = parse_response(b, _post(url, path, body))
                res[f"{g}_{q['id']}"] = {"text": text, "finish": finish, "tokens": tokens, "sec": round(time.time() - t0, 1)}
                util.write_json(out / "outputs.json", res)
    finally:
        proc.kill()
        log.close()
    print(f"outputs: {len(res)} samples ({len(groups_of(b))} groups x {len(b['questions'])} questions) -> {out / 'outputs.json'}")
    return out / "outputs.json"


# --- build (CPU) -----------------------------------------------------------------------
CSS = ("body{font-family:'Noto Serif TC','Microsoft JhengHei',serif;max-width:1100px;margin:24px auto;padding:0 16px;"
       "line-height:1.9;background:#faf8f5;color:#222}h2{border-bottom:2px solid #888;margin-top:48px}"
       ".c{background:#fff;border:1px solid #ddd;border-radius:8px;padding:12px 18px;margin:14px 0}"
       ".h{font-weight:700;color:#555}.t{white-space:pre-wrap}"
       ".p{background:#eef2f6;border-radius:8px;padding:10px 16px;font-size:14px;color:#345;white-space:pre-wrap}"
       "table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:4px 10px}"
       ".rw{display:flex;gap:8px;align-items:center;margin:10px 0;padding:10px 12px;background:#f1ede6;border-radius:8px}"
       ".rw button{font:inherit;font-size:14px;cursor:pointer;border:1px solid #999;background:#fff;border-radius:6px;padding:3px 12px}"
       ".rw button.on{background:#2e7d32;color:#fff;border-color:#2e7d32}.rw button.on-skip{background:#616161;color:#fff}"
       ".rw .st{margin-left:auto;font-size:14px}.st.ok{color:#2e7d32}.st.bad{color:#d00;font-weight:700}"
       "#bar{position:sticky;top:0;background:#222;color:#fff;padding:8px 16px;border-radius:0 0 8px 8px}#bar b{color:#ffd54f}")

RATE_JS = """<script>
(function(){
var EP=(location.protocol.indexOf('http')===0)?'':__EP__,PAGE=__PAGE__,TOTAL=__TOTAL__,S={};
function paint(q){var s=S[q]||{};document.querySelectorAll('.rw[data-q="'+q+'"] button').forEach(function(b){
 b.className='';if(b.dataset.c&&s.choice===b.dataset.c)b.className='on';if(b.dataset.skip&&s.skip)b.className='on-skip';});}
function bar(){var n=0;for(var q in S)if(S[q].choice||S[q].skip)n++;document.getElementById('cnt').textContent=n;}
function send(q){var s=S[q],el=document.querySelector('.rw[data-q="'+q+'"] .st');
 fetch(EP+'/rate',{method:'POST',headers:{'Content-Type':'text/plain;charset=utf-8'},
  body:JSON.stringify({page:PAGE,q:q,choice:s.choice||null,skip:!!s.skip,ts:new Date().toISOString()})})
 .then(function(r){if(!r.ok)throw 0;el.textContent='\\u5df2\\u5b58';el.className='st ok';})
 .catch(function(){el.textContent='\\u672a\\u5b58\\uff088099 \\u6c92\\u958b\\uff09';el.className='st bad';});paint(q);bar();}
document.addEventListener('click',function(ev){var b=ev.target.closest('.rw button');if(!b)return;
 var q=parseInt(b.closest('.rw').dataset.q,10),s=S[q]||(S[q]={choice:null,skip:false});
 if(b.dataset.skip){s.skip=!s.skip;if(s.skip)s.choice=null;}else{s.choice=(s.choice===b.dataset.c)?null:b.dataset.c;s.skip=false;}
 send(q);});
fetch(EP+'/state?page='+encodeURIComponent(PAGE)).then(function(r){return r.json();}).then(function(d){
 for(var q in d){S[q]={choice:d[q].choice||null,skip:!!d[q].skip};paint(q);}bar();}).catch(function(){});
})();
</script>"""


def page_id(name):
    """Neutral page id shown to the rater: no author, line or LoRA name on blind/rate pages (REVIEW_01 item 1)."""
    import hashlib
    return "B-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:6].upper()


def neutral_dir(base_dir, b):
    """<base_dir>/<page_id>: folder names must not reveal the author or LoRA either (11-03 Fable ruling)."""
    return Path(base_dir) / page_id(b["name"])


def update_index(base_dir, b, out_dir):
    """<base_dir>/index.json: page_id -> real name/title/LoRAs (the maintainer never opens it; raters never see it)."""
    p = Path(base_dir) / "index.json"
    idx = util.read_json(p, {}) or {}
    idx[page_id(b["name"])] = {"name": b["name"], "title": b.get("title"), "loras": [l["name"] for l in b["lora"]],
                               "dir": Path(out_dir).name, "updated": util.now()}
    util.write_json(p, dict(sorted(idx.items())))
    return p


def assign(b, groups):
    """Deterministic per-question shuffle: {qid: {label: group}}."""
    rng = random.Random("llmt-blind-" + b["name"])
    m = {}
    for q in b["questions"]:
        order = list(groups)
        rng.shuffle(order)
        m[int(q["id"])] = dict(zip(LABELS, order))
    return m


def secrets_of(b, groups, extra=()):
    """Strings that must never appear on blind.html / rate.html: set name, title, LoRA names, aliases, extra labels."""
    xs = {b["name"], b.get("title") or ""} | {l["name"] for l in b["lora"]} | {l["alias"] or "" for l in b["lora"]}
    xs |= {g for g in groups if g != b.get("base_group", "base")}
    xs |= set(extra or ())
    return sorted(x for x in xs if x and len(x) >= 2)


def leaks(text, secrets):
    """CJK secrets: plain substring. ASCII secrets (aliases like "ad", names like "zh_lx"): whole-word only, so CSS
    "padding" does not count as alias "ad" (11-03: false positive stopped the jp_akutagawa_dazai pages)."""
    out = []
    for x in secrets:
        if x.isascii():
            if re.search(r"(?<![A-Za-z0-9_])" + re.escape(x) + r"(?![A-Za-z0-9_])", text):
                out.append(x)
        elif x in text:
            out.append(x)
    return out


def build(b, outputs_path, out_dir, groups=None, forbid=()):
    """forbid: extra strings (registry labels, line names of the LoRAs) that must not show on the rater pages."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    res = json.loads(Path(outputs_path).read_text(encoding="utf-8"))
    groups = groups or groups_of(b)
    missing = [f"{g}_{q['id']}" for g in groups for q in b["questions"] if f"{g}_{q['id']}" not in res]
    if missing:
        raise SystemExit(f"outputs.json lacks {len(missing)} samples, e.g. {missing[:4]}")
    mp = assign(b, groups)
    pid = page_id(b["name"])
    title = html.escape(f"盲比 {pid}")  # b["title"] may name the author: it goes to key.html only
    n = len(b["questions"])
    head = (f"<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'><title>{title}</title>"
            f"<style>{CSS}</style></head><body>")
    intro = (f"<h1>{title}（{n} 題，每題 {'/'.join(LABELS[:len(groups)])} 隨機）</h1>"
             "<p>只看內文與字數。感官品質由maintainer裁定。</p>")
    masked = {}
    blind_parts, rate_parts = [head, intro], [head.replace("</title>", "（評分）</title>"),
                                              f"<div id='bar'>已評 <b id='cnt'>0</b> / {n}｜點選即存，再點一次取消</div>", intro]
    for q in b["questions"]:
        qid = int(q["id"])
        sec = [f"<h2>第 {qid} 題（{html.escape(str(q.get('type', '')))}）</h2>", f"<div class='p'>{html.escape(q['prompt'])}</div>"]
        for lab, g in mp[qid].items():
            t = res[f"{g}_{qid}"]["text"] or ""
            for m in b.get("mask") or ():  # explicit per-set mask: a sample that names the author (e.g. the base
                c = t.count(m)             # breaking character) is shown with 〇〇; outputs.json keeps the original
                if c:
                    masked[f"{g}_{qid}"] = masked.get(f"{g}_{qid}", 0) + c
                    t = t.replace(m, "〇" * len(m))
            sec.append(f"<div class='c'><div class='h'>{lab}（字數 {len(t)}）</div><div class='t'>{html.escape(t)}</div></div>")
        blind_parts += sec
        btns = "".join(f"<button data-c='{lab}'>{lab} 較好</button>" for lab in mp[qid])
        rate_parts += sec + [f"<div class='rw' data-q='{qid}'>{btns}<button data-skip='1'>跳過</button><span class='st'></span></div>"]
    footer = f"<p class='p'>{html.escape(b['footer'])}</p>" if b.get("footer") else ""
    if footer:  # e.g. "兩篇皆至長度上限截止" for raw-continuation sets (scanned for leaks like everything else)
        blind_parts.append(footer)
        rate_parts.append(footer)
    blind_parts.append("</body></html>")
    js = (RATE_JS.replace("__EP__", json.dumps(b.get("rate_endpoint", "http://127.0.0.1:8099")))
          .replace("__PAGE__", json.dumps(pid)).replace("__TOTAL__", str(n)))
    rate_parts += [js, "</body></html>"]
    blind_html, rate_html = "\n".join(blind_parts), "\n".join(rate_parts)
    secrets = secrets_of(b, groups, forbid)
    bad = sorted(set(leaks(blind_html, secrets) + leaks(rate_html, secrets)))
    if bad:
        raise SystemExit(f"blind pages would reveal identities {bad}; fix titles/questions (nothing written)")
    util.write_text(out / "blind.html", blind_html)
    util.write_text(out / "rate.html", rate_html)
    k = [head.replace("</title>", "（對照表）</title>"), f"<h1>對照表（評完再看）：{html.escape(b['name'])} {html.escape(b.get('title') or '')}</h1><table><tr><th>題</th><th>類型</th>"
         + "".join(f"<th>{lab}</th>" for lab in LABELS[:len(groups)]) + "</tr>"]
    for q in b["questions"]:
        qid = int(q["id"])
        k.append(f"<tr><td>{qid}</td><td>{html.escape(str(q.get('type', '')))}</td>"
                 + "".join(f"<td>{html.escape(g)}</td>" for g in mp[qid].values()) + "</tr>")
    k.append("</table></body></html>")
    util.write_text(out / "key.html", "\n".join(k))
    util.write_json(out / "key.json", {"page": pid, "name": b["name"], "title": b.get("title"), "groups": groups,
                                       "loras": [l["name"] for l in b["lora"]], "map": {str(q): m for q, m in mp.items()},
                                       "masked": masked, "mask": list(b.get("mask") or []),
                                       "format": b.get("format", "chat"), "footer": b.get("footer") or ""})
    util.write_json(out / "questions.json", b["questions"])
    if Path(outputs_path).resolve() != (out / "outputs.json").resolve():
        util.write_json(out / "outputs.json", res)
    print(f"built {n} questions x {len(groups)} groups -> {out} (blind.html, rate.html, key.html, key.json)")
    return out


# --- rating collector -----------------------------------------------------------------------
class RateStore:
    """Pages = blind dirs holding key.json + questions.json + outputs.json."""

    def __init__(self, dirs, mixlog=None, legacy_dir=None):
        self.pages = {}
        for d in dirs:
            d = Path(d)
            k = util.read_json(d / "key.json")
            if k:
                self.pages[k["page"]] = d
        # legacy_dir: the 10-25 SynthV4 rate_server folder (pages blind_v4 / blind_v5 ...). Records for pages we do not
        # own go, unchanged, to <legacy_dir>/ratings.jsonl so the old pages keep working when this server takes 8099.
        self.legacy = Path(legacy_dir) if legacy_dir else None
        if mixlog is None and self.legacy is not None:
            mixlog = self.legacy / "tryout_mix.jsonl"
        self.mixlog = Path(mixlog) if mixlog else None
        self.static_root = None  # set by serve_rate(static_root=...)
        self.lock = threading.Lock()

    def refresh(self):
        """With a static_root, pick up new <root>/B-* folders on every request (no restart after a new blind set)."""
        if self.static_root is None:
            return
        for d in self.static_root.glob("B-*"):
            if d.name not in self.pages and (d / "key.json").is_file():
                k = util.read_json(d / "key.json")
                if k and k.get("page"):
                    self.pages[k["page"]] = d

    def legacy_latest(self, page):
        p = self.legacy / "ratings.jsonl" if self.legacy else None
        d = {}
        if p and p.exists():
            for ln in p.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("page") == page:
                    d[r.get("q")] = r
        return d

    def legacy_add(self, rec):
        with self.lock:
            with open(self.legacy / "ratings.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def legacy_export(self):
        """Run the old server's own build_prefs() (its paths are module-relative), like its GET /export did."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("legacy_rate_server", self.legacy / "rate_server.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with self.lock:
            return len(mod.build_prefs()), mod.PREFS

    def ratings(self, page):
        p = self.pages[page] / "ratings.jsonl"
        if not p.exists():
            return []
        out = []
        for ln in p.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out

    def latest(self, page):
        d = {}
        for r in self.ratings(page):
            d[int(r["q"])] = r
        return d

    def add(self, rec):
        page = rec.get("page")
        if not isinstance(rec.get("q"), int):
            raise ValueError("q must be int")
        if page not in self.pages:
            if self.legacy is not None and page:
                self.legacy_add(rec)
                return 0
            raise ValueError(f"unknown page {page}")
        with self.lock:
            with open(self.pages[page] / "ratings.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            return self.export(page)

    def export(self, page):
        d = self.pages[page]
        key = util.read_json(d / "key.json")
        qs = {int(q["id"]): q for q in util.read_json(d / "questions.json", [])}
        res = util.read_json(d / "outputs.json", {})
        rows = []
        for q, r in sorted(self.latest(page).items()):
            ch = r.get("choice")
            m = key["map"].get(str(q))
            if r.get("skip") or not ch or not m or ch not in m:
                continue
            for lab, g in m.items():
                if lab == ch:
                    continue
                rows.append({"question_id": q, "prompt": qs.get(q, {}).get("prompt"),
                             "chosen": res.get(f"{m[ch]}_{q}", {}).get("text"),
                             "rejected": res.get(f"{g}_{q}", {}).get("text"),
                             "chosen_model": m[ch], "rejected_model": g, "rater": "maintainer", "ts": r.get("ts")})
        with open(d / "preferences.jsonl", "w", encoding="utf-8", newline="\n") as f:
            for x in rows:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        return len(rows)


def make_handler(store):
    class H(BaseHTTPRequestHandler):
        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self._send(204, {})

        def _body(self):
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_POST(self):
            store.refresh()
            path = urlparse(self.path).path
            try:
                d = self._body()
                if not isinstance(d, dict):
                    raise ValueError("bad payload")
            except Exception as e:
                return self._send(400, {"error": str(e)})
            if path == "/mixlog" and store.mixlog:
                with store.lock:
                    store.mixlog.parent.mkdir(parents=True, exist_ok=True)
                    with open(store.mixlog, "a", encoding="utf-8", newline="\n") as f:
                        f.write(json.dumps(d, ensure_ascii=False) + "\n")
                return self._send(200, {"ok": True})
            if path != "/rate":
                return self._send(404, {"error": "not found"})
            try:
                n = store.add(d)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            self._send(200, {"ok": True, "pairs": n})

        def do_GET(self):
            store.refresh()
            u = urlparse(self.path)
            if u.path == "/progress":  # {page: answered questions} for every page, for the maintainer's list
                with store.lock:
                    return self._send(200, {p: sum(1 for r in store.latest(p).values() if r.get("choice") or r.get("skip"))
                                            for p in sorted(store.pages)})
            if u.path == "/ping":
                return self._send(200, {"ok": True, "pages": sorted(store.pages),
                                        "legacy": str(store.legacy) if store.legacy else None})
            if u.path == "/state":
                page = parse_qs(u.query).get("page", [None])[0]
                if page not in store.pages:
                    if store.legacy is not None and page:
                        return self._send(200, {str(q): r for q, r in store.legacy_latest(page).items()})
                    return self._send(200, {})
                with store.lock:
                    return self._send(200, {str(q): r for q, r in store.latest(page).items()})
            if u.path == "/export" and store.legacy is not None:
                try:
                    n, path = store.legacy_export()
                except Exception as e:
                    return self._send(500, {"error": str(e)})
                return self._send(200, {"ok": True, "pairs": n, "file": path,
                                        "fields": ["prompt_id", "chosen_model", "rejected_model", "source"]})
            f = static_file(store, u.path)
            if f is not None:
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            self._send(404, {"error": "not found"})

        def log_message(self, *a):
            pass
    return H


STATIC_FILES = ("blind.html", "rate.html")      # per page folder; key.*, outputs.json, ratings never served
STATIC_ROOT_FILES = ("README_for_maintainer.html",)
# release (11-03): neutral agent pages (success tables, published trial reports) under <agent_root>:
#   /agent/<name>.html and /agent/trials/<name>.html only; names are single path segments ending in .html.
AGENT_NAME = re.compile(r'^(?!\.)[^/\\:*?"<>|]+\.html$')


def static_file(store, url_path):
    """Allow-listed pages only: /<page_id>/blind.html|rate.html and /README_for_maintainer.html under store.static_root.
    Answers/keys (key.html, key.json, outputs.json, index.json, ratings, preferences) are never served."""
    root = store.static_root
    parts = [urllib.parse.unquote(p) for p in url_path.split("/") if p]
    agent_root = getattr(store, "agent_root", None)
    if agent_root is not None and parts and parts[0] == "agent":
        sub = parts[1:]
        if len(sub) == 1 and AGENT_NAME.match(sub[0]):
            f = agent_root / sub[0]
        elif len(sub) == 2 and sub[0] == "trials" and AGENT_NAME.match(sub[1]):
            f = agent_root / "trials" / sub[1]
        else:
            return None
        return f if f.is_file() else None
    if root is None:
        return None
    if len(parts) == 1 and parts[0] in STATIC_ROOT_FILES:
        f = root / parts[0]
    elif len(parts) == 2 and parts[0] in store.pages and parts[1] in STATIC_FILES:
        f = store.pages[parts[0]] / parts[1]
    else:
        return None
    return f if f.is_file() else None


def serve_rate(dirs, port, mixlog=None, host="127.0.0.1", legacy_dir=None, static_root=None, agent_root=None):
    """host 0.0.0.0 + static_root: also serve the blind pages over HTTP to the LAN (same-origin POSTs).
    agent_root: also serve /agent/*.html and /agent/trials/*.html from that folder (release success tables)."""
    store = RateStore(dirs, mixlog, legacy_dir)
    store.static_root = Path(static_root) if static_root else None
    store.agent_root = Path(agent_root) if agent_root else None
    if not store.pages:
        raise SystemExit(f"no blind dirs with key.json among {list(map(str, dirs))}")
    srv = ThreadingHTTPServer((host, int(port)), make_handler(store))
    print(f"rate collector on http://{host}:{port} pages={sorted(store.pages)} static={store.static_root}")
    return srv


def rebuild_dir(out_dir, forbid=(), footer=None):
    """Re-render blind/rate/key pages in place from key.json + questions.json + outputs.json (same shuffle: it is
    seeded by the set name). Used when the page template changes."""
    out = Path(out_dir)
    k = util.read_json(out / "key.json")
    groups = k["groups"]
    loras = k.get("loras") or []
    b = {"name": k["name"], "title": k.get("title"), "questions": util.read_json(out / "questions.json"),
         "lora": [{"name": n, "alias": a} for n, a in zip(loras, groups[1:])], "base_group": groups[0],
         "mask": k.get("mask") or [], "format": k.get("format", "chat"), "footer": footer or k.get("footer") or ""}
    old = k["map"]
    build(b, out / "outputs.json", out, groups=groups, forbid=forbid)
    if util.read_json(out / "key.json")["map"] != old:
        raise SystemExit(f"{out}: A/B assignment changed on rebuild")
    return b
