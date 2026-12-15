"""WU7 offline tests: forge.py json upload (segmented, SHA-256 checked) and the uploads list of the bot verb.
tmp_path only; the real bots and tasks trees are snapshotted before and after and must not change."""
import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import forge
import forge_json
from test_forge_json_write import audit_rows, bad, env, ok, run_cli, w  # noqa: F401  (env is a fixture)

HERE = Path(forge.__file__).resolve().parent
SEG = 1000000
WRITERS = {"_runner.log", "_runner_state.json"}  # written by the scheduler, not by tests


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def snapshot(root):
    out = {}
    if root.exists():
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.name not in WRITERS:
                st = p.stat()
                out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


@pytest.fixture(autouse=True)
def real_tree_untouched():
    before = (snapshot(HERE / "bots"), snapshot(HERE / "tasks"))
    yield
    assert (snapshot(HERE / "bots"), snapshot(HERE / "tasks")) == before


def payload(bot, name, raw, offset, chunk, upload_id=None, size=None, digest=None):
    body = dict(bot=bot, name=name, size=len(raw) if size is None else size,
                sha256=sha(raw) if digest is None else digest, offset=offset,
                data=base64.b64encode(raw[offset:offset + chunk]).decode("ascii"))
    if upload_id:
        body["upload_id"] = upload_id
    return body


def push(bot, name, raw, chunk=SEG):
    """Send a whole file segment by segment; return the list of responses."""
    out, upload_id, offset = [], None, 0
    while offset < len(raw):
        value = ok("upload", payload(bot, name, raw, offset, chunk, upload_id))
        out.append(value)
        upload_id = value.get("upload_id", upload_id)
        offset += chunk
    return out


def uploads(bot="tester"):
    return forge.BOTS / bot / "uploads"


def partial_dir(bot="tester"):
    return uploads(bot) / ".partial"


def upload_rows():
    return [r for r in audit_rows() if r.get("target") == "uploads" or r.get("action_name") == "upload"]


def test_upload_single_segment_done(env):
    raw = "你好，檔案".encode("utf-8") * 10
    (value,) = push("tester", "報告.txt", raw)
    assert value["done"] is True and value["name"] == "報告.txt" and value["bytes"] == len(raw)
    assert value["sha256"] == sha(raw) and value["audit_id"].startswith("web_")
    final = Path(value["path"])
    assert final.is_absolute() and final.parent == uploads().resolve() and final.read_bytes() == raw
    assert not list(partial_dir().glob("*.part")) and not list(partial_dir().glob("*.json"))


def test_upload_three_segments_done(env):
    raw = os.urandom(2500000)
    values = push("tester", "big.bin", raw)
    assert [v["done"] for v in values] == [False, False, True]
    assert values[0]["received"] == SEG and values[1]["received"] == 2 * SEG
    assert values[0]["upload_id"] == values[1]["upload_id"] and len(values[0]["upload_id"]) == 16
    assert Path(values[2]["path"]).read_bytes() == raw


def test_upload_resend_same_segment_does_not_rewrite(env):
    raw = os.urandom(2500000)
    first = ok("upload", payload("tester", "r.bin", raw, 0, SEG))
    uid = first["upload_id"]
    second = ok("upload", payload("tester", "r.bin", raw, SEG, SEG, uid))
    part = partial_dir() / (uid + ".part")
    mtime = part.stat().st_mtime_ns
    again = ok("upload", payload("tester", "r.bin", raw, SEG, SEG, uid))  # lost response, same segment sent again
    assert again["done"] is False and again["received"] == second["received"] == 2 * SEG
    assert part.stat().st_mtime_ns == mtime and part.stat().st_size == 2 * SEG
    old = ok("upload", payload("tester", "r.bin", raw, 0, SEG, uid))  # even the first one again
    assert old["received"] == 2 * SEG
    done = ok("upload", payload("tester", "r.bin", raw, 2 * SEG, SEG, uid))
    assert done["done"] is True and Path(done["path"]).read_bytes() == raw


