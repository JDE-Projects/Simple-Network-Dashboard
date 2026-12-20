"""Tests that a failed SSH connect shows a fixed, plain-language message per
failure type and logs only the error type, never the error's own text.

Failures are injected through `_Session.connect` or a fake SSH client, so
nothing here touches the network."""

import errno
import socket

import paramiko
import pytest

from simple_network_dashboard import host_keys, ssh_manager, ssh_session

MARKER = "raw-remote-error-marker"

_NAME = "Could not connect: the device's address could not be found. Check the host name."
_TIMEOUT = "Could not connect: the device did not respond in time. Check that it is on and reachable."
_REFUSED = "Could not connect: the device refused the connection. Check that SSH is running on it."
_PROTOCOL = "Could not connect: the SSH handshake with the device failed."
_OTHER = "Could not connect. Check that the device is on and reachable."


def _no_valid(*errnos):
    errors = {(f"10.0.0.{i}", 22): OSError(code, MARKER) for i, code in enumerate(errnos)}
    return paramiko.ssh_exception.NoValidConnectionsError(errors)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (socket.gaierror(socket.EAI_NONAME, MARKER), _NAME),
        (TimeoutError(MARKER), _TIMEOUT),
        (ConnectionRefusedError(errno.ECONNREFUSED, MARKER), _REFUSED),
        (_no_valid(errno.ECONNREFUSED), _REFUSED),
        (_no_valid(errno.ECONNREFUSED, errno.ECONNREFUSED), _REFUSED),
        (_no_valid(errno.ECONNREFUSED, errno.EHOSTUNREACH), _OTHER),
        (_no_valid(errno.EHOSTUNREACH), _OTHER),
        (paramiko.SSHException(MARKER), _PROTOCOL),
        (EOFError(MARKER), _OTHER),
        (OSError(errno.ENETUNREACH, MARKER), _OTHER),
        (RuntimeError(MARKER), _OTHER),
    ],
)
def test_connect_error_message_classifies_failures(exc, expected):
    assert ssh_manager._connect_error_message(exc) == expected


def test_failed_connect_returns_fixed_message_and_logs_type_only(monkeypatch):
    debug = []

    async def _noop(_msg):
        pass

    mgr = ssh_manager.SSHManager(_noop, debug.append)
    device = {"id": "d1", "name": "Pi", "host": "10.0.0.9", "username": "pi"}

    def boom(self):
        raise paramiko.SSHException(MARKER)

    monkeypatch.setattr(ssh_manager._Session, "connect", boom)
    result = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    assert result == {"ok": False, "error": _PROTOCOL}
    assert "d1" not in mgr.sessions
    assert debug == ['SSH [d1 "Pi" 10.0.0.9] connect failed (SSHException)']


class _FakeClient:
    def __init__(self, connect_error=None, load_error=None, close_error=None):
        self.connect_error = connect_error
        self.load_error = load_error
        self.close_error = close_error
        self.close_calls = 0

    def load_host_keys(self, _path):
        if self.load_error is not None:
            raise self.load_error

    def set_missing_host_key_policy(self, _policy):
        pass

    def connect(self, **_kwargs):
        if self.connect_error is not None:
            raise self.connect_error

    def get_transport(self):
        return None

    def close(self):
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def client_session(monkeypatch, tmp_path):
    monkeypatch.setattr(host_keys, "KNOWN_HOSTS_FILE", str(tmp_path / "known_hosts"))
    client = _FakeClient()
    monkeypatch.setattr(ssh_session.paramiko, "SSHClient", lambda: client)
    device = {"id": "d1", "name": "Pi", "host": "10.0.0.9", "username": "pi"}
    return client, ssh_session._Session(device, "pw", "owner-1", "d1")


@pytest.mark.parametrize("error", [
    pytest.param(paramiko.AuthenticationException(MARKER), id="authentication"),
    pytest.param(host_keys.UnknownHostKey("10.0.0.9", paramiko.PKey()), id="unknown-host-key"),
    pytest.param(paramiko.BadHostKeyException("10.0.0.9", paramiko.PKey(), paramiko.PKey()),
                 id="changed-host-key"),
    pytest.param(TimeoutError(MARKER), id="timeout"),
    pytest.param(ConnectionRefusedError(MARKER), id="connection-refused"),
])
def test_session_connect_closes_client_on_failure(client_session, error):
    client, sess = client_session
    client.connect_error = error

    with pytest.raises(type(error)) as caught:
        sess.connect()

    assert caught.value is error
    assert client.close_calls == 1
    assert sess.client is None


def test_session_connect_closes_client_when_host_keys_are_unreadable(client_session):
    client, sess = client_session
    client.load_error = PermissionError(MARKER)

    with pytest.raises(host_keys.KnownHostsUnreadable) as caught:
        sess.connect()

    assert caught.value.__cause__ is client.load_error
    assert client.close_calls == 1
    assert sess.client is None


def test_session_connect_preserves_original_error_when_close_fails(client_session):
    client, sess = client_session
    client.connect_error = paramiko.AuthenticationException(MARKER)
    client.close_error = RuntimeError("close failed")

    with pytest.raises(paramiko.AuthenticationException) as caught:
        sess.connect()

    assert caught.value is client.connect_error
    assert client.close_calls == 1
    assert sess.client is None


def test_session_connect_keeps_successful_client_open(client_session):
    client, sess = client_session

    sess.connect()

    assert sess.client is client
    assert client.close_calls == 0


def test_manager_authentication_failure_closes_client(client_session):
    client, sess = client_session
    client.connect_error = paramiko.AuthenticationException(MARKER)

    async def _noop(_msg):
        pass

    mgr = ssh_manager.SSHManager(_noop, lambda _t: None)
    result = mgr.connect("d1", "pw", lambda _id: sess.device, "owner-1")

    assert result == {"ok": False, "error": "Authentication failed. Check username and password."}
    assert client.close_calls == 1
    assert "d1" not in mgr.sessions
