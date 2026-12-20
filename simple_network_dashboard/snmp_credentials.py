"""Private, target-bound storage for localized SNMPv3 keys."""

import asyncio
import json
import re
import time
from dataclasses import dataclass

from simple_network_dashboard import debug_log, persistence
from simple_network_dashboard.config import APP_NAME, SNMP_CREDENTIALS_FILE, SNMP_DEFAULT_PORT
from simple_network_dashboard.snmp_poller import SnmpV3Keys


STORAGE_ERROR = ("The dashboard can't read or save its SNMP login file. "
                 "Check the server's disk space and health, then try again.")
_RETRY_SECONDS = 5
WRITE_ERROR = "The server could not write SNMP credentials."
_AUTH_KEY_LENGTHS = {"SHA": 20, "SHA-224": 28, "SHA-256": 32, "SHA-384": 48, "SHA-512": 64}
_ENTRY_FIELDS = {
    "username", "auth_protocol", "priv_protocol", "engine_id",
    "auth_key", "priv_key", "host", "port",
}


def _log(message: str) -> None:
    debug_log._debug_write(message)
    print(message, flush=True)


def _hex_bytes(value) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2})+", value):
        raise ValueError("Invalid SNMP credential field")
    return bytes.fromhex(value)


@dataclass(frozen=True)
class _Entry:
    keys: SnmpV3Keys
    host: str
    port: int

    @classmethod
    def from_record(cls, record):
        if not isinstance(record, dict) or record.keys() != _ENTRY_FIELDS:
            raise ValueError("Invalid SNMP credential entry")
        username = record["username"]
        auth_protocol = record["auth_protocol"]
        priv_protocol = record["priv_protocol"]
        host = record["host"]
        port = record["port"]
        if (
            not isinstance(username, str) or not 1 <= len(username) <= 64
            or not isinstance(auth_protocol, str) or auth_protocol not in _AUTH_KEY_LENGTHS
            or priv_protocol != "AES-128"
            or not isinstance(host, str) or not host
            or type(port) is not int or not 1 <= port <= 65535
        ):
            raise ValueError("Invalid SNMP credential field")
        engine_id = _hex_bytes(record["engine_id"])
        auth_key = _hex_bytes(record["auth_key"])
        priv_key = _hex_bytes(record["priv_key"])
        if len(auth_key) != _AUTH_KEY_LENGTHS[auth_protocol] or len(priv_key) != 16:
            raise ValueError("Invalid SNMP key length")
        return cls(
            SnmpV3Keys(username, auth_protocol, priv_protocol, engine_id, auth_key, priv_key),
            host, port,
        )

    def record(self) -> dict:
        return {
            "username": self.keys.username,
            "auth_protocol": self.keys.auth_protocol,
            "priv_protocol": self.keys.priv_protocol,
            "engine_id": self.keys.engine_id.hex(),
            "auth_key": self.keys.auth_key.hex(),
            "priv_key": self.keys.priv_key.hex(),
            "host": self.host,
            "port": self.port,
        }


class CredentialStore:
    """Saved SNMP keys, with a storage-problem state that heals itself.

    While the file cannot be read or trusted, nothing is written to it. Each
    check of `available` (at most every few seconds) reads the file again, so
    the store recovers on its own once the disk does.
    """

    def __init__(self):
        self.lock = asyncio.Lock()
        self._problem = False
        self._last_retry = 0.0
        self._entries: dict[str, _Entry] = {}

    @property
    def available(self) -> bool:
        if self._problem and time.monotonic() - self._last_retry >= _RETRY_SECONDS:
            self._last_retry = time.monotonic()
            try:
                self._entries = _read_entries()
            except (OSError, ValueError, RecursionError):
                pass
            else:
                self._problem = False
                _log("SNMP CREDENTIALS RECOVERED: the SNMP login file can be read again.")
        return not self._problem

    @available.setter
    def available(self, value: bool) -> None:
        self._problem = not value
        self._last_retry = time.monotonic()

    @classmethod
    def load(cls):
        store = cls()
        try:
            store._entries = _read_entries()
        except (OSError, ValueError, RecursionError):
            store.available = False
            _log("SNMP CREDENTIALS LOAD FAILED: the SNMP login file could not be read. Retrying on use.")
        return store

    def matching_keys(self, device: dict) -> SnmpV3Keys | None:
        entry = self._entries.get(device["id"])
        if self.available and entry and (
            entry.host == device["host"]
            and entry.port == device.get("snmp", {}).get("port", SNMP_DEFAULT_PORT)
        ):
            return entry.keys
        return None

    def has_entry(self, device_id: str) -> bool:
        return device_id in self._entries

    def filtered_payload(self, devices: list) -> str:
        """Serialize entries bound to restored device targets with SNMP enabled."""
        return json.dumps({
            "_app": APP_NAME,
            "devices": {
                device["id"]: self._entries[device["id"]].record()
                for device in devices
                if device.get("snmp", {}).get("enabled", False) and self.matching_keys(device) is not None
            },
        }, indent=2)

    def set(self, device_id: str, keys: SnmpV3Keys, host: str, port: int) -> bool:
        """Save one device's keys, or leave the previous file in place.

        A write can replace the file before its durability check fails. The
        previous entries are then written back; if that also fails, storage is
        marked as a problem until the file can be read back.
        """
        previous = self._entries
        if self._write({**previous, device_id: _Entry(keys, host, port)}):
            return True
        if self._entries is not previous and not self._write(previous):
            self.available = False
            _log("SNMP CREDENTIALS RESTORE FAILED: the SNMP login file may not match. Retrying on use.")
        return False

    def clear(self, device_id: str) -> bool:
        if not self.available:
            return False
        if device_id not in self._entries:
            return True
        entries = self._entries.copy()
        del entries[device_id]
        return self._write(entries)

    def _write(self, entries: dict[str, _Entry]) -> bool:
        # The flag, not the property: a reload here would swap the entries
        # out from under a write that was built from the old ones.
        if self._problem:
            return False

        def replaced() -> None:
            self._entries = entries

        try:
            contents = json.dumps({
                "_app": APP_NAME,
                "devices": {device_id: entry.record() for device_id, entry in entries.items()},
            }, indent=2)
            persistence._write_private_payload(SNMP_CREDENTIALS_FILE, contents, replaced)
        except Exception:
            _log("SNMP CREDENTIALS WRITE FAILED: could not durably save SNMP credentials.")
            return False
        return True


def _read_entries() -> dict[str, _Entry]:
    """Read the credential file; a missing file means nothing is saved."""
    try:
        with open(SNMP_CREDENTIALS_FILE, encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return {}
    if (
        not isinstance(data, dict) or data.keys() != {"_app", "devices"}
        or data["_app"] != APP_NAME or not isinstance(data["devices"], dict)
        or "" in data["devices"]
    ):
        raise ValueError("Invalid SNMP credential store")
    return {device_id: _Entry.from_record(record) for device_id, record in data["devices"].items()}
