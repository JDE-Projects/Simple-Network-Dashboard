"""Browser coverage for automatic update settings and persistent notices."""

import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

SETTINGS_API = "**/api/settings/auto-update-check"
CHECK_API = "**/api/check-update"
NEW_VERSION = "999.1.2"
SAVE_ERROR = "Couldn't save the setting."
POWER_CUT_ERROR = "The setting was saved, but may not survive a power cut."


def _open_settings(page):
    page.locator("#menu-settings").click()
    return page.get_by_role("menuitemcheckbox", name="Automatic update check")


def _settings(tmp_path):
    return json.loads((tmp_path / "data" / "settings.json").read_text(encoding="utf-8"))


def _expect_banner(page, message):
    banner = page.locator(".error-banner .eb-text")
    expect(banner).to_be_visible()
    expect(banner).to_have_text(message)


@pytest.mark.parametrize(
    ("app_server", "enabled"), [("", False), ("timeout", True)], indirect=["app_server"], ids=["off", "on"],
)
def test_switch_matches_startup_setting(logged_in_page, tmp_path, enabled):
    switch = _open_settings(logged_in_page)
    expect(switch).to_have_attribute("aria-checked", str(enabled).lower())
    expect(switch).to_have_attribute(
        "title", "Check GitHub for a new version when the dashboard starts and once a day.",
    )
    expect(logged_in_page.locator("#menu-debug + #menu-auto-update-check")).to_be_visible()
    assert _settings(tmp_path)["auto_update_check"] is enabled


def test_toggle_saves_and_changes_check(logged_in_page, tmp_path):
    page = logged_in_page
    assert _settings(tmp_path)["auto_update_check"] is False
    switch = _open_settings(page)
    expect(switch).to_have_attribute("aria-checked", "false")
    with page.expect_request(SETTINGS_API) as request:
        switch.click()
    assert request.value.method == "POST"
    assert request.value.post_data_json == {"enabled": True}
    expect(_open_settings(page)).to_have_attribute("aria-checked", "true")
    assert _settings(tmp_path)["auto_update_check"] is True


def test_failed_save_keeps_old_check(logged_in_page):
    page = logged_in_page
    page.route(SETTINGS_API, lambda route: route.fulfill(
        json={"ok": False, "enabled": False, "error": SAVE_ERROR},
    ))
    _open_settings(page).click()
    _expect_banner(page, SAVE_ERROR)
    expect(_open_settings(page)).to_have_attribute("aria-checked", "false")


def test_power_cut_warning_keeps_new_check(logged_in_page):
    page = logged_in_page
    page.route(SETTINGS_API, lambda route: route.fulfill(
        json={"ok": False, "enabled": True, "error": POWER_CUT_ERROR},
    ))
    _open_settings(page).click()
    _expect_banner(page, POWER_CUT_ERROR)
    expect(_open_settings(page)).to_have_attribute("aria-checked", "true")


def test_failed_request_keeps_old_check(logged_in_page):
    page = logged_in_page
    page.route(SETTINGS_API, lambda route: route.abort())
    _open_settings(page).click()
    _expect_banner(page, SAVE_ERROR)
    expect(_open_settings(page)).to_have_attribute("aria-checked", "false")


@pytest.mark.parametrize("app_server", [NEW_VERSION], indirect=True)
def test_automatic_update_shows_notice(logged_in_page):
    page = logged_in_page
    notice = page.locator("#updateLabel")
    expect(notice).to_be_visible()
    page.locator("#menu-help").click()
    expect(page.get_by_role("menuitem", name=f"Update available (v{NEW_VERSION})")).to_be_visible()
    page.keyboard.press("Escape")

    notice.click()
    dialog = page.get_by_role("dialog", name="Check for updates")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#updateModalMsg")).to_have_text(f"Version v{NEW_VERSION} is available.")
    expect(dialog.get_by_role("link", name="How to update")).to_be_visible()


@pytest.mark.parametrize("app_server", ["timeout"], indirect=True)
def test_automatic_failure_is_silent(capfd, logged_in_page):
    page = logged_in_page
    assert "AUTOMATIC UPDATE CHECK FAILED: TimeoutError" in capfd.readouterr().out
    expect(page.locator("#updateLabel")).to_be_hidden()
    expect(page.locator("#updateModal")).to_be_hidden()
    expect(page.locator(".error-banner")).to_have_count(0)
    page.locator("#menu-help").click()
    expect(page.get_by_role("menuitem", name=re.compile(r"^Update available"))).to_have_count(0)


@pytest.mark.parametrize("app_server", [NEW_VERSION], indirect=True)
def test_manual_failure_keeps_notice(logged_in_page):
    page = logged_in_page
    notice = page.locator("#updateLabel")
    expect(notice).to_be_visible()
    page.route(CHECK_API, lambda route: route.fulfill(
        json={"ok": False, "reason": "GitHub didn't respond in time."},
    ))
    page.locator("#menu-help").click()
    page.get_by_role("menuitem", name="Check for updates", exact=True).click()
    expect(page.locator("#updateModalMsg")).to_have_text(
        "Couldn't reach GitHub to check for updates. GitHub didn't respond in time.",
    )
    expect(notice).to_be_visible()
    expect(page.locator(".error-banner")).to_have_count(0)
    page.locator("#updateModalClose").click()
    notice.click()
    expect(page.locator("#updateModalMsg")).to_have_text(f"Version v{NEW_VERSION} is available.")


def test_switch_follows_another_tab_during_save(logged_in_page, app_server):
    page = logged_in_page
    other_tab = page.context.new_page()
    other_tab.goto(app_server)
    expect(other_tab.locator("#aboutVersion")).to_have_text(re.compile(r"^Version \S"))

    pending = []
    other_tab.route(SETTINGS_API, lambda route: pending.append(route))
    with other_tab.expect_request(SETTINGS_API):
        _open_settings(other_tab).click()
    other_switch = _open_settings(other_tab)
    expect(other_switch).to_have_attribute("aria-checked", "false")

    _open_settings(page).click()
    expect(other_switch).to_have_attribute("aria-checked", "true")
    pending[0].fulfill(json={"ok": False, "enabled": False, "error": SAVE_ERROR})
    _expect_banner(other_tab, SAVE_ERROR)
    expect(other_switch).to_have_attribute("aria-checked", "true")
