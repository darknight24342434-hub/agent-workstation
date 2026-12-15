"""WU7 dev_server: upload is in the whitelist as a write verb; the body cap is 2,097,152 bytes and larger gets 413."""
from __future__ import annotations

import base64
import hashlib
import json
import os

import dev_server
from test_dev_server import call, post, server  # noqa: F401  (server is a fixture)

MAX = 2097152


def seg_body(bot, name, raw, offset, chunk, upload_id=None):
    body = dict(bot=bot, name=name, size=len(raw), sha256=hashlib.sha256(raw).hexdigest(), offset=offset,
                data=base64.b64encode(raw[offset:offset + chunk]).decode("ascii"))
    if upload_id:
        body["upload_id"] = upload_id
    return body


def test_upload_is_whitelisted_as_a_write_verb_and_body_max_is_2mb():
    assert "upload" in dev_server.VERBS and "upload" not in dev_server.READ_VERBS
    assert len(dev_server.VERBS) == 16 and dev_server.BODY_MAX == 2097152


def test_body_of_exactly_2mb_passes_and_one_more_byte_is_413(server):
    port, _ = server
    pad = "{\"bot\":\"scout\",\"pad\":\""
    exact = (pad + "x" * (MAX - len(pad) - 2) + "\"}").encode("utf-8")
    assert len(exact) == MAX
    status, body, _ = post(port, "bots", exact)
    assert status != 413 and status == 400  # past the cap check; forge refuses the oversize standard input
    over = (pad + "x" * (MAX - len(pad) - 1) + "\"}").encode("utf-8")
    assert len(over) == MAX + 1
    status, body, _ = post(port, "bots", over)
    assert status == 413 and json.loads(body)["ok"] is False
    status, body, _ = post(port, "bots", b"x" * (MAX * 3))  # a body far over the cap is also 413, not a reset
    assert status == 413


def test_three_segments_through_http_with_full_size_segments(server):
    port, root = server
    raw = os.urandom(2500000)
    uid, last = None, None
    for off in (0, 1000000, 2000000):
        status, body, _ = post(port, "upload", seg_body("scout", "http.bin", raw, off, 1000000, uid))
        assert status == 200, body[:200]
        last = json.loads(body)
        uid = last.get("upload_id", uid)
    assert last["done"] is True and (root / "bots" / "scout" / "uploads" / "http.bin").read_bytes() == raw


def test_upload_needs_token_and_maps_errors(server):
    port, _ = server
    body = seg_body("scout", "t.txt", b"abc", 0, 10)
    assert post(port, "upload", body, token=None)[0] == 403
    assert post(port, "upload", body, token="nope")[0] == 403
    bad = dict(body, name="x.exe")
    status, out, _ = post(port, "upload", bad)
    assert status == 400 and json.loads(out)["code"] == "BAD_ARG"
    status, out, _ = post(port, "upload", dict(body, bot="nobody"))
    assert status == 404
    for i in range(10):
        assert post(port, "upload", seg_body("scout", "p%d.bin" % i, b"abcdef", 0, 3))[0] == 200
    status, out, _ = post(port, "upload", seg_body("scout", "p10.bin", b"abcdef", 0, 3))
    assert status == 422 and json.loads(out)["code"] == "TOO_MANY_PARTIALS"
