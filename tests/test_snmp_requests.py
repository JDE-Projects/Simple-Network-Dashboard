"""Exercise the public SNMP entry points with the wire requests faked."""

import ast
import asyncio
import logging
import socket
from dataclasses import replace
from pathlib import Path

import pytest
from pyasn1.type.univ import Null
from pysnmp.hlapi.varbinds import CommandGeneratorVarBinds
from pysnmp.proto import errind
from pysnmp.proto.api import v2c
from pysnmp.proto.error import StatusInformation
from pysnmp.proto.rfc1902 import Counter32, ObjectName, OctetString
from pysnmp.proto.rfc1905 import EndOfMibView, NoSuchInstance, ReportPDU

from simple_network_dashboard import debug_log
from simple_network_dashboard import snmp_poller as poller

HOST = "192.168.1.10"
PORT = 161
ENGINE_ID = bytes.fromhex("800000000102030405")
AUTH_PASSWORD = "private-test-auth-password"
PRIV_PASSWORD = "private-test-priv-password"
SYS_NAME = "1.3.6.1.2.1.1.5.0"
TEMP_LABEL_ROOT = "1.3.6.1.4.1.2021.13.16.2.1.2"
TEMP_VALUE_ROOT = "1.3.6.1.4.1.2021.13.16.2.1.3"
AFTER_TEMP_COLUMNS = "1.3.6.1.4.1.2021.16.1.0"
EXPECTED_SCALARS = {
    SYS_NAME, "1.3.6.1.2.1.1.1.0", "1.3.6.1.2.1.25.1.1.0",
    "1.3.6.1.4.1.2021.11.50.0", "1.3.6.1.4.1.2021.11.51.0",
    "1.3.6.1.4.1.2021.11.52.0", "1.3.6.1.4.1.2021.11.53.0",
    "1.3.6.1.4.1.2021.11.54.0",
    "1.3.6.1.4.1.2021.4.3.0", "1.3.6.1.4.1.2021.4.4.0",
    "1.3.6.1.4.1.2021.4.5.0", "1.3.6.1.4.1.2021.4.6.0",
    "1.3.6.1.4.1.2021.4.14.0", "1.3.6.1.4.1.2021.4.15.0",
}
EXPECTED_ROOTS = {
    "1.3.6.1.4.1.2021.10.1.3", "1.3.6.1.2.1.25.3.3.1.2",
    "1.3.6.1.2.1.25.2.3.1.2", "1.3.6.1.2.1.25.2.3.1.3",
    "1.3.6.1.2.1.25.2.3.1.4", "1.3.6.1.2.1.25.2.3.1.5",
    "1.3.6.1.2.1.25.2.3.1.6", "1.3.6.1.2.1.31.1.1.1.1",
    "1.3.6.1.2.1.31.1.1.1.6", "1.3.6.1.2.1.31.1.1.1.10",
    "1.3.6.1.4.1.2021.13.16.2.1.2", "1.3.6.1.4.1.2021.13.16.2.1.3",
}


def _reply(*bindings, indication=None, status=0):
    return indication, status, 0, bindings


def _observe(engine, engine_id, report_oid=None):
    point = "rfc3412.prepareDataElements:response"
    variables = {"securityEngineId": OctetString(engine_id)}
    if report_oid is not None:
        point = "rfc3412.prepareDataElements:internal"
        pdu = ReportPDU()
        v2c.apiPDU.set_defaults(pdu)
        v2c.apiPDU.set_varbinds(pdu, [(ObjectName(report_oid), Counter32(1))])
        variables["pdu"] = pdu
    engine.observer.store_execution_context(engine, point, variables)
    engine.observer.clear_execution_context(engine, point)


@pytest.fixture
def agent(monkeypatch):
    """Fake the asyncio commands while retaining real engine and LCD types."""
    class Agent:
        def __init__(self):
            self.get_calls = []
            self.bulk_calls = []
            self.values = {SYS_NAME: OctetString("agent")}
            self.get_hook = None
            self.bulk_hook = None

        def oids(self, engine, objects):
            bindings = CommandGeneratorVarBinds().make_varbinds(engine.cache, objects)
            return tuple(str(oid) for oid, _ in bindings)

        async def get(self, engine, auth, target, context, *objects, lookupMib):
            assert not lookupMib
            oids = self.oids(engine, objects)
            self.get_calls.append((engine, auth, target, oids))
            if self.get_hook:
                return await self.get_hook(engine, auth, oids)
            return _reply(*(
                (ObjectName(oid), self.values.get(oid, NoSuchInstance())) for oid in oids
            ))

        async def bulk(self, engine, auth, target, context, nonrepeaters, count, obj, *, lookupMib):
            assert not lookupMib
            assert nonrepeaters == 0
            oid, = self.oids(engine, (obj,))
            self.bulk_calls.append((oid, count))
            if self.bulk_hook:
                return await self.bulk_hook(oid, count)
            return _reply((ObjectName(oid), EndOfMibView()))

    fake = Agent()
    monkeypatch.setattr(poller.snmp, "get_cmd", fake.get)
    monkeypatch.setattr(poller.snmp, "bulk_cmd", fake.bulk)
    return fake


