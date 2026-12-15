"""階段 2-F 設定寫入（2026-10-20）看板：⚙ 設定頁讀後端 settings-get 的 sections／etags，可改的段落各有「儲存」，
送 settings-set（section、changes 只放有改的欄位、expected_hash＝該段 etag、by:"boss"、retry_request）。
成功與 409 CONFLICT 都重讀；409 留草稿、要再按一次（新編號）；結果不明保留同一筆 body 與編號；machines 唯讀；
⑨ 工程區入口關掉時左欄入口隱藏。node 跑 p1_dom_driver.js 的 fset 情境（DOM 替身），資料走 dev_server → forge.py json
（--root 臨時樹；providers.toml、技能 manifest 用臨時副本），不連 8791、不碰真檔。"""
from __future__ import annotations

import json
import re

import devtree
import wo3_support as W
from test_p1_pages import run, skills_dir, tree  # noqa: F401  (tree 是 fixture)

PROVIDERS = (b'# \xe6\x9c\xac\xe5\x9c\xb0\xe6\xa8\xa1\xe5\x9e\x8b\n[pcs_local]\nprotocol = "openai"\ndefault_model = "pcs-a"\n'
             b'models = ["pcs-a", "pcs-b"]\nssh_tunnel = {alias = "pcs", lan_hostnames = ["192.0.2.10"], remote_port = 8098}\n'
             b'\n[agy]\nprotocol = "agy-cli"\ndefault_model = "gemini-4-argon-low"\n')


def env_for(tmp_path):
    prov = tmp_path / "providers.toml"
    prov.write_bytes(PROVIDERS)
    return prov, {"BOTFORGE_SKILLS_DIR": str(skills_dir(tmp_path)), "BOTFORGE_PROVIDERS_FILE": str(prov)}


def rj(p):
    return json.loads(p.read_bytes().decode("utf-8-sig"))


def test_settings_pages_save_through_settings_set(tree, tmp_path):
    prov, env = env_for(tmp_path)
    d = run(tree, "fset", env=env)
    assert d["engEntryAtBoot"] is False and "儲存" in d["mode"] and "備份" in d["mode"]
    assert not d["violations"] and d["writes"] == 0  # 只有 settings-set，沒有其他寫入
    # 主 CEO：只有 Opus／Fable；換 Fable 出現會花點數警示；body 照規格
    assert d["chiefOptions"] == ["claude-opus-5-5", "claude-fable-5-1", "gpt-6.1-sol"] and d["fableWarn"] is True
    b = d["chiefBody"]
    assert set(b) == {"section", "changes", "expected_hash", "by", "retry_request"}
    assert b["section"] == "chief" and b["changes"] == {"model": "claude-fable-5-1"} and b["by"] == "boss"
    assert re.fullmatch(r"[0-9a-f]{64}", b["expected_hash"]) and b["retry_request"].startswith("ui-chief-")
    assert "已存" in d["chiefNote"] and "改前備份" in d["chiefNote"] and d["chiefAfter"] == "claude-fable-5-1"
    assert rj(tree / "bots" / "chief" / "profile.json")["model"] == "claude-fable-5-1"
    assert rj(tree / "settings.json")["chief"]["allow_fable"] is True
    # bot：只送改的那一個
    assert d["botsBody"]["changes"] == {"editor": {"engine": "codex", "model": "gpt-6-astra"}} and "已存" in d["botsNote"]
    assert (rj(tree / "bots" / "editor" / "profile.json")["engine"], rj(tree / "bots" / "editor" / "profile.json")["model"]) == (
        "codex", "gpt-6-astra")
    # 本地模型：只改 [pcs_local] 的 default_model 那一行，其他行與註解原樣
    assert d["pcsOptions"] == ["pcs-a", "pcs-b"] and d["pcsBody"]["changes"] == {"default_model": "pcs-b"}
    assert "已存" in d["pcsNote"]
    assert prov.read_bytes() == PROVIDERS.replace(b'default_model = "pcs-a"', b'default_model = "pcs-b"')
    # ⑤ 409：後端檔被動過 → 重讀、留草稿（8），再按一次換新編號才存到
    assert d["maxTasksShown"] == "15"
    assert "剛被別處改過" in d["conflictNote"] and d["rereadAfter409"] >= 1 and d["draftAfter409"] == "8"
    r1, r2 = d["rulesBodies"][0], d["rulesBodies"][1]
    assert r1["changes"] == r2["changes"] == {"max_tasks": 8} and r1["retry_request"] != r2["retry_request"]
    assert r1["expected_hash"] != r2["expected_hash"]  # 第二次用重讀後的新 etag
    assert "已存" in d["rulesNote"]
    # 結果不明（504、其實沒送到後端）：查帳＝absent → 鎖住、按「再送一次」原樣重送同一筆（同一 body、同一編號）
    q = d["quotaBodies"]
    assert len(q) == 2 and q[0] == q[1] and q[0]["changes"] == {"switch_at_percent": 85}
    assert "後端沒有收到這一筆" in d["unsureNote"] and q[0]["retry_request"] in d["unsureNote"]
    assert d["quotaDraftAfterUnsure"] == "85"
    assert "已存" in d["quotaNote"]
    s = rj(tree / "settings.json")
    assert s["rules"]["max_tasks"] == 8 and s["quota"]["switch_at_percent"] == 85
    # 拒絕（BAD_ARG）：說沒有存，值不變
    assert "沒有存" in d["badNote"] and rj(tree / "settings.json")["rules"]["max_tasks"] == 8
    # ④ 群三欄：舊資料沒設顯示未設定；存進 teams.json，name／pm／members 不動
    assert d["teamPlaceholder"].startswith("未設定")
    assert d["teamsBody"]["changes"] == {"video": {"icon": "🎬", "color": "#336699", "leader_title": "影音總監"}}
    t = [x for x in rj(tree / "teams.json")["teams"] if x["id"] == "video"][0]
    assert (t["icon"], t["color"], t["leader_title"], t["name"], t["pm"]) == ("🎬", "#336699", "影音總監", "影音隊", "editor")
    assert d["teamIconAfter"] == "🎬"
    # ③ 技能：勾了寫進群主的 skills.json
    # 群主 skills.json 裡有不在 manifest 的舊名（測試樹是敵意字樣）：列出來、標明要取消，否則後端拒絕；取消後才存得進去
    assert d["unknownSkills"] and all(u[1] is True and "不在技能清單" in u[2] for u in d["unknownSkills"])
    assert "沒有存" in d["skillsRejectNote"] and d["goodStillChecked"] is True
    assert d["skillBox"] is True and d["skillsBody"]["changes"] == {"video": ["good-skill"], "research": []}
    assert "已存" in d["skillsNote"]  # 兩隊的舊名都取消了；研究隊因此清空
    assert [x["name"] for x in rj(tree / "bots" / "editor" / "skills.json")["skills"]] == ["good-skill"]
    # ⑥ 機器唯讀：沒有儲存鈕
    assert all("儲存" not in b for b in d["machineButtons"])
    # ⑨ 工程區入口關掉：左欄入口隱藏
    assert d["engBody"]["changes"] == {"show_entry": False} and d["engEntryAfter"] is True
    assert rj(tree / "settings.json")["eng"]["show_entry"] is False
    # 每筆都有 by:boss、各自的 etag 欄；沒送 machines
    assert all(x["by"] == "boss" and x["section"] != "machines" for x in d["allSetBodies"])


