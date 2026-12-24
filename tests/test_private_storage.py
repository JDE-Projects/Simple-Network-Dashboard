"""Executable contracts for private runtime storage and file permissions."""

from __future__ import annotations

import asyncio
import builtins
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess

from simple_network_dashboard import config, debug_log, host_keys, main, persistence, runtime_state
import pytest


ROOT = Path(__file__).resolve().parents[1]


def _device(device_id: str) -> dict:
    return {"id": device_id, "name": "Name", "host": "host.example", "username": "user"}


def _normalized(device_id: str) -> dict:
    return {
        **_device(device_id), "commands": [], "metrics_port": 9100,
        "node_exporter": True, "snmp": {"enabled": False, "port": 161},
    }


def _devices_json(*device_ids: str) -> str:
    return json.dumps({"devices": [_device(i) for i in device_ids]})


def _find_bash() -> str | None:
    if os.name == "nt":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        if git_bash.exists():
            return str(git_bash)
    return shutil.which("bash")


BASH = _find_bash()


def _run_installer_contract(body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise installer storage contracts")
    script = f"""
source ./install.sh
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT
APP_DIR="$TEST_ROOT/app"
DATA_DIR="$TEST_ROOT/data"
LOG_DIR="$TEST_ROOT/log"
SNMP_CREDENTIALS_FILE="$DATA_DIR/snmp-credentials.json"
chown() {{ :; }}
python3() {{ :; }}
{body}
"""
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_uninstaller_contract(body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise uninstaller storage contracts")
    script = f"""
source ./uninstall.sh
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT
DATA_DIR="$TEST_ROOT/data"
BACKUP_DIR="$TEST_ROOT/backup"
runuser() {{ [ "$1 $2 $3" = '-u snd --' ] || return 1; shift 3; "$@"; }}
{body}
"""
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_fresh_install_does_not_import_legacy_runtime_files() -> None:
    result = _run_installer_contract(
        """
mkdir -p "$APP_DIR"
printf legacy > "$APP_DIR/devices.json"
printf legacy > "$APP_DIR/known_hosts"
ACCOUNT_STATE=fresh
repair_runtime_storage
printf 'devices=%s known_hosts=%s\\n' \
  "$(test -e "$DATA_DIR/devices.json" && echo yes || echo no)" \
  "$(test -e "$DATA_DIR/known_hosts" && echo yes || echo no)"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "devices=no known_hosts=no" in result.stdout


def test_update_migrates_legacy_files_without_overwriting_destination() -> None:
    result = _run_installer_contract(
        """
mkdir -p "$APP_DIR" "$DATA_DIR"
printf legacy-devices > "$APP_DIR/devices.json"
printf legacy-hosts > "$APP_DIR/known_hosts"
printf existing > "$DATA_DIR/devices.json"
ACCOUNT_STATE=managed-update
repair_runtime_storage
printf 'devices=%s hosts=%s legacy_devices=%s\\n' \
  "$(cat "$DATA_DIR/devices.json")" "$(cat "$DATA_DIR/known_hosts")" \
  "$(test -e "$APP_DIR/devices.json" && echo yes || echo no)"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "devices=existing hosts=legacy-hosts legacy_devices=yes" in result.stdout


def test_installer_rejects_symlink_legacy_source_before_runtime_mutation() -> None:
    result = _run_installer_contract(
        """
mkdir -p "$APP_DIR"
printf legacy > "$APP_DIR/devices.json"
chown() { printf chown >> "$TEST_ROOT/mutations"; }
chmod() { printf chmod >> "$TEST_ROOT/mutations"; }
mv() { printf mv >> "$TEST_ROOT/mutations"; }
is_safe_runtime_file() {
  if [ "$1" = "$APP_DIR/devices.json" ]; then return 1; fi
  return 0
}
ACCOUNT_STATE=managed-update
if repair_runtime_storage; then exit 10; fi
printf 'data=%s mutations=%s\\n' \
  "$(test -e "$DATA_DIR" && echo yes || echo no)" \
  "$(test -e "$TEST_ROOT/mutations" && cat "$TEST_ROOT/mutations" || echo none)"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "legacy runtime file" in result.stdout
    assert "data=no mutations=none" in result.stdout


def test_installer_rejects_symlink_destination_before_runtime_mutation() -> None:
    result = _run_installer_contract(
        """
mkdir -p "$DATA_DIR"
printf destination > "$DATA_DIR/devices.json"
chown() { printf chown >> "$TEST_ROOT/mutations"; }
chmod() { printf chmod >> "$TEST_ROOT/mutations"; }
mv() { printf mv >> "$TEST_ROOT/mutations"; }
is_safe_runtime_file() {
  if [ "$1" = "$DATA_DIR/devices.json" ]; then return 1; fi
  return 0
}
ACCOUNT_STATE=managed-update
if repair_runtime_storage; then exit 10; fi
printf 'mutations=%s\\n' "$(test -e "$TEST_ROOT/mutations" && cat "$TEST_ROOT/mutations" || echo none)"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "private runtime file" in result.stdout
    assert "mutations=none" in result.stdout


def test_installer_rejects_unsafe_snmp_login_file_before_runtime_mutation() -> None:
    result = _run_installer_contract(
        """
mkdir -p "$DATA_DIR"
printf '{}' > "$DATA_DIR/snmp-credentials.json"
chown() { printf chown >> "$TEST_ROOT/mutations"; }
chmod() { printf chmod >> "$TEST_ROOT/mutations"; }
mv() { printf mv >> "$TEST_ROOT/mutations"; }
is_safe_runtime_file() {
  if [ "$1" = "$DATA_DIR/snmp-credentials.json" ]; then return 1; fi
  return 0
}
ACCOUNT_STATE=managed-update
if repair_runtime_storage; then exit 10; fi
printf 'mutations=%s\\n' "$(test -e "$TEST_ROOT/mutations" && cat "$TEST_ROOT/mutations" || echo none)"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "snmp-credentials.json is unsafe" in result.stdout
    assert "mutations=none" in result.stdout


def test_installer_repairs_snmp_login_file_ownership_and_mode() -> None:
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    metadata = installer.split("repair_runtime_storage_metadata() {", 1)[1].split("\nPY\n", 1)[0]
    repaired = metadata.split("for filename in (", 1)[1].split(")", 1)[0]
    assert '"snmp-credentials.json"' in repaired


def test_installer_writes_restrictive_systemd_mask() -> None:
    assert "UMask=0077" in (ROOT / "install.sh").read_text(encoding="utf-8")


def test_installer_repairs_metadata_through_non_dereferencing_descriptors() -> None:
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "os.O_NOFOLLOW" in installer
    assert 'mv -nT -- "$APP_DIR/$legacy_file" "$destination"' in installer
    assert "os.fchown(fd, uid, gid)" in installer
    assert "os.fchmod(fd, 0o600)" in installer
    assert 'chown snd:snd "$DATA_DIR"' not in installer


def test_devices_save_uses_private_temp_file_and_atomic_replace(monkeypatch) -> None:
    events = []
    temp_path = os.path.join(persistence.DATA_DIR, ".devices-test.tmp")
    file = _AtomicTextFile(events, 11)
    monkeypatch.setattr(
        persistence.tempfile,
        "mkstemp",
        lambda **kwargs: events.append(("mkstemp", kwargs)) or (11, temp_path),
    )
    monkeypatch.setattr(main.os, "fchmod", lambda fd, mode: events.append(("fchmod", fd, mode)))
    monkeypatch.setattr(main.os, "fdopen", lambda fd, *_args, **_kwargs: events.append(("fdopen", fd)) or file)
    monkeypatch.setattr(main.os, "fsync", lambda fd: events.append(("fsync", fd)))
    monkeypatch.setattr(main.os, "replace", lambda source, target: events.append(("replace", source, target)))
    monkeypatch.setattr(main.os, "open", lambda path, flags: events.append(("open", path, flags)) or 12)
    monkeypatch.setattr(main.os, "close", lambda fd: events.append(("close", fd)))
    monkeypatch.setattr(main.os.path, "exists", lambda _path: False)
    monkeypatch.setattr(runtime_state, "_devices_cache", ["old"])

    devices = [_device("new")]
    assert persistence._save(devices)
    directory_sync_events = []
    if os.name != "nt":
        directory_sync_events = [
            ("open", persistence.DATA_DIR, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)),
            ("fsync", 12),
            ("close", 12),
        ]
    assert events == [
        ("mkstemp", {"prefix": ".devices-", "suffix": ".tmp", "dir": persistence.DATA_DIR}),
        ("fchmod", 11, 0o600),
        ("fdopen", 11),
        ("flush",),
        ("fsync", 11),
        ("close-file",),
        ("replace", temp_path, persistence.DEVICES_FILE),
        *directory_sync_events,
        ("mkstemp", {"prefix": ".devices-", "suffix": ".tmp", "dir": persistence.DATA_DIR}),
        ("fchmod", 11, 0o600),
        ("fdopen", 11),
        ("flush",),
        ("fsync", 11),
        ("close-file",),
        ("replace", temp_path, f"{persistence.DEVICES_FILE}.bak"),
        *directory_sync_events,
    ]
    assert runtime_state._devices_cache == [_normalized("new")]


def test_fsync_data_directory_skips_windows_and_syncs_other_platforms(monkeypatch) -> None:
    events = []
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    monkeypatch.setattr(main.os, "open", lambda path, open_flags: events.append(("open", path, open_flags)) or 12)
    monkeypatch.setattr(main.os, "fsync", lambda fd: events.append(("fsync", fd)))
    monkeypatch.setattr(main.os, "close", lambda fd: events.append(("close", fd)))

    monkeypatch.setattr(main.os, "name", "nt")
    persistence._fsync_data_directory()
    assert events == []

    monkeypatch.setattr(main.os, "name", "posix")
    persistence._fsync_data_directory()
    assert events == [
        ("open", persistence.DATA_DIR, flags),
        ("fsync", 12),
        ("close", 12),
    ]


def test_devices_save_durably_replaces_primary_before_backup(monkeypatch) -> None:
    events = []
    backup_temp = os.path.join(persistence.DATA_DIR, ".devices-backup.tmp")
    primary_temp = os.path.join(persistence.DATA_DIR, ".devices-primary.tmp")
    files = iter([
        (primary_temp, _AtomicTextFile(events, 21)),
        (backup_temp, _AtomicTextFile(events, 22)),
    ])
    monkeypatch.setattr(persistence, "_open_private_temp_file", lambda: next(files))
    monkeypatch.setattr(main.os, "fsync", lambda fd: events.append(("fsync", fd)))
    monkeypatch.setattr(main.os, "replace", lambda source, target: events.append(("replace", source, target)))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: events.append(("directory-fsync",)))

    assert persistence._save([_device("new")])

    assert events == [
        ("flush",),
        ("fsync", 21),
        ("close-file",),
        ("replace", primary_temp, persistence.DEVICES_FILE),
        ("directory-fsync",),
        ("flush",),
        ("fsync", 22),
        ("close-file",),
        ("replace", backup_temp, f"{persistence.DEVICES_FILE}.bak"),
        ("directory-fsync",),
    ]


def test_backup_staging_failure_keeps_new_primary_and_previous_confirmed_backup(
    monkeypatch, tmp_path, capsys
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)
    assert persistence._save([_device("confirmed")])
    confirmed_backup = (data_dir / "devices.json.bak").read_text(encoding="utf-8")
    real_write = persistence._write_private_payload

    def fail_backup(path, contents, on_replaced=None):
        if path == f"{persistence.DEVICES_FILE}.bak":
            raise OSError("secret backup failure")
        return real_write(path, contents, on_replaced)

    monkeypatch.setattr(persistence, "_write_private_payload", fail_backup)
    new_devices = [_device("new")]

    assert not persistence._save(new_devices)

    assert json.loads(devices_file.read_text(encoding="utf-8"))["devices"] == [_normalized("new")]
    assert (data_dir / "devices.json.bak").read_text(encoding="utf-8") == confirmed_backup
    assert runtime_state._devices_cache == [_normalized("new")]
    output = capsys.readouterr().out
    assert "durable mirrored save did not complete" in output
    assert "secret backup failure" not in output


def test_primary_pre_replacement_failure_preserves_confirmed_cache(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(runtime_state, "_devices_cache", [_device("confirmed")])

    def fail_primary(path, contents, on_replaced=None):
        calls.append((path, contents))
        if path == persistence.DEVICES_FILE:
            raise OSError("primary staging failed")

    monkeypatch.setattr(persistence, "_write_private_payload", fail_primary)

    assert not persistence._save([_device("new")])
    assert [path for path, _contents in calls] == [persistence.DEVICES_FILE]
    assert runtime_state._devices_cache == [_device("confirmed")]


def test_primary_directory_fsync_failure_keeps_visible_replacement_in_cache(monkeypatch) -> None:
    monkeypatch.setattr(runtime_state, "_devices_cache", [_device("confirmed")])

    def write_then_fail(path, _contents, on_replaced=None):
        if path == persistence.DEVICES_FILE:
            on_replaced()
            raise OSError("directory sync failed")

    monkeypatch.setattr(persistence, "_write_private_payload", write_then_fail)
    devices = [_device("new")]

    assert not persistence._save(devices)
    assert runtime_state._devices_cache == [_normalized("new")]


@pytest.mark.parametrize("failure", ["write", "flush", "file-fsync", "replace"])
@pytest.mark.parametrize("payload", ["primary", "backup"])
def test_payload_write_failures_preserve_the_last_durable_configuration(
    monkeypatch, tmp_path, capsys, failure, payload
) -> None:
    """Every pre-replacement payload failure leaves no staged file behind."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    confirmed_devices = [_device("confirmed")]
    new_devices = [_device("new")]
    confirmed_contents = json.dumps({"_app": main.APP_NAME, "devices": confirmed_devices}, indent=2)
    devices_file.write_text(confirmed_contents, encoding="utf-8")
    backup_file.write_text(confirmed_contents, encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)
    monkeypatch.setattr(runtime_state, "_devices_cache", confirmed_devices)

    real_open_temp = persistence._open_private_temp_file
    real_fsync = main.os.fsync
    real_replace = main.os.replace
    opened_payloads = 0

    def open_temp_with_failure():
        nonlocal opened_payloads
        temp_path, file = real_open_temp()
        opened_payloads += 1
        if (payload == "primary" and opened_payloads == 1) or (
            payload == "backup" and opened_payloads == 2
        ):
            return temp_path, _FailingAtomicTextFile(file, failure)
        return temp_path, file

    def fail_file_fsync(fd):
        if fd == _FailingAtomicTextFile.FILE_FSYNC_FD:
            raise OSError("private payload failure")
        return real_fsync(fd)

    def fail_replace(source, destination):
        is_primary = destination == str(devices_file)
        if failure == "replace" and is_primary == (payload == "primary"):
            raise OSError("private payload failure")
        return real_replace(source, destination)

    monkeypatch.setattr(persistence, "_open_private_temp_file", open_temp_with_failure)
    if failure == "file-fsync":
        monkeypatch.setattr(main.os, "fsync", fail_file_fsync)
    if failure == "replace":
        monkeypatch.setattr(main.os, "replace", fail_replace)

    assert not persistence._save(new_devices)

    output = capsys.readouterr().out
    if payload == "primary":
        assert devices_file.read_text(encoding="utf-8") == confirmed_contents
        assert backup_file.read_text(encoding="utf-8") == confirmed_contents
        assert runtime_state._devices_cache == confirmed_devices
        assert "SAVE FAILED" in output
    else:
        assert json.loads(devices_file.read_text(encoding="utf-8"))["devices"] == [_normalized("new")]
        assert backup_file.read_text(encoding="utf-8") == confirmed_contents
        assert runtime_state._devices_cache == [_normalized("new")]
        assert "durable mirrored save did not complete" in output
    assert list(data_dir.glob(".devices-*.tmp")) == []
    assert "private payload failure" not in output


@pytest.mark.parametrize("payload", ["primary", "backup"])
def test_payload_directory_fsync_failures_keep_visible_replacements(monkeypatch, tmp_path, capsys, payload) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    confirmed_devices = [_device("confirmed")]
    new_devices = [_device("new")]
    confirmed_contents = json.dumps({"_app": main.APP_NAME, "devices": confirmed_devices}, indent=2)
    devices_file.write_text(confirmed_contents, encoding="utf-8")
    backup_file.write_text(confirmed_contents, encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(runtime_state, "_devices_cache", confirmed_devices)
    directory_syncs = 0

    def fail_selected_directory_sync():
        nonlocal directory_syncs
        directory_syncs += 1
        if directory_syncs == (1 if payload == "primary" else 2):
            raise OSError("private directory failure")

    monkeypatch.setattr(persistence, "_fsync_data_directory", fail_selected_directory_sync)

    assert not persistence._save(new_devices)

    assert json.loads(devices_file.read_text(encoding="utf-8"))["devices"] == [_normalized("new")]
    if payload == "primary":
        assert backup_file.read_text(encoding="utf-8") == confirmed_contents
    else:
        assert json.loads(backup_file.read_text(encoding="utf-8"))["devices"] == [_normalized("new")]
    assert runtime_state._devices_cache == [_normalized("new")]
    assert list(data_dir.glob(".devices-*.tmp")) == []
    output = capsys.readouterr().out
    assert "durable mirrored save did not complete" in output
    assert "private directory failure" not in output


def test_first_devices_save_creates_matching_primary_and_backup(monkeypatch, tmp_path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)

    devices = [_device("saved")]
    assert persistence._save(devices)
    assert json.loads(devices_file.read_text(encoding="utf-8")) == {
        "_app": main.APP_NAME,
        "devices": [_normalized("saved")],
    }
    assert (data_dir / "devices.json.bak").read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")
    assert list(data_dir.glob(".devices-*.tmp")) == []
    if os.name != "nt":
        assert stat.S_IMODE(devices_file.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "nt", reason="Exercises the Windows directory fsync guard")
def test_windows_devices_save_with_real_directory_fsync_guard(monkeypatch, tmp_path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))

    devices = [_device("saved")]
    assert persistence._save(devices)
    assert devices_file.exists()
    backup_file = data_dir / "devices.json.bak"
    assert backup_file.exists()
    assert backup_file.read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")


def test_devices_save_mirrors_exact_new_payload_to_private_backup(monkeypatch, tmp_path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    previous_contents = '{\n  "devices": [{"id": "previous", "metrics_port": "9100"}]\n}\n'
    devices_file.write_text(previous_contents, encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)

    assert persistence._save([_device("new")])

    assert backup_file.read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")
    assert json.loads(devices_file.read_text(encoding="utf-8"))["devices"] == [_normalized("new")]
    if os.name != "nt":
        assert stat.S_IMODE(backup_file.stat().st_mode) == 0o600


def test_devices_save_keeps_backup_mirrored_on_later_saves(monkeypatch, tmp_path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)

    assert persistence._save([_device("first")])
    assert (data_dir / "devices.json.bak").read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")
    assert persistence._save([_device("second")])
    assert (data_dir / "devices.json.bak").read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")
    assert persistence._save([_device("third")])
    assert (data_dir / "devices.json.bak").read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "corrupt_primary",
    ["{invalid", '{"devices": [{"metrics_port": "not-a-number"}]}'],
    ids=["unparseable", "cannot-normalize"],
)
def test_devices_save_replaces_backup_with_new_payload_when_primary_is_corrupt(monkeypatch, tmp_path, corrupt_primary) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    devices_file.write_text(corrupt_primary, encoding="utf-8")
    backup_file.write_text("known good backup", encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)

    assert persistence._save([_device("new")])

    assert backup_file.read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")
    assert json.loads(devices_file.read_text(encoding="utf-8"))["devices"] == [_normalized("new")]


def test_devices_save_replaces_backup_with_new_payload_when_primary_is_unreadable(monkeypatch, tmp_path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    devices_file.write_text(_devices_json("previous"), encoding="utf-8")
    backup_file.write_text("known good backup", encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)
    real_open = builtins.open

    def deny_primary_read(path, mode="r", *args, **kwargs):
        if os.fspath(path) == str(devices_file) and mode == "r":
            raise PermissionError("denied")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", deny_primary_read)

    assert persistence._save([_device("new")])

    assert backup_file.read_text(encoding="utf-8") == devices_file.read_text(encoding="utf-8")
    assert json.loads(devices_file.read_text(encoding="utf-8"))["devices"] == [_normalized("new")]


@pytest.mark.parametrize(
    "primary_contents",
    [None, "{invalid", '{"devices": [{"metrics_port": "not-a-number"}]}'],
    ids=["missing", "unparseable", "cannot-normalize"],
)
def test_startup_recovers_valid_backup(
    monkeypatch, tmp_path, capsys, primary_contents
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    if primary_contents is not None:
        devices_file.write_text(primary_contents, encoding="utf-8")
    backup_file.write_text(_devices_json("from-backup"), encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == [_normalized("from-backup")]
    assert recovered is True
    assert read_only is False
    assert runtime_state._recovery_backup_contents is None
    assert devices_file.read_text(encoding="utf-8") == backup_file.read_text(encoding="utf-8")
    assert "from-backup" not in capsys.readouterr().out


def test_fresh_startup_without_configuration_is_empty_and_writable(monkeypatch, tmp_path) -> None:
    devices_file = tmp_path / "devices.json"
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == []
    assert recovered is False
    assert read_only is False
    assert runtime_state._recovery_backup_contents is None


@pytest.mark.parametrize(
    ("primary_contents", "backup_contents"),
    [
        ("{invalid", None),
        (None, "{invalid"),
        ("{invalid", "{also-invalid"),
    ],
    ids=["invalid-primary", "invalid-backup", "both-invalid"],
)
def test_startup_without_any_valid_configuration_is_empty_and_read_only(
    monkeypatch, tmp_path, capsys, primary_contents, backup_contents
) -> None:
    devices_file = tmp_path / "devices.json"
    backup_file = tmp_path / "devices.json.bak"
    if primary_contents is not None:
        devices_file.write_text(primary_contents, encoding="utf-8")
    if backup_contents is not None:
        backup_file.write_text(backup_contents, encoding="utf-8")
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == []
    assert recovered is False
    assert read_only is True
    assert runtime_state._recovery_backup_contents is None
    output = capsys.readouterr().out
    assert "Configuration recovery mode" in output
    for private_contents in (primary_contents, backup_contents):
        if private_contents is not None:
            assert private_contents not in output


def test_lifespan_latches_recovery_mode_until_restart(monkeypatch) -> None:
    cached = [_normalized("from-backup")]
    monkeypatch.setattr(runtime_state, "_recovery_mode", False)
    monkeypatch.setattr(runtime_state, "_storage_warning", False)
    monkeypatch.setattr(persistence, "_load_startup_devices", lambda: (cached, False, True))
    monkeypatch.setattr(main.os.path, "exists", lambda _path: False)

    async def check_latched_state() -> None:
        async with main.lifespan(main.app):
            assert runtime_state._devices_cache == cached
            assert runtime_state._recovery_mode is True
            assert runtime_state._storage_warning is True

    asyncio.run(check_latched_state())


def test_lifespan_sets_recovered_notice_without_read_only_mode(monkeypatch) -> None:
    cached = [_normalized("from-backup")]
    monkeypatch.setattr(runtime_state, "_recovery_mode", False)
    monkeypatch.setattr(runtime_state, "_storage_warning", False)
    monkeypatch.setattr(runtime_state, "_recovered_notice", False)
    monkeypatch.setattr(persistence, "_load_startup_devices", lambda: (cached, True, False))
    monkeypatch.setattr(main.os.path, "exists", lambda _path: False)

    async def check_notice_state() -> None:
        async with main.lifespan(main.app):
            assert runtime_state._devices_cache == cached
            assert runtime_state._recovered_notice is True
            assert runtime_state._recovery_mode is False
            assert runtime_state._storage_warning is False

    asyncio.run(check_notice_state())


def test_startup_recovery_hides_primary_read_error(monkeypatch, tmp_path, capsys) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    devices_file.write_text('{"devices": []}', encoding="utf-8")
    backup_file.write_text(_devices_json("from-backup"), encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)
    real_open = builtins.open

    def deny_primary_read(path, mode="r", *args, **kwargs):
        if os.fspath(path) == str(devices_file) and mode == "r":
            raise PermissionError("private primary detail")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", deny_primary_read)

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices[0]["id"] == "from-backup"
    assert recovered is False
    assert read_only is True
    assert runtime_state._recovery_backup_contents == backup_file.read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert "Configuration recovery mode" in output
    assert "private primary detail" not in output
    assert "from-backup" not in output


def test_startup_recovery_replacement_failure_latches_read_only_mode(monkeypatch, tmp_path, capsys) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    backup_file = data_dir / "devices.json.bak"
    corrupt_primary = "{invalid"
    backup_contents = _devices_json("from-backup")
    devices_file.write_text(corrupt_primary, encoding="utf-8")
    backup_file.write_text(backup_contents, encoding="utf-8")
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(
        main.os,
        "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("private replacement failure")),
    )

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == [_normalized("from-backup")]
    assert recovered is False
    assert read_only is True
    assert runtime_state._recovery_backup_contents == backup_contents
    assert devices_file.read_text(encoding="utf-8") == corrupt_primary
    assert backup_file.read_text(encoding="utf-8") == backup_contents
    assert list(data_dir.glob(".devices-*.tmp")) == []
    output = capsys.readouterr().out
    assert "Configuration recovery mode" in output
    assert "private replacement failure" not in output
    assert "from-backup" not in output


def test_recovery_mode_uses_cached_devices_and_rejects_all_configuration_mutations(monkeypatch) -> None:
    cached = [{"id": "saved", "name": "Saved", "commands": [], "metrics_port": 9100}]
    monkeypatch.setattr(runtime_state, "_devices_cache", cached)
    monkeypatch.setattr(runtime_state, "_storage_warning", True)
    monkeypatch.setattr(runtime_state, "_recovery_mode", True)
    monkeypatch.setattr(persistence, "_save", lambda _devices: pytest.fail("attempted save in recovery mode"))
    monkeypatch.setattr(main.ssh_mgr, "disconnect", lambda _device_id: pytest.fail("disconnected during rejected mutation"))
    monkeypatch.setattr(main.ws_mgr, "broadcast", lambda _message: pytest.fail("broadcast rejected mutation"))

    assert asyncio.run(main.get_devices()) == cached
    add_result = asyncio.run(main.upsert_device(main.DeviceIn(name="New", host="new", username="user"), None))
    delete_result = asyncio.run(main.delete_device("saved"))
    command_result = asyncio.run(main.update_commands("saved", main.CommandsIn(commands=[])))

    assert add_result == {"ok": False, "error": main._RECOVERY_READ_ONLY_ERROR}
    assert delete_result == {"ok": False, "error": main._RECOVERY_READ_ONLY_ERROR}
    assert command_result == {"ok": False, "error": main._RECOVERY_READ_ONLY_ERROR}


def test_retry_recovery_restores_retained_validated_payload_and_broadcasts(monkeypatch) -> None:
    payload = _devices_json("from-backup")
    restored = []
    broadcasts = []
    monkeypatch.setattr(runtime_state, "_recovery_mode", True)
    monkeypatch.setattr(runtime_state, "_storage_warning", True)
    monkeypatch.setattr(runtime_state, "_recovery_backup_contents", payload)
    monkeypatch.setattr(persistence, "_restore_and_verify_primary", lambda contents: restored.append(contents))

    async def record_broadcast(message):
        broadcasts.append(message)

    monkeypatch.setattr(main.ws_mgr, "broadcast", record_broadcast)

    result = asyncio.run(main.retry_recovery())

    assert result == {"ok": True, "recovered": True}
    assert restored == [payload]
    assert runtime_state._recovery_mode is False
    assert runtime_state._storage_warning is False
    assert runtime_state._recovery_backup_contents is None
    assert broadcasts == [{"type": "recovery_restored"}]


def test_retry_recovery_failure_keeps_payload_and_hides_raw_error(monkeypatch, capsys) -> None:
    payload = _devices_json("from-backup")
    monkeypatch.setattr(runtime_state, "_recovery_mode", True)
    monkeypatch.setattr(runtime_state, "_recovery_backup_contents", payload)
    monkeypatch.setattr(
        persistence,
        "_restore_and_verify_primary",
        lambda _contents: (_ for _ in ()).throw(OSError("private failure detail")),
    )

    result = asyncio.run(main.retry_recovery())

    assert result == {"ok": False, "error": "Recovery could not finish. Your saved data remains protected."}
    assert runtime_state._recovery_mode is True
    assert runtime_state._recovery_backup_contents == payload
    output = capsys.readouterr().out
    assert "OSError" in output
    assert "private failure detail" not in output
    assert "from-backup" not in output


def test_retry_recovery_is_serialized_and_idempotent_after_success(monkeypatch) -> None:
    payload = _devices_json("from-backup")
    calls = []
    broadcasts = []
    monkeypatch.setattr(runtime_state, "_recovery_mode", True)
    monkeypatch.setattr(runtime_state, "_recovery_backup_contents", payload)
    monkeypatch.setattr(persistence, "_restore_and_verify_primary", lambda contents: calls.append(contents))

    async def record_broadcast(message):
        broadcasts.append(message)

    monkeypatch.setattr(main.ws_mgr, "broadcast", record_broadcast)

    async def retry_twice():
        return await asyncio.gather(main.retry_recovery(), main.retry_recovery())

    assert asyncio.run(retry_twice()) == [
        {"ok": True, "recovered": True},
        {"ok": True, "recovered": False},
    ]
    assert calls == [payload]
    assert broadcasts == [{"type": "recovery_restored"}]


def test_retry_recovery_is_safe_when_no_recovery_is_active(monkeypatch) -> None:
    monkeypatch.setattr(runtime_state, "_recovery_mode", False)

    assert asyncio.run(main.retry_recovery()) == {"ok": True, "recovered": False}


def test_save_defensively_rejects_recovery_mode_without_touching_storage(monkeypatch, capsys) -> None:
    monkeypatch.setattr(runtime_state, "_recovery_mode", True)
    monkeypatch.setattr(persistence, "_open_private_temp_file", lambda: pytest.fail("opened storage in recovery mode"))

    assert not persistence._save([_device("replacement")])
    assert "read-only until recovery succeeds" in capsys.readouterr().out


def test_failed_command_save_does_not_mutate_cached_configuration(monkeypatch) -> None:
    cached = [{"id": "saved", "commands": [{"name": "Original", "command": "uptime"}]}]
    monkeypatch.setattr(runtime_state, "_devices_cache", cached)
    monkeypatch.setattr(runtime_state, "_recovery_mode", False)
    monkeypatch.setattr(persistence, "_save", lambda _devices: False)

    result = asyncio.run(
        main.update_commands(
            "saved",
            main.CommandsIn(commands=[{"name": "Replacement", "command": "hostname"}]),
        )
    )

    assert result == {"ok": False, "error": main._SAVE_ERROR}
    assert runtime_state._devices_cache == cached
    assert runtime_state._devices_cache[0]["commands"][0]["name"] == "Original"


def test_recovery_ui_shows_only_simple_warning_and_restored_notice() -> None:
    ui = (ROOT / "simple_network_dashboard" / "static" / "index.html").read_text(encoding="utf-8")

    assert 'id="recoveryBanner"' in ui
    assert "classList.toggle('show', !!msg.recovery_mode)" in ui
    assert "CONFIG_READ_ONLY = !!msg.recovery_mode" in ui
    assert "$('addBtn').disabled = CONFIG_READ_ONLY" in ui
    assert "$('addCmdBtn').disabled = !d || CONFIG_READ_ONLY" in ui
    assert "msg.recovered_notice" in ui
    assert "Configuration restored from backup" in ui
    assert "notice-banner" in ui
    assert "RECOVERY_NOTICE_SHOWN" in ui
    assert 'id="retryRecovery"' in ui
    assert 'id="recoveryActions"' in ui
    assert 'id="recoveryRetryStatus" aria-live="polite"' in ui
    assert "msg.recovery_retry_available" in ui
    assert "POST('/api/retry-recovery', {})" in ui
    assert "button.textContent = 'Trying…'" in ui
    assert "case 'recovery_restored':" in ui
    assert "handleRecoveryRestored()" in ui
    assert "Data remains protected" in ui
    assert "recoveryModal" not in ui
    assert "recoverySteps" not in ui
    assert "Copy recovery command" not in ui


def test_debug_log_is_created_in_private_log_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(main, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(debug_log, "_debug_handler", None)

    response = asyncio.run(main.toggle_debug(main.DebugIn(enabled=True)))
    assert response["path"].startswith(str(tmp_path))
    assert os.path.exists(response["path"])
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(response["path"]).st_mode) == 0o600

    asyncio.run(main.toggle_debug(main.DebugIn(enabled=False)))


@pytest.mark.parametrize("operation", ["devices", "debug"])
@pytest.mark.parametrize("failure", ["fchmod", "fdopen"])
def test_private_file_creation_closes_raw_fd_on_setup_failure(monkeypatch, operation, failure) -> None:
    calls = []
    if operation == "devices":
        monkeypatch.setattr(
            persistence.tempfile,
            "mkstemp",
            lambda **_kwargs: (9, os.path.join(persistence.DATA_DIR, ".devices-test.tmp")),
        )
        monkeypatch.setattr(main.os.path, "exists", lambda _path: False)
    else:
        monkeypatch.setattr(main.os, "open", lambda *_args: 9)
    monkeypatch.setattr(main.os, "close", lambda fd: calls.append(("close", fd)))
    if failure == "fchmod":
        monkeypatch.setattr(main.os, "fchmod", lambda *_args: (_ for _ in ()).throw(OSError("denied")))
    else:
        monkeypatch.setattr(main.os, "fchmod", lambda *_args: None)
        monkeypatch.setattr(main.os, "fdopen", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("open failed")))

    if operation == "devices":
        assert not persistence._save([])
    else:
        with pytest.raises(OSError):
            persistence._open_private_file(os.path.join(main.LOG_DIR, "Debug_Log_test.txt"))

    assert calls == [("close", 9)]


def test_private_temp_creation_attempts_cleanup_when_raw_fd_close_fails(monkeypatch) -> None:
    events = []
    temp_path = os.path.join(persistence.DATA_DIR, ".devices-test.tmp")
    monkeypatch.setattr(persistence.tempfile, "mkstemp", lambda **_kwargs: (9, temp_path))
    monkeypatch.setattr(
        main.os,
        "fchmod",
        lambda *_args: (_ for _ in ()).throw(OSError("fchmod denied")),
    )

    def fail_close(fd):
        events.append(("close", fd))
        raise OSError("close failed")

    monkeypatch.setattr(main.os, "close", fail_close)
    monkeypatch.setattr(main.os, "unlink", lambda path: events.append(("unlink", path)))

    with pytest.raises(OSError, match="fchmod denied"):
        persistence._open_private_temp_file()

    assert events == [("close", 9), ("unlink", temp_path)]


def test_devices_save_serialization_failure_does_not_touch_storage(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        main.json,
        "dumps",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("secret configuration")),
    )
    monkeypatch.setattr(persistence, "_open_private_temp_file", lambda: pytest.fail("opened storage"))
    monkeypatch.setattr(runtime_state, "_devices_cache", ["old"])

    assert not persistence._save([_device("new")])
    assert runtime_state._devices_cache == ["old"]
    assert "secret configuration" not in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["file-fsync", "replace"])
def test_devices_save_cleans_up_temp_file_before_replacement(monkeypatch, capsys, failure) -> None:
    events = []
    temp_path = os.path.join(persistence.DATA_DIR, ".devices-test.tmp")
    file = _AtomicTextFile(events, 11)
    monkeypatch.setattr(persistence, "_open_private_temp_file", lambda: (temp_path, file))
    monkeypatch.setattr(main.os, "unlink", lambda path: events.append(("unlink", path)))
    monkeypatch.setattr(runtime_state, "_devices_cache", ["old"])
    if failure == "file-fsync":
        monkeypatch.setattr(
            main.os,
            "fsync",
            lambda _fd: (_ for _ in ()).throw(OSError("secret configuration")),
        )
    else:
        monkeypatch.setattr(
            main.os,
            "replace",
            lambda *_args: (_ for _ in ()).throw(OSError("secret configuration")),
        )

    assert not persistence._save([_device("new")])
    assert events[-1] == ("unlink", temp_path)
    assert runtime_state._devices_cache == ["old"]
    assert "secret configuration" not in capsys.readouterr().out


def test_known_hosts_file_is_private_when_saved(monkeypatch) -> None:
    calls = []
    real_os_open = os.open
    temp_path = os.path.join(host_keys.DATA_DIR, ".known_hosts-test.tmp")
    monkeypatch.setattr(host_keys.tempfile, "mkstemp", lambda **_kwargs: (11, temp_path))
    monkeypatch.setattr(host_keys.os, "close", lambda fd: calls.append(("close", fd)))
    monkeypatch.setattr(host_keys.os, "fsync", lambda fd: calls.append(("fsync", fd)))
    monkeypatch.setattr(host_keys.os, "replace", lambda *args: calls.append(("replace", *args)))
    monkeypatch.setattr(host_keys, "open", lambda *_args: _AtomicTextFile(calls, 12), raising=False)
    if os.name != "nt":
        monkeypatch.setattr(host_keys.os, "fchmod", lambda *args: calls.append(("fchmod", *args)))
        monkeypatch.setattr(
            host_keys.os,
            "open",
            lambda path, *_args: 13 if path == host_keys.DATA_DIR else real_os_open(path, *_args),
        )

    class HostKeys:
        def save(self, path: str) -> None:
            calls.append(("save", path))

    host_keys._save_known_hosts(HostKeys())

    if os.name == "nt":
        assert calls == [
            ("close", 11), ("save", temp_path), ("fsync", 12), ("close-file",),
            ("replace", temp_path, host_keys.KNOWN_HOSTS_FILE),
        ]
    else:
        assert calls == [
            ("fchmod", 11, 0o600), ("close", 11), ("save", temp_path),
            ("fsync", 12), ("close-file",),
            ("replace", temp_path, host_keys.KNOWN_HOSTS_FILE),
            ("fsync", 13), ("close", 13),
        ]


class _TextFile:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def write(self, _text: str) -> int:
        return 0

    def close(self) -> None:
        pass


class _AtomicTextFile(_TextFile):
    def __init__(self, events, fd: int):
        self.events = events
        self.fd = fd

    def flush(self) -> None:
        self.events.append(("flush",))

    def fileno(self) -> int:
        return self.fd

    def __exit__(self, *_args):
        self.events.append(("close-file",))
        return False


class _FailingAtomicTextFile:
    FILE_FSYNC_FD = -999

    def __init__(self, file, failure: str):
        self.file = file
        self.failure = failure

    def __enter__(self):
        self.file.__enter__()
        return self

    def __exit__(self, *args):
        return self.file.__exit__(*args)

    def write(self, contents: str) -> int:
        if self.failure == "write":
            raise OSError("private payload failure")
        return self.file.write(contents)

    def flush(self) -> None:
        if self.failure == "flush":
            raise OSError("private payload failure")
        self.file.flush()

    def fileno(self) -> int:
        if self.failure == "file-fsync":
            return self.FILE_FSYNC_FD
        return self.file.fileno()


def test_uninstaller_references_private_data_and_log_directories() -> None:
    uninstaller = (ROOT / "uninstall.sh").read_text(encoding="utf-8")
    assert 'DATA_DIR="/var/lib/simple-network-dashboard"' in uninstaller
    assert 'LOG_DIR="/var/log/simple-network-dashboard"' in uninstaller
    assert 'create_private_backup_dir()' in uninstaller
    assert 'mkdir -m 0700 -- "$BACKUP_DIR"' in uninstaller
    assert 'chmod 0600 -- "$backup_file"' in uninstaller
    assert 'finalize_private_backup_dir()' in uninstaller
    assert 'rm -rf "$DATA_DIR"' in uninstaller
    assert 'rm -rf "$LOG_DIR"' in uninstaller


def test_uninstaller_ignores_symlinked_private_config() -> None:
    result = _run_uninstaller_contract(
        """
mkdir -p "$DATA_DIR" "$BACKUP_DIR"
printf config > "$DATA_DIR/devices.json"
printf hosts > "$DATA_DIR/known_hosts"
is_private_config_file() {
  return 1
}
if has_private_config; then exit 10; fi
backup_private_config
printf 'backup_devices=%s backup_hosts=%s\\n' \
  "$(test -e "$BACKUP_DIR/devices.json" && echo yes || echo no)" \
  "$(test -e "$BACKUP_DIR/known_hosts" && echo yes || echo no)"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "backup_devices=no backup_hosts=no" in result.stdout


def test_uninstaller_creates_private_backup_for_invoking_user() -> None:
    result = _run_uninstaller_contract(
        """
mkdir -p "$DATA_DIR"
printf config > "$DATA_DIR/devices.json"
printf hosts > "$DATA_DIR/known_hosts"
BACKUP_OWNER=deploy
BACKUP_GROUP=deploy
mkdir() { command mkdir "$@"; printf 'mkdir:%s\\n' "$*" >> "$TEST_ROOT/metadata-calls"; }
chown() { printf 'chown:%s\\n' "$*" >> "$TEST_ROOT/metadata-calls"; }
chmod() { printf 'chmod:%s\\n' "$*" >> "$TEST_ROOT/metadata-calls"; }
if ! create_private_backup_dir; then exit 10; fi
if ! backup_private_config; then exit 11; fi
if ! finalize_private_backup_dir; then exit 12; fi
cat "$TEST_ROOT/metadata-calls"
"""
    )

    assert result.returncode == 0, result.stderr
    calls = result.stdout.splitlines()
    assert calls[0].startswith("mkdir:-m 0700 --")
    assert any(call.startswith("chmod:0600 --") for call in calls)
    file_chowns = [
        index
        for index, call in enumerate(calls)
        if call.startswith("chown:--no-dereference -- deploy:deploy")
    ]
    directory_chown = next(
        index
        for index, call in enumerate(calls)
        if call.startswith("chown:-- deploy:deploy")
    )
    assert file_chowns
    assert all(calls[index - 1].startswith("chmod:0600 --") for index in file_chowns)
    assert all(index < directory_chown for index in file_chowns)


def test_uninstaller_refuses_to_continue_after_unsafe_backup_failure() -> None:
    result = _run_uninstaller_contract(
        """
mkdir -p "$DATA_DIR" "$BACKUP_DIR"
printf config > "$DATA_DIR/devices.json"
BACKUP_OWNER=deploy
BACKUP_GROUP=deploy
runuser() { return 1; }
if backup_private_config; then exit 10; fi
"""
    )

    assert result.returncode == 0, result.stderr
    assert "could not copy private configuration" in result.stdout


def test_uninstaller_main_stops_before_removal_when_backup_copy_fails() -> None:
    result = _run_uninstaller_contract(
        """
APP_DIR="$TEST_ROOT/app"
LOG_DIR="$TEST_ROOT/log"
INSTALL_STATE="$TEST_ROOT/install-state"
SUDO_USER=$(id -un)
mkdir -p "$DATA_DIR"
printf config > "$DATA_DIR/devices.json"
id() {
  if [ "$1" = -gn ] && [ "$2" = "$SUDO_USER" ]; then printf test-group; return 0; fi
  command id "$@"
}
require_root() { :; }
take_setup_lock() { :; }
create_private_backup_dir() { :; }
runuser() { return 1; }
pwd() { printf '%s\\n' "$TEST_ROOT"; }
date() { printf fixed; }
systemctl() { printf systemctl > "$TEST_ROOT/removal-called"; }
rm() { printf rm > "$TEST_ROOT/removal-called"; }
userdel() { printf userdel > "$TEST_ROOT/removal-called"; }
groupdel() { printf groupdel > "$TEST_ROOT/removal-called"; }
if (main --yes); then exit 10; fi
printf 'removal=%s\\n' "$(test -e "$TEST_ROOT/removal-called" && cat "$TEST_ROOT/removal-called" || echo no)"
unset -f rm
"""
    )

    assert result.returncode == 0, result.stderr
    assert "Nothing was removed" in result.stdout
    assert "removal=no" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX ownership and mode semantics")
def test_uninstaller_finalizes_private_backup_metadata_on_posix() -> None:
    result = _run_uninstaller_contract(
        """
BACKUP_OWNER=$(id -un)
BACKUP_GROUP=$(id -gn "$BACKUP_OWNER")
mkdir -p "$DATA_DIR"
printf config > "$DATA_DIR/devices.json"
printf hosts > "$DATA_DIR/known_hosts"
create_private_backup_dir
backup_private_config
finalize_private_backup_dir
printf 'directory=%s devices=%s hosts=%s\\n' \\
  "$(stat -c '%u:%g:%a' "$BACKUP_DIR")" \\
  "$(stat -c '%u:%g:%a' "$BACKUP_DIR/devices.json")" \\
  "$(stat -c '%u:%g:%a' "$BACKUP_DIR/known_hosts")"
"""
    )

    assert result.returncode == 0, result.stderr
    uid_gid = f"{os.getuid()}:{os.getgid()}"
    assert f"directory={uid_gid}:700" in result.stdout
    assert f"devices={uid_gid}:600" in result.stdout
    assert f"hosts={uid_gid}:600" in result.stdout


@pytest.mark.skipif(
    os.name == "nt",
    reason="the Windows sandbox cannot create POSIX symlinks for this shell contract",
)
@pytest.mark.parametrize(
    "unsafe_path",
    ["$APP_DIR/devices.json", "$DATA_DIR/devices.json", "$DATA_DIR/snmp-credentials.json"],
)
def test_installer_rejects_real_symlinked_runtime_paths(unsafe_path: str) -> None:
    result = _run_installer_contract(
        f"""
mkdir -p "$APP_DIR" "$DATA_DIR"
printf target > "$TEST_ROOT/target"
ln -s "$TEST_ROOT/target" {unsafe_path}
ACCOUNT_STATE=managed-update
if repair_runtime_storage; then exit 10; fi
"""
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(
    os.name == "nt",
    reason="the Windows sandbox cannot create POSIX symlinks for this shell contract",
)
def test_uninstaller_ignores_real_symlinked_private_config() -> None:
    result = _run_uninstaller_contract(
        """
mkdir -p "$DATA_DIR" "$BACKUP_DIR"
printf target > "$TEST_ROOT/target"
ln -s "$TEST_ROOT/target" "$DATA_DIR/devices.json"
if has_private_config; then exit 10; fi
backup_private_config
test ! -e "$BACKUP_DIR/devices.json"
"""
    )

    assert result.returncode == 0, result.stderr


def _dev(**overrides) -> dict:
    device = _device("a")
    device.update(overrides)
    return device


def _wrap(*devices) -> str:
    return json.dumps({"devices": list(devices)})


def _without(key: str) -> dict:
    device = _device("a")
    del device[key]
    return device


_MALFORMED_PRIMARIES = {
    "devices-dict": '{"devices": {}}',
    "no-devices-key": '{"other": []}',
    "devices-null": '{"devices": null}',
    "top-level-string": '"text"',
    "top-level-number": "42",
    "non-dict-entry": _wrap(_device("a"), "text"),
    "missing-id": _wrap(_without("id")),
    "missing-name": _wrap(_without("name")),
    "missing-host": _wrap(_without("host")),
    "missing-username": _wrap(_without("username")),
    "non-string-id": _wrap(_dev(id=5)),
    "empty-id": _wrap(_dev(id="")),
    "duplicate-ids": _wrap(_device("a"), _device("a")),
    "commands-dict": _wrap(_dev(commands={})),
    "command-string": _wrap(_dev(commands=["uptime"])),
    "command-number": _wrap(_dev(commands=[{"command": 0}])),
    "sudo-string": _wrap(_dev(commands=[{"command": "ls", "sudo": "false"}])),
    "sudo-int": _wrap(_dev(commands=[{"command": "ls", "sudo": 1}])),
    "command-name-number": _wrap(_dev(commands=[{"command": "ls", "name": 5}])),
    "port-bool": _wrap(_dev(metrics_port=True)),
    "port-float": _wrap(_dev(metrics_port=1.5)),
    "port-string": _wrap(_dev(metrics_port="9100")),
    "port-zero": _wrap(_dev(metrics_port=0)),
    "port-too-high": _wrap(_dev(metrics_port=70000)),
}


def _storage(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    devices_file = data_dir / "devices.json"
    monkeypatch.setattr(persistence, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(persistence, "DEVICES_FILE", str(devices_file))
    monkeypatch.setattr(persistence, "_fsync_data_directory", lambda: None)
    return devices_file, data_dir / "devices.json.bak"


@pytest.mark.parametrize("primary_contents", list(_MALFORMED_PRIMARIES.values()), ids=list(_MALFORMED_PRIMARIES))
def test_structurally_invalid_primary_recovers_from_valid_backup(monkeypatch, tmp_path, primary_contents) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    devices_file.write_text(primary_contents, encoding="utf-8")
    backup_contents = _devices_json("from-backup")
    backup_file.write_text(backup_contents, encoding="utf-8")

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == [_normalized("from-backup")]
    assert recovered is True
    assert read_only is False
    assert devices_file.read_text(encoding="utf-8") == backup_contents


def test_structurally_invalid_primary_recovers_to_valid_empty_backup(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    devices_file.write_text('{"devices": {}}', encoding="utf-8")
    backup_file.write_text('{"devices": []}', encoding="utf-8")

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == []
    assert recovered is True
    assert read_only is False


def test_structurally_invalid_primary_and_backup_enter_read_only_mode(monkeypatch, tmp_path, capsys) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    primary = b'{"devices": {"secret-primary": 1}}'
    backup = b'{"other": ["secret-backup"]}'
    devices_file.write_bytes(primary)
    backup_file.write_bytes(backup)

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == []
    assert read_only is True
    assert recovered is False
    assert runtime_state._recovery_backup_contents is None
    assert devices_file.read_bytes() == primary
    assert backup_file.read_bytes() == backup
    out = capsys.readouterr().out
    assert "secret-primary" not in out
    assert "secret-backup" not in out


def test_legacy_bare_list_loads_as_normal_primary(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    devices_file.write_text(json.dumps([_device("legacy")]), encoding="utf-8")

    devices, recovered, read_only = persistence._load_startup_devices()

    assert devices == [_normalized("legacy")]
    assert recovered is False
    assert read_only is False
    assert not backup_file.exists()


def _ceiling_payload(extra_bytes=0) -> bytes:
    device = _dev(commands=[{"name": " ", "command": "x" * 24}])
    normalized = persistence._norm(persistence._norm(device))
    target = config.MAX_RESTORE_CONFIG_BYTES + extra_bytes
    device["commands"][0]["command"] += "x" * (target - config.socket_json_size([normalized]))
    assert config.socket_json_size([persistence._norm(persistence._norm(device))]) == target
    return _wrap(device).encode("utf-8")


def test_startup_oversize_primary_enters_recovery(monkeypatch, tmp_path, capsys) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    primary = _ceiling_payload(1)
    backup = _devices_json("backup").encode("utf-8")
    devices_file.write_bytes(primary)
    backup_file.write_bytes(backup)

    assert persistence._load_startup_devices() == ([], False, True)
    assert runtime_state._recovery_reason == "oversize_primary"
    assert runtime_state._recovery_backup_contents is None
    assert devices_file.read_bytes() == primary
    assert backup_file.read_bytes() == backup
    warning = capsys.readouterr().out
    assert "WARNING" in warning
    assert str(config.MAX_RESTORE_CONFIG_BYTES + 1) in warning
    assert "1 devices" in warning or "1 device" in warning
    assert "x" * 24 not in warning


def test_startup_at_ceiling_loads_normally(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    primary = _ceiling_payload()
    devices_file.write_bytes(primary)

    devices, recovered, recovery = persistence._load_startup_devices()

    assert len(devices) == 1
    assert config.socket_json_size([persistence._norm(d) for d in devices]) == config.MAX_RESTORE_CONFIG_BYTES
    assert (recovered, recovery) == (False, False)
    assert runtime_state._recovery_reason is None
    assert devices_file.read_bytes() == primary
    assert not backup_file.exists()


def test_startup_too_many_devices_enters_recovery(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    primary = _devices_json(*(str(i) for i in range(config.MAX_RESTORE_DEVICES + 1))).encode("utf-8")
    devices_file.write_bytes(primary)

    assert persistence._load_startup_devices() == ([], False, True)
    assert runtime_state._recovery_reason == "oversize_primary"
    assert runtime_state._recovery_backup_contents is None
    assert devices_file.read_bytes() == primary
    assert not backup_file.exists()


def test_startup_oversize_backup_not_repaired(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    primary = b"invalid JSON"
    backup = _ceiling_payload(1)
    devices_file.write_bytes(primary)
    backup_file.write_bytes(backup)

    assert persistence._load_startup_devices() == ([], False, True)
    assert runtime_state._recovery_reason == "oversize_backup"
    assert runtime_state._recovery_backup_contents is None
    assert devices_file.read_bytes() == primary
    assert backup_file.read_bytes() == backup


def test_startup_lone_surrogate_falls_back_to_backup(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    primary = _wrap(_dev(name="\ud800"))
    backup = _devices_json("backup").encode("utf-8")
    devices_file.write_text(primary, encoding="utf-8")
    backup_file.write_bytes(backup)

    with pytest.raises(persistence.ConfigurationValidationError, match="configuration contains invalid Unicode text"):
        persistence._parse_devices(primary)
    assert persistence._load_startup_devices() == ([_normalized("backup")], True, False)
    assert runtime_state._recovery_reason is None
    assert devices_file.read_bytes() == backup_file.read_bytes() == backup


def test_startup_lone_surrogate_in_ignored_field_loads(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    primary = _wrap(_dev(ignored="\ud800"))
    devices_file.write_text(primary, encoding="utf-8")

    assert persistence._load_startup_devices() == ([_normalized("a")], False, False)
    assert runtime_state._recovery_reason is None
    assert devices_file.read_text(encoding="utf-8") == primary
    assert not backup_file.exists()


def test_next_startup_clears_reason(monkeypatch, tmp_path) -> None:
    devices_file, _ = _storage(monkeypatch, tmp_path)
    devices_file.write_bytes(_ceiling_payload(1))
    assert persistence._load_startup_devices() == ([], False, True)
    assert runtime_state._recovery_reason == "oversize_primary"

    devices_file.write_text(_devices_json("fixed"), encoding="utf-8")
    assert persistence._load_startup_devices() == ([_normalized("fixed")], False, False)
    assert runtime_state._recovery_reason is None


def test_optional_fields_take_defaults_and_blank_commands_are_dropped() -> None:
    contents = json.dumps({
        "_app": "x",
        "devices": [
            _device("a"),
            _dev(id="b", metrics_port=None, commands=None),
            _dev(id="c", commands=[
                {"command": "uptime", "name": None, "confirm": None, "sudo": None},
                {"command": "   "},
                {"command": "df -h", "name": "Disk", "confirm": " sure ", "sudo": True},
            ]),
        ],
    })

    devices = persistence._parse_devices(contents)

    assert devices[0]["commands"] == [] and devices[0]["metrics_port"] == 9100
    assert devices[1]["commands"] == [] and devices[1]["metrics_port"] == 9100
    assert devices[2]["commands"] == [
        {"name": "uptime", "command": "uptime", "sudo": False, "confirm": ""},
        {"name": "Disk", "command": "df -h", "sudo": True, "confirm": "sure"},
    ]


def test_save_rejects_invalid_device_list_without_touching_storage(monkeypatch, tmp_path) -> None:
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    original = _devices_json("keep")
    devices_file.write_text(original, encoding="utf-8")
    backup_file.write_text(original, encoding="utf-8")
    cached = [_normalized("keep")]
    monkeypatch.setattr(runtime_state, "_devices_cache", cached)

    assert persistence._save([{"id": "only-id"}]) is False

    assert devices_file.read_text(encoding="utf-8") == original
    assert backup_file.read_text(encoding="utf-8") == original
    assert runtime_state._devices_cache is cached
    assert list(devices_file.parent.glob(".devices-*.tmp")) == []


def test_save_then_parse_round_trips_full_device_list(monkeypatch, tmp_path) -> None:
    devices_file, _backup_file = _storage(monkeypatch, tmp_path)
    devices = [
        _dev(id="one", metrics_port=9200, commands=[
            {"name": "Up", "command": "uptime", "sudo": False, "confirm": ""},
            {"name": "Restart", "command": "systemctl restart x", "sudo": True, "confirm": "Really restart?"},
        ]),
        {**_device("two"), "commands": [], "metrics_port": 9100},
    ]

    assert persistence._save(devices) is True

    expected = [
        {**_normalized(device["id"]), **device}
        for device in devices
    ]
    assert persistence._parse_devices(devices_file.read_text(encoding="utf-8")) == expected


def test_validation_failure_reason_names_structure_and_hides_contents() -> None:
    contents = '{"devices": {"secret-value": 1}}'
    with pytest.raises(persistence.ConfigurationValidationError) as caught:
        persistence._parse_devices(contents)

    assert isinstance(caught.value, ValueError)
    assert "secret-value" not in str(caught.value)
    reason = persistence._configuration_failure_reason(caught.value)
    assert reason == "the primary configuration has an unsupported structure"
    assert "secret-value" not in reason


def guard_file_reads(monkeypatch, paths, maximum):
    """Record opens and enforce a byte limit on every read of the named files."""
    paths = {Path(path) for path in paths}
    opened, reads = [], []
    real_open, real_path_open = builtins.open, Path.open

    class GuardedFile:
        def __init__(self, file, path):
            self.file = file
            self.path = path

        def __enter__(self):
            self.file.__enter__()
            return self

        def __exit__(self, *args):
            return self.file.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.file, name)

        @property
        def buffer(self):
            return GuardedFile(self.file.buffer, self.path)

        def read(self, size=-1):
            if not 0 <= size <= maximum:
                pytest.fail(f"Unbounded read of {self.path}: {size}")
            reads.append((self.path, size))
            return self.file.read(size)

    def guarded(opener, path, mode="r", *args, **kwargs):
        file = opener(path, mode, *args, **kwargs)
        if isinstance(path, (str, Path)) and Path(path) in paths and "r" in mode:
            opened.append(Path(path))
            return GuardedFile(file, Path(path))
        return file

    monkeypatch.setattr(builtins, "open", lambda *args, **kwargs: guarded(real_open, *args, **kwargs))
    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: guarded(real_path_open, *args, **kwargs))
    return opened, reads


@pytest.mark.parametrize("oversize_source", ["primary", "backup"])
def test_startup_file_ceiling(monkeypatch, tmp_path, capsys, oversize_source):
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    ceiling = 4096
    monkeypatch.setattr(persistence, "MAX_STARTUP_FILE_BYTES", ceiling)
    huge = b"private" * ceiling
    primary = huge if oversize_source == "primary" else b"{invalid"
    backup = huge if oversize_source == "backup" else _devices_json("backup").encode()
    devices_file.write_bytes(primary)
    backup_file.write_bytes(backup)
    with monkeypatch.context() as patch:
        opened, reads = guard_file_reads(patch, [devices_file, backup_file], ceiling + 1)
        assert persistence._load_startup_devices() == ([], False, True)
    assert opened == ([devices_file] if oversize_source == "primary" else [devices_file, backup_file])
    assert all(path != (devices_file if oversize_source == "primary" else backup_file) for path, _ in reads)
    assert runtime_state._recovery_reason == f"oversize_{oversize_source}"
    assert runtime_state._recovery_backup_contents is None
    assert devices_file.read_bytes() == primary
    assert backup_file.read_bytes() == backup
    output = capsys.readouterr().out
    assert f"Saved {oversize_source} configuration" in output
    assert f"{len(huge)} bytes" in output
    assert "recovery mode is active" in output
    assert "both saved files are kept as they are" in output
    assert "private" not in output


def test_startup_file_ceiling_boundary_and_bounded_reads(monkeypatch, tmp_path):
    devices_file, backup_file = _storage(monkeypatch, tmp_path)
    ceiling = 4096
    monkeypatch.setattr(persistence, "MAX_STARTUP_FILE_BYTES", ceiling)
    payload = _devices_json("boundary").encode().ljust(ceiling, b" ")
    devices_file.write_bytes(payload)
    opened, reads = guard_file_reads(monkeypatch, [devices_file, backup_file], ceiling + 1)
    assert persistence._load_startup_devices() == ([_normalized("boundary")], False, False)
    assert opened == [devices_file]
    assert reads == [(devices_file, ceiling + 1)]
    devices_file.write_bytes(payload + b" ")
    with pytest.raises(persistence.ConfigurationTooLargeError) as caught:
        persistence._read_bounded_text(str(devices_file))
    assert caught.value.size == ceiling + 1
    assert reads == [(devices_file, ceiling + 1)]


def test_startup_file_ceiling_catches_growth_after_fstat(monkeypatch, tmp_path, capsys):
    devices_file, _ = _storage(monkeypatch, tmp_path)
    ceiling = 4096
    monkeypatch.setattr(persistence, "MAX_STARTUP_FILE_BYTES", ceiling)
    devices_file.write_bytes(b"[]")
    real_fstat = os.fstat
    grew = False

    def grow_after_stat(fd):
        nonlocal grew
        info = real_fstat(fd)
        if not grew:
            grew = True
            with devices_file.open("ab") as file:
                file.write(b" " * (ceiling + 100))
        return info

    monkeypatch.setattr(persistence.os, "fstat", grow_after_stat)
    _, reads = guard_file_reads(monkeypatch, [devices_file], ceiling + 1)
    assert persistence._load_startup_devices() == ([], False, True)
    assert grew
    assert runtime_state._recovery_reason == "oversize_primary"
    assert f"{ceiling + 102} bytes" in capsys.readouterr().out
    assert reads == [(devices_file, ceiling + 1)]
