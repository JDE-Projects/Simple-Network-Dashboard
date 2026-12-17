"""Read metrics over SNMPv3 with device-specific localized keys."""

import asyncio
import ipaddress
import math
import re
import socket
import time
from dataclasses import dataclass, field

from pyasn1.type.univ import Null, ObjectIdentifier, OctetString
from pysnmp.entity import config as snmp_config
from pysnmp.hlapi.v3arch import asyncio as snmp
from pysnmp.proto import errind
from pysnmp.proto.api import v2c
from pysnmp.proto.error import StatusInformation

from simple_network_dashboard import debug_log
from simple_network_dashboard.config import (
    SNMP_FETCH_DEADLINE,
    SNMP_MAX_RATE_GAP_SECONDS,
    SNMP_MAX_STRING_CHARS,
    SNMP_MAX_WALK_ROWS,
    SNMP_REQUEST_RETRIES,
    SNMP_REQUEST_TIMEOUT,
)
from simple_network_dashboard.metrics_poller import (
    _EXCLUDE_IFACE,
    is_allowed_metrics_target,
    is_valid_host_string,
)

_AUTH_PROTOCOLS = {
    "SHA": snmp.usmHMACSHAAuthProtocol,
    "SHA-224": snmp.usmHMAC128SHA224AuthProtocol,
    "SHA-256": snmp.usmHMAC192SHA256AuthProtocol,
    "SHA-384": snmp.usmHMAC256SHA384AuthProtocol,
    "SHA-512": snmp.usmHMAC384SHA512AuthProtocol,
}
_PRIV_PROTOCOLS = {"AES-128": snmp.usmAesCfb128Protocol}

_SYSTEM = "1.3.6.1.2.1.1"
_HOST = "1.3.6.1.2.1.25"
_UCD = "1.3.6.1.4.1.2021"
_IFX = "1.3.6.1.2.1.31.1.1.1"
_SYS_NAME = f"{_SYSTEM}.5.0"
_SYS_DESCR = f"{_SYSTEM}.1.0"
_UPTIME = f"{_HOST}.1.1.0"
_CPU = tuple(f"{_UCD}.11.{index}.0" for index in range(50, 55))
_MEMORY = {
    name: f"{_UCD}.4.{index}.0"
    for name, index in (
        ("swap_total", 3), ("swap_free", 4), ("ram_total", 5),
        ("ram_free", 6), ("ram_buffer", 14), ("ram_cache", 15),
    )
}
_SCALARS = (_SYS_NAME, _SYS_DESCR, _UPTIME, *_CPU, *_MEMORY.values())
_COLUMNS = {
    "load": f"{_UCD}.10.1.3",
    "processor": f"{_HOST}.3.3.1.2",
    "storage_type": f"{_HOST}.2.3.1.2",
    "storage_descr": f"{_HOST}.2.3.1.3",
    "storage_units": f"{_HOST}.2.3.1.4",
    "storage_size": f"{_HOST}.2.3.1.5",
    "storage_used": f"{_HOST}.2.3.1.6",
    "if_name": f"{_IFX}.1",
    "if_rx": f"{_IFX}.6",
    "if_tx": f"{_IFX}.10",
    "temp_label": f"{_UCD}.13.16.2.1.2",
    "temp_value": f"{_UCD}.13.16.2.1.3",
}
_FIXED_DISK = f"{_HOST}.2.1.4"
# Docker image layers: overlay2 storage, and the containerd snapshotter
# layout (rootfs/overlayfs) newer Docker releases use.
_DOCKER_OVERLAY = re.compile(r"/@?docker/(?:overlay2?|rootfs/overlayfs)(?:/|$)")
_REPORT_POINT = "rfc3412.prepareDataElements:internal"
_REPLY_POINT = "rfc3412.prepareDataElements:response"
_USM_STATS = (1, 3, 6, 1, 6, 3, 15, 1, 1)
_REPORT_NAMES = {
    (*_USM_STATS, 1, 0): "usmStatsUnsupportedSecLevels",
    (*_USM_STATS, 2, 0): "usmStatsNotInTimeWindows",
    (*_USM_STATS, 3, 0): "usmStatsUnknownUserNames",
    (*_USM_STATS, 4, 0): "usmStatsUnknownEngineIDs",
    (*_USM_STATS, 5, 0): "usmStatsWrongDigests",
    (*_USM_STATS, 6, 0): "usmStatsDecryptionErrors",
}
_UNKNOWN_ENGINE_OID = (*_USM_STATS, 4, 0)
_AUTH_REPORT_OIDS = {
    (*_USM_STATS, index, 0) for index in (3, 5, 6)
}
_AUTH_ERROR_STATUSES = {6: "noAccess", 16: "authorizationError"}
_AUTH_INDICATIONS = (
    errind.AuthenticationFailure, errind.DecryptionError, errind.UnknownSecurityName,
    errind.UnknownUserName, errind.WrongDigest,
)


