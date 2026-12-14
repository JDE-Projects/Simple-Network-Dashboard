"""Panel values and counter baselines from decoded SNMP replies."""

import pytest

from simple_network_dashboard import snmp_poller as poller


@pytest.fixture
def linux_reply():
    scalars = {
        poller._SYS_NAME: b"ubuntu",
        poller._SYS_DESCR: "Linux ubuntu 6.17.0-generic #1 SMP x86_64",
        poller._UPTIME: (86400 + 7200 + 180) * 100,
        **dict(zip(poller._CPU, (100, 20, 100, 400, 5), strict=True)),
        **{poller._MEMORY[name]: value for name, value in {
            "ram_total": 8 * 1024**2, "ram_free": 1024**2,
            "ram_buffer": 512 * 1024, "ram_cache": 512 * 1024,
            "swap_total": 2 * 1024**2, "swap_free": 1536 * 1024,
        }.items()},
    }
    columns = {
        "load": {"1": "0.123", "2": "0.50", "3": "1.25"},
        "processor": {"196608": 0, "196609": 20},
        "storage_type": {"31": poller._FIXED_DISK, "32": poller._FIXED_DISK},
        "storage_descr": {"6": "Available memory", "31": "/home", "32": "/"},
        "storage_units": {"6": 1024, "31": 4096, "32": 4096},
        "storage_size": {"6": 3 * 1024**2, "31": 20 * 256 * 1024, "32": 10 * 256 * 1024},
        "storage_used": {"31": 5 * 256 * 1024, "32": 4 * 256 * 1024},
        "if_name": {"2": "enp4s0"},
        "if_rx": {"2": 2**63},
        "if_tx": {"2": 3 * 1024},
        "temp_label": {"1": "CPU Package", "2": "Disabled"},
        "temp_value": {"1": 45120, "2": 0},
    }
    return scalars, columns


def advance(scalars, columns):
    scalars[poller._UPTIME] += 1000
    for oid, delta in zip(poller._CPU, (10, 1, 7, 80, 2), strict=True):
        scalars[oid] += delta
    columns["if_rx"]["2"] += 25600
    columns["if_tx"]["2"] += 5120


def test_linux_reply_populates_all_panel_fields(linux_reply):
    scalars, columns = linux_reply
    _, first = poller._parse_metrics(scalars, columns, 10, 0, None)
    advance(scalars, columns)
    result, _ = poller._parse_metrics(scalars, columns, 20, 0, first)
    assert result == {
        "hostname": "ubuntu", "kernel": "6.17.0-generic", "arch": "x86_64",
        "uptime": "1d 2h 3m", "load1": 0.12, "load5": 0.5, "load15": 1.25,
        "cpu_count": 2, "cpu_percent": 20.0,
        "ram_total_gb": 8.0, "ram_used_gb": 5.0, "ram_percent": 62.5,
        "swap_total_gb": 2.0, "swap_used_gb": 0.5, "swap_percent": 25.0,
        "disks": [
            {"mount": "/", "device": "", "total_gb": 10.0, "used_gb": 4.0, "percent": 40.0},
            {"mount": "/home", "device": "", "total_gb": 20.0, "used_gb": 5.0, "percent": 25.0},
        ],
        "temps": [{"label": "CPU Package", "celsius": 45.1}],
        "network": {"enp4s0": {"rx_kbs": 2.5, "tx_kbs": 0.5}},
    }


def test_synology_reply_uses_ram_fallback_and_omits_unavailable_fields(linux_reply):
    scalars, columns = linux_reply
    scalars[poller._SYS_NAME] = "diskstation"
    scalars[poller._SYS_DESCR] = "Synology DS223j"
    scalars[poller._MEMORY["swap_total"]] = 0
    columns["storage_descr"] = {"31": "/volume1"}
    del columns["temp_label"], columns["temp_value"]
    result, _ = poller._parse_metrics(scalars, columns, 10, 0, None)
    assert result["hostname"] == "diskstation"
    assert result["ram_used_gb"] == 6.0
    assert [disk["mount"] for disk in result["disks"]] == ["/volume1"]
    assert not {"kernel", "arch", "temps", "swap_total_gb", "swap_used_gb", "swap_percent"} & result.keys()


def test_virtual_mounts_and_interfaces_are_filtered(linux_reply):
    scalars, columns = linux_reply
    for index, name in enumerate((
        "/run/credentials/systemd.service", "/sys/fs/cgroup",
        "/dev/shm", "/run", "/run/user/1000",
        "/tmp/SynologyAuthService", "/var/lib/docker/overlay2/layer/merged",
        "/volume1/@docker/overlay2/layer/merged",
        "/var/lib/docker/rootfs/overlayfs/80a6abb71311f023", "/zero",
    )):
        row = str(100 + index)
        columns["storage_descr"][row] = name
        columns["storage_type"][row] = poller._FIXED_DISK
        columns["storage_units"][row] = 4096
        columns["storage_size"][row] = 0 if name == "/zero" else 1024
        columns["storage_used"][row] = 20
    for index, name in enumerate((
        "lo", "sit0", "veth123", "docker0", "br-23", "virbr0", "tun1",
        "tap1", "dummy0", "bond0", "team0", "flannel0", "cali123", "cilium1",
    ), start=3):
        row = str(index)
        columns["if_name"][row] = name
        columns["if_rx"][row] = columns["if_tx"][row] = 10240
    result, sample = poller._parse_metrics(scalars, columns, 10, 0, None)
    assert [disk["mount"] for disk in result["disks"]] == ["/", "/home"]
    assert set(sample.network) == {("2", "enp4s0")}


