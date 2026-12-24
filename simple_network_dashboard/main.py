"""
Simple Network Dashboard — FastAPI backend.

Serves the static UI, exposes REST endpoints for device/SSH management,
and pushes real-time metrics + SSH events over a WebSocket.
"""

import asyncio
import copy
import hmac
import json
import os
import re
import secrets
import stat
import sys
import time
import uuid

from collections.abc import Callable
from contextlib import asynccontextmanager, nullcontext
from ipaddress import ip_address
from typing import Annotated, Literal, Optional

from argon2.exceptions import Argon2Error
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from starlette.background import BackgroundTask

from simple_network_dashboard import APP_VERSION, backup, debug_log, persistence, runtime_state, snmp_credentials, snmp_poller
from simple_network_dashboard.auth import load_auth_state, verify_password
from simple_network_dashboard.backup import BackupError
from simple_network_dashboard.config import (
    APP_NAME,
    AUTH_FILE,
    BASE_DIR,
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    DASHBOARD_ROOT_CERT,
    DATA_DIR,  # noqa: F401 - re-exported so tests can read main.DATA_DIR
    DEVICES_FILE,
    LOG_DIR,
    MAX_COMMAND_LEN,
    MAX_COMMANDS_PER_DEVICE,
    MAX_CONFIG_BYTES,
    MAX_CONFIRM_LEN,
    MAX_DEVICES,
    MAX_HOST_LEN,
    MAX_METRICS_PORT,
    MAX_NAME_LEN,
    MAX_REQUEST_BODY_BYTES,
    MAX_RESTORE_BODY_BYTES,
    MAX_USERNAME_LEN,
    MIN_METRICS_PORT,
    PUBLIC_ORIGIN_ENV,
    SESSION_COOKIE_NAME,
    SESSIONS_FILE,
    SETTINGS_FILE,
    SNMP_DEFAULT_PORT,
    WRITE_DRAIN_TIMEOUT_SECONDS,
    WS_POLICY_VIOLATION_CODE,
    WS_RELEASE_GRACE_SECONDS,
    WS_REVALIDATE_SECONDS,
    socket_json_size,
    _ws_revalidate_seconds,  # noqa: F401 - re-exported so tests can call main._ws_revalidate_seconds
    _CONTENT_SECURITY_POLICY,
    _PUBLIC_PATHS,
    _UNSAFE_METHODS,
)
from simple_network_dashboard.metrics_poller import fetch_metrics
from simple_network_dashboard.metrics_scheduler import MetricsScheduler
from simple_network_dashboard.session_manager import LoginThrottle, REMEMBERED_SECONDS, SessionStorageError, SessionStore
from simple_network_dashboard.ssh_manager import SSHManager
from simple_network_dashboard.update_check import (
    UpdateCheckCoordinator,
    _fetch_latest_version,
    _update_error_reason,
    _version_tuple,
    load_auto_update_check,
)
from simple_network_dashboard.ws_manager import METRICS_SOURCES, _WSManager


# ---------------------------------------------------------------------------
# WebSocket connection manager
# ---------------------------------------------------------------------------


ws_mgr = _WSManager()
debug_log.install_ssh_library_logging()

_metrics_scheduler: MetricsScheduler | None = None

_recovery_retry_lock = asyncio.Lock()

# Pending SSH-release tasks per owner, scheduled when their last socket drops
_pending_releases: dict[str, asyncio.Task] = {}
_session_store = SessionStore(SESSIONS_FILE)
_login_throttle = LoginThrottle()
_login_lock = asyncio.Lock()
_snmp_store = snmp_credentials.CredentialStore()


def _cancel_pending_release(owner: str):
    task = _pending_releases.pop(owner, None)
    if task:
        task.cancel()


async def _release_after_grace(owner: str):
    await asyncio.sleep(WS_RELEASE_GRACE_SECONDS)
    _pending_releases.pop(owner, None)
    # Re-check in case a reconnect arrived but cancellation hasn't landed yet
    if ws_mgr.owner_count(owner) == 0:
        ssh_mgr.release_owner(owner, reason="browser closed")


async def _broadcast(msg: dict):
    """Broadcast wrapper that writes SSH status events to the debug log.
    If msg contains a private '_owner' key, route to that owner only;
    otherwise broadcast to everyone.  The key is popped before sending."""
    debug_tag = msg.pop("_debug_tag", None)
    reason = msg.pop("_reason", None)
    if debug_log._debug_enabled():
        t   = msg.get("type", "")
        did = msg.get("device_id", "")
        if t == "ssh_status":
            tag = debug_tag or did
            state = msg.get("state", "")
            suffix = f" ({reason or 'unknown'})" if state == "idle" else ""
            debug_log._debug_write(f"SSH [{tag}] → {state}{suffix}")
    owner = msg.pop("_owner", None)
    still_current = msg.pop("_still_current", None)
    if owner:
        if still_current is None:
            await ws_mgr.send_to_owner(owner, msg)
        else:
            await ws_mgr.send_to_owner(owner, msg, still_current=still_current)
    else:
        if still_current is None:
            await ws_mgr.broadcast(msg)
        else:
            await ws_mgr.broadcast(msg, still_current=still_current)


ssh_mgr = SSHManager(_broadcast, debug_log._debug_write, lambda owner: ws_mgr.owner_count(owner) > 0)


# Shared error message for endpoints that fail to persist a device change
_SAVE_ERROR = "Server could not write devices.json (check file ownership/permissions on the server)."
_RECOVERY_READ_ONLY_ERROR = (
    "Configuration changes are unavailable while the dashboard is in recovery mode."
)
_DEVICE_LIMIT_ERROR = "The device limit of 250 has been reached."
_UNKNOWN_DEVICE_ERROR = "That device does not exist."
_REQUEST_BODY_TOO_LARGE_ERROR = "Request body is too large."
_WRITE_DRAIN_TIMEOUT_ERROR = "Other changes are still saving. Try again in a moment."


# ---------------------------------------------------------------------------
# Metrics polling loop (background asyncio task)
# ---------------------------------------------------------------------------

def _is_valid_selection(device_id) -> bool:
    """A select_device id is accepted only if it clears the selection (null
    or empty) or names a device in the current list."""
    if device_id is None or device_id == "":
        return True
    if not isinstance(device_id, str):
        return False
    return any(d.get("id") == device_id for d in runtime_state._devices_cache)


async def _metrics_loop():
    await _metrics_scheduler.run()


async def _refresh_metrics_settings(credentials_changed_for: str | None = None):
    if _metrics_scheduler is not None:
        await _metrics_scheduler.settings_changed(credentials_changed_for)


async def _idle_loop():
    while True:
        ssh_mgr.tick_idle()
        await asyncio.sleep(2)


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------

