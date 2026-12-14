"""Integration coverage for independent fetches and result delivery."""

import asyncio
import functools

import httpx2
from test_metrics_scheduler import Harness, device

from simple_network_dashboard import config, debug_log, metrics_poller

DEVICES = [device("dev_a", host="10.0.0.4"), device("dev_b", host="10.0.0.5")]


def _select_both(h):
    for did in h.devices:
        h.select((did, "node_exporter"))


def test_scheduler_fetches_both_selected_devices_concurrently():
    async def exercise():
        started = set()
        release = asyncio.Event()

        async def fetch(host, port, previous):
            started.add((host, port))
            if len(started) == 2:
                release.set()
            await release.wait()
            return {"cpu_percent": 5.0, "_raw": "internal"}

        async with Harness(DEVICES, node=fetch).running() as h:
            _select_both(h)
            await h.tick()
            assert started == {("10.0.0.4", 9100), ("10.0.0.5", 9100)}
            assert {frame["device_id"] for _, frame, _ in h.frames} == {"dev_a", "dev_b"}
            assert all(frame["data"] == {"cpu_percent": 5.0} for _, frame, _ in h.frames)
    asyncio.run(exercise())


def test_scheduler_isolates_a_single_failed_fetch(monkeypatch):
    lines = []
    monkeypatch.setattr(debug_log, "_debug_write", lines.append)

    async def exercise():
        async def fetch(host, *_):
            if host == "10.0.0.4":
                raise RuntimeError("raw-fetch-error-marker")
            return {"cpu_percent": 5.0}

        async with Harness(DEVICES, node=fetch).running() as h:
            _select_both(h)
            await h.tick()
            results = {"dev_a": {"error": "failed (RuntimeError)"}, "dev_b": {"cpu_percent": 5.0}}
            assert {frame["device_id"]: frame["data"] for _, frame, _ in h.frames} == results
            assert {did: h.scheduler._pairs[(did, "node_exporter")].result for did in results} == results
            assert len(lines) == 1 and "raw-fetch-error-marker" not in lines[0]
    asyncio.run(exercise())


def test_scheduler_delivers_fast_result_before_slow_fetch_finishes():
    async def exercise():
        release_slow = asyncio.Event()

        async def fetch(host, *_):
            if host == "10.0.0.4":
                await release_slow.wait()
            return {"cpu_percent": 5.0}

        async with Harness(DEVICES, node=fetch).running() as h:
            _select_both(h)
            await h.tick()
            assert [frame["device_id"] for _, frame, _ in h.frames] == ["dev_b"]
            release_slow.set()
            await h.tick()
            assert [frame["device_id"] for _, frame, _ in h.frames] == ["dev_b", "dev_a"]
    asyncio.run(exercise())


def test_scheduler_limits_concurrent_fetches(monkeypatch):
    monkeypatch.setattr(config, "METRICS_MAX_CONCURRENT_FETCHES", 1)

    async def exercise():
        active = 0
        peak = 0

        async def fetch(*_):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return {"cpu_percent": 5.0}

        async with Harness(DEVICES, node=fetch).running() as h:
            _select_both(h)
            for _ in range(4):
                await h.tick()
            assert peak == 1
            assert len(h.frames) == 2
    asyncio.run(exercise())


def test_scheduler_does_nothing_when_no_devices_selected():
    async def exercise():
        async with Harness(DEVICES).running() as h:
            await h.tick()
            assert not h.calls and not h.frames
    asyncio.run(exercise())


def test_scheduler_skips_selected_id_missing_from_devices_cache():
    async def exercise():
        async with Harness(DEVICES).running() as h:
            h.select(("dev_a", "node_exporter"))
            h.select(("dev_missing", "node_exporter"))
            await h.tick()
            assert h.calls == [("node_exporter", "10.0.0.4", 9100, h.now)]
            assert [frame["device_id"] for _, frame, _ in h.frames] == ["dev_a"]
    asyncio.run(exercise())


def test_stalled_dns_lookup_does_not_hold_up_a_healthy_device(monkeypatch):
    monkeypatch.setattr(metrics_poller, "METRICS_FETCH_DEADLINE", 0.1)
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, text="node_load1 0.5\n"))
    monkeypatch.setattr(httpx2, "AsyncClient", functools.partial(httpx2.AsyncClient, transport=transport))

    async def fake_getaddrinfo(self, host, port, *args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "getaddrinfo", fake_getaddrinfo)

    async def exercise():
        devices = [device("dev_stuck", host="stuckhost"), device("dev_ok", host="10.0.0.5")]
        async with Harness(devices, node=metrics_poller.fetch_metrics).running() as h:
            _select_both(h)
            for advance in (0, config.METRICS_INTERVAL):
                await h.tick(advance)
                await asyncio.wait_for(asyncio.gather(*h.scheduler._running.values()), 1)
            ok = [frame for _, frame, _ in h.frames if frame["device_id"] == "dev_ok"]
            stuck = [frame for _, frame, _ in h.frames if frame["device_id"] == "dev_stuck"]
            assert len(ok) == 2 and all("error" not in frame["data"] for frame in ok)
            assert [frame["data"] for frame in stuck] == [{"error": "dns timeout"}] * 2
            assert [frame["device_id"] for _, frame, _ in h.frames] == ["dev_ok", "dev_stuck"] * 2
    asyncio.run(exercise())
