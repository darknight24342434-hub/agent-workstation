# -*- coding: utf-8 -*-
"""registry.json: one entry per LoRA product (GGUF). `register --sync` back-fills it from disk.

Sources scanned: <gguf_dir>/*.gguf, <runs_dir>/*/gguf/*.gguf, <side_dir>/*/*.gguf.
Label/instruction/lang follow serve_tryout.style_of() (scripts/cfg/prep_<stem>.json ...); when that finds nothing,
the same lookup is retried on the line stem (version stripped) -> label_source=cfg_line; else name -> fallback.
Fields a human set (label_source=manual, status, notes, role) survive a re-sync.
role (release, 2026-11-04): "default_tool" = the daily tool LoRA (`llmt agent` default, gateway local-tool); only one
entry holds it; "backup_tool" = the previous default kept as fallback; "" = none.
"""
import json
import re
import time
from pathlib import Path

from . import util

FIELDS = ("name", "line", "base", "gguf", "adapter", "created", "train_report", "eval_loss_first", "eval_loss_last",
          "label", "instruction", "lang", "status", "notes", "role")
STATUSES = ("active", "archived", "experimental")
ROLES = ("default_tool", "backup_tool", "")
UNIQUE_ROLES = ("default_tool",)
ZH_TMPL = "以{style}的文風，接著下面的前文續寫一段。\n\n前文：{ctx}"
EN_TMPL = "Continue the passage below in the style of {style}.\n\nPreceding text: {ctx}"
JA_TMPL = "{style}の文体で、次の文章の続きを書いてください。\n\n前文：{ctx}"
TEMPLATES = {"zh": ZH_TMPL, "en": EN_TMPL, "ja": JA_TMPL}
SIDE_LINES = {"sample_style": "sample", "asoiaf_style": "asoiaf", "fireblood_zh": "fireblood"}


# --- naming -------------------------------------------------------------------
def name_from_gguf(filename):
    """'zh_a_v2_orca-lora-f16.gguf' -> 'zh_a_v2_orca'; 'task_router_v2_orca-step50-f16.gguf' -> 'task_router_v2_orca-step50'."""
    n = Path(filename).name
    if n.endswith("-lora-f16.gguf"):
        return n[: -len("-lora-f16.gguf")]
    for suf in ("-f16.gguf", ".gguf"):
        if n.endswith(suf):
            return n[: -len(suf)]
    return n


def run_name(name):
    """Run folder that produced a product: strip a '-stepN' checkpoint suffix."""
    return re.sub(r"-step\d+$", "", name)


def line_of(name, side=None):
    if side:
        return SIDE_LINES.get(side, side)
    n = run_name(name)
    for pre in ("task_router", "tool"):
        if n == pre or n.startswith(pre + "_"):
            return pre
    m = re.match(r"^((?:zh|en|zt)_[a-z]+\d*)", n)
    if m:
        return m.group(1)
    return re.sub(r"(_v\d+)?(_orca)?$", "", n)


def lang_guess(name):
    n = name.lower()
    if n.startswith(("jp_", "ja_")):
        return "ja"
    return "en" if n.startswith("en_") or "_en_" in n or n.endswith("_en") else "zh"


def strip_parens(label):
    """The try-out page puts the label inside the prompt: no bracketed notes allowed."""
    new = re.sub(r"\s*[（(][^（）()]*[）)]\s*", "", label).strip()
    return new or label


# --- label lookup (serve_tryout.style_of + line fallback) ----------------------
def _cfg_candidates(cfg, stem):
    sd = cfg.scripts_dir
    return [sd / "cfg" / f"prep_{stem}.json", sd / "cfg" / f"prep_{stem}_sample_style.json", sd / f"cfg_{stem}.json"]


def _read_style(paths):
    for p in paths:
        if p.exists():
            try:
                c = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if "style_label" in c:
                return c["style_label"], c.get("instruction"), c.get("lang"), p
    return None


def style_of(cfg, name):
    """(label, instruction, lang, label_source, cfg_path)."""
    stem = re.sub(r"_v1$", "", re.sub(r"_orca$", "", name))          # exactly serve_tryout.style_of()
    hit = _read_style(_cfg_candidates(cfg, stem))
    src = "cfg"
    if not hit:
        stem2 = re.sub(r"_v\d+$", "", re.sub(r"_orca$", "", run_name(name)))
        if stem2 != stem:
            hit = _read_style(_cfg_candidates(cfg, stem2))
            src = "cfg_line"
    if hit:
        label, instr, lang, p = hit
        lang = lang or "zh"
        return label, instr or TEMPLATES.get(lang, ZH_TMPL), lang, src, str(p)
    lang = lang_guess(name)
    return name, TEMPLATES.get(lang, ZH_TMPL), lang, "fallback", None


