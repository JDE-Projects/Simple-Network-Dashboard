"""The update dialog reports API failures and the Help action stays usable."""

from __future__ import annotations

import re

from playwright.sync_api import expect


def _check_for_updates(page):
    page.locator("#menu-help").click()
    page.get_by_role("menuitem", name="Check for updates").click()


def _assert_menu_recovered(page):
    page.locator("#updateModalClose").click()
    page.locator("#menu-help").click()
    expect(page.get_by_role("menuitem", name="Check for updates")).to_be_enabled()


def test_update_check_recovers_from_dropped_network(logged_in_page, app_server):
    page = logged_in_page
    page.route("**/api/check-update", lambda route: route.abort())
    _check_for_updates(page)
    expect(page.locator("#updateModalMsg")).to_contain_text("Couldn't reach GitHub")
    _assert_menu_recovered(page)


def test_update_check_recovers_from_server_error(logged_in_page, app_server):
    page = logged_in_page
    page.route(
        "**/api/check-update",
        lambda route: route.fulfill(status=500, content_type="text/plain", body="Internal Server Error"),
    )
    _check_for_updates(page)
    notice = page.locator("#updateModalMsg")
    expect(notice).to_contain_text("Couldn't reach GitHub")
    expect(notice).not_to_contain_text("Internal Server Error")
    _assert_menu_recovered(page)


def test_update_check_recovers_from_expired_session(logged_in_page, app_server):
    page = logged_in_page
    page.route(
        "**/api/check-update",
        lambda route: route.fulfill(status=401, content_type="application/json", body='{"detail":"unauthorized"}'),
    )
    _check_for_updates(page)
    expect(page.locator("#sessionExpiredModal")).to_have_class(re.compile(r"\bshow\b"))
    expect(page.locator("#updateModalMsg")).to_contain_text("Couldn't reach GitHub")
    expect(page.locator("#menu-check-updates")).to_be_enabled()


def test_update_check_recovers_from_malformed_response(logged_in_page, app_server):
    # A 200 with an unparsable body is treated as a failure by api(), so the
    # dialog shows the update check failure.
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route(
        "**/api/check-update",
        lambda route: route.fulfill(status=200, content_type="application/json", body="not json{"),
    )
    _check_for_updates(page)
    notice = page.locator("#updateModalMsg")
    expect(notice).to_contain_text("Couldn't reach GitHub")
    expect(notice).not_to_contain_text("vundefined")
    expect(notice).not_to_contain_text("not json")
    _assert_menu_recovered(page)
    assert not errors
