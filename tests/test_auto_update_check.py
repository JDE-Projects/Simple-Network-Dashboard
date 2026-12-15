"""Server update scheduling, settings persistence, and API coverage."""

import asyncio
import json
import os
import stat
import threading
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from simple_network_dashboard import (
    APP_VERSION,
    auth,
    debug_log,
    main,
    persistence,
    update_check,
)
from simple_network_dashboard.session_manager import LoginThrottle, SessionStore


NEW_VERSION = "999.1.2"
UPDATE_FRAME = {"type": "update_available", "latest": NEW_VERSION}
SETTINGS_API = "/api/settings/auto-update-check"
ORIGIN = "https://testserver"
WS_URL = "wss://testserver/ws"


class Checks:
    def __init__(self, enabled):
        self.requests = asyncio.Queue()
        self.frames = []
        self.coordinator = update_check.UpdateCheckCoordinator(enabled, self.broadcast, None)
        self.coordinator._fetch_with_deadline = self.fetch

    async def broadcast(self, frame):
        self.frames.append(frame)

    async def fetch(self):
        result = asyncio.get_running_loop().create_future()
        self.requests.put_nowait(result)
        return await result

    async def next_fetch(self):
        return await asyncio.wait_for(self.requests.get(), timeout=2)


@asynccontextmanager
async def daily_checks(enabled=True):
    checks = Checks(enabled)
    daily = asyncio.create_task(checks.coordinator.run_daily())
    try:
        yield checks, daily
    finally:
        daily.cancel()
        await checks.coordinator.close()
        await asyncio.gather(daily, return_exceptions=True)


async def settle():
    # Let already runnable tasks and due timers finish without a wall-clock sleep.
    for _ in range(12):
        await asyncio.sleep(0)


def fake_clock(monkeypatch):
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)

    async def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        await settle()

    return advance


def test_enabled_checks_once_at_start():
    async def scenario():
        async with daily_checks() as (checks, _):
            (await checks.next_fetch()).set_result(APP_VERSION)
            await settle()
            assert checks.requests.empty()
            assert checks.frames == []

    asyncio.run(scenario())


def test_checks_again_after_24_hours(monkeypatch):
    async def scenario():
        advance = fake_clock(monkeypatch)
        async with daily_checks() as (checks, _):
            (await checks.next_fetch()).set_result(APP_VERSION)
            await settle()
            await advance(24 * 60 * 60 - 1)
            assert checks.requests.empty()
            await advance(1)
            assert not checks.requests.empty()

    asyncio.run(scenario())


def test_automatic_update_is_broadcast_once_and_stops_daily_checks(monkeypatch, tmp_path):
    monkeypatch.setattr(persistence, "DATA_DIR", str(tmp_path))

    async def scenario():
        advance = fake_clock(monkeypatch)
        async with daily_checks() as (checks, daily):
            (await checks.next_fetch()).set_result(NEW_VERSION)
            await asyncio.wait_for(daily, timeout=2)
            assert checks.frames == [UPDATE_FRAME]
            for enabled in (False, True):
                await checks.coordinator.save_enabled(str(tmp_path / "settings.json"), enabled)
            await advance(2 * 24 * 60 * 60)
            assert checks.requests.empty()
            assert checks.coordinator.latest == NEW_VERSION
            assert checks.frames.count(UPDATE_FRAME) == 1

    asyncio.run(scenario())


def test_disabled_at_start_never_fetches(monkeypatch):
    async def scenario():
        advance = fake_clock(monkeypatch)
        async with daily_checks(enabled=False) as (checks, _):
            await settle()
            await advance(24 * 60 * 60)
            assert checks.requests.empty()

    asyncio.run(scenario())


def test_enable_checks_immediately_and_repeat_save_does_nothing(monkeypatch, tmp_path):
    path = str(tmp_path / "settings.json")
    monkeypatch.setattr(persistence, "DATA_DIR", str(tmp_path))

    async def scenario():
        async with daily_checks(enabled=False) as (checks, _):
            assert await checks.coordinator.save_enabled(path, True) == {"ok": True, "enabled": True}
            (await checks.next_fetch()).set_result(APP_VERSION)
            await settle()

            def unexpected_write(*args, **kwargs):
                pytest.fail("An unchanged setting must never be written")

            monkeypatch.setattr(persistence, "_write_private_payload", unexpected_write)
            assert await checks.coordinator.save_enabled(path, True) == {"ok": True, "enabled": True}
            await settle()
            assert checks.requests.empty()
            assert checks.frames == [{"type": "auto_update_check", "enabled": True}]

    asyncio.run(scenario())


