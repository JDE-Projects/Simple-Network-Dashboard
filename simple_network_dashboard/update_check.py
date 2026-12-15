import asyncio
import errno
import json
import socket
import ssl
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from threading import Thread

from simple_network_dashboard import APP_VERSION, debug_log, persistence
from simple_network_dashboard.config import APP_NAME

GITHUB_RELEASES_URL = (
    "https://api.github.com/repos/JDE-Projects/Simple-Network-Dashboard/releases/latest"
)


def _update_error_reason(exc: BaseException) -> str:
    """Turn a check_update exception into a short, plain-language reason to
    show in the UI. Pure and network-free: takes the already-raised exception,
    never touches the network itself.

    Each branch is specific to a failure that can actually cause it, and
    names a next step where there is a sensible one. Subclasses are checked
    before their parents: SSLCertVerificationError and SSLEOFError/
    SSLZeroReturnError before the generic ssl.SSLError, and the specific
    ConnectionError subclasses and socket.gaierror before the generic OSError
    branch (socket.timeout is an alias of TimeoutError, and both are OSError
    subclasses)."""
    # HTTPError is a URLError subclass but carries its own .code, so classify
    # it before unwrapping anything.
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 403:
            return (
                "GitHub is rate-limiting update checks from this network. "
                "Try again later."
            )
        if exc.code == 404:
            return "No published release was found."
        if 500 <= exc.code < 600:
            return f"GitHub is having trouble on its end (HTTP {exc.code})."
        return f"GitHub returned an error (HTTP {exc.code})."

    if isinstance(exc, json.JSONDecodeError):
        return (
            "GitHub returned something unexpected. This often means a proxy "
            "or a guest wifi sign-in page answered instead."
        )

    # A plain URLError wraps the underlying cause (ssl.SSLError, socket.timeout,
    # a DNS/socket OSError, ...) in its .reason; unwrap it to classify the
    # actual cause, but remember it came from a URLError for the fallback below.
    is_url_error = isinstance(exc, urllib.error.URLError)
    cause = exc.reason if is_url_error and exc.reason is not None else exc

    if isinstance(cause, ssl.SSLCertVerificationError):
        return (
            "GitHub's certificate could not be verified. This usually means "
            "antivirus or a network filter is inspecting HTTPS traffic."
        )
    if isinstance(cause, (ssl.SSLEOFError, ssl.SSLZeroReturnError)):
        return "The secure connection was cut off during the handshake with GitHub."
    if isinstance(cause, ssl.SSLError):
        return "The secure connection to GitHub failed."
    if isinstance(cause, socket.gaierror):
        return (
            "The address for api.github.com could not be looked up. Check "
            "DNS or the internet connection."
        )
    if isinstance(cause, (socket.timeout, TimeoutError)):
        return "GitHub didn't respond in time."
    if isinstance(cause, (ConnectionRefusedError, ConnectionResetError)):
        return (
            "The connection was refused or reset. A firewall or proxy may "
            "be blocking it."
        )
    if isinstance(cause, OSError) and getattr(cause, "errno", None) == errno.ENETUNREACH:
        return "No network connection."
    if is_url_error:
        return "Couldn't reach GitHub. Check the internet connection."

    return "The update check failed unexpectedly. Try again later."


