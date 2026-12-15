"""MyBots 介面改版階段 1（2026-10-20）board_api 新增的資料層：settings（唯讀，⚙ 設定頁）與本地模型「未開」旗標
（quota 的 local_up／local_note、agents 開格選單 pcs_local 不可選、agent-launch start 擋下）。子程序跑真的 board_api.py --root。"""
from __future__ import annotations

import hashlib
import json

import pytest

import wo3_support as W
from test_p1_pages import W_QUOTA_PCS_DOWN, skills_dir
from test_wo3_board_api import call


@pytest.fixture
def tree(tmp_path):
    return W.build(tmp_path / "tree")


def tree_digest(root):
    out = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            out.append((str(p.relative_to(root)), st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest()))
    return out


def test_settings_is_read_only_and_reports_every_category(tree, tmp_path):
    sk = skills_dir(tmp_path)
    prov = tmp_path / "providers.toml"
    prov.write_bytes(b'[pcs_local]\nprotocol = "openai"\ndefault_model = "qwen-27b"\nmodels = ["qwen-27b"]\n'
                     b'api_key_env = "SECRET_NAME"\nbase_url = "http://127.0.0.1:8098/v1"\n\n[agy]\nprotocol = "agy-cli"\n'
                     b'default_model = "gemini-4-argon-low"\n')
    ssh = tmp_path / "ssh_config"
    ssh.write_bytes(b"Host pcs pcs-ts\n  HostName x\nHost *\n  User y\nHost mac\nHost pcs\n")
    env = {"BOTFORGE_SKILLS_DIR": str(sk), "BOTFORGE_PROVIDERS_FILE": str(prov), "BOTFORGE_SSH_CONFIG": str(ssh)}
    W.status_files(tree)
    before = tree_digest(tree)
    code, d = call(tree, "settings", {}, env=env)
    # 2-F：設定後端（settings.py）接上 → 可寫，machines 永遠唯讀
    assert code == 0 and d["writable"] is True and d["read_only_sections"] == ["machines"] and d["backend_error"] is None
    assert tree_digest(tree) == before  # 讀取不寫任何檔
    assert [m["id"] for m in d["chief"]["models"]] == ["claude-opus-5-5", "claude-fable-5-1", "gpt-6.1-sol"]  # RT9：開放主 CEO Codex 對話
    assert d["chief"]["current"] == "claude-opus-5-5" and "花點數" in d["chief"]["models"][1]["note"]
    pv = {p["id"]: p for p in d["providers"]["providers"]}
    assert set(pv) == {"pcs_local", "agy"} and pv["pcs_local"]["models"] == ["qwen-27b"]
    assert "api_key_env" not in pv["pcs_local"] and "base_url" not in pv["pcs_local"]  # 不給頁面金鑰變數名與網址
    s = d["skills"]
    assert s["count"] == 2 and s["ok_count"] == 1 and s["error"] is None
    rows = {r["name"]: r for r in s["skills"]}
    assert rows["good-skill"]["ok"] is True and rows["bad-skill"]["ok"] is False and "內容變了" in rows["bad-skill"]["why"]
    assert d["deliver"]["root"] == str(tree / "deliverables") and d["deliver"]["recent"][0]["name"] == W.DELIV
    assert d["rules"]["max_tasks"] == 15 and d["machines"]["hosts"] == ["pcs", "pcs-ts", "mac"]
    assert d["notify"]["enabled"] is False and d["local_model"]["up"] is None  # 測試樹的額度檔是陣列格式，沒有試寫台欄


def test_settings_reports_missing_manifest_and_unlisted_skill(tree, tmp_path):
    sk = skills_dir(tmp_path)
    (sk / "new-skill").mkdir()
    d = call(tree, "settings", {}, env={"BOTFORGE_SKILLS_DIR": str(sk)})[1]
    new = [r for r in d["skills"]["skills"] if r["name"] == "new-skill"][0]
    assert new["ok"] is False and "manifest 沒有這個技能" in new["why"]
    (sk / "current-manifest.json").unlink()
    d = call(tree, "settings", {}, env={"BOTFORGE_SKILLS_DIR": str(sk)})[1]
    assert d["skills"]["error"].startswith("manifest 讀不了") and d["skills"]["count"] == 0


def test_pcs_local_down_flags_quota_agents_and_launch(tree, tmp_path):
    q = tmp_path / "wo2_quota.json"
    q.write_bytes(json.dumps(W_QUOTA_PCS_DOWN, ensure_ascii=False).encode("utf-8"))
    providers = tmp_path / "providers.toml"  # the router config that makes engine:pcs_local launchable
    providers.write_bytes(b'[pcs_local]\nprotocol = "openai"\ndefault_model = "a"\n')
    env = {"BOTFORGE_QUOTA_FILE": str(q), "BOTFORGE_PROVIDERS_FILE": str(providers)}
    pcs = [e for e in call(tree, "quota", {}, env=env)[1]["engines"] if e["engine"] == "pcs_local"][0]
    assert pcs["local_up"] is False and pcs["local_note"] == "本地模型未開（要 CEO／Operator准才開服務）"
    assert "試寫台 8098 關" in pcs["services"]
    choice = [e for e in call(tree, "agents", {}, env=env)[1]["engines"] if e["engine"] == "pcs_local"][0]
    assert choice["available"] is False and choice["why"] == "本地模型未開（要 CEO／Operator准才開服務）"
    code, d = call(tree, "agent-launch", {"engine": "pcs_local", "bot": "scout", "prompt": "試寫一段", "start": True}, env=env)
    assert code == 2 and d["code"] == "LOCAL_MODEL_DOWN"
    # 服務開著就照常（選單可選）
    up = json.loads(json.dumps(W_QUOTA_PCS_DOWN))
    up["engines"]["pcs"]["services"]["tryout_8098"]["up"] = True
    q.write_bytes(json.dumps(up, ensure_ascii=False).encode("utf-8"))
    pcs = [e for e in call(tree, "quota", {}, env=env)[1]["engines"] if e["engine"] == "pcs_local"][0]
    assert pcs["local_up"] is True and "local_note" not in pcs
    choice = [e for e in call(tree, "agents", {}, env=env)[1]["engines"] if e["engine"] == "pcs_local"][0]
    assert choice["why"] != "本地模型未開（要 CEO／Operator准才開服務）"