def make_localized_keys(auth_protocol, priv_protocol, auth_password, priv_password, engine_id: bytes) -> tuple[bytes, bytes]:
    """Localize passwords for one authoritative SNMP engine."""
    try:
        auth = _AUTH_PROTOCOLS[auth_protocol]
        priv = _PRIV_PROTOCOLS[priv_protocol]
    except (KeyError, TypeError):
        raise ValueError("Unsupported SNMP protocol") from None
    engine = OctetString(engine_id)
    auth_service = snmp_config.AUTH_SERVICES[auth]
    priv_service = snmp_config.PRIV_SERVICES[priv]
    auth_key = auth_service.localize_key(auth_service.hash_passphrase(auth_password), engine)
    priv_key = priv_service.localize_key(auth, priv_service.hash_passphrase(auth, priv_password), engine)
    return bytes(auth_key), bytes(priv_key)


@dataclass(frozen=True)
class SnmpV3Keys:
    username: str
    auth_protocol: str
    priv_protocol: str
    engine_id: bytes
    auth_key: bytes = field(repr=False)
    priv_key: bytes = field(repr=False)


class SnmpDeviceState:
    """Keep one device's engine and last successful counters separate from errors."""

    def __init__(self):
        self._engine = None
        self._lock = asyncio.Lock()
        self._settings = None
        self._settings_generation = 0
        self._address = None
        self.observed_engine_id = None
        self._expected_engine_id = None
        self._engine_id_changed = False
        self._saw_report = False
        self._report_error = None
        self._report_detail = None
        self.last_good_sample = None
        self.last_error = None
        self.last_error_detail = None

    @property
    def engine(self):
        if self._engine is None:
            engine = snmp.SnmpEngine()

            def observe(_engine, point, variables, _context):
                value = variables.get("securityEngineId")
                if value is not None:
                    engine_id = bytes(value)
                    if self.observed_engine_id is None:
                        self.observed_engine_id = engine_id
                    if self._expected_engine_id is not None and engine_id != self._expected_engine_id:
                        self._engine_id_changed = True
                if point == _REPORT_POINT:
                    pdu = variables.get("pdu")
                    var_binds = v2c.apiPDU.get_varbinds(pdu) if pdu is not None else ()
                    oid = tuple(var_binds[0][0]) if var_binds else ()
                    if oid in _AUTH_REPORT_OIDS:
                        self._report_error = "auth failed"
                    elif oid != _UNKNOWN_ENGINE_OID or self._saw_report:
                        self._report_error = "bad response"
                    if self._report_error is not None:
                        name = _REPORT_NAMES.get(oid)
                        self._report_detail = f"{name} report" if name else "unexpected report"
                    self._saw_report = True

            engine.observer.register_observer(observe, _REPORT_POINT, _REPLY_POINT)
            self._engine = engine
        return self._engine

    def discard_engine(self):
        """Forget the engine after a failed or cancelled exchange."""
        engine = self._engine
        self._engine = None
        self.observed_engine_id = None
        self._expected_engine_id = None
        self._engine_id_changed = False
        self._saw_report = False
        self._report_error = None
        self._report_detail = None
        if engine is not None:
            engine.close_dispatcher()


