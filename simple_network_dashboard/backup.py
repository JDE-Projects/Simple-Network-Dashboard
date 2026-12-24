"""Backup validation and durable replacement of saved dashboard data."""

import base64
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError

from simple_network_dashboard import APP_VERSION, debug_log, persistence, update_check
from simple_network_dashboard.config import (
    APP_NAME,
    BACKUP_FORMAT,
    DEVICES_FILE,
    MAX_COMMAND_LEN,
    MAX_COMMANDS_PER_DEVICE,
    MAX_CONFIG_BYTES,
    MAX_CONFIRM_LEN,
    MAX_DEVICES,
    MAX_HOST_LEN,
    MAX_NAME_LEN,
    MAX_RESTORE_BODY_BYTES,
    MAX_USERNAME_LEN,
    PRE_RESTORE_DIR,
    RESTORE_MARKER_FILE,
    SETTINGS_FILE,
    SNMP_CREDENTIALS_FILE,
    socket_json_size,
)

_MAX_DEPTH = 12
_FIELDS = {"_app", "_backup_format", "app_version", "created", "devices", "settings"}


class BackupError(ValueError):
    """A plain validation error that does not expose backup contents."""


def _log(message: str) -> None:
    debug_log._debug_write(message)
    print(message, flush=True)


def download() -> dict:
    try:
        saved = json.loads(persistence._read_bounded_text(DEVICES_FILE))
    except FileNotFoundError:
        if Path(f"{DEVICES_FILE}.bak").exists():
            raise
        saved = []
    return {
        "_app": APP_NAME,
        "_backup_format": BACKUP_FORMAT,
        "app_version": APP_VERSION,
        "created": datetime.now(timezone.utc).isoformat(),
        "devices": [persistence._device_record(d) for d in persistence._validate_devices(saved)],
        "settings": {"auto_update_check": update_check.load_auto_update_check(SETTINGS_FILE)},
    }


def _limit_reasons(devices: list) -> list[str]:
    reasons = []
    if socket_json_size(devices) > MAX_CONFIG_BYTES:
        reasons.append(f"total size over {MAX_CONFIG_BYTES / 1024**2:g} MB")
    if len(devices) > MAX_DEVICES:
        reasons.append(f"more than {MAX_DEVICES} devices")
    if any(len(device["commands"]) > MAX_COMMANDS_PER_DEVICE for device in devices):
        reasons.append(f"a device with more than {MAX_COMMANDS_PER_DEVICE} saved commands")
    if any(
        len(device["name"]) > MAX_NAME_LEN
        or len(device["host"]) > MAX_HOST_LEN
        or len(device["username"]) > MAX_USERNAME_LEN
        or any(len(command["name"] or "") > MAX_NAME_LEN
               or len(command["command"] or "") > MAX_COMMAND_LEN
               or len(command["confirm"] or "") > MAX_CONFIRM_LEN for command in device["commands"])
        for device in devices
    ):
        reasons.append("text longer than the field limits")
    return reasons


def download_body(data: dict) -> tuple[bytes, bool]:
    """Return the backup file bytes and whether the data holds broken text.

    A hand-edited devices.json can hold a lone surrogate, which UTF-8 cannot
    carry. Such text is sent as a JSON escape so the download still works.
    """
    options = {"allow_nan": False, "separators": (",", ":")}
    try:
        return json.dumps(data, ensure_ascii=False, **options).encode("utf-8"), False
    except UnicodeEncodeError:
        return json.dumps(data, ensure_ascii=True, **options).encode("utf-8"), True


def download_warning(data: dict, body_size: int, broken_text: bool = False) -> str | None:
    if broken_text:
        return ("This backup cannot be restored because your saved devices.json holds broken "
                "text, most likely from editing it by hand. Fix or remove that text in "
                "devices.json and devices.json.bak on the server, restart the dashboard, "
                "then download a new backup.")
    if body_size > MAX_RESTORE_BODY_BYTES:
        return ("This dashboard cannot restore this backup file because it is over "
                f"{MAX_RESTORE_BODY_BYTES / 1024**2:g} MB. "
                "Remove saved commands or devices, then download a new backup.")
    reason = persistence.restore_limit_reason(persistence.restart_normalized(data["devices"]))
    if reason:
        return (f"This backup cannot be restored by this dashboard because {reason}. "
                "Remove saved commands or devices, then download a new backup.")
    reasons = _limit_reasons(data["devices"])
    if reasons:
        return ("Your saved configuration is over the dashboard's current limits "
                f"({', '.join(reasons)}). This backup holds all of it and can be restored. "
                "Remove saved commands or devices to bring it under the limits.")
    return None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BackupError("Duplicate JSON key.")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise BackupError("Invalid JSON number.")