def test_monitor_limit_lists_more_finished_tasks(tree):
    import devtree
    for i in range(8):  # 八張已完成的根任務＋原本的進行中 A
        rid = "run_20261018_0900%02d_dddd%02d" % (i, i)
        devtree.putj(tree / "runs" / rid / "run.json", dict(run_id=rid, kind="team", team="video", request="完成的任務 %d" % i,
                                                          parent=None, order=-10 - i, status="done", max_tasks=15, dispatched=1,
                                                          created_at="2026-10-18T09:00:00+08:00", steps=[]))
    default = call(tree, "monitor", {})[1]["trees"]
    more = call(tree, "monitor", {"limit": 20})[1]["trees"]
    assert len(default) == 6 and default[0]["run_id"] == W.A  # 舊頁沿用 6
    assert len(more) == 9 and {t["run_id"] for t in default} < {t["run_id"] for t in more}
    assert call(tree, "monitor", {"limit": "x"})[1]["code"] == "BAD_ARG"


def test_frames_and_frame_dispatch_are_read_only(tree):
    from test_p1_pages import OWNER_FRAME, CHILD_FRAME, frame_env
    env = frame_env(tree)
    W.status_files(tree)
    before = tree_digest(tree)
    code, d = call(tree, "frames", {}, env=env)
    assert code == 0 and [f["id"] for f in d["frames"]] == [OWNER_FRAME, CHILD_FRAME] and d["hidden"] == 2 and d["total"] == 4
    boss, child = d["frames"]
    assert boss["state"] == "working" and child["state"] == "idle" and child["parent"] == OWNER_FRAME
    assert boss["link"] == "claude://claude.ai/epitaxy/" + OWNER_FRAME and child["link"] == "claude://claude.ai/epitaxy/" + CHILD_FRAME
    assert child["last_order"]["summary"] == "照計畫做 1.10" and boss["last_order"]["summary"] == "1.10 做完了"
    code, d = call(tree, "frame-dispatch", {}, env=env)
    assert code == 0 and d["total"] == 2 and [e["id"] for e in d["entries"]] == ["fd_1", "fd_2"]  # 壞行跳過
    assert [e["id"] for e in call(tree, "frame-dispatch", {"id": CHILD_FRAME, "limit": 1}, env=env)[1]["entries"]] == ["fd_2"]
    assert [e["id"] for e in call(tree, "frame-dispatch", {"run_id": W.A}, env=env)[1]["entries"]] == ["fd_1"]
    assert tree_digest(tree) == before
    bad = dict(env, BOTFORGE_FRAMES_FILE=str(tree / "nope.json"), BOTFORGE_FRAME_DISPATCH_FILE=str(tree / "nope.jsonl"))
    assert call(tree, "frames", {}, env=bad)[1]["code"] == "STATUS_UNREADABLE"
    d = call(tree, "frame-dispatch", {}, env=bad)[1]
    assert d["ok"] is True and d["exists"] is False and d["entries"] == []


def test_agents_keeps_every_mybots_cell_beyond_the_cap(tree):
    agents, _ = W.status_files(tree)
    data = json.loads(agents.read_bytes().decode("utf-8"))
    data["agents"] = [dict(id="sess%02d" % i, kind="session", engine="claude", state="blocked", attention="approval",
                           title="會話", updated_at=W.future(0)) for i in range(41)] + [
        dict(id="job_bot", kind="job", engine="codex", bot="writer", state="working", title="x", updated_at=W.future(0))]
    agents.write_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    d = call(tree, "agents", {})[1]
    assert d["total"] == 42 and len(d["agents"]) == 40 and "job_bot" not in [a["id"] for a in d["agents"]]
    assert [a["id"] for a in d["mybots"]] == ["job_bot"]


def test_skill_manifest_entry_without_path_is_not_green(tree, tmp_path):
    sk = skills_dir(tmp_path)
    man = json.loads((sk / "current-manifest.json").read_bytes().decode("utf-8"))
    man["skills"]["good-skill"]["files"] = [{"path": None}]
    (sk / "current-manifest.json").write_bytes(json.dumps(man, ensure_ascii=False).encode("utf-8"))
    d = call(tree, "settings", {}, env={"BOTFORGE_SKILLS_DIR": str(sk)})[1]
    good = [r for r in d["skills"]["skills"] if r["name"] == "good-skill"][0]
    assert good["ok"] is False and "缺路徑" in good["why"] and d["skills"]["ok_count"] == 0
