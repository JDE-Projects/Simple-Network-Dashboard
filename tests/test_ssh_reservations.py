"""Tests for the session-reservation and locking model in
ssh_manager.SSHManager: per-device locks, reserve-before-connect, the
"superseded" result for a same-owner reconnect race, busy-before-thread-start
command reservation, identity-checked closes, and the early-cancel flag.

Connections use controllable fake clients or session stubs, blocking on a
threading.Event where a test needs to force a specific race ordering. Nothing
here touches the network."""

import threading

import pytest

from simple_network_dashboard import host_keys, ssh_manager, ssh_session


class _FakeKey:
    """Stands in for a paramiko key object: just enough for _fp()."""
    def get_name(self):
        return "ssh-ed25519"

    def asbytes(self):
        return b"fake-key-bytes"

    def get_base64(self):
        return "ZmFrZQ=="


class _FakeClient:
    """A client whose connect can be blocked and whose closes are counted."""
    def __init__(self, on_connect=None):
        self.on_connect = on_connect
        self.close_calls = 0

    def load_host_keys(self, _path):
        pass

    def set_missing_host_key_policy(self, _policy):
        pass

    def connect(self, **_kwargs):
        if self.on_connect is not None:
            self.on_connect()

    def get_transport(self):
        return None

    def close(self):
        self.close_calls += 1


def _mgr():
    async def _noop(_msg):
        pass
    return ssh_manager.SSHManager(_noop, lambda _t: None)


def _device(device_id="d1"):
    return {"id": device_id, "name": "Pi", "host": "10.0.0.9", "username": "pi"}


def test_device_tag_cleans_controls_limits_name_and_falls_back_to_id():
    mgr = _mgr()
    control_name = {"name": " Pi\n\t\x1b Rack ", "host": "10.0.0.9\n"}
    long_name = {"name": "x" * 60, "host": "host.example"}

    assert mgr._device_tag("d1", ssh_manager._Session(control_name, "pw", device_id="d1")) == 'd1 "Pi    Rack" 10.0.0.9'
    assert mgr._device_tag("d2", ssh_manager._Session(long_name, "pw", device_id="d2")) == f'd2 "{"x" * 39}…" host.example'
    assert mgr._device_tag("d3") == "d3"


def test_concurrent_connects_from_different_owners_leave_one_live_session(monkeypatch):
    mgr = _mgr()
    device = _device()

    started = threading.Event()
    release = threading.Event()

    def fake_connect(self):
        started.set()
        release.wait(5)
        self.client = _FakeClient()

    monkeypatch.setattr(ssh_manager._Session, "connect", fake_connect)

    results = {}

    def run_owner_a():
        results["a"] = mgr.connect("d1", "pw", lambda _id: device, "owner-a")

    t = threading.Thread(target=run_owner_a)
    t.start()
    assert started.wait(2), "owner-a's connect never started"

    # A second, different owner races in while owner-a's connect is still
    # in flight. The slot is already reserved, so this must be rejected
    # immediately rather than racing the network connect.
    result_b = mgr.connect("d1", "pw", lambda _id: device, "owner-b")
    assert result_b == {"ok": False, "in_use": True,
                         "error": "This device is in use by another session."}

    release.set()
    t.join(5)

    assert results["a"] == {"ok": True}
    assert list(mgr.sessions.keys()) == ["d1"]
    assert mgr.sessions["d1"].owner == "owner-a"
    assert mgr.sessions["d1"].state == "connected"