def _fetch(state, credentials=None, host=HOST, port=PORT):
    return poller.fetch_snmp_metrics(state, host, port, credentials or _keys())


def _keys():
    return poller.SnmpV3Keys(
        "test-user", "SHA", "AES-128", ENGINE_ID,
        b"private-test-key-one", b"private-test-iv!",
    )


async def _walk(root):
    return await poller._walk_column(
        poller.SnmpDeviceState(), poller._auth_data(_keys()), poller._transport(HOST, PORT), root
    )


def _create():
    return poller.create_v3_keys(
        HOST, PORT, "test-user", "SHA", AUTH_PASSWORD, "AES-128", PRIV_PASSWORD
    )


def test_failed_poll_preserves_last_good_baseline(agent, monkeypatch):
    state = poller.SnmpDeviceState()
    timestamps = iter((10, 30))
    monkeypatch.setattr(poller, "time", type("Clock", (), {"monotonic": lambda: next(timestamps)}))
    agent.values.update(dict(zip(poller._CPU, (100, 100, 100, 100, 100), strict=True)))
    assert asyncio.run(_fetch(state)) == {"hostname": "agent"}
    first = state.last_good_sample
    agent.values.clear()
    assert asyncio.run(_fetch(state)) == {"error": "no snmp data"}
    assert state.last_good_sample is first
    assert state.last_error == "no snmp data"
    agent.values[SYS_NAME] = "agent"
    agent.values.update(dict(zip(poller._CPU, (110, 110, 110, 160, 110), strict=True)))
    assert asyncio.run(_fetch(state))["cpu_percent"] == 40.0
    assert state.last_error is None


@pytest.mark.parametrize("changed", ["credentials", "port"])
def test_poll_resets_after_settings_change(agent, changed):
    state = poller.SnmpDeviceState()
    agent.values.update(dict(zip(poller._CPU, (100, 100, 100, 100, 100), strict=True)))
    asyncio.run(_fetch(state))
    first_engine = state.engine
    new_settings = (
        {"credentials": replace(_keys(), auth_key=b"x" * 20)}
        if changed == "credentials" else {"port": 1161}
    )
    agent.values.update(dict(zip(poller._CPU, (110, 110, 110, 160, 110), strict=True)))
    assert "cpu_percent" not in asyncio.run(_fetch(state, **new_settings))
    assert state.engine is not first_engine
    agent.values.update(dict(zip(poller._CPU, (120, 120, 120, 220, 120), strict=True)))
    assert asyncio.run(_fetch(state, **new_settings))["cpu_percent"] == 40.0


@pytest.mark.parametrize(("oid", "value"), [
    (AFTER_TEMP_COLUMNS, 1),
    (TEMP_LABEL_ROOT, EndOfMibView()),
    (TEMP_LABEL_ROOT + ".1", Null()),
], ids=["outside-column", "end-of-view", "null"])
def test_missing_column_makes_only_one_single_item_request(agent, oid, value):
    async def missing_column(root, count):
        return _reply((ObjectName(oid), value))

    agent.bulk_hook = missing_column
    assert asyncio.run(_walk(TEMP_LABEL_ROOT)) == {}
    assert agent.bulk_calls == [(TEMP_LABEL_ROOT, 1)]


def test_poll_succeeds_when_bulk_at_missing_temperature_root_would_time_out(agent):
    async def temperature_reply(oid, count):
        if oid == TEMP_LABEL_ROOT and count > 1:
            return _reply(indication=errind.requestTimedOut)
        if oid in (TEMP_LABEL_ROOT, TEMP_VALUE_ROOT):
            return _reply((ObjectName(AFTER_TEMP_COLUMNS), 1))
        return _reply((ObjectName(oid), EndOfMibView()))

    agent.bulk_hook = temperature_reply
    assert asyncio.run(_fetch(poller.SnmpDeviceState())) == {"hostname": "agent"}
    assert [call for call in agent.bulk_calls if call[0] in (TEMP_LABEL_ROOT, TEMP_VALUE_ROOT)] == [
        (TEMP_LABEL_ROOT, 1), (TEMP_VALUE_ROOT, 1),
    ]


