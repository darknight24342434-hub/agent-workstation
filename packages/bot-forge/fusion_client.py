"""Fusion 8791 client: one attempt per request, no token persistence or echo."""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8791"
CLIENT = "dispatch-20261010-2"
TIMEOUT = 30
JOBS = Path(os.environ.get("BOTFORGE_JOBS_DIR") or Path(os.environ.get("BOTFORGE_HOME", Path(__file__).resolve().parent)) / "jobs")
JOB_RE = re.compile(r"job_\d{8}_\d{6}")


VALIDATE_PATH = "/agent/api/jobs/validate"
MAX_VIOLATIONS = 20
MAX_VIOLATION_CHARS = 500
MAX_ERROR_BODY = 65536
_CRED_KEYS = r"(?:token|password|passwd|secret|api[_-]?key|apikey|cookie|authorization|bearer)[\w-]*"
# key=value, key: value, "key":"value", 'key':'value'; quotes and blanks around key and value allowed
CREDENTIAL_KV_RE = re.compile(
    r"(?i)(?P<key>[\"']?" + _CRED_KEYS + r"[\"']?\s*[:=]\s*)"
    r"(?:(?:basic|digest|bearer)\s+)?"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]\"']+)")
CREDENTIAL_RE = re.compile(r"(?i)(?:bearer\s+[^\s,;}\]\"']+|s\x6b-[A-Za-z0-9_-]{8,})")


def mask_credentials(text):
    """Mask credential values (key/value in four spellings, Bearer values, s\x6b- keys); keep the keys."""
    text = CREDENTIAL_KV_RE.sub(lambda m: m.group("key") + "<masked>", text)
    return CREDENTIAL_RE.sub("<masked>", text)


class FusionError(RuntimeError):
    def __init__(self, code, status=None, detail=None):
        self.code = code
        self.status = status
        self.detail = detail  # only [{"rule","message"}, ...] from a 4xx validate body, else None
        super().__init__(code + (": HTTP %s" % status if status is not None else ""))


class Token:
    """Credential wrapper: display is always masked; reveal only at the wire boundary."""
    __slots__ = ("__value",)

    def __init__(self, value):
        self.__value = value

    def __repr__(self):
        return "<token masked>"

    def __str__(self):
        return "<token masked>"

    def __format__(self, spec):
        return "<token masked>"

    def reveal(self):
        return self.__value


def _guard_test_submission():
    """Tests must explicitly designate a loopback fake endpoint via FAKE_BASE."""
    if "PYTEST_CURRENT_TEST" not in os.environ:
        return
    fake_base = os.environ.get("FAKE_BASE")
    allowed = False
    if fake_base and BASE == fake_base:
        try:
            endpoint = urllib.parse.urlsplit(fake_base)
            allowed = (
                endpoint.scheme == "http"
                and endpoint.hostname in {"127.0.0.1", "::1"}
                and endpoint.port is not None
                and 0 < endpoint.port <= 65535
                and endpoint.port != 8791
                and endpoint.username is None
                and endpoint.password is None
                and not endpoint.path
                and not endpoint.query
                and not endpoint.fragment
            )
        except ValueError:
            pass
    if not allowed:
        raise FusionError("TEST_REAL_SUBMIT_FORBIDDEN")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Never forward credentials or replay a POST through an HTTP redirect.
_open = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open


def _read_capped(stream):
    try:
        return stream.read(MAX_ERROR_BODY)
    except TypeError:
        return stream.read()[:MAX_ERROR_BODY]


def _violations(raw, secret):
    """Whitelist extraction: only string rule/message pairs survive; nothing else from the body."""
    try:
        value = json.loads(raw.decode("utf-8"))
        items = value.get("violations") if isinstance(value, dict) else None
        if not isinstance(items, list):
            return None
        out = []
        for item in items:
            if len(out) >= MAX_VIOLATIONS:
                break
            if (isinstance(item, dict) and isinstance(item.get("rule"), str)
                    and isinstance(item.get("message"), str)):
                pair = {}
                for key in ("rule", "message"):
                    text = item[key]
                    if secret:
                        text = text.replace(secret, "<token masked>")
                    text = mask_credentials(text)
                    pair[key] = text[:MAX_VIOLATION_CHARS]
                out.append(pair)
        return out or None
    except Exception:
        return None


