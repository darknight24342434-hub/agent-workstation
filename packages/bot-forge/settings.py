"""階段 2-F 設定：唯讀快取、欄位驗證、備份、交易寫入與工程事件。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import tomllib
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath

import statestore

DEFAULTS = {"v": 1, "chief": {"allow_fable": False}, "rules": {"max_tasks": 15},
            "deliver": {"default_parent": None}, "quota": {"switch_at_percent": 90, "max_age_hours": 6},
            "eng": {"show_entry": True}}
from roundtable import TOP_MODELS, FABLE_MODEL

CHIEF_MODELS = (TOP_MODELS["claude"], FABLE_MODEL, TOP_MODELS["codex"])
SECTIONS = ("chief", "bots", "pcs_local", "quota", "skills", "teams", "rules", "deliver", "machines", "eng")
_cache = {}


def root(f):
    return Path(f.BOTS).parent


def _raw(path):
    try:
        return statestore.no_links(path).read_bytes()
    except FileNotFoundError:
        return None


def _json(path, default=None):
    raw = _raw(path)
    def reject_constant(value):
        raise ValueError("JSON 不接受常數：" + value)
    return json.loads(raw.decode("utf-8-sig"), parse_constant=reject_constant) if raw is not None else copy.deepcopy(default)


def _bad(message):
    from forge_json import Reject
    raise Reject("BAD_ARG", message)


def load(f):
    """依位址、mtime_ns 與大小快取；缺檔、壞檔、壞欄位一律採安全預設。"""
    path = statestore.no_links(root(f) / "settings.json")
    try:
        st = path.stat()
        signature = (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
        signature = None
    key = str(path)
    if key in _cache and _cache[key][0] == signature:
        return copy.deepcopy(_cache[key][1])
    value = copy.deepcopy(DEFAULTS)
    try:
        data = _json(path, {})
        if not isinstance(data, dict):
            data = {}
        for section, fields in DEFAULTS.items():
            if not isinstance(fields, dict) or not isinstance(data.get(section), dict):
                continue
            for name in fields:
                item = data[section].get(name, fields[name])
                if section == "chief" and type(item) is bool:
                    value[section][name] = item
                elif section == "eng" and type(item) is bool:
                    value[section][name] = item
                elif section == "rules" and type(item) is int and 1 <= item <= 15:
                    value[section][name] = item
                elif section == "quota" and type(item) is int and (
                        50 <= item <= 99 if name == "switch_at_percent" else 1 <= item <= 24):
                    value[section][name] = item
                elif section == "deliver":
                    try:
                        _parent(item)
                        value[section][name] = item
                    except Exception:
                        pass
    except (OSError, ValueError, TypeError):
        pass
    _cache[key] = (signature, value)
    return copy.deepcopy(value)


def chief_id(f):
    from forge_json import load_teams
    return (load_teams(f) or {}).get("chief") or "chief"


def fable_seat_ok(f, bot_id):
    """實際 bot 必須是主 CEO（名冊缺 chief 時採 chief），且設定明確為 true。"""
    return bool(bot_id and chief_id(f) == bot_id and load(f)["chief"]["allow_fable"] is True)


def fable_model_ok(f, bot_id, engine, model):
    return engine == "claude" and model == CHIEF_MODELS[1] and fable_seat_ok(f, bot_id)


def providers_path(f):
    override = os.environ.get("BOTFORGE_PROVIDERS_FILE")
    if override:
        return Path(override)
    return None


def manifest_path(f):
    base = Path(os.environ.get("BOTFORGE_SKILLS_DIR") or Path(f.HERE).parents[2] / ".agents" / "skills")
    return base / "current-manifest.json"


def ssh_path():
    return Path(os.environ.get("BOTFORGE_SSH_CONFIG") or Path.home() / ".ssh" / "config")


def _cfg(f):
    from forge_json import load_teams, Reject
    cfg = load_teams(f)
    if cfg is None:
        raise Reject("NOT_FOUND", "查無可用的 teams.json")
    return cfg


def source_paths(f, section):
    base = root(f)
    teams = base / "teams.json"
    if section == "chief":
        bid = chief_id(f)
        return [teams, base / "settings.json"] + ([f.BOTS / bid / "profile.json"] if bid else [])
    if section == "bots":
        return [teams] + sorted(Path(f.BOTS).glob("*/profile.json"))
    if section == "pcs_local":
        path = providers_path(f)
        return [path] if path is not None else []
    if section == "skills":
        from forge_json import load_teams
        return [teams, manifest_path(f)] + [f.BOTS / t["pm"] / "skills.json" for t in (load_teams(f) or {"teams": []})["teams"] if t["pm"]]
    if section == "teams":
        return [teams]
    if section == "machines":
        return [ssh_path()]
    return [base / "settings.json"]


def etag(f, section):
    paths = sorted(set(source_paths(f, section)), key=lambda p: str(p))
    if len(paths) == 1:
        raw = _raw(paths[0])
        return hashlib.sha256(raw if raw is not None else b"").hexdigest()
    entries = []
    for path in paths:
        raw = _raw(path)
        # 帶缺檔標記，避免空檔與缺檔在多正本雜湊中混淆。
        entries.append(str(path) + "\0" + (hashlib.sha256(raw).hexdigest() if raw is not None else "missing"))
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def get(f):
    import forge_json as fj
    import teamrun
    cfg = fj.load_teams(f) or {"teams": []}
    values = load(f)
    bid = chief_id(f)
    profile = _json(f.BOTS / bid / "profile.json", {}) if bid else {}
    sections = {"chief": dict(model=profile.get("model", CHIEF_MODELS[0]), engine=profile.get("engine", "claude"),
                              allow_fable=values["chief"]["allow_fable"], choices=[
                                  dict(id=m, label="Claude Opus 5.5" if i == 0 else "Claude Fable 5.1（會花點數）" if i == 1 else "Codex GPT-6.1 Sol",
                                       engine="codex" if m == TOP_MODELS["codex"] else "claude", paid=i == 1) for i, m in enumerate(CHIEF_MODELS)]),
                "bots": [], "skills": [], "teams": [],
                "deliver": dict(root=teamrun.DELIVER_ROOT, **values["deliver"]),
                **{k: values[k] for k in ("quota", "rules", "eng")}}
    for path in sorted(Path(f.BOTS).glob("*/profile.json")):
        if path.parent.name == bid:
            continue
        p = _json(path, {})
        bot = path.parent.name
        team = next((t for t in cfg["teams"] if bot in [t["pm"], *t["members"], *t["optional"]]), None)
        sections["bots"].append(dict(id=bot, name=p.get("name", bot), team=team["id"] if team else None,
                                     role="pm" if team and team["pm"] == bot else "member",
                                     engine=p.get("engine"), model=p.get("model")))
    manifest = _json(manifest_path(f), {})
    available = (manifest or {}).get("skills", {})
    for t in cfg["teams"]:
        skills = _json(f.BOTS / t["pm"] / "skills.json", {}) if t["pm"] else {}
        enabled = [s["name"] for s in skills.get("skills", []) if isinstance(s, dict) and isinstance(s.get("name"), str)]
        sections["skills"].append(dict(team=t["id"], pm=t["pm"], available=sorted(available),
            enabled=enabled, unknown=sorted(set(enabled) - set(available))))
        sections["teams"].append({k: t.get(k) for k in ("id", "name", "pm", "icon", "color", "leader_title")})
    provider = providers_path(f)
    raw = _raw(provider) if provider is not None else None
    pcs = tomllib.loads(raw.decode("utf-8-sig")).get("pcs_local", {}) if raw is not None else {}
    sections["pcs_local"] = {k: pcs.get(k) for k in ("default_model", "models")}
    tunnel = pcs.get("ssh_tunnel") or {}
    sections["pcs_local"]["ssh_tunnel"] = {k: tunnel.get(k) for k in ("alias", "lan_hostnames", "remote_port")}
    if provider is None:
        sections["pcs_local"]["error"] = "非正式樹未設定 BOTFORGE_PROVIDERS_FILE，pcs_local 不可用"
    hosts = []
    for line in (_raw(ssh_path()) or b"").decode("utf-8-sig").splitlines():
        match = re.match(r"\s*Host\s+([^#]+)", line, re.I)
        if match:
            hosts.extend(match[1].split())
    sections["machines"] = dict(hosts=hosts, writable=False)
    return dict(ok=True, sections=sections, etags={s: etag(f, s) for s in SECTIONS})


def _keys(value, allowed):
    if not isinstance(value, dict) or not value or set(value) - set(allowed):
        _bad("changes 必須是非空物件，且只准欄位：" + "、".join(sorted(allowed)))


def _integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        _bad("%s 必須是 %d–%d 的整數" % (name, low, high))


def _parent(value):
    import teamrun
    if value is None:
        return
    if (not isinstance(value, str) or not value or len(PureWindowsPath(value).parts) != 1
            or PureWindowsPath(value).is_absolute() or value in (".", "..") or value.endswith((".", " "))
            or re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", value, re.I)):
        _bad("default_parent 只准一層資料夾名或 null")
    teamrun.validate_deliver_dir(value)


def _json_bytes(path, value):
    old = _raw(path) or b""
    newline = "\r\n" if b"\r\n" in old else "\n"
    text = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").replace("\n", newline)
    return (b"\xef\xbb\xbf" if old.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")


def _pcs_patch(raw, changes):
    """只置換 pcs_local 的指定純量或內嵌表值，其他位元組保持原樣。"""
    text = raw.decode("utf-8-sig")
    pcs = tomllib.loads(text).get("pcs_local", {})
    _keys(changes, {"default_model", "remote_port", "lan_hostnames"})
    if "default_model" in changes and changes["default_model"] not in pcs.get("models", []):
        _bad("default_model 必須在 models 清單")
    if "remote_port" in changes:
        _integer(changes["remote_port"], 1024, 65535, "remote_port")
    if "lan_hostnames" in changes:
        hosts = changes["lan_hostnames"]
        if not isinstance(hosts, list) or not 1 <= len(hosts) <= 4:
            _bad("lan_hostnames 必須有 1–4 個主機名")
        import ipaddress
        for host in hosts:
            if not isinstance(host, str) or len(host) > 253:
                _bad("主機名格式錯誤")
            try:
                if re.fullmatch(r"[0-9.]+", host):
                    ipaddress.IPv4Address(host)
                elif not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                             for label in host.split(".")):
                    _bad("主機名格式錯誤")
            except ipaddress.AddressValueError:
                _bad("IPv4 格式錯誤")
    match = re.search(r"(?ms)^\[pcs_local\][^\r\n]*(?:\r?\n)(.*?)(?=^\[|\Z)", text)
    if not match:
        _bad("查無 [pcs_local] 段")
    block = match[1]
    # 以 TOML 字串詞彙辨識表值，避免誤改 alias、註解或其他同名鍵。
    string = r'"(?:[^"\\]|\\.)*"'
    for key, value in changes.items():
        literal = json.dumps(value, ensure_ascii=False)
        if key == "default_model":
            pattern = r'(?m)^(default_model\s*=\s*)' + string
        else:
            table = re.search(r'(?m)^ssh_tunnel\s*=\s*\{[^}\r\n]*\}', block)
            if not table:
                _bad("ssh_tunnel 必須是單行內嵌表")
            table_text = table[0]
            # 遮蔽字串後再定位鍵，字串內的同名文字不會被當成設定。
            masked = re.sub(string, lambda m: " " * len(m[0]), table_text)
            km = re.search(r'\b' + key + r'\s*=\s*', masked)
            if not km:
                _bad("ssh_tunnel 缺少欄位 " + key)
            start = km.end()
            vm = re.match(r'\[(?:[^\]"\r\n]|' + string + r')*\]' if key == "lan_hostnames" else r'\d+', table_text[start:])
            if not vm:
                _bad("ssh_tunnel 欄位格式錯誤")
            patched = table_text[:start] + literal + table_text[start + len(vm[0]):]
            block = block[:table.start()] + patched + block[table.end():]
            continue
        block, count = re.subn(pattern, lambda m: m[1] + literal, block)
        if count != 1:
            _bad("pcs_local 欄位格式錯誤：" + key)
    text = text[:match.start(1)] + block + text[match.end(1):]
    new = tomllib.loads(text)["pcs_local"]
    for key, value in changes.items():
        if (new.get(key) if key == "default_model" else new.get("ssh_tunnel", {}).get(key)) != value:
            _bad("TOML 讀回不符：" + key)
    return (b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")


def _prepare(f, section, changes):
    import forge_json as fj
    import stateops
    targets = {}
    config = load(f)
    def put(path, obj):
        targets[path] = _json_bytes(path, obj)
    if section == "chief":
        _keys(changes, {"model"})
        if changes.get("model") not in CHIEF_MODELS:
            _bad("主 CEO 只支援 Opus 5.5、Fable 5.1 或 GPT-6.1 Sol")
        bid = chief_id(f)
        if not bid:
            _bad("teams.json 沒有主 CEO")
        path = f.BOTS / bid / "profile.json"
        profile = fj.load_profile(f, bid)
        profile["engine"] = "codex" if changes["model"] == TOP_MODELS["codex"] else "claude"
        profile["model"] = changes["model"]
        put(path, profile)
        config["chief"]["allow_fable"] = changes["model"] == CHIEF_MODELS[1]
    elif section == "bots":
        if not isinstance(changes, dict) or not 1 <= len(changes) <= 20:
            _bad("bots 每次只准 1–20 個")
        _keys(changes, {p.parent.name for p in Path(f.BOTS).glob("*/profile.json")})
        for bid, fields in changes.items():
            fj.check_bot_id(f, bid)
            if bid == chief_id(f):
                _bad("主 CEO 必須用 chief section 修改")
            _keys(fields, {"engine", "model"})
            p = fj.load_profile(f, bid)
            p.update(fields)
            engine, model = p.get("engine"), p.get("model")
            if not isinstance(engine, str) or engine not in ("claude", "codex", "agy") or not isinstance(model, str) or "fable" in model.lower():
                _bad("bot 引擎或型號不合；隊員不得使用 Fable")
            try:
                stateops.model_allowed(f.TALK, engine, model)
            except statestore.StateError:
                _bad("型號不在該引擎白名單")
            put(f.BOTS / bid / "profile.json", p)
    elif section == "pcs_local":
        path = providers_path(f)
        if path is None:
            _bad("非正式樹未設定 BOTFORGE_PROVIDERS_FILE，pcs_local 不可用")
        raw = _raw(path)
        if raw is None:
            _bad("providers.toml 不存在")
        targets[path] = _pcs_patch(raw, changes)
    elif section in ("skills", "teams"):
        cfg = _cfg(f)
        teams = {t["id"]: t for t in cfg["teams"]}
        _keys(changes, teams)
        if section == "skills":
            manifest = (_json(manifest_path(f), {}) or {}).get("skills", {})
            for tid, names in changes.items():
                if not isinstance(names, list):
                    _bad("技能名必須是清單")
                invalid = [n for i, n in enumerate(names)
                           if not isinstance(n, str) or n not in manifest or n in names[:i]]
                if invalid:
                    _bad("技能名必須在 manifest，且不得重複；不合名稱：" +
                         "、".join(json.dumps(n, ensure_ascii=False) for n in invalid))
                pm = teams[tid]["pm"]
                if not pm:
                    _bad("團隊沒有 PM")
                fj.load_profile(f, pm)
                put(f.BOTS / pm / "skills.json", dict(skills=[dict(name=n, path=manifest[n].get("skillMd")
                    or str(manifest_path(f).parent / n)) for n in names]))
        else:
            data = _json(root(f) / "teams.json")
            for tid, fields in changes.items():
                _keys(fields, {"icon", "color", "leader_title"})
                cleaned = {}
                for key, value in fields.items():
                    if not isinstance(value, str) or any(ord(c) < 32 or 0x7f <= ord(c) <= 0x9f for c in value):
                        _bad("團隊欄位必須是文字，且不得含控制字元")
                    if key == "color" and not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
                        _bad("color 必須是 #RRGGBB")
                    if key != "color":
                        value = value.strip()
                        if not 1 <= len(value) <= (4 if key == "icon" else 20):
                            _bad(key + " 長度不合")
                    cleaned[key] = value
                next(t for t in data["teams"] if t["id"] == tid).update(cleaned)
            put(root(f) / "teams.json", data)
    else:
        allowed = {"quota": {"switch_at_percent", "max_age_hours"}, "rules": {"max_tasks"},
                   "deliver": {"default_parent"}, "eng": {"show_entry"}}
        _keys(changes, allowed[section])
        for key, value in changes.items():
            if section == "quota":
                _integer(value, 50 if key == "switch_at_percent" else 1, 99 if key == "switch_at_percent" else 24, key)
            elif section == "rules":
                _integer(value, 1, 15, key)
            elif section == "deliver":
                _parent(value)
            elif type(value) is not bool:
                _bad("show_entry 必須是布林值")
        config[section].update(changes)
    if section in ("chief", "quota", "rules", "deliver", "eng"):
        # 保留其他已存在的設定欄位；本次只覆寫授權欄位。
        path = root(f) / "settings.json"
        old = _json(path, {})
        if not isinstance(old, dict):
            _bad("settings.json 不是物件，請先修復")
        for key, value in config.items():
            if isinstance(value, dict):
                value = dict(old.get(key) or {}, **value)
            old[key] = value
        put(path, old)
    return targets


def apply(f, section, changes, expected_hash, audit=None, retry_request=None, by=None):
    """在鎖內比雜湊；備份全部完成才寫正本，失敗還原所有已嘗試寫入的檔。"""
    import forge_json as fj
    import protocol
    if section not in SECTIONS:
        _bad("查無 section")
    if section == "machines":
        raise fj.Reject("READ_ONLY", "machines 只供讀取")
    if section == "pcs_local" and providers_path(f) is None:
        _bad("非正式樹未設定 BOTFORGE_PROVIDERS_FILE，pcs_local 不可用")
    if not isinstance(expected_hash, str):
        _bad("expected_hash 必須是字串")
    if retry_request is not None:
        return protocol.idempotent(f, retry_request, "json:settings-set",
            dict(section=section, changes=changes, expected_hash=expected_hash, by=by),
            lambda: _apply(f, section, changes, expected_hash, audit, retry_request, by), blind_unsafe=True)
    return _apply(f, section, changes, expected_hash, audit, retry_request, by)


def _apply(f, section, changes, expected_hash, audit, retry_request, by):
    import forge_json as fj
    import protocol
    with statestore.FileLock(root(f) / "settings.lock"):
        before = etag(f, section)
        if before != expected_hash:
            raise fj.Reject("CONFLICT", "設定已被修改，請重讀後再送", etag=before)
        sources = {p: _raw(p) for p in source_paths(f, section)}
        targets = _prepare(f, section, changes)
        originals = {p: _raw(p) for p in targets}
        # 全部相依正本與各待寫檔的二次比對都先完成，衝突時連備份目錄也不建立。
        current = etag(f, section)
        if current != before or any(_raw(p) != raw for p, raw in originals.items()):
            raise fj.Reject("CONFLICT", "設定已變更，請重讀", etag=etag(f, section))
        stamp = f.now() if hasattr(f, "now") else datetime.now()
        history = statestore.no_links(root(f) / "settings_history")
        backup = history / (stamp.strftime("%Y%m%d_%H%M%S") + "_" + section)
        while backup.exists():
            stamp += timedelta(seconds=1)
            backup = history / (stamp.strftime("%Y%m%d_%H%M%S") + "_" + section)
        written = []
        history_existed = history.exists()
        try:
            backup.mkdir(parents=True)
            absent = []
            for path, raw in originals.items():
                try:
                    rel = path.relative_to(root(f))
                except ValueError:
                    rel = Path(path.parent.name) / path.name
                if raw is None:
                    absent.append(str(rel))
                else:
                    statestore.atomic_write(backup / rel, raw)
            statestore.atomic_write(backup / "_absent.json", _json_bytes(backup / "_absent.json", absent))
            # 備份 I/O 後仍守住外部寫者的競態；若衝突則還原後清除本次備份。
            if any(_raw(p) != raw for p, raw in sources.items()):
                raise fj.Reject("CONFLICT", "備份期間設定已變更，請重讀")
            for path, data in targets.items():
                if _raw(path) != originals[path]:
                    raise fj.Reject("CONFLICT", "寫入前正本已變更，請重讀")
                written.append(path)
                statestore.atomic_write(path, data)
            after = etag(f, section)
            fields = sorted(changes)
            info = dict(section=section, changed=fields, backup_dir=str(backup), etag_before=before, etag_after=after)
            f.log_ceo("settings-set", **info, **(audit or {"source": "cli"}))
            protocol.append_event(f, "settings_changed", run_id="_settings",
                who=protocol.actor("ceo" if by == "ceo" or (audit or {}).get("source") in ("ceo", "chief") else "boss",
                                   by or (audit or {}).get("source") or "cli"),
                title="設定已更新：" + section, data=info, retry_request=retry_request)
        except Exception as exc:
            failed = []
            for path in reversed(written):
                try:
                    if originals[path] is None:
                        statestore.no_links(path).unlink(missing_ok=True)
                    else:
                        statestore.atomic_write(path, originals[path])
                except Exception:
                    failed.append(str(path))
            _cache.pop(str(root(f) / "settings.json"), None)
            if isinstance(exc, fj.Reject) and exc.code == "CONFLICT" and not failed:
                try:
                    # 只清本次新建的備份；先驗整棵樹沒有連結，防護拒絕時保留供查核。
                    for entry in backup.rglob("*"):
                        statestore.no_links(entry)
                    shutil.rmtree(statestore.no_links(backup))
                    if not history_existed and not any(history.iterdir()):
                        history.rmdir()
                except (OSError, statestore.StateError):
                    failed.append(str(backup))
            # 必須等還原完成才計算，回傳值與呼叫端重讀的現況一致。
            restored_etag = etag(f, section)
            if isinstance(exc, fj.Reject) and not failed:
                exc.extra["etag"] = restored_etag
                raise
            raise fj.Reject("WRITE_FAILED", "設定寫入失敗" + ("；還原失敗：" + "、".join(failed) if failed else "，已還原正本"),
                            backup_dir=str(backup), etag=restored_etag) from exc
        _cache.pop(str(root(f) / "settings.json"), None)
        result = dict(ok=True, section=section, etag=after, changed=fields, backup_dir=str(backup))
        if audit and audit.get("audit_id"):
            result["audit_id"] = audit["audit_id"]
        return result
