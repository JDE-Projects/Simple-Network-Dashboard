"""Authenticated SNMP credential storage and API tests."""

import asyncio
import builtins
import json
import os
import stat
from dataclasses import replace

import pytest

from simple_network_dashboard import (
    debug_log,
    main,
    persistence,
    runtime_state,
    snmp_credentials,
)
from simple_network_dashboard import snmp_poller as poller
from simple_network_dashboard.config import APP_NAME
from tests import test_snmp_settings
from tests.test_device_commands import _csrf_headers
from tests.test_snmp_settings import CUSTOM_SETTINGS, DEVICE, KEYS, post_device
from tests.test_snmp_settings import LOGIN as BODY

# Shared fixture: pytest finds it through this module attribute.
snmp_app = test_snmp_settings.snmp_app
key_mock = test_snmp_settings.key_mock

ERROR_DETAIL = "private exception detail"
SAVED = {
    "ok": True, "status": "saved", "username": BODY["username"],
    "auth_protocol": BODY["auth_protocol"], "priv_protocol": BODY["priv_protocol"],
}
NOT_SAVED = {"ok": True, "status": "not_saved"}
RECORD = {
    "username": BODY["username"], "auth_protocol": "SHA-256", "priv_protocol": "AES-128",
    "engine_id": KEYS.engine_id.hex(), "auth_key": KEYS.auth_key.hex(), "priv_key": KEYS.priv_key.hex(),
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


def _device(client, **fields):
    response = _save_login(client, **{**CUSTOM_SETTINGS, **fields}).json()
    assert response["ok"]
    return response["id"]


def _url(device_id):
    return f"/api/devices/{device_id}/snmp-credentials"


def _save_login(client, login=None, **fields):
    return post_device(client, snmp_login=BODY if login is None else login, **fields)


def _delete(client, device_id):
    return client.delete(f"/api/devices/{device_id}", headers=_csrf_headers(client))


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
        assert not storage_path.exists()
        response = _save_login(client, **CUSTOM_SETTINGS)
        device_id = response.json()["id"]
        assert response.json()["ok"]
        assert response.json()["devices"] == client.get("/api/devices").json()
        assert response.json()["devices"][0]["id"] == device_id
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
        _no_secrets(response.text)
        _no_secrets(status.text, allow_username=True)

    with start() as client:
        assert client.get(_url(device_id)).json() == SAVED
    _no_secrets(*debug_lines, capsys.readouterr().out, caplog.text)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode does not apply on Windows")
def test_credentials_file_is_private(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        _device(client)
        assert stat.S_IMODE(storage_path.stat().st_mode) == 0o600


def test_filtered_payload_requires_snmp_enabled(storage_path, monkeypatch):
    monkeypatch.setattr(snmp_credentials, "SNMP_CREDENTIALS_FILE", str(storage_path))
    monkeypatch.setattr(persistence, "DATA_DIR", str(storage_path.parent))
    store = snmp_credentials.CredentialStore.load()
    for device_id in ("enabled", "disabled", "missing"):
        assert store.set(device_id, KEYS, RECORD["host"], 161)
    devices = [
        {"id": "enabled", "host": RECORD["host"], "snmp": {"enabled": True, "port": 161}},
        {"id": "disabled", "host": RECORD["host"], "snmp": {"enabled": False, "port": 161}},
        {"id": "missing", "host": RECORD["host"]},
    ]
    assert all(store.matching_keys(device) == KEYS for device in devices)
    assert json.loads(store.filtered_payload(devices)) == {
        "_app": APP_NAME, "devices": {"enabled": {**RECORD, "port": 161}},
    }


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
        device_id = post_device(client).json()["id"]
        assert client.get(_url(device_id)).json() == {"ok": True, "status": "storage_problem"}
        before = client.get("/api/devices").json()
        error = {"ok": False, "error": snmp_credentials.STORAGE_ERROR}
        assert _save_login(client, id=device_id, **CUSTOM_SETTINGS).json() == error
        assert client.get("/api/devices").json() == before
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
    (OSError(ERROR_DETAIL), "The server could not verify the SNMP credentials."),
])
def test_key_creation_error_is_fixed_and_saves_nothing(
    snmp_app, storage_path, monkeypatch, debug_lines, capsys, caplog, result, message,
):
    async def fail(*args):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(poller, "create_v3_keys", fail)
    start, _ = snmp_app
    with start() as client:
        response = _save_login(client, **CUSTOM_SETTINGS)
        assert response.json() == {"ok": False, "error": message}
        assert client.get("/api/devices").json() == []
        assert not (storage_path.parent / "devices.json").exists()
        assert not storage_path.exists()
    _no_secrets(response.text, *debug_lines, capsys.readouterr().out, caplog.text)