def test_same_owner_reconnect_supersedes_the_in_flight_connect(monkeypatch):
    mgr = _mgr()
    device = _device()

    starts   = [threading.Event(), threading.Event()]
    releases = [threading.Event(), threading.Event()]
    call_index = {"n": 0}
    index_lock = threading.Lock()

    def fake_connect(self):
        with index_lock:
            idx = call_index["n"]
            call_index["n"] += 1
        starts[idx].set()
        releases[idx].wait(5)
        self.client = _FakeClient()

    monkeypatch.setattr(ssh_manager._Session, "connect", fake_connect)

    results = {}

    def run(key):
        results[key] = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    t_a = threading.Thread(target=run, args=("a",))
    t_a.start()
    assert starts[0].wait(2), "first connect never started"

    # Same owner reconnects while the first attempt is still mid-flight.
    # This retires the first reservation and installs its own, atomically,
    # under the same device lock.
    t_b = threading.Thread(target=run, args=("b",))
    t_b.start()
    assert starts[1].wait(2), "second connect never started"

    # Let the newer (b) connect finish first, then the older (a) one.
    releases[1].set()
    t_b.join(5)
    releases[0].set()
    t_a.join(5)

    assert results["b"] == {"ok": True}
    assert results["a"]["ok"] is False
    assert results["a"].get("superseded") is True
    assert "in_use" not in results["a"]

    assert list(mgr.sessions.keys()) == ["d1"]
    assert mgr.sessions["d1"].state == "connected"


def _unknown_key_error(host):
    return ssh_manager.UnknownHostKey(host, _FakeKey())


def _changed_key_error(host):
    return ssh_manager.paramiko.BadHostKeyException(host, _FakeKey(), _FakeKey())


@pytest.mark.parametrize("stale_error", [_unknown_key_error, _changed_key_error])
@pytest.mark.parametrize("newer_error", [_unknown_key_error, _changed_key_error, None])
def test_superseded_attempt_offers_no_host_key_prompt(monkeypatch, stale_error, newer_error):
    mgr = _mgr()
    device = _device()
    starts = [threading.Event(), threading.Event()]
    releases = [threading.Event(), threading.Event()]
    attempts = []
    attempts_lock = threading.Lock()

    def fake_connect(self):
        with attempts_lock:
            index = len(attempts)
            attempts.append(self)
        starts[index].set()
        releases[index].wait(5)
        error = stale_error if index == 0 else newer_error
        if error is not None:
            raise error(device["host"])
        self.client = _FakeClient()

    monkeypatch.setattr(ssh_manager._Session, "connect", fake_connect)
    results = {}

    def run(key):
        results[key] = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    older = threading.Thread(target=run, args=("older",))
    older.start()
    assert starts[0].wait(2), "first connect never started"
    newer = threading.Thread(target=run, args=("newer",))
    newer.start()
    assert starts[1].wait(2), "second connect never started"

    releases[1].set()
    newer.join(5)
    releases[0].set()
    older.join(5)

    assert results["older"] == {"ok": False, "superseded": True,
                                "error": "This device was reconnected from another tab."}
    current = mgr.sessions["d1"]
    assert current is attempts[1]
    if newer_error is None:
        assert results["newer"] == {"ok": True}
        assert current.state == "connected"
        assert "d1" not in mgr._pending
    else:
        assert current.state == "host_key_pending"
        assert mgr._pending["d1"].code == results["newer"]["code"]
        assert mgr._pending["d1"].generation == current.generation


def test_connect_failure_releases_slot_but_unknown_host_key_keeps_it(monkeypatch):
    mgr = _mgr()
    device = _device()

    def boom(self):
        raise RuntimeError("network unreachable")

    monkeypatch.setattr(ssh_manager._Session, "connect", boom)
    result = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    assert result["ok"] is False
    assert "d1" not in mgr.sessions

    def unknown_key(self):
        raise ssh_manager.UnknownHostKey(device["host"], _FakeKey())

    monkeypatch.setattr(ssh_manager._Session, "connect", unknown_key)
    result2 = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    assert result2["ok"] is False
    assert result2["host_key_unknown"] is True
    assert "d1" in mgr.sessions
    assert mgr.sessions["d1"].state == "host_key_pending"
    assert mgr._pending["d1"].host == device["host"]


