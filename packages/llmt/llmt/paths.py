# -*- coding: utf-8 -*-
"""llmt.paths: the one place every llmt command takes its paths from.

Config file lookup order: explicit path > env LLMT_CONFIG > <deploy dir parent>/llmt.toml
(deploy dir = the folder holding the llmt package, i.e. <root>/llmt on local).
Relative paths in the file are resolved against `root`; moving the tree only means editing `root`.
"""
import os
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent          # .../llmt/llmt
DEPLOY_DIR = PKG_DIR.parent                         # .../llmt  (local: <root>/llmt)
DEFAULT_CONFIG = DEPLOY_DIR.parent / "llmt.toml"    # local: <root>/llmt.toml

DIR_KEYS = ("models_dir", "gguf_dir", "runs_dir", "data_dir", "logs_dir", "webui_dir", "scripts_dir")
FILE_KEYS = ("llama_server", "python", "pythonw", "convert_lora")
DEFAULTS = {
    "models_dir": "models", "gguf_dir": "gguf", "runs_dir": "runs", "data_dir": "data", "logs_dir": "logs",
    "webui_dir": "webui", "scripts_dir": "scripts", "python": "venv/Scripts/python.exe",
    "pythonw": "venv/Scripts/pythonw.exe", "convert_lora": "tools/llama.cpp-src/convert_lora_to_gguf.py",
    "registry": "registry.json", "side_dirs": [], "ports": {"tryout": 8098, "rate": 8099, "eval": 8104},
    "gpu": {"free_below_mb": 6144, "max_util_pct": 5, "wait_max_min": 600, "poll_s": 120},
    "serve": {"ctx": 16384, "parallel": 2, "alias": "qwen3.8-27b-styles", "default_loras": []},
    "default_base": "orca",
}


class Config:
    """Resolved view of llmt.toml. `raw` keeps the parsed dict."""

    def __init__(self, raw, source=None):
        self.raw = raw
        self.source = Path(source) if source else None
        if "root" not in raw:
            raise ValueError("llmt.toml: 'root' is required")
        self.root = Path(raw["root"])
        merged = dict(DEFAULTS)
        for k, v in raw.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k] = {**merged[k], **v}
            else:
                merged[k] = v
        self.data = merged

    # --- path helpers -------------------------------------------------
    def p(self, value):
        """Resolve a path value: absolute stays, relative is joined to root."""
        if value is None:
            return None
        q = Path(value)
        return q if q.is_absolute() else self.root / q

    def __getattr__(self, key):
        data = self.__dict__.get("data", {})
        if key in DIR_KEYS or key in FILE_KEYS or key in ("registry",):
            return self.p(data[key])
        raise AttributeError(key)

    @property
    def deploy_dir(self):
        return self.root / "llmt"

    @property
    def side_dirs(self):
        return [self.p(s) for s in self.data.get("side_dirs", [])]

    @property
    def ports(self):
        return dict(self.data["ports"])

    @property
    def gpu(self):
        return dict(self.data["gpu"])

    @property
    def serve(self):
        return dict(self.data["serve"])

    @property
    def default_base(self):
        return self.data.get("default_base", "orca")

    def bases(self):
        return dict(self.data.get("base", {}))

    def base(self, key):
        b = self.bases().get(key)
        if b is None:
            raise KeyError(f"base '{key}' not in llmt.toml [base.*] (have: {sorted(self.bases())})")
        return {"key": key, "hf": self.p(b.get("hf")), "gguf": self.p(b.get("gguf")), "label": b.get("label", key),
                "llama_server": self.p(b.get("llama_server")) if b.get("llama_server") else self.llama_server,
                "required": bool(b.get("required", key == self.default_base))}

    def base_key_for_path(self, path):
        """Map an HF or GGUF path back to a base key (used by convert-cfg / registry)."""
        if not path:
            return None
        s = str(path).replace("\\", "/").lower().rstrip("/")
        for k in self.bases():
            b = self.base(k)
            for v in (b["hf"], b["gguf"]):
                if v and str(v).replace("\\", "/").lower().rstrip("/") == s:
                    return k
        return None

    def checks(self):
        """[(name, path, exists, required)] for every configured path."""
        out = [("root", self.root, self.root.is_dir(), True)]
        for k in DIR_KEYS:
            q = getattr(self, k)
            out.append((k, q, q.is_dir(), True))
        for k in FILE_KEYS:
            q = getattr(self, k)
            out.append((k, q, q.is_file(), k != "pythonw"))
        for i, q in enumerate(self.side_dirs):
            out.append((f"side_dirs[{i}]", q, q.is_dir(), False))
        out.append(("registry", self.registry, self.registry.is_file(), False))
        for k in sorted(self.bases()):
            b = self.base(k)
            for part in ("hf", "gguf", "llama_server"):
                if b[part] is not None:
                    q = b[part]
                    out.append((f"base.{k}.{part}", q, q.exists(), b["required"]))
        return out


def find_config(path=None):
    if path:
        return Path(path)
    env = os.environ.get("LLMT_CONFIG")
    if env:
        return Path(env)
    return DEFAULT_CONFIG


def load(path=None):
    src = find_config(path)
    if not src.is_file():
        raise FileNotFoundError(f"llmt.toml not found: {src} (set --config or LLMT_CONFIG)")
    with open(src, "rb") as f:
        raw = tomllib.load(f)
    return Config(raw, src)


def cmd_paths(cfg):
    """Print every path and whether it exists. Returns process exit code (1 if a required path is missing)."""
    print(f"config: {cfg.source}")
    bad = 0
    for name, q, ok, req in cfg.checks():
        flag = "ok " if ok else ("MISSING" if req else "absent (optional)")
        if not ok and req:
            bad += 1
        print(f"  {name:<24} {flag:<18} {q}")
    print(f"ports: {cfg.ports}")
    print(f"required missing: {bad}")
    return 1 if bad else 0
