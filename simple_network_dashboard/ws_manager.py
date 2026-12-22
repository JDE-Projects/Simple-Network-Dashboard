import asyncio
import collections
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from simple_network_dashboard import config, debug_log
from fastapi import WebSocket


_ENCODE_FAILURE_REPORT_SECONDS = 300
_monotonic = time.monotonic
METRICS_SOURCES = ("node_exporter", "snmp")
MetricsPair = tuple[str, str]


def source_enabled(device: dict, source: str) -> bool:
    if source == "node_exporter":
        return device.get("node_exporter", True)
    return device.get("snmp", {}).get("enabled", False)


@dataclass
class _SocketState:
    queue: collections.deque = field(default_factory=collections.deque)
    queued_bytes: int = 0
    ready: bool = False
    event: asyncio.Event = field(default_factory=asyncio.Event)
    sender: asyncio.Task = None


class _WSManager:
    def __init__(self):
        self._connections: list[WebSocket] = []
        self._owners: dict[WebSocket, str] = {}  # ws -> signed-in session owner
        self._socket_ids: dict[WebSocket, str] = {}  # ws -> opaque socket id
        self._selections: dict[WebSocket, tuple[str, str | None]] = {}
        self.on_selection_change: Callable[[], None] | None = None
        self._states: dict[WebSocket, _SocketState] = {}
        self._closing: set[asyncio.Task] = set()  # keeps close tasks alive until done
        self._encode_failure_reports: dict[str, float] = {}

    def _encode(self, msg: dict) -> Optional[tuple[str, int]]:
        try:
            return config.encode_socket_json(msg)
        except (TypeError, ValueError) as error:
            message_type = str(msg.get("type", "unknown"))
            now = _monotonic()
            last_report = self._encode_failure_reports.get(message_type)
            if last_report is None or now - last_report >= _ENCODE_FAILURE_REPORT_SECONDS:
                self._encode_failure_reports[message_type] = now
                line = f"outbound encoding failed: {message_type} {type(error).__name__}"
                try:
                    print(line, flush=True)
                except Exception:
                    pass
                try:
                    debug_log._debug_write(line)
                except Exception:
                    pass
            return None

    async def connect(self, ws: WebSocket, owner_id: str = None):
        await ws.accept()
        self._connections.append(ws)
        state = _SocketState()
        self._states[ws] = state
        state.sender = asyncio.create_task(self._send_queued(ws, state))
        if owner_id:
            self._owners[ws] = owner_id
        self._socket_ids[ws] = secrets.token_urlsafe(16)

    async def send_init(self, ws: WebSocket, msg: dict):
        """Queue a socket's first frame before every held outbound frame."""
        state = self._states.get(ws)
        if state is None:
            return
        data = self._encode(msg)
        if data is None:
            self._close_socket(ws)
            return
        encoded, size = data
        if state.queued_bytes + size > config.SOCKET_QUEUE_MAX_BYTES:
            self._close_socket(ws)
            return
        state.queue.appendleft((encoded, size, None))
        state.queued_bytes += size
        state.ready = True
        state.event.set()

    async def send_to(self, ws: WebSocket, msg: dict, still_current: Callable[[], bool] = None):
        data = self._encode(msg)
        if data is None:
            self._close_socket(ws)
            return
        self._enqueue(ws, data, still_current)

    def drop(self, ws: WebSocket):
        self._connections = [c for c in self._connections if c is not ws]
        self._owners.pop(ws, None)
        self._socket_ids.pop(ws, None)
        if self._selections.pop(ws, None) is not None:
            self._selection_changed()
        state = self._states.pop(ws, None)
        if state is not None:
            state.queue.clear()
            state.queued_bytes = 0
            if state.sender and state.sender is not asyncio.current_task():
                state.sender.cancel()

    def _close_socket(self, ws: WebSocket):
        self.drop(ws)
        task = asyncio.create_task(self._close_with_1013(ws))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _close_with_1013(self, ws: WebSocket):
        try:
            await asyncio.wait_for(ws.close(code=1013), timeout=config.SOCKET_SEND_DEADLINE)
        except Exception:
            pass

    def _enqueue(self, ws: WebSocket, data: tuple[str, int], still_current: Callable[[], bool] = None):
        state = self._states.get(ws)
        if state is None:
            return
        encoded, size = data
        if state.queued_bytes + size > config.SOCKET_QUEUE_MAX_BYTES:
            self._close_socket(ws)
            return
        state.queue.append((encoded, size, still_current))
        state.queued_bytes += size
        if state.ready:
            state.event.set()

    async def _send_queued(self, ws: WebSocket, state: _SocketState):
        try:
            while True:
                await state.event.wait()
                if not state.ready:
                    state.event.clear()
                    continue
                while state.queue:
                    data, size, still_current = state.queue.popleft()
                    state.queued_bytes -= size
                    try:
                        current = still_current is None or still_current()
                    except Exception:
                        current = False
                    if current:
                        await asyncio.wait_for(
                            ws.send_text(data), timeout=config.SOCKET_SEND_DEADLINE)
                    await asyncio.sleep(0)
                state.event.clear()
        except (asyncio.CancelledError, Exception):
            if ws in self._states:
                self._close_socket(ws)

    def _selection_changed(self):
        if self.on_selection_change is not None:
            self.on_selection_change()

    def set_selected_device(self, ws: WebSocket, device_id: str | None,
                            source: str | None = None):
        """Keep the requested source with the device id, or clear an empty id."""
        if device_id is not None and not isinstance(device_id, str):
            return
        if source is not None and (not isinstance(source, str) or source not in METRICS_SOURCES):
            return
        if device_id:
            self._selections[ws] = (device_id, source)
        else:
            self._selections.pop(ws, None)
        self._selection_changed()

    def effective_pair(self, ws: WebSocket, devices: dict[str, dict]) -> MetricsPair | None:
        selection = self._selections.get(ws)
        if selection is None:
            return None
        device_id, requested = selection
        device = devices.get(device_id)
        if device is None:
            return None
        if requested is not None and source_enabled(device, requested):
            return device_id, requested
        for source in METRICS_SOURCES:
            if source_enabled(device, source):
                return device_id, source
        return None

    def selected_pairs(self, devices: dict[str, dict]) -> set[MetricsPair]:
        return {pair for ws in self._selections
                if (pair := self.effective_pair(ws, devices)) is not None}

    def sockets_for_pair(self, pair: MetricsPair, devices: dict[str, dict]) -> list[WebSocket]:
        return [ws for ws in self._selections if self.effective_pair(ws, devices) == pair]

    def unselect_device_everywhere(self, device_id: str):
        """Remove a device id from every socket's selection, e.g. after it
        has been deleted."""
        for ws, (did, _) in list(self._selections.items()):
            if did == device_id:
                self._selections.pop(ws, None)
        self._selection_changed()

    def owner_of(self, ws: WebSocket) -> str:
        return self._owners.get(ws)

    def socket_id(self, ws: WebSocket) -> str:
        return self._socket_ids.get(ws)

    def owner_sockets(self, owner_id: str) -> list[tuple[WebSocket, str]]:
        return [(ws, self._socket_ids[ws]) for ws in self._connections
                if self._owners.get(ws) == owner_id and ws in self._socket_ids]

    def owner_count(self, owner_id: str) -> int:
        return sum(1 for o in self._owners.values() if o == owner_id)

    async def broadcast(self, msg: dict, still_current: Callable[[], bool] = None):
        if not self._connections:
            return
        data = self._encode(msg)
        if data is None:
            for ws in list(self._connections):
                self._close_socket(ws)
            return
        for ws in list(self._connections):
            self._enqueue(ws, data, still_current)

    async def send_to_owner(self, owner_id: str, msg: dict,
                            still_current: Callable[[], bool] = None):
        if not self._connections or not owner_id:
            return
        data = self._encode(msg)
        if data is None:
            for ws in list(self._connections):
                if self._owners.get(ws) == owner_id:
                    self._close_socket(ws)
            return
        for ws in list(self._connections):
            if self._owners.get(ws) == owner_id:
                self._enqueue(ws, data, still_current)
