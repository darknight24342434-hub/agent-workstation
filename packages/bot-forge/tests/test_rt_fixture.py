"""Prove cached test setup retains the real creation output byte for byte."""
import forge
import test_wu8a_teamrun as support


def test_fixture_snapshot_matches_real_creation_and_keeps_empty_directories(tmp_path, monkeypatch, fixed_now):
    monkeypatch.setattr(support, "_BOT_SETUP_CACHE", {})
    monkeypatch.setattr(support, "BOT_IDS", ["chief", "editor", "scout"])
    real = forge.create_bot
    calls = []
    def create(*args, **kwargs):
        calls.append(args[0])
        return real(*args, **kwargs)
    monkeypatch.setattr(forge, "create_bot", create)
    snapshots = []
    for name in ("fresh", "cached"):
        root = tmp_path / name
        root.mkdir()
        monkeypatch.setattr(forge, "BOTS", root / "bots")
        monkeypatch.setattr(forge, "CEO_LOG", root / "ceo_log.jsonl")
        monkeypatch.setattr(forge, "LIVE_ROOT", root / "reports")
        support.Env(root, monkeypatch)
        snapshots.append((
            {str(p.relative_to(forge.BOTS)): p.read_bytes() for p in forge.BOTS.rglob("*") if p.is_file()},
            {str(p.relative_to(forge.BOTS)) for p in forge.BOTS.rglob("*") if p.is_dir()},
            forge.CEO_LOG.read_bytes()))
        assert all((forge.BOTS / bid / "uploads").is_dir() for bid in support.BOT_IDS)
        assert (forge.LIVE_ROOT / "index.html").is_file()
    assert calls == ["chief", "editor", "scout"]
    assert snapshots[0] == snapshots[1]