_boot_id = secrets.token_urlsafe(16)
_lifespan_started_at = 0.0
_restarting = False
_restoring = False
_restore_recovery_failed = False
_RESTORE_RECOVERY_FAILED_ERROR = (
    "A restore did not finish cleanly, so changes are paused to protect your saved data. "
    "Restart the dashboard to finish it. If this message comes back after a restart, "
    "run journalctl -u simple-network-dashboard on the server to see why."
)
_active_writes = 0
_writes_drained: asyncio.Event | None = None
_shutdown_handler: Callable[[], None] | None = None


def set_shutdown_handler(handler: Callable[[], None] | None) -> None:
    global _shutdown_handler
    _shutdown_handler = handler


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _snmp_store, _metrics_scheduler, _lifespan_started_at, _restoring, _restore_recovery_failed
    _lifespan_started_at = time.monotonic()
    _restoring = False
    _restore_recovery_failed = not backup.recover_interrupted()
    if _restore_recovery_failed:
        runtime_state._devices_cache, runtime_state._recovered_notice, runtime_state._recovery_mode = [], False, True
        runtime_state._recovery_backup_contents = None
        runtime_state._recovery_reason = None
    else:
        runtime_state._devices_cache, runtime_state._recovered_notice, runtime_state._recovery_mode = persistence._load_startup_devices()
    _snmp_store = snmp_credentials.CredentialStore.load()
    runtime_state._storage_warning = runtime_state._recovery_mode
    if os.path.exists(DEVICES_FILE) and not os.access(DEVICES_FILE, os.W_OK):
        runtime_state._storage_warning = True
        print(f"WARNING: {DEVICES_FILE} is not writable. Device and command changes will NOT be saved.", flush=True)
    config_size = socket_json_size(runtime_state._devices_cache)
    if config_size > MAX_CONFIG_BYTES:
        msg = (f"WARNING: saved configuration is {config_size} bytes, over the {MAX_CONFIG_BYTES} byte "
               "limit. Saves that add to it are refused, and browsers may fail to load the dashboard. "
               "Remove saved commands or devices to bring it under the limit.")
        debug_log._debug_write(msg)
        print(msg, flush=True)
    ssh_mgr.set_loop(asyncio.get_running_loop())
    debug_log.configure(broadcaster=ws_mgr.broadcast, loop=asyncio.get_running_loop())
    _metrics_scheduler = MetricsScheduler(
        ws_mgr, lambda: {device["id"]: device for device in runtime_state._devices_cache},
        lambda: _snmp_store, fetch_metrics, fetch_snmp=snmp_poller.fetch_snmp_metrics,
    )
    await _refresh_metrics_settings()
    updates = UpdateCheckCoordinator(load_auto_update_check(SETTINGS_FILE), ws_mgr.broadcast, _fetch_latest_version)
    app.state.update_checks = updates
    update_task = asyncio.create_task(updates.run_daily())
    metrics_task = asyncio.create_task(_metrics_loop())
    idle_task    = asyncio.create_task(_idle_loop())
    try:
        yield
    finally:
        metrics_task.cancel()
        idle_task.cancel()
        update_task.cancel()
        await updates.close()
        await asyncio.gather(metrics_task, idle_task, update_task, return_exceptions=True)
        del app.state.update_checks
        await _metrics_scheduler.close()
        _metrics_scheduler = None
        ssh_mgr.shutdown_delivery()
        ssh_mgr.disconnect_all(reason="dashboard restarting" if _restarting else "server shutdown")
        debug_log.close_on_shutdown()


# FastAPI's automatic OpenTelemetry export stays off even if the environment
# asks for it, so the app can never send traces, metrics, or logs anywhere.
app = FastAPI(title=APP_NAME, lifespan=lifespan, telemetry={"auto_configure": False})
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


def _is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith("/static/")


def _set_csrf_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        path="/",
        secure=True,
        httponly=False,
        samesite="strict",
    )


def _expire_csrf_cookie(response: Response) -> None:
    response.delete_cookie(CSRF_COOKIE_NAME, path="/", secure=True, httponly=False, samesite="strict")


def _csrf_is_valid(request: Request) -> bool:
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME)
    header_token = request.headers.get(CSRF_HEADER_NAME)
    return bool(cookie_token and header_token and hmac.compare_digest(cookie_token, header_token))


def _same_host_wss_source(request: Request) -> str:
    """Build a CSP source for the browser's exact HTTPS host and port."""
    hostname = request.url.hostname
    if not hostname:
        return ""
    try:
        address = ip_address(hostname)
        source_host = f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        try:
            hostname.encode("ascii")
        except UnicodeEncodeError:
            return ""
        labels = hostname.rstrip(".").split(".")
        if (
            len(hostname) > 253
            or any(not label or len(label) > 63 for label in labels)
            or any(label[0] == "-" or label[-1] == "-" for label in labels)
            or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-." for character in hostname)
        ):
            return ""
        source_host = hostname.rstrip(".")
    try:
        port = request.url.port
    except ValueError:
        return ""
    return f" wss://{source_host}{f':{port}' if port is not None else ''}"


def _add_security_headers(response: Response, request: Request) -> Response:
    path = request.url.path
    response.headers["Strict-Transport-Security"] = "max-age=31536000"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=(), usb=()"
    response.headers["Content-Security-Policy"] = _CONTENT_SECURITY_POLICY.format(
        wss_source=_same_host_wss_source(request)
    )
    if not path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(Exception)
async def internal_server_error(request: Request, _error: Exception):
    """Keep unexpected HTTP failures private and apply browser protections."""
    response = JSONResponse({"detail": "Internal server error."}, status_code=500)
    return _add_security_headers(response, request)


@app.exception_handler(RequestValidationError)
async def request_validation_error(request: Request, error: RequestValidationError):
    """Reshape FastAPI's default validation-error body into the app's own shape."""
    message = "The request was not valid."
    if any(tuple(item.get("loc", ()))[-2:] == ("snmp_login", "auth_protocol") for item in error.errors()):
        message = "Choose an SNMP authentication protocol that matches the device."
    response = JSONResponse({"ok": False, "error": message}, status_code=422)
    return _add_security_headers(response, request)


@app.middleware("http")
async def refuse_writes_during_restart(request: Request, call_next):
    global _active_writes, _writes_drained
    path = request.url.path
    method = request.method
    # Revalidate after the upload, before admitting a protected change request.
    if (method in _UNSAFE_METHODS and not _is_public_path(path)
            and not await _current_session_is_valid(request)):
        return _add_security_headers(
            JSONResponse({"detail": "Authentication required."}, status_code=401), request,
        )

    # Both control routes handle their own authenticated conflict responses.
    # Sign-in and sign-out remain available while changes are disabled.
    if (method not in _UNSAFE_METHODS or not path.startswith("/api/")
            or (method == "POST" and path in {"/api/restart", "/api/restore/apply", "/api/auth/login", "/api/auth/logout"})):
        return await call_next(request)
    if _restarting or _restoring or _restore_recovery_failed:
        if _restore_recovery_failed:
            error = _RESTORE_RECOVERY_FAILED_ERROR
        else:
            error = "The dashboard is restarting." if _restarting else "A restore is in progress."
        return _add_security_headers(
            JSONResponse({"ok": False, "error": error}, status_code=503),
            request,
        )

    saves_configuration = (
        (method == "POST" and path in {"/api/devices", "/api/settings/auto-update-check", "/api/retry-recovery"})
        or (method == "DELETE" and re.fullmatch(r"/api/devices/[^/]+", path))
        or (method == "PUT" and re.fullmatch(r"/api/devices/[^/]+/commands", path))
    )
    if not saves_configuration:
        return await call_next(request)

    # The last admitted configuration write signals that saved files can be
    # read or replaced.
    if not _active_writes:
        _writes_drained = asyncio.Event()
    _active_writes += 1
    try:
        return await call_next(request)
    finally:
        _active_writes -= 1
        if not _active_writes:
            _writes_drained.set()