# --- train report ---------------------------------------------------------------
def report_facts(report_path):
    """(created, eval_first, eval_last, base_hint) from a train_report.json, all None if unreadable."""
    try:
        r = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except Exception:
        return None, None, None, None
    ev = r.get("eval")
    if not isinstance(ev, list) or not ev:
        ev = [x for x in (r.get("logs") or r.get("log") or []) if isinstance(x, dict) and "eval_loss" in x]
    losses = [x["eval_loss"] for x in ev if isinstance(x, dict) and isinstance(x.get("eval_loss"), (int, float))]
    c = r.get("config") if isinstance(r.get("config"), dict) else {}
    base_hint = c.get("base_model") or r.get("base_path") or r.get("base")
    created = r.get("finished") or r.get("started")
    return created, (losses[0] if losses else None), (losses[-1] if losses else None), base_hint


def base_from_hint(cfg, hint, name):
    if hint:
        k = cfg.base_key_for_path(hint)
        if k:
            return k
        h = str(hint).lower()
        if "orca" in h:
            return "orca"
        if "qwen3.8-27b" in h:
            return "qwen"
    return "orca" if "_orca" in name else "qwen"


def queue_bases(cfg):
    """name -> base_hf from every scripts/cfg/queue*.json (covers products whose run folder has another name)."""
    out = {}
    for q in sorted((cfg.scripts_dir / "cfg").glob("queue*.json")):
        try:
            items = json.loads(q.read_text(encoding="utf-8"))
        except Exception:
            continue
        for it in items if isinstance(items, list) else []:
            if isinstance(it, dict) and it.get("name"):
                out[it["name"]] = {"base_hf": it.get("base_hf"), "train_cfg": it.get("train_cfg")}
    return out


# --- load / save -------------------------------------------------------------------
def load(cfg):
    d = util.read_json(cfg.registry, None)
    if d is None:
        return {"version": 1, "updated": None, "loras": []}
    return d


def save(cfg, reg):
    reg["updated"] = util.now()
    reg["loras"] = sorted(reg["loras"], key=lambda e: e["name"])
    util.write_json(cfg.registry, reg)


def by_name(reg):
    return {e["name"]: e for e in reg["loras"]}


def upsert(cfg, entry):
    """Add or update one entry (used by train). Human-set fields survive."""
    reg = load(cfg)
    cur = by_name(reg)
    old = cur.get(entry["name"])
    if old:
        entry = _merge(old, entry)
    cur[entry["name"]] = entry
    reg["loras"] = list(cur.values())
    save(cfg, reg)
    return entry


KEEP_LABEL_SOURCES = ("manual", "line_toml")


def _merge(old, new):
    out = dict(new)
    for k in ("status", "notes", "role"):
        if old.get(k):
            out[k] = old[k]
    if old.get("label_source") in KEEP_LABEL_SOURCES:  # hand-set or from the line toml: a re-sync must not undo it
        for k in ("label", "instruction", "lang", "label_source", "line", "base"):
            if k in old:
                out[k] = old[k]
    return out


# --- scan ----------------------------------------------------------------------------
def scan(cfg):
    """[(gguf_path, source, side_name_or_None)] for every LoRA GGUF on disk."""
    found = []
    if cfg.gguf_dir.is_dir():
        for p in sorted(cfg.gguf_dir.glob("*.gguf")):
            found.append((p, "gguf_dir", None))
    if cfg.runs_dir.is_dir():
        for p in sorted(cfg.runs_dir.glob("*/gguf/*.gguf")):
            found.append((p, "run_gguf", None))
    for sd in cfg.side_dirs:
        if sd.is_dir():
            side = sd.parent.name
            for p in sorted(sd.glob("*/*.gguf")):
                found.append((p, "side", side))
    return found


def is_base_model(cfg, p):
    for k in cfg.bases():
        g = cfg.base(k)["gguf"]
        if g and Path(g).resolve() == Path(p).resolve():
            return True
    return p.name.lower().startswith(("qwen", "base-model")) and "lora" not in p.name.lower()