async def _resolve_target(host, port, deadline=None):
    """Return a permitted address, or a fixed target-validation error."""
    if not isinstance(host, str) or not is_valid_host_string(host):
        return None, "invalid host"
    try:
        ipaddress.ip_address(host)
    except ValueError:
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + SNMP_FETCH_DEADLINE
        try:
            async with asyncio.timeout_at(deadline):
                infos = await loop.getaddrinfo(host, port, type=socket.SOCK_DGRAM)
        except TimeoutError:
            return None, "dns timeout"
        except socket.gaierror:
            return None, "dns"
        if not infos:
            return None, "dns"
        first_allowed = None
        for info in infos:
            address = info[4][0]
            try:
                if is_allowed_metrics_target(address) and first_allowed is None:
                    first_allowed = address
            except ValueError:
                continue
        return (first_allowed, None) if first_allowed is not None else (None, "blocked")
    return (host, None) if is_allowed_metrics_target(host) else (None, "blocked")


def _text(value):
    if isinstance(value, OctetString):
        value = value.asOctets()
    if isinstance(value, bytes):
        # UTF-8 uses at most four bytes per character.
        value = value[:4 * SNMP_MAX_STRING_CHARS].decode("utf-8", errors="replace")
    return value[:SNMP_MAX_STRING_CHARS] if isinstance(value, str) else ""


def _unsigned(value, bits=64):
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if isinstance(value, float) and value != number:
        return None
    return number if 0 <= number < 2**bits else None


