"""Metrics error repeat control for independently scheduled sources."""

import asyncio
from contextlib import asynccontextmanager

from test_metrics_scheduler import NE, SNMP, Harness, device

from simple_network_dashboard import debug_log, metrics_scheduler

TARGET = "METRICS [dev] node_exporter 10.0.0.4:9100"


@asynccontextmanager
async def _setup(monkeypatch):
    lines = []
    result = {}
    monkeypatch.setattr(debug_log, "_debug_write", lines.append)

    async def fetch(*_):
        return result.copy()

    async with Harness([device(host="10.0.0.4")], node=fetch, snmp=fetch).running() as h:
        socket = h.select()

        async def poll(error, advance=0):
            result.clear()
            if error is not None:
                result["error"] = error
            await h.tick(advance)

        yield h, socket, lines, poll


def test_first_error_is_logged_immediately(monkeypatch):
    async def exercise():
        async with _setup(monkeypatch) as (_, _, lines, poll):
            await poll("connection refused")
            assert lines == [f"{TARGET} → connection refused"]
    asyncio.run(exercise())


def test_identical_error_is_suppressed_before_window_elapses(monkeypatch):
    async def exercise():
        async with _setup(monkeypatch) as (_, _, lines, poll):
            await poll("connection refused")
            await poll("connection refused", 10)
            assert len(lines) == 1
    asyncio.run(exercise())


def test_summary_logged_after_five_minutes_and_window_resets(monkeypatch):
    async def exercise():
        async with _setup(monkeypatch) as (_, _, lines, poll):
            await poll("connection refused")
            await poll("connection refused", 60)
            await poll("connection refused", 60)
            await poll("connection refused", metrics_scheduler._METRICS_ERROR_SUMMARY_SECONDS)
            assert len(lines) == 2
            assert lines[1] == (
                f"{TARGET} → still failing: connection refused "
                "(repeated 4 times in the last 5 minutes)"
            )
            await poll("connection refused", 2)
            assert len(lines) == 2
    asyncio.run(exercise())


def test_recovery_logged_once_then_nothing_further(monkeypatch):
    async def exercise():
        async with _setup(monkeypatch) as (_, _, lines, poll):
            await poll("connection refused")
            await poll("connection refused", 10)
            await poll(None, 10)
            assert lines[-1] == f"{TARGET} → recovered after 2 failed polls"
            await poll(None, 10)
            assert len(lines) == 2
    asyncio.run(exercise())


def test_changed_error_string_is_logged_immediately_as_new(monkeypatch):
    async def exercise():
        async with _setup(monkeypatch) as (_, _, lines, poll):
            await poll("dns lookup failed")
            await poll("connection blocked", 10)
            assert lines == [
                f"{TARGET} → dns lookup failed",
                f"{TARGET} → connection blocked",
            ]
    asyncio.run(exercise())


def test_deselected_device_logs_fresh_first_error_on_return(monkeypatch):
    async def exercise():
        async with _setup(monkeypatch) as (h, socket, lines, poll):
            await poll("connection refused")
            h.manager.drop(socket)
            await poll(None, 10)
            assert len(lines) == 1 and NE not in h.scheduler._errors
            h.select()
            await poll("connection refused")
            assert lines == [f"{TARGET} → connection refused"] * 2
    asyncio.run(exercise())


def test_error_log_names_source_and_is_per_pair(monkeypatch):
    async def exercise():
        async with _setup(monkeypatch) as (h, _, lines, poll):
            h.select(SNMP)
            await poll("timeout")
            await poll("timeout", 10)
            assert lines == [f"{TARGET} → timeout", "METRICS [dev] snmp 10.0.0.4:161 → timeout"]
    asyncio.run(exercise())