def build_entry(cfg, path, source, side, qb):
    name = name_from_gguf(path.name)
    notes = []
    if source == "side":
        rdir = path.parent
    else:
        rdir = cfg.runs_dir / run_name(name)
    rep = rdir / "train_report.json"
    adapter = rdir / "adapter"
    created, e0, e1, hint = report_facts(rep) if rep.exists() else (None, None, None, None)
    if not rep.exists() and name in qb:
        hint = qb[name].get("base_hf")
        tc = qb[name].get("train_cfg")
        if tc:
            notes.append(f"trained by queue item '{name}' with {Path(tc).name}; no runs/{name} folder")
    if created is None:
        created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))
    base = base_from_hint(cfg, hint, name)
    line = line_of(name, side)
    label, instr, lang, lsrc, lcfg = style_of(cfg, name)
    clean = strip_parens(label)
    if clean != label:
        notes.append(f"label had a bracketed note, stripped: {label}")
        label = clean
    if base != cfg.default_base:
        status = "archived"
    elif line in ("tool", "task_router") or "-step" in name:
        status = "experimental"
    elif not rep.exists() and not re.search(r"_v\d+", name):
        status = "experimental"
    else:
        status = "active"
    return {
        "name": name, "line": line, "base": base, "gguf": str(path).replace("\\", "/"),
        "adapter": str(adapter).replace("\\", "/") if (adapter / "adapter_config.json").exists() else None,
        "created": created, "train_report": str(rep).replace("\\", "/") if rep.exists() else None,
        "eval_loss_first": e0, "eval_loss_last": e1, "label": label, "instruction": instr, "lang": lang,
        "status": status, "notes": "; ".join(notes), "label_source": lsrc, "label_cfg": lcfg, "source": source,
        "gguf_mb": round(path.stat().st_size / 2 ** 20, 1), "role": "",
    }


def sync(cfg):
    """Back-fill registry from disk. Returns (registry, summary)."""
    reg = load(cfg)
    old = by_name(reg)
    qb = queue_bases(cfg)
    new, skipped, dupes = {}, [], []
    for p, source, side in scan(cfg):
        if is_base_model(cfg, p):
            skipped.append(str(p))
            continue
        e = build_entry(cfg, p, source, side, qb)
        if e["name"] in new:
            dupes.append((e["name"], new[e["name"]]["gguf"], e["gguf"]))
            continue
        if e["name"] in old:
            e = _merge(old[e["name"]], e)
        new[e["name"]] = e
    gone = sorted(set(old) - set(new))
    moved = []
    for n in gone:  # file vanished: keep the record and every human-set field (status too), just flag it
        e = dict(old[n])
        m = moved_away(e)
        if m:  # release: archived + files_moved_to = retired on purpose; report where it went instead of "missing"
            moved.append(m)
        else:
            e.setdefault("missing_since", util.now())
        new[n] = e
    gone = [n for n in gone if n not in {m["name"] for m in moved}]
    reg["loras"] = list(new.values())
    save(cfg, reg)
    summary = {"total": len(new), "by_source": {}, "by_status": {}, "fallback": [], "cfg_line": [],
               "no_train_report": [], "skipped_base_models": skipped, "duplicates": dupes, "missing_on_disk": gone,
               "moved_away": moved}
    for e in new.values():
        summary["by_source"][e.get("source")] = summary["by_source"].get(e.get("source"), 0) + 1
        summary["by_status"][e["status"]] = summary["by_status"].get(e["status"], 0) + 1
        if e.get("label_source") == "fallback":
            summary["fallback"].append(e["name"])
        if e.get("label_source") == "cfg_line":
            summary["cfg_line"].append(e["name"])
        if not e.get("train_report"):
            summary["no_train_report"].append(e["name"])
    return reg, summary


def moved_away(e):
    """{name, files_moved_to, found, where} for an archived entry carrying files_moved_to, else None.
    found = the entry's GGUF file name exists somewhere under files_moved_to (the folder itself when no GGUF name)."""
    dest = e.get("files_moved_to")
    if not dest or e.get("status") != "archived":
        return None
    d = Path(dest)
    gname = Path(e.get("gguf") or "").name
    where = None
    if d.is_dir():
        if gname:
            hit = next((p for p in d.rglob(gname) if p.is_file()), None)
            where = str(hit).replace("\\", "/") if hit else None
        else:
            where = str(d).replace("\\", "/")
    return {"name": e["name"], "files_moved_to": dest, "found": where is not None, "where": where}