def test_settings_page_read_only_when_backend_missing(tree, tmp_path):
    """後端讀不到時：board settings 退回唯讀（writable false、沒有 sections／etags、附 backend_error），頁面沒有可改欄位、
    不出現儲存、模式列寫只能看。"""
    from test_c_board_api_more import inproc
    code, b = inproc(tree, dict(op="settings_backend_fails"))
    assert code == 0 and b["writable"] is False and b["sections"] is None and b["etags"] is None
    assert "settings.get 失敗" in b["backend_error"]
    assert [m["id"] for m in b["chief"]["models"]] == ["claude-opus-5-5", "claude-fable-5-1", "gpt-6.1-sol"]  # RT9：主 CEO 開放 Codex
    d = run(tree, "settingsro", env={"BOTFORGE_SKILLS_DIR": str(skills_dir(tmp_path))})
    assert d["controls"] == 0 and "Claude Opus 5.5" in d["s2"] and "儲存" not in d["s2"]
    assert all("儲存" not in v for v in d["pages"].values())
    assert d["settingsReqs"] == 2


def test_settings_round2_edge_cases(tree, tmp_path):
    """Codex 第 1 輪：整數檢查、409 逐欄比對、儲存中又改不遺失、其實存到了不重送、執行到一半鎖住只查不送、
    WRITE_FAILED 照實說、bot 只送改的欄、較早送出較晚回來的讀取不覆蓋新值。"""
    _, env = env_for(tmp_path)
    d = run(tree, "fset2", env=env)
    assert d["violations2"] == 0
    assert "要填整數" in d["halfNote"] and "要填整數" in d["emptyNote"] and d["sentForBadInts"] == 0
    assert "max_tasks：目前 12 → 你改成 8" in d["conflictNote"] and d["inputAfter409"] == "8"
    assert d["disabledWhileSaving"] is True
    assert "已存" in d["afterHoldNote"] and d["afterHoldInput"] == "7" and d["fileAfterHold"] == 8
    assert d["secondBody"]["changes"] == {"max_tasks": 7} and d["fileAfterSecond"] == 7
    assert "已存" in d["appliedNote"] and d["appliedSends"] == 1 and d["appliedFile"] == 85
    assert d["appliedLookups"] and all(set(x) == {"retry_request"} for x in d["appliedLookups"])
    assert "執行到一半" in d["pendingNote"] and "request-show" in d["pendingNote"] and d["pendingButton"] == "再查一次"
    assert d["pendingDisabled"] is True and d["pendingResends"] == 1  # 只有第一次送；再按只查帳
    assert "已存" in d["resolvedNote"] and "B_DIR" in d["resolvedNote"] and d["resolvedButton"] == "儲存額度門檻"
    assert d["resolvedEnabled"] is True
    w = d["writeFailedNote"]
    assert "寫入失敗" in w and "還原失敗：profile.json" in w and "X_BACKUP" in w and "已用改前備份還原" not in w
    assert d["botsBody"]["changes"] == {"editor": {"model": "opus"}}
    assert d["raceValue"] == "5"
    # 第 3 輪：已知執行到一半，查帳失敗不降級；重開設定再按仍只查不送
    assert d["knownPending"] == "再查一次" and d["lookupFailButton"] == "再查一次" and "仍不能重送" in d["lookupFailNote"]
    assert d["lookupFailBanner"] is True and d["pendingSendsAfterReopen"] == 1 and d["afterReopenButton"] == "再查一次"
    # 409 後重讀失敗：照實說重讀失敗，不比對、不說已經一樣
    assert "重讀失敗" in d["conflictReadFailNote"] and "已經跟你改的一樣" not in d["conflictReadFailNote"]
    assert d["conflictReadFailBanner"] is True
