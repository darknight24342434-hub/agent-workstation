"""W6b offline coverage: exact protected scope, real file hashes and assign contract."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import forge
import fusion_client
import protected_compare


def save(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    assert path.read_bytes() == text.encode("utf-8")


@pytest.fixture
def layout(tmp_path, monkeypatch):
    root = tmp_path / "project space"
    monkeypatch.setattr(forge, "HERE", root)
    monkeypatch.setattr(forge, "BOTS", root / "bots")
    monkeypatch.setattr(forge, "TASKS", root / "tasks")
    monkeypatch.setattr(forge, "CEO_LOG", root / "ceo_log.jsonl")
    monkeypatch.setattr(forge, "TALK_ROOT", tmp_path / "talk space")
    paths = [root / "DECISIONS.md", root / "docs/phase1-contract.md",
             forge.BOTS / "_user_memory.md"]
    for path in paths:
        save(path, "protected")
    for bid in ("worker", "other"):
        bot = forge.BOTS / bid
        save(bot / "profile.json", json.dumps(dict(
            schema_version=2, id=bid, name=bid, role="check", engine="codex",
            model="gpt-6-astra", box="local-box")))
        forge.init_v2_layout(bot, "durable memory", "runtime log")
        save(bot / "routines/daily/automation.json", "{}")
        save(bot / "uploads/evidence.txt", "attachment")
        paths += [bot / "profile.json", bot / "memory/profile.md"]
    for name in ("pair_one", "custom-thread"):
        path = forge.TALK_ROOT / name / "thread.json"
        save(path, "{}")
        save(path.with_name("001_worker.md"), "message")
        paths.append(path)
    save(forge.BOTS / "_backup_v1/worker/profile.json", "{}")
    save(forge.TALK_ROOT / "pending/readme.md", "no thread yet")
    return root, paths


def baseline(layout):
    root, _ = layout
    path = root / "tasks/sample/protected_before.json"
    forge.protected_baseline(path)
    return path


def test_exact_scope_includes_executing_bot_and_excludes_runtime(layout):
    before = baseline(layout)
    raw = before.read_bytes()
    value = json.loads(raw)
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert {r["path"] for r in value["files"]} == {str(p.absolute()) for p in layout[1]}
    for row in value["files"]:
        path = Path(row["path"])
        assert path.is_absolute() and row["exists"]
        assert row["bytes"] == len(path.read_bytes())
        assert row["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_unchanged_and_runtime_updates_are_zero(layout, capsys):
    before = baseline(layout)
    for bid in ("worker", "other"):
        for rel in ("memory/log.md", "routines/daily/automation.json", "uploads/evidence.txt"):
            save(forge.BOTS / bid / rel, "legitimate update")
    assert protected_compare.main(["--before", str(before), "--out", str(layout[0] / "output")]) == 0
    assert capsys.readouterr().out == "PROTECTED_DIFF: 0\n"
    after = json.loads((layout[0] / "output/protected_after.json").read_bytes())
    assert after["summary"] == "PROTECTED_DIFF: 0"
    assert all(row["same"] for row in after["files"])


@pytest.mark.parametrize("target", ["own_profile", "own_memory", "other_profile", "thread", "decision"])
@pytest.mark.parametrize("change", ["same_size_edit", "delete"])
def test_changed_or_deleted_file_is_identified(layout, capsys, target, change):
    before = baseline(layout)
    path = {
        "own_profile": forge.BOTS / "worker/profile.json",
        "own_memory": forge.BOTS / "worker/memory/profile.md",
        "other_profile": forge.BOTS / "other/profile.json",
        "thread": forge.TALK_ROOT / "pair_one/thread.json",
        "decision": layout[0] / "DECISIONS.md",
    }[target]
    old = path.read_bytes()
    if change == "delete":
        path.rename(path.with_name(path.name + ".saved"))
    else:
        path.write_bytes(bytes([old[0] ^ 1]) + old[1:])
    out = layout[0] / "output"
    assert protected_compare.main(["--before", str(before), "--out", str(out)]) == 1
    assert capsys.readouterr().out == "PROTECTED_DIFF: 1\n"
    after = json.loads((out / "protected_after.json").read_bytes())
    changed = [row for row in after["files"] if not row["same"]]
    assert len(changed) == 1 and changed[0]["path"] == str(path)
    assert changed[0]["before_bytes"] == len(old)
    assert changed[0]["before_sha256"] == hashlib.sha256(old).hexdigest()
    assert changed[0]["after_exists"] == (change != "delete")
    if change == "delete":
        assert changed[0]["after_bytes"] is None and changed[0]["after_sha256"] is None
    else:
        assert changed[0]["after_bytes"] == len(old)
        assert changed[0]["after_sha256"] != changed[0]["before_sha256"]


def test_original_absence_and_new_file(layout):
    path = forge.BOTS / "_user_memory.md"
    path.rename(path.with_suffix(".saved"))
    before = baseline(layout)
    assert protected_compare.compare(before, layout[0] / "out")["different_files"] == 0
    save(path, "created")
    assert protected_compare.compare(before, layout[0] / "out")["different_files"] == 1


def test_new_thread_not_in_dispatch_snapshot(layout):
    before = baseline(layout)
    save(forge.TALK_ROOT / "later/thread.json", "{}")
    assert protected_compare.compare(before, layout[0] / "out")["different_files"] == 0


def test_read_error_is_difference(layout, monkeypatch):
    before = baseline(layout)
    original = Path.read_bytes
    target = layout[1][0]
    def read(path):
        if path == target:
            raise PermissionError("denied")
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", read)
    after = protected_compare.compare(before, layout[0] / "out")
    changed = [r for r in after["files"] if not r["same"]]
    assert len(changed) == 1 and changed[0]["error"] == "PermissionError"


def test_output_cannot_overwrite_baseline_or_protected_file(layout):
    before = baseline(layout)
    collision = layout[0] / "collision/protected_after.json"
    save(collision, before.read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="COLLISION"):
        protected_compare.compare(collision, collision.parent)
    protected_compare.write_baseline([collision], before)
    with pytest.raises(ValueError, match="COLLISION"):
        protected_compare.compare(before, collision.parent)


def test_assign_snapshot_precedes_submit_and_prompt_contract(layout, monkeypatch):
    calls = []
    runtime = layout[0] / "runtime space/python.exe"
    def resolve(name):
        calls.append(("resolve", name))
        return runtime if name == "python" else layout[0] / (name + ".exe")
    monkeypatch.setattr(forge.toolpath, "resolve", resolve)
    monkeypatch.setattr(fusion_client, "health", lambda: calls.append(("health", None)))
    monkeypatch.setattr(fusion_client, "validate", lambda body: calls.append(("validate", body)))
    before_paths = []
    def submit(body):
        calls.append(("submit", body))
        paths = list(forge.TASKS.glob("*/protected_before.json"))
        assert len(paths) == 1
        before_paths.extend(paths)
        snapshot = json.loads(paths[0].read_bytes())
        assert {r["path"] for r in snapshot["files"]} == {str(p) for p in layout[1]}
        assert protected_compare.compare(paths[0], layout[0] / "submit-check")["different_files"] == 0
        return dict(job_id="job_20261015_120000", result_path=str(layout[0] / "result.md"))
    monkeypatch.setattr(fusion_client, "submit", submit)
    source = layout[0] / "attachment.txt"
    save(source, "attached contents")
    args = SimpleNamespace(bot="worker", task="scoped task", local=False, attach=[str(source)],
                           from_routine=None, step_limit=60, token_limit=600000)
    assert forge.cmd_assign(args) == 0
    assert [c[0] for c in calls] == ["resolve", "resolve", "health", "validate", "submit"]
    body = calls[-1][1]
    prompt = body["task"]
    before = before_paths[0]
    assert str(before) in prompt
    expected = '& "%s" "%s" --before "%s" --out "%s"' % (
        runtime, forge.HERE / "protected_compare.py", before, forge.BOTS / "worker/uploads")
    assert expected in prompt
    after_name = "protected_after_%s.json" % before.parent.name
    assert "PROTECTED_DIFF: n" in prompt and after_name in prompt
    assert expected + " --out-name " + after_name in prompt
    assert "不得改其他 bot、thread.json、DECISIONS 或 MEMORY" not in prompt
    assert "若 n 不是 0，必須逐檔說明原因" in prompt
    assert "位元組與雜湊均須讀取實檔計算" in prompt
    assert 'source="bot-memory"' in prompt and 'source="ceo"' in prompt
    assert "durable memory" in prompt and "scoped task" in prompt
    assert str(next((forge.BOTS / "worker/uploads").glob("*_attachment.txt"))) in prompt
    assert "result_path" in prompt and "不得把結果檔自身列為產物" in prompt
    assert (body["qc"], body["pm"], body["stepLimit"], body["tokenLimit"]) == (
        "claude", "BotForge/worker", 60, 600000)  # codex executor -> QC ladder first rung


def test_snapshot_failure_prevents_submit(layout, monkeypatch):
    monkeypatch.setattr(forge.toolpath, "resolve", lambda name: layout[0] / (name + ".exe"))
    def failed(*args):
        raise OSError("baseline write failed")
    monkeypatch.setattr(protected_compare, "write_baseline", failed)
    def forbidden(*args):
        pytest.fail("Submission must not follow failed snapshot")
    monkeypatch.setattr(fusion_client, "health", forbidden)
    monkeypatch.setattr(fusion_client, "submit", forbidden)
    args = SimpleNamespace(bot="worker", task="scoped task", local=False, attach=[],
                           from_routine=None, step_limit=60, token_limit=600000)
    with pytest.raises(OSError, match="baseline write failed"):
        forge.cmd_assign(args)


@pytest.mark.parametrize("operation", [fusion_client.validate, fusion_client.submit])
def test_pytest_real_submission_rejected_before_token(layout, monkeypatch, operation, rejected_endpoint):
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "w6b guard")
    monkeypatch.setenv("FAKE_BASE", rejected_endpoint)
    monkeypatch.setattr(fusion_client, "BASE", rejected_endpoint)
    def forbidden():
        pytest.fail("Token access forbidden for real test submission")
    monkeypatch.setattr(fusion_client, "session_token", forbidden)
    with pytest.raises(fusion_client.FusionError, match="TEST_REAL_SUBMIT_FORBIDDEN"):
        operation({})