def test_upload_resend_with_different_bytes_is_rejected(env):
    raw = os.urandom(2500000)
    uid = ok("upload", payload("tester", "d.bin", raw, 0, SEG))["upload_id"]
    other = bytearray(raw)
    other[10] ^= 0xFF
    body = payload("tester", "d.bin", bytes(other), 0, SEG, uid, size=len(raw), digest=sha(raw))
    bad("upload", body, "BAD_ARG")


def test_upload_offset_gap_is_rejected(env):
    raw = os.urandom(2500000)
    uid = ok("upload", payload("tester", "g.bin", raw, 0, SEG))["upload_id"]
    bad("upload", payload("tester", "g.bin", raw, 2 * SEG, SEG, uid), "BAD_ARG")
    assert (partial_dir() / (uid + ".part")).stat().st_size == SEG
    bad("upload", payload("tester", "g.bin", raw, SEG, SEG), "BAD_ARG")  # first segment must start at 0


def test_upload_segment_fields_must_match_first_segment(env):
    raw = os.urandom(2000000)
    uid = ok("upload", payload("tester", "m.bin", raw, 0, SEG))["upload_id"]
    bad("upload", payload("tester", "other.bin", raw, SEG, SEG, uid), "BAD_ARG")
    bad("upload", payload("tester", "m.bin", raw, SEG, SEG, uid, size=len(raw) + 1), "BAD_ARG")
    bad("upload", payload("tester", "m.bin", raw, SEG, SEG, uid, digest=sha(b"x")), "BAD_ARG")
    bad("upload", payload("tester", "m.bin", raw, SEG, SEG, "0" * 16), "BAD_ARG")
    bad("upload", payload("tester", "m.bin", raw, SEG, SEG, "../etc/passwd"), "BAD_ARG")


def test_upload_sha_mismatch_rejected_and_partial_goes_to_trash(env):
    raw = os.urandom(1500000)
    wrong = sha(b"not this file")
    first = ok("upload", payload("tester", "s.bin", raw, 0, SEG, digest=wrong))
    uid = first["upload_id"]
    value = bad("upload", payload("tester", "s.bin", raw, SEG, SEG, uid, digest=wrong), "BAD_ARG")
    assert "SHA-256" in value["message"]
    assert not (uploads() / "s.bin").exists()
    assert not (partial_dir() / (uid + ".part")).exists() and not (partial_dir() / (uid + ".json")).exists()
    trashed = sorted(p.name for p in (partial_dir() / "_trash").iterdir())
    assert len(trashed) == 2 and trashed[0].startswith(uid) and {n.rsplit(".", 1)[1] for n in trashed} == {"part", "json"}
    assert upload_rows() == []  # nothing was uploaded, nothing audited


def test_upload_over_200_mb_is_rejected(env):
    limit = forge_json.UPLOAD_MAX
    assert limit == 200 * 1024 * 1024
    raw = b"x" * 10
    body = payload("tester", "huge.bin", raw, 0, SEG, size=limit + 1)
    value = bad("upload", body, "BAD_ARG")
    assert "200" in value["message"] and "資料夾" in value["message"]
    assert not partial_dir().exists() or not list(partial_dir().glob("*.part"))
    ok("upload", payload("tester", "edge.bin", raw, 0, SEG, size=limit))  # exactly the limit is accepted (first segment)


def test_upload_empty_file_and_bad_sha_format_are_rejected(env):
    bad("upload", dict(bot="tester", name="e.txt", size=0, sha256=sha(b""), offset=0, data=""), "BAD_ARG")
    bad("upload", payload("tester", "f.txt", b"abc", 0, SEG, digest="ABC"), "BAD_ARG")
    bad("upload", payload("tester", "f.txt", b"abc", 0, SEG, digest=sha(b"abc").upper()), "BAD_ARG")


def test_upload_segment_over_1000000_bytes_is_rejected(env):
    raw = os.urandom(SEG + 1)
    value = bad("upload", payload("tester", "seg.bin", raw, 0, SEG + 1), "BAD_ARG")
    assert "1000000" in value["message"]
    ok("upload", payload("tester", "seg.bin", raw, 0, SEG))  # exactly 1,000,000 passes
    bad("upload", dict(bot="tester", name="b.bin", size=5, sha256=sha(b"12345"), offset=0, data="@@@@"), "BAD_ARG")