def _check_depth(value, depth=0):
    if isinstance(value, (dict, list)):
        if depth >= _MAX_DEPTH:
            raise BackupError("JSON nesting is too deep.")
        for child in value.values() if isinstance(value, dict) else value:
            _check_depth(child, depth + 1)
    elif isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise BackupError("Invalid Unicode text in backup.") from None


def validate(body: bytes, device_model) -> dict:
    """Use the persistence validator and the API's device and command models."""
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant)
    except UnicodeError:
        raise BackupError("Backup is not valid UTF-8.") from None
    except RecursionError:
        raise BackupError("JSON nesting is too deep.") from None
    except BackupError:
        raise
    except ValueError:
        raise BackupError("Backup is not valid JSON.") from None
    _check_depth(data)
    if not isinstance(data, dict) or data.get("_app") != APP_NAME:
        raise BackupError("Missing or incorrect _app marker.")
    if type(data.get("_backup_format")) is not int or data["_backup_format"] != BACKUP_FORMAT:
        raise BackupError("Unsupported _backup_format.")
    version = data.get("app_version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){2}", version):
        raise BackupError("Malformed app_version.")
    if update_check._version_tuple(version) > update_check._version_tuple(APP_VERSION):
        raise BackupError("Backup app_version is newer than this dashboard.")
    if data.keys() - _FIELDS:
        raise BackupError("Unknown top-level field.")
    try:
        created = datetime.fromisoformat(data.get("created"))
        if created.utcoffset() != timedelta(0):
            raise ValueError
    except (TypeError, ValueError):
        raise BackupError("Invalid created date. Expected a UTC ISO 8601 timestamp.") from None
    settings = data.get("settings")
    if (not isinstance(settings, dict) or settings.keys() != {"auto_update_check"}
            or type(settings["auto_update_check"]) is not bool):
        raise BackupError("Invalid settings: expected only a boolean auto_update_check.")
    try:
        devices = persistence._validate_devices(data)
    except persistence.ConfigurationValidationError as error:
        raise BackupError(str(error)) from None
    for index, device in enumerate(devices, 1):
        if not re.fullmatch(r"dev_[0-9a-f]{12}", device["id"]):
            raise BackupError(f"Invalid device ID at device {index}.")
        if "snmp_login" in device:
            raise BackupError(f"Unknown saved device field at device {index}: snmp_login.")
        commands = device.get("commands")
        # An oversized list can conceal invalid entries from Pydantic. Validate
        # every command in batches that fit the normal collection limit.
        batches = [device]
        if commands and len(commands) > MAX_COMMANDS_PER_DEVICE:
            batches = [
                {**device, "commands": commands[start:start + MAX_COMMANDS_PER_DEVICE]}
                for start in range(0, len(commands), MAX_COMMANDS_PER_DEVICE)
            ]
        for batch in batches:
            try:
                device_model.model_validate(batch)
            except ValidationError as error:
                for issue in error.errors(include_input=False, include_context=False):
                    if issue["type"] in {"string_too_long", "too_long"}:
                        continue
                    if issue["type"] == "extra_forbidden":
                        raise BackupError(f"Unknown field at device {index}.") from None
                    field = ".".join(str(part) for part in issue["loc"])
                    raise BackupError(f"Invalid device {index} field {field}: {issue['msg']}.") from None
    normalized = persistence.restart_normalized(devices)
    reason = persistence.restore_limit_reason(normalized)
    if reason:
        raise BackupError(f"This backup is too large to restore: {reason}. "
                          "Remove saved commands or devices from the file and try again.")
    reasons = _limit_reasons(normalized)
    warnings = []
    if reasons:
        warnings.append("This backup is over the dashboard's current limits "
                        f"({', '.join(reasons)}). It will be restored as it is. "
                        "Until you trim it, changes that keep it over the limits are refused.")
    return {**data, "devices": normalized, "warnings": warnings}


def summary(data: dict) -> dict:
    return {
        "devices": len(data["devices"]),
        "commands": sum(len(d["commands"]) for d in data["devices"]),
        "created": data["created"],
        "app_version": data["app_version"],
        "warnings": data["warnings"],
    }