@app.middleware("http")
async def limit_request_body_size(request: Request, call_next):
    """Reject oversized request bodies before they reach any handler.

    Checks the declared Content-Length header first as a fast rejection, then
    checks the bytes actually read while draining the body, so a missing or
    lying Content-Length header cannot slip an oversized body through.

    Downstream handlers read the body via ``request.body()``/``request.json()``,
    which Starlette serves from ``request._body`` once populated. Filling that
    cache here (instead of handing call_next a fresh Request) lets us abort as
    soon as the running total crosses the limit, rather than buffering an
    unbounded body first.
    """
    limit = MAX_RESTORE_BODY_BYTES if (
        request.method == "POST" and request.url.path in {"/api/restore/check", "/api/restore/apply"}
    ) else MAX_REQUEST_BODY_BYTES
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = None
        if declared_length is not None and declared_length > limit:
            return _add_security_headers(
                JSONResponse({"ok": False, "error": _REQUEST_BODY_TOO_LARGE_ERROR}, status_code=413),
                request,
            )

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            return _add_security_headers(
                JSONResponse({"ok": False, "error": _REQUEST_BODY_TOO_LARGE_ERROR}, status_code=413),
                request,
            )

    request._body = bytes(body)  # noqa: SLF001 - populates Starlette's own body cache
    return await call_next(request)


@app.middleware("http")
async def protect_http_requests(request: Request, call_next):
    """Enforce browser-session and double-submit CSRF rules for HTTP only."""
    path = request.url.path
    is_public = _is_public_path(path)

    if path == "/api/auth/login":
        if request.method in _UNSAFE_METHODS and not _csrf_is_valid(request):
            return _add_security_headers(JSONResponse({"detail": "CSRF validation failed."}, status_code=403), request)
    elif not is_public:
        if not await _current_session_is_valid(request):
            if path.startswith("/api/"):
                return _add_security_headers(JSONResponse({"detail": "Authentication required."}, status_code=401), request)
            response = Response(status_code=307, headers={"Location": "/login"})
            return _add_security_headers(response, request)
        if request.method in _UNSAFE_METHODS and not _csrf_is_valid(request):
            return _add_security_headers(JSONResponse({"detail": "CSRF validation failed."}, status_code=403), request)

    response = await call_next(request)
    needs_csrf_cookie = (
        request.method == "GET"
        and not request.cookies.get(CSRF_COOKIE_NAME)
        and (path == "/login" or not is_public)
        and response.status_code not in {401, 413}
    )
    if needs_csrf_cookie:
        _set_csrf_cookie(response, secrets.token_urlsafe(32))
    return _add_security_headers(response, request)


async def _drain_writes():
    while _active_writes:
        await _writes_drained.wait()


@app.post("/api/restart")
async def restart_dashboard():
    global _restarting
    handler = _shutdown_handler
    if handler is None:
        return JSONResponse({"ok": False, "error": "Restart is not available."}, status_code=503)
    if _restarting:
        return JSONResponse({"ok": False, "error": "The dashboard is already restarting."}, status_code=409)
    if _restoring:
        return JSONResponse({"ok": False, "error": "A restore is in progress."}, status_code=409)
    if time.monotonic() - _lifespan_started_at < 15:
        return JSONResponse(
            {"ok": False, "error": "The dashboard just started. Try again in a few seconds."},
            status_code=409,
        )

    # The checks and update run on the event loop without yielding.
    _restarting = True
    message = "RESTART requested from the dashboard"
    debug_log._debug_write(message)
    print(message, flush=True)
    return JSONResponse({"ok": True}, background=BackgroundTask(handler))


@app.get("/")
async def root():
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"))


@app.get("/login")
async def login_page():
    return FileResponse(os.path.join(BASE_DIR, "static", "login.html"))


def _effective_client_address(request: Request) -> str:
    """Use Caddy's client address only for loopback backend requests."""
    peer = request.client.host if request.client else ""
    try:
        loopback_peer = ip_address(peer).is_loopback
    except ValueError:
        loopback_peer = False
    forwarded = request.headers.get("x-forwarded-for", "")
    if loopback_peer and forwarded:
        candidate = forwarded.split(",", 1)[0].strip()
        try:
            return str(ip_address(candidate))
        except ValueError:
            pass
    return peer or "unknown"


def _set_session_cookie(response: Response, token: str, remembered: bool) -> None:
    options: dict[str, object] = {
        "key": SESSION_COOKIE_NAME,
        "value": token,
        "path": "/",
        "secure": True,
        "httponly": True,
        "samesite": "strict",
    }
    if remembered:
        options["max_age"] = REMEMBERED_SECONDS
    response.set_cookie(**options)


def _expire_session_cookie(response: Response) -> None:
    response.delete_cookie(
        SESSION_COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict"
    )


async def _session_token_is_valid(token: str | None) -> bool:
    try:
        state = await asyncio.to_thread(load_auth_state, AUTH_FILE)
        return await asyncio.to_thread(_session_store.validate, token, state["session_generation"])
    except (OSError, ValueError, SessionStorageError):
        return False


async def _current_session_is_valid(request: Request) -> bool:
    return await _session_token_is_valid(request.cookies.get(SESSION_COOKIE_NAME))


def _session_owner(token: str) -> str:
    """Return the opaque, stable SSH owner for a signed-in session token."""
    return SessionStore.token_digest(token)


def _request_session_owner(request: Request) -> str:
    """Return the authenticated request's SSH owner.

    The HTTP authentication middleware has already required this cookie before
    any protected route handler runs.
    """
    return _session_owner(request.cookies[SESSION_COOKIE_NAME])


async def _websocket_request_is_valid(ws: WebSocket) -> bool:
    """Validate the authenticated browser and Caddy-provided public origin."""
    trusted_origin = os.environ.get(PUBLIC_ORIGIN_ENV)
    origins = ws.headers.getlist("origin")
    if not trusted_origin or len(origins) != 1:
        return False
    try:
        origin_matches = hmac.compare_digest(origins[0], trusted_origin)
    except TypeError:
        return False
    if not origin_matches:
        return False
    return await _session_token_is_valid(ws.cookies.get(SESSION_COOKIE_NAME))


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str
    remembered: bool = False


