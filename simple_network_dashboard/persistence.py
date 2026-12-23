import json
import os
import shutil
import tempfile
from pathlib import Path

from simple_network_dashboard import debug_log, runtime_state
from simple_network_dashboard.config import (
    APP_NAME,
    DATA_DIR,
    DEVICES_FILE,
    MAX_METRICS_PORT,
    MAX_RESTORE_CONFIG_BYTES,
    MAX_RESTORE_DEVICES,
    MAX_STARTUP_FILE_BYTES,
    MIN_METRICS_PORT,
    SNMP_DEFAULT_PORT,
    socket_json_size,
)

_COPY_CHUNK_BYTES = 1024 * 1024


class ConfigurationTooLargeError(OSError):
    """A saved configuration exceeds the on-disk byte ceiling."""

    def __init__(self, size: int):
        self.size = size
        super().__init__(f"Saved configuration file is {size} bytes")


def _read_bounded_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as file:
        size = os.fstat(file.fileno()).st_size
        if size > MAX_STARTUP_FILE_BYTES:
            raise ConfigurationTooLargeError(size)
        # Limit bytes before decoding, including if the file has grown.
        contents = file.buffer.read(MAX_STARTUP_FILE_BYTES + 1)
        if len(contents) > MAX_STARTUP_FILE_BYTES:
            raise ConfigurationTooLargeError(max(len(contents), os.fstat(file.fileno()).st_size))
    # Preserve the universal newline handling of the previous text reads.
    return contents.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


class ConfigurationValidationError(ValueError):
    """The configuration does not match the expected structure.

    The message never includes file contents or field values.
    """


def _invalid(reason: str) -> ConfigurationValidationError:
    return ConfigurationValidationError(reason)


def _validate_command(c) -> None:
    if not isinstance(c, dict):
        raise _invalid("command entry is not an object")
    for key in ("command", "name", "confirm"):
        value = c.get(key)
        if value is not None and not isinstance(value, str):
            raise _invalid(f"command field '{key}' is not text")
    sudo = c.get("sudo")
    if sudo is not None and not isinstance(sudo, bool):
        raise _invalid("command field 'sudo' is not true or false")


def _validate_devices(data) -> list:
    """Check the parsed structure and return the device list, or raise."""
    if isinstance(data, dict):
        devices = data.get("devices")
        if not isinstance(devices, list):
            raise _invalid("'devices' is missing or is not a list")
    elif isinstance(data, list):
        devices = data
    else:
        raise _invalid("top level is not an object or a list")
    seen_ids = set()
    for d in devices:
        if not isinstance(d, dict):
            raise _invalid("device entry is not an object")
        for key in ("id", "name", "host", "username"):
            if not isinstance(d.get(key), str):
                raise _invalid(f"device field '{key}' is missing or is not text")
        if not d["id"]:
            raise _invalid("device id is empty")
        if d["id"] in seen_ids:
            raise _invalid("device id is duplicated")
        seen_ids.add(d["id"])
        cmds = d.get("commands")
        if cmds is not None:
            if not isinstance(cmds, list):
                raise _invalid("device field 'commands' is not a list")
            for c in cmds:
                _validate_command(c)
        port = d.get("metrics_port")
        if port is not None:
            if (
                not isinstance(port, int)
                or isinstance(port, bool)
                or not MIN_METRICS_PORT <= port <= MAX_METRICS_PORT
            ):
                raise _invalid("device field 'metrics_port' is not a valid port")
        if not isinstance(d.get("node_exporter", True), bool):
            raise _invalid("device field 'node_exporter' is not true or false")
        snmp = d.get("snmp", {})
        if not isinstance(snmp, dict):
            raise _invalid("device field 'snmp' is not an object")
        if not isinstance(snmp.get("enabled", False), bool):
            raise _invalid("SNMP field 'enabled' is not true or false")
        port = snmp.get("port", SNMP_DEFAULT_PORT)
        if type(port) is not int or not 1 <= port <= 65535:
            raise _invalid("SNMP field 'port' is not a valid port")
    return devices


