"""Tests for metrics_poller's parser and extract_metrics computed fields.

Covers the single-sample computed values (system info, load, memory, swap,
cpu count, temperatures, uptime formatting) and the two-sample delta paths
(cpu_percent and network rx/tx rates) that depend on a previous sample.
"""

import json
import math

import pytest

from simple_network_dashboard.metrics_poller import _parse, extract_metrics


GB = 1024 ** 3

_MEM_TOTAL = 8 * GB
_MEM_AVAIL = 2 * GB
_SWAP_TOTAL = 2 * GB
_SWAP_FREE = 1 * GB

SAMPLE = f"""
node_uname_info{{nodename="pi5",release="6.6.0",machine="aarch64"}} 1
node_load1 0.10
node_load5 0.20
node_load15 0.30
node_memory_MemTotal_bytes {_MEM_TOTAL}
node_memory_MemAvailable_bytes {_MEM_AVAIL}
node_memory_SwapTotal_bytes {_SWAP_TOTAL}
node_memory_SwapFree_bytes {_SWAP_FREE}
node_cpu_seconds_total{{cpu="0",mode="idle"}} 1000
node_cpu_seconds_total{{cpu="0",mode="user"}} 200
node_cpu_seconds_total{{cpu="1",mode="idle"}} 1100
node_cpu_seconds_total{{cpu="1",mode="user"}} 300
node_cpu_seconds_total{{cpu="2",mode="idle"}} 900
node_cpu_seconds_total{{cpu="2",mode="user"}} 100
node_cpu_seconds_total{{cpu="3",mode="idle"}} 950
node_cpu_seconds_total{{cpu="3",mode="user"}} 150
node_thermal_zone_temp{{type="cpu-thermal"}} 45.0
node_thermal_zone_temp{{type="zone-cold"}} 0
node_hwmon_temp_celsius{{sensor="temp1_input",chip="cpu"}} 50.0
node_hwmon_temp_celsius{{sensor="temp1_max",chip="cpu"}} 90.0
"""


def test_parse_plain_labelled_and_timestamp_metrics():
    parsed = _parse("""
plain_metric 1.5
labelled_metric{label="value"} 2
timestamped_metric 3 1710000000000
""")

    assert parsed == {
        "plain_metric": [{"labels": {}, "value": 1.5}],
        "labelled_metric": [{"labels": {"label": "value"}, "value": 2.0}],
        "timestamped_metric": [{"labels": {}, "value": 3.0}],
    }


def test_parse_space_in_label_value_and_extract_disk():
    parsed = _parse("""
node_filesystem_size_bytes{device="/dev/sdb1",fstype="ext4",mountpoint="/media/My Drive"} 1.2e+11
node_filesystem_avail_bytes{device="/dev/sdb1",fstype="ext4",mountpoint="/media/My Drive"} 6e+10
""")

    assert parsed["node_filesystem_size_bytes"][0]["labels"]["mountpoint"] == "/media/My Drive"
    disks = extract_metrics(parsed, None)["disks"]
    assert [(disk["device"], disk["mount"]) for disk in disks] == [("/dev/sdb1", "/media/My Drive")]


def test_parse_unescapes_label_values():
    parsed = _parse(r'example{quote="a\"b",slash="a\\b",newline="a\nb"} 1')

    assert parsed["example"][0]["labels"] == {
        "quote": 'a"b',
        "slash": "a\\b",
        "newline": "a\nb",
    }


def test_parse_delimiters_inside_quoted_label_value():
    parsed = _parse(r'example{value="one,two{three}=four"} 1')

    assert parsed["example"][0]["labels"]["value"] == "one,two{three}=four"


def test_parse_accepts_nan_and_infinities():
    parsed = _parse("""
nan_metric NaN
positive_infinity +Inf
negative_infinity -Inf
""")

    assert math.isnan(parsed["nan_metric"][0]["value"])
    assert parsed["positive_infinity"][0]["value"] == math.inf
    assert parsed["negative_infinity"][0]["value"] == -math.inf


def test_parse_skips_malformed_lines_and_keeps_valid_neighbors():
    parsed = _parse("""
before 1
unterminated_quote{label="value} 2
unterminated_block{label="value" 3
missing_value{label="value"}
non_numeric{label="value"} nope
too_many_fields{label="value"} 1 2 3
after 4
""")

    assert parsed == {
        "before": [{"labels": {}, "value": 1.0}],
        "after": [{"labels": {}, "value": 4.0}],
    }