def test_disabling_during_automatic_fetch_discards_the_result(monkeypatch, tmp_path):
    monkeypatch.setattr(persistence, "DATA_DIR", str(tmp_path))

    async def scenario():
        advance = fake_clock(monkeypatch)
        async with daily_checks() as (checks, _):
            running = await checks.next_fetch()
            await checks.coordinator.save_enabled(str(tmp_path / "settings.json"), False)
            running.set_result(NEW_VERSION)
            await settle()
            await advance(24 * 60 * 60)
            assert checks.coordinator.latest is None
            assert checks.frames == [{"type": "auto_update_check", "enabled": False}]
            assert checks.requests.empty()

    asyncio.run(scenario())


def test_manual_and_automatic_share_a_fetch_even_if_disabled_mid_check(monkeypatch, tmp_path):
    monkeypatch.setattr(persistence, "DATA_DIR", str(tmp_path))

    async def scenario():
        async with daily_checks() as (checks, daily):
            monkeypatch.setattr(main.app.state, "update_checks", checks.coordinator, raising=False)
            running = await checks.next_fetch()
            manual = asyncio.create_task(main.check_update())
            await settle()
            assert not manual.done()
            assert checks.requests.empty()
            await checks.coordinator.save_enabled(str(tmp_path / "settings.json"), False)
            running.set_result(NEW_VERSION)
            assert await asyncio.wait_for(manual, timeout=2) == {
                "ok": True, "current": APP_VERSION, "latest": NEW_VERSION, "update_available": True,
            }
            await asyncio.wait_for(daily, timeout=2)
            assert checks.frames == [{"type": "auto_update_check", "enabled": False}, UPDATE_FRAME]

    asyncio.run(scenario())


def test_manual_update_stops_daily_checks_between_runs(monkeypatch):
    async def scenario():
        advance = fake_clock(monkeypatch)
        async with daily_checks() as (checks, daily):
            monkeypatch.setattr(main.app.state, "update_checks", checks.coordinator, raising=False)
            (await checks.next_fetch()).set_result(APP_VERSION)
            await settle()
            manual = asyncio.create_task(main.check_update())
            (await checks.next_fetch()).set_result(NEW_VERSION)
            assert (await manual)["update_available"] is True
            await asyncio.wait_for(daily, timeout=2)
            await advance(24 * 60 * 60)
            assert checks.requests.empty()
            assert checks.frames == [UPDATE_FRAME]

    asyncio.run(scenario())


def test_automatic_failure_logs_only_exception_type(monkeypatch, capsys):
    debug = []
    monkeypatch.setattr(debug_log, "_debug_write", debug.append)

    async def scenario():
        async with daily_checks() as (checks, _):
            (await checks.next_fetch()).set_exception(ValueError("sensitive failure detail"))
            await settle()
            assert checks.frames == []

    asyncio.run(scenario())
    assert debug == ["AUTOMATIC UPDATE CHECK FAILED: ValueError"]
    assert capsys.readouterr().out == "AUTOMATIC UPDATE CHECK FAILED: ValueError\n"


def test_hung_fetch_times_out_and_shutdown_does_not_join_worker(monkeypatch):
    release = threading.Event()
    calls = []
    frames = []

    async def scenario():
        advance = fake_clock(monkeypatch)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def hung_fetch(version):
            calls.append(version)
            loop.call_soon_threadsafe(started.set)
            release.wait()
            return NEW_VERSION

        async def broadcast(frame):
            frames.append(frame)

        coordinator = update_check.UpdateCheckCoordinator(False, broadcast, hung_fetch)
        monkeypatch.setattr(main.app.state, "update_checks", coordinator, raising=False)
        try:
            check = asyncio.create_task(main.check_update())
            await asyncio.wait_for(started.wait(), timeout=2)
            await advance(19)
            assert not check.done()
            await advance(1)
            timeout_result = {"ok": False, "reason": "GitHub didn't respond in time."}
            assert await asyncio.wait_for(check, timeout=2) == timeout_result
            assert await main.check_update() == timeout_result
            assert calls == [APP_VERSION]
        finally:
            await asyncio.wait_for(coordinator.close(), timeout=2)

    # Use a bounded fail-safe to expose an accidental executor join without
    # leaving pytest stuck if shutdown starts waiting for the worker.
    fail_safe = threading.Timer(5, release.set)
    fail_safe.start()
    try:
        asyncio.run(scenario())
        assert not release.is_set()
        assert frames == []
    finally:
        release.set()
        fail_safe.cancel()


