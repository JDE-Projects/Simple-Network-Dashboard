"""Server-side dashboard restart and its HTTP and WebSocket contracts."""

import asyncio
import runpy
import sys
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient

from simple_network_dashboard import auth, main
from simple_network_dashboard.session_manager import LoginThrottle, SessionStore


@pytest.fixture(autouse=True)
def restart_state(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "_restarting", False)
    monkeypatch.setattr(main, "_lifespan_started_at", time.monotonic() - 60)
    monkeypatch.setattr(main, "_shutdown_handler", None)
    main.set_shutdown_handler(lambda: calls.append("shutdown"))
    return calls


@pytest.fixture
def client(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    auth.publish_auth_state(auth_file, auth.create_auth_state("a" * 15))
    monkeypatch.setattr(main, "AUTH_FILE", str(auth_file))
    monkeypatch.setattr(main, "_session_store", SessionStore(tmp_path / "sessions.json"))
    monkeypatch.setattr(main, "_login_throttle", LoginThrottle())
    return TestClient(main.app, base_url="https://testserver")


def _csrf_headers(client):
    token = client.cookies.get(main.CSRF_COOKIE_NAME)
    assert token
    return {main.CSRF_HEADER_NAME: token}


@pytest.fixture
def signed_in(client):
    assert client.get("/login").status_code == 200
    response = client.post(
        "/api/auth/login", json={"password": "a" * 15}, headers=_csrf_headers(client),
    )
    assert response.status_code == 200
    return client


def _request_restart(client):
    return client.post("/api/restart", headers=_csrf_headers(client))


def test_restart_requires_sign_in(client, restart_state):
    assert client.get("/login").status_code == 200
    assert _request_restart(client).status_code == 401
    assert restart_state == []
    assert not main._restarting


@pytest.mark.parametrize("headers", [{}, {main.CSRF_HEADER_NAME: "mismatch"}])
def test_restart_requires_csrf(signed_in, restart_state, headers):
    assert signed_in.post("/api/restart", headers=headers).status_code == 403
    assert restart_state == []
    assert not main._restarting


def test_restart_refused_soon_after_start(signed_in, restart_state, monkeypatch):
    monkeypatch.setattr(main, "_lifespan_started_at", time.monotonic())
    response = _request_restart(signed_in)

    assert response.status_code == 409
    assert response.json() == {
        "ok": False, "error": "The dashboard just started. Try again in a few seconds.",
    }
    assert not main._restarting
    assert restart_state == []


def test_restart_accepted_calls_handler_after_response(signed_in, restart_state, monkeypatch, capsys):
    debug_messages = []
    monkeypatch.setattr(main.debug_log, "_debug_write", debug_messages.append)

    async def observe_response(scope, receive, send):
        async def record_send(message):
            assert restart_state == []
            await send(message)

        await main.app(scope, receive, record_send)

    client = TestClient(observe_response, base_url="https://testserver", cookies=signed_in.cookies)
    response = _request_restart(client)

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert main._restarting
    assert restart_state == ["shutdown"]
    assert debug_messages == ["RESTART requested from the dashboard"]
    assert "RESTART requested from the dashboard" in capsys.readouterr().out


def test_second_restart_refused(signed_in, restart_state):
    assert _request_restart(signed_in).status_code == 200

    response = _request_restart(signed_in)

    assert response.status_code == 409
    assert response.json() == {"ok": False, "error": "The dashboard is already restarting."}
    assert restart_state == ["shutdown"]


def test_restart_without_handler_refused(signed_in):
    main.set_shutdown_handler(None)
    response = _request_restart(signed_in)

    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": "Restart is not available."}
    assert not main._restarting


def test_writes_refused_while_restarting(signed_in, monkeypatch):
    saved_devices = []
    monkeypatch.setattr(main.persistence, "_save", lambda devices: saved_devices.append(devices) or True)
    devices_before = signed_in.get("/api/devices").json()
    assert _request_restart(signed_in).status_code == 200

    response = signed_in.post(
        "/api/devices",
        json={"name": "Test device", "host": "192.0.2.1", "username": "tester"},
        headers=_csrf_headers(signed_in),
    )

    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": "The dashboard is restarting."}
    assert saved_devices == []
    devices = signed_in.get("/api/devices")
    assert devices.status_code == 200
    assert devices.json() == devices_before


@pytest.fixture
def shutdown_reasons(monkeypatch, tmp_path):
    reasons = []
    monkeypatch.setattr(main, "DEVICES_FILE", str(tmp_path / "devices.json"))
    monkeypatch.setattr(main.persistence, "_load_startup_devices", lambda: ([], False, False))
    monkeypatch.setattr(main.snmp_credentials.CredentialStore, "load", main.snmp_credentials.CredentialStore)
    monkeypatch.setattr(main, "_snmp_store", main._snmp_store)
    monkeypatch.setattr(main.ssh_mgr, "set_loop", lambda _loop: None)
    monkeypatch.setattr(main.ssh_mgr, "shutdown_delivery", lambda: None)
    monkeypatch.setattr(main.ssh_mgr, "disconnect_all", lambda *, reason: reasons.append(reason))
    monkeypatch.setattr(main.debug_log, "configure", lambda **_kwargs: None)
    monkeypatch.setattr(main.debug_log, "close_on_shutdown", lambda: None)

    async def wait_until_cancelled():
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "_idle_loop", wait_until_cancelled)
    return reasons


async def _run_lifespan():
    before = time.monotonic()
    async with main.lifespan(main.app):
        assert before <= main._lifespan_started_at <= time.monotonic()


def test_shutdown_reason_restart(shutdown_reasons, monkeypatch):
    monkeypatch.setattr(main, "_restarting", True)
    asyncio.run(_run_lifespan())
    assert shutdown_reasons == ["dashboard restarting"]


def test_shutdown_reason_normal(shutdown_reasons):
    asyncio.run(_run_lifespan())
    assert shutdown_reasons == ["server shutdown"]


def test_init_frame_has_boot_id(signed_in, monkeypatch):
    origin = "https://testserver"
    monkeypatch.setenv(main.PUBLIC_ORIGIN_ENV, origin)
    monkeypatch.setattr(main, "_pending_releases", {})

    def read_boot_id():
        with signed_in.websocket_connect("wss://testserver/ws", headers={"Origin": origin}) as ws:
            frame = ws.receive_json()
            assert frame["type"] == "init"
            return frame["boot_id"]

    boot_id = read_boot_id()
    assert isinstance(boot_id, str) and boot_id
    assert read_boot_id() == boot_id


def test_main_registers_should_exit_handler(monkeypatch):
    servers = []

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False

        def run(self):
            servers.append(self)

    def forbid_uvicorn_run(*_args, **_kwargs):
        pytest.fail("The entry point must use the fake Server")

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(uvicorn, "run", forbid_uvicorn_run)
    monkeypatch.setattr(sys, "argv", ["simple_network_dashboard", "--port", "4321"])
    runpy.run_module("simple_network_dashboard.__main__", run_name="__main__")

    (server,) = servers
    assert server.config.app == "simple_network_dashboard.main:app"
    assert server.config.host == "127.0.0.1"
    assert server.config.port == 4321
    assert server.config.reload is False
    assert server.should_exit is False
    main._shutdown_handler()
    assert server.should_exit is True
