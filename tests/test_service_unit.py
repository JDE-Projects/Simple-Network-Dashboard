"""The systemd unit the installer writes: service basics and sandbox settings."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _find_bash() -> str | None:
    if os.name == "nt":
        candidate = Path(r"C:\Program Files\Git\bin\bash.exe")
        if candidate.exists():
            return str(candidate)
    return shutil.which("bash")


BASH = _find_bash()


def _written_unit() -> dict[str, list[str]]:
    """Run the installer's write_service_unit into a temporary file and return
    each setting's values, in order, keyed by setting name."""
    if BASH is None:
        pytest.skip("Bash is required to run the installer's unit writer")
    result = subprocess.run(
        [
            BASH, "--noprofile", "--norc", "-c",
            'source ./install.sh\n'
            'tmp=$(mktemp -d)\n'
            'UNIT_DEST="$tmp/unit.service"\n'
            'PORT=3007\n'
            'PUBLIC_ORIGIN="https://10.0.0.4:8443"\n'
            'write_service_unit || exit 10\n'
            'cat "$UNIT_DEST"\n'
            'rm -rf "$tmp"\n',
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    settings: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        settings.setdefault(key, []).append(value)
    return settings


def test_unit_keeps_service_basics() -> None:
    unit = _written_unit()

    assert unit["User"] == ["snd"]
    assert unit["ExecStart"] == [
        "/opt/simple-network-dashboard/venv/bin/python -m simple_network_dashboard --port 3007"
    ]
    assert unit["Environment"] == ["SND_PUBLIC_ORIGIN=https://10.0.0.4:8443"]
    assert unit["Restart"] == ["always"]
    assert unit["UMask"] == ["0077"]


def test_unit_allows_writes_only_to_data_and_log_folders() -> None:
    unit = _written_unit()

    assert unit["ProtectSystem"] == ["strict"]
    assert unit["ReadWritePaths"] == [
        "/var/lib/simple-network-dashboard /var/log/simple-network-dashboard"
    ]
    assert unit["ProtectHome"] == ["yes"]
    assert unit["PrivateTmp"] == ["yes"]
    assert "ReadWriteDirectories" not in unit
    assert "StateDirectory" not in unit
    assert "LogsDirectory" not in unit


def test_unit_drops_privileges_and_kernel_access() -> None:
    unit = _written_unit()

    for setting in (
        "NoNewPrivileges",
        "PrivateDevices",
        "ProtectKernelTunables",
        "ProtectKernelModules",
        "ProtectKernelLogs",
        "ProtectControlGroups",
        "ProtectClock",
        "ProtectHostname",
        "RestrictSUIDSGID",
        "RestrictRealtime",
        "RestrictNamespaces",
        "LockPersonality",
    ):
        assert unit[setting] == ["yes"], setting
    assert unit["CapabilityBoundingSet"] == [""]
    assert unit["ProtectProc"] == ["invisible"]
    assert unit["SystemCallArchitectures"] == ["native"]
    assert unit["SystemCallFilter"] == ["@system-service"]
    assert unit["SystemCallErrorNumber"] == ["EPERM"]


def test_unit_keeps_network_types_the_dashboard_uses() -> None:
    unit = _written_unit()

    assert unit["RestrictAddressFamilies"] == ["AF_INET AF_INET6 AF_UNIX AF_NETLINK"]
    # Device addresses can be anywhere on the LAN, so no address allow list.
    assert "IPAddressAllow" not in unit
    assert "IPAddressDeny" not in unit
    # The SSH encryption libraries can need memory that is both written and run.
    assert "MemoryDenyWriteExecute" not in unit