def test_run_command_rejects_a_second_call_while_the_first_is_busy(monkeypatch):
    mgr = _mgr()
    device = _device()
    sess = ssh_manager._Session(device, "pw", "owner-1", "d1")
    sess.state  = "connected"
    sess.client = object()
    mgr.sessions["d1"] = sess

    entered = threading.Event()
    release = threading.Event()

    def fake_exec(self, sess_arg, cmd, label, feed_sudo, *args, **kwargs):
        entered.set()
        release.wait(5)

    monkeypatch.setattr(ssh_manager.SSHManager, "_exec", fake_exec)

    result1 = mgr.run_command("d1", "echo hi", False, owner="owner-1")
    assert result1["ok"] is True and result1["run_id"]
    assert entered.wait(2), "worker thread never started"

    # busy was reserved under the lock before the worker thread was even
    # started, so this second call must be rejected even though the worker
    # (stubbed here) hasn't done any real work yet.
    result2 = mgr.run_command("d1", "echo hi again", False, owner="owner-1")
    assert result2 == {"ok": False, "error": "A command is already running."}

    release.set()


def test_close_with_a_stale_identity_does_not_tear_down_the_newer_session():
    mgr = _mgr()
    device = _device()

    old_sess = ssh_manager._Session(device, "pw", "owner-1", "d1")
    old_sess.state  = "connected"
    old_sess.client = object()

    new_sess = ssh_manager._Session(device, "pw", "owner-2", "d1")
    new_sess.state  = "connected"
    new_sess.client = object()
    mgr.sessions["d1"] = new_sess

    # Simulate a delayed close (e.g. an idle-timeout snapshot) firing against
    # a session that has since been replaced for the same device id.
    mgr._close("d1", old_sess)

    assert mgr.sessions["d1"] is new_sess
    assert new_sess.state == "connected"
    assert new_sess.client is not None


def test_stale_close_does_not_broadcast_idle_or_unlock(monkeypatch):
    mgr = _mgr()
    device = _device()

    old_sess = ssh_manager._Session(device, "pw", "owner-1", "d1")
    old_sess.state  = "connected"
    old_sess.client = _FakeClient()

    new_sess = ssh_manager._Session(device, "pw", "owner-2", "d1")
    new_sess.state  = "connected"
    new_sess.client = _FakeClient()
    mgr.sessions["d1"] = new_sess

    statuses = []
    locks = []
    monkeypatch.setattr(mgr, "_status", lambda did, state, *_args, **_kwargs: statuses.append((did, state)))
    monkeypatch.setattr(mgr, "_lock", lambda did, locked: locks.append((did, locked)))

    # Stale close against a replaced session: the newer session stays live and
    # no idle/unlock is broadcast, so the live session's UI state is untouched.
    mgr._close("d1", old_sess)
    assert statuses == []
    assert locks == []

    # A genuine close of the current session does announce idle and unlock.
    mgr._close("d1", new_sess)
    assert ("d1", "idle") in statuses
    assert ("d1", False) in locks


def test_cancel_before_channel_is_wired_still_takes_effect(monkeypatch):
    mgr = _mgr()
    device = _device()
    sess = ssh_manager._Session(device, "pw", "owner-1", "d1")
    sess.state  = "connected"
    sess.client = object()
    mgr.sessions["d1"] = sess

    # Reserve the run exactly as run_command() would, without actually
    # starting the worker thread.
    sess.busy             = True
    sess.cancelled        = False
    sess.cancel_requested = False

    result = mgr.cancel("d1", sess.run_id, owner="owner-1")
    assert result == {"ok": True}
    assert sess.cancel_requested is True
    assert sess.cancelled is True

    logs = []
    monkeypatch.setattr(mgr, "_log", lambda *a, **k: logs.append(a))
    monkeypatch.setattr(mgr, "_status", lambda *a, **k: None)
    monkeypatch.setattr(mgr, "_finish_exec", lambda s: None)

    # _exec must honor cancel_requested before ever touching sess.channel
    # (sess.client is a plain object() with no exec_command, so reaching
    # that call would raise and fail this test).
    mgr._exec(sess, "echo hi", "Custom command", False)

    assert sess.channel is None
    assert any("cancelled" in str(call) for call in logs)