def test_system_info_from_uname_labels():
    out = extract_metrics(_parse(SAMPLE), None)
    assert out["hostname"] == "pi5"
    assert out["kernel"] == "6.6.0"
    assert out["arch"] == "aarch64"


def test_load_averages_rounded():
    out = extract_metrics(_parse(SAMPLE), None)
    assert out["load1"] == 0.1
    assert out["load5"] == 0.2
    assert out["load15"] == 0.3


def test_memory_totals_and_percent():
    out = extract_metrics(_parse(SAMPLE), None)
    assert out["ram_total_gb"] == 8.0
    assert out["ram_used_gb"] == 6.0
    assert out["ram_percent"] == 75.0


def test_swap_totals_and_percent():
    out = extract_metrics(_parse(SAMPLE), None)
    assert out["swap_total_gb"] == 2.0
    assert out["swap_used_gb"] == 1.0
    assert out["swap_percent"] == 50.0


def test_swap_absent_when_swap_total_zero():
    text = SAMPLE.replace(
        f"node_memory_SwapTotal_bytes {_SWAP_TOTAL}",
        "node_memory_SwapTotal_bytes 0",
    )
    out = extract_metrics(_parse(text), None)
    assert "swap_total_gb" not in out
    assert "swap_used_gb" not in out
    assert "swap_percent" not in out


def test_cpu_count_from_distinct_cpu_labels():
    out = extract_metrics(_parse(SAMPLE), None)
    assert out["cpu_count"] == 4


def test_temperatures_normal_zero_and_max_sensor():
    out = extract_metrics(_parse(SAMPLE), None)
    labels = {t["label"]: t["celsius"] for t in out["temps"]}
    assert labels.get("cpu-thermal") == 45.0
    assert labels.get("temp1_input") == 50.0
    assert "zone-cold" not in labels
    assert "temp1_max" not in labels


def test_uptime_days_hours_minutes(monkeypatch):
    fixed = 1_700_000_000.0
    monkeypatch.setattr("simple_network_dashboard.metrics_poller.time.time", lambda: fixed)
    elapsed = 2 * 86400 + 3 * 3600 + 4 * 60
    text = f"node_boot_time_seconds {fixed - elapsed}"
    out = extract_metrics(_parse(text), None)
    assert out["uptime"] == "2d 3h 4m"


def test_uptime_hours_minutes(monkeypatch):
    fixed = 1_700_000_000.0
    monkeypatch.setattr("simple_network_dashboard.metrics_poller.time.time", lambda: fixed)
    elapsed = 5 * 3600 + 6 * 60
    text = f"node_boot_time_seconds {fixed - elapsed}"
    out = extract_metrics(_parse(text), None)
    assert out["uptime"] == "5h 6m"


def test_uptime_minutes_only(monkeypatch):
    fixed = 1_700_000_000.0
    monkeypatch.setattr("simple_network_dashboard.metrics_poller.time.time", lambda: fixed)
    elapsed = 7 * 60
    text = f"node_boot_time_seconds {fixed - elapsed}"
    out = extract_metrics(_parse(text), None)
    assert out["uptime"] == "7m"


def test_cpu_percent_from_two_samples():
    sample1 = """
node_cpu_seconds_total{cpu="0",mode="idle"} 1000
node_cpu_seconds_total{cpu="0",mode="user"} 200
node_cpu_seconds_total{cpu="1",mode="idle"} 1100
node_cpu_seconds_total{cpu="1",mode="user"} 300
"""
    sample2 = """
node_cpu_seconds_total{cpu="0",mode="idle"} 1050
node_cpu_seconds_total{cpu="0",mode="user"} 250
node_cpu_seconds_total{cpu="1",mode="idle"} 1150
node_cpu_seconds_total{cpu="1",mode="user"} 350
"""
    prev = extract_metrics(_parse(sample1), None)
    out = extract_metrics(_parse(sample2), prev)

    # total delta = 200, idle delta = 100
    assert out["cpu_percent"] == round((1 - 100 / 200) * 100, 1)
    assert out["cpu_percent"] == 50.0


