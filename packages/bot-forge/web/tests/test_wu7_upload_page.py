"""WU7: 頁面的分段上傳與附件選取。真的執行 index.html 的內嵌腳本（node + 小型 DOM 替身，檔案與 Web Crypto 用 node 內建），
後端是真的 dev_server（只綁 127.0.0.1、指向臨時資料樹），真的跑 forge.py json upload。這不是瀏覽器：沒有排版、沒有 CSS。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import threading
from pathlib import Path

import pytest

import dev_server
import devtree
import toolpath
from test_dev_server import TOKEN, WEB

DRIVER = WEB / "tests" / "wu7_dom_driver.js"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def pattern(n, seed=0):
    return bytes((i * 31 + 7 + seed) & 255 for i in range(n))


@pytest.fixture
def tree(tmp_path):
    root = devtree.build(tmp_path / "tree")
    for i in (1, 2, 3):  # files the operator dropped into the scout uploads folder by hand
        (root / "bots" / "scout" / "uploads" / ("u%d.txt" % i)).write_bytes(("手放的檔 %d" % i).encode("utf-8"))
    return root


def run(root, scenario, teams=False):
    fixture = str(devtree.teams_fixture(root / "teams.json")) if teams else None
    runs_fixture = None
    if teams:  # team task now goes through run-start; the fake runs fixture records the call, nothing real starts
        runs_fixture = root / "runs_fixture"
        runs_fixture.mkdir()
        (runs_fixture / "runs.json").write_bytes(b"[]")
    ctx = dev_server.Context(dev_server.make_subprocess_runner(root, toolpath.resolve("python")), token=TOKEN,
                             teams_fixture=fixture, runs_fixture=runs_fixture)
    srv = dev_server.make_server(ctx, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        out = subprocess.run([str(toolpath.resolve("node")), str(DRIVER), base, str(WEB / "index_v1_tabs.html"),
                              str(root), scenario], capture_output=True, stdin=subprocess.DEVNULL, timeout=240)
        assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
        data = json.loads(out.stdout.decode("utf-8"))
    finally:
        srv.shutdown()
        srv.server_close()
    # every scenario: nothing parsed markup, no script/img/iframe element exists, no alert ran
    assert data["violations"] == [] and data["alerts"] == []
    assert not {"script", "img", "iframe"} & set(data["created"])
    return data


def uploads(root, bot="scout"):
    return root / "bots" / bot / "uploads"


def test_pick_3mb_file_uploads_in_4_segments_then_assign_carries_the_path(tree):
    data = run(tree, "upload3mb")
    reqs = data["upload"]
    size = 3 * 1024 * 1024
    assert [r["offset"] for r in reqs] == [0, 1000000, 2000000, 3000000]
    assert {r["size"] for r in reqs} == {size} and {r["sha256"] for r in reqs} == {data["expectSha"]}
    assert {r["name"] for r in reqs} == {"big.bin"} and {r["bot"] for r in reqs} == {"scout"}
    assert reqs[0]["id"] is None and len({r["id"] for r in reqs[1:]}) == 1 and reqs[1]["id"]
    assert max(r["dataLen"] for r in reqs) <= 1333336  # base64 of 1,000,000 bytes
    final = uploads(tree) / "big.bin"
    assert final.read_bytes() == pattern(size) and sha(final.read_bytes()) == data["expectSha"]
    row = data["view"]["rows"][0]
    assert row["name"] == "big.bin" and "完成" in row["text"] and "3.0 MB" in row["text"]
    assert data["sendReady"]["disabled"] is False and data["sendReady"]["text"] == "送出"
    assert "big.bin" in data["cfgUploads"] and "3.0 MB" in data["cfgUploads"]  # right column upload area, read only
    assert data["assign"]["bot"] == "scout" and data["assign"]["task"] == "請讀附件"
    assert data["assign"]["attach"] == [str(final.resolve())]
    assert "big.bin" in data["confirmText"] and "共 1 個" in data["confirmText"]
    assert not list((uploads(tree) / ".partial").glob("*.part"))


def test_blocked_extension_empty_and_over_200mb_are_stopped_by_the_page(tree):
    data = run(tree, "blocked")
    notes = "\n".join(data["view"]["notes"])
    assert "setup.exe" in notes and "RUN.PS1" in notes and "empty.txt" in notes
    assert "huge.bin" in notes and "200 MB" in notes and "uploads 資料夾" in notes
    assert data["names"] == ["notes.txt"] and data["uploadCount"] == 1  # nothing else was even attempted
    assert [r["name"] for r in data["view"]["rows"]] == ["notes.txt"]
    assert not (uploads(tree) / "setup.exe").exists() and (uploads(tree) / "notes.txt").exists()


def test_more_than_5_attachments_is_refused_and_assign_carries_exactly_5(tree):
    data = run(tree, "max5")
    assert set(data["pickRows"]) >= {"u1.txt", "u2.txt", "u3.txt", "成果.txt", "n1.bin", "n2.bin", "n3.bin"}
    assert len(data["afterPick"]["rows"]) == 5  # 3 new + only 2 of the 3 picked
    assert any("最多 5" in n for n in data["afterPick"]["notes"])
    assert len(data["afterSixth"]["rows"]) == 5 and any("最多 5" in n for n in data["afterSixth"]["notes"])
    assert data["extraUploadReqs"] == 0
    names = [r["name"] for r in data["afterPick"]["rows"]]
    attach = data["assign"]["attach"]
    assert len(attach) == 5 and [Path(p).name for p in attach] == names
    assert all(Path(p).parent == uploads(tree).resolve() and Path(p).is_file() for p in attach)
    assert "共 5 個" in data["confirmText"]


def test_send_is_disabled_until_all_files_finish(tree):
    data = run(tree, "busy")
    assert data["busySend"]["disabled"] is True and data["busySend"]["text"] == "附件未就緒"
    assert "還沒傳完" in data["busyView"]["text"]
    assert "附件還沒傳完" in data["msg"] and data["assignWhileBusy"] == 0 and data["confirmOpen"] is False
    assert data["readySend"]["disabled"] is False
    assert [r["offset"] for r in data["reqs"]] == [0, 1000000, 2000000]
    assert (uploads(tree) / "slow.bin").read_bytes() == pattern(2500000)


def test_segment_retries_3_times_then_fails_and_manual_retry_recovers(tree):
    data = run(tree, "retry")
    flaky = data["flakyReqs"]
    assert [r["offset"] for r in flaky] == [0, 0, 0, 1000000, 2000000]  # two lost first tries, then 3 segments
    assert data["deadReqs"] == 4  # one try plus three retries, then the row says failed
    dead = [r for r in data["deadView"]["rows"] if r["name"] == "dead.bin"][0]
    assert "失敗" in dead["text"] and "連不上總控台" in dead["text"]
    assert data["sendWhenFailed"]["disabled"] is True
    assert (uploads(tree) / "flaky.bin").read_bytes() == pattern(2500000, 1)
    assert (uploads(tree) / "dead.bin").read_bytes() == pattern(5000, 2)
    assert data["sendAfterRetry"]["disabled"] is False
    assert len(data["finalView"]["rows"]) == 2


def test_removing_a_file_stops_its_later_segments_and_touches_no_file(tree):
    before = sorted(p.name for p in uploads(tree).iterdir())
    data = run(tree, "remove")
    assert data["afterRemove"]["rows"] == [] and data["view"]["rows"] == []
    assert data["reqs"] == 1  # the in-flight first segment finished, no later segment was sent
    assert sorted(p.name for p in uploads(tree).iterdir() if p.name != ".partial") == before
    assert not (uploads(tree) / "gone.bin").exists()
    assert data["sendState"]["disabled"] is False


def test_hostile_file_names_stay_text(tree):
    data = run(tree, "hostile")
    rows = {r["name"]: r["text"] for r in data["view"]["rows"]}
    assert len(rows) == 3
    assert all("失敗" in rows[n] and "BAD_ARG" in rows[n] for n in rows if n.startswith("<"))
    ok_name = data["acceptedName"]
    assert "完成" in rows[ok_name] and ok_name in rows[ok_name]  # shown verbatim as text, never parsed
    assert (uploads(tree) / ok_name).is_file()
    assert ok_name in data["cfgUploads"]
    assert not any(n.startswith("<") for n in (p.name for p in uploads(tree).iterdir()))


def test_team_task_dialog_attaches_files_to_the_pm_run_start(tree):
    data = run(tree, "team", teams=True)
    assert data["okWhileBusy"] is True and data["okWhenDone"] is False
    final = uploads(tree, "editor") / "plan.txt"
    assert final.read_bytes() == pattern(5000, 3)
    start = data["runStart"]
    assert start["kind"] == "team" and start["team"] == "video" and start["confirm"] == "RUN"
    assert start["attach"] == [str(final.resolve())] and start["request"] == "做一支短片"
    assert data["assignCount"] == 0  # the old single-assign-to-PM path is gone
    assert "plan.txt" in data["confirmText"] and "團隊" in data["confirmText"]
    assert [r["bot"] for r in data["upload"]] == ["editor"]
