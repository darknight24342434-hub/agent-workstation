"""Actual execution evidence is available on both run and single-task pages."""
import json

import wo3_support as W
from test_wo3_board_api import call


def test_actual_model_api_child_teams_and_single_task_are_read_only(tmp_path):
    tree = W.build(tmp_path / "tree")
    path = tree / "jobs" / (W.J_CI1 + ".job.json")
    data = json.loads(path.read_bytes())
    data.update(executor="claude", model="claude-opus-5-5", quota_switch=dict(to_executor="claude",
        to_model="claude-opus-5-5", reason="Codex 額度"))
    path.write_text(json.dumps(data), encoding="utf-8")
    before = (tree / "tasks" / W.T_CI1 / "job_ref.json").read_bytes()
    for payload in (dict(run_id=W.A, view="boss"), dict(run_id=W.C, view="eng"), dict(id=W.T_CI1, view="boss")):
        code, result = call(tree, "thread", payload)
        assert code == 0
        rows = result["head"]["executions"]
        row = next(r for r in rows if r["bot"] == "writer")
        assert row["requested_executor"] == "codex" and row["actual_executor"] == "claude" and row["changed"]
    assert (tree / "tasks" / W.T_CI1 / "job_ref.json").read_bytes() == before