def _uptime_text(ticks):
    days, seconds = divmod(ticks // 100, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = f"{seconds // 60}m"
    if days:
        return f"{days}d {hours}h {minutes}"
    return f"{hours}h {minutes}" if hours else minutes


def _storage(columns):
    disks = []
    mounts = set()
    available = None
    for index, value in columns.get("storage_descr", {}).items():
        name = _text(value)
        units = _unsigned(columns.get("storage_units", {}).get(index), 32)
        size = _unsigned(columns.get("storage_size", {}).get(index), 32)
        if not name or not units or size is None:
            continue
        if name == "Available memory":
            available = units * size
            continue
        kind = columns.get("storage_type", {}).get(index)
        if (str(kind) != _FIXED_DISK or not size or name in mounts
                # /dev/shm and /run are always RAM-backed on Linux. SNMP gives
                # no filesystem type, so /tmp stays: it can be a real disk.
                or name in ("/dev/shm", "/run") or name.startswith("/run/")
                or name in ("/sys/fs/cgroup", "/tmp/SynologyAuthService")
                or _DOCKER_OVERLAY.search(name)):
            continue
        used = _unsigned(columns.get("storage_used", {}).get(index), 32)
        if used is None:
            continue
        mounts.add(name)
        disks.append({
            "mount": name,
            "device": "",
            "total_gb": round(units * size / 1024**3, 1),
            "used_gb": round(units * used / 1024**3, 1),
            "percent": round(used / size * 100, 1),
        })
    disks.sort(key=lambda disk: (disk["mount"] != "/", disk["mount"]))
    return disks, available


def _memory_metrics(scalars, available_bytes):
    memory = {name: _unsigned(scalars.get(oid), 32) for name, oid in _MEMORY.items()}
    if available_bytes is None:
        fallback = [memory[key] for key in ("ram_free", "ram_buffer", "ram_cache")]
        if None not in fallback:
            available_bytes = sum(fallback) * 1024
    totals = (
        ("ram", memory["ram_total"], available_bytes / 1024 if available_bytes is not None else None),
        ("swap", memory["swap_total"], memory["swap_free"]),
    )
    result = {}
    for name, total, free in totals:
        if not total or free is None or free > total:
            continue
        used = total - free
        result[f"{name}_total_gb"] = round(total / 1024**2, 2)
        result[f"{name}_used_gb"] = round(used / 1024**2, 2)
        result[f"{name}_percent"] = round(used / total * 100, 1)
    return result


def _interface_counters(columns):
    counters = {}
    for index, value in columns.get("if_name", {}).items():
        name = _text(value)
        if not name or _EXCLUDE_IFACE.match(name):
            continue
        rx = _unsigned(columns.get("if_rx", {}).get(index))
        tx = _unsigned(columns.get("if_tx", {}).get(index))
        counters[index, name] = (rx, tx)
    return counters


@dataclass(frozen=True)
class _Sample:
    timestamp: float
    settings_generation: int
    uptime: int | None
    cpu: tuple
    network: dict


def _rates(sample, previous):
    if previous is None or sample.settings_generation != previous.settings_generation:
        return {}
    elapsed = sample.timestamp - previous.timestamp
    if not 0 < elapsed <= SNMP_MAX_RATE_GAP_SECONDS:
        return {}
    if sample.uptime is not None and previous.uptime is not None and sample.uptime < previous.uptime:
        return {}

    result = {}
    if None not in sample.cpu and None not in previous.cpu:
        deltas = [now - old for now, old in zip(sample.cpu, previous.cpu, strict=True)]
        total = sum(deltas)
        if min(deltas) >= 0 and total > 0:
            result["cpu_percent"] = round((1 - deltas[3] / total) * 100, 1)

    if sample.network.keys() == previous.network.keys():
        rates = {}
        for interface in sorted(sample.network, key=lambda key: (key[1], key[0])):
            rx, tx = sample.network[interface]
            old_rx, old_tx = previous.network[interface]
            if None not in (rx, tx, old_rx, old_tx) and rx >= old_rx and tx >= old_tx:
                rates[interface[1]] = {
                    "rx_kbs": round((rx - old_rx) / elapsed / 1024, 1),
                    "tx_kbs": round((tx - old_tx) / elapsed / 1024, 1),
                }
        if rates:
            result["network"] = rates
    return result


def _parse_metrics(scalars, columns, timestamp, settings_generation, previous):
    """Convert already-fetched values to panel metrics and a new counter sample."""
    hostname = _text(scalars.get(_SYS_NAME))
    description = _text(scalars.get(_SYS_DESCR))
    if not hostname and not description:
        return {"error": "no snmp data"}, None

    result = {}
    if hostname:
        result["hostname"] = hostname
    words = description.split()
    if description.startswith("Linux ") and len(words) >= 4:
        result.update(kernel=words[2], arch=words[-1])
    uptime = _unsigned(scalars.get(_UPTIME), 32)
    if uptime is not None:
        result["uptime"] = _uptime_text(uptime)
    for index, name in enumerate(("load1", "load5", "load15"), start=1):
        try:
            load = float(_text(columns.get("load", {}).get(str(index))))
        except ValueError:
            continue
        if math.isfinite(load) and load >= 0:
            result[name] = round(load, 2)
    processors = columns.get("processor", {})
    cpu_count = sum(_unsigned(value, 32) is not None for value in processors.values())
    if cpu_count:
        result["cpu_count"] = cpu_count

    disks, available = _storage(columns)
    if disks:
        result["disks"] = disks
    result.update(_memory_metrics(scalars, available))
    temps = []
    for index, value in columns.get("temp_label", {}).items():
        label = _text(value)
        reading = _unsigned(columns.get("temp_value", {}).get(index), 32)
        if label and reading:
            celsius = round(reading / 1000, 1)
            if celsius > 0:
                temps.append({"label": label, "celsius": celsius})
    if temps:
        result["temps"] = temps

    sample = _Sample(
        timestamp, settings_generation, uptime,
        tuple(_unsigned(scalars.get(oid), 32) for oid in _CPU),
        _interface_counters(columns),
    )
    result.update(_rates(sample, previous))
    return result, sample


class _PollError(Exception):
    """Carry a public error category and optional debug detail."""

    def __init__(self, category, detail=None):
        super().__init__(category)
        self.category = category
        self.detail = detail


def _transport(address, port):
    target_type = snmp.Udp6TransportTarget if ipaddress.ip_address(address).version == 6 else snmp.UdpTransportTarget
    # create() runs getaddrinfo again, even for an already-checked numeric address.
    target = target_type.__new__(target_type)
    target.transport_address = (address, port)
    target_type.__init__(target, timeout=SNMP_REQUEST_TIMEOUT, retries=SNMP_REQUEST_RETRIES)
    return target


def _auth_data(credentials):
    if isinstance(credentials, SnmpV3Keys):
        return snmp.UsmUserData(
            credentials.username,
            authKey=OctetString(credentials.auth_key),
            privKey=OctetString(credentials.priv_key),
            authProtocol=_AUTH_PROTOCOLS[credentials.auth_protocol],
            privProtocol=_PRIV_PROTOCOLS[credentials.priv_protocol],
            securityEngineId=OctetString(credentials.engine_id),
            authKeyType=snmp.USM_KEY_TYPE_LOCALIZED,
            privKeyType=snmp.USM_KEY_TYPE_LOCALIZED,
        )
    raise ValueError("Unsupported SNMP credentials")


def _indication_category(indication, default):
    if isinstance(indication, errind.RequestTimedOut):
        return "timeout"
    if isinstance(indication, _AUTH_INDICATIONS):
        return "auth failed"
    return default


def _indication_error(indication, default):
    detail = type(indication).__name__ if indication is not None else None
    return _PollError(_indication_category(indication, default), detail)


def _check_report(state):
    if state._engine_id_changed:
        raise _PollError("engine id changed", "engine id changed")
    if state._report_error is not None:
        raise _PollError(state._report_error, state._report_detail)


async def _request(state, command, auth, transport, *arguments):
    try:
        indication, status, _, bindings = await command(
            state.engine, auth, transport, snmp.ContextData(), *arguments, lookupMib=False
        )
    except StatusInformation as error:
        _check_report(state)
        raise _indication_error(error.get("errorIndication"), "failed") from None
    except Exception:
        _check_report(state)
        raise
    _check_report(state)
    if indication is not None:
        raise _indication_error(indication, "bad response")
    if status:
        number = int(status)
        if number in _AUTH_ERROR_STATUSES:
            raise _PollError("auth failed", _AUTH_ERROR_STATUSES[number])
        raise _PollError("bad response", f"error status {number}")
    return bindings


def _object(oid):
    return snmp.ObjectType(snmp.ObjectIdentity(oid))


async def _get(state, auth, transport, oids):
    bindings = await _request(state, snmp.get_cmd, auth, transport, *map(_object, oids))
    values = {}
    allowed = set(oids)
    for index, (oid, value) in enumerate(bindings):
        name = str(oid)
        if index >= len(oids) or name not in allowed:
            raise _PollError("bad response", "unexpected binding")
        allowed.remove(name)
        if not isinstance(value, Null):
            values[name] = value
    return values


async def _walk_column(state, auth, transport, root):
    prefix = tuple(ObjectIdentifier(root))
    cursor = prefix
    rows = {}
    while len(rows) < SNMP_MAX_WALK_ROWS:
        # Probe with one item so a missing column cannot trigger a full batch past its prefix.
        count = 1 if not rows else min(16, SNMP_MAX_WALK_ROWS - len(rows))
        bindings = await _request(
            state, snmp.bulk_cmd, auth, transport, 0, count, _object(cursor)
        )
        if not bindings:
            break
        for index, (oid, value) in enumerate(bindings):
            if index >= count:
                raise _PollError("bad response", "unexpected binding")
            oid = tuple(oid)
            if isinstance(value, Null) or oid[:len(prefix)] != prefix:
                return rows
            if oid <= cursor:
                raise _PollError("bad response", "unexpected binding")
            cursor = oid
            rows[".".join(map(str, oid[len(prefix):]))] = value
            if len(rows) == SNMP_MAX_WALK_ROWS:
                return rows
    return rows


def _poll_error(state, category, detail=None):
    state.last_error_detail = detail
    state.discard_engine()
    state.last_error = category
    return {"error": category}


async def fetch_snmp_metrics(state, host, port, credentials) -> dict:
    """Fetch one device's metrics and atomically replace its baseline on success."""
    async with state._lock:
        deadline = asyncio.get_running_loop().time() + SNMP_FETCH_DEADLINE
        try:
            settings = (host, port, credentials)
            if settings != state._settings:
                state.discard_engine()
                state._settings = settings
                state._settings_generation += 1
                state._address = None
            address, error = await _resolve_target(host, port, deadline)
            if error is not None:
                return _poll_error(state, error)
            if state._address is not None and address != state._address:
                state.discard_engine()
                state._settings_generation += 1
            state._address = address
            async with asyncio.timeout_at(deadline):
                transport = _transport(address, port)
                auth = _auth_data(credentials)
                if isinstance(credentials, SnmpV3Keys):
                    state._expected_engine_id = credentials.engine_id
                scalars = await _get(state, auth, transport, _SCALARS)
                if not (_text(scalars.get(_SYS_NAME)) or _text(scalars.get(_SYS_DESCR))):
                    return _poll_error(state, "no snmp data")
                columns = {}
                for name, root in _COLUMNS.items():
                    columns[name] = await _walk_column(state, auth, transport, root)
                result, sample = _parse_metrics(
                    scalars, columns, time.monotonic(), state._settings_generation,
                    state.last_good_sample,
                )
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError
        except asyncio.CancelledError:
            state.discard_engine()
            raise
        except TimeoutError:
            return _poll_error(state, "timeout")
        except _PollError as error:
            return _poll_error(state, error.category, error.detail)
        except Exception as error:  # noqa: BLE001 - library exceptions can contain credentials
            return _poll_error(state, "failed", type(error).__name__)

        if state._saw_report:
            # Let pysnmp finish its initial discovery exchange, then retire the
            # engine at the end of the poll. Any unexpected Report fails the poll.
            state.discard_engine()
        state.last_good_sample = sample
        state.last_error = None
        state.last_error_detail = None
        return result


async def _discover_engine_id(state, transport, username):
    engine = state.engine
    learned = asyncio.get_running_loop().create_future()

    def first_reply(_engine, _point, variables, _context):
        if not learned.done() and variables.get("securityEngineId"):
            learned.set_result(bytes(variables["securityEngineId"]))

    engine.observer.register_observer(first_reply, _REPORT_POINT)
    # A probe with the username and no keys triggers RFC 3414 discovery
    # without sending any password. The agent reports its engine ID before any
    # user or access check. pysnmp refuses an empty username, so the probe
    # carries the real one.
    probe = asyncio.create_task(
        snmp.get_cmd(engine, snmp.UsmUserData(username), transport, snmp.ContextData(), lookupMib=False)
    )
    try:
        await asyncio.wait((learned, probe), return_when=asyncio.FIRST_COMPLETED)
        if learned.done():
            return learned.result()
        indication, _, _, _ = probe.result()
        raise _indication_error(indication, "bad response")
    finally:
        learned.cancel()
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)


