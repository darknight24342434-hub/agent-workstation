import pytest

from agent_memory_graph.redaction import redact_text


@pytest.mark.xfail(reason="Bearer/JWT-style authorization tokens are not redacted yet", strict=True)
def test_redacts_bearer_authorization_token() -> None:
    token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.signature"
    redacted = redact_text(f"Authorization: Bearer {token}")
    assert token not in redacted
    assert "[REDACTED]" in redacted


@pytest.mark.xfail(reason="session id is listed as sensitive in docs but not redacted yet", strict=True)
def test_redacts_session_id() -> None:
    session_id = "sess_1234567890abcdef"
    redacted = redact_text(f"session_id={session_id}")
    assert session_id not in redacted
    assert "[REDACTED]" in redacted
