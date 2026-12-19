"""Exercise the restart UI with real sign-in and simulated restart traffic."""

import json

import pytest
from playwright.sync_api import expect

from tests.browser.conftest import DASHBOARD_PASSWORD

_RESTART_API = "**/api/restart"
_RESTARTING = "Restarting the dashboard…"
_CLOSING = (
    "The dashboard stops and starts again. This page reconnects "
    "on its own within a few seconds, and you stay signed in."
)
_DEVICE = {
    "id": "connected",
    "name": "Connected Device",
    "host": "192.0.2.1",
    "username": "tester",
    "commands": [],
}


def _send_init(socket, boot_id="old-boot", **fields):
    socket.send(json.dumps({
        "type": "init",
        "version": "test",
        "boot_id": boot_id,
        **fields,
    }))


@pytest.fixture
def restart_page(_chromium_available, page, app_server):
    sockets = []

    def open_socket(socket):
        sockets.append(socket)
        _send_init(socket)

    page.route_web_socket("**/ws", open_socket)
    page.goto(f"{app_server}/login")
    page.fill("#password", DASHBOARD_PASSWORD)
    page.click("#submit")
    page.wait_for_url(f"{app_server}/")
    expect(page.locator("#aboutVersion")).to_have_text("Version test")
    return page, sockets


def _open_confirmation(page):
    page.locator("#menu-file").click()
    restart = page.get_by_role("menuitem", name="Restart Dashboard…")
    expect(restart).to_be_visible()
    restart.click()
    expect(page.locator("#confirmTitle")).to_have_text("Restart Dashboard")
    expect(page.locator("#confirmYes")).to_have_text("Restart")
    expect(page.locator("#confirmNo")).to_have_text("Cancel")


def _confirm_restart(page):
    _open_confirmation(page)
    with page.expect_request(_RESTART_API) as sent:
        page.locator("#confirmYes").click()
    assert sent.value.method == "POST"
    assert sent.value.headers.get("x-csrf-token")


def _allow_restart(page):
    page.route(_RESTART_API, lambda route: route.fulfill(json={"ok": True}))


def _expect_reload(page, socket):
    original_url = page.url
    with page.expect_event("load"):
        _send_init(socket, boot_id="new-boot")
    expect(page).to_have_url(original_url)
    expect(page.locator("#restartOverlay")).to_be_hidden()
    expect(page.locator("#menu-file")).to_be_visible()


def test_file_menu_order(restart_page):
    page, _ = restart_page
    page.locator("#menu-file").click()
    menu = page.get_by_role("menu", name="File", exact=True)
    expect(menu.locator(":scope > *")).to_have_text(["Backup & Restore…", "", "Restart Dashboard…", "", "Log Off…"])
    expect(menu.locator(":scope > :nth-child(2)")).to_have_attribute("role", "separator")


def test_restart_cancel_does_nothing(restart_page):
    page, _ = restart_page
    requests = []

    def record_and_abort(route):
        requests.append(route.request)
        route.abort()

    page.route(_RESTART_API, record_and_abort)
    _open_confirmation(page)
    page.locator("#confirmNo").click()
    expect(page.locator("#confirm")).to_be_hidden()
    expect(page.locator("#menu-file")).to_be_focused()
    expect(page.locator("#restartOverlay")).to_be_hidden()
    assert requests == []


def test_restart_confirmation_no_devices(restart_page):
    page, _ = restart_page
    _open_confirmation(page)
    expect(page.locator("#confirmMsg")).to_have_text(_CLOSING)
    assert "danger" not in page.locator("#confirmYes").get_attribute("class").split()


def test_restart_confirmation_lists_devices(restart_page):
    page, sockets = restart_page
    _send_init(
        sockets[-1],
        version="with-sessions",
        devices=[
            _DEVICE,
            {**_DEVICE, "id": "running", "name": "Running Device"},
            {**_DEVICE, "id": "other", "name": "Other Device"},
        ],
        ssh_connected=["connected", "running"],
        ssh_running=["running"],
        ssh_locked=["connected", "running", "other"],
    )
    expect(page.locator("#aboutVersion")).to_have_text("Version with-sessions")
    _open_confirmation(page)
    assert page.locator("#confirmMsg").text_content().splitlines() == [
        "Connected Device: connected",
        "Running Device: command running",
        "Other Device: connected (another browser)",
        "Restarting disconnects these devices and stops any running command.",
        _CLOSING,
    ]
    assert "danger" in page.locator("#confirmYes").get_attribute("class").split()