def test_reconnect_failure_after_retiring_a_live_session_unlocks_and_goes_idle(monkeypatch):
    mgr = _mgr()
    device = _device()

    # First, a real successful connect so the device ends up connected and
    # locked, exactly like a browser would see it.
    def ok_connect(self):
        self.client = _FakeClient()

    monkeypatch.setattr(ssh_manager._Session, "connect", ok_connect)
    result1 = mgr.connect("d1", "pw", lambda _id: device, "owner-1")
    assert result1 == {"ok": True}
    assert mgr.sessions["d1"].state == "connected"

    statuses = []
    locks = []
    monkeypatch.setattr(mgr, "_status", lambda did, state, *_args, **_kwargs: statuses.append((did, state)))
    monkeypatch.setattr(mgr, "_lock", lambda did, locked, gen=None: locks.append((did, locked)))

    # Same owner reconnects, retiring the live session, but the replacement
    # connect fails outright.
    def boom(self):
        raise RuntimeError("network unreachable")

    monkeypatch.setattr(ssh_manager._Session, "connect", boom)
    result2 = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    assert result2["ok"] is False
    assert "d1" not in mgr.sessions
    assert ("d1", "idle") in statuses
    assert ("d1", False) in locks


def test_reconnect_failure_reports_reason_and_device_label(monkeypatch):
    mgr = _mgr()
    device = _device()

    monkeypatch.setattr(ssh_manager._Session, "connect", lambda self: setattr(self, "client", _FakeClient()))
    assert mgr.connect("d1", "pw", lambda _id: device, "owner-1") == {"ok": True}

    statuses = []
    monkeypatch.setattr(mgr, "_status", lambda did, state, owner, **kwargs: statuses.append((did, state, owner, kwargs)))
    monkeypatch.setattr(mgr, "_lock", lambda *args, **kwargs: None)
    monkeypatch.setattr(ssh_manager._Session, "connect", lambda self: (_ for _ in ()).throw(RuntimeError("network unreachable")))

    result = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    assert result["ok"] is False
    assert statuses == [("d1", "idle", "owner-1", {
        "debug_tag": 'd1 "Pi" 10.0.0.9', "reason": "connect failed"})]


def test_disconnect_all_reports_server_shutdown_reason(monkeypatch):
    mgr = _mgr()
    sess = ssh_manager._Session(_device(), "pw", "owner-1", "d1")
    sess.state = "connected"
    sess.client = _FakeClient()
    mgr.sessions["d1"] = sess
    statuses = []
    monkeypatch.setattr(mgr, "_status", lambda did, state, owner, **kwargs: statuses.append((did, state, owner, kwargs)))
    monkeypatch.setattr(mgr, "_lock", lambda *args, **kwargs: None)

    assert mgr.disconnect_all(reason="server shutdown") == {"ok": True}

    assert statuses == [("d1", "idle", "owner-1", {
        "debug_tag": 'd1 "Pi" 10.0.0.9', "reason": "server shutdown"})]


def test_fresh_failed_connect_with_no_prior_session_does_not_unlock(monkeypatch):
    mgr = _mgr()
    device = _device()

    statuses = []
    locks = []
    monkeypatch.setattr(mgr, "_status", lambda did, state, *_args, **_kwargs: statuses.append((did, state)))
    monkeypatch.setattr(mgr, "_lock", lambda did, locked, gen=None: locks.append((did, locked)))

    def boom(self):
        raise RuntimeError("network unreachable")

    monkeypatch.setattr(ssh_manager._Session, "connect", boom)
    result = mgr.connect("d1", "pw", lambda _id: device, "owner-1")

    assert result["ok"] is False
    assert "d1" not in mgr.sessions
    assert statuses == []
    assert locks == []


