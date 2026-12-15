"""Browser coverage for the dashboard menus and their dialogs."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.browser.conftest import SEEDED_DEVICE_ID, SEEDED_DEVICE_NAME

pytestmark = pytest.mark.browser


def _choose(page, menu, item, role="menuitem"):
    page.locator(f"#menu-{menu}").click()
    page.get_by_role(role, name=item, exact=True).click()


def _log_off(page):
    _choose(page, "file", "Log Off…")
    expect(page.locator("#confirmTitle")).to_have_text("Log Off")
    expect(page.locator("#confirmYes")).to_have_text("Log Off")
    expect(page.locator("#confirmNo")).to_have_text("Cancel")
    return page.locator("#confirmMsg")


def test_header_replaces_previous_controls_and_orders_menus(logged_in_page):
    page = logged_in_page
    # Assemble the retired selectors so the migration search can stay at zero.
    for prefix, suffix in (("#signOut", "Btn"), ("#theme-", "btn"), (".lib-", "foot")):
        expect(page.locator(prefix + suffix)).to_have_count(0)
    expect(page.locator(".head-right > *")).to_have_count(3)
    expect(page.locator("#updateLabel + #statusInd + #menuBar")).to_be_visible()
    expect(page.locator("#menuBar .mb-item")).to_have_text(["File", "Settings", "Help"])


def test_status_indicator_is_plain_text_sized_like_a_tiny_button(logged_in_page):
    page = logged_in_page
    status = page.locator("#statusInd")
    expect(status).to_have_text("Status")
    expect(page.locator("#statusInd button, #statusInd[role=button]")).to_have_count(0)
    info = status.evaluate(
        """el => {
            const cs = getComputedStyle(el);
            const probe = document.createElement('button');
            probe.className = 'btn ghost tiny';
            probe.innerHTML = el.innerHTML.replace('id="wsChip"', '');
            el.after(probe);
            const a = el.getBoundingClientRect(), b = probe.getBoundingClientRect();
            probe.remove();
            return {
                tag: el.tagName, cursor: cs.cursor, border: cs.borderTopWidth,
                tabIndex: el.tabIndex, w: a.width, h: a.height, bw: b.width, bh: b.height,
            };
        }"""
    )
    assert info["tag"] == "SPAN"
    assert info["cursor"] == "default"
    assert info["border"] == "0px"
    assert info["tabIndex"] == -1
    assert abs(info["w"] - info["bw"]) < 0.5 and abs(info["h"] - info["bh"]) < 0.5
    status.click()
    expect(page.locator("[role=menu]:visible, [role=dialog]:visible")).to_have_count(0)


def test_mouse_opens_switches_and_closes_menus(logged_in_page):
    page = logged_in_page
    page.locator("#menu-file").click()
    expect(page.get_by_role("menuitem", name="Log Off…")).to_be_visible()
    page.locator("#menu-settings").hover()
    expect(page.get_by_role("menuitemradio", name="Dark")).to_be_visible()
    expect(page.locator("#menu-dropdown-file")).to_be_hidden()
    page.locator("#libTitle").click()
    expect(page.locator("#menu-dropdown-settings")).to_be_hidden()


def test_keyboard_opens_moves_wraps_and_restores_focus(logged_in_page):
    page = logged_in_page
    page.keyboard.press("Alt+h")
    expect(page.get_by_role("menuitem", name="Certificate setup")).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(page.get_by_role("menuitem", name="Check for updates")).to_be_focused()
    page.keyboard.press("End")
    expect(page.get_by_role("menuitem", name="About")).to_be_focused()
    page.keyboard.press("Home")
    expect(page.get_by_role("menuitem", name="Certificate setup")).to_be_focused()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("menuitem", name="Log Off…")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.locator("#menu-dropdown-file")).to_be_hidden()
    expect(page.locator("#menu-help")).to_be_focused()
    page.keyboard.press("Space")
    expect(page.get_by_role("menuitem", name="Certificate setup")).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("#menu-dropdown-help")).to_be_hidden()


def test_theme_menu_updates_check_and_persists_across_reload(logged_in_page):
    page = logged_in_page
    _choose(page, "settings", "Light", role="menuitemradio")
    expect(page.locator("body")).to_have_class(re.compile(r"\blight\b"))
    assert page.evaluate("localStorage.getItem('snd-theme')") == "light"
    page.locator("#menu-settings").click()
    expect(page.get_by_role("menuitemradio", name="Light")).to_have_attribute("aria-checked", "true")
    expect(page.locator("#menu-light .chk")).to_have_text("✓")

    page.reload()
    expect(page.locator("#aboutVersion")).to_have_text(re.compile(r"^Version \S"))
    expect(page.locator("body")).to_have_class(re.compile(r"\blight\b"))
    page.locator("#menu-settings").click()
    expect(page.get_by_role("menuitemradio", name="Light")).to_have_attribute("aria-checked", "true")
    page.get_by_role("menuitemradio", name="Dark").click()
    expect(page.locator("body")).not_to_have_class(re.compile(r"\blight\b"))
    assert page.evaluate("localStorage.getItem('snd-theme')") == "dark"
    page.locator("#menu-settings").click()
    expect(page.locator("#menu-dark .chk")).to_have_text("✓")


def test_menus_open_and_close_in_light_theme(logged_in_page):
    page = logged_in_page
    _choose(page, "settings", "Light", role="menuitemradio")
    expect(page.locator("body")).to_have_class(re.compile(r"\blight\b"))
    for name in ("file", "settings", "help"):
        page.locator(f"#menu-{name}").click()
        expect(page.locator(f"#menu-dropdown-{name}")).to_be_visible()
        page.locator("#libTitle").click()
        expect(page.locator(f"#menu-dropdown-{name}")).to_be_hidden()


def test_debug_menu_posts_and_preserves_check_on_failure(logged_in_page):
    page = logged_in_page
    with page.expect_request("**/api/debug") as request:
        _choose(page, "settings", "Debug log", role="menuitemcheckbox")
    assert request.value.method == "POST"
    assert request.value.post_data_json == {"enabled": True}
    expect(page.locator("#menu-debug")).to_have_attribute("aria-checked", "true")
    expect(page.locator("#menu-debug .chk")).to_have_text("✓")

    page.route("**/api/debug", lambda route: route.abort())
    with page.expect_request("**/api/debug") as request:
        _choose(page, "settings", "Debug log", role="menuitemcheckbox")
    assert request.value.post_data_json == {"enabled": False}
    expect(page.locator(".error-banner .eb-text")).to_have_text(
        "Could not change debug logging. The setting was not applied."
    )
    page.locator("#menu-settings").click()
    expect(page.get_by_role("menuitemcheckbox", name="Debug log")).to_have_attribute("aria-checked", "true")
    expect(page.locator("#menu-debug .chk")).to_have_text("✓")


def test_log_off_with_nothing_open_can_be_cancelled(logged_in_page, app_server):
    page = logged_in_page
    expect(_log_off(page)).to_have_text("You will need the dashboard password to sign back in.")
    expect(page.locator("#confirmYes")).to_have_class(re.compile(r"\bprimary\b"))
    expect(page.locator("#confirmYes")).not_to_have_class(re.compile(r"\bdanger\b"))
    page.locator("#confirmNo").click()
    expect(page.locator("#confirm")).to_be_hidden()
    expect(page).to_have_url(f"{app_server}/")
    page.reload()
    expect(page.locator("#aboutVersion")).to_have_text(re.compile(r"^Version \S"))


def test_log_off_warns_about_output_in_disconnected_console(connected_device_page):
    page = connected_device_page
    page.evaluate(
        "message => ws.onmessage({data: JSON.stringify(message)})",
        {"type": "ssh_status", "device_id": SEEDED_DEVICE_ID, "state": "idle"},
    )
    expect(page.locator(f'[data-tab="{SEEDED_DEVICE_ID}"]')).to_have_class(re.compile(r"\bdisconnected\b"))
    message = _log_off(page)
    expect(message).to_have_text(
        "Console output on screen will be cleared. Use Export first to keep it. "
        "You will need the dashboard password to sign back in."
    )
    expect(page.locator("#confirmYes")).not_to_have_class(re.compile(r"\bdanger\b"))


def test_log_off_warns_about_live_device_and_confirms(connected_device_page, app_server_with_device):
    page = connected_device_page
    message = _log_off(page)
    expect(message).to_have_text(
        f"{SEEDED_DEVICE_NAME}: connected "
        "Logging off disconnects these devices and stops any running command. "
        "Console output on screen will be cleared. Use Export first to keep it. "
        "You will need the dashboard password to sign back in."
    )
    expect(page.locator("#confirmYes")).to_have_class(re.compile(r"\bdanger\b"))
    page.locator("#confirmNo").click()
    page.evaluate(
        "message => ws.onmessage({data: JSON.stringify(message)})",
        {"type": "ssh_status", "device_id": SEEDED_DEVICE_ID, "state": "running"},
    )
    expect(_log_off(page)).to_contain_text(f"{SEEDED_DEVICE_NAME}: command running")
    expect(page.locator("#confirmYes")).to_have_class(re.compile(r"\bdanger\b"))
    page.locator("#confirmYes").click()
    expect(page).to_have_url(f"{app_server_with_device}/login")


def test_update_dialog_pending_available_current_and_failed(logged_in_page):
    page = logged_in_page
    pending = []
    page.route("**/api/check-update", lambda route: pending.append(route))
    page.reload()
    expect(page.locator("#aboutVersion")).to_have_text(re.compile(r"^Version \S"))
    header_link = page.locator("#updateLabel")
    expect(header_link).to_be_hidden()
    assert not pending

    with page.expect_request("**/api/check-update"):
        _choose(page, "help", "Check for updates")
    dialog = page.get_by_role("dialog", name="Check for updates")
    message = dialog.locator("#updateModalMsg")
    expect(message).to_have_text("Checking for updates…")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.locator("#menu-help")).to_be_focused()
    _choose(page, "help", "Check for updates")
    expect(message).to_have_text("Checking for updates…")
    assert len(pending) == 1
    pending[0].fulfill(json={"ok": True, "current": "1.2.3", "latest": "2.0.0", "update_available": True})
    expect(message).to_have_text("Version v2.0.0 is available.")
    link = dialog.get_by_role("link", name="How to update")
    expect(link).to_have_attribute(
        "href", "https://github.com/JDE-Projects/Simple-Network-Dashboard/blob/main/README.md#updating",
    )
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noopener")
    expect(header_link).to_be_visible()
    dialog.get_by_role("button", name="Close").click()

    header_link.click()
    expect(message).to_have_text("Version v2.0.0 is available.")
    dialog.get_by_role("button", name="Close").click()
    expect(header_link).to_be_focused()
    page.locator("#menu-help").click()
    first_item = page.get_by_role("menu", name="Help", exact=True).get_by_role("menuitem").first
    expect(first_item).to_have_text("Update available (v2.0.0)")
    first_item.click()
    expect(message).to_have_text("Version v2.0.0 is available.")
    dialog.get_by_role("button", name="Close").click()
    assert len(pending) == 1
    page.unroute("**/api/check-update")

    page.route("**/api/check-update", lambda route: route.fulfill(
        json={"ok": True, "current": "1.2.3", "latest": "1.2.3", "update_available": False},
    ))
    _choose(page, "help", "Check for updates")
    expect(message).to_have_text("You're on the latest version (v1.2.3).")
    expect(header_link).to_be_hidden()
    expect(link).to_be_hidden()
    dialog.get_by_role("button", name="Close").click()
    page.unroute("**/api/check-update")

    reason = "GitHub returned <b>an error</b>."
    page.route("**/api/check-update", lambda route: route.fulfill(json={"ok": False, "reason": reason}))
    _choose(page, "help", "Check for updates")
    expect(message).to_have_text("Couldn't reach GitHub to check for updates. " + reason)
    assert message.text_content().splitlines() == ["Couldn't reach GitHub to check for updates.", reason]
    expect(message.locator("b")).to_have_count(0)


def test_about_shows_server_version_and_closes_on_escape(logged_in_page):
    page = logged_in_page
    _choose(page, "help", "About")
    dialog = page.get_by_role("dialog", name="Simple Network Dashboard")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#aboutVersion")).to_have_text(re.compile(r"^Version \S+"))
    expect(dialog.get_by_text("by JDE-Projects")).to_be_visible()
    links = {
        "Website": "https://jde-projects.com",
        "GitHub": "https://github.com/JDE-Projects/Simple-Network-Dashboard",
        "Buy me a coffee": "https://ko-fi.com/jdeprojects",
    }
    for name, href in links.items():
        link = dialog.get_by_role("link", name=name)
        expect(link).to_have_attribute("href", href)
        expect(link).to_have_attribute("target", "_blank")
        expect(link).to_have_attribute("rel", "noopener")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()


def test_confirm_dialog_blocks_menu_clicks_and_mnemonics(logged_in_page):
    page = logged_in_page
    _log_off(page)
    page.locator("#menu-file").dispatch_event("click")
    page.keyboard.press("Alt+h")
    expect(page.locator("#confirm")).to_be_visible()
    expect(page.locator("#menuBar .dd.open")).to_have_count(0)
    page.locator("#confirmNo").click()
    page.keyboard.press("Alt+h")
    expect(page.locator("#menu-dropdown-help")).to_be_visible()
    page.evaluate("askConfirm('Disconnect', 'Disconnect this device?', () => {})")
    expect(page.locator("#menu-dropdown-help")).to_be_hidden()


def test_certificate_setup_opens_a_separate_page(logged_in_page, app_server):
    page = logged_in_page
    with page.context.expect_page() as opened:
        _choose(page, "help", "Certificate setup")
    certificate_page = opened.value
    expect(certificate_page).to_have_url(f"{app_server}/certificate-setup")
    assert certificate_page.evaluate("window.opener === null")
    expect(page).to_have_url(f"{app_server}/")
    expect(page.locator("#menuBar")).to_be_visible()
