"""Browser coverage of backup downloads and the restore confirmation flow."""

import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from simple_network_dashboard import APP_VERSION
from simple_network_dashboard.config import APP_NAME, BACKUP_FORMAT
from tests.browser.conftest import DASHBOARD_PASSWORD
from tests.test_backup_restore import _accented_devices, _backup

pytestmark = pytest.mark.browser

_BACKUP_API = "**/api/backup"
_CHECK_API = "**/api/restore/check"
_APPLY_API = "**/api/restore/apply"
_PRIVACY = (
    "Not included: the dashboard password, SNMP logins, and approved SSH host keys. "
    "After restoring onto a new server, re-enter SNMP logins and approve each device's "
    "SSH key when you first connect."
)
_PRIVATE_FILE = "The backup file holds device hostnames, usernames, and command text. Keep it private."
_WARNING = (
    "This replaces all devices, saved commands, and settings. SNMP logins are kept only for "
    "devices that match the backup (same device, host, and port) with SNMP turned on; the others are deleted. "
    "Your password and approved SSH host keys stay as they are. Open SSH sessions will close "
    "and the dashboard will restart. Only restore a backup you made yourself: it can contain "
    "commands that run with sudo."
)
_MANUAL = (
    "Restore finished. Restart the dashboard by hand to load the restored data. "
    "Changes cannot be saved until it restarts."
)


def _backup_bytes(device_count=1, command_count=1):
    devices = [
        {
            "id": f"dev_{index:012x}",
            "name": f"Test device {index}",
            "host": "192.0.2.1",
            "username": "tester",
            "commands": [
                {"name": f"Command {number}", "command": "uptime", "sudo": False, "confirm": ""}
                for number in range(command_count)
            ],
        }
        for index in range(device_count)
    ]
    return json.dumps({
        "_app": APP_NAME,
        "_backup_format": BACKUP_FORMAT,
        "app_version": APP_VERSION,
        "created": "2026-12-18T12:00:00+00:00",
        "devices": devices,
        "settings": {"auto_update_check": False},
    }, indent=4, separators=(",", " : ")).encode() + b"\n\n"


def _open(page):
    page.locator("#menu-file").click()
    page.get_by_role("menuitem", name="Backup & Restore…", exact=True).click()
    dialog = page.get_by_role("dialog", name="Backup & Restore")
    expect(dialog).to_be_visible()
    return dialog


def _choose_file(page, body):
    page.locator("#restoreFile").set_input_files({
        "name": "backup.json", "mimeType": "application/json", "buffer": body,
    })


def _ready_to_restore(page):
    dialog = _open(page)
    dialog.get_by_role("tab", name="Restore").click()
    body = _backup_bytes()
    _choose_file(page, body)
    expect(dialog.get_by_role("button", name="Restore…")).to_be_visible()
    return body


def _confirm(page):
    page.locator("#backupRestoreApply").click()
    expect(page.locator("#confirmTitle")).to_have_text("Restore Backup")
    page.locator("#confirmYes").click()


def test_file_menu_opens_backup_with_privacy_text(logged_in_page):
    page = logged_in_page
    page.locator("#menu-file").click()
    menu = page.get_by_role("menu", name="File", exact=True)
    expect(menu.get_by_role("menuitem").first).to_have_text("Backup & Restore…")
    menu.get_by_role("menuitem").first.click()
    dialog = page.get_by_role("dialog", name="Backup & Restore")
    expect(dialog.get_by_role("tab", name="Backup")).to_have_attribute("aria-selected", "true")
    expect(dialog.get_by_role("tabpanel", name="Backup").get_by_text(_PRIVACY, exact=True)).to_be_visible()
    expect(dialog.get_by_text(_PRIVATE_FILE, exact=True)).to_be_visible()


def test_arrow_keys_switch_tabs_and_reopening_resets(logged_in_page):
    page = logged_in_page
    dialog = _open(page)
    backup = dialog.get_by_role("tab", name="Backup")
    restore = dialog.get_by_role("tab", name="Restore")
    backup.focus()
    page.keyboard.press("ArrowRight")
    expect(restore).to_be_focused()
    expect(restore).to_have_attribute("aria-selected", "true")
    expect(backup).to_have_attribute("aria-selected", "false")
    page.keyboard.press("ArrowLeft")
    expect(backup).to_be_focused()
    expect(backup).to_have_attribute("aria-selected", "true")
    expect(restore).to_have_attribute("aria-selected", "false")
    page.keyboard.press("ArrowLeft")
    _choose_file(page, _backup_bytes())
    expect(page.locator("#backupRestoreApply")).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.locator("#menu-file")).to_be_focused()
    _open(page)
    expect(backup).to_have_attribute("aria-selected", "true")
    restore.click()
    expect(page.locator("#restoreSummary")).to_be_empty()
    expect(page.locator("#backupRestoreApply")).to_be_hidden()


