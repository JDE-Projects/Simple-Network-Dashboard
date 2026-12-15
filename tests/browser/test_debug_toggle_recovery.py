"""A failed POST /api/debug preserves the menu checkbox and raises a banner."""

from __future__ import annotations

import re

from playwright.sync_api import expect


def _toggle(page):
    page.locator("#menu-settings").click()
    item = page.get_by_role("menuitemcheckbox", name="Debug log")
    was_checked = item.get_attribute("aria-checked")
    item.click()
    return was_checked


def test_debug_toggle_reverts_on_dropped_network(logged_in_page, app_server):
    page = logged_in_page
    page.route("**/api/debug", lambda route: route.abort())
    was_checked = _toggle(page)
    expect(page.locator(".error-banner .eb-text")).to_contain_text(
        "Could not change debug logging"
    )
    expect(page.locator("#menu-debug")).to_have_attribute("aria-checked", was_checked)


def test_debug_toggle_reverts_on_server_error(logged_in_page, app_server):
    page = logged_in_page
    page.route(
        "**/api/debug",
        lambda route: route.fulfill(status=500, content_type="text/plain", body="Internal Server Error"),
    )
    was_checked = _toggle(page)
    banner = page.locator(".error-banner .eb-text")
    expect(banner).to_contain_text("Could not change debug logging")
    expect(banner).not_to_contain_text("Internal Server Error")
    expect(page.locator("#menu-debug")).to_have_attribute("aria-checked", was_checked)


def test_debug_toggle_reverts_on_expired_session(logged_in_page, app_server):
    page = logged_in_page
    page.route(
        "**/api/debug",
        lambda route: route.fulfill(status=401, content_type="application/json", body='{"detail":"unauthorized"}'),
    )
    was_checked = _toggle(page)
    expect(page.locator("#sessionExpiredModal")).to_have_class(re.compile(r"\bshow\b"))
    expect(page.locator("#menu-debug")).to_have_attribute("aria-checked", was_checked)


def test_debug_toggle_reverts_on_malformed_response(logged_in_page, app_server):
    # A 200 with an unparsable body is treated as a failure by api(), so the
    # checkbox keeps its prior state and the error banner shows.
    page = logged_in_page
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route(
        "**/api/debug",
        lambda route: route.fulfill(status=200, content_type="application/json", body="not json{"),
    )
    was_checked = _toggle(page)
    expect(page.locator(".error-banner .eb-text")).to_contain_text("Could not change debug logging")
    expect(page.locator("#menu-debug")).to_have_attribute("aria-checked", was_checked)
    assert not errors
    expect(page.locator("body")).not_to_contain_text("not json")
