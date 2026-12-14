"""Unit tests for per-socket device and source selection."""

from simple_network_dashboard.ws_manager import _WSManager

DEVICES = {did: {"id": did} for did in ("dev_a", "dev_b")}


def _fresh_manager() -> _WSManager:
    return _WSManager()


def test_two_sockets_selecting_different_devices_union_both():
    mgr = _fresh_manager()
    ws_a, ws_b = object(), object()

    mgr.set_selected_device(ws_a, "dev_a")
    mgr.set_selected_device(ws_b, "dev_b")

    assert mgr.selected_pairs(DEVICES) == {("dev_a", "node_exporter"), ("dev_b", "node_exporter")}


def test_two_sockets_selecting_same_device_union_has_it_once():
    mgr = _fresh_manager()
    ws_a, ws_b = object(), object()

    mgr.set_selected_device(ws_a, "dev_a")
    mgr.set_selected_device(ws_b, "dev_a")

    assert mgr.selected_pairs(DEVICES) == {("dev_a", "node_exporter")}


def test_socket_changing_selection_updates_union():
    mgr = _fresh_manager()
    ws_a = object()

    mgr.set_selected_device(ws_a, "dev_a")
    mgr.set_selected_device(ws_a, "dev_b")

    assert mgr.selected_pairs(DEVICES) == {("dev_b", "node_exporter")}


def test_clearing_selection_with_empty_id_removes_entry():
    mgr = _fresh_manager()
    ws_a, ws_b = object(), object()

    mgr.set_selected_device(ws_a, "dev_a")
    mgr.set_selected_device(ws_b, "dev_b")
    mgr.set_selected_device(ws_a, None)

    assert mgr.selected_pairs(DEVICES) == {("dev_b", "node_exporter")}

    mgr.set_selected_device(ws_b, "")
    assert mgr.selected_pairs(DEVICES) == set()


def test_drop_removes_that_sockets_selection():
    mgr = _fresh_manager()
    ws_a, ws_b = object(), object()

    mgr.set_selected_device(ws_a, "dev_a")
    mgr.set_selected_device(ws_b, "dev_b")

    mgr.drop(ws_a)

    assert mgr.selected_pairs(DEVICES) == {("dev_b", "node_exporter")}


def test_unselect_device_everywhere_removes_it_from_all_sockets():
    mgr = _fresh_manager()
    ws_a, ws_b, ws_c = object(), object(), object()

    mgr.set_selected_device(ws_a, "dev_a")
    mgr.set_selected_device(ws_b, "dev_a")
    mgr.set_selected_device(ws_c, "dev_b")

    mgr.unselect_device_everywhere("dev_a")

    assert mgr.selected_pairs(DEVICES) == {("dev_b", "node_exporter")}


def test_non_string_selection_is_ignored_and_keeps_prior_selection():
    mgr = _fresh_manager()
    ws_a = object()
    mgr.set_selected_device(ws_a, "dev_a")

    for bad in (["dev_b"], {"id": "dev_b"}, 5, True):
        mgr.set_selected_device(ws_a, bad)

    assert mgr.selected_pairs(DEVICES) == {("dev_a", "node_exporter")}


def test_disabled_requested_source_falls_back_and_returns():
    mgr = _fresh_manager()
    socket = object()
    devices = {"dev_a": {"id": "dev_a", "node_exporter": True, "snmp": {"enabled": True}}}
    mgr.set_selected_device(socket, "dev_a", "node_exporter")
    devices["dev_a"]["node_exporter"] = False
    assert mgr.selected_pairs(devices) == {("dev_a", "snmp")}
    devices["dev_a"]["node_exporter"] = True
    assert mgr.selected_pairs(devices) == {("dev_a", "node_exporter")}


def test_both_sources_off_keeps_selection_and_resumes():
    mgr = _fresh_manager()
    socket = object()
    devices = {"dev_a": {"id": "dev_a", "node_exporter": False, "snmp": {"enabled": False}}}
    mgr.set_selected_device(socket, "dev_a", "snmp")
    assert mgr.selected_pairs(devices) == set()
    devices["dev_a"]["snmp"]["enabled"] = True
    assert mgr.sockets_for_pair(("dev_a", "snmp"), devices) == [socket]


def test_invalid_source_value_is_ignored():
    mgr = _fresh_manager()
    socket = object()
    mgr.set_selected_device(socket, "dev_a")
    for source in ("", "other", ["snmp"], {"source": "snmp"}, True, 1):
        mgr.set_selected_device(socket, "dev_b", source)
        assert mgr.selected_pairs(DEVICES) == {("dev_a", "node_exporter")}
