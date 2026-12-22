"""Bounded worker and socket delivery without network I/O."""

import asyncio
import json
import threading
import time

from simple_network_dashboard import config, main
from simple_network_dashboard.delivery_queue import DeliveryQueue
from simple_network_dashboard.ssh_manager import SSHManager, _Session
from simple_network_dashboard.terminal_history import trim_to_budget
from simple_network_dashboard.ws_manager import _WSManager


def _reject_json_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


class _Socket:
    def __init__(self, stall=False):
        self.frames = []
        self.closed = []
        self.stall = stall
        self.sending = asyncio.Event()

    async def accept(self):
        return None

    async def send_text(self, data):
        self.sending.set()
        if self.stall:
            await asyncio.Event().wait()
        self.frames.append(json.loads(data, parse_constant=_reject_json_constant))

    async def close(self, *, code):
        self.closed.append(code)


class _OpenLoop:
    def is_closed(self):
        return False

    def call_soon_threadsafe(self, _callback):
        return None


def _queued(manager, msg):
    size = len(json.dumps(msg))
    manager._delivery.queue.append((msg, size))
    manager._delivery.bytes += size


def test_worker_pushes_reach_broadcast_in_order_without_merging():
    async def exercise():
        delivered = []

        async def broadcast(msg):
            delivered.append(msg)

        manager = SSHManager(broadcast)
        manager.set_loop(asyncio.get_running_loop())
        manager._push({"type": "one"})
        manager._push({"type": "two"})
        manager._push({"type": "three"})
        for _ in range(5):
            await asyncio.sleep(0)
        manager.shutdown_delivery()
        return delivered

    assert asyncio.run(exercise()) == [
        {"type": "one"}, {"type": "two"}, {"type": "three"},
    ]