def summary_md(cfg, reg, s):
    L = [f"# registry_sync_report ({util.now()})", "",
         f"- registry: `{cfg.registry}`", f"- total LoRAs: **{s['total']}**",
         f"- by source: {json.dumps(s['by_source'], ensure_ascii=False)}",
         f"- by status: {json.dumps(s['by_status'], ensure_ascii=False)}",
         f"- label fallback (name used as label; fix with `llmt register --set <name> label=...`): {len(s['fallback'])}",
         *[f"  - {n}" for n in s["fallback"]],
         f"- label from line cfg (version stripped): {len(s['cfg_line'])}",
         *[f"  - {n}" for n in s["cfg_line"]],
         f"- no train_report: {len(s['no_train_report'])}",
         *[f"  - {n}" for n in s["no_train_report"]],
         f"- duplicates (same name, second file ignored): {len(s['duplicates'])}",
         *[f"  - {a}: kept {b}, ignored {c}" for a, b, c in s["duplicates"]],
         f"- base-model GGUFs skipped: {len(s['skipped_base_models'])}",
         f"- in registry but file missing: {len(s['missing_on_disk'])}",
         *[f"  - {n}" for n in s["missing_on_disk"]],
         f"- moved away (archived, files_moved_to): {len(s.get('moved_away', []))}",
         *[f"  - {m['name']}: {m['files_moved_to']} -> " + (f"found {m['where']}" if m["found"] else "NOT FOUND there")
           for m in s.get("moved_away", [])],
         "", "| name | line | base | status | label | label_source | eval_loss first→last | source |",
         "|---|---|---|---|---|---|---|---|"]
    for e in sorted(reg["loras"], key=lambda e: e["name"]):
        f0 = "" if e.get("eval_loss_first") is None else f"{e['eval_loss_first']:.3f}"
        f1 = "" if e.get("eval_loss_last") is None else f"{e['eval_loss_last']:.3f}"
        L.append(f"| {e['name']} | {e['line']} | {e['base']} | {e['status']} | {e['label']} | {e.get('label_source')} | "
                 f"{f0}→{f1} | {e.get('source')} |")
    return "\n".join(L) + "\n"


def set_fields(cfg, name, assigns):
    """`register --set name key=value ...`; label/instruction/lang edits become label_source=manual."""
    reg = load(cfg)
    cur = by_name(reg)
    if name not in cur:
        raise SystemExit(f"not in registry: {name}")
    e = cur[name]
    for a in assigns:
        k, sep, v = a.partition("=")
        if not sep:
            raise SystemExit(f"bad assignment (want key=value): {a}")
        if k not in FIELDS:
            raise SystemExit(f"unknown field {k}; allowed: {FIELDS}")
        if k == "status" and v not in STATUSES:
            raise SystemExit(f"status must be one of {STATUSES}")
        if k == "role":
            if v not in ROLES:
                raise SystemExit(f"role must be one of {ROLES}")
            if v in UNIQUE_ROLES:  # one holder only: the old holder loses it
                for o in reg["loras"]:
                    if o is not e and o.get("role") == v:
                        o["role"] = ""
        if k == "instruction":
            v = v.replace("\\n", "\n")
        if k == "label":
            v = strip_parens(v)
        e[k] = v
        if k in ("label", "instruction", "lang"):
            e["label_source"] = "manual"
    save(cfg, reg)
    return e


def with_role(reg, role):
    """Names holding `role`, sorted (default_tool has at most one)."""
    return sorted(e["name"] for e in reg.get("loras", []) if e.get("role") == role)


def default_tool(reg):
    """The registry's default_tool LoRA name, or None."""
    n = with_role(reg, "default_tool")
    return n[0] if n else None


def export_providers(cfg, reg):
    """[local_local] snippet for workstation LLM_Router/providers.toml. Printed only; workstation file is never edited here."""
    names = [e["name"] for e in sorted(reg["loras"], key=lambda e: e["name"])
             if e["status"] in ("active", "experimental") and e["base"] == cfg.default_base]
    models = ["local-base"] + [f"local-{n}" for n in names]
    rows, cur = [], []
    for m in models:
        cur.append(json.dumps(m, ensure_ascii=False))
        if len(cur) == 6:
            rows.append(", ".join(cur))
            cur = []
    if cur:
        rows.append(", ".join(cur))
    body = (",\n          ").join(rows)
    port = cfg.ports["tryout"]
    return (f"# generated by `llmt register --export-providers` at {util.now()} from {cfg.registry}\n"
            f"# {len(models)} models = local-base + {len(names)} LoRAs (status active/experimental, base {cfg.default_base}).\n"
            f"# Paste over the [local_local] models list by hand; keep the other keys as they are in providers.toml.\n"
            f"[local_local]\nprotocol = \"openai\"\nno_auth = true\nserver_model = \"{cfg.serve['alias']}\"\n"
            f"default_model = \"local-zh_a_v2_orca\"\nmodels = [{body}]\n"
            f"ssh_tunnel = {{ alias = \"local\", lan_hostnames = [\"198.51.100.151\"], remote_port = {port} }}\n")
