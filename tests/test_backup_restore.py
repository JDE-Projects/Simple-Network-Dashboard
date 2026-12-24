"""Authenticated backup download, validation, restore, and crash recovery."""

import asyncio
import base64
import copy
import errno
import json
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from simple_network_dashboard import (
    APP_VERSION,
    backup,
    main,
    persistence,
    runtime_state,
)
from simple_network_dashboard.config import (
    APP_NAME,
    BACKUP_FORMAT,
    MAX_COMMAND_LEN,
    MAX_COMMANDS_PER_DEVICE,
    MAX_CONFIG_BYTES,
    MAX_CONFIRM_LEN,
    MAX_DEVICES,
    MAX_HOST_LEN,
    MAX_NAME_LEN,
    MAX_REQUEST_BODY_BYTES,
    MAX_RESTORE_BODY_BYTES,
    MAX_RESTORE_CONFIG_BYTES,
    MAX_RESTORE_DEVICES,
    MAX_USERNAME_LEN,
    socket_json_size,
)
from tests import test_snmp_settings
from tests.app_files import app_modules
from tests.test_device_commands import _csrf_headers
from tests.test_private_storage import guard_file_reads
from tests.test_snmp_settings import (
    COMMAND,
    CUSTOM_SETTINGS,
    DEVICE,
    KEYS,
    LOGIN,
    post_device,
)

snmp_app = test_snmp_settings.snmp_app

RECOVERY_FAILED_MESSAGE = (
    "A restore did not finish cleanly, so changes are paused to protect your saved data. "
    "Restart the dashboard to finish it. If this message comes back after a restart, "
    "run journalctl -u simple-network-dashboard on the server to see why."
)


def _device(number=1, **fields):
    return persistence._device_record({**DEVICE, "id": f"dev_{number:012x}", "commands": [COMMAND], **fields})


def _backup(devices=None, enabled=False):
    return {
        "_app": APP_NAME, "_backup_format": BACKUP_FORMAT, "app_version": APP_VERSION,
        "created": "2026-12-18T12:00:00+00:00", "devices": [_device()] if devices is None else devices,
        "settings": {"auto_update_check": enabled},
    }


def _write(path, obj):
    path.write_bytes(json.dumps(obj).encode())


def _saved(devices):
    return {"_app": APP_NAME, "devices": devices}


def _snapshot(directory):
    return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


def _restore(client, action, data):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return client.post(f"/api/restore/{action}", content=body, headers=_csrf_headers(client))


@pytest.fixture
def storage(snmp_app, tmp_path, monkeypatch):
    for name, filename in (
        ("DEVICES_FILE", "devices.json"), ("SETTINGS_FILE", "settings.json"),
        ("SNMP_CREDENTIALS_FILE", "snmp-credentials.json"),
        ("RESTORE_MARKER_FILE", "restore-in-progress"), ("PRE_RESTORE_DIR", "pre-restore"),
    ):
        monkeypatch.setattr(backup, name, str(tmp_path / filename))
    monkeypatch.setattr(main, "SETTINGS_FILE", backup.SETTINGS_FILE)
    monkeypatch.setattr(main, "_restarting", False)
    monkeypatch.setattr(main, "_restoring", False)
    monkeypatch.setattr(main, "_restore_recovery_failed", False, raising=False)
    monkeypatch.setattr(main, "_shutdown_handler", None)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    (tmp_path / "known_hosts").write_bytes(b"test host key")
    (tmp_path / "caddy-root-ca.crt").write_bytes(b"test certificate")
    return tmp_path


@pytest.fixture
def client(storage, snmp_app, monkeypatch):
    start, _ = snmp_app
    with start() as signed_in:
        monkeypatch.setattr(main, "_lifespan_started_at", time.monotonic() - 60)
        yield signed_in


def test_backup_download(storage, client):
    saved = post_device(client, commands=[COMMAND]).json()["devices"]
    _write(storage / "settings.json", {"auto_update_check": False})
    _write(storage / "snmp-credentials.json", {"private": "secret SNMP material"})
    response = client.get("/api/backup")
    assert response.status_code == 200
    data = response.json()
    expected = {**_backup(saved), "created": data["created"]}
    assert data == expected
    assert datetime.fromisoformat(data["created"]).utcoffset() == timezone.utc.utcoffset(None)
    assert response.headers["content-disposition"] == f'attachment; filename="snd-backup-{data["created"][:10]}.json"'
    assert response.headers["cache-control"] == "no-store"
    assert "backup.py" in app_modules()
    print("GET /api/backup", response.status_code, response.json())


def test_backup_round_trip(client):
    assert post_device(client, commands=[COMMAND]).json()["ok"]
    downloaded = client.get("/api/backup")
    response = _restore(client, "check", downloaded.content)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "summary": {
        "devices": 1, "commands": 1, "created": downloaded.json()["created"], "app_version": APP_VERSION,
        "warnings": [],
    }}
    print("POST /api/restore/check", response.status_code, response.json())


@pytest.mark.parametrize("model, fields", [
    (main.DeviceIn, {**DEVICE, field: "\ud800"}) for field in ("name", "host", "username", "id")
] + [
    (main.CommandItem, {**COMMAND, field: "\ud800"}) for field in ("name", "command", "confirm")
])
def test_save_models_refuse_lone_surrogates(model, fields):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        model.model_validate(fields)


