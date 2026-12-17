"""Schedule metrics fetches for the device and source pairs viewers select."""

import asyncio
import itertools
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from simple_network_dashboard import config, debug_log, snmp_credentials, snmp_poller
from simple_network_dashboard.ws_manager import (
    METRICS_SOURCES,
    MetricsPair,
    _WSManager,
    source_enabled,
)

_METRICS_ERROR_SUMMARY_SECONDS = 5 * 60


def _poll_interval(source: str) -> float:
    return config.METRICS_INTERVAL if source == "node_exporter" else config.SNMP_INTERVAL


@dataclass(frozen=True)
class _Settings:
    host: str
    port: int
    enabled: bool
    keys: snmp_poller.SnmpV3Keys | None = field(default=None, repr=False)
    storage_available: bool = True


@dataclass
class _PairState:
    settings: _Settings
    revision: int
    due: float = 0
    last_start: float = float("-inf")
    result: dict | None = None
    sampled_at: float = 0


class MetricsScheduler:
    def __init__(
        self,
        sockets: _WSManager,
        devices: Callable[[], dict[str, dict]],
        credentials: Callable[[], snmp_credentials.CredentialStore],
        fetch_node_exporter: Callable[[str, int, dict | None], Awaitable[dict]],
        *,
        fetch_snmp=snmp_poller.fetch_snmp_metrics,
        make_snmp_state=snmp_poller.SnmpDeviceState,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._sockets = sockets
        self._devices = devices
        self._credentials = credentials
        self._fetch_node_exporter = fetch_node_exporter
        self._fetch_snmp = fetch_snmp
        self._make_snmp_state = make_snmp_state
        self._clock = clock
        self._wake = asyncio.Event()
        self._revisions = itertools.count(1)
        self._pairs: dict[MetricsPair, _PairState] = {}
        self._selected: set[MetricsPair] = set()
        self._running: dict[MetricsPair, asyncio.Task] = {}
        self._retiring: set[MetricsPair] = set()
        self._snmp_states: dict[MetricsPair, snmp_poller.SnmpDeviceState] = {}
        self._errors: dict[MetricsPair, dict] = {}
        self._task_failure: str | None = None
        self._sockets.on_selection_change = self.selection_changed

    def _settings(self, device: dict, source: str) -> _Settings:
        enabled = source_enabled(device, source)
        if source == "node_exporter":
            return _Settings(device["host"], device.get("metrics_port", 9100), enabled)
        credentials = self._credentials()
        return _Settings(device["host"], device.get("snmp", {}).get("port", config.SNMP_DEFAULT_PORT),
                         enabled, credentials.matching_keys(device), credentials.available)

    async def settings_changed(self, credentials_changed_for: str | None = None):
        """Invalidate live changes before yielding, then wait for retired fetches."""
        devices = self._devices()
        for pair in self._pairs.keys() - {
            (did, source) for did in devices for source in METRICS_SOURCES
        }:
            del self._pairs[pair]
            self._errors.pop(pair, None)
            self._retire(pair)

        for did, device in devices.items():
            for source in METRICS_SOURCES:
                pair = did, source
                settings = self._settings(device, source)
                state = self._pairs.get(pair)
                if state is None:
                    self._pairs[pair] = _PairState(settings, next(self._revisions))
                elif state.settings != settings or pair == (credentials_changed_for, "snmp"):
                    self._refresh_pair(pair, state, settings)
        self.selection_changed()
        if self._retiring:
            tasks = [self._running[pair] for pair in self._retiring]
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))

    def _refresh_pair(self, pair, state, settings):
        state.settings = settings
        state.revision = next(self._revisions)
        state.result = None
        state.due = self._clock()
        self._errors.pop(pair, None)
        if pair[1] == "snmp":
            self._retire(pair)

    def selection_changed(self):
        selected = self._sockets.selected_pairs(self._devices())
        for pair in self._selected - selected:
            self._errors.pop(pair, None)
        now = self._clock()
        for pair in selected - self._selected:
            state = self._pairs.get(pair)
            if (state is not None and pair not in self._running
                    and now - state.last_start >= config.METRICS_RESELECT_MIN_SECONDS):
                state.due = now
        self._selected = selected
        self._wake.set()

    def _current(self, pair, revision):
        state = self._pairs.get(pair)
        device = self._devices().get(pair[0])
        return (state is not None and state.revision == revision and device is not None
                and state.settings == self._settings(device, pair[1]))

    async def send_cached(self, socket):
        pair = self._sockets.effective_pair(socket, self._devices())
        state = self._pairs.get(pair)
        if state is not None and state.result is not None:
            await self._send(socket, pair, state, state.revision)

    async def _send(self, socket, pair, state, revision):
        def still_current():
            return (self._current(pair, revision)
                    and self._sockets.effective_pair(socket, self._devices()) == pair)

        if still_current():
            await self._sockets.send_to(socket, {
                "type": "metrics", "device_id": pair[0], "source": pair[1],
                "sampled_at": state.sampled_at,
                "stale": time.time() - state.sampled_at > 2 * _poll_interval(pair[1]),
                "data": {key: value for key, value in state.result.items() if not key.startswith("_")},
            }, still_current=still_current)

    def _schedule(self):
        """Start due fetches up to the shared cap and return the next wake time."""
        if self._task_failure is not None:
            failure, self._task_failure = self._task_failure, None
            return None, failure
        devices = self._devices()
        eligible = []
        for pair in self._selected:
            device = devices.get(pair[0])
            state = self._pairs.get(pair)
            if device is None or state is None:
                continue
            settings = self._settings(device, pair[1])
            if settings != state.settings:
                self._refresh_pair(pair, state, settings)
            if pair not in self._running:
                eligible.append((state.due, pair))

        slots = config.METRICS_MAX_CONCURRENT_FETCHES - len(self._running)
        if slots <= 0:
            return None, None
        now = self._clock()
        for due, pair in sorted(eligible):
            if not slots:
                break
            if due > now:
                return due, None
            state = self._pairs[pair]
            task = asyncio.create_task(self._poll(pair, state.revision))
            self._running[pair] = task
            task.add_done_callback(lambda done, pair=pair: self._finished(pair, done))
            slots -= 1
        return None, None

    async def _poll(self, pair, revision):
        devices = self._devices()
        if not self._current(pair, revision) or not self._sockets.sockets_for_pair(pair, devices):
            return
        state = self._pairs[pair]
        settings = state.settings
        state.last_start = self._clock()
        state.due = state.last_start + _poll_interval(pair[1])
        try:
            result = await self._fetch(pair, settings, state.result)
        except Exception as exc:  # noqa: BLE001 - fetch exceptions may contain credentials
            result = {"error": f"failed ({type(exc).__name__})"}
        sampled_at = time.time()
        if not self._current(pair, revision):
            return
        state.result = result
        state.sampled_at = sampled_at
        sockets = self._sockets.sockets_for_pair(pair, self._devices())
        if sockets:
            self._log_metrics_result(pair, settings, result)
        for socket in sockets:
            await self._send(socket, pair, state, revision)

    async def _fetch(self, pair, settings, previous):
        if pair[1] == "node_exporter":
            return await self._fetch_node_exporter(settings.host, settings.port, previous)
        if settings.keys is None:
            return {"error": ("snmp login not saved" if settings.storage_available
                              else "snmp storage problem")}
        if pair not in self._snmp_states:
            self._snmp_states[pair] = self._make_snmp_state()
        return await self._fetch_snmp(self._snmp_states[pair], settings.host, settings.port, settings.keys)

    def _retire(self, pair):
        if pair not in self._running:
            self._close_engine(pair)
        elif pair not in self._retiring:
            self._retiring.add(pair)
            self._running[pair].cancel()

    def _close_engine(self, pair):
        state = self._snmp_states.pop(pair, None)
        if state is not None:
            try:
                state.discard_engine()
            except Exception as exc:  # noqa: BLE001 - finish retiring engines even if a dispatcher fails
                self._task_failure = type(exc).__name__

    def _finished(self, pair, task):
        if pair in self._retiring:
            self._retiring.remove(pair)
            self._close_engine(pair)
        if not task.cancelled() and (error := task.exception()) is not None:
            self._task_failure = type(error).__name__
        del self._running[pair]
        self._wake.set()

    async def run(self):
        previous = None
        while True:
            self._wake.clear()
            try:
                due, error = self._schedule()
            except Exception as exc:  # noqa: BLE001 - retry unexpected scheduler failures
                due, error = None, type(exc).__name__
            previous = _log_poll_cycle_failure(error, previous)
            if error is not None:
                due = self._clock() + config.METRICS_INTERVAL
            if due is None:
                await self._wake.wait()
            else:
                try:
                    async with asyncio.timeout(max(0, due - self._clock())):
                        await self._wake.wait()
                except TimeoutError:
                    pass

    async def close(self):
        self._sockets.on_selection_change = None
        for pair in self._running.keys() | self._snmp_states.keys():
            self._retire(pair)
        await asyncio.gather(*self._running.values(), return_exceptions=True)
        self._pairs.clear()
        self._errors.clear()
        self._selected.clear()

    def _log_metrics_result(self, pair, settings, metrics):
        """Log errors and recovery, summarizing repeated failures per pair."""
        did, source = pair
        target = f"{source} {settings.host}:{settings.port}"
        error = metrics.get("error")
        state = self._errors.get(pair)

        if not error:
            if state is not None:
                debug_log._debug_write(
                    f"METRICS [{did}] {target} → recovered after "
                    f"{state['total_count']} failed polls"
                )
                del self._errors[pair]
            return

        poll_state = self._snmp_states.get(pair) if source == "snmp" else None
        # Only a detail recorded for this same failure applies; a login not
        # saved or a scheduler-level failure leaves an older detail behind.
        same = getattr(poll_state, "last_error", None) == error
        detail = getattr(poll_state, "last_error_detail", None) if same else None
        suffix = f" ({detail})" if detail else ""
        now = self._clock()
        if state is None or state["error"] != error:
            self._errors[pair] = {
                "error": error,
                "window_count": 1,
                "total_count": 1,
                "window_start": now,
            }
            debug_log._debug_write(f"METRICS [{did}] {target} → {error}{suffix}")
            return

        state["window_count"] += 1
        state["total_count"] += 1
        if now - state["window_start"] >= _METRICS_ERROR_SUMMARY_SECONDS:
            debug_log._debug_write(
                f"METRICS [{did}] {target} → still failing: {error}{suffix} "
                f"(repeated {state['window_count']} times in the last 5 minutes)"
            )
            state["window_count"] = 0
            state["window_start"] = now


def _log_poll_cycle_failure(error: str | None, previous: str | None) -> str | None:
    """Log an unexpected polling-cycle failure to the service log and the
    debug log once per failure streak, again if the error changes, and once
    on recovery. Returns the error to remember for the next cycle."""
    if error is None:
        if previous is not None:
            msg = "METRICS polling recovered after an unexpected failure"
            print(msg, flush=True)
            debug_log._debug_write(msg)
        return None
    if error != previous:
        msg = f"ERROR: metrics polling cycle failed, retrying next cycle: {error}"
        print(msg, flush=True)
        debug_log._debug_write(msg)
    return error