def test_locked_device_ids_and_owner_snapshot_exclude_reserved_sessions():
    mgr = _mgr()
    device = _device()

    connecting = ssh_manager._Session(device, "pw", "owner-1", "d1")
    connecting.state = "connecting"
    pending = ssh_manager._Session(device, "pw", "owner-1", "d2")
    pending.state = "host_key_pending"
    connected = ssh_manager._Session(device, "pw", "owner-1", "d3")
    connected.state = "connected"

    mgr.sessions["d1"] = connecting
    mgr.sessions["d2"] = pending
    mgr.sessions["d3"] = connected

    assert mgr.locked_device_ids() == ["d3"]
    assert mgr.owner_ssh_snapshot("owner-1") == (["d3"], [])


def test_owner_snapshot_reports_a_reserved_command_as_running(monkeypatch):
    mgr = _mgr()
    sess = ssh_manager._Session(_device(), "pw", "owner-1", "d1")
    sess.state = "connected"
    sess.client = object()
    mgr.sessions["d1"] = sess

    class UnstartedThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            return None

    monkeypatch.setattr(ssh_manager.threading, "Thread", UnstartedThread)
    assert mgr.run_command("d1", "echo hi", False, owner="owner-1")["ok"] is True
    assert mgr.owner_ssh_snapshot("owner-1") == (["d1"], ["d1"])
    assert mgr.cancel("d1", sess.run_id, owner="owner-1") == {"ok": True}
    assert sess.cancel_requested is True


# ---------------------------------------------------------------------------
# Identity-edit guard and lookup-at-reservation
# ---------------------------------------------------------------------------

_SAVING_ERROR = {"ok": False, "error": "This device's settings are being saved. Try again."}


def _stub_network_connect(monkeypatch):
    def fake_connect(self):
        self.client = _FakeClient()

    monkeypatch.setattr(ssh_manager._Session, "connect", fake_connect)


def test_connect_refused_while_identity_edit_in_progress(monkeypatch):
    mgr = _mgr()
    _stub_network_connect(monkeypatch)
    mgr._identity_edits.add("d1")

    result = mgr.connect("d1", "pw", lambda _id: _device(), "owner-1")

    assert result == _SAVING_ERROR
    assert mgr.sessions == {}


def test_connect_uses_lookup_data_at_reservation_time(monkeypatch):
    mgr = _mgr()
    _stub_network_connect(monkeypatch)
    host_a = _device()
    host_b = dict(_device(), host="10.0.0.77")
    current = {"device": host_a}

    # The caller held host A, but the saved device changed before the slot
    # was reserved: the lookup is read at reservation time and returns B.
    current["device"] = host_b
    result = mgr.connect("d1", "pw", lambda _id: current["device"], "owner-1")

    assert result == {"ok": True}
    assert mgr.sessions["d1"].device["host"] == "10.0.0.77"


def test_connect_with_missing_device_creates_no_session(monkeypatch):
    mgr = _mgr()
    _stub_network_connect(monkeypatch)

    result = mgr.connect("d1", "pw", lambda _id: None, "owner-1")

    assert result == {"ok": False, "error": "Device not found."}
    assert mgr.sessions == {}


def test_begin_identity_edit_blocks_connect_until_ended(monkeypatch):
    mgr = _mgr()
    _stub_network_connect(monkeypatch)

    assert mgr.begin_identity_edit("d1", "owner-1") == {"ok": True}
    assert mgr.begin_identity_edit("d1", "owner-1")["saving"] is True

    results = {}
    started = threading.Event()

    def run():
        started.set()
        results["blocked"] = mgr.connect("d1", "pw", lambda _id: _device(), "owner-1")

    t = threading.Thread(target=run)
    t.start()
    assert started.wait(2)
    t.join(5)
    assert results["blocked"] == _SAVING_ERROR
    assert mgr.sessions == {}

    mgr.end_identity_edit("d1")
    assert mgr._identity_edits == set()

    after = {}
    t2 = threading.Thread(
        target=lambda: after.update(r=mgr.connect("d1", "pw", lambda _id: _device(), "owner-1")))
    t2.start()
    t2.join(5)
    assert after["r"] == {"ok": True}
    assert mgr.sessions["d1"].state == "connected"