def test_restart_shows_overlay_and_reloads_on_new_boot_id(restart_page):
    page, sockets = restart_page
    _allow_restart(page)
    _confirm_restart(page)
    expect(page.locator("#restartOverlay")).to_have_text(_RESTARTING)
    expect(page.locator("#restartOverlay")).to_be_visible()

    sockets[-1].close(code=1001)
    expect(page.locator("#wsChip")).to_have_class("ws-dot err")
    expect(page.locator("#wsChip")).to_have_class("ws-dot ok")
    assert len(sockets) == 2
    _send_init(sockets[-1], version="same-boot")
    expect(page.locator("#aboutVersion")).to_have_text("Version same-boot")
    expect(page.locator("#restartOverlay")).to_be_visible()
    _expect_reload(page, sockets[-1])


def test_restart_lost_response_still_waits(restart_page):
    page, sockets = restart_page
    page.route(_RESTART_API, lambda route: route.abort("connectionreset"))
    _confirm_restart(page)
    expect(page.locator("#restartOverlay")).to_be_visible()
    expect(page.locator("#restartOverlay")).to_have_text(_RESTARTING)
    _expect_reload(page, sockets[-1])


def test_restart_refused_shows_error(restart_page):
    page, _ = restart_page
    message = "The dashboard just started. Try again in a few seconds."
    page.route(_RESTART_API, lambda route: route.fulfill(
        status=409, json={"ok": False, "error": message},
    ))
    _confirm_restart(page)
    expect(page.locator("#errorBanners").get_by_text(message)).to_be_visible()
    expect(page.locator("#restartOverlay")).to_be_hidden()


def test_restart_not_back_after_60_seconds(restart_page):
    page, sockets = restart_page
    page.clock.install()
    _allow_restart(page)
    _confirm_restart(page)
    overlay = page.locator("#restartOverlay")
    expect(overlay).to_be_visible()
    expect(overlay).to_have_text(_RESTARTING)
    page.clock.fast_forward(60_000)
    expect(overlay).to_have_text(
        "The dashboard did not come back. If it runs without the "
        "system service (a local test run), start it again by hand."
    )
    _expect_reload(page, sockets[-1])


def test_restart_overlay_blocks_page(restart_page):
    page, sockets = restart_page
    _send_init(sockets[-1], devices=[_DEVICE])
    menu = page.locator("#menu-file")
    device = page.locator('[data-card="connected"]')
    expect(device).to_be_visible()
    points = [menu.bounding_box(), device.bounding_box()]
    _allow_restart(page)
    _confirm_restart(page)
    overlay = page.locator("#restartOverlay")
    expect(overlay).to_be_visible()

    for point in points:
        page.mouse.click(point["x"] + point["width"] / 2, point["y"] + point["height"] / 2)
    page.keyboard.press("Alt+f")
    expect(page.locator("#menu-dropdown-file")).to_be_hidden()
    assert page.evaluate("currentDeviceId") is None
    for key in ("Tab", "Shift+Tab"):
        page.keyboard.press(key)
        assert page.evaluate("""() => document.activeElement === document.body ||
            document.getElementById('restartOverlay').contains(document.activeElement)""")
    page.keyboard.press("Escape")
    expect(overlay).to_be_visible()

    sockets[-1].close(code=1008)
    expect(overlay).to_be_hidden()
    expect(page.locator("#sessionExpiredSignIn")).to_be_visible()


def test_restart_light_theme(restart_page):
    page, _ = restart_page
    page.locator("#menu-settings").click()
    page.get_by_role("menuitemradio", name="Light").click()
    expect(page.locator("body")).to_have_class("light")
    _allow_restart(page)
    _confirm_restart(page)
    overlay = page.locator("#restartOverlay")
    expect(overlay).to_be_visible()
    expect(overlay).to_have_text(_RESTARTING)
    assert overlay.evaluate("""element => {
        const style = getComputedStyle(element);
        return style.color !== style.backgroundColor;
    }""")