def test_missing_settings_defaults_to_enabled(tmp_path, capsys):
    assert update_check.load_auto_update_check(str(tmp_path / "settings.json")) is True
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("contents", "error_type"), [
    ("sensitive corrupt input", "JSONDecodeError"),
    ('{"auto_update_check": "false"}', "ValueError"),
])
def test_corrupt_settings_defaults_and_logs_only_type(tmp_path, monkeypatch, capsys, contents, error_type):
    path = tmp_path / "settings.json"
    path.write_text(contents, encoding="utf-8")
    debug = []
    monkeypatch.setattr(debug_log, "_debug_write", debug.append)

    assert update_check.load_auto_update_check(str(path)) is True
    assert debug == [f"SETTINGS LOAD FAILED: {error_type}"]
    assert capsys.readouterr().out == f"SETTINGS LOAD FAILED: {error_type}\n"


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    path = tmp_path / "settings.json"
    auth.publish_auth_state(auth_file, auth.create_auth_state("a" * 15))
    path.write_text('{"auto_update_check": false}', encoding="utf-8")
    monkeypatch.setattr(main, "SETTINGS_FILE", str(path))
    monkeypatch.setattr(persistence, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "AUTH_FILE", str(auth_file))
    monkeypatch.setattr(main, "_session_store", SessionStore(tmp_path / "sessions.json"))
    monkeypatch.setattr(main, "_login_throttle", LoginThrottle())
    monkeypatch.setenv(main.PUBLIC_ORIGIN_ENV, ORIGIN)
    monkeypatch.setattr(main, "_fetch_latest_version", lambda _: NEW_VERSION)
    return path


@pytest.fixture
def settings_app(settings_path):
    with TestClient(main.app, base_url=ORIGIN) as client:
        yield client, settings_path


def csrf_headers(client):
    return {main.CSRF_HEADER_NAME: client.cookies[main.CSRF_COOKIE_NAME]}


def sign_in(client):
    assert client.get("/login").status_code == 200
    response = client.post("/api/auth/login", json={"password": "a" * 15}, headers=csrf_headers(client))
    assert response.status_code == 200