async def create_v3_keys(
    host, port, username, auth_protocol, auth_password, priv_protocol, priv_password
) -> SnmpV3Keys | str:
    """Learn the agent ID and verify a fresh GET using localized authPriv keys."""
    state = SnmpDeviceState()
    deadline = asyncio.get_running_loop().time() + SNMP_FETCH_DEADLINE
    try:
        address, error = await _resolve_target(host, port, deadline)
        if error is not None:
            raise _PollError(error)
        async with asyncio.timeout_at(deadline):
            transport = _transport(address, port)
            engine_id = await _discover_engine_id(state, transport, username)
            state.discard_engine()
            auth_key, priv_key = make_localized_keys(
                auth_protocol, priv_protocol, auth_password, priv_password, engine_id
            )
            keys = SnmpV3Keys(username, auth_protocol, priv_protocol, engine_id, auth_key, priv_key)
            state._expected_engine_id = engine_id
            values = await _get(state, _auth_data(keys), transport, (_SYS_NAME,))
            if not _text(values.get(_SYS_NAME)):
                raise _PollError("no snmp data")
            return keys
    except TimeoutError:
        failure = _PollError("timeout")
    except _PollError as error:
        failure = error
    except StatusInformation as error:
        failure = _indication_error(error.get("errorIndication"), "failed")
    except Exception as error:  # noqa: BLE001 - library exceptions can contain credentials
        failure = _PollError("failed", type(error).__name__)
    finally:
        state.discard_engine()

    log_login_check_failure(host, port, failure.category, failure.detail)
    return failure.category


def log_login_check_failure(host, port, category, detail=None):
    """Write one login-check failure line; an invalid host is not echoed."""
    shown = host if isinstance(host, str) and is_valid_host_string(host) else "(invalid host)"
    suffix = f" ({detail})" if detail else ""
    debug_log._debug_write(f"SNMP LOGIN CHECK {shown}:{port} → {category}{suffix}")