def _parse_devices(contents: str) -> list:
    """Parse, validate, and normalize a devices.json payload.

    Raises ConfigurationValidationError when the structure is not acceptable.
    """
    devices = _validate_devices(json.loads(contents))
    normalized = [_norm(d) for d in devices]
    try:
        json.dumps(normalized, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid("configuration contains invalid Unicode text") from None
    return normalized


def restore_limit_reason(devices: list) -> str | None:
    if socket_json_size(devices) > MAX_RESTORE_CONFIG_BYTES:
        return f"its devices and saved commands are over {MAX_RESTORE_CONFIG_BYTES / 1024**2:g} MB"
    if len(devices) > MAX_RESTORE_DEVICES:
        return f"it has more than {MAX_RESTORE_DEVICES:,} devices"
    return None


def restart_normalized(devices: list) -> list:
    # A whitespace-only command name becomes empty on the first pass and gets
    # its default name on startup. Measure the stable, restart-normalized list.
    return [_norm(_norm(device)) for device in devices]


def _startup_over_restore_limit(devices: list, source: str) -> bool:
    normalized = restart_normalized(devices)
    if restore_limit_reason(normalized) is None:
        return False
    runtime_state._recovery_reason = f"oversize_{source}"
    print(
        f"WARNING: Saved {source} configuration exceeds the restore ceiling "
        f"({socket_json_size(normalized)} bytes, {len(normalized)} devices). "
        "Configuration recovery mode is active; both saved files are kept as they are.",
        flush=True,
    )
    return True


def _startup_over_file_limit(error: ConfigurationTooLargeError, source: str) -> None:
    runtime_state._recovery_reason = f"oversize_{source}"
    print(
        f"WARNING: Saved {source} configuration exceeds the on-disk ceiling "
        f"({error.size} bytes). "
        "Configuration recovery mode is active; both saved files are kept as they are.",
        flush=True,
    )


def _load_startup_devices() -> tuple[list, bool, bool]:
    """Load the primary once, repairing it from a valid backup when possible.

    Returns devices, whether a repair succeeded, and whether failed repair left
    the process in restart-latched read-only mode, or the restore ceiling was exceeded.
    """
    runtime_state._recovery_backup_contents = None
    runtime_state._recovery_reason = None
    try:
        devices = _parse_devices(_read_bounded_text(DEVICES_FILE))
    except ConfigurationTooLargeError as error:
        _startup_over_file_limit(error, "primary")
        return [], False, True
    except Exception as primary_error:
        try:
            backup_contents = _read_bounded_text(f"{DEVICES_FILE}.bak")
            devices = _parse_devices(backup_contents)
        except ConfigurationTooLargeError as error:
            _startup_over_file_limit(error, "backup")
            return [], False, True
        except Exception as backup_error:
            if isinstance(primary_error, FileNotFoundError) and isinstance(
                backup_error, FileNotFoundError
            ):
                return [], False, False
            print(
                "WARNING: Configuration recovery mode is active. "
                "Neither configuration copy could be loaded; "
                "configuration changes are disabled to protect the existing files.",
                flush=True,
            )
            return [], False, True
        if _startup_over_restore_limit(devices, "backup"):
            return [], False, True
        try:
            _restore_and_verify_primary(backup_contents)
        except Exception as repair_error:
            runtime_state._recovery_backup_contents = backup_contents
            print(
                "WARNING: Configuration recovery mode is active. "
                "Automatic restoration from the validated backup did not complete "
                f"({type(repair_error).__name__}); "
                "configuration changes are disabled until recovery succeeds.",
                flush=True,
            )
            return devices, False, True
        print(
            "NOTICE: Configuration was restored automatically from its validated backup because "
            f"{_configuration_failure_reason(primary_error)}.",
            flush=True,
        )
        return devices, True, False
    else:
        if _startup_over_restore_limit(devices, "primary"):
            return [], False, True
        return devices, False, False


def _configuration_failure_reason(error: Exception) -> str:
    """Describe a primary-load failure without including file contents or raw errors."""
    if isinstance(error, FileNotFoundError):
        return "the primary configuration is missing"
    if isinstance(error, json.JSONDecodeError):
        return "the primary configuration contains invalid JSON"
    if isinstance(error, UnicodeError):
        return "the primary configuration is not valid UTF-8"
    if isinstance(error, OSError):
        return f"the primary configuration could not be read ({type(error).__name__})"
    if isinstance(error, ConfigurationValidationError):
        return "the primary configuration has an unsupported structure"
    return f"the primary configuration could not be normalized ({type(error).__name__})"


def _open_private_file(path: str, *, buffering: int = -1):
    fd = None
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        file = os.fdopen(fd, "w", encoding="utf-8", buffering=buffering)
        fd = None
        return file
    except Exception:
        if fd is not None:
            os.close(fd)
        raise


def _open_private_temp_file() -> tuple[str, object]:
    """Create a private, same-directory file for an atomic configuration save."""
    fd = None
    path = None
    try:
        fd, path = tempfile.mkstemp(prefix=".devices-", suffix=".tmp", dir=DATA_DIR)
        os.fchmod(fd, 0o600)
        file = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        return path, file
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if path is not None:
            try:
                os.unlink(path)
            except OSError:
                pass
        raise


def _fsync_data_directory(directory: str | None = None) -> None:
    """Persist the replacement entry after the temporary file is replaced."""
    # Windows does not force-flush this directory entry, so a crash or power loss
    # can lose the just-replaced file's directory update during local development.
    if os.name == "nt":
        return
    fd = None
    try:
        fd = os.open(directory or DATA_DIR, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        os.fsync(fd)
    finally:
        if fd is not None:
            os.close(fd)


def _copy_chunks(source, destination) -> None:
    shutil.copyfileobj(source, destination, length=_COPY_CHUNK_BYTES)


def _write_private_payload(
    path: str, contents: str | bytes, on_replaced=None, *, source_file: Path | None = None,
) -> None:
    """Durably replace a private file, streaming from source_file when supplied."""
    temp_path = None
    try:
        temp_path, f = _open_private_temp_file()
        with f:
            if source_file is not None:
                with source_file.open("rb") as source:
                    _copy_chunks(source, f.buffer)
            elif isinstance(contents, bytes):
                f.buffer.write(contents)
            else:
                f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
        temp_path = None
        if on_replaced is not None:
            on_replaced()
        _fsync_data_directory()
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _replace_primary_from_backup(contents: str) -> None:
    """Atomically restore the exact validated backup payload to the primary."""
    _write_private_payload(DEVICES_FILE, contents)


def _restore_and_verify_primary(contents: str) -> None:
    """Restore an already-validated payload and prove the replacement can load."""
    _replace_primary_from_backup(contents)
    _parse_devices(_read_bounded_text(DEVICES_FILE))


def _save(devices: list) -> bool:
    if runtime_state._recovery_mode:
        msg = "SAVE REJECTED: configuration recovery mode is read-only until recovery succeeds."
        debug_log._debug_write(msg)
        print(msg, flush=True)
        return False
    replaced = False

    def primary_replaced() -> None:
        nonlocal replaced
        replaced = True
        runtime_state._devices_cache = rebuilt

    try:
        rebuilt = [_device_record(d) for d in _validate_devices(devices)]
        contents = json.dumps({"_app": APP_NAME, "devices": rebuilt}, indent=2)
        _write_private_payload(DEVICES_FILE, contents, primary_replaced)
        _write_private_payload(f"{DEVICES_FILE}.bak", contents)
        return True
    except Exception:
        if replaced:
            msg = "SAVE UNCONFIRMED: primary configuration was replaced but the durable mirrored save did not complete."
        else:
            msg = "SAVE FAILED: could not persist device configuration."
        debug_log._debug_write(msg)
        print(msg, flush=True)  # always visible in the systemd journal, even with debug logging off
        return False


def _norm(d: dict) -> dict:
    cmds = d.get("commands", [])
    if not isinstance(cmds, list):
        cmds = []
    clean = []
    for c in cmds:
        if not isinstance(c, dict):
            continue
        cmd = (c.get("command") or "").strip()
        if not cmd:
            continue
        clean.append({
            "name":    (c.get("name") or cmd[:24]).strip(),
            "command": cmd,
            "sudo":    bool(c.get("sudo", False)),
            "confirm": (c.get("confirm") or "").strip(),
        })
    return _device_record({**d, "commands": clean})


def _device_record(d: dict) -> dict:
    snmp = d.get("snmp", {})
    return {
        **{field: d[field] for field in ("id", "name", "host", "username") if field in d},
        "metrics_port": int(d.get("metrics_port") or 9100),
        "commands": [
            {
                "name": c.get("name", ""),
                "command": c.get("command", ""),
                "sudo": c.get("sudo", False),
                "confirm": c.get("confirm", ""),
            }
            for c in d.get("commands") or []
        ],
        "node_exporter": d.get("node_exporter", True),
        "snmp": {
            "enabled": snmp.get("enabled", False),
            "port": snmp.get("port", SNMP_DEFAULT_PORT),
        },
    }
