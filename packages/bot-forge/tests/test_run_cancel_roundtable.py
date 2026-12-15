"""Exercise cancellation at the actual send boundary without sockets or models."""
import threading

import pytest
import forge
import teamrun
import roundtable as rt
from test_rt_roundtable import env, start  # noqa: F401

REAL_TRANSPORT = rt.request_json


def launched():
    rid = start()
    teamrun.tick(forge)
    return teamrun.load_run(forge, rid)


def cancel(run):
    teamrun.control(forge, run['run_id'], 'cancel', reason='cancel worker')


@pytest.mark.parametrize('when', ['before_worker', 'during_catalog'])
def test_cancelled_worker_never_submits(env, monkeypatch, when):
    run = launched()
    if when == 'before_worker':
        cancel(run)
    else:
        original = rt.lineups
        def catalog(*args):
            value = original(*args)
            cancel(run)
            return value
        monkeypatch.setattr(rt, 'lineups', catalog)
    result = rt.run_roundtable(run, run['lineup'])
    assert result['cancelled'] and not result['ok']
    assert not any(path == '/fusion' for path, *_ in env.wire)
    assert not rt.result_path(run).exists()
    assert teamrun.load_run(forge, run['run_id'])['status'] == 'cancelled'


@pytest.mark.parametrize('when', ['before_send', 'during_connect', 'after_send'])
def test_send_and_cancel_are_serialized_response_wait_is_not(env, when):
    run = launched()
    sent = []
    class Socket:
        def settimeout(self, value):
            pass
    class Transport:
        timeout = rt.TIMEOUT
        sock = None
        def connect(self):
            self.sock = Socket()
            if when == 'during_connect':
                cancel(run)
        def request(self, *args, **kwargs):
            # A distinct thread cannot acquire the cancellation lock while bytes are sent.
            observed = []
            def competing_lock():
                try:
                    with teamrun.run_lock(forge, timeout=0):
                        observed.append('unlocked')
                except Exception:
                    observed.append('locked')
            worker = threading.Thread(target=competing_lock)
            worker.start()
            worker.join(2)
            assert observed == ['locked']
            sent.append(args)
        def getresponse(self):
            # Simulate cancellation while a slow model has not returned its response.
            worker = threading.Thread(target=lambda: cancel(run))
            worker.start()
            worker.join(3)
            assert not worker.is_alive()
            assert teamrun.load_run(forge, run['run_id'])['status'] == 'cancelled'
    connection = rt.guarded_connection(Transport, run)()
    if when == 'before_send':
        cancel(run)
    if when != 'after_send':
        with pytest.raises(rt.SubmissionStopped):
            connection.request('POST', '/fusion', b'fake')
        assert sent == []
    else:
        connection.request('POST', '/fusion', b'fake')
        assert len(sent) == 1
        connection.getresponse()
    assert connection.timeout == rt.TIMEOUT


def test_cancel_during_response_does_not_adopt_late_roundtable_result(env, monkeypatch):
    run = launched()
    original = rt.request_json
    def wire(path, body=None, timeout=10):
        if path == '/fusion':
            cancel(run)
        return original(path, body, timeout)
    monkeypatch.setattr(rt, 'request_json', wire)
    rt.run_roundtable(run, run['lineup'])
    before = teamrun.run_file(forge, run['run_id']).read_bytes()
    report = teamrun.tick(forge)
    assert not report['dispatched'] and not env.calls
    assert teamrun.run_file(forge, run['run_id']).read_bytes() == before
    assert teamrun.step_by_id(teamrun.load_run(forge, run['run_id']), 'g_ceo') is None


def test_real_transport_installs_run_guard_and_clears_context(env, monkeypatch):
    run = launched()
    original = rt.request_json
    observed = []
    class Response:
        code = 200
        msg = 'OK'
        def info(self):
            return {}
        def geturl(self):
            return rt.fusion_client.BASE + '/fusion'
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return b'{"final":"offline"}'
    def open_http(handler, connection_type, req, **kw):
        observed.append(connection_type)
        assert connection_type is not rt.http.client.HTTPConnection
        assert issubclass(connection_type, rt.http.client.HTTPConnection)
        assert 'request' in connection_type.__dict__
        assert rt._submission_run.get()['run_id'] == run['run_id']
        return Response()
    monkeypatch.setattr(rt.urllib.request.HTTPHandler, 'do_open', open_http)
    monkeypatch.setattr(rt, 'request_json', lambda path, body=None, timeout=10:
        REAL_TRANSPORT(path, body, timeout) if path == '/fusion' else original(path, body, timeout))
    assert rt.run_roundtable(run, run['lineup'])['ok']
    assert len(observed) == 1 and rt._submission_run.get() is None