def test_overlay_filter_preserves_similarly_named_mounts(linux_reply):
    scalars, columns = linux_reply
    mount = "/srv/docker/overlay-backups"
    columns["storage_descr"]["31"] = mount

    result, _ = poller._parse_metrics(scalars, columns, 10, 0, None)

    assert [disk["mount"] for disk in result["disks"]] == ["/", mount]


def test_tmp_and_run_lookalikes_stay_listed(linux_reply):
    # /tmp can be a real disk, and only /run itself or paths under it are
    # RAM-backed, not a mount that merely starts with the same letters.
    scalars, columns = linux_reply
    for row, mount in (("41", "/tmp"), ("42", "/runner")):
        columns["storage_descr"][row] = mount
        columns["storage_type"][row] = poller._FIXED_DISK
        columns["storage_units"][row] = 4096
        columns["storage_size"][row] = 1024
        columns["storage_used"][row] = 20

    result, _ = poller._parse_metrics(scalars, columns, 10, 0, None)

    assert {"/tmp", "/runner"} <= {disk["mount"] for disk in result["disks"]}


def test_missing_processor_rows_only_omit_cpu_count(linux_reply):
    scalars, columns = linux_reply
    columns["processor"] = {}
    result, _ = poller._parse_metrics(scalars, columns, 10, 0, None)
    assert result["hostname"] == "ubuntu"
    assert "cpu_count" not in result
    assert "error" not in result


def test_rates_use_counter_deltas_and_elapsed_seconds(linux_reply):
    scalars, columns = linux_reply
    _, first = poller._parse_metrics(scalars, columns, 10, 0, None)
    advance(scalars, columns)
    result, _ = poller._parse_metrics(scalars, columns, 20, 0, first)
    assert result["cpu_percent"] == 20.0
    assert result["network"] == {"enp4s0": {"rx_kbs": 2.5, "tx_kbs": 0.5}}


def test_first_sample_has_no_rates(linux_reply):
    scalars, columns = linux_reply
    result, _ = poller._parse_metrics(scalars, columns, 10, 0, None)
    assert "cpu_percent" not in result
    assert "network" not in result


@pytest.mark.parametrize("trigger", ["uptime", "interface set", "counter wrap", "gap", "settings"])
def test_baseline_resets_for_one_sample(linux_reply, trigger):
    scalars, columns = linux_reply
    if trigger == "counter wrap":
        scalars[poller._CPU[0]] = 2**32 - 1
    _, first = poller._parse_metrics(scalars, columns, 10, 0, None)
    advance(scalars, columns)
    timestamp, settings = 20, 0
    if trigger == "uptime":
        scalars[poller._UPTIME] = 100
    elif trigger == "interface set":
        columns["if_name"]["3"] = "eth1"
        columns["if_rx"]["3"] = columns["if_tx"]["3"] = 4096
    elif trigger == "counter wrap":
        scalars[poller._CPU[0]] %= 2**32
        columns["if_rx"]["2"] = 10
    elif trigger == "gap":
        timestamp = 10 + poller.SNMP_MAX_RATE_GAP_SECONDS + 1
    else:
        settings = 1

    result, second = poller._parse_metrics(scalars, columns, timestamp, settings, first)
    assert "network" not in result
    if trigger == "interface set":
        assert result["cpu_percent"] == 20.0
    else:
        assert "cpu_percent" not in result

    advance(scalars, columns)
    result, _ = poller._parse_metrics(scalars, columns, timestamp + 10, settings, second)
    assert result["cpu_percent"] == 20.0
    assert result["network"]["enp4s0"] == {"rx_kbs": 2.5, "tx_kbs": 0.5}


def test_parser_caps_strings_and_drops_invalid_numbers(linux_reply):
    scalars, columns = linux_reply
    limit = poller.SNMP_MAX_STRING_CHARS
    scalars[poller._SYS_NAME] = ("ä" * (limit + 1)).encode()
    scalars[poller._UPTIME] = float("inf")
    scalars[poller._MEMORY["swap_free"]] = -1
    columns["load"] = {"1": "NaN", "2": "inf", "3": "-1"}
    columns["temp_label"]["1"] = "x" * (limit + 1)
    columns["temp_value"]["2"] = -20000
    columns["storage_size"]["31"] = -1
    result, _ = poller._parse_metrics(scalars, columns, 10, 0, None)
    assert result["hostname"] == "ä" * limit
    assert result["temps"] == [{"label": "x" * limit, "celsius": 45.1}]
    assert [disk["mount"] for disk in result["disks"]] == ["/"]
    assert not {"uptime", "load1", "load5", "load15", "swap_percent"} & result.keys()