def test_save_api_refuses_lone_surrogate(client, storage):
    assert post_device(client).json()["ok"]
    paths = [storage / name for name in ("devices.json", "devices.json.bak")]
    before = [path.read_bytes() for path in paths]
    response = client.post("/api/devices", content=json.dumps({**DEVICE, "name": "\ud800"}).encode(),
                           headers={**_csrf_headers(client), "Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json() == {"ok": False, "error": "The request was not valid."}
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize("reason", [None, "oversize_primary"])
def test_init_frame_includes_recovery_reason(storage, snmp_app, monkeypatch, reason):
    monkeypatch.setenv("SND_PUBLIC_ORIGIN", "https://testserver")
    if reason:
        _write(storage / "devices.json", _saved([_device(i, commands=[]) for i in range(MAX_RESTORE_DEVICES + 1)]))
    start, _ = snmp_app
    with start() as signed_in:
        with signed_in.websocket_connect("wss://testserver/ws", headers={"Origin": "https://testserver"}) as ws:
            message = ws.receive_json()
            assert message["type"] == "init"
            assert message["recovery_reason"] == reason
            assert message["recovery_mode"] is (reason is not None)
            assert message["devices"] == []
            assert message["recovery_retry_available"] is False


def test_restore_apply_works_from_oversize_recovery(storage, snmp_app, monkeypatch):
    _write(storage / "devices.json", _saved([_device(i, commands=[]) for i in range(MAX_RESTORE_DEVICES + 1)]))
    _write(storage / "devices.json.bak", _saved([_device(2)]))
    start, _ = snmp_app
    with start() as signed_in:
        assert runtime_state._recovery_mode is True
        assert runtime_state._recovery_reason == "oversize_primary"
        monkeypatch.setattr(main, "_lifespan_started_at", time.monotonic() - 60)
        assert _restore(signed_in, "apply", _backup()).json() == {"ok": True, "restart": "manual"}
        assert json.loads((storage / "devices.json").read_bytes()) == _saved([_device()])
        assert json.loads((storage / "devices.json.bak").read_bytes()) == _saved([_device()])


def _check_and_apply_download(client, storage, downloaded, reason=None):
    assert downloaded.status_code == 200
    response = _restore(client, "check", downloaded.content)
    assert response.status_code == 200, response.json()
    warnings = response.json()["summary"]["warnings"]
    if reason is None:
        assert warnings == []
        assert "X-Backup-Warning" not in downloaded.headers
    else:
        assert reason in downloaded.headers["X-Backup-Warning"]
        assert any(reason in warning for warning in warnings)
    assert _restore(client, "apply", downloaded.content).json() == {"ok": True, "restart": "manual"}
    assert json.loads((storage / "devices.json").read_bytes()) == _saved(downloaded.json()["devices"])
    assert json.loads((storage / "settings.json").read_bytes()) == downloaded.json()["settings"]


def test_round_trip_within_limits(client, storage, monkeypatch):
    async def keys(*args):
        return KEYS

    monkeypatch.setattr(main.snmp_poller, "create_v3_keys", keys)
    assert post_device(client, commands=[COMMAND], **CUSTOM_SETTINGS, snmp_login=LOGIN).json()["ok"]
    assert post_device(client, name="Other", commands=[COMMAND, COMMAND]).json()["ok"]
    _write(storage / "settings.json", {"auto_update_check": False})
    _check_and_apply_download(client, storage, client.get("/api/backup"))


def test_round_trip_oversized_legacy_config(storage, snmp_app, monkeypatch):
    commands = [{**COMMAND, "command": "x"} for _ in range(140)]
    devices = [_device(1, commands=commands), _device(2, commands=commands)]
    remaining = 1_081_342 - socket_json_size(devices)
    for device in devices:
        for command in device["commands"]:
            length = min(remaining, MAX_COMMAND_LEN - 1)
            command["command"] += "x" * length
            remaining -= length
    assert MAX_CONFIG_BYTES < socket_json_size(devices) == 1_081_342 < MAX_RESTORE_CONFIG_BYTES
    _write(storage / "devices.json", _saved(devices))
    start, _ = snmp_app
    with start() as client:
        monkeypatch.setattr(main, "_lifespan_started_at", time.monotonic() - 60)
        assert client.get("/api/devices").json() == devices
        downloaded = client.get("/api/backup")
        assert len(downloaded.content) < MAX_RESTORE_BODY_BYTES
        assert downloaded.json()["devices"] == devices
        _check_and_apply_download(client, storage, downloaded, "total size over 1 MB")


def test_round_trip_legacy_long_text(client, storage):
    devices = [_device(
        name="n" * (MAX_NAME_LEN + 1), host="h" * (MAX_HOST_LEN + 1),
        username="u" * (MAX_USERNAME_LEN + 1), commands=[{
            **COMMAND, "name": "n" * (MAX_NAME_LEN + 1), "command": "c" * (MAX_COMMAND_LEN + 1),
            "confirm": "q" * (MAX_CONFIRM_LEN + 1),
        }],
    )]
    _write(storage / "devices.json", _saved(devices))
    downloaded = client.get("/api/backup")
    assert downloaded.json()["devices"] == devices
    _check_and_apply_download(client, storage, downloaded, "text longer than the field limits")


@pytest.mark.parametrize("devices, reason", [
    ([_device(i) for i in range(MAX_DEVICES + 1)], f"more than {MAX_DEVICES} devices"),
    ([_device(commands=[COMMAND] * (MAX_COMMANDS_PER_DEVICE + 1))],
     f"a device with more than {MAX_COMMANDS_PER_DEVICE} saved commands"),
])
def test_round_trip_legacy_collection_counts(client, storage, devices, reason):
    _write(storage / "devices.json", _saved(devices))
    downloaded = client.get("/api/backup")
    assert downloaded.json()["devices"] == devices
    _check_and_apply_download(client, storage, downloaded, reason)


def test_download_too_large_to_restore_warns(client, storage):
    commands = [{**COMMAND, "command": "x" * MAX_COMMAND_LEN}] * MAX_COMMANDS_PER_DEVICE
    devices = [_device(i, commands=commands) for i in range(3)]
    _write(storage / "devices.json", _saved(devices))
    downloaded = client.get("/api/backup")
    assert downloaded.status_code == 200
    assert len(downloaded.content) > MAX_RESTORE_BODY_BYTES
    assert downloaded.json()["devices"] == devices
    assert "cannot restore" in downloaded.headers["X-Backup-Warning"]
    assert _restore(client, "check", downloaded.content).status_code == 413


def _accented_devices(command_count):
    return [_device(index, commands=[{**COMMAND, "command": "é" * 4000} for _ in range(count)],
                    node_exporter=False)
            for index, count in enumerate((command_count // 2, command_count - command_count // 2))]


def _whitespace_command_names():
    device = _device(commands=[])
    device["commands"] = [{**COMMAND, "name": " ", "command": "a" * 24}] * 15_000
    once = persistence._norm(device)
    assert socket_json_size([once]) < MAX_RESTORE_CONFIG_BYTES
    assert socket_json_size([persistence._norm(once)]) > MAX_RESTORE_CONFIG_BYTES
    return [device]


@pytest.mark.parametrize("case", ["tiny_commands", "accented_commands", "whitespace_names"])
def test_restore_refuses_oversized_normalized_devices(client, storage, case):
    assert post_device(client, commands=[COMMAND]).json()["ok"]
    _write(storage / "settings.json", {"auto_update_check": True})
    if case == "tiny_commands":
        device = _device(commands=[])
        device["commands"] = [{"command": "a"}] * 123_000
        devices = [device]
    elif case == "accented_commands":
        devices = _accented_devices(200)
    else:
        devices = _whitespace_command_names()
    body = json.dumps(_backup(devices), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(body) < MAX_RESTORE_BODY_BYTES
    assert socket_json_size([persistence._norm(persistence._norm(device)) for device in devices]) > MAX_RESTORE_CONFIG_BYTES
    before = _snapshot(storage)
    for action in ("check", "apply"):
        response = _restore(client, action, body)
        assert response.status_code == 400
        assert response.json() == {"ok": False, "error": (
            "This backup is too large to restore: its devices and saved commands are over 1.25 MB. "
            "Remove saved commands or devices from the file and try again.")}
        assert _snapshot(storage) == before


def test_restore_device_ceiling(client, storage):
    assert post_device(client, commands=[COMMAND]).json()["ok"]
    _write(storage / "settings.json", {"auto_update_check": True})
    devices = [_device(index, commands=[]) for index in range(MAX_RESTORE_DEVICES + 1)]
    assert socket_json_size(devices) < MAX_RESTORE_CONFIG_BYTES
    before = _snapshot(storage)
    for action in ("check", "apply"):
        response = _restore(client, action, _backup(devices))
        assert response.status_code == 400
        assert response.json() == {"ok": False, "error": (
            "This backup is too large to restore: it has more than 1,000 devices. "
            "Remove saved commands or devices from the file and try again.")}
        assert _snapshot(storage) == before
    devices.pop()
    response = _restore(client, "check", _backup(devices))
    assert response.status_code == 200
    assert "more than 250 devices" in response.json()["summary"]["warnings"][0]
    assert _restore(client, "apply", _backup(devices)).json() == {"ok": True, "restart": "manual"}
    assert json.loads((storage / "devices.json").read_bytes()) == _saved(devices)


def test_restore_accepts_accented_config_between_limits(client, storage):
    devices = _accented_devices(135)
    assert MAX_CONFIG_BYTES < socket_json_size(devices) < MAX_RESTORE_CONFIG_BYTES
    body = json.dumps(_backup(devices), ensure_ascii=False).encode("utf-8")
    response = _restore(client, "check", body)
    assert response.status_code == 200
    assert "total size over 1 MB" in response.json()["summary"]["warnings"][0]
    assert _restore(client, "apply", body).json() == {"ok": True, "restart": "manual"}
    assert json.loads((storage / "devices.json").read_bytes()) == _saved(devices)


@pytest.mark.parametrize("case, wording", [
    ("size", "cannot be restored"), ("count", "cannot be restored"), ("allowed", "can be restored"),
    ("whitespace_names", "cannot be restored"),
])
def test_download_warning_for_restore_ceiling(case, wording):
    if case == "count":
        devices = [_device(index, commands=[]) for index in range(MAX_RESTORE_DEVICES + 1)]
    elif case == "whitespace_names":
        devices = _whitespace_command_names()
    else:
        devices = _accented_devices(200 if case == "size" else 135)
    data = _backup(devices)
    body_size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert body_size < MAX_RESTORE_BODY_BYTES
    assert wording in backup.download_warning(data, body_size)


def test_backup_download_with_broken_text(client, storage):
    devices = [_device(name="bad \udc80 name")]
    for name in ("devices.json", "devices.json.bak"):
        _write(storage / name, _saved(devices))
    response = client.get("/api/backup")
    assert response.status_code == 200
    assert response.content.isascii()
    assert b"\\udc80" in response.content
    assert response.json()["devices"] == devices
    assert "cannot be restored because your saved devices.json holds broken text" in (
        response.headers["x-backup-warning"])
    assert _restore(client, "check", response.content).json() == {
        "ok": False, "error": "Invalid Unicode text in backup."}


def test_download_body_matches_json_response():
    data = _backup(_accented_devices(2))
    assert backup.download_body(data) == (main.JSONResponse(data).body, False)


@pytest.mark.parametrize("fields", [
    {"name": 42}, {"metrics_port": 0}, {"extra": True},
    {"commands": [{**COMMAND, "extra": True}]}, {"node_exporter": "true"},
    {"snmp_login": LOGIN}, {"snmp": {"enabled": "true"}}, {"snmp": {"port": 0}},
    {"commands": [COMMAND] * MAX_COMMANDS_PER_DEVICE + [{**COMMAND, "extra": True}]},
])
def test_length_relaxation_keeps_other_checks(client, storage, fields):
    device = _device(name="n" * (MAX_NAME_LEN + 1), host="h" * (MAX_HOST_LEN + 1))
    device.update(fields)
    before = _snapshot(storage)
    for action in ("check", "apply"):
        response = _restore(client, action, _backup([device]))
        assert response.status_code == 400
        assert response.json()["ok"] is False
        assert _snapshot(storage) == before


def test_check_changes_nothing(client, storage):
    before = _snapshot(storage)
    assert _restore(client, "check", _backup()).status_code == 200
    assert _snapshot(storage) == before


def _bad_input(case):
    data = _backup()
    device = data["devices"][0]
    if case == "utf8":
        return b"\xff"
    if case == "duplicate_key":
        return json.dumps(data).replace('"_app":', '"_app": "duplicate", "_app":', 1).encode()
    if case == "depth":
        return b"[" * 40 + b"0" + b"]" * 40
    if case == "app":
        data["_app"] = "Other app"
    elif case == "format":
        data["_backup_format"] = True
    elif case == "newer":
        data["app_version"] = "999.0.0"
    elif case == "malformed":
        data["app_version"] = "1.bad.0"
    elif case == "top_field":
        data["unexpected"] = True
    elif case == "setting":
        data["settings"]["auto_update_check"] = "false"
    elif case == "id":
        device["id"] = "dev_ABCDEF123456"
    elif case == "duplicate_id":
        data["devices"].append(copy.deepcopy(device))
    elif case == "device_field":
        device["unexpected"] = True
    elif case == "snmp_login":
        device["snmp_login"] = LOGIN
    elif case == "command_field":
        device["commands"][0]["extra"] = True
    elif case == "settings_field":
        data["settings"]["extra"] = False
    elif case == "created":
        data["created"] = "yesterday"
    elif case == "unicode":
        data["created"] = "2026-12-18\ud80012:00:00+00:00"
    return data


@pytest.mark.parametrize("case, reason", [
    ("utf8", "UTF-8"), ("duplicate_key", "Duplicate JSON key"), ("depth", "nesting"),
    ("app", "_app"), ("format", "_backup_format"), ("newer", "newer"),
    ("malformed", "app_version"), ("top_field", "top-level field"),
    ("setting", "auto_update_check"), ("id", "device ID"), ("duplicate_id", "duplicated"),
    ("device_field", "Unknown field"), ("snmp_login", "snmp_login"),
    ("command_field", "Unknown field"), ("settings_field", "auto_update_check"), ("created", "created"),
    ("unicode", "Unicode"),
])
def test_rejects_each_bad_input(client, storage, case, reason):
    before = _snapshot(storage)
    data = _bad_input(case)
    for action in ("check", "apply"):
        response = _restore(client, action, data)
        assert response.status_code == 400
        assert response.json()["ok"] is False
        assert reason in response.json()["error"]
        assert _snapshot(storage) == before


def test_body_limits(client):
    body = json.dumps(_backup()).encode()
    mid = body.ljust(MAX_REQUEST_BODY_BYTES + 1, b" ")
    assert len(mid) < MAX_RESTORE_BODY_BYTES
    assert _restore(client, "check", mid).status_code == 200
    assert _restore(client, "check", body.ljust(MAX_RESTORE_BODY_BYTES + 1, b" ")).status_code == 413
    assert _restore(client, "apply", body.ljust(MAX_RESTORE_BODY_BYTES + 1, b" ")).status_code == 413
    assert client.post("/api/devices", content=mid, headers=_csrf_headers(client)).status_code == 413


def test_apply_replaces_data(client, storage):
    assert post_device(client).json()["ok"]
    before = _snapshot(storage)
    data = _backup([_device(4), _device(5)])
    response = _restore(client, "apply", data)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "restart": "manual"}
    assert json.loads((storage / "devices.json").read_bytes()) == _saved(data["devices"])
    assert (storage / "devices.json.bak").read_bytes() == (storage / "devices.json").read_bytes()
    assert json.loads((storage / "settings.json").read_bytes()) == data["settings"]
    for name in ("auth.json", "known_hosts", "sessions.json", "caddy-root-ca.crt"):
        assert (storage / name).read_bytes() == before[Path(name)]
    for name in ("devices.json", "devices.json.bak"):
        assert (storage / "pre-restore" / name).read_bytes() == before[Path(name)]
    assert not (storage / "restore-in-progress").exists()
    print("POST /api/restore/apply", response.status_code, response.json())


def test_apply_filters_snmp(client, storage, monkeypatch):
    async def keys(*args):
        return KEYS

    monkeypatch.setattr(main.snmp_poller, "create_v3_keys", keys)
    devices = [post_device(client, **CUSTOM_SETTINGS, snmp_login=LOGIN).json()["devices"][-1]
               for _ in range(5)]
    original = json.loads((storage / "snmp-credentials.json").read_bytes())["devices"]
    matching, removed, changed_host, changed_port, disabled = devices
    changed_host = {**changed_host, "host": "192.0.2.2"}
    changed_port = {**changed_port, "snmp": {"enabled": True, "port": 161}}
    disabled = {**disabled, "snmp": {**disabled["snmp"], "enabled": False}}
    assert _restore(client, "apply", _backup([matching, changed_host, changed_port, disabled])).status_code == 200
    actual = json.loads((storage / "snmp-credentials.json").read_bytes())["devices"]
    assert actual == {matching["id"]: original[matching["id"]]}
    assert removed["id"] not in actual
    assert disabled["id"] not in actual
    assert not (storage / "pre-restore" / "snmp-credentials.json").exists()


@pytest.fixture
def original_files(client, storage, monkeypatch):
    async def keys(*args):
        return KEYS

    monkeypatch.setattr(main.snmp_poller, "create_v3_keys", keys)
    assert post_device(client, **CUSTOM_SETTINGS, snmp_login=LOGIN).json()["ok"]
    _write(storage / "settings.json", {"auto_update_check": True})
    return {path: path.read_bytes() for path in backup._paths().values()}


def _leftover_snmp_copy(storage, contents=b"stale copy"):
    previous = storage / "pre-restore"
    previous.mkdir(exist_ok=True)
    copy_path = previous / "snmp-credentials.json"
    copy_path.write_bytes(contents)
    return copy_path


def test_apply_never_copies_snmp(client, storage, monkeypatch, original_files):
    marker = storage / "restore-in-progress"
    copy_path = storage / "pre-restore" / "snmp-credentials.json"
    actual_write = persistence._write_private_payload
    observed = []

    def observe_write(path, contents, *args, **kwargs):
        if path == backup.DEVICES_FILE:
            observed.append((copy_path.exists(), json.loads(marker.read_bytes())))
        return actual_write(path, contents, *args, **kwargs)

    monkeypatch.setattr(persistence, "_write_private_payload", observe_write)
    assert _restore(client, "apply", _backup()).status_code == 200
    (copy_exists, record), = observed
    assert not copy_exists
    assert record["stage"] == "ready"
    assert base64.b64decode(record["snmp_copy"]) == original_files[storage / "snmp-credentials.json"]
    assert not marker.exists()
    assert not copy_path.exists()


def test_apply_removes_leftover_snmp_copy(client, storage, original_files):
    copy_path = _leftover_snmp_copy(storage)
    assert _restore(client, "apply", _backup()).status_code == 200
    assert not copy_path.exists()


@pytest.mark.parametrize("filename", [
    "devices.json", "devices.json.bak", "settings.json", "snmp-credentials.json",
])
def test_apply_rollback_at_each_live_write(client, storage, monkeypatch, original_files, filename):
    actual_write = persistence._write_private_payload
    failed = False

    def fail_once(path, contents, *args, **kwargs):
        nonlocal failed
        actual_write(path, contents, *args, **kwargs)
        if path == str(storage / filename) and not failed:
            failed = True
            raise OSError("test write failure after replacement")

    monkeypatch.setattr(persistence, "_write_private_payload", fail_once)
    assert _restore(client, "apply", _backup()).status_code == 500
    assert failed
    assert {path: path.read_bytes() for path in original_files} == original_files
    assert not (storage / "restore-in-progress").exists()
    assert not (storage / "pre-restore" / "snmp-credentials.json").exists()


def test_apply_failure_while_copying(client, storage, monkeypatch, original_files):
    copy_path = _leftover_snmp_copy(storage)
    actual_open = persistence._open_private_file
    observed = []

    def fail_copy(path, *args, **kwargs):
        if path == str(storage / "pre-restore" / "devices.json.bak"):
            observed.append(copy_path.exists())
            raise OSError("test copy failure")
        return actual_open(path, *args, **kwargs)

    monkeypatch.setattr(persistence, "_open_private_file", fail_copy)
    assert _restore(client, "apply", _backup()).status_code == 500
    assert observed == [False]
    assert {path: path.read_bytes() for path in original_files} == original_files
    assert not (storage / "restore-in-progress").exists()
    assert not copy_path.exists()


def test_apply_rollback_failure_keeps_recoverable_marker(client, storage, monkeypatch, original_files):
    marker = storage / "restore-in-progress"
    copy_path = storage / "pre-restore" / "snmp-credentials.json"
    with monkeypatch.context() as patch:
        _fail_restore_writes(patch)
        assert _restore(client, "apply", _backup()).status_code == 500
    record = json.loads(marker.read_bytes())
    assert record["stage"] == "ready"
    assert base64.b64decode(record["snmp_copy"]) == original_files[storage / "snmp-credentials.json"]
    assert not copy_path.exists()
    assert backup.recover_interrupted() is True
    assert {path: path.read_bytes() for path in original_files} == original_files
    assert not marker.exists()
    assert not copy_path.exists()


@pytest.mark.parametrize("fail", [False, True])
def test_apply_without_original_snmp_file(client, storage, monkeypatch, fail):
    assert post_device(client).json()["ok"]
    snmp = storage / "snmp-credentials.json"
    assert not snmp.exists()
    actual_write = persistence._write_private_payload
    markers = []

    def observe_write(path, contents, *args, **kwargs):
        if path == backup.RESTORE_MARKER_FILE:
            markers.append(json.loads(contents))
        actual_write(path, contents, *args, **kwargs)
        if fail and path == backup.SNMP_CREDENTIALS_FILE:
            raise OSError("test write failure after replacement")

    monkeypatch.setattr(persistence, "_write_private_payload", observe_write)
    assert _restore(client, "apply", _backup()).status_code == (500 if fail else 200)
    assert [record["stage"] for record in markers] == ["copying", "ready"]
    assert all("snmp-credentials.json" in record["missing"] and "snmp_copy" not in record
               for record in markers)
    assert snmp.exists() is not fail
    assert not (storage / "restore-in-progress").exists()
    assert not (storage / "pre-restore" / "snmp-credentials.json").exists()


@pytest.mark.parametrize("refusal, reason", [
    ("restarting", "already restarting"), ("recent", "just started"),
    ("restoring", "restore is in progress"), ("snmp", "SNMP login file"),
])
def test_apply_refusals(client, storage, monkeypatch, refusal, reason):
    if refusal == "restarting":
        monkeypatch.setattr(main, "_restarting", True)
    elif refusal == "recent":
        monkeypatch.setattr(main, "_lifespan_started_at", time.monotonic())
    elif refusal == "restoring":
        monkeypatch.setattr(main, "_restoring", True)
    else:
        main._snmp_store.available = False
    before = _snapshot(storage)
    response = _restore(client, "apply", _backup())
    assert response.status_code == 409
    assert reason in response.json()["error"]
    assert _snapshot(storage) == before


def test_apply_in_recovery_mode(client, storage):
    runtime_state._recovery_mode = True
    (storage / "devices.json").write_bytes(b"\xff\x00invalid")
    assert _restore(client, "apply", _backup()).status_code == 200
    assert json.loads((storage / "devices.json").read_bytes()) == _saved(_backup()["devices"])
    assert (storage / "pre-restore" / "devices.json").read_bytes() == b"\xff\x00invalid"


def test_apply_waits_for_inflight_snmp_save(client, storage, monkeypatch):
    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def keys(*args):
            assert main._snmp_store.lock.locked()
            entered.set()
            await release.wait()
            return KEYS

        monkeypatch.setattr(main.snmp_poller, "create_v3_keys", keys)
        save = asyncio.create_task(asyncio.to_thread(post_device, client, **CUSTOM_SETTINGS, snmp_login=LOGIN))
        await asyncio.wait_for(entered.wait(), 5)
        apply = asyncio.create_task(asyncio.to_thread(_restore, client, "apply", _backup()))
        try:
            async with asyncio.timeout(5):
                while not main._restoring:
                    await asyncio.sleep(0.01)
            assert not apply.done()
            assert not (storage / "restore-in-progress").exists()
            late = await asyncio.to_thread(post_device, client, name="Late write")
            assert late.status_code == 503
            repeat = await asyncio.to_thread(_restore, client, "apply", _backup())
            assert repeat.status_code == 409
        finally:
            release.set()
        saved = await save
        assert saved.json()["ok"]
        assert (await apply).status_code == 200
        copied = json.loads((storage / "pre-restore" / "devices.json").read_bytes())
        assert copied == _saved(saved.json()["devices"])
        assert json.loads((storage / "devices.json").read_bytes()) == _saved(_backup()["devices"])

    client.portal.call(exercise)


@asynccontextmanager
async def _held_restore_copy(monkeypatch):
    """Pause the restore's file work, as a copy of huge saved files would."""
    entered = threading.Event()
    release = threading.Event()
    actual_copy = backup._copy_originals

    def slow_copy(originals):
        entered.set()
        # Bounded, so file work on the event loop fails the test, not hangs it.
        release.wait(5)
        actual_copy(originals)

    monkeypatch.setattr(backup, "_copy_originals", slow_copy)
    try:
        yield entered, release
    finally:
        release.set()


def test_dashboard_answers_while_restore_copies_files(client, storage, monkeypatch):
    assert post_device(client).json()["ok"]
    before = (storage / "devices.json").read_bytes()
    monkeypatch.setattr(main, "_shutdown_handler", lambda: None)

    async def exercise():
        async with _held_restore_copy(monkeypatch) as (entered, release):
            apply = asyncio.create_task(asyncio.to_thread(_restore, client, "apply", _backup()))
            assert await asyncio.to_thread(entered.wait, 5)
            assert (await asyncio.to_thread(client.get, "/api/devices")).status_code == 200
            late_save = await asyncio.to_thread(post_device, client, name="Late write")
            assert late_save.status_code == 503
            assert (await asyncio.to_thread(client.get, "/api/backup")).status_code == 503
            assert (await asyncio.to_thread(_restore, client, "apply", _backup())).status_code == 409
            restart = await asyncio.to_thread(client.post, "/api/restart", headers=_csrf_headers(client))
            assert restart.status_code == 409
            assert not release.is_set() and not apply.done()
            assert (storage / "devices.json").read_bytes() == before
            release.set()
            assert (await apply).status_code == 200
        assert json.loads((storage / "devices.json").read_bytes()) == _saved(_backup()["devices"])
        assert main._restarting and not main._restoring

    client.portal.call(exercise)


def test_cancelled_restore_request_keeps_saves_blocked(client, storage, monkeypatch):
    class RestoreRequest:
        async def body(self):
            return json.dumps(_backup()).encode()

    async def exercise():
        async with _held_restore_copy(monkeypatch) as (entered, release):
            request = asyncio.create_task(main.apply_restore(RestoreRequest()))
            assert await asyncio.to_thread(entered.wait, 5)
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            assert request.cancelled()
            assert main._restoring
            assert (await asyncio.to_thread(post_device, client)).status_code == 503
            release.set()
            async with asyncio.timeout(5):
                while main._restoring:
                    await asyncio.sleep(0.01)
        assert json.loads((storage / "devices.json").read_bytes()) == _saved(_backup()["devices"])
        assert main._restarting

    client.portal.call(exercise)


def test_backup_waits_for_inflight_save(client, monkeypatch):
    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def keys(*args):
            entered.set()
            await release.wait()
            return KEYS

        monkeypatch.setattr(main.snmp_poller, "create_v3_keys", keys)
        save = asyncio.create_task(asyncio.to_thread(post_device, client, **CUSTOM_SETTINGS, snmp_login=LOGIN))
        await asyncio.wait_for(entered.wait(), 5)
        draining = asyncio.Event()
        original_drain = main._drain_writes

        async def observe_drain():
            draining.set()
            await original_drain()

        monkeypatch.setattr(main, "_drain_writes", observe_drain)
        download = asyncio.create_task(asyncio.to_thread(client.get, "/api/backup"))
        try:
            await asyncio.wait_for(draining.wait(), 5)
            assert not download.done()
        finally:
            release.set()
        saved = await save
        assert saved.json()["ok"]
        response = await download
        assert response.status_code == 200
        assert response.json()["devices"] == saved.json()["devices"]

    client.portal.call(exercise)


@asynccontextmanager
async def _held_device_upload(client, authenticated):
    body = json.dumps(DEVICE).encode()
    headers = [(b"host", b"testserver"), (b"content-type", b"application/json")]
    if authenticated:
        request = client.build_request("POST", "/api/devices", headers=_csrf_headers(client))
        headers.extend((key.lower(), value) for key, value in request.headers.raw
                       if key.lower() in {b"cookie", b"x-csrf-token"})
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/api/devices", "root_path": "", "query_string": b"",
        "headers": headers, "client": ("127.0.0.1", 12345), "server": ("testserver", 443),
    }
    held = asyncio.Event()
    release = asyncio.Event()
    reads = 0
    messages = []

    async def receive():
        nonlocal reads
        reads += 1
        if reads == 1:
            return {"type": "http.request", "body": body[:1], "more_body": True}
        if reads == 2:
            held.set()
            await release.wait()
            return {"type": "http.request", "body": body[1:], "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        messages.append(message)

    async def run():
        await main.app(scope, receive, send)
        return messages[0]

    task = asyncio.create_task(run())
    try:
        yield task, held, release
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_unauthenticated_held_body_does_not_block_backup(client):
    async def exercise():
        async with _held_device_upload(client, False) as (upload, held, _release):
            assert (await asyncio.wait_for(upload, 5))["status"] == 401
            assert not held.is_set()
            assert main._active_writes == 0
            response = await asyncio.wait_for(asyncio.to_thread(client.get, "/api/backup"), 5)
            assert response.status_code == 200

    client.portal.call(exercise)


def test_unauthenticated_held_body_does_not_block_restore(client):
    async def exercise():
        async with _held_device_upload(client, False) as (upload, held, _release):
            assert (await asyncio.wait_for(upload, 5))["status"] == 401
            assert not held.is_set()
            assert main._active_writes == 0
            response = await asyncio.wait_for(asyncio.to_thread(_restore, client, "apply", _backup()), 5)
            assert response.status_code == 200

    client.portal.call(exercise)


def test_authenticated_write_not_counted_until_body_arrives(client, storage):
    async def exercise():
        async with _held_device_upload(client, True) as (upload, held, release):
            await asyncio.wait_for(held.wait(), 5)
            assert main._active_writes == 0
            response = await asyncio.wait_for(asyncio.to_thread(client.get, "/api/backup"), 5)
            assert response.status_code == 200
            assert response.json()["devices"] == []
            release.set()
            assert (await asyncio.wait_for(upload, 5))["status"] == 200
            assert main._active_writes == 0
            assert json.loads((storage / "devices.json").read_bytes())["devices"][0]["name"] == DEVICE["name"]

    client.portal.call(exercise)


def test_session_revoked_during_upload_is_refused(client, storage):
    assert post_device(client).status_code == 200
    before = (storage / "devices.json").read_bytes()

    async def exercise():
        async with _held_device_upload(client, True) as (upload, held, release):
            await asyncio.wait_for(held.wait(), 5)
            assert main._active_writes == 0
            await asyncio.to_thread(main._session_store.revoke, client.cookies.get(main.SESSION_COOKIE_NAME))
            release.set()
            response = await asyncio.wait_for(upload, 5)
            assert response["status"] == 401
            assert b"content-security-policy" in dict(response["headers"])
            assert main._active_writes == 0
            assert (storage / "devices.json").read_bytes() == before

    client.portal.call(exercise)


def test_ssh_connect_does_not_block_restore(client, monkeypatch):
    device, = post_device(client).json()["devices"]

    async def exercise():
        from threading import Event

        entered = Event()
        release = Event()

        def connect(*args):
            entered.set()
            assert release.wait(10)
            return {"ok": True}

        monkeypatch.setattr(main.ssh_mgr, "connect", connect)
        connecting = asyncio.create_task(asyncio.to_thread(
            client.post, "/api/ssh/connect", json={"device_id": device["id"], "password": "test"},
            headers=_csrf_headers(client),
        ))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert main._active_writes == 0
            response = await asyncio.wait_for(asyncio.to_thread(_restore, client, "apply", _backup()), 5)
            assert response.status_code == 200
            assert not connecting.done()
        finally:
            release.set()
            assert (await connecting).status_code == 200

    client.portal.call(exercise)


def test_refusal_still_covers_uncounted_routes(client, monkeypatch):
    monkeypatch.setattr(main, "_restoring", True)
    for path, body in (("/api/ssh/connect", {"device_id": "test", "password": "test"}),
                       ("/api/debug", {"enabled": False})):
        response = client.post(path, json=body, headers=_csrf_headers(client))
        assert response.status_code == 503
        assert response.json() == {"ok": False, "error": "A restore is in progress."}
        assert "content-security-policy" in response.headers


@asynccontextmanager
async def _held_save(client, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def keys(*args):
        entered.set()
        await release.wait()
        return KEYS

    monkeypatch.setattr(main.snmp_poller, "create_v3_keys", keys)
    save = asyncio.create_task(asyncio.to_thread(post_device, client, **CUSTOM_SETTINGS, snmp_login=LOGIN))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        yield save, release
    finally:
        release.set()
        assert (await save).json()["ok"]


def test_backup_times_out_on_stuck_save(client, storage, monkeypatch, capsys):
    assert post_device(client).status_code == 200
    before = _snapshot(storage)
    monkeypatch.setattr(main, "WRITE_DRAIN_TIMEOUT_SECONDS", 0.2, raising=False)
    reads = []
    original_download = backup.download

    def download():
        reads.append(True)
        return original_download()

    monkeypatch.setattr(backup, "download", download)

    async def exercise():
        async with _held_save(client, monkeypatch):
            response = await asyncio.wait_for(asyncio.to_thread(client.get, "/api/backup"), 5)
            assert response.status_code == 503
            assert response.json() == {"ok": False, "error": "Other changes are still saving. Try again in a moment."}
            assert capsys.readouterr().out.splitlines().count("BACKUP WAIT TIMED OUT") == 1
            assert not reads
            assert _snapshot(storage) == before
            assert main._active_writes == 1

    client.portal.call(exercise)


def test_restore_times_out_then_succeeds_after_late_save(client, storage, monkeypatch, capsys):
    assert post_device(client).status_code == 200
    before = _snapshot(storage)
    data = client.get("/api/backup").json()
    monkeypatch.setattr(main, "WRITE_DRAIN_TIMEOUT_SECONDS", 0.2, raising=False)

    async def exercise():
        async with _held_save(client, monkeypatch) as (save, release):
            response = await asyncio.wait_for(asyncio.to_thread(_restore, client, "apply", data), 5)
            assert response.status_code == 503
            assert response.json() == {"ok": False, "error": "Other changes are still saving. Try again in a moment."}
            assert capsys.readouterr().out.splitlines().count("RESTORE WAIT TIMED OUT") == 1
            assert _snapshot(storage) == before
            assert not main._restoring
            assert main._active_writes == 1
            accepted = await asyncio.to_thread(client.post, "/api/settings/auto-update-check",
                                               json={"enabled": False}, headers=_csrf_headers(client))
            assert accepted.status_code == 200
            assert main._active_writes == 1
            release.set()
            assert (await save).status_code == 200
            assert len(json.loads((storage / "devices.json").read_bytes())["devices"]) == 2
            assert main._active_writes == 0
            assert (await asyncio.to_thread(_restore, client, "apply", data)).status_code == 200
            assert json.loads((storage / "devices.json").read_bytes()) == _saved(data["devices"])

    client.portal.call(exercise)


@pytest.mark.parametrize("missing", [False, True])
def test_apply_rollback(client, storage, monkeypatch, capsys, missing):
    assert post_device(client, commands=[COMMAND]).json()["ok"]
    _write(storage / "settings.json", {"auto_update_check": True})
    _write(storage / "snmp-credentials.json", {"_app": APP_NAME, "devices": {}})
    if missing:
        (storage / "devices.json.bak").unlink()
        (storage / "settings.json").unlink()
    before = _snapshot(storage)
    actual_write = persistence._write_private_payload
    failed = False

    def fail_once(path, contents, *args, **kwargs):
        nonlocal failed
        if path == backup.SNMP_CREDENTIALS_FILE and not failed:
            failed = True
            raise OSError("test write failure")
        return actual_write(path, contents, *args, **kwargs)

    messages = []
    monkeypatch.setattr(persistence, "_write_private_payload", fail_once)
    monkeypatch.setattr(main.debug_log, "_debug_write", messages.append)
    response = _restore(client, "apply", _backup())
    assert response.status_code == 500
    assert "Restore failed" in response.json()["error"]
    assert {key: value for key, value in _snapshot(storage).items() if len(key.parts) == 1} == before
    assert not main._restoring and not main._restarting
    assert any("RESTORE FAILED" in line for line in messages)
    assert "RESTORE ROLLED BACK" in capsys.readouterr().out


def _fail_restore_writes(monkeypatch, rollback_fails=True):
    actual_write = persistence._write_private_payload
    failed = False

    def fail_writes(path, contents, *args, **kwargs):
        nonlocal failed
        if path == backup.SNMP_CREDENTIALS_FILE and not failed:
            failed = True
            raise OSError("test write failure")
        if rollback_fails and path == backup.DEVICES_FILE and isinstance(contents, bytes):
            raise OSError("test write failure")
        return actual_write(path, contents, *args, **kwargs)

    monkeypatch.setattr(persistence, "_write_private_payload", fail_writes)


def test_failed_rollback_keeps_marker_and_blocks_backup_and_writes(client, storage, monkeypatch):
    assert post_device(client).json()["ok"]
    _write(storage / "settings.json", {"auto_update_check": True})
    before = _snapshot(storage)
    _fail_restore_writes(monkeypatch)
    assert _restore(client, "apply", _backup()).status_code == 500
    assert (storage / "restore-in-progress").exists()
    assert (storage / "devices.json.bak").read_bytes() == before[Path("devices.json.bak")]
    assert (storage / "settings.json").read_bytes() == before[Path("settings.json")]
    for response in (
        post_device(client),
        client.get("/api/backup"),
        client.post("/api/ssh/connect", json={"device_id": "test", "password": "test"}, headers=_csrf_headers(client)),
    ):
        assert response.status_code == 503
        assert response.json() == {"ok": False, "error": RECOVERY_FAILED_MESSAGE}
    response = _restore(client, "apply", _backup())
    assert response.status_code == 409
    assert response.json() == {"ok": False, "error": RECOVERY_FAILED_MESSAGE}


def _fail_marker_removal(monkeypatch, marker):
    """Fail the disk confirmation of the marker's delete, then its write-back."""
    actual_fsync = persistence._fsync_data_directory
    actual_write = persistence._write_private_payload
    state = {"marker_seen": False, "fsync_failed": False}

    def fail_fsync(*args, **kwargs):
        if marker.exists():
            state["marker_seen"] = True
        elif state["marker_seen"] and not state["fsync_failed"]:
            state["fsync_failed"] = True
            raise OSError("test fsync failure")
        return actual_fsync(*args, **kwargs)

    def fail_write_back(path, contents, *args, **kwargs):
        if path == str(marker) and state["fsync_failed"]:
            raise OSError("test write-back failure")
        return actual_write(path, contents, *args, **kwargs)

    monkeypatch.setattr(persistence, "_fsync_data_directory", fail_fsync)
    monkeypatch.setattr(persistence, "_write_private_payload", fail_write_back)
    return state


@pytest.mark.parametrize("during_rollback", [False, True])
def test_unconfirmed_marker_removal_blocks_writes(client, storage, monkeypatch, original_files, during_rollback):
    marker = storage / "restore-in-progress"
    with monkeypatch.context() as patch:
        if during_rollback:
            _fail_restore_writes(patch, rollback_fails=False)
        state = _fail_marker_removal(patch, marker)
        response = _restore(client, "apply", _backup())
    assert state["fsync_failed"]
    assert response.status_code == 500
    assert response.json() == {"ok": False, "error": RECOVERY_FAILED_MESSAGE}
    assert not marker.exists()
    if during_rollback:
        assert {path: path.read_bytes() for path in original_files} == original_files
    else:
        # With no marker on disk a rollback could leave mixed files, so the
        # fully restored files stay in place.
        restored = _saved([_device()])
        assert json.loads((storage / "devices.json").read_bytes()) == restored
        assert json.loads((storage / "devices.json.bak").read_bytes()) == restored
        assert json.loads((storage / "settings.json").read_bytes()) == {"auto_update_check": False}
    after = {path: path.read_bytes() for path in original_files}
    response = post_device(client)
    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": RECOVERY_FAILED_MESSAGE}
    assert _restore(client, "apply", _backup()).status_code == 409
    # A restart finds no marker, so startup recovery passes and saves resume.
    assert backup.recover_interrupted() is True
    assert {path: path.read_bytes() for path in original_files} == after


def test_unconfirmed_marker_removal_then_failed_rollback_recovers(client, storage, monkeypatch, original_files):
    """Marker removal unconfirmed, its write-back fails, then a rollback write fails."""
    marker = storage / "restore-in-progress"
    actual_fsync = persistence._fsync_data_directory
    actual_write = persistence._write_private_payload
    state = {"marker_seen": False, "fsync_failed": False, "write_back_failed": False}

    def fail_fsync(*args, **kwargs):
        if marker.exists():
            state["marker_seen"] = True
        elif state["marker_seen"] and not state["fsync_failed"]:
            state["fsync_failed"] = True
            raise OSError("test fsync failure")
        return actual_fsync(*args, **kwargs)

    def fail_writes(path, contents, *args, **kwargs):
        if path == str(marker) and state["fsync_failed"] and not state["write_back_failed"]:
            state["write_back_failed"] = True
            raise OSError("test write-back failure")
        if path == backup.DEVICES_FILE and isinstance(contents, bytes):
            raise OSError("test rollback write failure")
        return actual_write(path, contents, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(persistence, "_fsync_data_directory", fail_fsync)
        patch.setattr(persistence, "_write_private_payload", fail_writes)
        response = _restore(client, "apply", _backup())
    assert state["write_back_failed"]
    assert response.status_code == 500
    assert response.json() == {"ok": False, "error": RECOVERY_FAILED_MESSAGE}
    # The rollback stopped part way, so the marker must be back on disk.
    assert json.loads(marker.read_bytes())["stage"] == "ready"
    assert {path: path.read_bytes() for path in original_files} != original_files
    assert post_device(client).status_code == 503
    assert backup.recover_interrupted() is True
    assert {path: path.read_bytes() for path in original_files} == original_files
    assert not marker.exists()


@pytest.mark.parametrize("failed_flushes", [2, 3])
def test_visible_unconfirmed_marker_is_rewritten_before_rollback(
    client, storage, monkeypatch, original_files, failed_flushes,
):
    """The marker's removal flush fails, then so does the flush after its write-back is renamed into place."""
    marker = storage / "restore-in-progress"
    actual_fsync = persistence._fsync_data_directory
    actual_write = persistence._write_private_payload
    state = {"marker_seen": False, "removed": False, "failures": 0}
    events = []

    def fail_fsync(*args, **kwargs):
        if marker.exists():
            state["marker_seen"] = True
        elif state["marker_seen"]:
            state["removed"] = True
        if state["removed"] and state["failures"] < failed_flushes:
            state["failures"] += 1
            events.append(("flush failed", marker.exists()))
            raise OSError("test fsync failure")
        return actual_fsync(*args, **kwargs)

    def record_writes(path, contents, *args, **kwargs):
        result = actual_write(path, contents, *args, **kwargs)
        if state["removed"]:
            events.append(("written", Path(path).name))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(persistence, "_fsync_data_directory", fail_fsync)
        patch.setattr(persistence, "_write_private_payload", record_writes)
        response = _restore(client, "apply", _backup())
    assert response.status_code == 500
    assert response.json() == {"ok": False, "error": RECOVERY_FAILED_MESSAGE}
    # The second failure happens with the marker already visible.
    assert events[:2] == [("flush failed", False), ("flush failed", True)]
    if failed_flushes == 2:
        # The marker is confirmed on disk before any previous file is put back.
        assert events[2] == ("written", marker.name)
        assert ("written", "devices.json") in events[3:]
        assert not marker.exists()
    else:
        # The marker never reached the disk, so nothing is undone.
        assert events[2:] == [("flush failed", True)]
        restored = _saved([_device()])
        assert json.loads((storage / "devices.json").read_bytes()) == restored
        assert json.loads((storage / "devices.json.bak").read_bytes()) == restored
        assert json.loads((storage / "settings.json").read_bytes()) == {"auto_update_check": False}
        assert marker.exists()
    assert post_device(client).status_code == 503
    assert backup.recover_interrupted() is True
    assert {path: path.read_bytes() for path in original_files} == original_files
    assert not marker.exists()


def _logout_and_login(client):
    old_token = client.cookies[main.SESSION_COOKIE_NAME]
    response = client.post("/api/auth/logout", headers=_csrf_headers(client))
    assert response.status_code == 200
    assert main.SESSION_COOKIE_NAME not in client.cookies
    assert any(cookie.startswith(main.SESSION_COOKIE_NAME + "=") and "Max-Age=0" in cookie
               for cookie in response.headers.get_list("set-cookie"))
    assert client.get("/login").status_code == 200
    response = client.post("/api/auth/login", json={"password": "a" * 15, "remembered": False},
                           headers=_csrf_headers(client))
    assert response.status_code == 200
    assert client.cookies[main.SESSION_COOKIE_NAME] != old_token
    assert client.get("/api/devices").status_code == 200


def test_auth_after_failed_rollback(client, monkeypatch):
    assert post_device(client).json()["ok"]
    _fail_restore_writes(monkeypatch)
    assert _restore(client, "apply", _backup()).status_code == 500
    _logout_and_login(client)


@pytest.mark.parametrize("flag, message", [
    ("_restoring", "A restore is in progress."),
    ("_restarting", "The dashboard is restarting."),
])
def test_auth_while_restore_or_restart_running(client, monkeypatch, flag, message):
    monkeypatch.setattr(main, flag, True)
    _logout_and_login(client)
    response = post_device(client)
    assert response.status_code == 503
    assert response.json() == {"ok": False, "error": message}


@pytest.mark.parametrize("failed", [False, True])
def test_restart_during_restore_recovery(client, monkeypatch, failed):
    calls = []
    main.set_shutdown_handler(lambda: calls.append("shutdown"))
    if failed:
        assert post_device(client).json()["ok"]
        _fail_restore_writes(monkeypatch)
        assert _restore(client, "apply", _backup()).status_code == 500
    else:
        monkeypatch.setattr(main, "_restoring", True)
    response = client.post("/api/restart", headers=_csrf_headers(client))
    if failed:
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        assert calls == ["shutdown"]
    else:
        assert response.status_code == 409
        assert response.json() == {"ok": False, "error": "A restore is in progress."}
        assert calls == []


@pytest.mark.parametrize("failed", [False, True])
def test_restore_recovery_failed_in_init(client, monkeypatch, failed):
    monkeypatch.setenv("SND_PUBLIC_ORIGIN", "https://testserver")
    if failed:
        assert post_device(client).json()["ok"]
        _fail_restore_writes(monkeypatch)
        assert _restore(client, "apply", _backup()).status_code == 500
    with client.websocket_connect("wss://testserver/ws", headers={"Origin": "https://testserver"}) as ws:
        message = ws.receive_json()
        assert message["type"] == "init"
        assert message["restore_recovery_failed"] is failed


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_restore_recovery_failed_broadcast(client, snmp_app, monkeypatch, rollback_fails):
    assert post_device(client).json()["ok"]
    _, broadcast = snmp_app
    broadcast.clear()
    _fail_restore_writes(monkeypatch, rollback_fails)
    response = _restore(client, "apply", _backup())
    assert response.status_code == 500
    message = RECOVERY_FAILED_MESSAGE if rollback_fails else "Restore failed. Check the server logs."
    assert response.json() == {"ok": False, "error": message}
    assert [msg for msg in broadcast if msg["type"] == "restore_recovery_failed"] == (
        [{"type": "restore_recovery_failed"}] if rollback_fails else []
    )
    assert not main._restoring
    assert main._restore_recovery_failed is rollback_fails


@pytest.mark.parametrize("failed", [False, True])
def test_startup_recovery(storage, snmp_app, monkeypatch, capsys, failed):
    previous = storage / "pre-restore"
    previous.mkdir()
    original = _saved([_device(7)])
    _write(previous / "devices.json", original)
    _write(previous / "devices.json.bak", original)
    snmp = json.dumps({"_app": APP_NAME, "devices": {}}).encode()
    (previous / "snmp-credentials.json").write_bytes(snmp)
    _write(storage / "devices.json", _saved([_device(8)]))
    _write(storage / "settings.json", {"auto_update_check": False})
    marker = storage / "restore-in-progress"
    _write(marker, {"stage": "ready", "missing": ["settings.json"]})
    if failed:
        (previous / "devices.json.bak").unlink()
    messages = []
    monkeypatch.setattr(main.debug_log, "_debug_write", messages.append)
    if failed:
        start, _ = snmp_app
        with start() as signed_in:
            assert main._restore_recovery_failed and not main._restoring
            assert marker.exists()
            assert json.loads((storage / "devices.json").read_bytes()) == _saved([_device(8)])
            response = post_device(signed_in)
            assert response.status_code == 503
            assert response.json() == {"ok": False, "error": RECOVERY_FAILED_MESSAGE}
            assert signed_in.post("/api/auth/logout", headers=_csrf_headers(signed_in)).status_code == 200
        assert any("RECOVERY FAILED" in line for line in messages)
    else:
        start, _ = snmp_app
        with start() as signed_in:
            assert signed_in.get("/api/devices").json() == original["devices"]
            assert (storage / "devices.json.bak").read_bytes() == (previous / "devices.json.bak").read_bytes()
            assert (storage / "snmp-credentials.json").read_bytes() == snmp
            assert not (previous / "snmp-credentials.json").exists()
            assert not (storage / "settings.json").exists()
            assert not marker.exists()
        assert "RESTORE INTERRUPTED: previous data put back" in messages
        assert "RESTORE INTERRUPTED: previous data put back" in capsys.readouterr().out


def test_startup_recovery_during_copy(storage, snmp_app):
    original = _saved([_device(7)])
    _write(storage / "devices.json", original)
    previous = storage / "pre-restore"
    previous.mkdir()
    (previous / "devices.json").write_bytes(b"partial copy")
    _write(storage / "restore-in-progress", {"stage": "copying", "missing": []})
    start, _ = snmp_app
    with start() as signed_in:
        assert signed_in.get("/api/devices").json() == original["devices"]
        assert not (storage / "restore-in-progress").exists()


def test_startup_recovery_after_snmp_copy_removed(storage, snmp_app):
    previous = storage / "pre-restore"
    previous.mkdir()
    _write(previous / "devices.json", _saved([_device(1)]))
    _write(previous / "devices.json.bak", _saved([_device(1)]))
    snmp = json.dumps({"_app": APP_NAME, "devices": {}}, indent=2).encode()
    _write(storage / "restore-in-progress", {
        "stage": "ready", "missing": ["settings.json"],
        "snmp_copy": base64.b64encode(snmp).decode("ascii"),
    })
    (storage / "snmp-credentials.json").write_bytes(b"new contents")
    start, _ = snmp_app
    with start() as signed_in:
        assert signed_in.get("/api/devices").json() == [_device(1)]
        assert (storage / "snmp-credentials.json").read_bytes() == snmp
        assert not (storage / "restore-in-progress").exists()
        assert not (previous / "snmp-credentials.json").exists()


@pytest.fixture
def legacy_marker(storage):
    snmp = json.dumps({"_app": APP_NAME, "devices": {}}, indent=2).encode()
    copy_path = _leftover_snmp_copy(storage, snmp)
    marker = storage / "restore-in-progress"
    _write(marker, {"stage": "ready", "missing": ["devices.json", "devices.json.bak", "settings.json"]})
    (storage / "snmp-credentials.json").write_bytes(b"new contents")
    return marker, copy_path, snmp


def test_startup_recovery_legacy_marker_removes_copy(storage, legacy_marker):
    marker, copy_path, snmp = legacy_marker
    assert backup.recover_interrupted() is True
    assert (storage / "snmp-credentials.json").read_bytes() == snmp
    assert not marker.exists()
    assert not copy_path.exists()


def test_startup_recovery_keeps_copy_when_marker_removal_fails(storage, legacy_marker, monkeypatch):
    marker, copy_path, snmp = legacy_marker

    def fail_removal():
        raise OSError("test marker removal failure")

    monkeypatch.setattr(backup, "_remove_marker", fail_removal)
    assert backup.recover_interrupted() is False
    assert marker.exists()
    assert copy_path.read_bytes() == snmp
    assert (storage / "snmp-credentials.json").read_bytes() == snmp


def test_startup_recovery_confirms_marker_before_undoing(storage, legacy_marker, monkeypatch):
    marker, _, snmp = legacy_marker
    contents = marker.read_bytes()
    live = storage / "snmp-credentials.json"
    actual_fsync = persistence._fsync_data_directory
    observed = []

    def observe_fsync(*args, **kwargs):
        observed.append((marker.exists(), live.read_bytes()))
        if len(observed) == 1:
            raise OSError("test fsync failure")
        return actual_fsync(*args, **kwargs)

    monkeypatch.setattr(persistence, "_fsync_data_directory", observe_fsync)
    # The marker cannot be confirmed on disk, so nothing is undone.
    assert backup.recover_interrupted() is False
    assert observed == [(True, b"new contents")]
    assert marker.read_bytes() == contents
    assert live.read_bytes() == b"new contents"
    # The next start confirms the marker first, then puts the previous data back.
    assert backup.recover_interrupted() is True
    assert observed[1] == (True, b"new contents")
    assert live.read_bytes() == snmp
    assert not marker.exists()


def test_startup_without_marker_removes_leftover_copy(storage, monkeypatch):
    copy_path = _leftover_snmp_copy(storage)
    actual_fsync = persistence._fsync_data_directory
    observed = []

    def observe_fsync(directory=None):
        if directory == backup.PRE_RESTORE_DIR:
            observed.append(copy_path.exists())
        return actual_fsync(directory)

    monkeypatch.setattr(persistence, "_fsync_data_directory", observe_fsync)
    assert backup.recover_interrupted() is True
    assert not copy_path.exists()
    assert observed == [False]


def test_startup_leftover_copy_cleanup_failure_is_logged(storage, snmp_app, monkeypatch):
    copy_path = _leftover_snmp_copy(storage)
    actual_unlink = Path.unlink
    messages = []
    results = []
    actual_recover = backup.recover_interrupted

    def fail_unlink(path, *args, **kwargs):
        if path == copy_path:
            raise OSError("test cleanup failure")
        return actual_unlink(path, *args, **kwargs)

    def observe_recovery():
        result = actual_recover()
        results.append(result)
        return result

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    monkeypatch.setattr(backup, "_log", messages.append)
    monkeypatch.setattr(backup, "recover_interrupted", observe_recovery)
    start, _ = snmp_app
    with start() as signed_in:
        assert results == [True]
        assert "RESTORE SNMP COPY CLEANUP FAILED: OSError" in messages
        assert copy_path.exists()
        assert post_device(signed_in).json()["ok"]


def test_startup_recovery_copying_stage_removes_leftover_copy(storage):
    copy_path = _leftover_snmp_copy(storage)
    marker = storage / "restore-in-progress"
    _write(marker, {"stage": "copying", "missing": []})
    for path in backup._paths().values():
        path.write_bytes(f"live {path.name}".encode())
    originals = {path: path.read_bytes() for path in backup._paths().values()}
    assert backup.recover_interrupted() is True
    assert {path: path.read_bytes() for path in originals} == originals
    assert not marker.exists()
    assert not copy_path.exists()


@pytest.mark.parametrize("automatic, handler_set", [(True, True), (False, True), (True, False)])
def test_restart_automatic_and_manual(client, monkeypatch, automatic, handler_set):
    calls = []
    if automatic:
        monkeypatch.setenv("INVOCATION_ID", "test-systemd")
    if handler_set:
        main.set_shutdown_handler(lambda: calls.append("shutdown"))
    response = _restore(client, "apply", _backup())
    assert response.status_code == 200
    available = automatic and handler_set
    assert response.json() == {"ok": True, "restart": "automatic" if available else "manual"}
    assert calls == (["shutdown"] if available else [])
    assert main._restarting
    assert post_device(client).status_code == 503


def test_backup_download_refuses_oversize_file(client, storage, monkeypatch, capsys):
    ceiling = 4096
    monkeypatch.setattr(persistence, "MAX_STARTUP_FILE_BYTES", ceiling)
    path = storage / "devices.json"
    payload = b"private" * ceiling
    path.write_bytes(payload)
    with monkeypatch.context() as patch:
        opened, reads = guard_file_reads(patch, [path], ceiling + 1)
        response = client.get("/api/backup")
    assert response.status_code == 500
    assert response.json() == {"ok": False, "error": (
        "Your saved devices.json is too large to back up from the dashboard. "
        "Copy devices.json from the server directly, or remove devices or saved commands "
        "from it and restart the dashboard."
    )}
    assert opened == [path]
    assert reads == []
    assert path.read_bytes() == payload
    output = capsys.readouterr().out
    assert f"BACKUP REFUSED: saved configuration file is {len(payload)} bytes" in output
    assert "private" not in output


@pytest.fixture
def large_originals(storage, monkeypatch):
    monkeypatch.setattr(persistence, "MAX_STARTUP_FILE_BYTES", 4096)
    # Each non-SNMP original spans multiple copy chunks and is over the
    # patched startup file ceiling. Include distinct binary contents.
    originals = {
        storage / name: bytes([index, 255]) * (persistence._COPY_CHUNK_BYTES + 13)
        for index, name in enumerate(("devices.json", "devices.json.bak", "settings.json"), 1)
    }
    originals[storage / "snmp-credentials.json"] = b'{"devices": {}}'
    for path, contents in originals.items():
        path.write_bytes(contents)
    return originals


def test_restore_streams_large_originals(storage, large_originals, monkeypatch):
    non_snmp = [path for path in large_originals if path.name != "snmp-credentials.json"]
    previous = storage / "pre-restore"
    with monkeypatch.context() as patch:
        _, reads = guard_file_reads(patch, non_snmp, persistence._COPY_CHUNK_BYTES)
        assert backup.apply(_backup(), main._snmp_store) == backup.APPLIED
    for path in non_snmp:
        assert (previous / path.name).read_bytes() == large_originals[path]
        assert sum(source == path for source, _ in reads) >= 3
    assert json.loads((storage / "devices.json").read_bytes()) == _saved(_backup()["devices"])
    assert not (previous / "snmp-credentials.json").exists()
    assert not (storage / "restore-in-progress").exists()


def test_restore_rolls_back_large_originals(storage, large_originals, monkeypatch):
    actual_write = persistence._write_private_payload
    failed = False

    def fail_after_write(path, contents, *args, **kwargs):
        nonlocal failed
        actual_write(path, contents, *args, **kwargs)
        if path == backup.SETTINGS_FILE and not failed:
            assert (storage / "devices.json").stat().st_size != len(large_originals[storage / "devices.json"])
            failed = True
            raise OSError("test live write failure")

    # Scan reads during rollback as well as during the initial snapshot.
    non_snmp = [path for path in large_originals if path.name != "snmp-credentials.json"]
    snapshots = [storage / "pre-restore" / path.name for path in non_snmp]
    with monkeypatch.context() as patch:
        patch.setattr(persistence, "_write_private_payload", fail_after_write)
        _, reads = guard_file_reads(patch, non_snmp + snapshots, persistence._COPY_CHUNK_BYTES)
        assert backup.apply(_backup(), main._snmp_store) == backup.ROLLED_BACK
    assert failed
    assert {path: path.read_bytes() for path in large_originals} == large_originals
    assert all(any(path == source for source, _ in reads) for path in snapshots)
    assert not (storage / "restore-in-progress").exists()


def test_restore_partial_snapshot_failure_keeps_large_live_files(storage, large_originals, monkeypatch):
    actual_copy = persistence._copy_chunks
    copies = []

    def fail_second_copy(source, destination):
        copies.append(Path(source.name).name)
        if len(copies) == 2:
            destination.write(source.read(persistence._COPY_CHUNK_BYTES))
            raise OSError("test partial snapshot failure")
        actual_copy(source, destination)

    monkeypatch.setattr(persistence, "_copy_chunks", fail_second_copy)
    assert backup.apply(_backup(), main._snmp_store) == backup.ROLLED_BACK
    assert copies == ["devices.json", "devices.json.bak"]
    assert {path: path.read_bytes() for path in large_originals} == large_originals
    assert (storage / "pre-restore" / "devices.json.bak").stat().st_size == persistence._COPY_CHUNK_BYTES
    assert not (storage / "restore-in-progress").exists()


@pytest.mark.parametrize("missing_snapshot", [False, True])
def test_interrupted_restore_streams_large_originals(storage, large_originals, monkeypatch, missing_snapshot):
    previous = storage / "pre-restore"
    previous.mkdir()
    marker = storage / "restore-in-progress"
    snmp = storage / "snmp-credentials.json"
    _write(marker, {"stage": "ready", "missing": [],
                    "snmp_copy": base64.b64encode(large_originals[snmp]).decode("ascii")})
    for path, contents in large_originals.items():
        if path != snmp and (not missing_snapshot or path.name != "settings.json"):
            (previous / path.name).write_bytes(contents)
        path.write_bytes(b"interrupted restore")
    live_before = {path: path.read_bytes() for path in large_originals}
    paths = [path for path in large_originals if path != snmp]
    with monkeypatch.context() as patch:
        _, reads = guard_file_reads(patch, paths + [previous / path.name for path in paths],
                                    persistence._COPY_CHUNK_BYTES)
        assert backup.recover_interrupted() is not missing_snapshot
    assert {path: path.read_bytes() for path in large_originals} == (
        live_before if missing_snapshot else large_originals)
    assert marker.exists() is missing_snapshot
    if missing_snapshot:
        assert reads == []
    else:
        assert all(any(source == previous / path.name for source, _ in reads) for path in paths)


def test_restore_snapshot_disk_full_keeps_large_live_files(storage, large_originals, monkeypatch):
    actual_open = persistence._open_private_file
    writes = []

    def disk_full(contents):
        writes.append(len(contents))
        raise OSError(errno.ENOSPC, "test disk full")

    def open_snapshot(path, *args, **kwargs):
        file = actual_open(path, *args, **kwargs)
        monkeypatch.setattr(file.buffer, "write", disk_full)
        return file

    monkeypatch.setattr(persistence, "_open_private_file", open_snapshot)
    assert backup.apply(_backup(), main._snmp_store) == backup.ROLLED_BACK
    assert writes == [persistence._COPY_CHUNK_BYTES]
    assert {path: path.read_bytes() for path in large_originals} == large_originals
    assert not (storage / "restore-in-progress").exists()
