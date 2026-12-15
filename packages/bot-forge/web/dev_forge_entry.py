"""dev_server 專用入口：把真正的 forge.py 指向一棵指定的資料樹，再執行 json 動詞。

用法：python dev_forge_entry.py <資料樹根目錄> <動詞> --stdin
資料樹根目錄底下用 bots、tasks、talk、jobs、ceo_log.jsonl；真實樹不會被碰到。
這支只給 dev_server 與其測試使用，不是正式入口（正式入口是 8791 轉接層直接呼叫 forge.py）。
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent


def point_at(root):
    """把 forge 與 fusion_client 的資料路徑改成 root 底下；回傳已載入的 forge 模組。"""
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    import forge
    import fusion_client

    root = Path(root).resolve()
    forge.BOTS = root / "bots"
    forge.TASKS = root / "tasks"
    forge.CEO_LOG = root / "ceo_log.jsonl"
    forge.TALK_ROOT = root / "talk"
    forge.LIVE_ROOT = root / "reports"  # render_index 會寫這裡；不導開就會寫進真實報告夾
    fusion_client.JOBS = root / "jobs"
    # 主 CEO 對話（後端 D）：開發樹不起背景 worker、不叫引擎；chief-say 只記帳，輪次停在 thinking
    forge.chief_spawn = lambda f, tid: None
    # RT: development chief-log must never query the production Fusion port.
    def local_lineups():
        import json
        import statestore
        try:
            value = json.loads(statestore.no_links(root / "lineups.json").read_bytes().decode("utf-8"))
            if not isinstance(value.get("lineups"), list):
                raise ValueError("bad fixture")
            return dict(lineups=value["lineups"], reason=value.get("reason"))
        except (OSError, ValueError, statestore.StateError):
            return dict(lineups=[], reason="開發資料樹未提供陣容；停用外部讀取")
    forge.roundtable_lineups = local_lineups
    return forge


def main(argv):
    if len(argv) < 2:
        sys.stderr.write("usage: dev_forge_entry.py ROOT VERB --stdin\n")
        return 64
    forge = point_at(argv[0])
    return forge.cmd_json(list(argv[1:]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
