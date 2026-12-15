"""A session-expired (401/403) response shows exactly one
modal (never stacks), offers a Sign In button, and never auto-redirects, so
anything the user was typing is still there.

The test holds an update check in flight while a device-save request expires
the session, then delivers the check's 401 while the modal is open.
"""

from __future__ import annotations

import re

from playwright.sync_api import expect


def test_session_expired_modal_does_not_stack_and_retains_typed_values(logged_in_page, app_server):
    page = logged_in_page

    def unauthorized(route):
        route.fulfill(status=401, content_type="application/json", body='{"detail":"unauthorized"}')

    page.route(
        "**/api/devices",
        lambda route: unauthorized(route) if route.request.method == "POST" else route.continue_(),
    )
    pending_checks = []
    page.route("**/api/check-update", lambda route: pending_checks.append(route))
    with page.expect_request("**/api/check-update"):
        page.locator("#menu-help").click()
        page.get_by_role("menuitem", name="Check for updates").click()
    expect(page.locator("#updateModalMsg")).to_have_text("Checking for updates…")
    page.locator("#updateModalClose").click()

    # First failing call, from the device-save modal, with typed values still
    # in the open form.
    page.click("#addBtn")
    page.fill("#fName", "Still Typing")
    page.fill("#fHost", "10.0.0.150")
    page.fill("#fUser", "stilltyping")
    page.click("#devSave")

    modal = page.locator("#sessionExpiredModal")
    expect(modal).to_have_class(re.compile(r"\bshow\b"))
    expect(page.locator("#sessionExpiredSignIn")).to_be_visible()

    # The outstanding check returns a second 401 while the modal is blocking.
    assert len(pending_checks) == 1
    unauthorized(pending_checks[0])
    expect(page.locator("#updateModalMsg")).to_contain_text("Couldn't reach GitHub")

    expect(modal).to_have_count(1)
    expect(modal).to_have_class(re.compile(r"\bshow\b"))
    expect(page.locator("#sessionExpiredSignIn")).to_be_visible()
    assert page.url.rstrip("/") == app_server.rstrip("/"), "must not auto-redirect on session expiry"

    # The typed values in the still-open device modal must have survived
    # both failures untouched.
    expect(page.locator("#deviceModal")).to_have_class(re.compile(r"\bshow\b"))
    expect(page.locator("#fName")).to_have_value("Still Typing")
    expect(page.locator("#fHost")).to_have_value("10.0.0.150")
    expect(page.locator("#fUser")).to_have_value("stilltyping")


def test_session_expired_via_real_cookie_clear(logged_in_page, app_server):
    """Complements the route-mocked test above with a real 401 from the
    actual server, produced by dropping the session cookie rather than
    faking the response.
    """
    page = logged_in_page
    page.context.clear_cookies()

    page.click("#addBtn")
    page.fill("#fName", "Cookie Cleared")
    page.fill("#fHost", "10.0.0.151")
    page.fill("#fUser", "cookiecleared")
    page.click("#devSave")

    expect(page.locator("#sessionExpiredModal")).to_have_class(re.compile(r"\bshow\b"))
    expect(page.locator("#sessionExpiredSignIn")).to_be_visible()
    expect(page.locator("#fName")).to_have_value("Cookie Cleared")
