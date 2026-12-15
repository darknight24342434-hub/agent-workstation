"""WU8b 測試共用：run fixture 資料、資料樹、啟動 dev_server 並跑 node 驅動的 run()。
原用途：任務看板、run 流程樹、Operator控制、主 CEO 入口、團隊任務改接 run-start。
真的執行 index.html 的內嵌腳本（node + 小型 DOM 替身，不是瀏覽器：沒有排版、沒有 CSS），後端是真的 dev_server
（只綁 127.0.0.1、指向臨時資料樹）；runs 資料與 run-start／run-control 走 BOTFORGE_DEV_RUNS_FIXTURE 的假資料夾，
不啟動任何真實 run、不連 8791。"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

import dev_server
import devtree
import toolpath
from devtree import HOSTILE, HOSTILE_NAME
from test_dev_server import TOKEN, WEB

DRIVER = WEB / "tests" / "wu8b_dom_driver.js"
A = "run_20261015_100000_aaaaaa"   # chief run, paused by the operator, with a child team run
C = "run_20261015_100100_cccccc"   # child team run (video), held by its parent
D = "run_20261015_100200_dddddd"   # chief run, running
E = "run_20261015_090000_eeeeee"   # chief run, done
F = "run_20261015_080000_ffffff"   # team run, failed
G = "run_20261015_070000_999999"   # a run folder the engine could not read (status error)


def step(sid, typ, bot, status, deps=None, **kw):
    out = dict(id=sid, type=typ, bot=bot, task_id=None, job_id=None, status=status, depends_on=deps or [], error=None,
               result_path=None, retries=0, team=None, added=None, cross_team=None, child_run_id=None, state=None,
               qc_status=None)
    out.update(kw)
    return out


def child_view():
    return dict(
        run_id=C, kind="team", team="video", status="paused", pause_reason="上層暫停", request="做影片 " + HOSTILE,
        require=[], dispatched=2, max_tasks=15, created_at="2026-10-15T10:01:00", parent=dict(run_id=A, step="a1"),
        plan=dict(items=[dict(id="i1", bot="scout", task="挑素材", deliverable="清單", acceptance="五項", depends_on=[]),
                         dict(id="i2", bot="writer", task="寫稿", deliverable="稿", acceptance="一頁", depends_on=["i1"])],
                  integrate="合併"),
        final_result=None,
        steps=[step("plan", "plan", "editor", "qc_pass", task_id="task_c_plan", job_id="job_c_plan"),
               step("i1", "item", "scout", "dispatched", [], task_id="task_c_i1", job_id="job_c_i1",
                    state="executed", qc_status="RUNNING"),
               step("i2", "item", "writer", "pending", ["i1"]),
               step("integrate", "integrate", "editor", "pending", ["i1", "i2"])])


def chief_view():
    kid = child_view()
    return dict(
        run_id=A, kind="chief", team=None, status="paused", pause_reason="Operator手動暫停",
        request=HOSTILE + "\n" + "要很多東西 " * 60, require=["team:video", "bot:writer"], dispatched=5, max_tasks=15,
        created_at="2026-10-15T10:00:00", parent=None,
        plan=dict(items=[dict(id="a1", to="team:video", brief="做影片", depends_on=[]),
                         dict(id="a2", to="bot:writer", brief="寫稿", depends_on=["a1"])], integrate="合併成一份"),
        final_result=None,
        steps=[step("plan", "plan", "chief", "qc_pass", task_id="task_a_plan", job_id="job_a_plan"),
               step("a1", "team", None, "dispatched", [], team="video", child_run_id=C, child=kid),
               step("a2", "item", "writer", "failed", ["a1"], task_id="task_20261015_100500_writer",
                    job_id="job_20261015_100500", error="ATTACH_TOO_MANY: <b>boom</b> " + HOSTILE),
               step("a3", "item", "scout", "pending", [], added=True),
               step("integrate", "integrate", "chief", "pending", ["a1", "a2", "a3"])])


def summary(run_id, kind, team, status, dispatched, request, parent=None, max_tasks=15, reason=None):
    return dict(run_id=run_id, kind=kind, team=team, status=status, dispatched=dispatched, max_tasks=max_tasks,
                created_at="2026-10-15T10:00:00", request=request, parent=parent, pause_reason=reason)


def build_runs(root, folder, max_tasks=15):
    folder.mkdir(parents=True, exist_ok=True)
    rows = [
        summary(D, "chief", None, "running", 3, "資" * 90, max_tasks=max_tasks),
        summary(A, "chief", None, "paused", 5, HOSTILE[:80], max_tasks=max_tasks, reason="Operator手動暫停"),
        summary(C, "team", "video", "paused", 2, "做影片", parent=A, max_tasks=max_tasks, reason="上層暫停"),
        summary(E, "chief", None, "done", 7, "已完成的需求", max_tasks=max_tasks),
        summary(F, "team", "video", "failed", 4, "失敗的需求", max_tasks=max_tasks, reason="步驟 i1 失敗"),
        dict(run_id=G, kind="?", team=None, status="error", dispatched=0, max_tasks=max_tasks, created_at="",
             request="", parent=None, pause_reason="run %s 載入失敗（JSONDecodeError）" % G),
    ]
    devtree.putj(folder / "runs.json", rows)
    devtree.putj(folder / ("%s.json" % A), chief_view())
    devtree.putj(folder / ("%s.json" % C), child_view())
    devtree.putj(folder / ("%s.json" % D), dict(
        run_id=D, kind="chief", team=None, status="running", pause_reason=None, request="跑起來的需求", require=[],
        dispatched=3, max_tasks=max_tasks, created_at="2026-10-15T10:02:00", parent=None,
        plan=dict(items=None, integrate=""), final_result=None,
        steps=[step("plan", "plan", "chief", "dispatched", task_id="task_d_plan", job_id="job_d_plan", state="accepted")]))
    devtree.putj(folder / ("%s.json" % E), dict(
        run_id=E, kind="chief", team=None, status="done", pause_reason=None, request="已完成的需求", require=[],
        dispatched=7, max_tasks=max_tasks, created_at="2026-10-15T09:00:00", parent=None,
        plan=dict(items=[dict(id="a1", to="bot:writer", brief="寫", depends_on=[])], integrate="合"),
        final_result="F:/x/final.md",
        steps=[step("plan", "plan", "chief", "qc_pass"), step("a1", "item", "writer", "qc_pass", [], result_path="F:/x/a1.md"),
               step("integrate", "integrate", "chief", "qc_pass", ["a1"], result_path="F:/x/final.md")]))
    devtree.putj(root / "ids.json", dict(chiefRun=A, childRun=C, runningRun=D, doneRun=E, failedRun=F))
    return folder


@pytest.fixture
def tree(tmp_path):
    root = devtree.build(tmp_path / "tree")
    devtree.add_bot(root, "chief", "主CEO", "總指揮", model="claude-opus-5-5")
    devtree.add_bot(root, "extra", "外援", "隊外幫手")
    return root


def run(root, scenario, hash_="", chief="chief", max_tasks=15, hostile=True):
    fixture = str(devtree.teams_fixture(root / "teams.json", hostile=hostile, chief=chief))
    runs_dir = build_runs(root, root / "runs_fixture", max_tasks=max_tasks)
    ctx = dev_server.Context(dev_server.make_subprocess_runner(root, toolpath.resolve("python")), token=TOKEN,
                             teams_fixture=fixture, runs_fixture=runs_dir)
    srv = dev_server.make_server(ctx, 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        argv = [str(toolpath.resolve("node")), str(DRIVER), base, str(WEB / "index_v1_tabs.html"), str(root), scenario]
        if hash_:
            argv.append(hash_)
        out = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=240)
        assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
        data = json.loads(out.stdout.decode("utf-8"))
    finally:
        srv.shutdown()
        srv.server_close()
    # every scenario: nothing parsed markup, no script/img/iframe element exists, no alert ran
    assert data["violations"] == [] and data["alerts"] == []
    assert not {"script", "img", "iframe", "foreignobject"} & set(data["created"])
    data["calls"] = calls(runs_dir)
    dump = os.environ.get("WU8B_DUMP")  # evidence only: keep every scenario output as a file
    if dump:
        Path(dump).mkdir(parents=True, exist_ok=True)
        name = "%s_%s.json" % (scenario, len(list(Path(dump).glob(scenario + "_*.json"))) + 1)
        (Path(dump) / name).write_bytes(json.dumps(dict(data, scenario=scenario, hash=hash_), ensure_ascii=False).encode("utf-8"))
    data["runs_dir"] = runs_dir
    return data


def calls(runs_dir):
    path = Path(runs_dir) / "calls.jsonl"
    if not path.exists():
        return []
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]
