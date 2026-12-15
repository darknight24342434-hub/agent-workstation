"""階段 2-F 設定寫入（2026-10-20）看板資料層與開發伺服器：board settings 併入後端 sections／etags（writable，machines 唯讀，
主 CEO 只給 claude 兩個選項、現值讀 profile）；dev_server 把 settings-get／settings-set 轉給 forge.py json（--root 臨時樹），
CONFLICT 回 409、BAD_ARG 400、無令牌 403；開機讀到 eng.show_entry=false 就把工程區入口藏起來。不連 8791、不碰真檔。"""
from __future__ import annotations

import json

import pytest

import dev_server
import devtree
import toolpath
import wo3_support as W
from test_p1_pages import run, skills_dir
from test_wo3_board_api import call


@pytest.fixture
def tree(tmp_path):
    return W.build(tmp_path / "tree")


def ctx_for(tree):
    return dev_server.Context(dev_server.make_subprocess_runner(tree, toolpath.resolve("python")), token="t")


def post(ctx, verb, body, token="t"):
    h = {"content-type": "application/json"}
    if token:
        h["x-agent-loop-token"] = token
    st, _, out = dev_server.handle(ctx, "POST", "/bots/api/" + verb, h, json.dumps(body, ensure_ascii=False).encode("utf-8"))
    return st, json.loads(out.decode("utf-8"))


def test_dev_server_routes_settings_verbs_and_maps_conflict(tree):
    assert dev_server.SETTINGS_VERBS == ("settings-get", "settings-set") and dev_server.SETTINGS_READ_VERBS == ("settings-get",)
    assert not set(dev_server.SETTINGS_VERBS) & set(dev_server.VERBS)  # 舊 16 動詞表不動
    assert dev_server.STATUS_BY_CODE["CONFLICT"] == 409
    ctx = ctx_for(tree)
    assert post(ctx, "settings-get", {}, token=None)[0] == 403
    st, g = post(ctx, "settings-get", {})
    assert st == 200 and set(g["etags"]) >= {"chief", "rules", "teams", "machines"}
    body = dict(section="rules", changes={"max_tasks": 9}, expected_hash=g["etags"]["rules"], by="boss", retry_request="t-1")
    st, r = post(ctx, "settings-set", body)
    assert st == 200 and r["changed"] == ["max_tasks"] and r["etag"] != g["etags"]["rules"] and r["backup_dir"]
    st, r2 = post(ctx, "settings-set", body)  # 同一筆重送：冪等，不再寫
    assert st == 200 and r2["etag"] == r["etag"]
    st, c = post(ctx, "settings-set", dict(body, changes={"max_tasks": 7}, retry_request="t-2"))
    assert st == 409 and c["code"] == "CONFLICT" and c["etag"] == r["etag"]
    st, b = post(ctx, "settings-set", dict(section="rules", changes={"max_tasks": 9, "x": 1}, expected_hash=r["etag"], by="boss",
                                           retry_request="t-3"))
    assert st == 400 and b["code"] == "BAD_ARG"  # 欄位白名單
    st, m = post(ctx, "settings-set", dict(section="machines", changes={}, expected_hash=g["etags"]["machines"], by="boss",
                                           retry_request="t-4"))
    assert st != 200 and m["ok"] is False
    assert json.loads((tree / "settings.json").read_bytes().decode("utf-8"))["rules"]["max_tasks"] == 9


def test_board_settings_merges_backend_and_reads_chief_from_profile(tree):
    code, d = call(tree, "settings", {})
    assert code == 0 and d["writable"] is True and d["read_only_sections"] == ["machines"]
    assert set(d["sections"]) == set(d["etags"]) and "machines" in d["sections"]
    assert d["chief"]["current"] == "claude-opus-5-5"
    fable = [m for m in d["chief"]["models"] if m["id"] == "claude-fable-5-1"][0]
    assert fable["paid"] is True and fable["note"] == "會花點數；只開放主 CEO 席"
    p = tree / "bots" / "chief" / "profile.json"
    prof = json.loads(p.read_bytes().decode("utf-8"))
    prof["model"] = "claude-fable-5-1"
    devtree.putj(p, prof)
    assert call(tree, "settings", {})[1]["chief"]["current"] == "claude-fable-5-1"  # 現值讀真值，不寫死