def test_network_rates_from_two_samples(monkeypatch):
    times = iter([1000.0, 1010.0])
    monkeypatch.setattr("simple_network_dashboard.metrics_poller.time.time", lambda: next(times))

    sample1 = """
node_network_receive_bytes_total{device="eth0"} 1000000
node_network_transmit_bytes_total{device="eth0"} 500000
"""
    rx_delta = 102400
    tx_delta = 51200
    sample2 = f"""
node_network_receive_bytes_total{{device="eth0"}} {1000000 + rx_delta}
node_network_transmit_bytes_total{{device="eth0"}} {500000 + tx_delta}
"""
    prev = extract_metrics(_parse(sample1), None)
    out = extract_metrics(_parse(sample2), prev)

    elapsed = 10.0
    assert out["network"]["eth0"]["rx_kbs"] == round(rx_delta / elapsed / 1024, 1)
    assert out["network"]["eth0"]["tx_kbs"] == round(tx_delta / elapsed / 1024, 1)
    assert out["network"]["eth0"]["rx_kbs"] == 10.0
    assert out["network"]["eth0"]["tx_kbs"] == 5.0


def test_network_interfaces_listed_in_name_order():
    # Eight names, so an unsorted result passing by chance is about 1 in 40,000.
    names = ["wlan0", "eth1", "wg0", "end0", "eth0", "enp1s0", "usb0", "eth2"]

    def sample(offset):
        return "\n".join(
            f'node_network_receive_bytes_total{{device="{name}"}} {offset}\n'
            f'node_network_transmit_bytes_total{{device="{name}"}} {offset}'
            for name in names
        )

    prev = extract_metrics(_parse(sample(1000)), None)
    prev["_timestamp"] -= 1
    out = extract_metrics(_parse(sample(2000)), prev)

    assert list(out["network"]) == sorted(names)


_BAD_VALUES = ["NaN", "+Inf", "-Inf"]


@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_boot_time_omits_uptime(bad):
    out = extract_metrics(_parse(f"node_uname_info{{nodename=\"pi5\"}} 1\nnode_boot_time_seconds {bad}\nnode_load1 0.5"), None)

    assert "uptime" not in out
    assert out["hostname"] == "pi5"
    assert out["load1"] == 0.5


@pytest.mark.parametrize("metric", ["node_load1", "node_load5", "node_load15"])
@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_load_omits_all_three(metric, bad):
    text = SAMPLE.replace(f"{metric} " + {"node_load1": "0.10", "node_load5": "0.20", "node_load15": "0.30"}[metric], f"{metric} {bad}")
    out = extract_metrics(_parse(text), None)

    assert not {"load1", "load5", "load15"} & out.keys()


@pytest.mark.parametrize("mode", ["idle", "user"])
@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_cpu_counter_skips_sample(mode, bad):
    previous = extract_metrics(_parse(SAMPLE), None)
    text = SAMPLE.replace(f'cpu="0",mode="{mode}"}} 1000' if mode == "idle" else f'cpu="0",mode="{mode}"}} 200', f'cpu="0",mode="{mode}"}} {bad}')
    out = extract_metrics(_parse(text), previous)

    assert out["cpu_count"] == 4
    assert "_cpu_raw" not in out
    assert "cpu_percent" not in out


@pytest.mark.parametrize("metric", ["node_memory_MemTotal_bytes", "node_memory_MemAvailable_bytes"])
@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_memory_omits_only_ram(metric, bad):
    text = SAMPLE.replace(f"{metric} " + str(_MEM_TOTAL if metric.endswith("Total_bytes") else _MEM_AVAIL), f"{metric} {bad}")
    out = extract_metrics(_parse(text), None)

    assert not {"ram_total_gb", "ram_used_gb", "ram_percent"} & out.keys()
    assert out["swap_percent"] == 50.0


@pytest.mark.parametrize("metric", ["node_memory_SwapTotal_bytes", "node_memory_SwapFree_bytes"])
@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_swap_omits_only_swap(metric, bad):
    text = SAMPLE.replace(f"{metric} " + str(_SWAP_TOTAL if metric.endswith("Total_bytes") else _SWAP_FREE), f"{metric} {bad}")
    out = extract_metrics(_parse(text), None)

    assert not {"swap_total_gb", "swap_used_gb", "swap_percent"} & out.keys()
    assert out["ram_percent"] == 75.0


