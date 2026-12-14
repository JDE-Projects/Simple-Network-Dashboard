"""Tests for SNMP device state and target validation."""

import asyncio
import socket

from simple_network_dashboard.snmp_poller import SnmpDeviceState, _resolve_target


def test_device_engines_are_independent_and_discarded():
    first = SnmpDeviceState()
    second = SnmpDeviceState()
    old = first.engine
    assert first.engine is old
    assert second.engine is not old
    first.last_good_sample = {"counter": 1}
    first.last_error = "failed"
    first.discard_engine()
    assert first.engine is not old
    assert first.last_good_sample == {"counter": 1}
    assert first.last_error == "failed"


def test_target_literals_are_checked_without_dns(monkeypatch):
    async def run():
        def no_dns(*args, **kwargs):
            raise AssertionError("unexpected DNS lookup")
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", no_dns)
        assert await _resolve_target("bad host", 161) == (None, "invalid host")
        assert await _resolve_target("127.0.0.1", 161) == (None, "blocked")
        assert await _resolve_target("192.168.1.10", 161) == ("192.168.1.10", None)
    asyncio.run(run())


def test_target_dns_filters_candidates(monkeypatch):
    async def run():
        async def lookup(host, port, *, type):
            assert type == socket.SOCK_DGRAM
            return [(socket.AF_INET, type, 0, "", ("127.0.0.1", port)),
                    (socket.AF_INET, type, 0, "", ("192.168.1.10", port))]
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        assert await _resolve_target("device", 161) == ("192.168.1.10", None)
    asyncio.run(run())


def test_target_dns_failure_and_blocked(monkeypatch):
    async def run():
        async def blocked(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.0.1", 161))]
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", blocked)
        assert await _resolve_target("device", 161) == (None, "blocked")
        async def failed(*args, **kwargs):
            raise socket.gaierror()
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", failed)
        assert await _resolve_target("device", 161) == (None, "dns")
    asyncio.run(run())
