"""Authenticated SNMP credential storage and API tests."""

import asyncio
import builtins
import json
import os
import stat
from dataclasses import replace

import pytest

from simple_network_dashboard import debug_log, main, persistence, runtime_state
from simple_network_dashboard.config import APP_NAME
from simple_network_dashboard import snmp_poller as poller
from tests.test_device_commands import _csrf_headers
from tests import test_snmp_settings
from tests.test_snmp_settings import CUSTOM_SETTINGS, DEVICE, post_device

# Shared fixture: pytest finds it through this module attribute.
snmp_app = test_snmp_settings.snmp_app

BODY = {
    "username": "monitor-test-user", "auth_protocol": "SHA-256", "priv_protocol": "AES-128",
    "auth_password": "private-test-auth-password", "priv_password": "private-test-priv-password",
}
ENGINE_ID = bytes.fromhex("800000000102030405")
KEYS = poller.SnmpV3Keys(
    BODY["username"], "SHA-256", "AES-128", ENGINE_ID,
    b"private-auth-key-material-32byte", b"private-priv-key",
)
ERROR_DETAIL = "private exception detail"
SAVED = {
    "ok": True, "status": "saved", "username": BODY["username"],
    "auth_protocol": BODY["auth_protocol"], "priv_protocol": BODY["priv_protocol"],
}
NOT_SAVED = {"ok": True, "status": "not_saved"}
RECORD = {
    "username": BODY["username"], "auth_protocol": "SHA-256", "priv_protocol": "AES-128",
    "engine_id": ENGINE_ID.hex(), "auth_key": KEYS.auth_key.hex(), "priv_key": KEYS.priv_key.hex(),
    "host": DEVICE["host"], "port": CUSTOM_SETTINGS["snmp"]["port"],
}


@pytest.fixture
def storage_path(tmp_path):
    return tmp_path / "snmp-credentials.json"


@pytest.fixture
def debug_lines(monkeypatch):
    lines = []
    monkeypatch.setattr(debug_log, "_debug_write", lines.append)
    return lines


@pytest.fixture
def key_mock(monkeypatch):
    calls = []

    async def create(*args):
        calls.append(args)
        return KEYS

    monkeypatch.setattr(poller, "create_v3_keys", create)
    return calls


def _device(client, **fields):
    response = post_device(client, **{**CUSTOM_SETTINGS, **fields}).json()
    assert response["ok"]
    return response["devices"][-1]["id"]


def _url(device_id):
    return f"/api/devices/{device_id}/snmp-credentials"


def _put(client, device_id, **fields):
    return client.put(_url(device_id), json={**BODY, **fields}, headers=_csrf_headers(client))


def _clear(client, device_id):
    return client.delete(_url(device_id), headers=_csrf_headers(client))


def _delete(client, device_id):
    return client.delete(f"/api/devices/{device_id}", headers=_csrf_headers(client))


def _edit(client, device_id, **fields):
    response = post_device(client, id=device_id, **fields)
    assert response.json()["ok"]
    return response


def _no_secrets(*outputs, allow_username=False):
    secrets = (
        BODY["auth_password"], BODY["priv_password"], KEYS.auth_key.decode(), KEYS.priv_key.decode(),
        KEYS.auth_key.hex(), KEYS.priv_key.hex(), ERROR_DETAIL,
    )
    if not allow_username:
        secrets += (BODY["username"],)
    for output in outputs:
        assert all(secret not in output for secret in secrets)


def test_missing_store_can_set_and_reload_keys(snmp_app, storage_path, key_mock, debug_lines, capsys, caplog):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        assert client.get(_url(device_id)).json() == NOT_SAVED
        assert _clear(client, device_id).json() == {"ok": True}
        assert not storage_path.exists()
        response = _put(client, device_id)
        assert response.json() == SAVED
        assert key_mock == [(
            RECORD["host"], RECORD["port"], BODY["username"], BODY["auth_protocol"],
            BODY["auth_password"], BODY["priv_protocol"], BODY["priv_password"],
        )]
        raw = storage_path.read_text(encoding="utf-8")
        assert json.loads(raw) == {"_app": APP_NAME, "devices": {device_id: RECORD}}
        assert BODY["auth_password"] not in raw and BODY["priv_password"] not in raw
        assert not storage_path.with_suffix(".json.bak").exists()
        status = client.get(_url(device_id))
        assert status.json() == SAVED
        _no_secrets(response.text, status.text, allow_username=True)

    with start() as client:
        assert client.get(_url(device_id)).json() == SAVED
    _no_secrets(*debug_lines, capsys.readouterr().out, caplog.text)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode does not apply on Windows")