def test_boot_hides_engineering_entry_when_turned_off(tree, tmp_path):
    env = {"BOTFORGE_SKILLS_DIR": str(skills_dir(tmp_path))}
    devtree.putj(tree / "settings.json", {"v": 1, "eng": {"show_entry": False}})
    assert run(tree, "settings", env=env)["engEntryHidden"] is True
    devtree.putj(tree / "settings.json", {"v": 1, "eng": {"show_entry": True}})
    assert run(tree, "settings", env=env)["engEntryHidden"] is False


def test_board_settings_reports_a_settings_set_request(tree):
    """結果不明時頁面帶 retry_request 查帳（＝request-show）：completed／refused／absent 照實回；不是設定寫入的帳拒絕。"""
    ctx = ctx_for(tree)
    g = post(ctx, "settings-get", {})[1]
    ok = dict(section="rules", changes={"max_tasks": 9}, expected_hash=g["etags"]["rules"], by="boss", retry_request="q-ok")
    assert post(ctx, "settings-set", ok)[0] == 200
    r = call(tree, "settings", {"retry_request": "q-ok"})[1]["request"]
    assert r["state"] == "completed" and r["verb"] == "json:settings-set" and r["result"]["changed"] == ["max_tasks"]
    bad = dict(ok, changes={"max_tasks": 99}, expected_hash=r["result"]["etag"], retry_request="q-bad")
    assert post(ctx, "settings-set", bad)[0] == 400
    r = call(tree, "settings", {"retry_request": "q-bad"})[1]["request"]
    assert r["state"] == "refused" and r["refusal"]["code"] == "BAD_ARG"
    assert call(tree, "settings", {"retry_request": "q-none"})[1]["request"]["state"] == "absent"
    assert call(tree, "settings", {"retry_request": "bad id!"})[1]["code"] == "BAD_ARG"
    import hashlib
    other = tree / "requests" / (hashlib.sha256(b"q-other").hexdigest()[:32] + ".json")
    devtree.putj(other, dict(retry_request="q-other", verb="json:chief-say", digest="x", state="completed"))
    assert call(tree, "settings", {"retry_request": "q-other"})[1]["code"] == "BAD_ARG"


def test_dev_server_never_points_settings_at_the_real_providers_file(tree, monkeypatch):
    """資料樹跟專案同層時，後端預設推導會落在正式 providers.toml；dev_server 一律改指資料樹裡的位置。"""
    seen = {}

    class P:
        def __init__(self, argv, **kw):
            seen.update(kw["env"])
            self.returncode = 0

        def communicate(self, body, timeout=None):
            return b'{"ok": true}', b""

    monkeypatch.setattr(dev_server.subprocess, "Popen", P)
    real = str(dev_server.PROJECT.parent / "LLM_Router" / "providers.toml")
    for given in (None, real):
        seen.clear()
        if given is None:
            monkeypatch.delenv("BOTFORGE_PROVIDERS_FILE", raising=False)
        else:
            monkeypatch.setenv("BOTFORGE_PROVIDERS_FILE", given)
        dev_server.make_subprocess_runner(tree, "python")("settings-set", b"{}")
        assert seen["BOTFORGE_PROVIDERS_FILE"] == str(tree / "LLM_Router" / "providers.toml")
    monkeypatch.setenv("BOTFORGE_PROVIDERS_FILE", str(tree / "copy.toml"))
    dev_server.make_subprocess_runner(tree, "python")("settings-set", b"{}")
    assert seen["BOTFORGE_PROVIDERS_FILE"] == str(tree / "copy.toml")  # 明確指定的副本照用