def test_save_logs_unexpected_check_exception(snmp_app, storage_path, monkeypatch, debug_lines):
    async def fail(*args):
        raise RuntimeError(BODY["auth_password"])

    monkeypatch.setattr(poller, "create_v3_keys", fail)
    start, _ = snmp_app
    with start() as client:
        response = _save_login(client, **CUSTOM_SETTINGS)
        assert response.json() == {
            "ok": False, "error": "The server could not verify the SNMP credentials.",
        }
    assert f"SNMP LOGIN CHECK {RECORD['host']}:{RECORD['port']} → failed (RuntimeError)" in debug_lines
    _no_secrets(*debug_lines)


def test_missing_login_saves_nothing(snmp_app, storage_path, key_mock):
    start, broadcast = snmp_app
    with start() as client:
        assert post_device(client, **CUSTOM_SETTINGS).json() == {
            "ok": False, "error": "Enter the SNMP login.",
        }
        assert client.get("/api/devices").json() == []
        assert not (storage_path.parent / "devices.json").exists()
        assert not storage_path.exists() and not key_mock and not broadcast


def test_unknown_device_and_disabled_snmp_refuse_login(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        unknown = {"ok": False, "error": "That device does not exist."}
        assert client.get(_url("unknown")).json() == unknown
        assert _save_login(client, id="unknown", **CUSTOM_SETTINGS).json() == unknown
        assert _save_login(client).json() == {
            "ok": False, "error": "Enable SNMP for this device before saving credentials.",
        }
        assert client.get("/api/devices").json() == []
        assert not key_mock and not storage_path.exists()


@pytest.mark.parametrize("field", ["auth_password", "priv_password"])
@pytest.mark.parametrize("length", [7, 8, 256, 257])
def test_password_length_limits(snmp_app, storage_path, key_mock, field, length):
    start, _ = snmp_app
    with start() as client:
        response = _save_login(client, {**BODY, field: "x" * length}, **CUSTOM_SETTINGS)
        if 8 <= length <= 256:
            assert response.json()["ok"]
            assert len(key_mock) == 1
        else:
            assert response.status_code == 422
            assert not key_mock and not storage_path.exists()


def test_malformed_login_is_private(snmp_app, storage_path, key_mock, debug_lines, capsys, caplog):
    start, _ = snmp_app
    with start() as client:
        response = _save_login(client, {**BODY, "extra": ERROR_DETAIL}, **CUSTOM_SETTINGS)
        assert response.status_code == 422
        assert response.json() == {"ok": False, "error": "The request was not valid."}
        assert not key_mock and not storage_path.exists()
    _no_secrets(response.text, *debug_lines, capsys.readouterr().out, caplog.text)


@pytest.mark.parametrize("protocol", ["", "MD5", None])
def test_missing_or_unknown_protocol_has_plain_error(snmp_app, storage_path, key_mock, protocol):
    start, _ = snmp_app
    login = {key: value for key, value in BODY.items() if key != "auth_protocol"}
    if protocol is not None:
        login["auth_protocol"] = protocol
    with start() as client:
        response = _save_login(client, login, **CUSTOM_SETTINGS)
        assert response.status_code == 422
        assert response.json() == {
            "ok": False, "error": "Choose an SNMP authentication protocol that matches the device.",
        }
        assert not key_mock and not storage_path.exists()


@pytest.mark.parametrize("storage_unavailable", [False, True])
def test_rename_preserves_login_without_verification(snmp_app, storage_path, key_mock, storage_unavailable):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        original = storage_path.read_bytes()
        main._snmp_store.available = not storage_unavailable
        assert post_device(client, id=device_id, name="Renamed").json()["ok"]
        assert len(key_mock) == 1
        assert storage_path.read_bytes() == original
        status = {"ok": True, "status": "storage_problem"} if storage_unavailable else SAVED
        assert client.get(_url(device_id)).json() == status


@pytest.mark.parametrize("change", [
    {"host": "192.168.1.21"},
    {"snmp": {"enabled": True, "port": 2161}},
])
def test_address_change_requires_login(snmp_app, storage_path, key_mock, change):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        original = storage_path.read_bytes()
        before = client.get("/api/devices").json()
        assert post_device(client, id=device_id, **change).json() == {
            "ok": False, "error": "Enter the SNMP login.",
        }
        assert client.get("/api/devices").json() == before
        assert len(key_mock) == 1 and storage_path.read_bytes() == original
        response = _save_login(client, id=device_id, **change).json()
        assert response["ok"] and response["id"] == device_id
        assert key_mock[-1][:2] == (
            change.get("host", RECORD["host"]),
            change.get("snmp", {}).get("port", RECORD["port"]),
        )
        assert client.get(_url(device_id)).json() == SAVED
        assert storage_path.read_bytes() != original


def test_reenable_requires_login(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        device_id = post_device(client).json()["id"]
        assert post_device(client, id=device_id, **CUSTOM_SETTINGS).json() == {
            "ok": False, "error": "Enter the SNMP login.",
        }
        assert not key_mock and not storage_path.exists()
        assert _save_login(client, id=device_id, **CUSTOM_SETTINGS).json()["ok"]
        assert client.get(_url(device_id)).json() == SAVED


@pytest.mark.parametrize("fail_clear", [False, True])
def test_disabling_snmp_clears_login(snmp_app, storage_path, key_mock, monkeypatch, debug_lines, fail_clear):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        original = storage_path.read_bytes()
        if fail_clear:
            monkeypatch.setattr(main._snmp_store, "clear", lambda _: False)
        response = post_device(client, id=device_id, snmp={"enabled": False, "port": 1161}).json()
        assert response["ok"] and response["id"] == device_id
        assert not response["devices"][0]["snmp"]["enabled"]
        if fail_clear:
            assert response["warning"] == "The device was saved, but its SNMP credentials could not be removed."
            assert any("SNMP CREDENTIALS DELETE FAILED" in line for line in debug_lines)
            assert storage_path.read_bytes() == original
        else:
            assert "warning" not in response
            assert client.get(_url(device_id)).json() == NOT_SAVED
            assert json.loads(storage_path.read_bytes())["devices"] == {}
        assert len(key_mock) == 1


def test_login_change_at_same_address(snmp_app, storage_path, key_mock, monkeypatch):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)

        async def replacement(*args):
            key_mock.append(args)
            return replace(KEYS, username="replacement-user", auth_key=b"x" * 32)

        monkeypatch.setattr(poller, "create_v3_keys", replacement)
        assert _save_login(client, {**BODY, "username": "replacement-user"}, id=device_id).json()["ok"]
        assert len(key_mock) == 2 and key_mock[-1][:3] == (RECORD["host"], RECORD["port"], "replacement-user")
        assert client.get(_url(device_id)).json() == {**SAVED, "username": "replacement-user"}
        assert json.loads(storage_path.read_bytes())["devices"][device_id]["auth_key"] == (b"x" * 32).hex()


@pytest.mark.parametrize("change", ["name", "commands", "deleted", "recovery", "storage", "other"])
def test_changes_during_verification(snmp_app, storage_path, key_mock, monkeypatch, change):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        original = storage_path.read_bytes()

        async def change_settings(*args):
            assert main._snmp_store.lock.locked()
            if change == "name":
                response = await asyncio.to_thread(post_device, client, id=device_id, name="Concurrent edit")
                assert response.json()["ok"]
            elif change == "commands":
                response = await asyncio.to_thread(
                    client.put, f"/api/devices/{device_id}/commands",
                    json={"commands": [test_snmp_settings.COMMAND]}, headers=_csrf_headers(client),
                )
                assert response.json()["ok"]
            elif change == "deleted":
                # The delete publishes the new inventory before waiting to clear the login.
                delete_task = asyncio.create_task(asyncio.to_thread(_delete, client, device_id))
                pending_deletes.append(delete_task)
                async with asyncio.timeout(5):
                    while main._find_device(device_id) is not None:
                        await asyncio.sleep(0.01)
            elif change == "recovery":
                runtime_state._recovery_mode = True
            elif change == "storage":
                main._snmp_store.available = False
            else:
                response = await asyncio.to_thread(post_device, client, name="Other device")
                assert response.json()["ok"]
            return KEYS

        pending_deletes = []

        async def exercise():
            response = await asyncio.to_thread(_save_login, client, id=device_id, name="Verified edit")
            for task in pending_deletes:
                assert (await task).json()["ok"]
            return response

        monkeypatch.setattr(poller, "create_v3_keys", change_settings)
        response = client.portal.call(exercise)
        devices = client.get("/api/devices").json()
        if change == "other":
            assert response.json()["ok"]
            assert [device["name"] for device in devices] == ["Verified edit", "Other device"]
        else:
            errors = {"recovery": main._RECOVERY_READ_ONLY_ERROR, "storage": snmp_credentials.STORAGE_ERROR}
            assert response.json() == {
                "ok": False,
                "error": errors.get(change, "The device settings changed while saving. Try again."),
            }
            if change == "deleted":
                assert devices == []
                assert json.loads(storage_path.read_bytes())["devices"] == {}
            else:
                assert storage_path.read_bytes() == original
                assert devices[0]["name"] == ("Concurrent edit" if change == "name" else DEVICE["name"])
                assert devices[0]["commands"] == ([test_snmp_settings.COMMAND] if change == "commands" else [])


def test_recovery_mode_refuses_save_with_login(snmp_app, storage_path, key_mock):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        original = storage_path.read_bytes()
        before = client.get("/api/devices").json()
        runtime_state._recovery_mode = True
        assert _save_login(client, id=device_id, name="Blocked edit").json() == {
            "ok": False, "error": main._RECOVERY_READ_ONLY_ERROR,
        }
        assert client.get("/api/devices").json() == before
        assert storage_path.read_bytes() == original and len(key_mock) == 1


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_credential_write_routes_removed(snmp_app, key_mock, method):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        response = client.request(method, _url(device_id), json=BODY, headers=_csrf_headers(client))
        assert response.status_code in {404, 405}
        assert client.get(_url(device_id)).json() == SAVED


@pytest.mark.parametrize("fail_devices", [False, True])
def test_delete_clears_credentials_only_after_confirmed_device_save(
    snmp_app, storage_path, key_mock, tmp_path, monkeypatch, fail_devices,
):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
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
            response = _save_login(client, {**BODY, "username": "replacement-user"}, id=device_id)
            assert response.json() == {
                "ok": False, "error": "The server could not write SNMP credentials. Nothing was saved.",
            }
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


@pytest.mark.parametrize(("editing", "fail_restore"), [(False, False), (True, False), (True, True)])
def test_login_write_failure_rolls_back_device(
    snmp_app, storage_path, key_mock, monkeypatch, debug_lines, capsys, caplog, editing, fail_restore,
):
    start, broadcasts = snmp_app
    with start() as client:
        device_id = _device(client) if editing else None
        before = client.get("/api/devices").json()
        original = storage_path.read_bytes() if editing else None
        real_write = persistence._write_private_payload
        attempted = []

        def fail_credentials(path, contents, on_replaced=None):
            if path == str(storage_path):
                client_devices = runtime_state._devices_cache
                attempted.append(client_devices)
                assert client_devices[0]["name"] == "Attempted name"
                raise OSError(ERROR_DETAIL)
            if attempted and fail_restore:
                raise OSError(ERROR_DETAIL)
            real_write(path, contents, on_replaced)

        monkeypatch.setattr(persistence, "_write_private_payload", fail_credentials)
        response = _save_login(client, id=device_id, name="Attempted name", **CUSTOM_SETTINGS)
        error = ("The device was saved without its SNMP login." if fail_restore
                 else "The server could not write SNMP credentials. Nothing was saved.")
        assert response.json() == {"ok": False, "error": error}
        assert len(attempted) == 1
        expected = attempted[0] if fail_restore else before
        assert client.get("/api/devices").json() == expected
        assert broadcasts[-1] == {"type": "devices", "devices": expected}
        for filename in ("devices.json", "devices.json.bak"):
            assert json.loads((storage_path.parent / filename).read_bytes())["devices"] == expected
        assert (storage_path.read_bytes() if storage_path.exists() else None) == original
    captured = capsys.readouterr()
    log_text = "\n".join(debug_lines)
    expected_log = "SNMP DEVICE RESTORE FAILED" if fail_restore else "SNMP DEVICE SAVE ROLLED BACK"
    assert expected_log in log_text and expected_log in captured.out
    _no_secrets(response.text, log_text, captured.out, captured.err, caplog.text)


@pytest.mark.parametrize("failed_file", ["devices.json.bak", "snmp-credentials.json"])
def test_save_rolls_back_when_failure_follows_replacement(
    snmp_app, storage_path, key_mock, monkeypatch, failed_file,
):
    start, _ = snmp_app
    with start() as client:
        device_id = _device(client)
        original = storage_path.read_bytes()
        before = client.get("/api/devices").json()
        real_write = persistence._write_private_payload
        failed = False

        def fail_once(path, contents, on_replaced=None):
            nonlocal failed
            real_write(path, contents, on_replaced)
            if not failed and path.endswith(failed_file):
                failed = True
                raise OSError(ERROR_DETAIL)

        async def replacement(*args):
            return replace(KEYS, username="replacement-user")

        monkeypatch.setattr(persistence, "_write_private_payload", fail_once)
        monkeypatch.setattr(poller, "create_v3_keys", replacement)
        assert not _save_login(client, id=device_id, name="Attempted name").json()["ok"]
        assert failed
        assert client.get("/api/devices").json() == before
        assert client.get(_url(device_id)).json() == SAVED
        assert storage_path.read_bytes() == original
        for filename in ("devices.json", "devices.json.bak"):
            assert json.loads((storage_path.parent / filename).read_bytes())["devices"] == before


@pytest.mark.parametrize("restore_fails", [False, True])
def test_store_set_restores_previous_file_after_late_failure(
    storage_path, monkeypatch, debug_lines, restore_fails,
):
    monkeypatch.setattr(snmp_credentials, "SNMP_CREDENTIALS_FILE", str(storage_path))
    store = snmp_credentials.CredentialStore.load()
    assert store.set("dev_a", KEYS, RECORD["host"], RECORD["port"])
    original = storage_path.read_bytes()
    real_write = persistence._write_private_payload
    calls = []

    def fail_after_replace(path, contents, on_replaced=None):
        calls.append(path)
        if len(calls) == 1 or restore_fails:
            real_write(path, contents, on_replaced)
            raise OSError(ERROR_DETAIL)
        real_write(path, contents, on_replaced)

    monkeypatch.setattr(persistence, "_write_private_payload", fail_after_replace)
    assert not store.set("dev_b", replace(KEYS, username="other"), "10.0.0.9", 161)
    assert len(calls) == 2
    if restore_fails:
        assert not store.available
        assert any("SNMP CREDENTIALS RESTORE FAILED" in line for line in debug_lines)
    else:
        assert store.available
        assert storage_path.read_bytes() == original
        assert not store.has_entry("dev_b") and store.has_entry("dev_a")
    _no_secrets(*debug_lines)


def test_storage_problem_heals_once_the_file_reads_again(storage_path, monkeypatch, debug_lines):
    monkeypatch.setattr(snmp_credentials, "SNMP_CREDENTIALS_FILE", str(storage_path))
    good = snmp_credentials.CredentialStore.load()
    assert good.set("dev_a", KEYS, RECORD["host"], RECORD["port"])
    valid = storage_path.read_bytes()
    storage_path.write_text("not json", encoding="utf-8")

    store = snmp_credentials.CredentialStore.load()
    assert not store.available
    assert not store.set("dev_b", KEYS, RECORD["host"], RECORD["port"])
    assert storage_path.read_text(encoding="utf-8") == "not json"

    monkeypatch.setattr(snmp_credentials, "_RETRY_SECONDS", 0)
    assert not store.available
    assert storage_path.read_text(encoding="utf-8") == "not json"
    assert not any("RECOVERED" in line for line in debug_lines)

    storage_path.write_bytes(valid)
    assert store.available
    assert store.has_entry("dev_a")
    assert store.matching_keys({"id": "dev_a", "host": RECORD["host"], "snmp": {"port": RECORD["port"]}}) == KEYS
    assert len([line for line in debug_lines if "SNMP CREDENTIALS RECOVERED" in line]) == 1
    _no_secrets(*debug_lines)


def test_storage_problem_waits_between_retries(storage_path, monkeypatch):
    monkeypatch.setattr(snmp_credentials, "SNMP_CREDENTIALS_FILE", str(storage_path))
    storage_path.write_text("not json", encoding="utf-8")
    store = snmp_credentials.CredentialStore.load()
    reads = []
    real_read = snmp_credentials._read_entries
    monkeypatch.setattr(snmp_credentials, "_read_entries", lambda: (reads.append(1), real_read())[1])
    for _ in range(5):
        assert not store.available
    assert reads == []
