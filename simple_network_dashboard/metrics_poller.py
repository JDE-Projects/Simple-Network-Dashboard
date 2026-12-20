"""
Fetches and parses Node Exporter metrics from a device.
No SSH required — polls http://host:port/metrics directly.
"""

import asyncio
import ipaddress
import math
import re
import socket
import time
import httpx2
from typing import Optional

from simple_network_dashboard.config import METRICS_FETCH_DEADLINE, METRICS_MAX_RESPONSE_BYTES

# Filesystem types that are virtual/pseudo — not worth showing on disk panel
_EXCLUDE_FS = {
    "tmpfs", "devtmpfs", "squashfs", "overlay", "ramfs",
    "proc", "sysfs", "cgroup", "cgroup2", "devpts", "mqueue",
    "hugetlbfs", "pstore", "securityfs", "debugfs", "tracefs",
    "configfs", "fusectl", "bpf", "nsfs", "efivarfs",
}

# Network interfaces to skip (loopback, virtual, container, tunnel)
_EXCLUDE_IFACE = re.compile(
    r"^(lo|veth|docker|br-|virbr|tun|tap|sit|dummy|bond|team|flannel|cali|cilium)"
)

# Block devices whose mounts are never real storage (squashfs images, DSM
# service mounts under /tmp, snap loops)
_EXCLUDE_DEVICE = re.compile(r"^/dev/loop\d+")


# ---------------------------------------------------------------------------
# Metrics target validation
# ---------------------------------------------------------------------------

_MAX_HOST_LENGTH = 253


def is_valid_host_string(host: str) -> bool:
    """Reject an obviously malformed metrics target host string.

    Rejects empty or whitespace-only strings, strings containing whitespace
    or ASCII control characters, and strings longer than 253 characters.
    This is a sanity check, not full hostname DNS syntax validation.
    """
    if not host or not host.strip():
        return False
    if len(host) > _MAX_HOST_LENGTH:
        return False
    for ch in host:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            return False
    return True


def is_allowed_metrics_target(address: str) -> bool:
    """Return whether a parsed IP address is allowed as a metrics target.

    Reject-list, allow-the-rest: rejects loopback, link-local, multicast,
    unspecified, and reserved addresses (IPv4 and IPv6 alike). Everything
    else is allowed, including private ranges, ordinary public/routable
    addresses, IPv6, and carrier-grade NAT space (100.64.0.0/10).

    Deliberately does not use ip.is_private or ip.is_global, since those
    flags have reported CGNAT space inconsistently across Python versions.

    Raises ValueError if `address` does not parse as an IP address. Caller
    is responsible for hostname resolution, which is handled separately.
    """
    ip = ipaddress.ip_address(address)
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return False
    return True


# ---------------------------------------------------------------------------
# Prometheus text format parser
# ---------------------------------------------------------------------------

