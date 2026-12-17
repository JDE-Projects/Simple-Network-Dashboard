"""Exercise per-source scheduling and delivery without network calls."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from simple_network_dashboard import config, debug_log, snmp_credentials, snmp_poller
from simple_network_dashboard.metrics_scheduler import MetricsScheduler
from simple_network_dashboard.ws_manager import _WSManager

NE = ("dev", "node_exporter")
SNMP = ("dev", "snmp")


def device(did="dev", **overrides):
    return {"id": did, "host": did, "node_exporter": True,
            "snmp": {"enabled": True, "port": 161}, **overrides}


class Harness:
    def __init__(self, devices=None, *, node=None, snmp=None, state=None):
        self.devices = {d["id"]: d for d in ([device()] if devices is None else devices)}
        self.manager = _WSManager()
        self.now = 100.0
        self.calls = []
        self.frames = []
        self.store = SimpleNamespace(keys=object(), available=True,
                                     matching_keys=lambda _: self.store.keys)
        self.scheduler = MetricsScheduler(
            self.manager, lambda: self.devices, lambda: self.store, node or self.node,
            fetch_snmp=snmp or self.snmp, make_snmp_state=state or self.make_state,
            clock=lambda: self.now,
        )

    async def node(self, host, port, previous):
        self.calls.append(("node_exporter", host, port, self.now))
        return {"cpu_percent": 5.0, "_raw": 17}

    async def snmp(self, state, host, port, keys):
        self.calls.append(("snmp", host, port, self.now))
        return {"ram": 3}

    @staticmethod
    def make_state():
        return SimpleNamespace(discard_engine=lambda: None)

    async def record(self, socket, frame, still_current):
        self.frames.append((socket, frame, still_current))

    def select(self, pair=NE, socket=None):
        socket = object() if socket is None else socket
        self.manager.set_selected_device(socket, *pair)
        return socket

    async def tick(self, advance=0):
        self.now += advance
        self.scheduler._schedule()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    @asynccontextmanager
    async def running(self, *, background=False):
        self.manager.send_to = self.record
        await self.scheduler.settings_changed()
        task = asyncio.create_task(self.scheduler.run()) if background else None
        try:
            yield self
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await self.scheduler.close()


def test_node_exporter_pair_polls_every_metrics_interval():
    async def exercise():
        async with Harness().running() as h:
            h.select(NE)
            await h.tick()
            await h.tick(config.METRICS_INTERVAL - 0.25)
            assert len(h.calls) == 1
            await h.tick(0.25)
            assert h.calls[1][3] - h.calls[0][3] == config.METRICS_INTERVAL
    asyncio.run(exercise())


def test_snmp_pair_polls_every_snmp_interval():
    async def exercise():
        async with Harness().running() as h:
            h.select(SNMP)
            await h.tick()
            await h.tick(config.SNMP_INTERVAL - 0.25)
            assert len(h.calls) == 1
            await h.tick(0.25)
            assert h.calls[1][3] - h.calls[0][3] == config.SNMP_INTERVAL
    asyncio.run(exercise())


def test_next_attempt_timed_from_attempt_start():
    async def exercise():
        starts = []
        release = asyncio.Event()

        async def fetch(*_):
            starts.append(h.now)
            await release.wait()
            return {}

        async with Harness(node=fetch).running() as h:
            h.select()
            await h.tick()
            await h.tick(1.5)
            release.set()
            await h.tick()
            await h.tick(config.METRICS_INTERVAL - 1.5)
            assert starts == [100, 100 + config.METRICS_INTERVAL]
    asyncio.run(exercise())


def test_one_fetch_in_flight_per_pair():
    async def exercise():
        starts = []

        async def fetch(*_):
            starts.append(h.now)
            await asyncio.Event().wait()

        async with Harness(node=fetch).running() as h:
            h.select()
            await h.tick()
            await h.tick(3 * config.METRICS_INTERVAL)
            assert starts == [100]
    asyncio.run(exercise())


def test_shared_cap_limits_concurrent_fetches():
    async def exercise():
        active = set()
        starts = []
        release = asyncio.Event()

        async def fetch(source, host):
            pair = host, source
            active.add(pair)
            starts.append(pair)
            try:
                assert len(active) <= 8
                if len(starts) <= 8:
                    await release.wait()
                return {}
            finally:
                active.remove(pair)

        async def node(host, *_):
            return await fetch("node_exporter", host)

        async def snmp(state, host, *_):
            return await fetch("snmp", host)

        async with Harness([device(str(i)) for i in range(6)], node=node, snmp=snmp).running() as h:
            for did in h.devices:
                h.select((did, "node_exporter"))
                h.select((did, "snmp"))
            await h.tick()
            assert len(active) == len(starts) == 8
            assert {pair[1] for pair in active} == {"node_exporter", "snmp"}
            release.set()
            await h.tick()
            await h.tick()
            assert len(starts) == 12
            assert len(h.frames) == 12 and all(not frame["data"] for _, frame, _ in h.frames)
    asyncio.run(exercise())


def test_oldest_due_pair_starts_first_when_slots_free(monkeypatch):
    monkeypatch.setattr(config, "METRICS_MAX_CONCURRENT_FETCHES", 1)

    async def exercise():
        started = []
        release = asyncio.Event()

        async def fetch(host, *_):
            started.append(host)
            if host == "blocking":
                await release.wait()
            return {}

        ids = ["blocking", "z-older", "a-newer"]
        async with Harness([device(did) for did in ids], node=fetch).running() as h:
            h.select(("blocking", NE[1]))
            await h.tick()
            h.select(("z-older", NE[1]))
            await h.tick(0.25)
            h.select(("a-newer", NE[1]))
            await h.tick(0.25)
            assert started == ["blocking"]
            release.set()
            await h.tick()
            await h.tick()
            assert started == ["blocking", "z-older"]
    asyncio.run(exercise())


def test_new_selection_polls_immediately():
    async def exercise():
        started = asyncio.Event()

        async def fetch(*_):
            started.set()
            return {}

        async with Harness(node=fetch).running(background=True) as h:
            await asyncio.sleep(0)
            assert not started.is_set()
            h.select()
            await asyncio.wait_for(started.wait(), 0.5)
    asyncio.run(exercise())


def test_reselect_within_two_seconds_does_not_repoll():
    async def exercise():
        async with Harness().running() as h:
            viewer = h.select(SNMP)
            await h.tick()
            h.manager.set_selected_device(viewer, None)
            h.now += config.METRICS_RESELECT_MIN_SECONDS - 0.5
            h.select(SNMP, viewer)
            await h.tick()
            assert len(h.calls) == 1
            await h.tick(config.SNMP_INTERVAL - (config.METRICS_RESELECT_MIN_SECONDS - 0.5))
            assert len(h.calls) == 2
            h.manager.drop(viewer)
            await h.tick(config.METRICS_RESELECT_MIN_SECONDS)
            h.select(SNMP)
            await h.tick()
            assert len(h.calls) == 3
    asyncio.run(exercise())


def test_second_viewer_gets_cache_without_new_poll():
    async def exercise():
        async with Harness().running() as h:
            first = h.select(SNMP)
            await h.tick()
            h.now += config.METRICS_RESELECT_MIN_SECONDS + 1
            second = h.select(SNMP)
            await h.scheduler.send_cached(second)
            assert [(ws, frame) for ws, frame, _ in h.frames] == [
                (first, h.frames[0][1]), (second, h.frames[0][1]),
            ]
            await h.tick()
            assert len(h.calls) == 1
            assert len(h.frames) == 2
            await h.tick(config.SNMP_INTERVAL - (config.METRICS_RESELECT_MIN_SECONDS + 1))
            assert len(h.calls) == 2
            assert len(h.frames) == 4
    asyncio.run(exercise())


def test_snmp_failure_log_includes_detail(monkeypatch):
    lines = []
    monkeypatch.setattr(debug_log, "_debug_write", lines.append)
    detail = "usmStatsWrongDigests report"

    async def node(*_):
        return {"error": "timeout"}

    async def snmp(state, *_):
        state.last_error = "auth failed"
        state.last_error_detail = detail
        return {"error": "auth failed"}

    async def exercise():
        async with Harness(node=node, snmp=snmp).running() as h:
            h.select(NE)
            h.select(SNMP)
            await h.tick()
            assert lines == [
                "METRICS [dev] node_exporter dev:9100 → timeout",
                f"METRICS [dev] snmp dev:161 → auth failed ({detail})",
            ]
            lines.clear()
            await h.tick(5 * 60)
            repeat = "(repeated 2 times in the last 5 minutes)"
            assert lines == [
                f"METRICS [dev] node_exporter dev:9100 → still failing: timeout {repeat}",
                f"METRICS [dev] snmp dev:161 → still failing: auth failed ({detail}) {repeat}",
            ]

    asyncio.run(exercise())


def test_snmp_failure_log_ignores_detail_from_another_failure(monkeypatch):
    lines = []
    monkeypatch.setattr(debug_log, "_debug_write", lines.append)

    async def snmp(state, *_):
        state.last_error = "auth failed"
        state.last_error_detail = "usmStatsWrongDigests report"
        return {"error": "failed (RuntimeError)"}

    async def exercise():
        async with Harness(snmp=snmp).running() as h:
            h.select(SNMP)
            await h.tick()
            assert lines == ["METRICS [dev] snmp dev:161 → failed (RuntimeError)"]

    asyncio.run(exercise())


def _check_host_change(return_to_old_host, monkeypatch):
    lines = []
    monkeypatch.setattr(debug_log, "_debug_write", lines.append)

    async def exercise():
        release = asyncio.Event()

        async def fetch(*_):
            await release.wait()
            return {"error": "obsolete result"}

        async with Harness(node=fetch).running() as h:
            viewer = h.select()
            await h.tick()
            h.devices["dev"] = device(host="new-host")
            await h.scheduler.settings_changed()
            if return_to_old_host:
                h.devices["dev"] = device()
                await h.scheduler.settings_changed()
            release.set()
            await h.tick()
            await h.scheduler.send_cached(viewer)
            assert h.scheduler._pairs[NE].result is None
            assert not h.frames and not lines
    asyncio.run(exercise())


def test_settings_change_drops_late_result(monkeypatch):
    _check_host_change(False, monkeypatch)


def test_host_change_back_does_not_revive_old_result(monkeypatch):
    _check_host_change(True, monkeypatch)


def test_settings_change_clears_cache_and_baseline():
    async def exercise():
        previous = []

        async def fetch(host, port, prev):
            previous.append((port, prev))
            return {"_old": 1}

        async with Harness(node=fetch).running() as h:
            viewer = h.select()
            await h.tick()
            await h.tick(config.METRICS_INTERVAL)
            assert previous == [(9100, None), (9100, {"_old": 1})]
            h.devices["dev"] = device(metrics_port=9101)
            await h.scheduler.settings_changed()
            await h.scheduler.send_cached(viewer)
            assert len(h.frames) == 2
            await h.tick(config.METRICS_INTERVAL)
            assert previous[-1] == (9101, None)
    asyncio.run(exercise())


def test_settings_change_polls_again_at_once():
    async def exercise():
        async with Harness().running() as h:
            h.select(SNMP)
            await h.tick()
            assert [call[0] for call in h.calls] == ["snmp"]
            h.devices["dev"] = device(snmp={"enabled": True, "port": 1161})
            await h.scheduler.settings_changed()
            await h.tick()
            assert h.calls[-1][:3] == ("snmp", "dev", 1161)
            assert len(h.calls) == 2
    asyncio.run(exercise())


def test_queued_frame_dropped_after_settings_change():
    class Socket:
        def __init__(self):
            self.frames = []
            self.barrier = asyncio.Event()

        async def accept(self):
            pass

        async def send_text(self, raw):
            frame = json.loads(raw)
            self.frames.append(frame["type"])
            if frame["type"] == "barrier":
                self.barrier.set()

    async def exercise():
        async with Harness().running() as h:
            sock = Socket()
            h.manager.send_to = _WSManager.send_to.__get__(h.manager)
            await h.manager.connect(sock)
            try:
                h.select(socket=sock)
                await h.tick()
                assert len(h.manager._states[sock].queue) == 1
                h.devices["dev"] = device(metrics_port=9101)
                await h.scheduler.settings_changed()
                await h.manager.send_init(sock, {"type": "init"})
                await h.manager.send_to(sock, {"type": "barrier"})
                await asyncio.wait_for(sock.barrier.wait(), 1)
                assert sock.frames == ["init", "barrier"]
            finally:
                h.manager.drop(sock)
    asyncio.run(exercise())


def test_results_sent_only_to_matching_sockets():
    async def exercise():
        async with Harness().running() as h:
            a, b = h.select(NE), h.select(SNMP)
            await h.tick()
            assert {(socket, frame["source"]) for socket, frame, _ in h.frames} == {
                (a, "node_exporter"), (b, "snmp"),
            }
            assert len(h.frames) == 2
    asyncio.run(exercise())


def test_metrics_message_shape(monkeypatch):
    from simple_network_dashboard import metrics_scheduler

    monkeypatch.setattr(metrics_scheduler.time, "time", lambda: 1234.5)

    async def exercise():
        async with Harness().running() as h:
            h.select()
            await h.tick()
            assert h.frames[0][1] == {
                "type": "metrics", "device_id": "dev", "source": "node_exporter",
                "sampled_at": 1234.5, "stale": False, "data": {"cpu_percent": 5.0},
            }
            assert isinstance(h.frames[0][1]["sampled_at"], float)
    asyncio.run(exercise())


@pytest.mark.parametrize(("pair", "interval"), [(NE, "METRICS_INTERVAL"), (SNMP, "SNMP_INTERVAL")])
def test_metrics_staleness_uses_source_interval(monkeypatch, pair, interval):
    from simple_network_dashboard import metrics_scheduler

    monkeypatch.setattr(config, "METRICS_INTERVAL", 2)
    monkeypatch.setattr(config, "SNMP_INTERVAL", 7)
    now = 1234.5
    monkeypatch.setattr(metrics_scheduler.time, "time", lambda: now)

    async def exercise():
        nonlocal now
        async with Harness().running() as h:
            viewer = h.select(pair)
            await h.tick()
            assert h.frames[-1][1]["stale"] is False
            now += 2 * getattr(config, interval)
            await h.scheduler.send_cached(viewer)
            assert h.frames[-1][1]["stale"] is False
            now += 0.25
            await h.scheduler.send_cached(viewer)
            assert h.frames[-1][1]["stale"] is True
            assert h.frames[-1][1]["sampled_at"] == 1234.5

    asyncio.run(exercise())


def test_missing_source_resolves_to_node_exporter_then_snmp():
    async def exercise():
        async with Harness().running() as h:
            h.manager.set_selected_device(object(), "dev")
            await h.tick()
            h.devices["dev"] = device(node_exporter=False)
            await h.scheduler.settings_changed()
            await h.tick()
            assert [frame["source"] for _, frame, _ in h.frames] == ["node_exporter", "snmp"]
    asyncio.run(exercise())


async def _missing_login(available, expected):
    fetches = []

    async def snmp(*_):
        fetches.append(True)

    h = Harness(snmp=snmp)
    h.store.keys = None
    h.store.available = available
    async with h.running():
        viewer = h.select(SNMP)
        await h.tick()
        await h.scheduler.send_cached(viewer)
        await h.tick(config.SNMP_INTERVAL - 1)
        assert not fetches
        assert [frame["data"] for _, frame, _ in h.frames] == [{"error": expected}] * 2
        await h.tick(1)
        assert len(h.frames) == 3 and not fetches


def test_snmp_without_saved_login_reports_error_without_network():
    asyncio.run(_missing_login(True, "snmp login not saved"))


def test_snmp_storage_problem_reports_distinct_error():
    asyncio.run(_missing_login(False, "snmp storage problem"))


def test_snmp_polling_resumes_after_login_file_recovers():
    async def exercise():
        h = Harness()
        h.store.available = False
        h.store.keys = None
        async with h.running():
            viewer = h.select(SNMP)
            await h.tick()
            assert not h.calls
            assert [(socket, frame["data"]) for socket, frame, _ in h.frames] == [
                (viewer, {"error": "snmp storage problem"}),
            ]

            h.store.available = True
            h.store.keys = object()
            await h.tick(config.SNMP_INTERVAL)
            assert h.calls == [("snmp", "dev", 161, h.now)]
            assert [(socket, frame["data"]) for socket, frame, _ in h.frames[1:]] == [
                (viewer, {"ram": 3}),
            ]
    asyncio.run(exercise())


def test_snmp_polling_reports_storage_problem_when_login_file_fails():
    async def exercise():
        async with Harness().running() as h:
            viewer = h.select(SNMP)
            await h.tick()
            assert h.calls == [("snmp", "dev", 161, h.now)]
            assert [frame["data"] for _, frame, _ in h.frames] == [{"ram": 3}]

            h.store.available = False
            h.store.keys = None
            await h.tick(config.SNMP_INTERVAL)
            assert len(h.calls) == 1
            assert [(socket, frame["data"]) for socket, frame, _ in h.frames[1:]] == [
                (viewer, {"error": "snmp storage problem"}),
            ]
    asyncio.run(exercise())


def test_snmp_polling_follows_keys_appearing_without_settings_change():
    async def exercise():
        h = Harness()
        h.store.keys = None
        async with h.running():
            h.select(SNMP)
            await h.tick()
            assert not h.calls
            assert [frame["data"] for _, frame, _ in h.frames] == [
                {"error": "snmp login not saved"},
            ]

            h.store.keys = object()
            await h.tick(config.SNMP_INTERVAL)
            assert h.calls == [("snmp", "dev", 161, h.now)]
    asyncio.run(exercise())


def test_snmp_login_file_failure_drops_in_flight_result_and_closes_engine():
    async def exercise():
        events = []

        def make_snmp_state():
            return SimpleNamespace(discard_engine=lambda: events.append("closed"))

        async def fetch(*_):
            events.append("started")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("returned")
                return {"ram": 99}

        async with Harness(snmp=fetch, state=make_snmp_state).running() as h:
            viewer = h.select(SNMP)
            await h.tick()
            assert events == ["started"]

            h.store.available = False
            h.store.keys = None
            await h.tick(config.SNMP_INTERVAL)
            assert events == ["started", "returned", "closed"]
            assert not h.frames

            await h.tick()
            assert [(socket, frame["data"]) for socket, frame, _ in h.frames] == [
                (viewer, {"error": "snmp storage problem"}),
            ]
    asyncio.run(exercise())


def test_credential_change_discards_snmp_state(monkeypatch):
    from simple_network_dashboard import main

    async def exercise():
        cleanup_started = asyncio.Event()
        allow_cleanup = asyncio.Event()
        events = []
        states = []
        keys = snmp_poller.SnmpV3Keys("viewer", "SHA-256", "AES-128", b"id", b"auth", b"priv")
        new_keys = snmp_poller.SnmpV3Keys("viewer", "SHA-256", "AES-128", b"id", b"new-auth", b"priv")

        def make_state():
            state = SimpleNamespace(discard_engine=lambda: events.append("closed"))
            states.append(state)
            return state

        async def fetch(state, host, port, login):
            events.append("started")
            if state is states[0]:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cleanup_started.set()
                    await allow_cleanup.wait()
                    events.append("finished")
                    raise
            assert login is new_keys
            return {}

        def replace_credentials(path, contents, replaced):
            replaced()

        monkeypatch.setattr(main.persistence, "_write_private_payload", replace_credentials)
        h = Harness(snmp=fetch, state=make_state)
        store = snmp_credentials.CredentialStore()
        assert store.set("dev", keys, "dev", 161)
        h.store = store
        async with h.running():
            h.select(SNMP)
            await h.tick()
            monkeypatch.setattr(main, "_snmp_store", store)
            monkeypatch.setattr(main, "_metrics_scheduler", h.scheduler)
            monkeypatch.setattr(main.runtime_state, "_devices_cache", list(h.devices.values()))
            monkeypatch.setattr(main.runtime_state, "_recovery_mode", False)

            def save(devices):
                main.runtime_state._devices_cache = devices
                h.devices = {device["id"]: device for device in devices}
                return True

            async def localize(*_):
                return new_keys

            monkeypatch.setattr(main.persistence, "_save", save)
            monkeypatch.setattr(main.ws_mgr, "broadcast", lambda _: asyncio.sleep(0))
            monkeypatch.setattr(snmp_poller, "create_v3_keys", localize)
            main.runtime_state._devices_cache[0]["username"] = "ssh-user"
            fields = {"id": "dev", "name": "Device", "host": "dev", "username": "ssh-user"}
            body = main.DeviceIn(**fields, snmp_login={
                "username": "viewer", "auth_protocol": "SHA-256", "auth_password": "example-auth",
                "priv_protocol": "AES-128", "priv_password": "example-priv",
            })
            request = Request({"type": "http"})
            saving = asyncio.create_task(main.upsert_device(body, request))
            try:
                await asyncio.wait_for(cleanup_started.wait(), 1)
                await h.tick(config.SNMP_INTERVAL)
                assert events == ["started"]
            finally:
                allow_cleanup.set()
            assert (await saving)["ok"]
            assert events == ["started", "finished", "closed"]
            await h.tick()
            assert events == ["started", "finished", "closed", "started"]
            assert len(states) == 2
            disabling = main.DeviceIn(**fields, snmp={"enabled": False})
            assert (await main.upsert_device(disabling, request))["ok"]
            assert events[-1] == "closed"
            assert not store.has_entry("dev")
    asyncio.run(exercise())


def test_device_delete_cancels_and_cleans_up(monkeypatch):
    from simple_network_dashboard import main

    async def exercise():
        cancelled, closed = [], []

        async def node(*_):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(NE)

        async def snmp(*_):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(SNMP)

        state = SimpleNamespace(discard_engine=lambda: closed.append(True))
        async with Harness(node=node, snmp=snmp, state=lambda: state).running() as h:
            h.select(NE)
            h.select(SNMP)
            await h.tick()
            monkeypatch.setattr(main, "ws_mgr", h.manager)
            monkeypatch.setattr(main, "_metrics_scheduler", h.scheduler)
            monkeypatch.setattr(main, "_snmp_store", snmp_credentials.CredentialStore())
            monkeypatch.setattr(main.runtime_state, "_devices_cache", list(h.devices.values()))
            monkeypatch.setattr(main.runtime_state, "_recovery_mode", False)
            monkeypatch.setattr(main.ssh_mgr, "disconnect", lambda *args, **kwargs: None)

            def live_delete(devices):
                h.devices.clear()
                main.runtime_state._devices_cache = devices
                return False  # Replacement reached live state before the backup failed.

            monkeypatch.setattr(main.persistence, "_save", live_delete)
            h.scheduler._pairs[NE].result = {"old": True}
            await main.delete_device("dev")
            assert set(cancelled) == {NE, SNMP} and closed == [True]
            assert not h.scheduler._pairs and not h.scheduler._running
            assert not h.scheduler._errors and not h.scheduler._snmp_states
            assert not h.manager._selections
    asyncio.run(exercise())


def test_shutdown_cancels_fetches_and_closes_engines():
    async def exercise():
        events = []

        async def node(*_):
            try:
                await asyncio.Event().wait()
            finally:
                events.append("cancelled node")

        async def snmp(state, host, *_):
            if host == "dev":
                try:
                    await asyncio.Event().wait()
                finally:
                    events.append("cancelled snmp")
            return {}

        def make_state():
            return SimpleNamespace(discard_engine=lambda: events.append("closed"))

        async with Harness([device(), device("idle")], node=node, snmp=snmp, state=make_state).running() as h:
            h.select(NE)
            h.select(SNMP)
            h.select(("idle", "snmp"))
            await h.tick()
            assert len(h.scheduler._running) == 2
        assert set(events) == {"cancelled node", "cancelled snmp", "closed"}
        assert events.count("closed") == 2
        assert events.index("cancelled snmp") < len(events) - 1
        assert not h.scheduler._running and not h.scheduler._snmp_states
    asyncio.run(exercise())


def test_scheduler_survives_unexpected_error_and_logs_once_per_streak(monkeypatch, capsys):
    monkeypatch.setattr(config, "METRICS_INTERVAL", 0.01)

    async def exercise():
        succeeded = asyncio.Event()

        async def node(*_):
            succeeded.set()
            return {}

        async with Harness(node=node).running(background=True) as h:
            schedule = h.scheduler._schedule
            failures = []

            def flaky_schedule():
                if len(failures) < 2:
                    failures.append(True)
                    raise TypeError("private diagnostic text")
                return schedule()

            monkeypatch.setattr(h.scheduler, "_schedule", flaky_schedule)
            h.select()
            await asyncio.wait_for(succeeded.wait(), 1)
            assert len(failures) == 2 and len(h.frames) == 1

    asyncio.run(exercise())
    output = capsys.readouterr().out
    assert output.count("metrics polling cycle failed") == 1
    assert "TypeError" in output and "private diagnostic text" not in output
    assert output.count("polling recovered") == 1
