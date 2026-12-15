# -*- coding: utf-8 -*-
"""toolpath.py - 唯一的執行檔查詢入口（Python 版，與 BOTFORGE_HOME\\System\\Resolve-ToolPath.ps1 同規則）。

Policy第 10 條：腳本禁止寫死執行檔路徑，一律查 BOTFORGE_HOME\\System\\toolpaths.json；
找不到就拋錯，禁 spawn 假路徑。

規則（照 toolpaths.json 的 _maintain）：
  preferred 存在就用；否則依 search 逐一展開 %ENV% 與萬用字元，
  過濾 forbid_match（路徑含這些字串＝排除）與 require_siblings（同夾必須有這些檔），
  依 pick 選：first＝search 順序第一個；newest＝修改時間最新。
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
_TOOLPATHS_ENV = os.environ.get("TOOLPATHS_JSON")
TOOLPATHS = Path(_TOOLPATHS_ENV) if _TOOLPATHS_ENV else HERE / "toolpaths.json"


class ToolNotFound(RuntimeError):
    pass


def _ok(path: Path, spec: dict) -> bool:
    if not path.is_file():
        return False
    s = str(path)
    for bad in spec.get("forbid_match") or []:
        if bad.lower() in s.lower():
            return False
    for sib in spec.get("require_siblings") or []:
        if not (path.parent / sib).is_file():
            return False
    return True


def resolve(name: str) -> Path:
    tools = {}
    if TOOLPATHS.is_file():
        tools = json.loads(TOOLPATHS.read_text(encoding="utf-8")).get("tools", {})
    spec = tools.get(name)
    if not spec:
        candidate = os.environ.get("BOTFORGE_%s_BIN" % name.upper().replace("-", "_")) or shutil.which(name)
        if candidate:
            return Path(candidate)
        raise ToolNotFound("tool %r is not configured and was not found on PATH" % name)
    pref = spec.get("preferred")
    if pref:
        p = Path(os.path.expandvars(pref))
        if _ok(p, spec):
            return p
    found: list[Path] = []
    for pat in spec.get("search") or []:
        for hit in glob.glob(os.path.expandvars(pat)):
            p = Path(hit)
            if _ok(p, spec) and p not in found:
                found.append(p)
    if not found:
        raise ToolNotFound("tool %r was not found using configured paths or PATH" % name)
    pick = spec.get("pick") or "first"
    if pick == "newest":
        found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    elif pick == "version":
        # 與 PS 版同規則：最近三層祖先夾裡第一個能解析成版本號的，語意排序（2.1.295 > 2.1.293），無版本夾排最後，同版再比時間
        def ver(p: Path):
            d = p.parent
            for _ in range(3):
                m = re.fullmatch(r"\d+(\.\d+)+", d.name)
                if m:
                    return tuple(int(x) for x in d.name.split("."))
                d = d.parent
            return (0,)
        found.sort(key=lambda p: (ver(p), p.stat().st_mtime), reverse=True)
    return found[0]


if __name__ == "__main__":
    import sys
    for n in sys.argv[1:] or ["python", "claude", "codex", "antigravity-cli", "brave"]:
        try:
            print("%s => %s" % (n, resolve(n)))
        except ToolNotFound as e:
            print("%s => ERR %s" % (n, e))