@pytest.mark.parametrize("metric", ["node_filesystem_size_bytes", "node_filesystem_avail_bytes"])
@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_disk_omits_only_that_disk(metric, bad):
    text = f'''
node_filesystem_size_bytes{{device="/dev/a",fstype="ext4",mountpoint="/a"}} {bad if metric.endswith("size_bytes") else 100 * GB}
node_filesystem_avail_bytes{{device="/dev/a",fstype="ext4",mountpoint="/a"}} {bad if metric.endswith("avail_bytes") else 25 * GB}
node_filesystem_size_bytes{{device="/dev/b",fstype="ext4",mountpoint="/b"}} {100 * GB}
node_filesystem_avail_bytes{{device="/dev/b",fstype="ext4",mountpoint="/b"}} {25 * GB}
'''
    disks = extract_metrics(_parse(text), None)["disks"]

    assert [disk["mount"] for disk in disks] == ["/b"]
    assert disks[0]["percent"] == 75.0


@pytest.mark.parametrize("metric", ["node_thermal_zone_temp", "node_hwmon_temp_celsius"])
@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_temperature_skips_only_that_sensor(metric, bad):
    text = f'''
node_thermal_zone_temp{{type="thermal-bad"}} {bad if metric == "node_thermal_zone_temp" else 40}
node_thermal_zone_temp{{type="thermal-good"}} 41
node_hwmon_temp_celsius{{sensor="temp1_input",chip="bad"}} {bad if metric == "node_hwmon_temp_celsius" else 42}
node_hwmon_temp_celsius{{sensor="temp2_input",chip="good"}} 43
'''
    labels = {temp["label"] for temp in extract_metrics(_parse(text), None)["temps"]}

    assert "thermal-good" in labels and "temp2_input" in labels
    assert ("thermal-bad" in labels) is (metric != "node_thermal_zone_temp")
    assert ("temp1_input" in labels) is (metric != "node_hwmon_temp_celsius")


@pytest.mark.parametrize("metric", ["node_network_receive_bytes_total", "node_network_transmit_bytes_total"])
@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_non_finite_network_omits_only_that_interface(monkeypatch, metric, bad):
    monkeypatch.setattr("simple_network_dashboard.metrics_poller.time.time", iter([1000.0, 1010.0]).__next__)
    previous = extract_metrics(_parse('node_network_receive_bytes_total{device="bad"} 100\nnode_network_transmit_bytes_total{device="bad"} 100\nnode_network_receive_bytes_total{device="good"} 100\nnode_network_transmit_bytes_total{device="good"} 100'), None)
    text = f'''
node_network_receive_bytes_total{{device="bad"}} {bad if metric.endswith("receive_bytes_total") else 200}
node_network_transmit_bytes_total{{device="bad"}} {bad if metric.endswith("transmit_bytes_total") else 200}
node_network_receive_bytes_total{{device="good"}} 200
node_network_transmit_bytes_total{{device="good"}} 200
'''
    out = extract_metrics(_parse(text), previous)

    assert "bad" not in out["_net_raw"]
    assert "bad" not in out["network"]
    assert out["network"]["good"] == {"rx_kbs": 0.0, "tx_kbs": 0.0}


def test_cpu_recovers_good_bad_good_good():
    good_one = 'node_cpu_seconds_total{cpu="0",mode="idle"} 100\nnode_cpu_seconds_total{cpu="0",mode="user"} 100'
    bad = 'node_cpu_seconds_total{cpu="0",mode="idle"} NaN\nnode_cpu_seconds_total{cpu="0",mode="user"} 200'
    good_two = 'node_cpu_seconds_total{cpu="0",mode="idle"} 200\nnode_cpu_seconds_total{cpu="0",mode="user"} 200'
    good_three = 'node_cpu_seconds_total{cpu="0",mode="idle"} 300\nnode_cpu_seconds_total{cpu="0",mode="user"} 300'
    one = extract_metrics(_parse(good_one), None)
    two = extract_metrics(_parse(bad), one)
    three = extract_metrics(_parse(good_two), two)
    four = extract_metrics(_parse(good_three), three)

    assert "cpu_percent" not in two and "cpu_percent" not in three
    assert four["cpu_percent"] == 50.0


