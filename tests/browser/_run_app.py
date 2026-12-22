"""Launch the dashboard over HTTPS for the browser-test harness.

Run as its own process so the app imports with the test's temporary
``SND_DATA_DIR``/``SND_LOG_DIR`` in place. The app's own ``__main__`` block
serves plain HTTP with no certificate arguments, so this launcher calls uvicorn
directly with a throwaway certificate instead.

Everything needed is passed through the environment by the harness fixture:

- ``SND_DATA_DIR`` / ``SND_LOG_DIR``: temporary private storage for this run.
- ``SND_PUBLIC_ORIGIN``: the exact ``https://host:port`` the browser will send,
  so the WebSocket origin check accepts the test page.
- ``SND_TEST_HOST`` / ``SND_TEST_PORT``: where uvicorn listens.
- ``SND_TEST_CERT`` / ``SND_TEST_KEY``: the self-signed certificate and key.
- ``SND_TEST_GITHUB_RELEASE``: a fake release version, ``timeout`` to simulate
  failure, or empty to return the running version.
"""

from __future__ import annotations

import os

import uvicorn

from simple_network_dashboard import update_check


def main() -> None:
    host = os.environ["SND_TEST_HOST"]
    port = int(os.environ["SND_TEST_PORT"])
    release = os.environ.get("SND_TEST_GITHUB_RELEASE", "")

    def fake_latest_version(app_version: str) -> str:
        if release == "timeout":
            raise TimeoutError
        return release or app_version

    update_check._fetch_latest_version = fake_latest_version
    automatic_restart = os.environ.get("SND_TEST_AUTOMATIC_RESTART") == "1"
    server = uvicorn.Server(uvicorn.Config(
        "simple_network_dashboard.main:app",
        host=host,
        port=port,
        ssl_certfile=os.environ["SND_TEST_CERT"],
        ssl_keyfile=os.environ["SND_TEST_KEY"],
        log_level="warning",
        # Bound shutdown in the restart test while Chromium holds HTTPS connections.
        timeout_graceful_shutdown=5 if automatic_restart else None,
        reload=False,
    ))
    if automatic_restart:
        from simple_network_dashboard.main import set_shutdown_handler

        os.environ["INVOCATION_ID"] = "browser-test"
        set_shutdown_handler(lambda: setattr(server, "should_exit", True))
    server.run()


if __name__ == "__main__":
    main()
