"""The Help menu displays README text safely and ignores stale replies."""

import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

README_API = "**/api/readme"


def _open_readme(page):
    page.locator("#menu-help").click()
    page.get_by_role("menuitem", name="View README", exact=True).click()
    return page.get_by_role("dialog", name="View README")


def _serve_readme(page, text):
    page.route(README_API, lambda route: route.fulfill(json={"ok": True, "text": text}))


def test_readme_shows_served_text_and_focuses_close(logged_in_page):
    page = logged_in_page
    _serve_readme(page, "Simple Network Dashboard\nRead me first.")

    dialog = _open_readme(page)

    expect(dialog).to_be_visible()
    expect(dialog.locator("#readmeModalText")).to_have_text("Simple Network Dashboard Read me first.")
    expect(dialog.get_by_role("button", name="Close")).to_be_focused()
    link = dialog.get_by_role("link", name="Full README on GitHub")
    expect(link).to_have_attribute("href", "https://github.com/JDE-Projects/Simple-Network-Dashboard#readme")
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noopener noreferrer")


def test_readme_links_only_https_and_leaves_trailing_punctuation(logged_in_page):
    page = logged_in_page
    text = "https://example.com/x. https://example.com/y,):; javascript:alert(1) http://example.com/x"
    _serve_readme(page, text)

    body = _open_readme(page).locator("#readmeModalText")

    expect(body).to_have_text(text)
    links = body.get_by_role("link")
    expect(links).to_have_count(2)
    for link, url in zip(links.all(), ("https://example.com/x", "https://example.com/y"), strict=True):
        expect(link).to_have_text(url)
        expect(link).to_have_attribute("href", url)
        expect(link).to_have_attribute("target", "_blank")
        expect(link).to_have_attribute("rel", "noopener noreferrer")


def test_readme_renders_markup_literally(logged_in_page):
    page = logged_in_page
    text = "<img src=x onerror=alert(1)> and <script>alert(1)</script>"
    _serve_readme(page, text)

    body = _open_readme(page).locator("#readmeModalText")

    expect(body).to_have_text(text)
    expect(body.locator("*")).to_have_count(0)


def test_readme_shows_missing_file_error(logged_in_page):
    page = logged_in_page
    error = "The README file isn't installed."
    page.route(README_API, lambda route: route.fulfill(status=404, json={"ok": False, "error": error}))

    expect(_open_readme(page).locator("#readmeModalText")).to_have_text(error)


def test_readme_ignores_stale_reply_after_reopening(logged_in_page):
    page = logged_in_page
    pending = []

    def hold_reply(route):
        pending.append(route)

    page.route(README_API, hold_reply)
    # Await the actual API helper calls so the assertion runs after both dialog callbacks.
    page.evaluate("""() => {
        const original = api;
        window.readmeReplies = [];
        api = (...args) => {
            const reply = original(...args);
            if (args[1] === '/api/readme') window.readmeReplies.push(reply);
            return reply;
        };
    }""")

    with page.expect_request(README_API):
        dialog = _open_readme(page)
    body = dialog.locator("#readmeModalText")
    expect(body).to_have_text("Loading…")
    dialog.get_by_role("button", name="Close").click()
    expect(dialog).to_be_hidden()
    with page.expect_request(README_API):
        _open_readme(page)
    expect(body).to_have_text("Loading…")

    pending[1].fulfill(json={"ok": True, "text": "Second reply"})
    expect(body).to_have_text("Second reply")
    pending[0].fulfill(json={"ok": True, "text": "First reply"})
    page.evaluate("() => Promise.all(window.readmeReplies)")
    expect(body).to_have_text("Second reply")


@pytest.mark.parametrize("theme", ["Dark", "Light"])
def test_readme_escape_restores_help_focus_in_both_themes(logged_in_page, theme):
    page = logged_in_page
    page.locator("#menu-settings").click()
    page.get_by_role("menuitemradio", name=theme).click()
    light = re.compile(r"\blight\b")
    if theme == "Light":
        expect(page.locator("body")).to_have_class(light)
    else:
        expect(page.locator("body")).not_to_have_class(light)
    _serve_readme(page, "README")

    dialog = _open_readme(page)
    expect(dialog.locator("#readmeModalText")).to_have_text("README")
    page.keyboard.press("Escape")

    expect(dialog).to_be_hidden()
    expect(page.locator("#menu-help")).to_be_focused()
