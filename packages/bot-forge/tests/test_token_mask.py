"""W4b synthetic-only token and pre-network submission regression tests."""
import socket
import traceback

import pytest

import fusion_client as client


@pytest.fixture
def fake_endpoint(monkeypatch):
    monkeypatch.setattr(client, "BASE", "http://127.0.0.1:1")
    monkeypatch.setenv("FAKE_BASE", client.BASE)


def test_session_token_display_is_always_masked(monkeypatch):
    marker = "SYNTHETIC_W4B_VALUE"
    monkeypatch.setattr(client, "_request", lambda *a, **k: {"token": marker})
    token = client.session_token()
    assert isinstance(token, client.Token)
    displays = (repr(token), str(token), format(token), format(token, ">80"),
                "{}".format(token), "%s" % token, "%r" % token, repr([token]))
    assert all(marker not in value for value in displays)
    assert all(value == "<token masked>" for value in displays[:-1])
    assert token.reveal() == marker
    assert not hasattr(token, "__dict__")


@pytest.mark.parametrize("operation", ["health", "validate", "submit"])
def test_public_operations_pass_token_object(monkeypatch, fake_endpoint, tmp_path, operation):
    token = client.Token("SYNTHETIC_W4B_VALUE")
    monkeypatch.setattr(client, "session_token", lambda: token)
    seen = []
    job = {"job_id": "job_20261015_120000", "result_path": str(tmp_path / "result.md")}
    def request(path, method="GET", body=None, token=None, submitting=False):
        seen.append(token)
        return {"ok": True, "job": job}
    monkeypatch.setattr(client, "_request", request)
    if operation == "health":
        client.health()
    else:
        getattr(client, operation)({})
    assert seen == [token]


@pytest.mark.parametrize("operation", ["submit", "validate"])
@pytest.mark.parametrize("current_test", ["w4b-test (call)", ""])
@pytest.mark.parametrize("fake_base", [None, "http://127.0.0.1:1", "declared-invalid"])
def test_real_submission_forbidden_before_session_or_socket(monkeypatch, operation, current_test, fake_base, rejected_endpoint):
    monkeypatch.setattr(client, "BASE", rejected_endpoint)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", current_test)
    if fake_base is None:
        monkeypatch.delenv("FAKE_BASE", raising=False)
    else:
        monkeypatch.setenv("FAKE_BASE", rejected_endpoint if fake_base == "declared-invalid" else fake_base)
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(True)
        pytest.fail("No session, transport, or socket call is allowed")
    monkeypatch.setattr(client, "session_token", forbidden)
    monkeypatch.setattr(client, "_open", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    with pytest.raises(client.FusionError, match="^TEST_REAL_SUBMIT_FORBIDDEN$") as caught:
        getattr(client, operation)({})
    assert caught.value.code == "TEST_REAL_SUBMIT_FORBIDDEN"
    assert calls == []


@pytest.mark.parametrize("base,fake", [
    ("http://127.0.0.1:1", None),
    ("http://127.0.0.1:2", "http://127.0.0.1:1"),
    ("http://example.invalid:1", "http://example.invalid:1"),
    ("http://[::1]:8791", "http://[::1]:8791"),
    ("http://127.0.0.1:0", "http://127.0.0.1:0"),
    ("http://127.0.0.1:99999", "http://127.0.0.1:99999"),
    ("http://user@127.0.0.1:1", "http://user@127.0.0.1:1"),
    ("http://127.0.0.1:1/path", "http://127.0.0.1:1/path"),
    ("http://127.0.0.1:1?x", "http://127.0.0.1:1?x"),
    ("http://127.0.0.1:1#x", "http://127.0.0.1:1#x"),
])
def test_undeclared_or_unsafe_fake_endpoint_is_rejected(monkeypatch, base, fake):
    monkeypatch.setattr(client, "BASE", base)
    if fake is None:
        monkeypatch.delenv("FAKE_BASE", raising=False)
    else:
        monkeypatch.setenv("FAKE_BASE", fake)
    with pytest.raises(client.FusionError, match="TEST_REAL_SUBMIT_FORBIDDEN"):
        client.submit({})


def test_non_pytest_behavior_unchanged_without_network(monkeypatch, tmp_path, fake_endpoint):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("FAKE_BASE", raising=False)
    monkeypatch.setattr(client, "session_token", lambda: client.Token("SYNTHETIC_W4B_VALUE"))
    job = {"job_id": "job_20261015_120000", "result_path": str(tmp_path / "result.md")}
    monkeypatch.setattr(client, "_request", lambda *a, **k: {"ok": True, "job": job})
    assert client.validate({}) == {"ok": True, "job": job}
    assert client.submit({}) == job


def test_caller_traceback_locals_keep_token_masked(monkeypatch):
    monkeypatch.setattr(client, "_request", lambda *a, **k: {"token": "SYNTHETIC_W4B_VALUE"})
    def caller():
        token = client.session_token()
        raise RuntimeError("synthetic failure")
    with pytest.raises(RuntimeError) as caught:
        caller()
    tb = caught.value.__traceback__
    while tb and tb.tb_frame.f_code.co_name != "caller":
        tb = tb.tb_next
    assert tb is not None
    rendered = "".join(traceback.TracebackException(
        type(caught.value), caught.value, tb, capture_locals=True).format())
    assert "SYNTHETIC_W4B_VALUE" not in rendered
    assert "<token masked>" in rendered