def test_begin_identity_edit_refused_while_connect_holds_the_slot(monkeypatch):
    mgr = _mgr()
    started = threading.Event()
    release = threading.Event()

    def fake_connect(self):
        started.set()
        release.wait(5)
        self.client = _FakeClient()

    monkeypatch.setattr(ssh_manager._Session, "connect", fake_connect)
    results = {}
    t = threading.Thread(
        target=lambda: results.update(r=mgr.connect("d1", "pw", lambda _id: _device(), "owner-1")))
    t.start()
    assert started.wait(2), "connect never reached the network step"

    same = mgr.begin_identity_edit("d1", "owner-1")
    other = mgr.begin_identity_edit("d1", "owner-2")
    assert same == {"ok": False, "same_owner": True, "saving": False}
    assert other == {"ok": False, "same_owner": False, "saving": False}
    assert mgr._identity_edits == set()

    release.set()
    t.join(5)
    assert results["r"] == {"ok": True}


def test_delete_while_connect_is_in_flight_leaves_no_session(monkeypatch):
    mgr = _mgr()
    started = threading.Event()
    release = threading.Event()

    def fake_connect(self):
        started.set()
        release.wait(5)
        self.client = _FakeClient()

    monkeypatch.setattr(ssh_manager._Session, "connect", fake_connect)
    results = {}
    t = threading.Thread(
        target=lambda: results.update(r=mgr.connect("d1", "pw", lambda _id: _device(), "owner-1")))
    t.start()
    assert started.wait(2), "connect never reached the network step"

    mgr.disconnect("d1", reason="device deleted")
    release.set()
    t.join(5)

    assert mgr.sessions == {}
    assert results["r"]["ok"] is False


def test_connect_after_delete_creates_no_session(monkeypatch):
    mgr = _mgr()
    _stub_network_connect(monkeypatch)
    devices = [_device()]
    def lookup(device_id):
        return next((d for d in devices if d["id"] == device_id), None)

    devices.clear()
    result = mgr.connect("d1", "pw", lookup, "owner-1")

    assert result == {"ok": False, "error": "Device not found."}
    assert mgr.sessions == {}


def test_superseded_successful_connect_closes_its_client(monkeypatch, tmp_path):
    monkeypatch.setattr(host_keys, "KNOWN_HOSTS_FILE", str(tmp_path / "known_hosts"))
    started = threading.Event()
    release = threading.Event()

    def block_connect():
        started.set()
        assert release.wait(5), "first connect was never released"

    first = _FakeClient(on_connect=block_connect)
    second = _FakeClient()
    clients = iter((first, second))
    monkeypatch.setattr(ssh_session.paramiko, "SSHClient", lambda: next(clients))
    mgr = _mgr()
    results = {}

    def run_first():
        results["first"] = mgr.connect("d1", "pw", _device, "owner-1")

    older = threading.Thread(target=run_first)
    older.start()
    try:
        assert started.wait(2), "first connect never started"
        original = mgr.sessions["d1"]
        assert mgr.connect("d1", "pw", _device, "owner-1") == {"ok": True}
        current = mgr.sessions["d1"]
        assert current is not original
        assert current.client is second
        assert first.close_calls == 0
    finally:
        release.set()
        older.join(5)

    assert not older.is_alive()
    assert results["first"] == {"ok": False, "superseded": True,
                                "error": "This device was reconnected from another tab."}
    assert first.close_calls == 1
    assert original.client is None
    assert mgr.sessions["d1"] is current
    assert current.state == "connected"
    assert current.client is second
    assert second.close_calls == 0
