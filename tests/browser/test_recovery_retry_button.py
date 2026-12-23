"""When the recovery banner offers its "Try recovery again" button.

The button retries a restore from the saved backup, so the banner must offer it
only when the server says a usable backup is available.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize("retry_available", [False, True])
def test_retry_button_shows_only_when_a_backup_is_available(logged_in_page, retry_available):
    page = logged_in_page

    page.evaluate(
        """message => ws.onmessage({data: JSON.stringify(message)})""",
        {
            "type": "init",
            "devices": [],
            "recovery_mode": True,
            "recovery_reason": None,
            "recovery_retry_available": retry_available,
        },
    )

    expect(page.locator("#recoveryBanner")).to_be_visible()
    expect(page.locator("#retryRecovery")).to_be_visible(visible=retry_available)
    expect(page.locator("#restoreRestart")).to_be_hidden()
