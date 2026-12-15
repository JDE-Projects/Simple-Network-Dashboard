"""WebSocket authentication and origin contracts."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from starlette.websockets import WebSocket

from simple_network_dashboard import auth, main, ssh_manager
from simple_network_dashboard.session_manager import SessionStore
from simple_network_dashboard.ws_manager import _WSManager


async def _async_true() -> bool:
    return True


async def _async_false() -> bool:
    return False


def _configured_client(tmp_path: Path, monkeypatch, origin: str = "https://dashboard.lan") -> TestClient:
    auth_file = tmp_path / "auth.json"
    auth.publish_auth_state(auth_file, auth.create_auth_state("a" * 15))
    monkeypatch.setattr(main, "AUTH_FILE", str(auth_file))
    monkeypatch.setattr(main, "_session_store", SessionStore(tmp_path / "sessions.json"))
    monkeypatch.setenv(main.PUBLIC_ORIGIN_ENV, origin)
    return TestClient(main.app, base_url=origin)


def _authenticated_client(tmp_path: Path, monkeypatch, origin: str = "https://dashboard.lan") -> TestClient:
    client = _configured_client(tmp_path, monkeypatch, origin)
    state = auth.load_auth_state(main.AUTH_FILE)
    token, _expiry = main._session_store.create(state["session_generation"], remembered=False)
    client.cookies.set(main.SESSION_COOKIE_NAME, token)
    return client


def _assert_policy_rejection(client: TestClient, headers=None, path: str = "/ws") -> None:
    with pytest.raises(WebSocketDisconnect) as rejected:
        with client.websocket_connect(path, headers=headers or {}):
            pass
    assert rejected.value.code == main.WS_POLICY_VIOLATION_CODE


def test_ws_revalidate_seconds_defaults_to_ten_when_unset(monkeypatch) -> None:
    monkeypatch.delenv("SND_WS_REVALIDATE_SECONDS", raising=False)

    assert main._ws_revalidate_seconds() == 10


def test_ws_revalidate_seconds_honors_valid_environment_value(monkeypatch) -> None:
    monkeypatch.setenv("SND_WS_REVALIDATE_SECONDS", "1.5")

    assert main._ws_revalidate_seconds() == 1.5


@pytest.mark.parametrize("value", ["", "garbage", "0", "-1"])
def test_ws_revalidate_seconds_falls_back_to_ten_for_invalid_values(monkeypatch, value: str) -> None:
    monkeypatch.setenv("SND_WS_REVALIDATE_SECONDS", value)

    assert main._ws_revalidate_seconds() == 10


def test_websocket_accepts_only_an_authenticated_browser_at_the_configured_origin(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"


def test_init_snapshot_reports_only_the_owner_connected_and_running_sessions(tmp_path: Path, monkeypatch) -> None:
    first = _authenticated_client(tmp_path, monkeypatch)
    second = TestClient(main.app, base_url="https://dashboard.lan")
    state = auth.load_auth_state(main.AUTH_FILE)
    second_token, _expiry = main._session_store.create(state["session_generation"], remembered=False)
    second.cookies.set(main.SESSION_COOKIE_NAME, second_token)
    first_token = first.cookies.get(main.SESSION_COOKIE_NAME)
    assert first_token
    first_owner = main.SessionStore.token_digest(first_token)
    monkeypatch.setattr(main.ssh_mgr, "sessions", {})

    busy = ssh_manager._Session({}, "pw", first_owner, "busy-device")
    busy.state = "connected"
    busy.busy = True
    idle = ssh_manager._Session({}, "pw", first_owner, "idle-device")
    idle.state = "connected"
    other = ssh_manager._Session({}, "pw", "other-owner", "other-device")
    other.state = "connected"
    main.ssh_mgr.sessions.update({
        "busy-device": busy,
        "idle-device": idle,
        "other-device": other,
    })

    with first.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        init = websocket.receive_json()
    with second.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        other_init = websocket.receive_json()

    assert init["ssh_connected"] == ["busy-device", "idle-device"]
    assert init["ssh_running"] == ["busy-device"]
    assert other_init["ssh_connected"] == []
    assert other_init["ssh_running"] == []


def test_pending_socket_receives_init_before_queued_owner_broadcast() -> None:
    class Socket:
        def __init__(self):
            self.frames: list[dict] = []

        async def accept(self) -> None:
            return None

        async def send_text(self, data: str) -> None:
            self.frames.append(json.loads(data))

    async def exercise() -> list[dict]:
        manager = _WSManager()
        socket = Socket()
        await manager.connect(socket, "owner-1")
        await manager.send_to_owner("owner-1", {"type": "ssh_status", "state": "running"})
        await manager.send_init(socket, {"type": "init"})
        # Python 3.11's wait_for adds loop turns per send, so wait on the
        # frame count rather than a fixed number of yields.
        for _ in range(100):
            if len(socket.frames) >= 2:
                break
            await asyncio.sleep(0)
        manager.drop(socket)
        return socket.frames

    assert asyncio.run(exercise()) == [
        {"type": "init"},
        {"type": "ssh_status", "state": "running"},
    ]


def test_websocket_rejects_missing_or_invalid_sessions(tmp_path: Path, monkeypatch) -> None:
    client = _configured_client(tmp_path, monkeypatch)
    _assert_policy_rejection(client, {"Origin": "https://dashboard.lan"})

    client.cookies.set(main.SESSION_COOKIE_NAME, "invalid")
    _assert_policy_rejection(client, {"Origin": "https://dashboard.lan"})


def test_websocket_rejection_has_no_connection_or_owner_side_effects(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)
    pending_releases = {}

    class RejectSideEffects:
        async def connect(self, *_args, **_kwargs) -> None:
            raise AssertionError("rejected WebSocket was accepted or registered")

        def drop(self, *_args, **_kwargs) -> None:
            raise AssertionError("rejected WebSocket changed connection state")

        def owner_count(self, *_args, **_kwargs) -> int:
            raise AssertionError("rejected WebSocket reached owner cleanup")

    def cancel_pending_release(*_args, **_kwargs) -> None:
        raise AssertionError("rejected WebSocket changed SSH release state")

    monkeypatch.setattr(main, "ws_mgr", RejectSideEffects())
    monkeypatch.setattr(main, "_cancel_pending_release", cancel_pending_release)
    monkeypatch.setattr(main, "_pending_releases", pending_releases)

    _assert_policy_rejection(
        client,
        {"Origin": "https://other.lan"},
        path="/ws?bid=ignored-legacy-value",
    )
    assert pending_releases == {}


def test_websocket_rejects_expired_or_generation_invalidated_sessions(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)
    state = auth.load_auth_state(main.AUTH_FILE)
    token = client.cookies.get(main.SESSION_COOKIE_NAME)
    assert token
    main._session_store.revoke(token)
    _assert_policy_rejection(client, {"Origin": "https://dashboard.lan"})

    token, _expiry = main._session_store.create(state["session_generation"], remembered=False)
    client.cookies.set(main.SESSION_COOKIE_NAME, token)
    auth.publish_auth_state(main.AUTH_FILE, auth.create_auth_state("a" * 15))
    _assert_policy_rejection(client, {"Origin": "https://dashboard.lan"})


def test_live_websocket_closes_when_its_session_token_is_revoked(tmp_path: Path, monkeypatch) -> None:
    """A live socket closes after its own session token is revoked."""
    monkeypatch.setattr(main, "WS_REVALIDATE_SECONDS", 0.05)
    client = _authenticated_client(tmp_path, monkeypatch)
    token = client.cookies.get(main.SESSION_COOKIE_NAME)
    assert token

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
        main._session_store.revoke(token)

        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                websocket.receive_json()
        assert closed.value.code == main.WS_POLICY_VIOLATION_CODE


def test_live_websocket_closes_when_session_generation_changes(tmp_path: Path, monkeypatch) -> None:
    """A live socket closes after all sessions are invalidated."""
    monkeypatch.setattr(main, "WS_REVALIDATE_SECONDS", 0.05)
    client = _authenticated_client(tmp_path, monkeypatch)

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
        auth.publish_auth_state(main.AUTH_FILE, auth.create_auth_state("a" * 15))

        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                websocket.receive_json()
        assert closed.value.code == main.WS_POLICY_VIOLATION_CODE


def test_live_websocket_revalidates_despite_continuous_messages(tmp_path: Path, monkeypatch) -> None:
    """Inbound traffic cannot postpone session revalidation indefinitely."""
    monkeypatch.setattr(main, "WS_REVALIDATE_SECONDS", 0.1)
    client = _authenticated_client(tmp_path, monkeypatch)
    token = client.cookies.get(main.SESSION_COOKIE_NAME)
    assert token

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
        main._session_store.revoke(token)

        stop_sending = threading.Event()

        def send_messages() -> None:
            until = time.monotonic() + 0.35
            while not stop_sending.is_set() and time.monotonic() < until:
                websocket.send_json({"type": "select_device", "id": "device-1"})
                time.sleep(0.005)

        sender = threading.Thread(target=send_messages)
        sender.start()
        started = time.monotonic()
        try:
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_json()
        finally:
            stop_sending.set()
            sender.join()
        assert closed.value.code == main.WS_POLICY_VIOLATION_CODE
        assert time.monotonic() - started < 0.2


def test_due_revoked_message_is_not_handled_before_policy_close(monkeypatch) -> None:
    """A message returned at the revalidation deadline is rejected first."""
    monkeypatch.setattr(main, "WS_REVALIDATE_SECONDS", 0.1)

    class Clock:
        def __init__(self) -> None:
            self._times = iter((0.0, 0.0, 0.1))

        def time(self) -> float:
            return next(self._times)

    class Socket:
        query_params = {}
        cookies = {main.SESSION_COOKIE_NAME: "revoked-token"}

        async def send_text(self, _message: str) -> None:
            return None

        async def receive_text(self) -> str:
            raise AssertionError("receive_text should be wrapped by the fake wait_for")

        async def close(self, *, code: int) -> None:
            closed.append(code)

    class Manager:
        async def connect(self, _ws, _owner: str) -> None:
            return None

        async def send_init(self, ws, msg: dict) -> None:
            await ws.send_text(json.dumps(msg))

        def drop(self, _ws) -> None:
            return None

        def owner_count(self, _owner: str) -> int:
            return 0

    closed: list[int] = []
    handled: list[str] = []

    async def fake_wait_for(_awaitable, *, timeout: float) -> str:
        _awaitable.close()
        assert timeout == pytest.approx(0.1)
        return '{"type": "stay_connected"}'

    monkeypatch.setattr(main.asyncio, "get_running_loop", lambda: Clock())
    monkeypatch.setattr(main.asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr(main, "ws_mgr", Manager())
    monkeypatch.setattr(main, "_websocket_request_is_valid", lambda _ws: _async_true())
    monkeypatch.setattr(main, "_session_token_is_valid", lambda _token: _async_false())
    monkeypatch.setattr(main.ssh_mgr, "owner_ssh_snapshot", lambda _owner: ([], []))
    monkeypatch.setattr(main.ssh_mgr, "stay_connected", lambda owner: handled.append(owner))

    asyncio.run(main.ws_endpoint(Socket()))

    assert closed == [main.WS_POLICY_VIOLATION_CODE]
    assert handled == []


def test_live_websocket_handles_continuous_messages_across_valid_revalidations(tmp_path: Path, monkeypatch) -> None:
    """A valid busy socket remains usable through multiple deadline windows."""
    monkeypatch.setattr(main, "WS_REVALIDATE_SECONDS", 0.05)
    monkeypatch.setattr(main.runtime_state, "_devices_cache", [{"id": "device-1", "host": "h"}])
    client = _authenticated_client(tmp_path, monkeypatch)
    selected: list[str | None] = []
    revalidations: list[str] = []
    original_set_selected_device = main.ws_mgr.set_selected_device
    original_session_token_is_valid = main._session_token_is_valid

    def record_selected_device(ws, device_id: str | None, source=None) -> None:
        selected.append(device_id)
        original_set_selected_device(ws, device_id, source)

    async def record_revalidation(token: str) -> bool:
        revalidations.append(token)
        return await original_session_token_is_valid(token)

    monkeypatch.setattr(main.ws_mgr, "set_selected_device", record_selected_device)
    monkeypatch.setattr(main, "_session_token_is_valid", record_revalidation)

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
        until = time.monotonic() + 0.22
        while time.monotonic() < until:
            websocket.send_json({"type": "select_device", "id": "device-1"})
            time.sleep(0.01)

        assert selected
        assert len(revalidations) >= 3


def test_policy_close_drops_socket_and_schedules_owner_release(tmp_path: Path, monkeypatch) -> None:
    """Policy closes retain the normal owner cleanup path."""
    monkeypatch.setattr(main, "WS_REVALIDATE_SECONDS", 0.05)
    pending_releases = {}
    dropped: list[object] = []
    original_drop = main.ws_mgr.drop

    def record_drop(ws) -> None:
        dropped.append(ws)
        original_drop(ws)

    monkeypatch.setattr(main, "_pending_releases", pending_releases)
    monkeypatch.setattr(main.ws_mgr, "drop", record_drop)
    client = _authenticated_client(tmp_path, monkeypatch)
    token = client.cookies.get(main.SESSION_COOKIE_NAME)
    assert token

    with client.websocket_connect("/ws?bid=ignored-legacy-value", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
        main._session_store.revoke(token)

        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                websocket.receive_json()
        assert closed.value.code == main.WS_POLICY_VIOLATION_CODE

    assert len(dropped) == 1
    assert main.SessionStore.token_digest(token) in pending_releases


def test_second_session_cannot_see_or_keep_alive_first_session_ssh(tmp_path: Path, monkeypatch) -> None:
    first = _authenticated_client(tmp_path, monkeypatch)
    second = _authenticated_client(tmp_path, monkeypatch)
    first_token = first.cookies.get(main.SESSION_COOKIE_NAME)
    second_token = second.cookies.get(main.SESSION_COOKIE_NAME)
    assert first_token and second_token
    first_owner = main.SessionStore.token_digest(first_token)
    second_owner = main.SessionStore.token_digest(second_token)
    stay_connected: list[str] = []
    pending_releases = {}
    monkeypatch.setattr(main, "_pending_releases", pending_releases)
    monkeypatch.setattr(
        main.ssh_mgr,
        "owner_ssh_snapshot",
        lambda owner: (["device-1"], []) if owner == first_owner else ([], []),
    )
    monkeypatch.setattr(main.ssh_mgr, "stay_connected", lambda owner: stay_connected.append(owner))

    with second.websocket_connect("/ws?bid=attacker-chosen-owner", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["ssh_connected"] == []
        websocket.send_json({"type": "stay_connected"})
        time.sleep(0.02)

    assert stay_connected == [second_owner]
    assert first_owner not in pending_releases
    task = pending_releases.pop(second_owner)
    task.cancel()


def test_tabs_sharing_a_session_owner_keep_ssh_when_one_socket_closes(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)
    token = client.cookies.get(main.SESSION_COOKIE_NAME)
    assert token
    owner = main.SessionStore.token_digest(token)
    pending_releases = {}
    monkeypatch.setattr(main, "_pending_releases", pending_releases)
    monkeypatch.setattr(main.ssh_mgr, "owner_ssh_snapshot", lambda _owner: (["device-1"], []))

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as first_tab:
        assert first_tab.receive_json()["ssh_connected"] == ["device-1"]
        with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as second_tab:
            assert second_tab.receive_json()["ssh_connected"] == ["device-1"]
        assert main.ws_mgr.owner_count(owner) == 1
        assert pending_releases == {}

    task = pending_releases.pop(owner)
    task.cancel()


def test_refresh_within_grace_keeps_the_session_owner_ssh(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)
    token = client.cookies.get(main.SESSION_COOKIE_NAME)
    assert token
    owner = main.SessionStore.token_digest(token)
    pending_releases = {}
    monkeypatch.setattr(main, "_pending_releases", pending_releases)
    monkeypatch.setattr(main.ssh_mgr, "owner_ssh_snapshot", lambda _owner: (["device-1"], []))

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["ssh_connected"] == ["device-1"]
    assert owner in pending_releases

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as refreshed:
        assert refreshed.receive_json()["ssh_connected"] == ["device-1"]
    task = pending_releases.pop(owner)
    task.cancel()


@pytest.mark.parametrize(
    "headers",
    [
        None,
        {"Origin": "https://other.lan"},
        {"Origin": "http://dashboard.lan"},
        {"Origin": "https://DASHBOARD.lan"},
        {"Origin": "https://dashboard.lan:443"},
    ],
)
def test_websocket_rejects_missing_duplicate_and_mismatched_origins(tmp_path: Path, monkeypatch, headers) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)

    _assert_policy_rejection(client, headers)


@pytest.mark.parametrize(
    "origin_headers",
    [
        [(b"origin", b"https://dashboard.lan"), (b"origin", b"https://dashboard.lan")],
        [(b"origin", b"\xff")],
    ],
)
def test_websocket_rejects_duplicate_or_malformed_origin_headers(tmp_path: Path, monkeypatch, origin_headers) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)
    token = client.cookies.get(main.SESSION_COOKIE_NAME)
    assert token

    async def receive() -> dict:
        return {"type": "websocket.disconnect"}

    async def send(_message: dict) -> None:
        return None

    websocket = WebSocket(
        {
            "type": "websocket",
            "headers": origin_headers + [(b"cookie", f"{main.SESSION_COOKIE_NAME}={token}".encode())],
            "query_string": b"",
        },
        receive,
        send,
    )

    assert not asyncio.run(main._websocket_request_is_valid(websocket))


def test_websocket_uses_a_non_default_configured_origin(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch, "https://dashboard.lan:8443")

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan:8443"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
    _assert_policy_rejection(client, {"Origin": "https://dashboard.lan"})


def test_websocket_fails_closed_without_the_installed_public_origin(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)
    monkeypatch.delenv(main.PUBLIC_ORIGIN_ENV)

    _assert_policy_rejection(client, {"Origin": "https://dashboard.lan"})


def test_websocket_hides_authentication_storage_failures(tmp_path: Path, monkeypatch) -> None:
    client = _authenticated_client(tmp_path, monkeypatch)
    monkeypatch.setattr(main._session_store, "validate", lambda *_args: (_ for _ in ()).throw(OSError("unavailable")))

    _assert_policy_rejection(client, {"Origin": "https://dashboard.lan"})


def test_installer_passes_the_canonical_public_origin_to_systemd() -> None:
    installer = (Path(__file__).parents[1] / "install.sh").read_text(encoding="utf-8")

    assert 'PUBLIC_ORIGIN="https://${HTTPS_HOST,,}"' in installer
    assert 'if [ "$HTTPS_PORT" -ne 443 ]; then' in installer
    assert 'PUBLIC_ORIGIN="${PUBLIC_ORIGIN}:${HTTPS_PORT}"' in installer
    assert "Environment=SND_PUBLIC_ORIGIN=${PUBLIC_ORIGIN}" in installer


def test_select_device_accepts_only_known_string_ids_or_a_clear(monkeypatch) -> None:
    monkeypatch.setattr(main.runtime_state, "_devices_cache", [{"id": "dev_a", "host": "h"}])
    assert main._is_valid_selection("dev_a")
    assert main._is_valid_selection(None)
    assert main._is_valid_selection("")
    for bad in ("dev_missing", ["dev_a"], {"id": "dev_a"}, 5, True):
        assert not main._is_valid_selection(bad)


def test_malformed_websocket_messages_are_ignored_without_closing(tmp_path: Path, monkeypatch) -> None:
    """List, object, and unknown selections leave the prior selection in
    place, and a non-object message does not drop the connection."""
    monkeypatch.setattr(main.runtime_state, "_devices_cache", [{"id": "dev_a", "host": "h"}])
    handled = threading.Event()
    monkeypatch.setattr(main.ssh_mgr, "stay_connected", lambda owner: handled.set())
    client = _authenticated_client(tmp_path, monkeypatch)

    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
        websocket.send_json({"type": "select_device", "id": "dev_a"})
        websocket.send_json({"type": "select_device", "id": ["dev_a", "dev_b"]})
        websocket.send_json({"type": "select_device", "id": {"id": "dev_a"}})
        websocket.send_json({"type": "select_device", "id": "dev_missing"})
        for bad_source in (None, 4, ["snmp"], {"source": "snmp"}, "other"):
            websocket.send_json({"type": "select_device", "id": "", "source": bad_source})
        websocket.send_text("[]")
        websocket.send_text('"select_device"')
        # Messages are handled in order, so this marks the ones above done
        websocket.send_json({"type": "stay_connected"})
        assert handled.wait(2)
        assert main.ws_mgr.selected_pairs({"dev_a": {"id": "dev_a"}}) == {("dev_a", "node_exporter")}


def test_connect_does_not_replay_all_cached_results(tmp_path, monkeypatch):
    from test_metrics_scheduler import SNMP, Harness, device

    manager = _WSManager()
    client = _authenticated_client(tmp_path, monkeypatch)
    h = Harness([device()])
    h.manager = manager
    scheduler = main.MetricsScheduler(
        manager, lambda: h.devices, lambda: h.store, h.node,
        fetch_snmp=h.snmp, make_snmp_state=h.make_state,
    )

    async def prime_cache():
        await scheduler.settings_changed()
        viewer = object()
        manager.set_selected_device(viewer, *SNMP)
        scheduler._schedule()
        await asyncio.gather(*scheduler._running.values())
        manager.drop(viewer)
        assert scheduler._pairs[SNMP].result == {"ram": 3}

    asyncio.run(prime_cache())
    monkeypatch.setattr(main.runtime_state, "_devices_cache", list(h.devices.values()))
    monkeypatch.setattr(main, "ws_mgr", manager)
    monkeypatch.setattr(main, "_metrics_scheduler", scheduler)

    def send_barrier(owner):
        socket, _ = manager.owner_sockets(owner)[0]
        asyncio.create_task(manager.send_to(socket, {"type": "barrier"}))

    monkeypatch.setattr(main.ssh_mgr, "stay_connected", send_barrier)
    with client.websocket_connect("/ws", headers={"Origin": "https://dashboard.lan"}) as websocket:
        assert websocket.receive_json()["type"] == "init"
        websocket.send_json({"type": "stay_connected"})
        assert websocket.receive_json() == {"type": "barrier"}
        websocket.send_json({"type": "select_device", "id": "dev", "source": "snmp"})
        message = websocket.receive_json()
        assert message == {
            "type": "metrics", "device_id": "dev", "source": "snmp",
            "sampled_at": scheduler._pairs[SNMP].sampled_at, "stale": False, "data": {"ram": 3},
        }
    asyncio.run(scheduler.close())