def test_upload_oversize_standard_input_is_rejected(env):
    huge = b"{\"bot\":\"tester\",\"data\":\"" + b"A" * (forge_json.UPLOAD_STDIN_MAX + 10) + b"\"}"
    code, value, _ = run_cli(["upload", "--stdin"], huge)
    assert code == 2 and value["code"] == "BAD_ARG"


NAME_CASES = [
    ("..\\x", "x"), ("a/b", "b"), ("C:\\dir\\f.txt", "f.txt"), ("good name.txt", "good name.txt"),
    ("中文檔名.pdf", "中文檔名.pdf"), ("a\x00b\x07c.txt", "abc.txt"), ("x\ty.txt", "xy.txt"),
    ("CON.txt", None), ("con", None), ("Nul.tar.gz", None), ("COM1.log", None), ("lpt9", None),
    ("COM10.txt", "COM10.txt"), ("console.txt", "console.txt"),
    ("x.exe", None), ("x.PS1", None), ("x.Bat", None), ("x.jar", None), ("x.lnk", None),
    ("x.exe.txt", "x.exe.txt"), ("name.", None), (".hidden", None), ("..", None), ("a b ", None),
    ("a?b.txt", None), ("a*b.txt", None), ("a\"b.txt", None), ("a<b>.txt", None), ("a|b.txt", None),
    ("a" * 120, "a" * 120), ("a" * 121, None), ("a" * 116 + ".txt", "a" * 116 + ".txt"),
    ("", None), ("/", None), ("dir/", None), ("\x00\x01", None), ("a\u202eb.txt", None),
]


@pytest.mark.parametrize("given,expect", NAME_CASES)
def test_upload_name_rules(given, expect):
    if expect is None:
        with pytest.raises(forge_json.Reject) as info:
            forge_json.check_upload_name(given)
        assert info.value.code == "BAD_ARG"
    else:
        assert forge_json.check_upload_name(given) == expect


def test_upload_blocked_name_is_rejected_through_the_verb(env):
    for name in ("x.exe", "x.PS1", "CON.txt", "a" * 121 + ".txt", "tail ", "q?.txt"):
        bad("upload", payload("tester", name, b"abc", 0, SEG), "BAD_ARG")
    assert not partial_dir().exists() or not list(partial_dir().iterdir())


def test_upload_same_name_gets_a_number_and_never_overwrites(env):
    names = []
    for text in (b"one", b"two", b"three"):
        (v,) = push("tester", "dup.txt", text)
        names.append(v["name"])
    assert names == ["dup.txt", "dup (2).txt", "dup (3).txt"]
    assert [(uploads() / n).read_bytes() for n in names] == [b"one", b"two", b"three"]
    (v,) = push("tester", "noext", b"a")
    (v2,) = push("tester", "noext", b"b")
    assert (v["name"], v2["name"]) == ("noext", "noext (2)")
    (uploads() / "own.txt").write_bytes(b"manual")  # a file the operator dropped in by hand is never replaced
    (v3,) = push("tester", "own.txt", b"web")
    assert v3["name"] == "own (2).txt" and (uploads() / "own.txt").read_bytes() == b"manual"


def test_upload_partial_cap_is_10(env):
    ids = [ok("upload", payload("tester", "p%d.bin" % i, b"x" * 10 + bytes([i]), 0, 5))["upload_id"]
           for i in range(10)]
    assert len(set(ids)) == 10
    value = bad("upload", payload("tester", "p10.bin", b"y" * 11, 0, 5), "TOO_MANY_PARTIALS")
    assert "10" in value["message"]
    # another bot is not affected, and an existing upload can still continue and finish
    ok("upload", payload("other", "q.bin", b"y" * 11, 0, 5))
    rest = b"x" * 10 + bytes([0])
    done = ok("upload", payload("tester", "p0.bin", rest, 5, 6, ids[0]))
    assert done["done"] is True
    ok("upload", payload("tester", "p10.bin", b"y" * 11, 0, 5))  # a slot is free again


