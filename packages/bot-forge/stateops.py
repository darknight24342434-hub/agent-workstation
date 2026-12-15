"""State target implementations. Called only while the store locks are held."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from datetime import date
from pathlib import Path

import statestore as store
import runner_config

ACTIONS = {
    "memory": {"write", "forget"},
    "routine": {"create", "update", "pause", "resume", "delete"},
    "workflow": {"write", "delete"},
    "profile": {"set"},
    "settings": {"set"},
    "channel": {"disconnect"},
    "project": {"create", "join", "leave"},
    "avatar": {"set", "clear"},
}
FIELDS = {
    "memory": {"fact", "tier", "scope", "project", "until"},
    "routine": {"name", "prompt", "schedule", "trigger", "object_id"},
    "workflow": {"name", "description", "body", "object_id"},
    "profile": {"name", "description"},
    "settings": {"hidden_from_sidebar", "notify_on_updates"},
    "channel": {"platform"},
    "project": {"project", "path"},
    "avatar": {"path"},
}


def required(params, *keys):
    for key in keys:
        if not isinstance(params.get(key), str) or not params[key].strip():
            raise store.StateError("MISSING_PARAM: --" + key.replace("_", "-"))


def identifier(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", value or ""):
        raise store.StateError("BAD_ID: %s" % value)
    return value


def model_allowed(talk_path, engine, model):
    # Import the actual module; do not duplicate its model table.
    spec = importlib.util.spec_from_file_location("_botforge_talk_models", talk_path)
    module = importlib.util.module_from_spec(spec)
    # Import the canonical table without writing bytecode outside this job.
    previous = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    if engine not in module.MODEL_ALLOWLIST:
        raise store.StateError("BAD_ENGINE: %s" % engine)
    if model not in module.MODEL_ALLOWLIST[engine]:
        raise store.StateError("BAD_MODEL: %s/%s" % (engine, model))


def save_profile(forge, tx, bid, profile):
    profile["updated_at"] = forge.now().isoformat(timespec="microseconds")
    tx.json(forge.bot_dir(bid) / "profile.json", profile)


def update(forge, tx, bid, params):
    profile = forge.load_bot(bid)
    if not params:
        raise store.StateError("NO_CHANGES: provide a field")
    if set(params) - {"name", "role", "model", "engine", "box", "description"}:
        raise store.StateError("BAD_PARAM")
    required(params, *params.keys())
    candidate = dict(profile, **params)
    if "engine" in params or "model" in params:
        model_allowed(forge.TALK, candidate["engine"], candidate["model"])
    changed = {key: [profile.get(key), value] for key, value in params.items() if profile.get(key) != value}
    save_profile(forge, tx, bid, candidate)
    return "OK", {"changed": changed}


def fact_text(line):
    match = re.fullmatch(r"- \(\d{4}-\d{2}-\d{2}\) (.*)", line.rstrip("\r\n"))
    content = match[1] if match else line.rstrip("\r\n")
    return re.sub(r"^\[until \d{4}-\d{2}-\d{2}\] ", "", content)


def memory(forge, tx, bid, profile, action, p):
    required(p, "fact")
    tier, scope = p.get("tier", "log"), p.get("scope", "agent")
    if tier not in forge.MEMORY_TIERS:
        raise store.StateError("BAD_MEMORY_TIER")
    if scope == "user":
        # W2 QC revision explicitly requires this one shared stub.
        if p.get("project"):
            raise store.StateError("BAD_PARAM: --project requires project scope")
        path = tx.allow_user_memory()
    elif scope == "project":
        required(p, "project")
        matches = [x for x in profile["projects"] if x["slug"] == p["project"]]
        if not matches:
            raise store.StateError("PROJECT_NOT_REGISTERED")
        path = tx.allow_project(matches[0]["path"], bid)
    elif scope == "agent":
        if p.get("project"):
            raise store.StateError("BAD_PARAM: --project requires project scope")
        path = forge.bot_dir(bid) / "memory" / (tier + ".md")
    else:
        raise store.StateError("BAD_SCOPE")
    tx.check(path)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    fact = " ".join(p["fact"].splitlines()).strip()
    if not fact:
        raise store.StateError("EMPTY_MEMORY")
    if action == "forget":
        if "until" in p:
            raise store.StateError("BAD_PARAM: forget takes exact fact text")
        # Keep every other line byte-for-byte (including CRLF and missing final LF).
        raw = path.read_bytes().decode("utf-8") if path.exists() else ""
        lines = raw.splitlines(keepends=True)
        index = next((i for i, line in enumerate(lines) if fact_text(line) == fact), None)
        if index is None:
            return "NOT_FOUND", {}
        del lines[index]
        tx.write(path, "".join(lines))
        return "OK", {}
    text = fact_text(fact)
    if any(fact_text(line) == text for line in old.splitlines()):
        return "DUP", {}
    if tier == "note":
        until = p.get("until")
        if until is None:
            match = re.search(r"\[until (\d{4}-\d{2}-\d{2})\]", fact)
            until = match[1] if match else None
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", until or ""):
                raise ValueError()
            date.fromisoformat(until)
        except ValueError:
            raise store.StateError("BAD_UNTIL: note requires valid YYYY-MM-DD")
        text = "[until %s] %s" % (until, text)
    elif "until" in p:
        raise store.StateError("BAD_PARAM: --until is for note")
    line = "- (%s) %s\n" % (forge.today(), text)
    new = old + ("" if not old or old.endswith("\n") else "\n") + line
    if tier == "profile" and len(new.splitlines()) > 40:
        return "PROFILE_FULL", {}
    tx.write(path, new)
    return "OK", {}


def memory_forget_exact(forge, tx, bid, tier, line):
    """Web forget: delete the first line equal to the whole given line; never a fuzzy match."""
    if tier not in forge.MEMORY_TIERS:
        raise store.StateError("BAD_MEMORY_TIER")
    path = forge.bot_dir(bid) / "memory" / (tier + ".md")
    tx.check(path)
    raw = path.read_bytes().decode("utf-8") if path.exists() else ""
    lines = raw.splitlines(keepends=True)
    index = next((i for i, item in enumerate(lines) if item.rstrip("\r\n") == line), None)
    if index is None:
        return "NOT_FOUND", {}
    del lines[index]
    tx.write(path, "".join(lines))
    return "OK", {}


def cron(schedule, minute, config=None):
    config = config or dict(runner_config.DEFAULTS)
    hours = runner_config.default_hours(config, minute)
    fields = schedule.split() if schedule else [str(minute), hours, "*", "*", "1-5"]
    if len(fields) != 5:
        raise store.StateError("BAD_SCHEDULE: expected five cron fields")
    defaults = [str(minute), hours, "*", "*", "1-5"]
    fields = [defaults[i] if value == "?" else value for i, value in enumerate(fields)]
    limits = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    expanded = []
    for field, (low, high) in zip(fields, limits):
        values = set()
        for part in field.split(","):
            match = re.fullmatch(r"(\*|\d+(?:-\d+)?)(?:/([1-9]\d*))?", part)
            if not match:
                raise store.StateError("BAD_SCHEDULE: unsupported field " + field)
            base, step = match[1], int(match[2] or 1)
            if base == "*":
                start, end = low, high
            elif "-" in base:
                start, end = map(int, base.split("-"))
            else:
                start = end = int(base)
            if not low <= start <= end <= high or step > high - low + 1:
                raise store.StateError("BAD_SCHEDULE: out of range " + field)
            values.update(range(start, end + 1, step))
        expanded.append(sorted(values))
    minutes = sorted(hour * 60 + minute for hour in expanded[1] for minute in expanded[0])
    if len(minutes) > 1 and min(b - a for a, b in zip(minutes, minutes[1:])) < 5:
        raise store.StateError("ROUTINE_INTERVAL: minimum five minutes")
    if minutes and (1440 - minutes[-1] + minutes[0]) < 5:
        raise store.StateError("ROUTINE_INTERVAL: minimum five minutes")
    return " ".join(fields)


def routine(forge, tx, bid, profile, action, p):
    rid = identifier(p.get("object_id") or
                     ("rt_" + forge.now().strftime("%Y%m%d_%H%M%S") if action == "create" else None))
    path = forge.bot_dir(bid) / "routines" / rid / "automation.json"
    tx.check(path)
    if action == "create":
        if path.exists():
            raise store.StateError("ROUTINE_EXISTS")
        if len(list((path.parent.parent).glob("*/automation.json"))) >= 50:
            raise store.StateError("ROUTINE_FULL")
        required(p, "name", "prompt")
        record = dict(id=rid, bot_id=bid, name=p["name"], prompt=p["prompt"],
                      timezone=runner_config.load(forge.BOTS)["timezone"], enabled=False, paused=True,
                      runs=[], last_trigger_slot=None, last_slot=None, unanswered_streak=0, created_at=forge.now().isoformat())
    else:
        if not path.is_file():
            return "NOT_FOUND", {}
        record = json.loads(path.read_text(encoding="utf-8"))
    if action in ("create", "update"):
        if action == "update" and not (set(p) - {"object_id"}):
            raise store.StateError("NO_CHANGES")
        for key in ("name", "prompt"):
            if key in p:
                required(p, key)
                record[key] = p[key]
        if "schedule" in p and "trigger" in p:
            raise store.StateError("BAD_SCHEDULE: schedule and trigger are exclusive")
        if "trigger" in p:
            try:
                trigger = json.loads(p["trigger"])
                if not isinstance(trigger, dict) or not trigger:
                    raise ValueError()
            except (ValueError, TypeError):
                raise store.StateError("BAD_TRIGGER: nonempty JSON object required")
            record["trigger"] = trigger
            record.pop("schedule", None)
        elif "schedule" in p or action == "create":
            record["schedule"] = cron(p.get("schedule"), forge.now().minute, runner_config.load(forge.BOTS))
            record.pop("trigger", None)
    else:
        if set(p) - {"object_id"}:
            raise store.StateError("BAD_PARAM: lifecycle action only takes --id")
        if action == "delete":
            tx.backup_remove(path)
            return "OK", {"routine_id": rid}
        if action == "resume":
            # W2 only changes the desired pause state. W5/W4 gate actual enablement.
            record["paused"] = False
        else:
            record["paused"] = True
        record["enabled"] = False
    record["updated_at"] = forge.now().isoformat()
    tx.json(path, record)
    return "OK", {"routine_id": rid}


def workflow(forge, tx, bid, profile, action, p):
    wid = identifier(p.get("object_id") or
                     ("wf_" + forge.now().strftime("%Y%m%d_%H%M%S") if action == "write" else None))
    root = forge.bot_dir(bid)
    path = root / "skills" / wid / "SKILL.md"
    if action == "write" and not p.get("object_id") and path.exists():
        raise store.StateError("WORKFLOW_ID_COLLISION: retry in a later second")
    index_path = root / "skills.json"
    tx.check(path)
    tx.check(index_path)
    index = json.loads(index_path.read_text(encoding="utf-8"))
    relative = path.relative_to(root).as_posix()
    if action == "delete":
        if set(p) - {"object_id"}:
            raise store.StateError("BAD_PARAM")
        if not path.exists():
            return "NOT_FOUND", {}
        tx.backup_remove(path)
        index["skills"] = [x for x in index["skills"] if x.get("path") != relative]
    else:
        required(p, "name", "description", "body")
        if not p["description"].lower().startswith("use this when"):
            raise store.StateError("BAD_DESCRIPTION: must start with use this when")
        body = "---\nname: %s\ndescription: %s\n---\n\n%s\n" % (
            json.dumps(p["name"], ensure_ascii=False),
            json.dumps(p["description"], ensure_ascii=False), p["body"].rstrip())
        tx.write(path, body)
        index["skills"] = [x for x in index["skills"] if x.get("path") != relative]
        index["skills"].append(dict(name=p["name"], path=relative))
    tx.json(index_path, index)
    return "OK", {"workflow_id": wid}


def state(forge, tx, bid, target, action, p):
    if target not in ACTIONS or action not in ACTIONS[target]:
        raise store.StateError("BAD_ACTION: %s/%s" % (target, action))
    if set(p) - FIELDS[target]:
        raise store.StateError("BAD_PARAM: %s" % sorted(set(p) - FIELDS[target]))
    profile = forge.load_bot(bid)
    root = forge.bot_dir(bid)
    if target == "memory":
        return memory(forge, tx, bid, profile, action, p)
    if target == "routine":
        return routine(forge, tx, bid, profile, action, p)
    if target == "workflow":
        return workflow(forge, tx, bid, profile, action, p)
    if target == "profile":
        fields = dict(p)
        if "description" in fields:
            fields["role"] = fields.pop("description")
        return update(forge, tx, bid, fields)
    if target == "settings":
        if not p:
            raise store.StateError("NO_CHANGES")
        settings = profile.setdefault("settings", {})
        for key, value in p.items():
            if value not in ("true", "false"):
                raise store.StateError("BAD_BOOLEAN: true/false")
            settings[key] = value == "true"
        save_profile(forge, tx, bid, profile)
        return "OK", {}
    if target == "channel":
        required(p, "platform")
        path = root / "channels.json"
        tx.check(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        kept = [x for x in data["channels"] if x.get("platform") != p["platform"]]
        if kept == data["channels"]:
            return "NOT_FOUND", {}
        data["channels"] = kept
        tx.json(path, data)
        return "OK", {}
    if target == "project":
        slug = identifier(p.get("project"))
        projects = profile["projects"]
        existing = next((x for x in projects if x["slug"] == slug), None)
        if action == "leave":
            if set(p) - {"project"}:
                raise store.StateError("BAD_PARAM: leave only takes --project")
            if existing is None:
                return "NOT_FOUND", {}
            profile["projects"] = [x for x in projects if x["slug"] != slug]
        else:
            required(p, "path")
            path = Path(p["path"])
            if not path.is_absolute():
                raise store.StateError("PROJECT_PATH_ABSOLUTE")
            path = store.no_links(path)
            if not path.is_dir():
                raise store.StateError("PROJECT_PATH_NOT_FOUND")
            if existing:
                if Path(existing["path"]) == path:
                    return "DUP", {}
                raise store.StateError("PROJECT_EXISTS: leave before changing path")
            # No bot may register another bot as a project.
            if path.is_relative_to(store.no_links(forge.BOTS)):
                raise store.StateError("WRITE_SCOPE: project cannot be a bot directory")
            if action == "create":
                memory_file = tx.allow_project(path, bid)
                tx.mkdir(memory_file.parent)
            projects.append(dict(slug=slug, path=str(path)))
        save_profile(forge, tx, bid, profile)
        return "OK", {}
    if target == "avatar":
        old = profile.get("avatar")
        if old:
            # Never trust a hand-edited profile to authorize arbitrary path writes.
            if not re.fullmatch(r"avatar\.(png|jpg|jpeg|gif|webp|bmp)", old):
                raise store.StateError("BAD_AVATAR_PATH")
        if action == "clear":
            if p:
                raise store.StateError("BAD_PARAM")
            if old:
                tx.backup_remove(root / old)
            profile.pop("avatar", None)
        else:
            required(p, "path")
            source = store.no_links(Path(p["path"]))
            ext = source.suffix.lower()
            if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp") or not source.is_file():
                raise store.StateError("BAD_AVATAR: supported image file required")
            data = source.read_bytes()
            valid = ((ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
                     (ext in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8\xff")) or
                     (ext == ".gif" and data[:6] in (b"GIF87a", b"GIF89a")) or
                     (ext == ".webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP") or
                     (ext == ".bmp" and data[:2] == b"BM"))
            if not valid:
                raise store.StateError("BAD_AVATAR: signature does not match extension")
            if old:
                tx.backup_remove(root / old)
            name = "avatar" + ext
            tx.write(root / name, data)
            profile["avatar"] = name
        save_profile(forge, tx, bid, profile)
        return "OK", {}
