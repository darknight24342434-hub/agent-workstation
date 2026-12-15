"""RT controls/cards run the real page script with the existing p1 DOM shim."""
from pathlib import Path

import pytest

import wo3_support as W

WEB = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("scenario", ["rt", "rt_saved", "rt_multi"])
def test_roundtable_controls_cards_models_and_retry(tmp_path, scenario):
    tree = W.build(tmp_path / "tree")
    data = W.run(tree, scenario, driver=WEB / "tests/rt_dom_driver.js", page=WEB / "index.html")
    assert data["initialMode"] == ("roundtable" if scenario == "rt_saved" else "direct")
    assert data["initialLineup"] == ("省錢" if scenario == "rt_saved" else "深度")
    assert data["lineupVisible"] and data["names"] == ["深度", "省錢"]
    assert data["ceoButtons"] == ["gpt-6.1-sol", "claude-opus-5-5"]
    assert all(t in data["table"] for t in ("team:video", "codex", "gpt-6.1-sol", "導演需要精確執行"))
    assert any("看全文" in d and "javascript:<img" in d for d in data["details"])
    assert data["links"] == []  # untrusted paths remain text
    first, second = data["says"][:2]
    if scenario == "rt_multi":
        third, fourth = data["says"][2:]
        assert third["run_id"] == first["run_id"]
        assert fourth["run_id"] == "run_20261015_080000_bbbbbb" and fourth["retry_request"] != third["retry_request"]
    assert first == second and first["mode"] == "roundtable"
    assert first["run_id"] == "run_20261015_080000_aaaaaa" and first["text"] == data["retryInput"] == "CEO 選 gpt-6.1-sol" and first["retry_request"]
    assert "不確定" in data["unsure"] and data["saved"]["mybots.mode"] == "direct"
    assert data["footer"] == ["qbar"]


def test_rt_keeps_quota_footer_and_css_byte_identical():
    import re
    project = WEB.parent
    before = (WEB / "tests/fixtures/rt_before_qbar.html").read_text(encoding="utf-8")
    after = (WEB / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<footer class="qbar".*?</footer>', before).group() == re.search(r'<footer class="qbar".*?</footer>', after).group()
    assert re.findall(r"^\.qbar.*$", before, re.M) == re.findall(r"^\.qbar.*$", after, re.M)


def test_quota_warning_switch_message_and_actual_task_model(tmp_path):
    import json
    tree = W.build(tmp_path / "tree")
    path = tree / "jobs" / (W.J_A1 + ".job.json")
    value = json.loads(path.read_bytes())
    value.update(executor="codex", model="gpt-6.1-sol", quota_switch=dict(to_executor="codex",
        to_model="gpt-6.1-sol", reason="Claude 額度"))
    path.write_text(json.dumps(value), encoding="utf-8")
    data = W.run(tree, "rt_quota", driver=WEB / "tests/rt_dom_driver.js", page=WEB / "index.html")
    assert "用量已達換家門檻" in data["quotaNotice"]
    assert "本週用量已達 96%，可能改由 GPT 執行" in data["table"]
    assert len(data["switchMessages"]) == 1
    assert "實際執行模型" in data["taskDetail"] and "codex・gpt-6.1-sol" in data["taskDetail"]
