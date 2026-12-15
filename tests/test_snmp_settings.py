"""Device persistence and API contracts for source settings."""

import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from simple_network_dashboard import (
    auth,
    main,
    persistence,
    runtime_state,
    snmp_credentials,
    snmp_poller,
)
from simple_network_dashboard.session_manager import LoginThrottle, SessionStore
from tests.test_device_commands import _csrf_headers

DEVICE = {"name": "Switch", "host": "192.168.1.20", "username": "ssh-user"}
DEFAULT_SETTINGS = {"node_exporter": True, "snmp": {"enabled": False, "port": 161}}
CUSTOM_SETTINGS = {"node_exporter": False, "snmp": {"enabled": True, "port": 1161}}
COMMAND = {"name": "Status", "command": "uptime", "sudo": False, "confirm": ""}
LOGIN = {
    "username": "monitor-test-user", "auth_protocol": "SHA-256", "priv_protocol": "AES-128",
    "auth_password": "private-test-auth-password", "priv_password": "private-test-priv-password",
}
KEYS = snmp_poller.SnmpV3Keys(
    LOGIN["username"], "SHA-256", "AES-128", bytes.fromhex("800000000102030405"),
    b"private-auth-key-material-32byte", b"private-priv-key",
)


@pytest.fixture
def key_mock(monkeypatch):
    calls = []

    async def create(*args):
        calls.append(args)
        return KEYS

    monkeypatch.setattr(snmp_poller, "create_v3_keys", create)
    return calls


@pytest.fixture
def snmp_app(tmp_path, monkeypatch):
    devices_file = tmp_path / "devices.json"
    auth_file = tmp_path / "auth.json"
    auth.publish_auth_state(auth_file, auth.create_auth_state("a" * 15))
    monkeypatch.setattr(main, "AUTH_FILE", str(auth_file))
    monkeypatch.setattr(main, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(snmp_credentials, "SNMP_CREDENTIALS_FILE", str(tmp_path / "snmp-credentials.json"))
    monkeypatch.setattr(main, "_session_store", SessionStore(tmp_path / "sessions.json"))
    monkeypatch.setattr(main, "_login_throttle", LoginThrottle())
    monkeypatch.setattr(main, "_snmp_store", snmp_credentials.CredentialStore())
    for field, value in (
        ("_devices_cache", []), ("_recovery_mode", False), ("_recovered_notice", False),
        ("_storage_warning", False), ("_recovery_backup_contents", None),
    ):
        monkeypatch.setattr(runtime_state, field, value)
    broadcast = []

    async def record(message):
        broadcast.append(message)

    monkeypatch.setattr(main.ws_mgr, "broadcast", record)

    @contextmanager
    def start():
        with TestClient(main.app, base_url="https://testserver") as client:
            assert client.get("/login").status_code == 200
            response = client.post(
                "/api/auth/login", json={"password": "a" * 15, "remembered": False},
                headers=_csrf_headers(client),
            )
            assert response.status_code == 200
            yield client

    return start, broadcast


def post_device(client, **fields):
    return client.post("/api/devices", json={**DEVICE, **fields}, headers=_csrf_headers(client))


def test_legacy_device_load_gets_defaults_and_drops_unknown_fields(snmp_app, tmp_path):
    path = tmp_path / "devices.json"
    original = {**DEVICE, "id": "old", "unknown": "hidden"}
    path.write_text(json.dumps({"devices": [original]}), encoding="utf-8")
    start, _ = snmp_app
    with start() as client:
        assert client.get("/api/devices").json() == [
            {**DEVICE, "id": "old", "metrics_port": 9100, "commands": [], **DEFAULT_SETTINGS},
        ]
        assert json.loads(path.read_text(encoding="utf-8"))["devices"] == [original]


@pytest.mark.parametrize("settings", [{}, CUSTOM_SETTINGS])
def test_create_stores_source_settings(snmp_app, tmp_path, settings, key_mock):
    start, broadcast = snmp_app
    with start() as client:
        body = post_device(client, **(dict(settings, snmp_login=LOGIN) if settings else {})).json()
        assert body["ok"]
        device, = body["devices"]
        expected = settings or DEFAULT_SETTINGS
        assert {field: device[field] for field in expected} == expected
        saved = json.loads((tmp_path / "devices.json").read_text(encoding="utf-8"))
        assert saved["devices"] == [device]
        assert broadcast[-1] == {"type": "devices", "devices": [device]}


def test_edit_preserves_omitted_source_settings(snmp_app, key_mock):
    start, _ = snmp_app
    with start() as client:
        device, = post_device(client, **CUSTOM_SETTINGS, snmp_login=LOGIN).json()["devices"]
        edited, = post_device(client, id=device["id"], name="Renamed").json()["devices"]
        assert edited == {**device, "name": "Renamed"}


@pytest.mark.parametrize("fields", [
    {"snmp": {"port": 0}}, {"snmp": {"port": 70000}}, {"snmp": {"port": "161"}},
    {"snmp": {"port": True}}, {"snmp": {"private": "value"}},
    {"snmp": {"enabled": 1}}, {"snmp": None}, {"node_exporter": "true"},
])
def test_api_refuses_invalid_source_settings(snmp_app, tmp_path, fields):
    start, broadcast = snmp_app
    with start() as client:
        assert post_device(client, **fields).status_code == 422
        assert client.get("/api/devices").json() == []
        assert not broadcast
        assert not (tmp_path / "devices.json").exists()


@pytest.mark.parametrize("fields", [
    {"snmp": {"port": 0}}, {"snmp": {"port": 70000}}, {"snmp": {"port": "161"}},
    {"snmp": {"port": True}}, {"snmp": {"enabled": 1}}, {"snmp": None},
    {"node_exporter": "true"},
])
def test_loader_refuses_invalid_source_settings(fields):
    with pytest.raises(persistence.ConfigurationValidationError):
        persistence._parse_devices(json.dumps([{**DEVICE, "id": "old", **fields}]))


@pytest.mark.parametrize("action", ["create", "edit", "commands", "delete"])
def test_every_normal_save_rebuilds_devices_before_writing_and_broadcasting(snmp_app, tmp_path, action, key_mock):
    start, broadcast = snmp_app
    with start() as client:
        existing, = post_device(client, commands=[COMMAND], **CUSTOM_SETTINGS, snmp_login=LOGIN).json()["devices"]
        existing_id = existing["id"]
        other_id = next(
            d["id"] for d in post_device(client, name="Other").json()["devices"] if d["id"] != existing_id
        )
        device = next(d for d in runtime_state._devices_cache if d["id"] == existing_id)
        device["hidden"] = "device secret"
        device["snmp"]["hidden"] = "SNMP secret"
        device["commands"][0]["hidden"] = "command secret"

        if action == "create":
            response = post_device(client, name="New")
        elif action == "edit":
            response = post_device(client, id=other_id, name="Edited")
        elif action == "commands":
            response = client.put(
                f"/api/devices/{other_id}/commands", json={"commands": [COMMAND]},
                headers=_csrf_headers(client),
            )
        else:
            response = client.delete(f"/api/devices/{other_id}", headers=_csrf_headers(client))

        assert response.json()["ok"]
        records = response.json()["devices"]
        assert next(d for d in records if d["id"] == existing_id) == existing
        assert runtime_state._devices_cache == records
        assert broadcast[-1] == {"type": "devices", "devices": records}
        for filename in ("devices.json", "devices.json.bak"):
            saved = json.loads((tmp_path / filename).read_text(encoding="utf-8"))
            assert saved["devices"] == records
