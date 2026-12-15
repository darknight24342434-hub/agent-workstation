"""WU3b: the dev server (no fixture file) passes teams from a temp tree teams.json through the bots verb."""
from __future__ import annotations

import json
import re
import threading

import pytest

import dev_server
import devtree
import toolpath
from test_dev_server import TOKEN, WEB, call, post

LEGACY = WEB / "index_v1_tabs.html"


@pytest.fixture
def live_teams_server(tmp_path):
    root = devtree.build(tmp_path / "tree")
    devtree.teams_fixture(root / "teams.json")
    ctx = dev_server.Context(dev_server.make_subprocess_runner(root, toolpath.resolve("python")), token=TOKEN)
    srv = dev_server.make_server(ctx, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], root
    srv.shutdown()
    srv.server_close()


def test_bots_reply_carries_teams_from_the_temp_tree(live_teams_server):
    port, root = live_teams_server
    status, body, _ = post(port, "bots", {})
    data = json.loads(body)
    assert status == 200 and data["ok"] is True and set(data["teams"]) == {"shared_qa", "teams"}
    teams = {t["id"]: t for t in data["teams"]["teams"]}
    # 2026-10-20 forge_json 的 bots 回應另帶群 icon／color／leader_title（teams.json 有才有值）：原六欄照驗，多的只准這三欄
    assert len(teams) == 8 and set(teams["video"]) == {"id", "name", "pm", "members", "optional", "scope", "icon", "color",
                                                       "leader_title"}
    assert teams["video"]["name"] == devtree.HOSTILE_NAME  # hostile HTML stays a plain string
    assert teams["video"]["members"] == ["scout", "ghost1", "writer"]
    assert data["teams"]["shared_qa"] == ["scout", "ghostqa"]
    assert teams["nopm"]["pm"] == "ghostpm"


def test_page_consumes_teams_through_text_nodes_only(live_teams_server):
    """The served page reads d.teams from the bots reply, normalises it and uses no HTML sink."""
    port, root = live_teams_server
    status, page, _ = call(port, "GET", "/bots")
    html = page.decode("utf-8")
    assert status == 200 and page == (WEB / "index.html").read_bytes()
    html = LEGACY.read_bytes().decode("utf-8")  # 下面的分組程式在舊三分頁頁（2026-10-20 改名留存）
    assert re.search(r"st\.teams\s*=\s*normalizeTeams\(d\.teams\)", html)
    assert "innerHTML" not in html and "insertAdjacentHTML" not in html
    assert "shared_qa" in html and "members" in html


def _extract(html, name):
    m = re.search(r"^(?:async )?function " + name + r"\(.*?^\}\n", html, re.S | re.M)
    assert m, name
    return m.group(0)


def test_page_code_groups_the_real_bots_reply_by_team(live_teams_server, tmp_path):
    """Run the page own TEAMS_RENDER functions (extracted verbatim) in node on the real bots reply."""
    import subprocess
    port, root = live_teams_server
    html = LEGACY.read_bytes().decode("utf-8")
    ctrl = re.search(r"^const CTRL_RE = .*$", html, re.M)
    assert ctrl
    code = "\n".join([ctrl.group(0)] + [_extract(html, n) for n in ("S", "ids", "normalizeTeams", "teamRoster", "buildGroups")])
    _, body, _ = post(port, "bots", {})
    reply = json.loads(body)
    harness = code + """
const reply = JSON.parse(require("fs").readFileSync(process.argv[2], "utf8"));
const st = { bots: reply.bots, teams: normalizeTeams(reply.teams) };
const groups = buildGroups();
console.log(JSON.stringify(groups.map(function (g) {
  return { key: g.key, title: g.title, ids: g.rows.map(function (r) { return r.bot.id + ":" + r.tag; }), missing: g.missing };
})));
"""
    js, data = tmp_path / "grouping.js", tmp_path / "reply.json"
    js.write_bytes(harness.encode("utf-8"))
    data.write_bytes(json.dumps(reply, ensure_ascii=False).encode("utf-8"))
    out = subprocess.run([str(toolpath.resolve("node")), str(js), str(data)], capture_output=True,
                         stdin=subprocess.DEVNULL, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    groups = {g["key"]: g for g in json.loads(out.stdout.decode("utf-8"))}
    # 8 teams + shared QA + ungrouped; hostile team name stays a plain title string
    assert len(groups) == 10 and groups["team:video"]["title"] == devtree.HOSTILE_NAME
    assert groups["team:video"]["ids"] == ["editor:pm", "scout:member", "writer:member"]
    assert groups["team:video"]["missing"] == 2  # ghost1 and ghost2 do not exist as bots
    assert groups["team:nopm"]["ids"] == ["scout:member"] and groups["team:nopm"]["missing"] == 1
    assert groups["qa"]["ids"] == ["scout:qa"] and groups["qa"]["missing"] == 1
    assert groups["none"]["ids"] == []  # every real bot is in some team