def test_network_recovers_good_bad_good_good(monkeypatch):
    monkeypatch.setattr("simple_network_dashboard.metrics_poller.time.time", iter([1000.0, 1010.0, 1020.0, 1030.0]).__next__)

    def sample(bad=False, value=100):
        return _parse(f'''node_network_receive_bytes_total{{device="bad"}} {"NaN" if bad else value}
node_network_transmit_bytes_total{{device="bad"}} {value}
node_network_receive_bytes_total{{device="good"}} {value}
node_network_transmit_bytes_total{{device="good"}} {value}''')

    one = extract_metrics(sample(value=100), None)
    two = extract_metrics(sample(bad=True, value=200), one)
    three = extract_metrics(sample(value=300), two)
    four = extract_metrics(sample(value=400), three)

    assert "bad" not in two["_net_raw"] and "bad" not in two["network"]
    assert "bad" not in three["network"]
    assert four["network"]["bad"] == {"rx_kbs": 0.0, "tx_kbs": 0.0}
    assert all("good" in sample["network"] for sample in (two, three, four))


@pytest.mark.parametrize(
    ("previous", "text"),
    [
        ({"_cpu_raw": {("0", "idle"): 0, ("0", "user"): 0}}, 'node_cpu_seconds_total{cpu="0",mode="idle"} 1e308\nnode_cpu_seconds_total{cpu="0",mode="user"} 1e308'),
        ({"_cpu_raw": {("0", "idle"): -1e308}}, 'node_cpu_seconds_total{cpu="0",mode="idle"} 1e308'),
    ],
)
def test_overflowing_cpu_values_skip_sample(previous, text):
    out = extract_metrics(_parse(text), previous)

    assert "_cpu_raw" not in out
    assert "cpu_percent" not in out


def _cpu(counters):
    return "\n".join(
        f'node_cpu_seconds_total{{cpu="{cpu}",mode="{mode}"}} {value}'
        for (cpu, mode), value in counters.items()
    )


_CPU_BASE = {("0", "idle"): 1000, ("0", "user"): 100, ("1", "idle"): 1000, ("1", "user"): 100}


@pytest.mark.parametrize(
    "after",
    [
        # One CPU's counters restart while the other keeps running.
        {("0", "idle"): 1001, ("0", "user"): 1300, ("1", "idle"): 0, ("1", "user"): 0},
        # Only the idle counter goes backwards.
        {("0", "idle"): 900, ("0", "user"): 200, ("1", "idle"): 1000, ("1", "user"): 200},
        # Every counter restarts (exporter or host restart).
        {("0", "idle"): 5, ("0", "user"): 1, ("1", "idle"): 5, ("1", "user"): 1},
        # A CPU disappears.
        {("0", "idle"): 1050, ("0", "user"): 150},
        # A CPU appears.
        {**_CPU_BASE, ("2", "idle"): 50, ("2", "user"): 5},
        # A mode appears.
        {**_CPU_BASE, ("0", "system"): 10},
    ],
    ids=["one-cpu-reset", "idle-backwards", "all-reset", "cpu-removed", "cpu-added", "mode-added"],
)
def test_reset_or_changed_cpu_counters_skip_usage_then_recover(after):
    first = extract_metrics(_parse(_cpu(_CPU_BASE)), None)
    second = extract_metrics(_parse(_cpu(after)), first)
    # Each counter grows by 10, so busy time is the share of non-idle counters.
    third = extract_metrics(_parse(_cpu({key: value + 10 for key, value in after.items()})), second)
    busy = sum(1 for _, mode in after if mode != "idle") / len(after) * 100

    assert "cpu_percent" not in second
    assert second["_cpu_raw"] == after
    assert third["cpu_percent"] == round(busy, 1)


def test_cpu_usage_stays_within_0_and_100_across_many_samples():
    readings = [
        _CPU_BASE,
        {("0", "idle"): 1000, ("0", "user"): 200, ("1", "idle"): 1000, ("1", "user"): 200},
        {("0", "idle"): 1100, ("0", "user"): 200, ("1", "idle"): 1100, ("1", "user"): 200},
    ]
    previous = None
    percents = []
    for reading in readings:
        previous = extract_metrics(_parse(_cpu(reading)), previous)
        percents.append(previous.get("cpu_percent"))

    assert percents == [None, 100.0, 0.0]


def test_repeated_cpu_series_is_not_used_as_baseline():
    text = _cpu(_CPU_BASE) + '\nnode_cpu_seconds_total{cpu="0",mode="idle"} 5'
    out = extract_metrics(_parse(text), None)

    assert out["cpu_count"] == 2
    assert "_cpu_raw" not in out