def test_download_backup(logged_in_page):
    page = logged_in_page
    dialog = _open(page)
    with page.expect_download() as event:
        dialog.get_by_role("button", name="Download backup").click()
    download = event.value
    assert re.fullmatch(r"snd-backup-\d{4}-\d{2}-\d{2}\.json", download.suggested_filename)
    data = json.loads(Path(download.path()).read_bytes())
    assert data["_app"] == APP_NAME
    assert data["_backup_format"] == BACKUP_FORMAT
    expect(page.locator("#backupStatus")).to_have_text(f"Saved {download.suggested_filename}.")


def test_download_failure_saves_nothing(logged_in_page):
    page = logged_in_page
    downloads = []
    page.on("download", lambda download: downloads.append(download))
    message = "Could not read the saved backup data."
    page.route(_BACKUP_API, lambda route: route.fulfill(status=500, json={"ok": False, "error": message}))
    _open(page).get_by_role("button", name="Download backup").click()
    expect(page.locator("#backupError")).to_have_text(message)
    expect(page.locator("#backupStatus")).to_be_empty()
    expect(page.locator("#backupDownload")).to_be_enabled()
    assert downloads == []


def test_valid_backup_shows_summary_and_restore_button(logged_in_page):
    page = logged_in_page
    _ready_to_restore(page)
    expect(page.locator("#restoreSummary")).to_have_text(
        f"1 device, 1 saved command. Backup made 2026-12-18 with version {APP_VERSION}."
    )
    _choose_file(page, _backup_bytes(device_count=3, command_count=2))
    expect(page.locator("#restoreSummary")).to_have_text(
        f"3 devices, 6 saved commands. Backup made 2026-12-18 with version {APP_VERSION}."
    )
    expect(page.locator("#backupRestoreApply")).to_be_visible()


def test_invalid_backup_replaces_previous_result(logged_in_page):
    page = logged_in_page
    _ready_to_restore(page)
    _choose_file(page, b'{"_app": "duplicate", "_app": "Simple Network Dashboard"}')
    expect(page.locator("#restoreError")).to_have_text("Duplicate JSON key.")
    expect(page.locator("#restoreSummary")).to_be_empty()
    expect(page.locator("#backupRestoreApply")).to_be_hidden()


def test_check_sends_original_file_bytes(logged_in_page):
    page = logged_in_page
    body = _backup_bytes()
    page.route(_CHECK_API, lambda route: route.continue_())
    _open(page).get_by_role("tab", name="Restore").click()
    with page.expect_request(_CHECK_API) as request:
        _choose_file(page, body)
    assert request.value.post_data_buffer == body
    assert request.value.headers.get("x-csrf-token")
    expect(page.locator("#backupRestoreApply")).to_be_visible()


def test_restore_confirmation_cancel(logged_in_page):
    page = logged_in_page
    _ready_to_restore(page)
    requests = []
    page.route(_APPLY_API, lambda route: (requests.append(route.request), route.abort()))
    page.locator("#backupRestoreApply").click()
    expect(page.locator("#confirmTitle")).to_have_text("Restore Backup")
    expect(page.locator("#confirmMsg")).to_have_text(_WARNING)
    expect(page.locator("#confirmYes")).to_have_text("Restore")
    expect(page.locator("#confirmYes")).to_have_class(re.compile(r"\bdanger\b"))
    expect(page.locator("#confirmNo")).to_be_focused()
    page.locator("#confirmNo").click()
    expect(page.locator("#confirm")).to_be_hidden()
    expect(page.locator("#backupModal")).to_be_visible()
    expect(page.locator("#backupRestoreApply")).to_be_focused()
    assert requests == []