def _request(path, method="GET", body=None, token=None, submitting=False):
    __tracebackhide__ = True
    keep_violations = path == VALIDATE_PATH  # only the spec gate body is ever read
    error_code, error_status, error_detail = None, None, None
    headers = request = response = raw = value = data = secret = None
    try:
        secret = token.reveal() if token else None
        headers = {"X-Fusion-Client": CLIENT}
        if token:
            headers["X-Agent-Loop-Token"] = token.reveal()
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
        with _open(request, timeout=TIMEOUT) as response:
            status = response.status
            if submitting and status != 201:
                error_code, error_status = "SUBMIT_FAILED", status
            elif not 200 <= status < 300:
                error_code, error_status = "FUSION_HTTP_ERROR", status
                if keep_violations and 400 <= status < 500:
                    error_detail = _violations(_read_capped(response), secret)
            else:
                raw = response.read()
                value = json.loads(raw.decode("utf-8"))
                if not isinstance(value, dict):
                    error_code = "UNVERIFIED_SUBMIT" if submitting else "FUSION_BAD_RESPONSE"
    except urllib.error.HTTPError as exc:
        error_status = exc.code
        error_code = "SUBMIT_FAILED" if submitting else "FUSION_HTTP_ERROR"
        if keep_violations and 400 <= exc.code < 500:
            try:
                error_detail = _violations(_read_capped(exc), secret)
            except Exception:
                error_detail = None
        try:
            exc.close()
        except Exception:
            pass
    except (ValueError, TypeError, UnicodeError):
        error_code = "UNVERIFIED_SUBMIT" if submitting else "FUSION_BAD_RESPONSE"
    except Exception:
        # Transport exceptions can contain headers or response bodies.
        error_code = "UNVERIFIED_SUBMIT" if submitting else "FUSION_DOWN"
    finally:
        # Clear credential-bearing locals even for traceback tools with showlocals.
        token = headers = request = response = raw = data = secret = None
    if error_code:
        value = None
        # Raise outside the handler: no original exception/context/traceback is retained.
        raise FusionError(error_code, error_status, error_detail)
    return value


def session_token():
    __tracebackhide__ = True
    value = _request("/agent/api/session")
    token = value.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", token):
        value = token = None
        raise FusionError("FUSION_NO_TOKEN")
    masked = Token(token)
    value = token = None
    return masked


def health():
    value = _request("/health", token=session_token())
    if value.get("ok") is not True:
        value = None
        raise FusionError("FUSION_DOWN")
    return value


def validate(body):
    _guard_test_submission()
    try:
        value = _request(VALIDATE_PATH, "POST", body, session_token())
    except FusionError as exc:
        if exc.code == "FUSION_HTTP_ERROR":
            raise FusionError("VALIDATE_FAILED", exc.status, exc.detail) from None
        raise
    if value.get("ok") is not True:
        value = None
        raise FusionError("VALIDATE_FAILED")
    return value


def submit(body):
    _guard_test_submission()
    value = _request("/agent/api/jobs", "POST", body, session_token(), submitting=True)
    job = value.get("job")
    if (not isinstance(job, dict) or not isinstance(job.get("job_id"), str)
            or not JOB_RE.fullmatch(job["job_id"])
            or not isinstance(job.get("result_path"), str)
            or not Path(job["result_path"]).is_absolute()):
        value = job = None
        raise FusionError("UNVERIFIED_SUBMIT")
    return job


def job_path(job_id, suffix):
    if not isinstance(job_id, str) or not JOB_RE.fullmatch(job_id):
        raise FusionError("BAD_JOB_ID")
    return JOBS / (job_id + suffix)


def job_progress(job_id):
    """local-box reads the authoritative progress file; there is no per-job GET API."""
    try:
        value = json.loads(job_path(job_id, ".progress.json").read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("job_id") != job_id or not value.get("status"):
            raise ValueError()
        return value
    except (OSError, ValueError, UnicodeError):
        raise FusionError("PROGRESS_UNAVAILABLE") from None