def test_old_style_cpu_baseline_is_replaced_without_usage():
    out = extract_metrics(_parse(_cpu(_CPU_BASE)), {"_cpu_raw": {"total": 1, "idle": 0}})

    assert "cpu_percent" not in out
    assert out["_cpu_raw"] == _CPU_BASE


@pytest.mark.parametrize(
    "avail_line",
    [
        "",
        'node_filesystem_avail_bytes{device="/dev/other",fstype="ext4",mountpoint="/a"} 1',
        'node_filesystem_avail_bytes{device="/dev/a",fstype="ext4",mountpoint="/other"} 1',
        f'node_filesystem_avail_bytes{{device="/dev/a",fstype="ext4",mountpoint="/a"}} {-1 * GB}',
        f'node_filesystem_avail_bytes{{device="/dev/a",fstype="ext4",mountpoint="/a"}} {101 * GB}',
    ],
    ids=["missing", "other-device", "other-mount", "negative", "over-size"],
)
def test_disk_without_matching_valid_free_space_is_left_off(avail_line):
    text = f'''
node_filesystem_size_bytes{{device="/dev/a",fstype="ext4",mountpoint="/a"}} {100 * GB}
{avail_line}
node_filesystem_size_bytes{{device="/dev/b",fstype="ext4",mountpoint="/b"}} {100 * GB}
node_filesystem_avail_bytes{{device="/dev/b",fstype="ext4",mountpoint="/b"}} {25 * GB}
'''
    disks = extract_metrics(_parse(text), None)["disks"]

    assert [disk["mount"] for disk in disks] == ["/b"]
    assert disks[0]["percent"] == 75.0


def test_disk_returns_once_free_space_is_reported_again():
    size = f'node_filesystem_size_bytes{{device="/dev/a",fstype="ext4",mountpoint="/a"}} {100 * GB}'
    avail = f'node_filesystem_avail_bytes{{device="/dev/a",fstype="ext4",mountpoint="/a"}} {100 * GB}'

    assert extract_metrics(_parse(size), None)["disks"] == []
    disks = extract_metrics(_parse(f"{size}\n{avail}"), None)["disks"]
    assert [(disk["mount"], disk["percent"]) for disk in disks] == [("/a", 0.0)]


def test_overflowing_negative_network_delta_is_not_zero(monkeypatch):
    monkeypatch.setattr("simple_network_dashboard.metrics_poller.time.time", lambda: 10.0)
    prev = {"_timestamp": 0.0, "_net_raw": {"eth0": {"rx": 1e308, "tx": 1}}}
    out = extract_metrics(_parse('node_network_receive_bytes_total{device="eth0"} -1e308\nnode_network_transmit_bytes_total{device="eth0"} 2'), prev)

    assert "eth0" not in out["_net_raw"]
    assert "eth0" not in out["network"]


def test_overflowing_memory_omits_ram():
    out = extract_metrics(_parse('node_memory_MemTotal_bytes 1e308\nnode_memory_MemAvailable_bytes -1e308'), None)

    assert not {"ram_total_gb", "ram_used_gb", "ram_percent"} & out.keys()


def test_backstop_returns_invalid_metrics_error(monkeypatch):
    monkeypatch.setattr("simple_network_dashboard.metrics_poller._all_numbers_finite", lambda _value: False)

    assert extract_metrics(_parse("node_load1 0.5"), None) == {"error": "invalid metrics"}


@pytest.mark.parametrize("bad", _BAD_VALUES)
def test_all_single_non_finite_inputs_give_strict_json(bad):
    parsed = _parse(SAMPLE + '''
node_boot_time_seconds 100
node_filesystem_size_bytes{device="/dev/a",fstype="ext4",mountpoint="/a"} 1000
node_filesystem_avail_bytes{device="/dev/a",fstype="ext4",mountpoint="/a"} 500
node_network_receive_bytes_total{device="eth0"} 100
node_network_transmit_bytes_total{device="eth0"} 100
''')
    for entries in parsed.values():
        for entry in entries:
            original = entry["value"]
            entry["value"] = float(bad.replace("+Inf", "inf").replace("-Inf", "-inf"))
            out = extract_metrics(parsed, None)
            public = {key: value for key, value in out.items() if not key.startswith("_")}
            json.dumps(public, allow_nan=False)
            entry["value"] = original
