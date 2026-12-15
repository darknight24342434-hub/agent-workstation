import ast
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(forge, "BOTS", tmp_path / "bots")
    monkeypatch.setattr(forge, "TASKS", tmp_path / "tasks")
    monkeypatch.setattr(forge, "CEO_LOG", tmp_path / "ceo_log.jsonl")
    monkeypatch.setattr(forge, "TALK_ROOT", tmp_path / "talk")
    monkeypatch.setattr(forge, "today", lambda: "2026-10-15")
    # A missed stub is an immediate failure, never a real engine/process call.
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected model or process invocation")
    monkeypatch.setattr(forge, "engine_once", forbidden)
    monkeypatch.setattr(forge.subprocess, "run", forbidden)
    monkeypatch.setattr(forge.subprocess, "Popen", forbidden)
    return tmp_path


def legacy(bid="writer", engine="codex", model="gpt-5.6-luna"):
    d = forge.bot_dir(bid)
    profile = dict(id=bid, name="測試", role="查證", engine=engine, model=model,
                   created_at="2026-10-14T12:00:00+08:00", created_by="ceo", extra="保留欄位")
    text = ("# 舊記憶\n\n<!-- 說明 -->\n"
            "- (2026-10-14) 由 CEO 建立，職務：查證\n"
            "- (2026-10-14) 歷史證據\n非標準原文也保留\n")
    forge.write_utf8(d / "profile.json", json.dumps(profile, ensure_ascii=False) + "\n")
    forge.write_utf8(d / "memory.md", text)
    forge.write_utf8(d / "extra" / "evidence.txt", "附加資料\n")
    (d / "empty").mkdir()
    return d, profile, text


def create(bid="new", engine="codex", model=None):
    forge.cmd_create(SimpleNamespace(id=bid, name="新夥伴", role="查證", engine=engine, model=model))
    return forge.bot_dir(bid)


def snapshot(d):
    return {p.relative_to(d).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in d.rglob("*") if p.is_file()}


def test_migrate_backup_content_and_idempotency(isolated, capsys):
    d, old_profile, old_memory = legacy()
    before = forge.tree_hashes(d)
    backup = forge.migrate_bot("writer")
    assert forge.tree_hashes(backup) == before
    assert (backup / "empty").is_dir()
    b = forge.load_bot("writer")
    assert b["schema_version"] == 2 and b["model"] == "gpt-6-astra"
    assert b["box"] == "local-box" and b["projects"] == [] and b["avatar"] is None
    assert b["updated_at"] and b["created_at"] == old_profile["created_at"]
    assert b["extra"] == "保留欄位"
    assert not (d / "memory.md").exists()
    assert (d / "memory.md.bak_v1").read_text(encoding="utf-8") == old_memory
    assert (d / "memory/profile.md").read_text(encoding="utf-8") == "- (2026-10-14) 由 CEO 建立，職務：查證\n"
    log = (d / "memory/log.md").read_text(encoding="utf-8")
    assert "歷史證據" in log and "非標準原文也保留" in log and "<!-- 說明 -->" in log
    assert log.count("型號由 gpt-5.6-luna 改為 gpt-6-astra（CEO 定案 D7）") == 1
    assert (d / "memory/note.md").read_bytes() == b""
    assert (d / "uploads").is_dir() and not list((d / "uploads").iterdir())
    assert (d / "routines/README.md").is_file()
    for name in ("channels", "skills"):
        assert json.loads((d / (name + ".json")).read_text(encoding="utf-8")) == {name: []}
    before_repeat = snapshot(forge.BOTS)
    forge.cmd_migrate(SimpleNamespace(id=None, all=True))
    assert snapshot(forge.BOTS) == before_repeat
    assert "SKIP: writer" in capsys.readouterr().out


@pytest.mark.parametrize("engine,model,wanted", [
    ("codex", "gpt-5.6", "gpt-6-astra"), ("codex", "gpt-6-astra", "gpt-6-astra"),
    ("claude", "gpt-5.6-custom", "gpt-5.6-custom"), ("agy", "gemini-3.8-flash-low", "gemini-3.8-flash-low")])
def test_model_migration_scope(isolated, engine, model, wanted):
    d, _, _ = legacy(engine=engine, model=model)
    forge.migrate_bot("writer")
    assert forge.load_bot("writer")["model"] == wanted
    assert ("型號由" in (d / "memory/log.md").read_text(encoding="utf-8")) == (wanted != model)


@pytest.mark.parametrize("engine,wanted", [("codex", "gpt-6.1-sol"), ("claude", "haiku"), ("agy", "gemini-4-neon-low")])
def test_create_v2(isolated, engine, wanted):
    d = create(engine=engine)
    assert forge.load_bot("new")["model"] == wanted
    assert "由 CEO 建立" in (d / "memory/profile.md").read_text(encoding="utf-8")
    assert (d / "memory/log.md").read_bytes() == b""
    assert not (d / "memory.md").exists()


def test_v1_refused_by_loader_and_list(isolated, capsys):
    legacy()
    for call in (lambda: forge.load_bot("writer"), lambda: forge.cmd_list(None)):
        with pytest.raises(SystemExit):
            call()
        assert "BOT_V1: 先跑 forge.py migrate writer" in capsys.readouterr().out