def test_delivery_queue_counts_utf8_bytes(monkeypatch):
    message = {"data": "é" * 10}
    size = len(json.dumps(message, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setattr(config, "DELIVERY_QUEUE_MAX_BYTES", 80)
    queue = DeliveryQueue(None, None)
    queue._loop = _OpenLoop()
    queue.push(message)
    assert queue.bytes == size
    attempts = iter((True, False))
    assert queue.push_terminal(message, lambda: next(attempts)) is True
    assert list(queue.queue) == [(message, size), (message, size)]
    assert queue.bytes == 2 * size
    assert 2 * len(json.dumps(message)) > 80


def test_terminal_byte_and_item_limits_reserve_capacity_for_non_terminal(monkeypatch):
    monkeypatch.setattr(config, "DELIVERY_QUEUE_MAX_BYTES", 100)
    monkeypatch.setattr(config, "DELIVERY_QUEUE_MAX_ITEMS", 10)
    monkeypatch.setattr(config, "DELIVERY_RESERVED_FRACTION", 0.10)
    manager = SSHManager(lambda _msg: None)
    manager._delivery._loop = _OpenLoop()
    _queued(manager, {"data": "x" * 78})

    result = []
    thread = threading.Thread(
        target=lambda: result.append(manager._push_terminal({"data": "x"}, lambda: True)))
    thread.start()
    time.sleep(0.03)
    assert thread.is_alive()
    manager._push({"type": "ssh_status"})
    assert len(manager._delivery.queue) == 2
    manager.shutdown_delivery()
    thread.join(timeout=1)
    assert result == [False]

    item_manager = SSHManager(lambda _msg: None)
    for number in range(8):
        _queued(item_manager, {"n": number})
    assert item_manager._push_terminal({"n": 9}, lambda: True) is True
    # The tenth terminal item would exceed the 90% item reservation.
    result = []
    thread = threading.Thread(
        target=lambda: result.append(item_manager._push_terminal({"n": 10}, lambda: True)))
    thread.start()
    time.sleep(0.03)
    assert thread.is_alive()
    item_manager.shutdown_delivery()
    thread.join(timeout=1)
    assert result == [False]


def test_blocked_terminal_producer_proceeds_after_drain_pops(monkeypatch):
    monkeypatch.setattr(config, "DELIVERY_QUEUE_MAX_ITEMS", 2)
    monkeypatch.setattr(config, "DELIVERY_QUEUE_MAX_BYTES", 1000)

    async def exercise():
        delivered = []

        async def broadcast(msg):
            delivered.append(msg)

        manager = SSHManager(broadcast)
        manager.set_loop(asyncio.get_running_loop())
        _queued(manager, {"type": "held"})
        _queued(manager, {"type": "held"})
        result = []
        thread = threading.Thread(
            target=lambda: result.append(manager._push_terminal({"type": "terminal"}, lambda: True)))
        thread.start()
        await asyncio.sleep(0)
        assert thread.is_alive()
        manager._delivery.wake()
        # The worker thread queues its message on its own schedule, and
        # thread.join would stop the event loop from delivering it.
        deadline = time.monotonic() + 5
        while len(delivered) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        thread.join(timeout=1)
        manager.shutdown_delivery()
        return result, delivered

    result, delivered = asyncio.run(exercise())
    assert result == [True]
    assert delivered == [{"type": "held"}, {"type": "held"}, {"type": "terminal"}]


def test_terminal_wait_stops_when_continue_is_false(monkeypatch):
    monkeypatch.setattr(config, "DELIVERY_QUEUE_MAX_BYTES", 100)
    manager = SSHManager(lambda _msg: None)
    _queued(manager, {"data": "x" * 78})
    calls = 0

    def should_continue():
        nonlocal calls
        calls += 1
        return calls == 1

    assert manager._push_terminal({"data": "x"}, should_continue) is False


def test_shutdown_delivery_wakes_a_blocked_terminal_producer():
    manager = SSHManager(lambda _msg: None)
    _queued(manager, {"data": "x" * (4 * 1024 * 1024)})
    result = []
    thread = threading.Thread(
        target=lambda: result.append(manager._push_terminal({"type": "terminal"}, lambda: True)))
    thread.start()
    time.sleep(0.03)
    manager.shutdown_delivery()
    thread.join(timeout=1)
    assert result == [False]


def test_stale_generation_is_skipped_when_socket_dequeues_it():
    async def exercise():
        socket_manager = _WSManager()
        socket = _Socket()
        await socket_manager.connect(socket)
        await socket_manager.send_init(socket, {"type": "init"})

        async def broadcast(msg):
            still_current = msg.pop("_still_current", None)
            await socket_manager.broadcast(msg, still_current=still_current)

        delivery_manager = SSHManager(broadcast)
        original = _Session({"host": "host", "username": "user"}, "pw", "owner", "d1")
        original.generation = 1
        delivery_manager.sessions["d1"] = original
        await delivery_manager._deliver({"type": "ssh_log", "device_id": "d1", "_gen": 1})
        replacement = _Session({"host": "host", "username": "user"}, "pw", "owner", "d1")
        replacement.generation = 2
        delivery_manager.sessions["d1"] = replacement
        for _ in range(4):
            await asyncio.sleep(0)
        socket_manager.drop(socket)
        return socket.frames

    assert asyncio.run(exercise()) == [{"type": "init"}]


def test_stalled_socket_does_not_delay_other_socket_or_revalidation(monkeypatch):
    monkeypatch.setattr(config, "SOCKET_SEND_DEADLINE", 0.02)

    async def socket_exercise():
        manager = _WSManager()
        stalled, healthy = _Socket(stall=True), _Socket()
        await manager.connect(stalled)
        await manager.connect(healthy)
        await manager.send_init(stalled, {"type": "init"})
        await manager.send_init(healthy, {"type": "init"})
        await stalled.sending.wait()
        await manager.broadcast({"type": "metrics"})
        for _ in range(5):
            await asyncio.sleep(0)
        assert healthy.frames == [{"type": "init"}, {"type": "metrics"}]
        await asyncio.sleep(0.03)
        return stalled.closed

    assert asyncio.run(socket_exercise()) == [1013]

    async def revalidation_exercise():
        monkeypatch.setattr(main, "WS_REVALIDATE_SECONDS", 0.01)
        manager = _WSManager()
        socket = _Socket(stall=True)
        socket.query_params = {}
        socket.cookies = {main.SESSION_COOKIE_NAME: "token"}

        async def receive_text():
            await asyncio.Event().wait()

        socket.receive_text = receive_text
        monkeypatch.setattr(main, "ws_mgr", manager)
        monkeypatch.setattr(main, "_websocket_request_is_valid", lambda _ws: _async_true())
        monkeypatch.setattr(main, "_session_token_is_valid", lambda _token: _async_false())
        monkeypatch.setattr(main.ssh_mgr, "owner_ssh_snapshot", lambda _owner: ([], []))
        await main.ws_endpoint(socket)
        return socket.closed

    async def _async_true():
        return True

    async def _async_false():
        return False

    assert asyncio.run(revalidation_exercise()) == [main.WS_POLICY_VIOLATION_CODE]


def test_socket_over_byte_limit_is_closed_and_dropped(monkeypatch):
    monkeypatch.setattr(config, "SOCKET_QUEUE_MAX_BYTES", 20)

    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.send_init(socket, {"type": "i"})
        await manager.broadcast({"type": "message-that-overflows"})
        await asyncio.sleep(0)
        return socket.closed, socket in manager._connections

    assert asyncio.run(exercise()) == ([1013], False)


def test_init_precedes_held_broadcasts_and_cached_metrics():
    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.broadcast({"type": "before-init"})
        await manager.send_init(socket, {"type": "init"})
        await manager.send_to(socket, {"type": "metrics"})
        # Python 3.11's wait_for adds loop turns per send, so wait on the
        # frame count rather than a fixed number of yields.
        for _ in range(100):
            if len(socket.frames) >= 3:
                break
            await asyncio.sleep(0)
        manager.drop(socket)
        return socket.frames

    assert asyncio.run(exercise()) == [
        {"type": "init"}, {"type": "before-init"}, {"type": "metrics"},
    ]


def test_socket_queues_and_sends_utf8_bytes():
    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        sent = []
        pending_bytes = []
        delivered = asyncio.Event()

        async def record(data):
            sent.append(data)
            pending_bytes.append(state.queued_bytes)
            if len(sent) == 2:
                delivered.set()

        socket.send_text = record
        await manager.connect(socket)
        init = {"type": "init", "text": "é"}
        broadcast = {"type": "devices", "text": "é😀"}
        await manager.send_init(socket, init)
        state = manager._states[socket]
        init_size = len(json.dumps(init, ensure_ascii=False).encode("utf-8"))
        assert state.queued_bytes == init_size
        await manager.broadcast(broadcast)
        broadcast_size = len(json.dumps(broadcast, ensure_ascii=False).encode("utf-8"))
        assert state.queued_bytes == init_size + broadcast_size
        await asyncio.wait_for(delivered.wait(), 1)
        assert state.queued_bytes == 0
        assert pending_bytes == [broadcast_size, 0]
        assert sent == [json.dumps(msg, ensure_ascii=False) for msg in (init, broadcast)]
        assert socket.closed == []
        manager.drop(socket)

    asyncio.run(exercise())


def test_a_failed_delivery_does_not_stop_later_messages():
    async def exercise():
        delivered, logged = [], []

        async def broadcast(msg):
            if msg["type"] == "bad":
                raise RuntimeError("socket gone")
            delivered.append(msg)

        manager = SSHManager(broadcast, logged.append)
        manager.set_loop(asyncio.get_running_loop())
        manager._push({"type": "bad"})
        manager._push({"type": "good"})
        for _ in range(5):
            await asyncio.sleep(0)
        manager.shutdown_delivery()
        return delivered, logged

    delivered, logged = asyncio.run(exercise())
    assert delivered == [{"type": "good"}]
    assert logged == ["Outbound message delivery failed (RuntimeError)"]


def test_init_frame_with_config_and_history_at_their_caps_is_delivered():
    config_at_cap = [{"id": "d", "name": "n", "commands": []}]
    filler = config.MAX_CONFIG_BYTES - len(json.dumps(config_at_cap)) - 20
    config_at_cap[0]["note"] = "x" * filler
    assert len(json.dumps(config_at_cap)) <= config.MAX_CONFIG_BYTES
    line = "h" * 1000
    lines = [line] * ((config.TERM_INIT_HISTORY_MAX_CHARS // (len(json.dumps(line)) + 2)) - 1)
    terminals = [{"device_id": "d", "run_id": "r", "lines": lines, "partial": ""}]
    frame = {"type": "init", "devices": config_at_cap, "ssh_terminals": terminals}
    assert len(json.dumps(frame)) < config.SOCKET_QUEUE_MAX_BYTES

    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.send_init(socket, frame)
        await manager.broadcast({"type": "devices", "devices": config_at_cap})
        for _ in range(10):
            await asyncio.sleep(0)
        manager.drop(socket)
        return socket

    socket = asyncio.run(exercise())
    assert socket.closed == []
    assert socket.frames[0] == frame
    assert len(socket.frames) == 2


def test_init_and_devices_broadcast_fit_at_restore_ceiling():
    from simple_network_dashboard.persistence import _norm

    devices = [_norm({"id": f"dev_{index:012x}", "name": "Device", "host": "192.0.2.1",
                      "username": "tester", "commands": [{"name": "Command", "command": "é"}]})
               for index in range(config.MAX_RESTORE_DEVICES)]
    remaining = config.MAX_RESTORE_CONFIG_BYTES - config.socket_json_size(devices)
    for device in devices:
        extra = min(remaining, 2 * (config.MAX_COMMAND_LEN - 1))
        device["commands"][0]["command"] += "é" * (extra // 2) + "x" * (extra % 2)
        remaining -= extra
    assert config.socket_json_size(devices) == config.MAX_RESTORE_CONFIG_BYTES
    ids = [device["id"] for device in devices]
    terminals = [
        {"device_id": device_id, "run_id": "r" * 22, "cols": 120, "rows": 30,
         "label": "Command", "lines": [], "partial": "é" * config.TERM_HISTORY_MAX_LINE_CHARS,
         "fullscreen": False, "seq": 1}
        for device_id in ids
    ]
    trim_to_budget(terminals, config.TERM_INIT_HISTORY_MAX_CHARS)
    history_size = config.socket_json_size(terminals)
    assert config.TERM_INIT_HISTORY_MAX_CHARS - 4096 < history_size <= config.TERM_INIT_HISTORY_MAX_CHARS
    frame = {
        "type": "init", "devices": devices, "version": main.APP_VERSION, "boot_id": "b" * 32,
        "ssh_connected": ids, "ssh_running": ids, "ssh_terminals": terminals, "ssh_locked": ids,
        "debug": False, "debug_failed": False, "auto_update_check": True, "update": None,
        "storage_warning": None, "recovery_mode": False, "restore_recovery_failed": False,
        "recovery_retry_available": False, "recovered_notice": None,
    }
    broadcast = {"type": "devices", "devices": devices}
    expected_bytes = sum(len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
                         for msg in (frame, broadcast))
    assert expected_bytes < config.SOCKET_QUEUE_MAX_BYTES

    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.send_init(socket, frame)
        await manager.broadcast(broadcast)
        assert manager._states[socket].queued_bytes == expected_bytes
        for _ in range(100):
            if len(socket.frames) == 2:
                break
            await asyncio.sleep(0)
        assert socket.frames == [frame, broadcast]
        assert socket.closed == []
        assert manager._states[socket].queued_bytes == 0
        manager.drop(socket)

    asyncio.run(exercise())


def test_init_frame_with_many_long_unfinished_lines_and_config_at_cap_is_delivered():
    config_at_cap = [{"id": "d", "name": "n", "commands": []}]
    filler = config.MAX_CONFIG_BYTES - len(json.dumps(config_at_cap)) - 20
    config_at_cap[0]["note"] = "x" * filler
    terminals = [
        {"device_id": f"dev_{index:012x}", "run_id": "r" * 22, "cols": 120, "rows": 30, "label": "Label",
         "lines": ["h" * 100] * 50, "partial": "\U0001F600" * config.TERM_HISTORY_MAX_LINE_CHARS,
         "fullscreen": False, "seq": 1}
        for index in range(config.MAX_DEVICES)
    ]
    assert len(json.dumps(terminals)) > config.SOCKET_QUEUE_MAX_BYTES

    trim_to_budget(terminals, config.TERM_INIT_HISTORY_MAX_CHARS)
    assert len(json.dumps(terminals, ensure_ascii=False).encode("utf-8")) <= config.TERM_INIT_HISTORY_MAX_CHARS
    frame = {"type": "init", "devices": config_at_cap, "ssh_terminals": terminals}

    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.send_init(socket, frame)
        for _ in range(10):
            await asyncio.sleep(0)
        manager.drop(socket)
        return socket

    socket = asyncio.run(exercise())
    assert socket.closed == []
    assert socket.frames == [frame]


def test_valid_messages_encode_unchanged():
    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.send_init(socket, {"type": "init"})
        await manager.broadcast({"type": "metrics", "data": {"cpu_percent": 5.0}})
        for _ in range(10):
            await asyncio.sleep(0)
        manager.drop(socket)
        return socket.frames

    assert asyncio.run(exercise()) == [
        {"type": "init"}, {"type": "metrics", "data": {"cpu_percent": 5.0}},
    ]


def test_unencodable_broadcast_closes_sockets_and_does_not_raise():
    async def exercise():
        manager = _WSManager()
        first, second = _Socket(), _Socket()
        await manager.connect(first)
        await manager.connect(second)
        await manager.broadcast({"type": "metrics", "reading": float("nan")})
        await asyncio.sleep(0)
        return first, second

    first, second = asyncio.run(exercise())
    assert first.closed == second.closed == [1013]
    assert first.frames == second.frames == []


def test_unencodable_send_to_closes_only_that_socket():
    async def exercise():
        manager = _WSManager()
        first, second = _Socket(), _Socket()
        await manager.connect(first)
        await manager.connect(second)
        await manager.send_to(first, {"type": "metrics", "reading": float("nan")})
        await asyncio.sleep(0)
        manager.drop(second)
        return first.closed, second.closed

    assert asyncio.run(exercise()) == ([1013], [])


def test_unencodable_send_to_owner_closes_only_that_owner():
    async def exercise():
        manager = _WSManager()
        owned, other = _Socket(), _Socket()
        await manager.connect(owned, "owner-a")
        await manager.connect(other, "owner-b")
        await manager.send_to_owner("owner-a", {"type": "metrics", "reading": float("nan")})
        await asyncio.sleep(0)
        manager.drop(other)
        return owned.closed, other.closed

    assert asyncio.run(exercise()) == ([1013], [])


def test_unencodable_init_closes_socket():
    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.send_init(socket, {"type": "init", "reading": float("nan")})
        await asyncio.sleep(0)
        return socket.closed, socket.frames

    assert asyncio.run(exercise()) == ([1013], [])


def test_unencodable_report_is_limited_per_type(monkeypatch, capsys):
    clock = iter([0.0, 1.0, 2.0, 301.0])
    monkeypatch.setattr("simple_network_dashboard.ws_manager._monotonic", clock.__next__)
    debug_lines = []
    monkeypatch.setattr("simple_network_dashboard.ws_manager.debug_log._debug_write", debug_lines.append)

    async def exercise():
        manager = _WSManager()
        sockets = []
        for message_type in ("metrics", "metrics", "devices", "metrics"):
            socket = _Socket()
            sockets.append(socket)
            await manager.connect(socket)
            await manager.send_to(socket, {"type": message_type, "reading": float("nan")})
        await asyncio.sleep(0)
        return sockets

    sockets = asyncio.run(exercise())
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3
    assert len(debug_lines) == 3
    assert [socket.closed for socket in sockets] == [[1013]] * 4


def test_report_never_contains_message_content(monkeypatch, capsys):
    marker = "message-content-marker"
    debug_lines = []
    monkeypatch.setattr("simple_network_dashboard.ws_manager.debug_log._debug_write", debug_lines.append)

    async def exercise():
        manager = _WSManager()
        socket = _Socket()
        await manager.connect(socket)
        await manager.send_to(socket, {"type": "metrics", "content": marker, "reading": float("nan")})
        await asyncio.sleep(0)

    asyncio.run(exercise())
    assert marker not in capsys.readouterr().out
    assert not any(marker in line for line in debug_lines)


def test_poll_cycle_continues_after_bad_device(monkeypatch):
    monkeypatch.setattr(main.runtime_state, "_devices_cache", [
        {"id": "bad", "host": "10.0.0.4", "metrics_port": 9100},
        {"id": "good", "host": "10.0.0.5", "metrics_port": 9100},
    ])

    release_bad = asyncio.Event()

    async def fake_fetch(host, port, prev=None):
        if host == "10.0.0.4":
            await release_bad.wait()
            return {"reading": float("nan")}
        return {"cpu_percent": 5.0}

    async def exercise():
        manager = _WSManager()
        bad_socket, good_socket = _Socket(), _Socket()
        good_frame = asyncio.Event()
        original_send = good_socket.send_text

        async def record_good_frame(data):
            await original_send(data)
            if json.loads(data, parse_constant=_reject_json_constant).get("device_id") == "good":
                good_frame.set()

        good_socket.send_text = record_good_frame
        await manager.connect(bad_socket)
        await manager.connect(good_socket)
        await manager.send_init(bad_socket, {"type": "init"})
        await manager.send_init(good_socket, {"type": "init"})
        manager.set_selected_device(bad_socket, "bad")
        manager.set_selected_device(good_socket, "good")
        devices = {d["id"]: d for d in main.runtime_state._devices_cache}
        scheduler = main.MetricsScheduler(manager, lambda: devices, lambda: main._snmp_store, fake_fetch)
        await scheduler.settings_changed()
        try:
            scheduler._schedule()
            await asyncio.wait_for(good_frame.wait(), 1)
            release_bad.set()
            await asyncio.gather(*scheduler._running.values())
            await asyncio.gather(*manager._closing)
            return bad_socket, good_socket
        finally:
            await scheduler.close()
            manager.drop(bad_socket)
            manager.drop(good_socket)

    bad_socket, good_socket = asyncio.run(exercise())
    assert bad_socket.closed == [1013]
    assert good_socket.closed == []
    assert any(frame.get("device_id") == "good" for frame in good_socket.frames)