@app.post("/api/auth/login")
async def login(credentials: LoginIn, request: Request):
    address = _effective_client_address(request)
    async with _login_lock:
        retry_after = _login_throttle.retry_after(address)
        if retry_after:
            return JSONResponse(
                {"ok": False, "error": "Too many failed attempts. Try again later.", "retry_after": retry_after},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        try:
            state = await asyncio.to_thread(load_auth_state, AUTH_FILE)
            password_valid = await asyncio.to_thread(verify_password, state, credentials.password)
        except (OSError, ValueError, SessionStorageError, Argon2Error):
            raise HTTPException(status_code=503, detail="Dashboard authentication is unavailable.") from None
        if not password_valid:
            retry_after = _login_throttle.failure(address)
            return JSONResponse(
                {"ok": False, "error": "Password was not accepted.", "retry_after": retry_after},
                status_code=401,
            )
        try:
            token, _expiry = await asyncio.to_thread(
                _session_store.create, state["session_generation"], credentials.remembered
            )
        except (OSError, ValueError, SessionStorageError):
            raise HTTPException(status_code=503, detail="Dashboard authentication is unavailable.") from None
        _login_throttle.success(address)
        response = JSONResponse({"ok": True, "remembered": credentials.remembered})
        _set_session_cookie(response, token, credentials.remembered)
        _set_csrf_cookie(response, secrets.token_urlsafe(32))
        return response


@app.get("/api/auth/session")
async def session_status(request: Request):
    return {"authenticated": await _current_session_is_valid(request)}


@app.post("/api/auth/logout")
async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    try:
        await asyncio.to_thread(_session_store.revoke, token)
    except (OSError, ValueError, SessionStorageError):
        raise HTTPException(status_code=503, detail="Dashboard sign-out is unavailable. Please try again.") from None
    if token:
        owner = _session_owner(token)
        _cancel_pending_release(owner)
        try:
            await asyncio.to_thread(ssh_mgr.release_owner, owner, reason="signed out")
        except Exception as error:  # noqa: BLE001 - release failure must not block sign-out
            msg = f"SIGN-OUT SSH RELEASE FAILED: {type(error).__name__}"
            debug_log._debug_write(msg)
            print(msg, flush=True)
    response = JSONResponse({"ok": True})
    _expire_session_cookie(response)
    _expire_csrf_cookie(response)
    return response


@app.get("/certificate-setup")
async def certificate_setup():
    return FileResponse(os.path.join(BASE_DIR, "static", "certificate-setup.html"))


@app.get("/certificate-setup/caddy-root-ca.crt")
async def download_caddy_root_certificate():
    try:
        certificate_mode = os.lstat(DASHBOARD_ROOT_CERT).st_mode
    except OSError:
        raise HTTPException(status_code=404, detail="The exported root certificate is not available yet.") from None

    if not stat.S_ISREG(certificate_mode):
        raise HTTPException(status_code=404, detail="The exported root certificate is not available yet.")

    return FileResponse(
        DASHBOARD_ROOT_CERT,
        media_type="application/x-x509-ca-cert",
        filename="caddy-root-ca.crt",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not await _websocket_request_is_valid(ws):
        await ws.close(code=WS_POLICY_VIOLATION_CODE)
        return
    owner = _session_owner(ws.cookies[SESSION_COOKIE_NAME])
    await ws_mgr.connect(ws, owner)
    ssh_mgr.owner_socket_changed(owner)
    session_token = ws.cookies.get(SESSION_COOKIE_NAME)
    # Reconnecting within the grace window keeps the owner's SSH sessions.
    _cancel_pending_release(owner)
    try:
        # Push current state so a fresh page load (or reconnect) is in sync.
        # The manager queues broadcasts for this socket until this init frame
        # has been delivered, preserving the snapshot's ordering.
        own_connected, own_running = ssh_mgr.owner_ssh_snapshot(owner)
        terminals = ssh_mgr.owner_terminal_snapshot(owner)
        updates = getattr(app.state, "update_checks", None)
        await ws_mgr.send_init(ws, {
            "type": "init", "devices": runtime_state._devices_cache, "version": APP_VERSION,
            "boot_id": _boot_id,
            "ssh_connected": own_connected,
            "ssh_running": own_running,
            "ssh_terminals": terminals,
            "ssh_locked": ssh_mgr.locked_device_ids(),
            "debug": debug_log._debug_enabled(),
            "debug_failed": debug_log._debug_failed_notice,
            "auto_update_check": updates.enabled if updates is not None else True,
            "update": {"latest": updates.latest} if updates is not None and updates.latest is not None else None,
            "storage_warning": runtime_state._storage_warning,
            "recovery_mode": runtime_state._recovery_mode,
            "recovery_reason": runtime_state._recovery_reason,
            "restore_recovery_failed": _restore_recovery_failed,
            "recovery_retry_available": runtime_state._recovery_backup_contents is not None,
            "recovered_notice": runtime_state._recovered_notice,
        })
        for terminal in terminals:
            if terminal["fullscreen"]:
                ssh_mgr.request_terminal_redraw(terminal["device_id"], terminal["run_id"], owner)
        loop = asyncio.get_running_loop()
        next_check = loop.time() + WS_REVALIDATE_SECONDS
        while True:
            # Inbound messages never postpone the deadline, and a message that
            # arrives once a check is due is handled only after it passes
            try:
                raw = await asyncio.wait_for(ws.receive_text(),
                                             timeout=max(0, next_check - loop.time()))
            except asyncio.TimeoutError:
                raw = None
            if loop.time() >= next_check:
                if not await _session_token_is_valid(session_token):
                    await ws.close(code=WS_POLICY_VIOLATION_CODE)
                    break
                next_check = loop.time() + WS_REVALIDATE_SECONDS
            if raw is None:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "select_device":
                source = msg.get("source")
                valid_source = "source" not in msg or (isinstance(source, str) and source in METRICS_SOURCES)
                if valid_source and _is_valid_selection(msg.get("id")):
                    ws_mgr.set_selected_device(ws, msg.get("id"), source)
                    if _metrics_scheduler is not None:
                        await _metrics_scheduler.send_cached(ws)
            elif msg.get("type") == "stay_connected":
                ssh_mgr.stay_connected(owner)
            elif msg.get("type") == "term_claim":
                result = ssh_mgr.claim_terminal(msg.get("device_id"), msg.get("run_id"), owner, ws_mgr.socket_id(ws))
                if result.get("ok"):
                    for target, socket_id in ws_mgr.owner_sockets(owner):
                        await ws_mgr.send_to(target, {"type": "term_control", "device_id": msg.get("device_id"),
                            "run_id": msg.get("run_id"), "yours": socket_id == ws_mgr.socket_id(ws), "rev": result["rev"]})
            elif msg.get("type") == "term_input":
                result = ssh_mgr.terminal_input(msg.get("device_id"), msg.get("run_id"), msg.get("rev"),
                    msg.get("data"), owner, ws_mgr.socket_id(ws))
                if result.get("full"):
                    await ws_mgr.send_to(ws, {"type": "term_input_full", "device_id": msg.get("device_id"), "run_id": msg.get("run_id")})
            elif msg.get("type") == "term_resize":
                ssh_mgr.terminal_resize(msg.get("device_id"), msg.get("run_id"), msg.get("rev"),
                    msg.get("cols"), msg.get("rows"), owner, ws_mgr.socket_id(ws))
            elif msg.get("type") == "term_ack":
                ssh_mgr.terminal_ack(msg.get("device_id"), msg.get("run_id"), msg.get("seq"), owner)
    except WebSocketDisconnect:
        pass
    finally:
        ws_mgr.drop(ws)
        ssh_mgr.owner_socket_changed(owner)
        if ws_mgr.owner_count(owner) == 0:
            # Don't release immediately: a page refresh reconnects moments
            # later and should keep its SSH sessions
            _cancel_pending_release(owner)
            _pending_releases[owner] = asyncio.create_task(_release_after_grace(owner))


# ---------------------------------------------------------------------------
# Device CRUD
# ---------------------------------------------------------------------------

def _validate_unicode_text(value):
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Invalid Unicode text") from None
    return value


class CommandItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name:    Annotated[str, Field(max_length=MAX_NAME_LEN)] = ""
    command: Annotated[str, Field(max_length=MAX_COMMAND_LEN)]
    sudo:    bool = False
    confirm: Annotated[str, Field(max_length=MAX_CONFIRM_LEN)] = ""

    _valid_text = field_validator("name", "command", "confirm", mode="before")(_validate_unicode_text)


class SnmpSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Annotated[bool, Field(strict=True)] = False
    port: Annotated[int, Field(strict=True, ge=1, le=65535)] = SNMP_DEFAULT_PORT


class SnmpLoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    username: Annotated[str, Field(min_length=1, max_length=64)]
    auth_protocol: Literal["SHA", "SHA-224", "SHA-256", "SHA-384", "SHA-512"]
    priv_protocol: Literal["AES-128"]
    auth_password: Annotated[SecretStr, Field(min_length=8, max_length=256, repr=False)]
    priv_password: Annotated[SecretStr, Field(min_length=8, max_length=256, repr=False)]


class DeviceIn(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id:           Optional[str] = None
    name:         Annotated[str, Field(max_length=MAX_NAME_LEN)]
    host:         Annotated[str, Field(max_length=MAX_HOST_LEN)]
    username:     Annotated[str, Field(max_length=MAX_USERNAME_LEN)]
    metrics_port: Annotated[int, Field(ge=MIN_METRICS_PORT, le=MAX_METRICS_PORT)] = 9100
    commands:     Optional[Annotated[list[CommandItem], Field(max_length=MAX_COMMANDS_PER_DEVICE)]] = None
    node_exporter: Annotated[bool, Field(strict=True)] = True
    snmp: SnmpSettingsIn = Field(default_factory=SnmpSettingsIn)
    snmp_login: SnmpLoginIn | None = Field(default=None, repr=False)

    _valid_text = field_validator("id", "name", "host", "username", mode="before")(_validate_unicode_text)


@app.get("/api/backup")
async def download_backup():
    try:
        async with asyncio.timeout(WRITE_DRAIN_TIMEOUT_SECONDS):
            await _drain_writes()
    except TimeoutError:
        backup._log("BACKUP WAIT TIMED OUT")
        return JSONResponse({"ok": False, "error": _WRITE_DRAIN_TIMEOUT_ERROR}, status_code=503)
    if _restore_recovery_failed:
        return JSONResponse({"ok": False, "error": _RESTORE_RECOVERY_FAILED_ERROR}, status_code=503)
    if _restoring:
        return JSONResponse({"ok": False, "error": "A restore is in progress."}, status_code=503)
    try:
        data = backup.download()
    except persistence.ConfigurationTooLargeError as error:
        backup._log(f"BACKUP REFUSED: saved configuration file is {error.size} bytes")
        return JSONResponse({"ok": False, "error": (
            "Your saved devices.json is too large to back up from the dashboard. "
            "Copy devices.json from the server directly, or remove devices or saved commands "
            "from it and restart the dashboard."
        )}, status_code=500)
    except Exception as error:  # noqa: BLE001 - never expose saved file contents in errors
        backup._log(f"BACKUP FAILED: {type(error).__name__}")
        return JSONResponse({"ok": False, "error": "Could not read the saved backup data."}, status_code=500)
    filename = f"snd-backup-{data['created'][:10]}.json"
    body, broken_text = backup.download_body(data)
    response = Response(body, media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    warning = backup.download_warning(data, len(body), broken_text)
    if warning:
        response.headers["X-Backup-Warning"] = warning
    return response


@app.post("/api/restore/check")
async def check_restore(request: Request):
    try:
        data = backup.validate(await request.body(), DeviceIn)
    except BackupError as error:
        return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
    return {"ok": True, "summary": backup.summary(data)}


@app.post("/api/restore/apply")
async def apply_restore(request: Request):
    global _restoring
    try:
        data = backup.validate(await request.body(), DeviceIn)
    except BackupError as error:
        return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
    error = None
    if _restore_recovery_failed:
        error = _RESTORE_RECOVERY_FAILED_ERROR
    elif _restarting:
        error = "The dashboard is already restarting."
    elif time.monotonic() - _lifespan_started_at < 15:
        error = "The dashboard just started. Try again in a few seconds."
    elif _restoring:
        error = "A restore is in progress."
    elif not _snmp_store.available:
        error = snmp_credentials.STORAGE_ERROR
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=409)
    _restoring = True
    # The restore runs as its own task so that a cancelled request cannot lift
    # the block on saves while the worker thread is still replacing files.
    return await asyncio.shield(asyncio.create_task(_run_restore(data)))


async def _run_restore(data: dict):
    """Replace the saved files on a worker thread, then lift the block on saves."""
    global _restoring, _restarting, _restore_recovery_failed
    result = None
    try:
        try:
            async with asyncio.timeout(WRITE_DRAIN_TIMEOUT_SECONDS):
                await _drain_writes()
        except TimeoutError:
            backup._log("RESTORE WAIT TIMED OUT")
            return JSONResponse({"ok": False, "error": _WRITE_DRAIN_TIMEOUT_ERROR}, status_code=503)
        async with _snmp_store.lock:
            if not _snmp_store.available:
                return JSONResponse({"ok": False, "error": snmp_credentials.STORAGE_ERROR}, status_code=409)
            result = await asyncio.to_thread(backup.apply, data, _snmp_store)
            applied = result == backup.APPLIED
            if applied:
                _restarting = True
    finally:
        # A failed rollback, or a marker removal not confirmed on disk, must
        # keep saves blocked until a restart runs startup recovery.
        _restore_recovery_failed = result == backup.BLOCKED or os.path.exists(backup.RESTORE_MARKER_FILE)
        _restoring = False
        if _restore_recovery_failed:
            await ws_mgr.broadcast({"type": "restore_recovery_failed"})
    if not applied:
        error = _RESTORE_RECOVERY_FAILED_ERROR if _restore_recovery_failed else "Restore failed. Check the server logs."
        return JSONResponse({"ok": False, "error": error}, status_code=500)
    handler = _shutdown_handler
    if handler is not None and "INVOCATION_ID" in os.environ:
        return JSONResponse({"ok": True, "restart": "automatic"}, background=BackgroundTask(handler))
    return {"ok": True, "restart": "manual"}


@app.get("/api/devices")
async def get_devices():
    return runtime_state._devices_cache


@app.post("/api/retry-recovery")
async def retry_recovery():
    """Retry a failed startup repair using only the retained validated payload."""
    async with _recovery_retry_lock:
        if not runtime_state._recovery_mode:
            return {"ok": True, "recovered": False}
        contents = runtime_state._recovery_backup_contents
        if contents is None:
            msg = "RECOVERY RETRY FAILED: retained payload unavailable."
            debug_log._debug_write(msg)
            print(msg, flush=True)
            return {"ok": False, "error": "No validated backup is available for automatic recovery."}
        try:
            persistence._restore_and_verify_primary(contents)
        except Exception as error:
            msg = f"RECOVERY RETRY FAILED: {type(error).__name__}"
            debug_log._debug_write(msg)
            print(msg, flush=True)
            return {"ok": False, "error": "Recovery could not finish. Your saved data remains protected."}
        runtime_state._recovery_mode = False
        runtime_state._storage_warning = False
        runtime_state._recovery_backup_contents = None
        await ws_mgr.broadcast({"type": "recovery_restored"})
        return {"ok": True, "recovered": True}


def _resolve_saved_commands(incoming: Optional[list], existing: Optional[dict]) -> list:
    """Decide the command list to store for a saved device.

    - incoming is None (field omitted): preserve the existing device's
      commands on an update, or start empty for a brand-new device.
    - incoming is [] : the caller explicitly cleared the library.
    - incoming has items: the caller replaced the library with those items.
    """
    if incoming is None:
        return existing.get("commands", []) if existing else []
    return incoming


_CONFIG_SIZE_ERROR = ("This change would make the saved configuration larger than the 1 MB limit. "
                      "Remove or shorten some saved commands and try again.")


def _config_too_large(devices: list) -> bool:
    """True when a save exceeds the restore ceiling or the normal size cap.

    Shrinking a configuration over MAX_CONFIG_BYTES is allowed within the
    restore ceiling, so it can be trimmed back down.
    """
    reason = persistence.restore_limit_reason(persistence.restart_normalized(devices))
    if reason is not None:
        msg = f"SAVE REJECTED: configuration exceeds the restore ceiling because {reason}."
        debug_log._debug_write(msg)
        print(msg, flush=True)
        return True
    new_size = socket_json_size(devices)
    if new_size <= MAX_CONFIG_BYTES:
        return False
    current_size = socket_json_size(runtime_state._devices_cache)
    if new_size < current_size:
        return False
    msg = (f"SAVE REJECTED: configuration would be {new_size} bytes, over the "
           f"{MAX_CONFIG_BYTES} byte limit (currently {current_size} bytes).")
    debug_log._debug_write(msg)
    print(msg, flush=True)
    return True


@app.post("/api/devices")
async def upsert_device(body: DeviceIn, request: Request):
    if runtime_state._recovery_mode:
        return {"ok": False, "error": _RECOVERY_READ_ONLY_ERROR}
    d = body.model_dump(exclude={"snmp_login"})
    device_id = body.id
    existing = _find_device(device_id) if device_id else None
    if device_id and existing is None:
        return {"ok": False, "error": _UNKNOWN_DEVICE_ERROR}
    old_snmp = existing.get("snmp", {}) if existing else {}
    snmp = old_snmp if existing and "snmp" not in body.model_fields_set else d["snmp"]
    enabled = snmp.get("enabled", False)
    was_enabled = old_snmp.get("enabled", False)
    port = snmp.get("port", SNMP_DEFAULT_PORT)
    login = body.snmp_login
    if enabled and login is None and (
        existing is None or not was_enabled or body.host != existing["host"]
        or port != old_snmp.get("port", SNMP_DEFAULT_PORT)
    ):
        return {"ok": False, "error": "Enter the SNMP login."}
    if not enabled and login is not None:
        return {"ok": False, "error": _SNMP_DISABLED_ERROR}

    disabling = was_enabled and not enabled
    keys = None
    credentials_cleared = True
    rollback_error = None
    store = _snmp_store
    async with store.lock if login is not None or disabling else nullcontext():
        if login is not None:
            if runtime_state._recovery_mode:
                return {"ok": False, "error": _RECOVERY_READ_ONLY_ERROR}
            if not store.available:
                return {"ok": False, "error": snmp_credentials.STORAGE_ERROR}
            try:
                keys = await snmp_poller.create_v3_keys(
                    body.host, port, login.username, login.auth_protocol, login.auth_password.get_secret_value(),
                    login.priv_protocol, login.priv_password.get_secret_value(),
                )
            except Exception as error:  # noqa: BLE001 - verification exceptions may contain credentials
                snmp_poller.log_login_check_failure(body.host, port, "failed", type(error).__name__)
                return {"ok": False, "error": _SNMP_KEY_ERROR}
            if isinstance(keys, str):
                return {"ok": False, "error": _SNMP_KEY_ERRORS.get(keys, _SNMP_KEY_ERROR)}
            if not store.available:
                return {"ok": False, "error": snmp_credentials.STORAGE_ERROR}

        if runtime_state._recovery_mode:
            return {"ok": False, "error": _RECOVERY_READ_ONLY_ERROR}
        # A concurrent save to another device is included in cache_before below.
        if device_id and _find_device(device_id) != existing:
            return {"ok": False, "error": _SNMP_SETTINGS_CHANGED_ERROR}

        cache_before = runtime_state._devices_cache
        devices = copy.deepcopy(cache_before)
        identity_edit = False
        if existing is not None:
            index = next(i for i, device in enumerate(devices) if device["id"] == device_id)
            identity_edit = body.host != existing["host"] or body.username != existing["username"]
            d["commands"] = _resolve_saved_commands(d["commands"], existing)
            for field in ("node_exporter", "snmp"):
                if field not in body.model_fields_set:
                    d[field] = existing.get(field, d[field])
            devices[index] = persistence._norm(d)
        else:
            if len(devices) >= MAX_DEVICES:
                return {"ok": False, "error": _DEVICE_LIMIT_ERROR}
            device_id = d["id"] = "dev_" + uuid.uuid4().hex[:12]
            d["commands"] = _resolve_saved_commands(d["commands"], None)
            devices.append(persistence._norm(d))
        if _config_too_large(devices):
            return {"ok": False, "error": _CONFIG_SIZE_ERROR}
        if identity_edit:
            claim = ssh_mgr.begin_identity_edit(device_id, _request_session_owner(request))
            if not claim["ok"]:
                if claim.get("same_owner"):
                    error = "Disconnect this device before changing its host or username."
                elif claim.get("saving"):
                    error = "This device's settings are being saved. Try again."
                else:
                    error = ("This device is in use by another session. Its host and "
                             "username can't be changed until that session disconnects.")
                return {"ok": False, "error": error}
        # This guard relies on the read, compare, and save running synchronously
        # on the event loop without yielding. If persistence moves to an executor,
        # a set guard alone will not serialize whole-inventory saves.
        try:
            saved = persistence._save(devices)
            if saved and keys is not None:
                credential_error = _save_snmp_login(store, device_id, keys, body.host, port)
                if credential_error is not None:
                    rollback_error = _rollback_snmp_device_save(cache_before, credential_error)
            elif login is not None and not saved and runtime_state._devices_cache is not cache_before:
                rollback_error = _rollback_snmp_device_save(cache_before, _SAVE_ERROR)
            elif saved and disabling:
                credentials_cleared = store.clear(device_id)
                if not credentials_cleared:
                    _log_snmp_save("SNMP CREDENTIALS DELETE FAILED: could not remove the saved login.")
        finally:
            if identity_edit:
                ssh_mgr.end_identity_edit(device_id)

    if rollback_error is not None:
        await _refresh_metrics_settings()
        await _broadcast_saved_devices()
        return {"ok": False, "error": rollback_error}
    if runtime_state._devices_cache is not cache_before:
        await _refresh_metrics_settings(device_id if keys is not None else None)
    if not saved:
        if runtime_state._devices_cache is not cache_before:
            # The primary file was replaced before the backup write failed, so
            # the live list changed even though the save reports failure.
            await _broadcast_saved_devices()
        return {"ok": False, "error": _SAVE_ERROR}
    response = await _broadcast_saved_devices()
    response["id"] = device_id
    if not credentials_cleared:
        response["warning"] = "The device was saved, but its SNMP credentials could not be removed."
    return response


def _log_snmp_save(message: str) -> None:
    debug_log._debug_write(message)
    print(message, flush=True)


def _save_snmp_login(store: snmp_credentials.CredentialStore, device_id: str,
                     keys: snmp_poller.SnmpV3Keys, host: str, port: int) -> str | None:
    if store.set(device_id, keys, host, port):
        return None
    if not store.available:
        return "The server could not restore the previous SNMP login. Check the server logs."
    return f"{snmp_credentials.WRITE_ERROR} Nothing was saved."


def _rollback_snmp_device_save(devices: list, error: str) -> str:
    if persistence._save(devices):
        _log_snmp_save("SNMP DEVICE SAVE ROLLED BACK: restored the previous device list.")
        return error
    _log_snmp_save("SNMP DEVICE RESTORE FAILED: could not restore the previous device list.")
    return _SNMP_DEVICE_RESTORE_ERROR


async def _broadcast_saved_devices() -> dict:
    devices = runtime_state._devices_cache
    await ws_mgr.broadcast({"type": "devices", "devices": devices})
    return {"ok": True, "devices": devices}


@app.delete("/api/devices/{device_id}")
async def delete_device(device_id: str):
    if runtime_state._recovery_mode:
        return {"ok": False, "error": _RECOVERY_READ_ONLY_ERROR}
    devices = [d for d in runtime_state._devices_cache if d["id"] != device_id]
    if len(devices) == len(runtime_state._devices_cache):
        return {"ok": False, "error": _UNKNOWN_DEVICE_ERROR}
    cache_before = runtime_state._devices_cache
    saved = persistence._save(devices)
    if saved or runtime_state._devices_cache is not cache_before:
        ws_mgr.unselect_device_everywhere(device_id)
        ssh_mgr.disconnect(device_id, reason="device deleted")
        await _refresh_metrics_settings()
    if not saved:
        if runtime_state._devices_cache is not cache_before:
            # The primary file was replaced before the backup write failed, so
            # the deleted device is already gone from the live list.
            await ws_mgr.broadcast({"type": "devices", "devices": runtime_state._devices_cache})
        return {"ok": False, "error": _SAVE_ERROR}
    credentials_cleared = True
    if not _snmp_store.available or _snmp_store.has_entry(device_id):
        async with _snmp_store.lock:
            credentials_cleared = _snmp_store.clear(device_id)
            await _refresh_metrics_settings()
            if not _snmp_store.available:
                msg = "SNMP CREDENTIALS DELETE FAILED: credential storage is unavailable."
                debug_log._debug_write(msg)
                print(msg, flush=True)
    response = await _broadcast_saved_devices()
    if not credentials_cleared:
        response["warning"] = _SNMP_DELETE_WARNING
    return response


class CommandsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commands: Annotated[list[CommandItem], Field(max_length=MAX_COMMANDS_PER_DEVICE)]


@app.put("/api/devices/{device_id}/commands")
async def update_commands(device_id: str, body: CommandsIn):
    if runtime_state._recovery_mode:
        return {"ok": False, "error": _RECOVERY_READ_ONLY_ERROR}
    devices = copy.deepcopy(runtime_state._devices_cache)
    for i, d in enumerate(devices):
        if d["id"] == device_id:
            d["commands"] = body.model_dump()["commands"]
            devices[i] = persistence._norm(d)
            break
    else:
        return {"ok": False, "error": _UNKNOWN_DEVICE_ERROR}
    if _config_too_large(devices):
        return {"ok": False, "error": _CONFIG_SIZE_ERROR}
    cache_before = runtime_state._devices_cache
    saved = persistence._save(devices)
    if runtime_state._devices_cache is not cache_before:
        await _refresh_metrics_settings()
    if not saved:
        if runtime_state._devices_cache is not cache_before:
            # The primary file was replaced before the backup write failed, so
            # the live list changed even though the save reports failure.
            await ws_mgr.broadcast({"type": "devices", "devices": runtime_state._devices_cache})
        return {"ok": False, "error": _SAVE_ERROR}
    return await _broadcast_saved_devices()


_SNMP_DEVICE_RESTORE_ERROR = "The device was saved without its SNMP login."
_SNMP_SETTINGS_CHANGED_ERROR = "The device settings changed while saving. Try again."
_SNMP_DISABLED_ERROR = "Enable SNMP for this device before saving credentials."
_SNMP_DELETE_WARNING = "The device was deleted, but its SNMP credentials could not be removed."
_SNMP_KEY_ERROR = "The server could not verify the SNMP credentials."
_SNMP_KEY_ERRORS = {
    "invalid host": "The saved SNMP host is invalid.",
    "dns timeout": "Looking up the SNMP host timed out.",
    "dns": "The SNMP host could not be resolved.",
    "blocked": "The saved SNMP host is not an allowed target.",
    "timeout": "The SNMP device did not respond in time.",
    "auth failed": "The SNMP device rejected the credentials.",
    "bad response": "The SNMP device returned an invalid response.",
    "engine id changed": "The SNMP engine ID changed during verification. Try again.",
    "no snmp data": "The SNMP device returned no data.",
    "failed": _SNMP_KEY_ERROR,
}


def _find_device(device_id: str) -> dict | None:
    return next((device for device in runtime_state._devices_cache if device["id"] == device_id), None)


def _snmp_status(device: dict) -> dict:
    if not _snmp_store.available:
        return {"ok": True, "status": "storage_problem"}
    keys = _snmp_store.matching_keys(device)
    if keys is None:
        return {"ok": True, "status": "not_saved"}
    return {
        "ok": True, "status": "saved",
        "username": keys.username,
        "auth_protocol": keys.auth_protocol,
        "priv_protocol": keys.priv_protocol,
    }


@app.get("/api/devices/{device_id}/snmp-credentials")
async def get_snmp_credentials(device_id: str):
    device = _find_device(device_id)
    if device is None:
        return {"ok": False, "error": _UNKNOWN_DEVICE_ERROR}
    return _snmp_status(device)


# ---------------------------------------------------------------------------
# SSH endpoints
# ---------------------------------------------------------------------------

class ConnectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    password:  str


@app.post("/api/ssh/connect")
async def ssh_connect(body: ConnectIn, request: Request):
    owner = _request_session_owner(request)
    devices = runtime_state._devices_cache
    device  = next((d for d in devices if d["id"] == body.device_id), None)
    if not device:
        return {"ok": False, "error": "Device not found."}
    if not body.password:
        return {"ok": False, "error": "Password is required."}

    def device_lookup(device_id: str):
        found = next((x for x in runtime_state._devices_cache if x["id"] == device_id), None)
        return copy.deepcopy(found) if found is not None else None

    loop   = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None, ssh_mgr.connect, body.device_id, body.password, device_lookup, owner)
    return result


class DeviceIdIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str


class CancelIn(DeviceIdIn):
    run_id: str


@app.post("/api/ssh/disconnect")
async def ssh_disconnect(body: DeviceIdIn, request: Request):
    return ssh_mgr.disconnect(body.device_id, _request_session_owner(request), reason="user disconnected")


@app.post("/api/ssh/disconnect_all")
async def ssh_disconnect_all(request: Request):
    ssh_mgr.release_owner(_request_session_owner(request), reason="user disconnected")
    return {"ok": True}


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    command:   Annotated[str, Field(max_length=MAX_COMMAND_LEN)]
    use_sudo:  bool = False
    label:     Optional[Annotated[str, Field(max_length=MAX_NAME_LEN)]] = None
    cmd_id:    Optional[str] = None
    cols:      Optional[int] = None
    rows:      Optional[int] = None


@app.post("/api/ssh/run")
async def ssh_run(body: RunIn, request: Request):
    return ssh_mgr.run_command(
        body.device_id, body.command, body.use_sudo, body.label,
        _request_session_owner(request), cmd_id=body.cmd_id, cols=body.cols, rows=body.rows,
    )


@app.post("/api/ssh/cancel")
async def ssh_cancel(body: CancelIn, request: Request):
    return ssh_mgr.cancel(body.device_id, body.run_id, _request_session_owner(request))


class TrustIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    code:      str


@app.post("/api/ssh/trust_key")
async def ssh_trust_key(body: TrustIn, request: Request):
    return ssh_mgr.trust_host_key(body.device_id, body.code, _request_session_owner(request))


@app.post("/api/ssh/reject_key")
async def ssh_reject_key(body: TrustIn, request: Request):
    return ssh_mgr.reject_host_key(body.device_id, body.code, _request_session_owner(request))


@app.get("/api/ssh/host_key/{host}")
async def ssh_host_key(host: str):
    return ssh_mgr.get_host_key(host)


@app.delete("/api/ssh/host_key/{host}")
async def ssh_forget_key(host: str):
    return ssh_mgr.forget_host_key(host)


# ---------------------------------------------------------------------------
# Debug log
# ---------------------------------------------------------------------------

class DebugIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


@app.post("/api/debug")
async def toggle_debug(body: DebugIn):
    if body.enabled and not debug_log._debug_enabled():
        return debug_log.enable(LOG_DIR)
    if not body.enabled and debug_log._debug_enabled():
        debug_log.disable()
    return {"ok": True, "enabled": False}


class AutoUpdateCheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


@app.post("/api/settings/auto-update-check")
async def set_auto_update_check(body: AutoUpdateCheckIn):
    return await app.state.update_checks.save_enabled(SETTINGS_FILE, body.enabled)


@app.get("/api/readme")
def get_readme():
    limit = 256 * 1024
    error = "Couldn't read the README file."
    status = 500
    try:
        with open(os.path.join(BASE_DIR, "README.txt"), "rb") as readme:
            data = readme.read(limit + 1)
        if len(data) <= limit:
            return {"ok": True, "text": data.decode("utf-8")}
        reason = "file exceeds the 256 KB size limit"
    except FileNotFoundError:
        status = 404
        error = "The README file isn't installed."
        reason = "FileNotFoundError"
    except (OSError, UnicodeDecodeError) as exc:
        reason = type(exc).__name__

    message = f"README READ FAILED: {reason}"
    print(message, flush=True)
    debug_log._debug_write(message)
    return JSONResponse({"ok": False, "error": error}, status_code=status)


@app.get("/api/check-update")
async def check_update():
    try:
        updates = getattr(app.state, "update_checks", None)
        if updates is None:
            updates = UpdateCheckCoordinator(True, ws_mgr.broadcast, _fetch_latest_version)
        latest = await updates.check()
        return {
            "ok": True,
            "current": APP_VERSION,
            "latest": latest,
            "update_available": _version_tuple(latest) > _version_tuple(APP_VERSION),
        }
    except Exception as e:
        reason = _update_error_reason(e)
        try:
            # Type names only: the reason can quote raw error text.
            cause = getattr(e, "reason", None)
            cause_name = f" ({type(cause).__name__})" if isinstance(cause, BaseException) else ""
            debug_log._debug_write(f"check_update failed: {type(e).__name__}{cause_name}")
        except Exception:
            pass
        return {"ok": False, "reason": reason}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _parse_port(argv: list) -> int:
    """Pull --port N / --port=N out of the CLI args.  Defaults to 3000 when
    absent.  Invalid values exit loudly instead of silently falling back."""
    port = 3000
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--port":
            if i + 1 >= len(argv):
                sys.exit("ERROR: --port requires a value.")
            raw = argv[i + 1]
            i += 2
        elif arg.startswith("--port="):
            raw = arg[len("--port="):]
            i += 1
        else:
            i += 1
            continue
        try:
            port = int(raw)
        except ValueError:
            sys.exit(f"ERROR: --port requires a numeric port, got '{raw}'.")
        if not (1 <= port <= 65535):
            sys.exit(f"ERROR: --port must be between 1 and 65535, got {port}.")
    return port