def test_missing_memory_directory_refused(isolated, capsys):
    d, b, _ = legacy()
    b["schema_version"] = 2
    forge.write_utf8(d / "profile.json", json.dumps(b))
    with pytest.raises(SystemExit):
        forge.load_bot("writer")
    assert "BOT_V1" in capsys.readouterr().out


def test_remember_dedupe_limit_and_note_validation(isolated):
    d = create()
    assert forge.remember("new", "記錄")
    before = snapshot(d)
    assert not forge.remember("new", "記錄")
    assert snapshot(d) == before
    for i in range(39):
        forge.remember("new", "事實 %d" % i, "profile")
    assert len((d / "memory/profile.md").read_text(encoding="utf-8").splitlines()) == 40
    before = snapshot(d)
    assert not forge.remember("new", "事實 0", "profile")
    with pytest.raises(SystemExit):
        forge.remember("new", "超額", "profile")
    assert snapshot(d) == before
    for bad in ("無期限", "[until 2026-02-30] 無效日期"):
        with pytest.raises(SystemExit):
            forge.remember("new", bad, "note")
    assert forge.remember("new", "[until 2026-10-15] 今日有效", "note")
    with pytest.raises(SystemExit):
        forge.remember("new", "x", "../other")


def seed_context(bid):
    for i in range(10):
        forge.remember(bid, "歷史-%02d" % i)
    forge.remember(bid, "[until 2026-10-14] 過期備忘", "note")
    forge.remember(bid, "[until 2026-10-15] 今日備忘", "note")
    forge.remember(bid, "[until 2026-10-16] 未來備忘", "note")


def assert_context(text):
    assert "由 CEO 建立" in text and "歷史-02" in text and "歷史-09" in text
    assert "歷史-00" not in text and "歷史-01" not in text and "過期備忘" not in text
    assert "今日備忘" in text and "未來備忘" in text


def test_context_is_read_only_and_show_reads_all(isolated, capsys):
    d = create()
    seed_context("new")
    before = snapshot(d)
    assert_context(forge.memory_context("new"))
    assert snapshot(d) == before
    forge.cmd_show(SimpleNamespace(id="new"))
    output = capsys.readouterr().out
    assert all("=== memory/%s.md ===" % t in output for t in forge.MEMORY_TIERS)
    assert "過期備忘" in output  # show is a full audit view


def test_assign_prompt_uses_all_tiers(isolated, monkeypatch):
    create()
    seed_context("new")
    calls = []
    def engine(b, prompt, cwd):
        calls.append(prompt)
        return "stub 結果"
    monkeypatch.setattr(forge, "engine_once", engine)
    forge.cmd_assign(SimpleNamespace(bot="new", task="測試任務", local=True))
    assert len(calls) == 1
    assert_context(calls[0])
    results = list(forge.TASKS.glob("*/result.md"))
    assert len(results) == 1 and results[0].read_text(encoding="utf-8") == "stub 結果\n"


def test_pair_prompt_uses_all_tiers_without_processes(isolated, monkeypatch):
    for bid in ("writer", "auditor"):
        create(bid)
        seed_context(bid)
    calls = []
    def run(cmd, **kw):
        assert kw["stdin"] == subprocess.DEVNULL
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="stub", stderr="")
    monkeypatch.setattr(forge.subprocess, "run", run)
    monkeypatch.setattr(forge.toolpath, "resolve", lambda name: Path("stub-executable"))
    monkeypatch.setattr(forge, "spawn_bg", lambda *a: 123)
    monkeypatch.setattr(forge, "render_live", lambda *a: isolated / "stub.html")
    forge.cmd_pair(SimpleNamespace(exec="writer", qa="auditor", thread="test_pair", task="測試",
                                  max_turns=8, ttl=60, deliverable=None, wait=12, no_open=True))
    assert len(calls) == 2
    for flag in ("--role-a", "--role-b"):
        assert_context(calls[0][calls[0].index(flag) + 1])


def test_partial_migration_refuses_overwrite(isolated):
    d, _, _ = legacy()
    forge.write_utf8(d / "memory/log.md", "不要覆寫\n")
    before = snapshot(d)
    with pytest.raises(SystemExit):
        forge.migrate_bot("writer")
    assert snapshot(d) == before


def test_failed_backup_does_not_modify_bot(isolated, monkeypatch):
    d, _, _ = legacy()
    before = snapshot(d)
    def broken_copy(*args, **kwargs):
        raise OSError("backup unavailable")
    monkeypatch.setattr(forge.shutil, "copytree", broken_copy)
    with pytest.raises(OSError):
        forge.migrate_bot("writer")
    assert snapshot(d) == before


def test_subprocesses_always_have_devnull():
    tree = ast.parse(Path(forge.__file__).read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"
             and n.func.attr in ("run", "Popen")]
    assert calls
    for call in calls:
        stdin = next((k.value for k in call.keywords if k.arg == "stdin"), None)
        assert isinstance(stdin, ast.Attribute) and stdin.attr == "DEVNULL"


@pytest.mark.parametrize("bid", ["../escape", "Bad", "ok\n", "_backup", ""])
def test_invalid_bot_id(isolated, bid):
    with pytest.raises(SystemExit):
        forge.bot_dir(bid)