@pytest.mark.parametrize(
    "available_rows", [20, poller.SNMP_MAX_WALK_ROWS + 1], ids=["present", "row-cap"]
)
def test_present_column_walk_keeps_rows_and_batches_after_probe(agent, available_rows):
    bindings = [
        (ObjectName(f"{TEMP_LABEL_ROOT}.{index}"), index)
        for index in range(1, available_rows + 1)
    ]
    bindings.append((ObjectName(AFTER_TEMP_COLUMNS), 0))

    async def column_reply(oid, count):
        start = 0 if oid == TEMP_LABEL_ROOT else int(oid.rsplit(".", 1)[1])
        return _reply(*bindings[start:start + count])

    agent.bulk_hook = column_reply
    cap = poller.SNMP_MAX_WALK_ROWS
    assert asyncio.run(_walk(TEMP_LABEL_ROOT)) == {
        str(index): index for index in range(1, min(available_rows, cap) + 1)
    }
    assert agent.bulk_calls == [(TEMP_LABEL_ROOT, 1)] + [
        (f"{TEMP_LABEL_ROOT}.{index}", min(16, cap - index))
        for index in range(1, min(available_rows + 1, cap), 16)
    ]


def test_walk_stops_at_column_boundary_and_row_cap(agent, monkeypatch):
    monkeypatch.setattr(poller, "SNMP_MAX_WALK_ROWS", 17)
    load = "1.3.6.1.4.1.2021.10.1.3"

    async def rows(oid, count):
        if oid == load or oid.startswith(load + "."):
            start = 1 if oid == load else int(oid.rsplit(".", 1)[1]) + 1
            return _reply(*(
                (ObjectName(f"{load}.{index}"), OctetString("1.00"))
                for index in range(start, start + count)
            ))
        return _reply((ObjectName(oid + "0.1"), 1))

    agent.bulk_hook = rows
    values = asyncio.run(_fetch(poller.SnmpDeviceState()))
    assert values == {"hostname": "agent", "load1": 1.0, "load5": 1.0, "load15": 1.0}
    assert [(oid, count) for oid, count in agent.bulk_calls if oid.startswith(load)] == [
        (load, 1), (load + ".1", 16),
    ]
    assert len(agent.bulk_calls) == len(EXPECTED_ROOTS) + 1


def test_requests_use_only_approved_scalars_and_columns(agent):
    assert asyncio.run(_fetch(poller.SnmpDeviceState())) == {"hostname": "agent"}
    _, auth, target, oids = agent.get_calls[0]
    assert len(agent.get_calls) == 1
    assert len(oids) == len(EXPECTED_SCALARS)
    assert set(oids) == EXPECTED_SCALARS
    assert {oid for oid, _ in agent.bulk_calls} == EXPECTED_ROOTS
    assert len(agent.bulk_calls) == len(EXPECTED_ROOTS)
    assert not any(oid.startswith("1.3.6.1.4.1.6574.1.5") for oid in (*oids, *EXPECTED_ROOTS))
    assert auth.message_processing_model == 3
    assert auth.security_level == "authPriv"
    assert target.transport_address == (HOST, PORT)
    assert target.timeout == 2
    assert target.retries == 1