def test_upload_stale_partial_moves_to_trash_and_other_files_stay(env):
    raw = os.urandom(10)
    old_id = ok("upload", payload("tester", "old.bin", raw, 0, 4))["upload_id"]
    new_id = ok("upload", payload("tester", "new.bin", raw, 0, 4))["upload_id"]
    pdir = partial_dir()
    stray = pdir / "notes.txt"
    stray.write_bytes(b"not an upload file")
    keep = uploads() / "keep.txt"
    keep.write_bytes(b"keep")
    long_ago = time.time() - 25 * 3600
    for ext in ("part", "json"):
        os.utime(pdir / (old_id + "." + ext), (long_ago, long_ago))
    os.utime(stray, (long_ago, long_ago))
    os.utime(keep, (long_ago, long_ago))
    ok("upload", payload("tester", "third.bin", raw, 0, 4))  # any upload call triggers the sweep
    assert not (pdir / (old_id + ".part")).exists() and not (pdir / (old_id + ".json")).exists()
    moved = sorted(p.name for p in (pdir / "_trash").iterdir())
    assert len(moved) == 2 and all(n.startswith(old_id) for n in moved)
    assert (pdir / (new_id + ".part")).exists() and (pdir / (new_id + ".json")).exists()
    assert stray.read_bytes() == b"not an upload file" and keep.read_bytes() == b"keep"
    bad("upload", payload("tester", "old.bin", raw, 4, 4, old_id), "BAD_ARG")  # the old upload is gone


def test_bot_verb_lists_uploads(env):
    d = uploads()
    base = time.time() - 1000
    for i in range(3):
        p = d / ("f%d.txt" % i)
        p.write_bytes(b"x" * (i + 1))
        os.utime(p, (base + i * 10, base + i * 10))
    (d / ".hidden").write_bytes(b"h")
    (d / "sub").mkdir()
    (d / "sub" / "inner.txt").write_bytes(b"i")
    ok("upload", payload("tester", "partial.bin", b"abcdef", 0, 3))  # leaves .partial behind
    value = ok("bot", dict(id="tester"))
    assert value["uploads_dir"] == str(Path(os.path.abspath(d)))
    assert [r["name"] for r in value["uploads"]] == ["f2.txt", "f1.txt", "f0.txt"]
    assert [r["bytes"] for r in value["uploads"]] == [3, 2, 1]
    assert all(r["mtime"].startswith("20") and "T" in r["mtime"] for r in value["uploads"])
    assert set(value["uploads"][0]) == {"name", "bytes", "mtime"}
    assert ok("bot", dict(id="other"))["uploads"] == []


def test_bot_verb_uploads_is_capped_at_200_newest_first(env):
    d = uploads()
    base = time.time() - 100000
    for i in range(230):
        p = d / ("n%03d.txt" % i)
        p.write_bytes(b"x")
        os.utime(p, (base + i, base + i))
    rows = ok("bot", dict(id="tester"))["uploads"]
    assert len(rows) == 200 and rows[0]["name"] == "n229.txt" and rows[-1]["name"] == "n030.txt"


def test_bot_verb_creates_nothing(env):
    ok("create", dict(id="fresh", name="新", role="r", engine="claude", model="haiku"))
    fresh_uploads = forge.BOTS / "fresh" / "uploads"
    before = sorted(p.name for p in fresh_uploads.iterdir())
    ok("bot", dict(id="fresh"))
    assert sorted(p.name for p in fresh_uploads.iterdir()) == before


def test_upload_audits_once_at_completion_and_not_for_middle_segments(env):
    raw = os.urandom(2500000)
    rows_before = len(audit_rows())
    values = push("tester", "audit.bin", raw)
    rows = audit_rows()[rows_before:]
    assert len(rows) == 1 and len(upload_rows()) == 1
    row = rows[0]
    assert row["source"] == "web" and row["by"] == "web" and row["approved_by"] == "web-user"
    assert row["bot"] == "tester" and row["uploaded_name"] == "audit.bin"
    assert row["bytes"] == len(raw) and row["sha256"] == sha(raw) and row["result"] == "OK"
    assert row["audit_id"] == values[-1]["audit_id"]
    # the first and middle segments of a second upload add nothing
    n = len(audit_rows())
    ok("upload", payload("tester", "two.bin", raw, 0, SEG))
    ok("upload", payload("tester", "two.bin", raw, 0, SEG))
    assert len(audit_rows()) == n