def _paths() -> dict[str, Path]:
    return {Path(path).name: Path(path) for path in (
        DEVICES_FILE, f"{DEVICES_FILE}.bak", SNMP_CREDENTIALS_FILE, SETTINGS_FILE,
    )}


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _marker(stage: str, missing: list[str], snmp_copy: bytes | None = None) -> None:
    record = {"stage": stage, "missing": missing}
    if snmp_copy is not None:
        # Keep the original SNMP contents private in the marker until the
        # restore is committed or rolled back.
        record["snmp_copy"] = base64.b64encode(snmp_copy).decode("ascii")
    persistence._write_private_payload(RESTORE_MARKER_FILE, json.dumps(record))


class MarkerRemovalError(OSError):
    """Neither the marker's removal nor its write-back is confirmed on disk.

    The marker can be missing or visible now, and either way can differ after
    a power cut, so saves must stay blocked until a restart runs startup
    recovery.
    """


def _remove_marker() -> None:
    path = Path(RESTORE_MARKER_FILE)
    contents = _read_optional(path)
    if contents is None:
        return
    path.unlink()
    try:
        persistence._fsync_data_directory()
    except OSError as error:
        try:
            persistence._write_private_payload(str(path), contents)
        except Exception as write_error:  # noqa: BLE001 - any write-back failure leaves no marker
            raise MarkerRemovalError("Restore marker removal not confirmed") from write_error
        raise error


def _copy_originals(originals: dict) -> None:
    directory = Path(PRE_RESTORE_DIR)
    directory.mkdir(mode=0o700, exist_ok=True)
    _remove_snmp_copy()
    for name, live_path in _paths().items():
        if name == Path(SNMP_CREDENTIALS_FILE).name:
            continue
        snapshot = originals[name]
        if snapshot is None:
            (directory / name).unlink(missing_ok=True)
        else:
            with live_path.open("rb") as source, persistence._open_private_file(str(snapshot)) as file:
                persistence._copy_chunks(source, file.buffer)
                file.flush()
                os.fsync(file.fileno())
    persistence._fsync_data_directory(str(directory))


def _restore_originals(originals: dict) -> None:
    failures = []
    for name, path in _paths().items():
        try:
            contents = originals[name]
            if contents is None:
                path.unlink(missing_ok=True)
            elif isinstance(contents, Path):
                persistence._write_private_payload(str(path), b"", source_file=contents)
            else:
                persistence._write_private_payload(str(path), contents)
        except Exception as error:  # noqa: BLE001 - attempt every remaining rollback file
            failures.append(error)
    persistence._fsync_data_directory()
    if failures:
        raise failures[0]
    _verify_originals(originals)


def _verify_originals(originals: dict) -> None:
    for name, path in _paths().items():
        contents = originals[name]
        if isinstance(contents, Path):
            with path.open("rb") as live, contents.open("rb") as snapshot:
                while True:
                    chunk = live.read(persistence._COPY_CHUNK_BYTES)
                    if chunk != snapshot.read(persistence._COPY_CHUNK_BYTES):
                        raise OSError("Restore verification failed")
                    if not chunk:
                        break
        elif contents is None:
            try:
                with path.open("rb"):
                    raise OSError("Restore verification failed")
            except FileNotFoundError:
                pass
        elif _read_optional(path) != contents:
            raise OSError("Restore verification failed")


def _snapshot_originals() -> dict:
    """Record missing files and snapshot destinations, retaining only SNMP bytes."""
    originals = {}
    for name, path in _paths().items():
        if name == Path(SNMP_CREDENTIALS_FILE).name:
            originals[name] = _read_optional(path)
        else:
            try:
                with path.open("rb"):
                    originals[name] = Path(PRE_RESTORE_DIR) / name
            except FileNotFoundError:
                originals[name] = None
    return originals


def _remove_snmp_copy() -> None:
    try:
        (Path(PRE_RESTORE_DIR) / Path(SNMP_CREDENTIALS_FILE).name).unlink()
    except FileNotFoundError:
        return
    persistence._fsync_data_directory(PRE_RESTORE_DIR)


APPLIED = "applied"
ROLLED_BACK = "rolled_back"
BLOCKED = "blocked"


