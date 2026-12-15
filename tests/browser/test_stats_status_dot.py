"""The stats panel's Status dot follows both the device and the dashboard link.

A cached reading cannot be refreshed while the dashboard connection is down, so
the panel must not show the device as answering then. The label stays "Status"
in every state so the header never changes size.
"""

import pytest
from playwright.sync_api import expect

from .conftest import SEEDED_DEVICE_ID


def _render_metrics(page, metrics):
    page.evaluate(
        """([deviceId, readings]) => {
            currentDeviceId = deviceId;
            keepMetrics({device_id: deviceId, source: "node_exporter", stale: false, data: readings});
        }""",
        [SEEDED_DEVICE_ID, metrics],
    )


def _chip(page):
    return page.locator("#statsPanel .stats-chip")


@pytest.mark.browser
def test_status_teal_when_device_answers(logged_in_page_with_device):
    page = logged_in_page_with_device
    expect(page.locator("#wsChip")).to_have_class("ws-dot ok")
    _render_metrics(page, {"cpu_count": 4})

    expect(_chip(page)).to_have_text("Status")
    expect(_chip(page)).to_have_attribute("data-state", "ok")
    expect(_chip(page).locator(".ws-dot")).to_have_class("ws-dot ok")


@pytest.mark.browser
def test_status_red_when_device_does_not_answer(logged_in_page_with_device):
    page = logged_in_page_with_device
    expect(page.locator("#wsChip")).to_have_class("ws-dot ok")
    _render_metrics(page, {"error": "unreachable"})

    expect(_chip(page)).to_have_text("Status")
    expect(_chip(page)).to_have_attribute("data-state", "err")
    expect(_chip(page).locator(".ws-dot")).to_have_class("ws-dot err")


@pytest.mark.browser
def test_status_red_while_dashboard_connection_down_then_recovers(logged_in_page_with_device):
    page = logged_in_page_with_device
    expect(page.locator("#wsChip")).to_have_class("ws-dot ok")
    _render_metrics(page, {"cpu_count": 4})
    expect(_chip(page)).to_have_attribute("data-state", "ok")

    # Drop the socket; the page retries after 3 seconds.
    page.evaluate("ws.close()")
    expect(_chip(page)).to_have_attribute("data-state", "err")
    expect(_chip(page)).to_have_text("Status")
    # The last readings stay on screen; only the dot changes.
    expect(page.locator("#statsPanel .stat-label", has_text="CPU")).to_be_visible()

    # After the reconnect, a fresh answering reading turns it teal again.
    expect(page.locator("#wsChip")).to_have_class("ws-dot ok", timeout=15000)
    _render_metrics(page, {"cpu_count": 4})
    expect(_chip(page)).to_have_attribute("data-state", "ok")