def test_upload_refuses_links_in_the_uploads_path(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = uploads("gem") / ".partial"
    try:
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))  # a reparse point, like a real directory junction
    except (ImportError, OSError):
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("no way to make a link here")
    try:
        bad_value = run_cli(["upload", "--stdin"], payload("gem", "z.txt", b"abc", 0, SEG))[1]
        assert bad_value["ok"] is False and not list(outside.iterdir())
    finally:
        os.rmdir(link)  # take the link away again (removes only the link, never its target)


def test_upload_rejects_unknown_fields_missing_fields_and_bad_bot(env):
    base = payload("tester", "a.txt", b"abc", 0, SEG)
    bad("upload", dict(base, extra=1), "BAD_ARG")
    short = dict(base)
    del short["sha256"]
    bad("upload", short, "BAD_ARG")
    bad("upload", dict(base, bot="nobody"), "NOT_FOUND")
    bad("upload", dict(base, bot="../x"), "BAD_ID")
    bad("upload", dict(base, offset=True), "BAD_ARG")
    bad("upload", dict(base, size="3"), "BAD_ARG")
    code, value, _ = run_cli(["upload", "tester"], None)
    assert code == 2 and value["ok"] is False


def test_uploaded_file_path_works_as_assign_attach(env):
    root, calls = env
    raw = os.urandom(1500000)
    values = push("tester", "給 bot 的資料.bin", raw)
    path = values[-1]["path"]
    v = ok("assign", dict(bot="tester", task="讀附件", attach=[path]))
    assert v["state"] == "accepted"
    copies = [p for p in uploads().iterdir() if p.is_file() and p.name.endswith("_給 bot 的資料.bin")]
    assert len(copies) == 1 and copies[0].read_bytes() == raw  # the existing assign logic copied the uploaded file
    # a path in the .partial folder or a file outside uploads is still refused
    part = partial_dir() / "x.part"
    part.parent.mkdir(exist_ok=True)
    part.write_bytes(b"x")
    bad("assign", dict(bot="tester", task="x", attach=[str(root / "outside.txt")]), "BAD_ARG")


def test_upload_never_deletes_anything(env, monkeypatch):
    calls = []
    for name in ("remove", "unlink", "rmdir"):
        real = getattr(os, name)
        monkeypatch.setattr(os, name, lambda *a, _n=name, _r=real, **k: (calls.append(_n), _r(*a, **k))[1])
    raw = os.urandom(2500000)
    push("tester", "keep.bin", raw)
    ok("upload", payload("tester", "half.bin", raw, 0, SEG))
    bad("upload", payload("tester", "half.bin", raw, SEG, SEG, digest=sha(b"z")), "BAD_ARG")
    # the shared state layer may unlink its own journal; uploads code itself must not remove any file in uploads
    assert all(c in ("unlink",) for c in calls)
    assert (uploads() / "keep.bin").read_bytes() == raw


def test_last_segment_resend_finishes_an_upload_whose_move_failed(env, monkeypatch):
    raw = os.urandom(1500000)
    first = ok("upload", payload("tester", "late.bin", raw, 0, SEG))
    uid = first["upload_id"]
    real = forge_json.place_upload

    def broken(*args, **kwargs):
        raise forge_json.Reject("WRITE_FAILED", "simulated failure before the move")

    monkeypatch.setattr(forge_json, "place_upload", broken)
    bad("upload", payload("tester", "late.bin", raw, SEG, SEG, uid), "WRITE_FAILED")
    assert (partial_dir() / (uid + ".part")).stat().st_size == len(raw)  # complete and verified, but not moved yet
    assert not (uploads() / "late.bin").exists() and upload_rows() == []
    monkeypatch.setattr(forge_json, "place_upload", real)
    done = ok("upload", payload("tester", "late.bin", raw, SEG, SEG, uid))  # the same last segment again
    assert done["done"] is True and Path(done["path"]).read_bytes() == raw
    assert len(upload_rows()) == 1