def test_save_success_writes_private_file_and_broadcasts(settings_app, monkeypatch):
    client, path = settings_app
    sign_in(client)
    modes = []
    fchmod = os.fchmod

    def record_mode(fd, mode):
        modes.append(mode)
        fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", record_mode)
    with client.websocket_connect(WS_URL, headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "init"
        result = client.post(SETTINGS_API, json={"enabled": True}, headers=csrf_headers(client))
        assert result.json() == {"ok": True, "enabled": True}
        assert ws.receive_json() == {"type": "auto_update_check", "enabled": True}

    assert json.loads(path.read_text(encoding="utf-8")) == {"auto_update_check": True}
    assert modes == [0o600]
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_failure_before_replace_leaves_old_value(settings_app, monkeypatch, capsys):
    client, path = settings_app
    sign_in(client)
    debug = []
    frames = []

    async def broadcast(frame):
        frames.append(frame)

    def fail_replace(*args):
        raise PermissionError("sensitive path detail")

    monkeypatch.setattr(main.app.state.update_checks, "_broadcast", broadcast)
    monkeypatch.setattr(debug_log, "_debug_write", debug.append)
    monkeypatch.setattr(persistence.os, "replace", fail_replace)
    response = client.post(SETTINGS_API, json={"enabled": True}, headers=csrf_headers(client))

    assert response.json() == {"ok": False, "enabled": False, "error": "Couldn't save the setting."}
    assert main.app.state.update_checks.enabled is False
    assert json.loads(path.read_text(encoding="utf-8")) == {"auto_update_check": False}
    assert frames == []
    assert debug == ["SETTINGS SAVE FAILED: PermissionError"]
    assert "SETTINGS SAVE FAILED: PermissionError\n" in capsys.readouterr().out


def test_failure_after_replace_applies_and_broadcasts_new_value(settings_app, monkeypatch, capsys):
    client, path = settings_app
    sign_in(client)
    debug = []

    def fail_flush():
        raise OSError("sensitive flush detail")

    monkeypatch.setattr(debug_log, "_debug_write", debug.append)
    monkeypatch.setattr(persistence, "_fsync_data_directory", fail_flush)
    with client.websocket_connect(WS_URL, headers={"Origin": ORIGIN}) as ws:
        assert ws.receive_json()["type"] == "init"
        response = client.post(SETTINGS_API, json={"enabled": True}, headers=csrf_headers(client))
        assert response.json() == {
            "ok": False, "enabled": True, "error": "The setting was saved, but may not survive a power cut.",
        }
        assert ws.receive_json() == {"type": "auto_update_check", "enabled": True}

    assert main.app.state.update_checks.enabled is True
    assert json.loads(path.read_text(encoding="utf-8")) == {"auto_update_check": True}
    assert debug == ["SETTINGS SAVE FAILED: OSError"]
    assert "SETTINGS SAVE FAILED: OSError\n" in capsys.readouterr().out


def test_saves_are_serialized_through_broadcast(monkeypatch, tmp_path):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(persistence, "DATA_DIR", str(tmp_path))

    async def scenario():
        first_broadcast = asyncio.Event()
        release_broadcast = asyncio.Event()
        frames = []

        async def broadcast(frame):
            frames.append(frame)
            if not frame["enabled"]:
                first_broadcast.set()
                await release_broadcast.wait()

        coordinator = update_check.UpdateCheckCoordinator(True, broadcast, lambda _: APP_VERSION)
        first = asyncio.create_task(coordinator.save_enabled(str(path), False))
        await asyncio.wait_for(first_broadcast.wait(), timeout=2)
        second = asyncio.create_task(coordinator.save_enabled(str(path), True))
        try:
            await settle()
            assert not second.done()
            assert coordinator.enabled is False
            assert json.loads(path.read_text(encoding="utf-8")) == {"auto_update_check": False}
        finally:
            release_broadcast.set()
        assert await first == {"ok": True, "enabled": False}
        assert await second == {"ok": True, "enabled": True}
        assert frames == [
            {"type": "auto_update_check", "enabled": False},
            {"type": "auto_update_check", "enabled": True},
        ]

    asyncio.run(scenario())


def test_settings_endpoint_refuses_unauthenticated_requests(settings_app):
    client, _ = settings_app
    response = client.post(SETTINGS_API, json={"enabled": True})
    assert response.status_code == 401


def test_settings_endpoint_refuses_cross_site_request_without_csrf_token(settings_app):
    client, _ = settings_app
    sign_in(client)
    response = client.post(SETTINGS_API, json={"enabled": True}, headers={"Origin": "https://other.example"})
    assert response.status_code == 403
    assert response.json() == {"detail": "CSRF validation failed."}


def test_settings_endpoint_rejects_extra_fields(settings_app):
    client, _ = settings_app
    sign_in(client)
    response = client.post(SETTINGS_API, json={"enabled": True, "extra": 1}, headers=csrf_headers(client))
    assert response.status_code == 422


def test_websocket_init_includes_switch_state_and_found_update(settings_path):
    with TestClient(main.app, base_url=ORIGIN) as client:
        sign_in(client)

        with client.websocket_connect(WS_URL, headers={"Origin": ORIGIN}) as ws:
            init = ws.receive_json()
            assert init["auto_update_check"] is False
            assert init["update"] is None
            assert client.get("/api/check-update").json()["update_available"] is True
            assert ws.receive_json() == UPDATE_FRAME

        with client.websocket_connect(WS_URL, headers={"Origin": ORIGIN}) as ws:
            init = ws.receive_json()
            assert init["auto_update_check"] is False
            assert init["update"] == {"latest": NEW_VERSION}

    # A new service lifespan loads the same switch without the old result.
    with TestClient(main.app, base_url=ORIGIN) as restarted:
        sign_in(restarted)
        with restarted.websocket_connect(WS_URL, headers={"Origin": ORIGIN}) as ws:
            init = ws.receive_json()
            assert init["auto_update_check"] is False
            assert init["update"] is None


def test_lifespan_shutdown_leaves_hung_worker_and_ignores_late_completion(settings_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def hung_fetch(_version):
        started.set()
        release.wait()
        return NEW_VERSION

    monkeypatch.setattr(main, "_fetch_latest_version", hung_fetch)
    settings_path.write_text('{"auto_update_check": true}', encoding="utf-8")
    fail_safe = threading.Timer(5, release.set)
    fail_safe.start()
    try:
        with TestClient(main.app, base_url=ORIGIN):
            assert started.wait(timeout=2)
            first = main.app.state.update_checks
        assert not release.is_set()
        settings_path.write_text('{"auto_update_check": false}', encoding="utf-8")
        with TestClient(main.app, base_url=ORIGIN) as restarted:
            sign_in(restarted)
            release.set()
            assert first._worker.result(timeout=2) == NEW_VERSION
            with restarted.websocket_connect(WS_URL, headers={"Origin": ORIGIN}) as ws:
                assert ws.receive_json()["update"] is None
            assert first.latest is None
    finally:
        release.set()
        fail_safe.cancel()
