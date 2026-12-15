"""web 測試的離線護欄：只准連 127.0.0.1（dev_server 自己）；任何其他位址、8791 一律失敗。"""
import socket
import sys
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WEB))
sys.path.insert(0, str(WEB / "tests"))
sys.path.insert(0, str(WEB.parent))

_REAL_CONNECT = socket.socket.connect
LEAKS = []


def _guarded_connect(self, address):
    host = address[0] if isinstance(address, tuple) else address
    port = address[1] if isinstance(address, tuple) and len(address) > 1 else None
    if host not in ("127.0.0.1", "localhost") or port == 8791:
        LEAKS.append(repr(address))
        pytest.fail("LIVE_NETWORK_FORBIDDEN: " + repr(address))
    return _REAL_CONNECT(self, address)


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _only_loopback_resolve)
    yield
    assert LEAKS == []


_REAL_GAI = socket.getaddrinfo


def _only_loopback_resolve(host, *args, **kwargs):
    if host not in ("127.0.0.1", "localhost", None):
        LEAKS.append("dns:" + repr(host))
        pytest.fail("LIVE_NETWORK_FORBIDDEN: dns " + repr(host))
    return _REAL_GAI(host, *args, **kwargs)