@pytest.mark.parametrize("category", ["invalid host", "blocked literal", "blocked DNS", "dns", "dns timeout"])
def test_target_errors_send_no_request(agent, monkeypatch, category):
    async def run():
        async def resolve(host, port, *, type):
            assert category not in ("invalid host", "blocked literal")
            assert type == socket.SOCK_DGRAM
            if category == "dns timeout":
                await asyncio.Future()
            if category == "dns":
                raise socket.gaierror()
            return [(socket.AF_INET, type, 0, "", ("127.0.0.1", port))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        monkeypatch.setattr(poller, "SNMP_FETCH_DEADLINE", 0.02)
        host = {"invalid host": "bad host", "blocked literal": "127.0.0.1"}.get(category, "agent")
        state = poller.SnmpDeviceState()
        result = await _fetch(state, host=host)
        expected = "blocked" if category.startswith("blocked") else category
        assert result == {"error": expected}
        assert state.last_error == expected
        assert not agent.get_calls and not agent.bulk_calls

    asyncio.run(run())


def test_dns_checks_candidates_once_and_uses_the_resolved_ipv6_address(agent, monkeypatch):
    async def run():
        lookups = []

        async def resolve(host, port, *, type):
            lookups.append((host, port, type))
            return [
                (socket.AF_INET, type, 0, "", ("127.0.0.1", port)),
                (socket.AF_INET6, type, 0, "", ("fd00::1", port, 0, 0)),
            ]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        assert await _fetch(poller.SnmpDeviceState(), host="agent") == {"hostname": "agent"}
        assert lookups == [("agent", PORT, socket.SOCK_DGRAM)]
        target = agent.get_calls[0][2]
        assert isinstance(target, poller.snmp.Udp6TransportTarget)
        assert target.transport_address == ("fd00::1", PORT)

    asyncio.run(run())


@pytest.mark.parametrize(("failure", "category"), [
    (errind.requestTimedOut, "timeout"),
    (errind.wrongDigest, "auth failed"),
    (errind.unknownUserName, "auth failed"),
    (StatusInformation(), "failed"),
    (RuntimeError(AUTH_PASSWORD), "failed"),
])
def test_request_failures_have_fixed_categories_and_discard_engine(agent, failure, category):
    async def refuse(*args):
        if isinstance(failure, errind.ErrorIndication):
            return _reply(indication=failure)
        raise failure

    state = poller.SnmpDeviceState()
    agent.get_hook = refuse
    assert asyncio.run(_fetch(state)) == {"error": category}
    assert state._engine is None
    assert state.engine is not agent.get_calls[0][0]


@pytest.mark.parametrize("report_oid", [None, "1.3.6.1.6.3.15.1.1.4.0"])
def test_engine_id_mismatch_precedes_library_error(agent, report_oid):
    async def changed(engine, auth, oids):
        _observe(engine, ENGINE_ID + b"\x01", report_oid)
        _observe(engine, ENGINE_ID)
        return _reply(indication=errind.unknownSecurityName)

    agent.get_hook = changed
    state = poller.SnmpDeviceState()
    assert asyncio.run(_fetch(state, _keys())) == {"error": "engine id changed"}
    assert state._engine is None


def test_unexpected_report_discards_engine_even_if_library_recovers(agent):
    async def report(engine, auth, oids):
        _observe(engine, ENGINE_ID, "1.3.6.1.6.3.15.1.1.2.0")
        return _reply((ObjectName(SYS_NAME), "agent"))

    agent.get_hook = report
    state = poller.SnmpDeviceState()
    assert asyncio.run(_fetch(state, _keys())) == {"error": "bad response"}
    assert state._engine is None


def test_overall_deadline_discards_engine(agent, monkeypatch):
    async def hang(*args):
        await asyncio.Future()

    async def run():
        state = poller.SnmpDeviceState()
        result = await asyncio.wait_for(_fetch(state), timeout=1)
        assert result == {"error": "timeout"}
        assert state._engine is None

    agent.bulk_hook = hang
    monkeypatch.setattr(poller, "SNMP_FETCH_DEADLINE", 0.02)
    asyncio.run(run())


def test_cancellation_discards_engine_without_updating_the_baseline(agent):
    async def run():
        started = asyncio.Event()

        async def hang(*args):
            started.set()
            await asyncio.Future()

        state = poller.SnmpDeviceState()
        await _fetch(state)
        previous = state.last_good_sample
        agent.bulk_hook = hang
        task = asyncio.create_task(_fetch(state))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state.last_good_sample is previous
        assert state.last_error is None
        assert state._engine is None

    asyncio.run(run())


def _key_exchange(agent, *, refuse=False):
    async def exchange(engine, auth, oids):
        if not oids:
            assert auth.userName == "test-user"
            assert auth.authentication_protocol == poller.snmp.usmNoAuthProtocol
            _observe(engine, ENGINE_ID, "1.3.6.1.6.3.15.1.1.4.0")
            await asyncio.Future()
        assert oids == (SYS_NAME,)
        assert auth.security_level == "authPriv"
        _observe(engine, ENGINE_ID, "1.3.6.1.6.3.15.1.1.4.0")
        if refuse:
            return _reply(indication=errind.wrongDigest)
        _observe(engine, ENGINE_ID)
        return _reply((ObjectName(SYS_NAME), "agent"))

    agent.get_hook = exchange


def test_key_creation_discovers_and_proves_on_separate_engines(agent, monkeypatch):
    state = poller.SnmpDeviceState()
    monkeypatch.setattr(poller, "SnmpDeviceState", lambda: state)
    _key_exchange(agent)
    keys = asyncio.run(_create())
    assert isinstance(keys, poller.SnmpV3Keys)
    assert keys.engine_id == ENGINE_ID
    expected = poller.make_localized_keys("SHA", "AES-128", AUTH_PASSWORD, PRIV_PASSWORD, ENGINE_ID)
    assert (keys.auth_key, keys.priv_key) == expected
    discovery, proof = agent.get_calls
    assert discovery[0] is not proof[0]
    # pysnmp refuses an empty username before sending, so the probe carries
    # the real one, with no keys.
    probe = discovery[1]
    assert str(probe.userName) == "test-user"
    assert probe.authentication_protocol == poller.snmp.usmNoAuthProtocol
    assert probe.privacy_protocol == poller.snmp.usmNoPrivProtocol
    auth = proof[1]
    assert auth.authKeyType == auth.privKeyType == poller.snmp.USM_KEY_TYPE_LOCALIZED
    assert bytes(auth.securityEngineId) == ENGINE_ID
    assert (bytes(auth.authentication_key), bytes(auth.privacy_key)) == expected
    assert state._engine is None
    for password in (AUTH_PASSWORD, PRIV_PASSWORD):
        assert password not in repr(vars(keys))
        assert password not in repr(vars(state))
        assert password not in repr(vars(discovery[1]))
        assert password not in repr(vars(proof[1]))


def test_key_creation_returns_fixed_error_if_proof_is_refused(agent):
    _key_exchange(agent, refuse=True)
    assert asyncio.run(_create()) == "auth failed"


def test_errors_results_and_debug_logs_do_not_expose_credentials(agent, caplog):
    caplog.set_level(logging.DEBUG)
    keys = _keys()
    secret_strings = (
        AUTH_PASSWORD, PRIV_PASSWORD, keys.username,
        keys.auth_key.decode(), keys.priv_key.decode(),
        keys.auth_key.hex(), keys.priv_key.hex(),
    )

    async def fail(*_args):
        raise RuntimeError(" ".join(secret_strings))

    agent.get_hook = fail
    results = [
        asyncio.run(_fetch(poller.SnmpDeviceState(), keys)),
        asyncio.run(_create()),
    ]
    assert results == [{"error": "failed"}, "failed"]
    agent.get_hook = None
    results.append(asyncio.run(_fetch(poller.SnmpDeviceState(), keys)))
    assert results[-1] == {"hostname": "agent"}
    _key_exchange(agent)
    assert isinstance(asyncio.run(_create()), poller.SnmpV3Keys)
    _key_exchange(agent, refuse=True)
    results.append(asyncio.run(_create()))
    for secret in secret_strings:
        assert secret not in repr(results)
        assert secret not in caplog.text


def test_poller_never_enables_pysnmp_debug():
    source = Path(poller.__file__).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert not any(alias.name.startswith("pysnmp.debug") for alias in node.names)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("pysnmp"):
            assert not node.module.startswith("pysnmp.debug")
            assert not any(alias.name == "debug" for alias in node.names)
        if isinstance(node, ast.Call):
            assert getattr(node.func, "attr", None) != "setLogger"
            assert getattr(node.func, "id", None) != "setLogger"


@pytest.fixture
def debug_lines(monkeypatch):
    lines = []
    monkeypatch.setattr(debug_log, "_debug_write", lines.append)
    return lines


def _proof_failure(agent, *, report_index=None, indication=None, status=0, exception=None):
    _key_exchange(agent)
    discover = agent.get_hook

    async def exchange(engine, auth, oids):
        if not oids:
            return await discover(engine, auth, oids)
        if report_index is not None:
            _observe(engine, ENGINE_ID, f"1.3.6.1.6.3.15.1.1.{report_index}.0")
        if exception is not None:
            raise exception
        return _reply(indication=indication, status=status)

    agent.get_hook = exchange


@pytest.mark.parametrize(("index", "category", "name"), [
    (3, "auth failed", "usmStatsUnknownUserNames"),
    (5, "auth failed", "usmStatsWrongDigests"),
    (6, "auth failed", "usmStatsDecryptionErrors"),
    (1, "bad response", "usmStatsUnsupportedSecLevels"),
])
def test_login_check_logs_report_reason(agent, debug_lines, index, category, name):
    _proof_failure(agent, report_index=index, indication=errind.wrongDigest)
    assert asyncio.run(_create()) == category
    assert debug_lines == [f"SNMP LOGIN CHECK {HOST}:{PORT} → {category} ({name} report)"]


@pytest.mark.parametrize(("status", "category", "detail"), [
    (6, "auth failed", "noAccess"),
    (16, "auth failed", "authorizationError"),
    (5, "bad response", "error status 5"),
])
def test_login_check_logs_error_status(agent, debug_lines, status, category, detail):
    _proof_failure(agent, status=status)
    assert asyncio.run(_create()) == category
    assert debug_lines == [f"SNMP LOGIN CHECK {HOST}:{PORT} → {category} ({detail})"]


def test_login_check_logs_indication_class(agent, debug_lines):
    _proof_failure(agent, indication=errind.wrongDigest)
    assert asyncio.run(_create()) == "auth failed"
    assert debug_lines == [f"SNMP LOGIN CHECK {HOST}:{PORT} → auth failed (WrongDigest)"]


def test_login_check_logs_exception_class_only(agent, debug_lines):
    _proof_failure(agent, exception=RuntimeError(AUTH_PASSWORD))
    assert asyncio.run(_create()) == "failed"
    assert debug_lines == [f"SNMP LOGIN CHECK {HOST}:{PORT} → failed (RuntimeError)"]
    assert AUTH_PASSWORD not in debug_lines[0]


def test_login_check_logs_category_without_detail(agent, debug_lines):
    host = "127.0.0.1"
    result = asyncio.run(poller.create_v3_keys(
        host, PORT, "test-user", "SHA", AUTH_PASSWORD, "AES-128", PRIV_PASSWORD,
    ))
    assert result == "blocked"
    assert debug_lines == [f"SNMP LOGIN CHECK {host}:{PORT} → blocked"]
    assert not agent.get_calls and not agent.bulk_calls


def test_login_check_does_not_echo_invalid_host(agent, debug_lines):
    host = "10.0.0.20\nSNMP LOGIN CHECK forged"
    result = asyncio.run(poller.create_v3_keys(
        host, PORT, "test-user", "SHA", AUTH_PASSWORD, "AES-128", PRIV_PASSWORD,
    ))
    assert result == "invalid host"
    assert debug_lines == [f"SNMP LOGIN CHECK (invalid host):{PORT} → invalid host"]


def test_login_check_success_logs_nothing(agent, debug_lines):
    _key_exchange(agent)
    assert isinstance(asyncio.run(_create()), poller.SnmpV3Keys)
    assert not any(line.startswith("SNMP LOGIN CHECK ") for line in debug_lines)


def test_poll_records_error_detail(agent):
    state = poller.SnmpDeviceState()
    _proof_failure(agent, report_index=5, indication=errind.wrongDigest)
    assert asyncio.run(_fetch(state)) == {"error": "auth failed"}
    assert state.last_error_detail == "usmStatsWrongDigests report"
    agent.get_hook = None
    assert asyncio.run(_fetch(state)) == {"hostname": "agent"}
    assert state.last_error_detail is None


def test_detail_logs_never_expose_credentials(agent, monkeypatch, debug_lines):
    keys = _keys()
    monkeypatch.setattr(poller, "make_localized_keys", lambda *_: (keys.auth_key, keys.priv_key))
    secret_strings = (
        AUTH_PASSWORD, PRIV_PASSWORD, keys.username,
        keys.auth_key.decode(), keys.priv_key.decode(),
        keys.auth_key.hex(), keys.priv_key.hex(),
    )
    failures = [
        *({"report_index": index, "indication": errind.wrongDigest} for index in (3, 5, 6, 1)),
        *({"status": status} for status in (6, 16, 5)),
        {"indication": errind.wrongDigest},
        {"exception": RuntimeError(" ".join((*secret_strings, repr(keys.auth_key), repr(keys.priv_key))))},
    ]
    for failure in failures:
        _proof_failure(agent, **failure)
        assert isinstance(asyncio.run(_create()), str)
    assert len(debug_lines) == len(failures)
    for line in debug_lines:
        assert all(secret not in line for secret in secret_strings)
        assert all(key not in line.encode() for key in (keys.auth_key, keys.priv_key))