def _version_tuple(v: str) -> tuple:
    """Turn '1.2.3' into (1, 2, 3).  Non-numeric parts default to 0."""
    parts = []
    for p in v.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _fetch_latest_version(app_version: str = APP_VERSION) -> str:
    """Blocking call — must be run in an executor.  Returns the latest release version (no leading 'v').

    The package version is used by default. Callers can pass a version for a
    targeted check without importing the application module."""
    req = urllib.request.Request(
        GITHUB_RELEASES_URL,
        headers={
            "User-Agent": f"{APP_NAME}/{app_version}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data.get("tag_name") or "").lstrip("vV")


_DAILY_INTERVAL = 24 * 60 * 60
_FETCH_DEADLINE = 20


def _log_failure(action: str, exc: Exception) -> None:
    message = f"{action}: {type(exc).__name__}"
    print(message, flush=True)
    debug_log._debug_write(message)


def load_auto_update_check(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as file:
            settings = json.load(file)
        if not isinstance(settings, dict) or type(settings.get("auto_update_check")) is not bool:
            raise ValueError("Invalid auto-update setting")
        return settings["auto_update_check"]
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RecursionError) as exc:
        _log_failure("SETTINGS LOAD FAILED", exc)
        return True


class UpdateCheckCoordinator:
    def __init__(self, enabled: bool, broadcast: Callable[[dict], Awaitable[None]], fetch: Callable[[str], str]):
        self.enabled = enabled
        self.latest: str | None = None
        self._broadcast = broadcast
        self._fetch = fetch
        self._wake = asyncio.Event()
        self._save_lock = asyncio.Lock()
        self._generation = 0
        self._check_task: asyncio.Task[str] | None = None
        self._worker: Future[str] | None = None
        self._has_manual_caller = False

    async def save_enabled(self, path: str, enabled: bool) -> dict:
        async with self._save_lock:
            if enabled == self.enabled:
                return {"ok": True, "enabled": enabled}

            replaced = False

            def on_replaced():
                nonlocal replaced
                replaced = True

            error = None
            try:
                contents = json.dumps({"auto_update_check": enabled})
                persistence._write_private_payload(path, contents, on_replaced=on_replaced)
            except Exception as exc:
                _log_failure("SETTINGS SAVE FAILED", exc)
                if not replaced:
                    return {"ok": False, "enabled": self.enabled, "error": "Couldn't save the setting."}
                error = "The setting was saved, but may not survive a power cut."

            self.enabled = enabled
            self._generation += 1
            self._wake.set()
            await self._broadcast({"type": "auto_update_check", "enabled": enabled})
            if error:
                return {"ok": False, "enabled": enabled, "error": error}
            return {"ok": True, "enabled": enabled}

    async def _fetch_with_deadline(self) -> str:
        # A timed-out DNS lookup or read may still be running. Keep the worker
        # until it exits so retries never start a second simultaneous request.
        if self._worker is not None and not self._worker.done():
            raise TimeoutError

        worker: Future[str] = Future()
        worker.set_running_or_notify_cancel()
        fetch_version = self._fetch

        def fetch():
            try:
                worker.set_result(fetch_version(APP_VERSION))
            except BaseException as exc:
                worker.set_exception(exc)

        # The default executor joins its threads at shutdown. This worker can
        # finish on its own and has no access to app state on completion.
        Thread(target=fetch, name="github-update-check", daemon=True).start()
        self._worker = worker
        return await asyncio.wait_for(asyncio.wrap_future(worker), timeout=_FETCH_DEADLINE)

    async def _check(self, generation: int) -> str:
        latest = await self._fetch_with_deadline()
        if (
            (self._has_manual_caller or (self.enabled and generation == self._generation))
            and self.latest is None
            and _version_tuple(latest) > _version_tuple(APP_VERSION)
        ):
            self.latest = latest
            self._wake.set()
            await self._broadcast({"type": "update_available", "latest": latest})
        return latest

    async def check(self, *, automatic=False) -> str:
        if self._check_task is None or self._check_task.done():
            self._has_manual_caller = False
            self._check_task = asyncio.create_task(self._check(self._generation))
        if not automatic:
            self._has_manual_caller = True
        return await asyncio.shield(self._check_task)

    async def run_daily(self) -> None:
        while self.latest is None:
            self._wake.clear()
            if self.enabled:
                generation = self._generation
                try:
                    await self.check(automatic=True)
                except Exception as exc:
                    if self.enabled and generation == self._generation:
                        _log_failure("AUTOMATIC UPDATE CHECK FAILED", exc)
                if self.latest is not None:
                    break
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=_DAILY_INTERVAL)
                except TimeoutError:
                    pass
            else:
                await self._wake.wait()

    async def close(self) -> None:
        if self._check_task is not None:
            self._check_task.cancel()
            await asyncio.gather(self._check_task, return_exceptions=True)