# One `name="value"` pair plus the comma or closing brace after it. The quoted
# value may hold any character except an unescaped quote, so spaces, commas,
# braces and `=` inside it stay part of the value. Regex matching runs in C,
# which matters because this parses every label on every poll.
_LABEL_PAIR_RE = re.compile(r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"\s*([,}])')
_LABEL_BLOCK_END_RE = re.compile(r"\s*\}")
_METRIC_NAME_RE = re.compile(r"[^\s{]+")
_LABEL_ESCAPE_RE = re.compile(r"\\(.)")
_LABEL_ESCAPES = {"\\": "\\", '"': '"', "n": "\n"}


def _unescape_label(raw: str) -> str:
    """Undo the format's three escapes; any other backslash pair is kept as written."""
    return _LABEL_ESCAPE_RE.sub(lambda m: _LABEL_ESCAPES.get(m.group(1), m.group(0)), raw)


def _parse_label_block(line: str, start: int) -> Optional[tuple[dict, int]]:
    """Read the `{...}` block at `start`. Returns (labels, index after `}`),
    or None if the block is malformed or unterminated."""
    labels: dict = {}
    pos = start + 1
    while True:
        # Closes an empty block, or one with a trailing comma.
        end = _LABEL_BLOCK_END_RE.match(line, pos)
        if end:
            return labels, end.end()
        pair = _LABEL_PAIR_RE.match(line, pos)
        if not pair:
            return None
        name, raw, sep = pair.groups()
        labels[name] = _unescape_label(raw) if "\\" in raw else raw
        pos = pair.end()
        if sep == "}":
            return labels, pos


def _parse(text: str) -> dict:
    """Parse Prometheus text lines into metric entries, skipping malformed lines.
    Returns {metric_name: [{'labels': {}, 'value': float}, ...]}."""
    result: dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        name_match = _METRIC_NAME_RE.match(line)
        if not name_match:
            continue
        name = name_match.group(0)

        labels = {}
        value_start = name_match.end()
        if value_start < len(line) and line[value_start] == "{":
            label_block = _parse_label_block(line, value_start)
            if label_block is None:
                continue
            labels, value_start = label_block

        if value_start >= len(line) or not line[value_start].isspace():
            continue
        fields = line[value_start:].split()
        if len(fields) not in (1, 2):
            continue
        try:
            value = float(fields[0])
            if len(fields) == 2:
                int(fields[1])
        except ValueError:
            continue

        result.setdefault(name, []).append({"labels": labels, "value": value})
    return result


def _scalar(parsed: dict, name: str) -> Optional[float]:
    entries = parsed.get(name, [])
    return entries[0]["value"] if entries else None


def _all_numbers_finite(value) -> bool:
    """Return whether every numeric value nested in value is finite."""
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_all_numbers_finite(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_all_numbers_finite(item) for item in value)
    return True


# ---------------------------------------------------------------------------
# Metric extraction (with delta-based CPU and network rates)
# ---------------------------------------------------------------------------

def extract_metrics(parsed: dict, prev: Optional[dict]) -> dict:
    out: dict = {}
    out["_timestamp"] = time.time()

    # --- System info ---
    uname_entries = parsed.get("node_uname_info", [])
    if uname_entries:
        lbl = uname_entries[0].get("labels", {})
        out["hostname"] = lbl.get("nodename", "")
        out["kernel"]   = lbl.get("release", "")
        out["arch"]     = lbl.get("machine", "")

    boot = _scalar(parsed, "node_boot_time_seconds")
    if boot and math.isfinite(boot):
        s = int(time.time() - boot)
        d, r = divmod(s, 86400)
        h, r = divmod(r, 3600)
        m = r // 60
        if d:
            out["uptime"] = f"{d}d {h}h {m}m"
        elif h:
            out["uptime"] = f"{h}h {m}m"
        else:
            out["uptime"] = f"{m}m"

    # --- Load averages ---
    loads = [(key, _scalar(parsed, metric)) for key, metric in [
        ("load1", "node_load1"), ("load5", "node_load5"), ("load15", "node_load15"),
    ]]
    if all(value is None or math.isfinite(value) for _, value in loads):
        for key, value in loads:
            if value is not None:
                out[key] = round(value, 2)

    # --- CPU ---
    cpu_entries = parsed.get("node_cpu_seconds_total", [])
    if cpu_entries:
        out["cpu_count"] = len({e["labels"].get("cpu") for e in cpu_entries})
        # One counter per (cpu, mode). A repeated series or a non-finite value
        # makes the whole reading unusable, so it is neither shown nor kept as
        # the baseline for the next poll.
        counters = {(e["labels"].get("cpu"), e["labels"].get("mode")): e["value"] for e in cpu_entries}
        if len(counters) == len(cpu_entries) and all(math.isfinite(value) for value in counters.values()):
            out["_cpu_raw"] = counters
        baseline = prev.get("_cpu_raw") if prev else None
        if "_cpu_raw" in out and isinstance(baseline, dict):
            # Usage is only computed against a baseline with the same CPUs and
            # modes whose every counter has grown or held steady. Any counter
            # that went backwards (exporter or kernel reset, a CPU taken
            # offline and back) makes the delta meaningless, so this reading
            # only becomes the new baseline.
            if baseline.keys() == counters.keys():
                deltas = {key: counters[key] - baseline[key] for key in counters}
                if not all(math.isfinite(delta) for delta in deltas.values()):
                    out.pop("_cpu_raw", None)
                elif all(delta >= 0 for delta in deltas.values()):
                    dt = sum(deltas.values())
                    di = sum(delta for (_, mode), delta in deltas.items() if mode == "idle")
                    if not math.isfinite(dt) or not math.isfinite(di):
                        out.pop("_cpu_raw", None)
                    elif dt > 0:
                        out["cpu_percent"] = round((1 - di / dt) * 100, 1)

    # --- Memory ---
    mem_total = _scalar(parsed, "node_memory_MemTotal_bytes")
    mem_avail = _scalar(parsed, "node_memory_MemAvailable_bytes")
    if mem_total and mem_avail is not None and math.isfinite(mem_total) and math.isfinite(mem_avail):
        used = mem_total - mem_avail
        ram_total = mem_total / 1024**3
        ram_used = used / 1024**3
        ram_percent = used / mem_total * 100
        if all(math.isfinite(value) for value in (used, ram_total, ram_used, ram_percent)):
            out["ram_total_gb"] = round(ram_total, 2)
            out["ram_used_gb"] = round(ram_used, 2)
            out["ram_percent"] = round(ram_percent, 1)

    swap_total = _scalar(parsed, "node_memory_SwapTotal_bytes")
    swap_free  = _scalar(parsed, "node_memory_SwapFree_bytes")
    if (swap_total and swap_total > 0 and swap_free is not None
            and math.isfinite(swap_total) and math.isfinite(swap_free)):
        swap_used = swap_total - swap_free
        swap_total_gb = swap_total / 1024**3
        swap_used_gb = swap_used / 1024**3
        swap_percent = swap_used / swap_total * 100
        if all(math.isfinite(value) for value in (swap_used, swap_total_gb, swap_used_gb, swap_percent)):
            out["swap_total_gb"] = round(swap_total_gb, 2)
            out["swap_used_gb"] = round(swap_used_gb, 2)
            out["swap_percent"] = round(swap_percent, 1)

    # --- Disk ---
    avail_map = {
        (e["labels"].get("device"), e["labels"].get("mountpoint")): e["value"]
        for e in parsed.get("node_filesystem_avail_bytes", [])
    }
    seen = set()
    disks = []
    for e in parsed.get("node_filesystem_size_bytes", []):
        lbl = e["labels"]
        fstype     = lbl.get("fstype", "")
        mountpoint = lbl.get("mountpoint", "")
        device     = lbl.get("device", "")
        if fstype in _EXCLUDE_FS or mountpoint in seen:
            continue
        if _EXCLUDE_DEVICE.match(device):
            continue
        seen.add(mountpoint)
        size = e["value"]
        # A filesystem without its matching free-space reading, or with free
        # space outside 0..size, is left off rather than shown at a made-up
        # usage such as 100% used.
        avail = avail_map.get((device, mountpoint))
        if avail is None or not math.isfinite(size) or not math.isfinite(avail) or size <= 0:
            continue
        if avail < 0 or avail > size:
            continue
        used = size - avail
        total_gb = size / 1024**3
        used_gb = used / 1024**3
        percent = used / size * 100
        if not all(math.isfinite(value) for value in (used, total_gb, used_gb, percent)):
            continue
        disks.append({
            "mount":    mountpoint,
            "device":   device,
            "total_gb": round(total_gb, 1),
            "used_gb":  round(used_gb, 1),
            "percent":  round(percent, 1),
        })
    disks.sort(key=lambda d: (0 if d["mount"] == "/" else 1, d["mount"]))
    out["disks"] = disks

    # --- Temperature ---
    temps = []
    for e in parsed.get("node_thermal_zone_temp", []):
        lbl = e["labels"]
        label = lbl.get("type") or f"zone{lbl.get('zone', '?')}"
        if not math.isfinite(e["value"]):
            continue
        c = round(e["value"], 1)
        if c > 0:
            temps.append({"label": label, "celsius": c})

    # hwmon (lm-sensors): use _input sensors only to avoid duplicates
    for e in parsed.get("node_hwmon_temp_celsius", []):
        lbl    = e["labels"]
        sensor = lbl.get("sensor", "")
        if sensor and not sensor.endswith("_input") and not sensor.endswith("temp"):
            # Skip max/crit/alarm sensors — only want the live reading
            if any(sensor.endswith(s) for s in ("_max", "_crit", "_alarm", "_min", "_emergency")):
                continue
        label = lbl.get("name") or sensor or lbl.get("chip", "")
        if not math.isfinite(e["value"]):
            continue
        c = round(e["value"], 1)
        if c > 0:
            temps.append({"label": label, "celsius": c})

    out["temps"] = temps

    # --- Network (delta-based KB/s rates) ---
    rx_map = {e["labels"].get("device"): e["value"] for e in parsed.get("node_network_receive_bytes_total",  [])}
    tx_map = {e["labels"].get("device"): e["value"] for e in parsed.get("node_network_transmit_bytes_total", [])}
    ifaces = (set(rx_map) | set(tx_map)) - {None}
    net_raw = {}
    # Sorted so the stats panel lists interfaces in the same order every time;
    # a set's order changes from one server start to the next.
    for iface in sorted(ifaces):
        if _EXCLUDE_IFACE.match(iface):
            continue
        rx = rx_map.get(iface, 0)
        tx = tx_map.get(iface, 0)
        if not math.isfinite(rx) or not math.isfinite(tx):
            continue
        net_raw[iface] = {"rx": rx, "tx": tx}
    out["_net_raw"] = net_raw

    if prev and "_net_raw" in prev and "_timestamp" in prev:
        elapsed = out["_timestamp"] - prev["_timestamp"]
        if elapsed > 0:
            rates = {}
            for iface, vals in list(net_raw.items()):
                if iface in prev["_net_raw"]:
                    p = prev["_net_raw"][iface]
                    rx_delta = vals["rx"] - p["rx"]
                    tx_delta = vals["tx"] - p["tx"]
                    if not math.isfinite(rx_delta) or not math.isfinite(tx_delta):
                        net_raw.pop(iface)
                        continue
                    rx_kbs = max(0, rx_delta) / elapsed / 1024
                    tx_kbs = max(0, tx_delta) / elapsed / 1024
                    if not math.isfinite(rx_kbs) or not math.isfinite(tx_kbs):
                        net_raw.pop(iface)
                        continue
                    rates[iface] = {"rx_kbs": round(rx_kbs, 1), "tx_kbs": round(tx_kbs, 1)}
            out["network"] = rates

    if not _all_numbers_finite(out):
        return {"error": "invalid metrics"}
    return out


# ---------------------------------------------------------------------------
# Public entry point called by the background polling loop in the application.
# ---------------------------------------------------------------------------

async def _resolve_metrics_hostname(host: str, port: int) -> Optional[str]:
    """Resolve a hostname (not an IP literal) via the event loop's async
    resolver and return the first candidate address that passes
    is_allowed_metrics_target, or None if none do.

    Raises socket.gaierror if resolution fails or returns no results, so the
    caller can distinguish a DNS failure from a resolved-but-blocked target.
    """
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise socket.gaierror("no addresses returned")

    for info in infos:
        candidate = info[4][0]
        if is_allowed_metrics_target(candidate):
            return candidate
    return None


async def fetch_metrics(host: str, port: int = 9100, prev: Optional[dict] = None) -> dict:
    """Fetch Node Exporter metrics for one device. Returns an extracted dict.
    On any failure returns {'error': '<reason>'}.

    One METRICS_FETCH_DEADLINE covers hostname resolution, connection, and
    reading the reply together. A lookup that outlasts it returns
    'dns timeout'; the resolver thread itself runs on until the system
    resolver gives up, but the polling cycle does not wait for it."""
    if not is_valid_host_string(host):
        return {"error": "invalid host"}

    loop = asyncio.get_running_loop()
    deadline = loop.time() + METRICS_FETCH_DEADLINE

    def remaining() -> float:
        return max(0.0, deadline - loop.time())

    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        ip = host if is_allowed_metrics_target(host) else None
        if ip is None:
            return {"error": "blocked"}
    else:
        try:
            ip = await asyncio.wait_for(_resolve_metrics_hostname(host, port), remaining())
        except socket.gaierror:
            return {"error": "dns"}
        except asyncio.TimeoutError:
            return {"error": "dns timeout"}
        if ip is None:
            return {"error": "blocked"}

    host_part = f"[{ip}]" if ipaddress.ip_address(ip).version == 6 else ip
    url = f"http://{host_part}:{port}/metrics"
    async def _fetch() -> dict:
        # trust_env=False: a proxy set in the service environment must never
        # see the device addresses, so requests always go straight to the device.
        async with httpx2.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                content_length = resp.headers.get("Content-Length")
                if content_length is not None:
                    if not content_length.isascii() or not content_length.isdecimal():
                        return {"error": "bad response"}
                    if int(content_length) > METRICS_MAX_RESPONSE_BYTES:
                        return {"error": "response too large"}
                chunks = []
                received = 0
                async for chunk in resp.aiter_bytes():
                    received += len(chunk)
                    if received > METRICS_MAX_RESPONSE_BYTES:
                        return {"error": "response too large"}
                    chunks.append(chunk)
                text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                return extract_metrics(_parse(text), prev)

    try:
        # The fetch gets only the time the lookup left, so a slow lookup plus
        # a reply that trickles in never outlast the deadline together.
        return await asyncio.wait_for(_fetch(), remaining())
    except httpx2.ConnectError:
        return {"error": "unreachable"}
    except httpx2.TimeoutException:
        return {"error": "timeout"}
    except asyncio.TimeoutError:
        return {"error": "timeout"}
    except Exception as e:
        if isinstance(e, httpx2.HTTPStatusError):
            return {"error": f"http status {e.response.status_code}"}
        return {"error": f"failed ({type(e).__name__})"}