def test_automatic_restore_waits_for_new_boot_and_reloads(logged_in_page):
    page = logged_in_page
    body = _ready_to_restore(page)
    page.route(_APPLY_API, lambda route: route.fulfill(json={"ok": True, "restart": "automatic"}))
    with page.expect_request(_APPLY_API) as request:
        _confirm(page)
    assert request.value.post_data_buffer == body
    assert request.value.headers.get("x-csrf-token")
    expect(page.locator("#backupModal")).to_be_hidden()
    expect(page.locator("#restartOverlay")).to_be_visible()
    expect(page.locator("#restartMessage")).to_have_text("Restarting the dashboard…")
    with page.expect_event("load"):
        page.evaluate("ws.onmessage({data: JSON.stringify({type: 'init', boot_id: 'new-boot'})})")
    expect(page.locator("#restartOverlay")).to_be_hidden()
    expect(page.locator("#aboutVersion")).to_have_text(re.compile(r"^Version \S"))

    # The init can also arrive before the apply response.
    _ready_to_restore(page)
    page.unroute(_APPLY_API)
    pending = []
    page.route(_APPLY_API, lambda route: pending.append(route))
    with page.expect_request(_APPLY_API):
        _confirm(page)
    expect(page.locator("#restoreStatus")).to_have_text("Restoring…")
    page.evaluate("ws.onmessage({data: JSON.stringify({type: 'init', boot_id: 'early-boot', version: 'early'})})")
    expect(page.locator("#aboutVersion")).to_have_text("Version early")
    with page.expect_event("load"):
        pending[0].fulfill(json={"ok": True, "restart": "automatic"})
    expect(page.locator("#backupModal")).to_be_hidden()
    expect(page.locator("#restartOverlay")).to_be_hidden()


def test_restore_accented_config_between_limits_reloads_page(_chromium_available, page, restartable_app_server):
    base_url, restart = restartable_app_server
    page.goto(f"{base_url}/login")
    page.fill("#password", DASHBOARD_PASSWORD)
    page.click("#submit")
    page.wait_for_url(f"{base_url}/")
    expect(page.locator("#aboutVersion")).to_have_text(re.compile(r"^Version \S"))
    devices = _accented_devices(135)
    body = json.dumps(_backup(devices), ensure_ascii=False).encode("utf-8")
    _open(page).get_by_role("tab", name="Restore").click()
    _choose_file(page, body)
    expect(page.locator("#restoreSummary")).to_contain_text("total size over 1 MB")
    expect(page.locator("#backupRestoreApply")).to_be_visible()
    # The real restore endpoint refuses restarts for the first 15 seconds.
    page.wait_for_timeout(15_000)
    with page.expect_response(_APPLY_API) as response:
        _confirm(page)
    assert response.value.json() == {"ok": True, "restart": "automatic"}
    with page.expect_event("load", timeout=30_000):
        restart()
    for device in devices:
        expect(page.locator(f'[data-card="{device["id"]}"]')).to_be_visible(timeout=15_000)
    expect(page.locator("#restartOverlay")).to_be_hidden()
    assert page.evaluate("DEVICES") == devices


def test_manual_restore_shows_persistent_message(logged_in_page):
    page = logged_in_page
    _ready_to_restore(page)
    page.route(_APPLY_API, lambda route: route.fulfill(json={"ok": True, "restart": "manual"}))
    _confirm(page)
    expect(page.locator("#restoreStatus")).to_have_text(_MANUAL)
    expect(page.locator("#errorBanners").get_by_text(_MANUAL, exact=True)).to_be_visible()
    expect(page.locator("#restartOverlay")).to_be_hidden()
    page.locator("#restoreClose").click()
    expect(page.locator("#backupModal")).to_be_hidden()
    expect(page.locator("#errorBanners").get_by_text(_MANUAL, exact=True)).to_be_visible()


def test_apply_refusal_and_failure_allow_retry(logged_in_page):
    page = logged_in_page
    _ready_to_restore(page)
    for status, message in ((409, "The dashboard is already restarting."), (500, "Restore failed. Check the server logs.")):
        page.route(_APPLY_API, lambda route, *, status=status, message=message: route.fulfill(
            status=status, json={"ok": False, "error": message},
        ))
        _confirm(page)
        expect(page.locator("#restoreError")).to_have_text(message)
        expect(page.locator("#restoreStatus")).to_be_empty()
        expect(page.locator("#backupModal")).to_be_visible()
        expect(page.locator("#restartOverlay")).to_be_hidden()
        expect(page.locator("#backupRestoreApply")).to_be_enabled()
        page.unroute(_APPLY_API)


def test_pending_apply_blocks_double_submission_and_close(logged_in_page):
    page = logged_in_page
    _ready_to_restore(page)
    pending = []
    page.route(_APPLY_API, lambda route: pending.append(route))
    with page.expect_request(_APPLY_API):
        _confirm(page)
    expect(page.locator("#restoreStatus")).to_have_text("Restoring…")
    page.locator("#confirmYes").dispatch_event("click")
    page.keyboard.press("Escape")
    expect(page.locator("#backupModal")).to_be_visible()
    for button in ("#backupRestoreApply", "#restoreChoose", "#restoreClose", "#backupTab"):
        expect(page.locator(button)).to_be_disabled()
    assert len(pending) == 1
    pending[0].fulfill(status=500, json={"ok": False, "error": "Restore failed."})
    expect(page.locator("#restoreError")).to_have_text("Restore failed.")