def test_credentials_file_is_private(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        assert _put(client, _device(client)).json() == SAVED
        assert stat.S_IMODE(storage_path.stat().st_mode) == 0o600


@pytest.mark.parametrize("bad_file", [
    "unreadable", "bad-json", "wrong-shape", "wrong-app", "bad-hex", "auth-length", "priv-length",
    "auth-protocol", "priv-protocol", "empty-username", "empty-engine", "extra-field",
])
def test_bad_file_latches_storage_problem(snmp_app, storage_path, bad_file, monkeypatch, key_mock, debug_lines, capsys):
    start, _ = snmp_app
    entry = RECORD.copy()
    changes = {
        "bad-hex": {"auth_key": "xz"}, "auth-length": {"auth_key": "aa" * 31},
        "priv-length": {"priv_key": "aa" * 17}, "auth-protocol": {"auth_protocol": "MD5"},
        "priv-protocol": {"priv_protocol": "DES"}, "empty-username": {"username": ""},
        "empty-engine": {"engine_id": ""}, "extra-field": {"password": BODY["auth_password"]},
    }
    entry.update(changes.get(bad_file, {}))
    data = {"_app": APP_NAME, "devices": {"seed": RECORD, "bad": entry}}
    if bad_file == "wrong-shape":
        data["devices"] = [entry]
    if bad_file == "wrong-app":
        data["_app"] = "Other"
    original = b"invalid json" if bad_file == "bad-json" else json.dumps(data).encode()
    storage_path.write_bytes(original)
    if bad_file == "unreadable":
        real_open = builtins.open

        def deny(path, *args, **kwargs):
            if path == str(storage_path):
                raise PermissionError(ERROR_DETAIL)
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", deny)

    with start() as client:
        device_id = _device(client)
        assert client.get(_url(device_id)).json() == {"ok": True, "status": "storage_problem"}
        error = {"ok": False, "error": "SNMP credential storage is unavailable. Check the server logs."}
        assert _put(client, device_id).json() == error
        assert _clear(client, device_id).json() == error
        assert not key_mock
        assert storage_path.read_bytes() == original
    stdout = capsys.readouterr().out
    assert len([line for line in debug_lines if "SNMP CREDENTIALS LOAD FAILED" in line]) == 1
    assert stdout.count("SNMP CREDENTIALS LOAD FAILED") == 1
    _no_secrets(stdout, *debug_lines)


@pytest.mark.parametrize(("result", "message"), [
    ("invalid host", "The saved SNMP host is invalid."),
    ("dns timeout", "Looking up the SNMP host timed out."),
    ("dns", "The SNMP host could not be resolved."),
    ("blocked", "The saved SNMP host is not an allowed target."),
    ("timeout", "The SNMP device did not respond in time."),
    ("auth failed", "The SNMP device rejected the credentials."),
    ("bad response", "The SNMP device returned an invalid response."),
    ("engine id changed", "The SNMP engine ID changed during verification. Try again."),
    ("no snmp data", "The SNMP device returned no data."),
    ("failed", "The server could not verify the SNMP credentials."),
    (ERROR_DETAIL, "The server could not verify the SNMP credentials."),
])
def test_key_creation_error_is_fixed_and_saves_nothing(
    snmp_app, storage_path, monkeypatch, debug_lines, capsys, caplog, result, message,
):
    async def fail(*args):
        return result

    monkeypatch.setattr(poller, "create_v3_keys", fail)
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        response = _put(client, device_id)
        assert response.json() == {"ok": False, "error": message}
        assert not storage_path.exists()
    _no_secrets(response.text, *debug_lines, capsys.readouterr().out, caplog.text)


def test_unknown_device_and_disabled_snmp_refuse_set(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        unknown = {"ok": False, "error": "That device does not exist."}
        assert client.get(_url("unknown")).json() == unknown
        assert _put(client, "unknown").json() == unknown
        assert _clear(client, "unknown").json() == unknown
        device_id = _device(client, snmp={"enabled": False})
        assert _put(client, device_id).json() == {
            "ok": False, "error": "Enable SNMP for this device before saving credentials.",
        }
        assert not key_mock and not storage_path.exists()


@pytest.mark.parametrize("field", ["auth_password", "priv_password"])
@pytest.mark.parametrize("length", [7, 8, 256, 257])
def test_password_length_limits(snmp_app, storage_path, key_mock, field, length):
    start, _ = snmp_app
    with start() as client:
        response = _put(client, _device(client), **{field: "x" * length})
        if 8 <= length <= 256:
            assert response.json() == SAVED
            assert len(key_mock) == 1
        else:
            assert response.status_code == 422
            assert not key_mock and not storage_path.exists()


def test_malformed_put_is_private(snmp_app, storage_path, key_mock, debug_lines, capsys, caplog):
    start, _ = snmp_app
    with start() as client:
        response = _put(client, _device(client), extra=ERROR_DETAIL)
        assert response.status_code == 422
        assert response.json() == {"ok": False, "error": "The request was not valid."}
        assert not key_mock and not storage_path.exists()
    _no_secrets(response.text, *debug_lines, capsys.readouterr().out, caplog.text)


def test_host_change_hides_keys_until_original_host_returns(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        assert _put(client, device_id).json() == SAVED
        original = storage_path.read_bytes()
        _edit(client, device_id, host="192.168.1.21")
        assert client.get(_url(device_id)).json() == NOT_SAVED
        _edit(client, device_id, host=DEVICE["host"])
        assert client.get(_url(device_id)).json() == SAVED
        assert storage_path.read_bytes() == original


def test_snmp_port_change_hides_keys(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        assert _put(client, device_id).json() == SAVED
        original = storage_path.read_bytes()
        _edit(client, device_id, snmp={"enabled": True, "port": 2161})
        assert client.get(_url(device_id)).json() == NOT_SAVED
        assert storage_path.read_bytes() == original


@pytest.mark.parametrize("change", ["host", "port", "disabled", "deleted", "recovery", "storage"])
def test_mid_set_changes_prevent_save(snmp_app, storage_path, monkeypatch, debug_lines, capsys, caplog, change):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)

        async def change_settings(*args):
            if change == "host":
                await asyncio.to_thread(_edit, client, device_id, host="192.168.1.21")
            elif change == "port":
                await asyncio.to_thread(_edit, client, device_id, snmp={"enabled": True, "port": 2161})
            elif change == "disabled":
                await asyncio.to_thread(_edit, client, device_id, snmp={"enabled": False, "port": 1161})
            elif change == "deleted":
                response = await asyncio.to_thread(_delete, client, device_id)
                assert response.json()["ok"]
            elif change == "recovery":
                runtime_state._recovery_mode = True
            else:
                main._snmp_store.available = False
            return KEYS

        monkeypatch.setattr(poller, "create_v3_keys", change_settings)
        response = _put(client, device_id)
        assert response.json() == {"ok": False, "error": "The device settings changed while saving. Try again."}
        assert not storage_path.exists()
    _no_secrets(response.text, *debug_lines, capsys.readouterr().out, caplog.text)


def test_clear_waits_for_slow_set(snmp_app, storage_path, monkeypatch):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)

        async def race_requests():
            verifying = asyncio.Event()
            allow_set = asyncio.Event()
            clear_waiting = asyncio.Event()
            original_lock = main._snmp_store.lock

            class ObservedLock:
                async def __aenter__(self):
                    if original_lock.locked():
                        clear_waiting.set()
                    return await original_lock.__aenter__()

                async def __aexit__(self, *args):
                    return await original_lock.__aexit__(*args)

            async def slow(*args):
                verifying.set()
                await allow_set.wait()
                return KEYS

            monkeypatch.setattr(main._snmp_store, "lock", ObservedLock())
            monkeypatch.setattr(poller, "create_v3_keys", slow)
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                setting = group.create_task(asyncio.to_thread(_put, client, device_id))
                try:
                    await verifying.wait()
                    clearing = group.create_task(asyncio.to_thread(_clear, client, device_id))
                    await clear_waiting.wait()
                    assert not clearing.done()
                    assert not storage_path.exists()
                finally:
                    allow_set.set()
            assert setting.result().json() == SAVED
            assert clearing.result().json() == {"ok": True}

        client.portal.call(race_requests)
        assert client.get(_url(device_id)).json() == NOT_SAVED
        assert json.loads(storage_path.read_text(encoding="utf-8"))["devices"] == {}


def test_recovery_mode_refuses_set_and_clear(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        assert _put(client, device_id).json() == SAVED
        original = storage_path.read_bytes()
        runtime_state._recovery_mode = True
        error = {"ok": False, "error": main._RECOVERY_READ_ONLY_ERROR}
        assert _put(client, device_id).json() == error
        assert _clear(client, device_id).json() == error
        assert storage_path.read_bytes() == original and len(key_mock) == 1


@pytest.mark.parametrize("fail_devices", [False, True])
def test_delete_clears_credentials_only_after_confirmed_device_save(
    snmp_app, storage_path, key_mock, tmp_path, monkeypatch, fail_devices,
):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        assert _put(client, device_id).json() == SAVED
        original = storage_path.read_bytes()
        real_write = persistence._write_private_payload
        paths = []

        def track_write(path, contents, on_replaced=None):
            paths.append(path)
            if fail_devices and path.endswith("devices.json.bak"):
                raise OSError(ERROR_DETAIL)
            if path == str(storage_path):
                for filename in ("devices.json", "devices.json.bak"):
                    assert json.loads((tmp_path / filename).read_text(encoding="utf-8"))["devices"] == []
            real_write(path, contents, on_replaced)

        monkeypatch.setattr(persistence, "_write_private_payload", track_write)
        response = _delete(client, device_id).json()
        assert response["ok"] is not fail_devices
        assert paths[:2] == [str(tmp_path / "devices.json"), str(tmp_path / "devices.json.bak")]
        if fail_devices:
            assert len(paths) == 2
            assert storage_path.read_bytes() == original
        else:
            assert paths[2:] == [str(storage_path)]
            assert json.loads(storage_path.read_text(encoding="utf-8"))["devices"] == {}


@pytest.mark.parametrize("action", ["set", "delete"])
def test_credential_replace_failure_preserves_previous_file(
    snmp_app, storage_path, key_mock, monkeypatch, debug_lines, capsys, caplog, action,
):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        assert _put(client, device_id).json() == SAVED
        original = storage_path.read_bytes()
        real_replace = persistence.os.replace

        def fail_replace(source, destination):
            if destination == str(storage_path):
                raise OSError(ERROR_DETAIL)
            return real_replace(source, destination)

        monkeypatch.setattr(persistence.os, "replace", fail_replace)
        if action == "set":
            async def new_keys(*args):
                return replace(KEYS, username="replacement-user")

            monkeypatch.setattr(poller, "create_v3_keys", new_keys)
            response = _put(client, device_id, username="replacement-user")
            assert response.json() == {"ok": False, "error": "The server could not write SNMP credentials."}
            assert client.get(_url(device_id)).json() == SAVED
        else:
            response = _delete(client, device_id)
            assert response.json() == {
                "ok": True, "devices": [],
                "warning": "The device was deleted, but its SNMP credentials could not be removed.",
            }
        assert storage_path.read_bytes() == original
        assert not list(storage_path.parent.glob(".devices-*.tmp"))
    stdout = capsys.readouterr().out
    assert "SNMP CREDENTIALS WRITE FAILED" in stdout
    assert any("SNMP CREDENTIALS WRITE FAILED" in line for line in debug_lines)
    _no_secrets(response.text, *debug_lines, stdout, caplog.text)