def apply(data: dict, store) -> str:
    """Replace saved data while callers have drained writes and hold the SNMP lock.

    Returns APPLIED, ROLLED_BACK (previous data put back), or BLOCKED (the
    previous data is not confirmed on disk, so saves must stay disabled until
    a restart).
    """
    originals = None
    live_writes_started = False
    try:
        originals = _snapshot_originals()
        missing = [name for name, contents in originals.items() if contents is None]
        _marker("copying", missing)
        _copy_originals(originals)
        _marker("ready", missing, originals[Path(SNMP_CREDENTIALS_FILE).name])
        live_writes_started = True
        contents = json.dumps({"_app": APP_NAME, "devices": data["devices"]}, indent=2)
        persistence._write_private_payload(DEVICES_FILE, contents)
        persistence._write_private_payload(f"{DEVICES_FILE}.bak", contents)
        persistence._write_private_payload(SETTINGS_FILE, json.dumps(data["settings"]))
        persistence._write_private_payload(SNMP_CREDENTIALS_FILE, store.filtered_payload(data["devices"]))
        _remove_marker()
    except Exception as error:  # noqa: BLE001 - every failure must trigger rollback
        _log(f"RESTORE FAILED: {type(error).__name__}")
        try:
            if live_writes_started:
                if isinstance(error, MarkerRemovalError) or not Path(RESTORE_MARKER_FILE).exists():
                    # The marker's removal was not confirmed and its write-back
                    # failed. The marker can be visible yet not confirmed on
                    # disk, so its presence proves nothing. Rolling back then
                    # could leave a mix of restored and previous files that
                    # startup recovery cannot see after a power cut, so write
                    # the marker again first. If that fails, leave the fully
                    # restored files in place: either they stay, or startup
                    # recovery finds a marker and puts every previous file back.
                    try:
                        _marker("ready", missing, originals[Path(SNMP_CREDENTIALS_FILE).name])
                    except Exception as marker_error:  # noqa: BLE001 - no marker means no rollback
                        _log(f"RESTORE MARKER REWRITE FAILED: {type(marker_error).__name__}, "
                             "restored data left in place")
                        return BLOCKED
                _restore_originals(originals)
            # Before live writes start, a partial snapshot is not needed for
            # rollback. The original live files have not been modified.
            if originals is not None:
                _remove_marker()
        except Exception as rollback_error:  # noqa: BLE001 - retain marker on any rollback failure
            _log(f"RESTORE ROLLBACK FAILED: {type(rollback_error).__name__}")
            return BLOCKED
        if isinstance(error, MarkerRemovalError):
            _log("RESTORE ROLLED BACK: previous data put back, marker removal not confirmed")
            return BLOCKED
        _log("RESTORE ROLLED BACK: previous data put back")
        return ROLLED_BACK
    _log(f"RESTORE applied: {len(data['devices'])} devices")
    return APPLIED


def recover_interrupted() -> bool:
    """Restore the verified previous files before any startup data loads."""
    try:
        try:
            marker_contents = Path(RESTORE_MARKER_FILE).read_bytes()
            record = json.loads(marker_contents.decode("utf-8"))
        except FileNotFoundError:
            pass
        else:
            stage = record["stage"]
            missing = record["missing"]
            if not isinstance(missing, list) or any(name not in _paths() for name in missing):
                raise ValueError("Invalid restore marker")
            if stage == "ready":
                originals = {}
                snmp_name = Path(SNMP_CREDENTIALS_FILE).name
                for name in _paths():
                    if name in missing:
                        originals[name] = None
                    elif name == snmp_name and "snmp_copy" in record:
                        originals[name] = base64.b64decode(record["snmp_copy"], validate=True)
                    elif name == snmp_name:
                        originals[name] = (Path(PRE_RESTORE_DIR) / name).read_bytes()
                    else:
                        snapshot = Path(PRE_RESTORE_DIR) / name
                        with snapshot.open("rb"):
                            originals[name] = snapshot
                # A visible marker may not be confirmed on disk. Write it again
                # before undoing anything, so a power cut part way through
                # still leaves a marker for the next start.
                persistence._write_private_payload(RESTORE_MARKER_FILE, marker_contents)
                _restore_originals(originals)
            elif stage != "copying":
                raise ValueError("Invalid restore marker")
            _remove_marker()
            _log("RESTORE INTERRUPTED: previous data put back")
    except Exception as error:  # noqa: BLE001 - leave the marker and block writes on failure
        _log(f"RESTORE INTERRUPTED RECOVERY FAILED: {type(error).__name__}")
        return False
    try:
        _remove_snmp_copy()
    except OSError as error:
        _log(f"RESTORE SNMP COPY CLEANUP FAILED: {type(error).__name__}")
    return True
