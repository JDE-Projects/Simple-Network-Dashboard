"""Device editor saves and per-source Stats behavior in Chromium."""

import itertools
import json
import re

import pytest
from playwright.sync_api import expect

from .conftest import DASHBOARD_PASSWORD

pytestmark = pytest.mark.browser

DEVICE = {
    "id": "dev_stats_one",
    "name": "First Device",
    "host": "192.0.2.1",
    "username": "ssh-user",
    "metrics_port": 9100,
    "node_exporter": True,
    "snmp": {"enabled": True, "port": 161},
    "commands": [],
}
SECOND = {
    **DEVICE, "id": "dev_stats_two", "name": "Second Device",
    "node_exporter": False, "snmp": {"enabled": False, "port": 161},
}
SAVED = {
    "ok": True, "status": "saved", "username": "saved-user",
    "auth_protocol": "SHA-384", "priv_protocol": "AES-128",
}
LOGIN = {
    "username": "monitor", "auth_protocol": "SHA-256", "priv_protocol": "AES-128",
    "auth_password": "auth-password", "priv_password": "auth-password",
}


@pytest.fixture
def screen(_chromium_available, page, app_server):
    sockets = []
    sent = []

    def open_socket(socket):
        sockets.append(socket)
        socket.on_message(lambda message: sent.append(json.loads(message)))
        socket.send(json.dumps({"type": "init", "devices": [DEVICE, SECOND], "version": "test"}))

    page.route_web_socket(re.compile(r"/ws$"), open_socket)
    page.goto(f"{app_server}/login")
    page.fill("#password", DASHBOARD_PASSWORD)
    page.click("#submit")
    page.wait_for_url(f"{app_server}/")
    expect(page.locator("#aboutVersion")).to_have_text("Version test")

    def send(message):
        sockets[-1].send(json.dumps(message))

    return page, send, sent


def _card(page, device=DEVICE):
    return page.locator(f'[data-card="{device["id"]}"]')


def _add(page):
    page.click("#addBtn")
    page.fill("#fName", SECOND["name"])
    page.fill("#fHost", SECOND["host"])
    page.fill("#fUser", SECOND["username"])


def _edit(page, device=DEVICE):
    _card(page, device).locator("[data-edit]").click()


def _status(page, response=SAVED):
    page.route("**/snmp-credentials", lambda route: route.fulfill(json=response))


def _posts(page, response):
    bodies = []

    def fulfill(route):
        assert route.request.method == "POST"
        bodies.append(route.request.post_data_json)
        route.fulfill(json=response)

    page.route("**/api/devices", fulfill)
    return bodies


def _send_metric(send, *, device=DEVICE, source="snmp", stale=False, **data):
    send({
        "type": "metrics", "device_id": device["id"], "source": source,
        "sampled_at": 1_700_000_000, "stale": stale, "data": data,
    })


def _node_tab(page):
    return page.get_by_role("button", name="Node Exporter", exact=True)


def _snmp_tab(page):
    return page.get_by_role("button", name="SNMP", exact=True)


def test_b01_add_without_snmp_selects_returned_id(screen):
    page, _, _ = screen
    page.click("#addBtn")
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fName", "New Device")
    page.fill("#fUser", "ssh-user")
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fHost", "invalid host")
    expect(page.locator("#devErr")).to_contain_text("spaces")
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fHost", "192.0.2.8")
    expect(page.locator("#devSave")).to_be_enabled()
    expect(page.locator("#devSave")).to_have_text("Save & Close")
    with page.expect_response(lambda r: r.url.endswith("/api/devices") and r.request.method == "POST") as response:
        page.click("#devSave")
    result = response.value.json()
    assert result["ok"]
    expect(page.locator("#deviceModal")).to_be_hidden()
    expect(_card(page, {"id": result["id"]})).to_have_class(re.compile(r"\bselected\b"))


def test_b02_requires_snmp_login_and_sends_shared_or_separate_passwords(screen):
    page, _, _ = screen
    posts = _posts(page, {"ok": False, "error": "Test response"})
    _add(page)
    page.check("#fSnmp")
    expect(page.locator("#fSnmpPort")).to_have_value("161")
    expect(page.locator("#fSnmpSamePassword")).to_be_checked()
    expect(page.locator("#fSnmpPrivPassword")).to_be_hidden()
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fSnmpUser", LOGIN["username"])
    page.fill("#fSnmpAuthPassword", "1234567")
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fSnmpAuthPassword", "a" * 257)
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fSnmpAuthPassword", LOGIN["auth_password"])
    expect(page.locator("#devSave")).to_be_disabled()
    page.select_option("#fSnmpProtocol", LOGIN["auth_protocol"])
    expect(page.locator("#devSave")).to_be_enabled()
    page.click("#devSave")
    expect(page.locator("#devErr")).to_have_text("Test response")
    assert [post["snmp_login"] for post in posts] == [LOGIN]
    page.uncheck("#fSnmpSamePassword")
    expect(page.locator("#fSnmpPrivPassword")).to_have_attribute("type", "password")
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fSnmpPrivPassword", "separate-password")
    page.click("#devSave")
    expect(page.locator("#devErr")).to_have_text("Test response")
    assert [post["snmp_login"] for post in posts] == [LOGIN, {**LOGIN, "priv_password": "separate-password"}]


def test_b03_failed_save_keeps_both_passwords_and_disables_actions_while_pending(screen):
    page, _, _ = screen
    pending = []
    page.route("**/api/devices", lambda route: pending.append(route))
    _add(page)
    page.check("#fSnmp")
    page.fill("#fSnmpUser", LOGIN["username"])
    page.select_option("#fSnmpProtocol", LOGIN["auth_protocol"])
    page.uncheck("#fSnmpSamePassword")
    page.fill("#fSnmpAuthPassword", LOGIN["auth_password"])
    page.fill("#fSnmpPrivPassword", "separate-password")
    with page.expect_request("**/api/devices"):
        page.click("#devSave")
    expect(page.locator("#devSave")).to_be_disabled()
    expect(page.locator("#devCancel")).to_be_disabled()
    assert len(pending) == 1
    error = "The SNMP device rejected the credentials."
    pending[0].fulfill(json={"ok": False, "error": error})
    expect(page.locator("#deviceModal")).to_be_visible()
    expect(page.locator("#devErr")).to_have_text(error)
    expect(page.locator("#fSnmpAuthPassword")).to_have_value(LOGIN["auth_password"])
    expect(page.locator("#fSnmpPrivPassword")).to_have_value("separate-password")
    expect(page.locator("#devSave")).to_be_enabled()
    expect(page.locator("#devCancel")).to_be_enabled()


def test_b04_duplicate_name_and_host_uses_returned_id_and_displays_warning(screen):
    page, _, _ = screen
    duplicate = {**SECOND, "id": "dev_duplicate"}
    warning = "The device was saved, but its SNMP credentials could not be removed."
    posts = _posts(page, {"ok": True, "devices": [DEVICE, SECOND, duplicate], "id": duplicate["id"], "warning": warning})
    _add(page)
    page.click("#devSave")
    expect(_card(page, duplicate)).to_have_class(re.compile(r"\bselected\b"))
    expect(_card(page, SECOND)).not_to_have_class(re.compile(r"\bselected\b"))
    expect(page.get_by_text(warning, exact=True)).to_be_visible()
    assert len(posts) == 1


def test_b05_saved_login_is_masked_and_omitted_on_rename(screen):
    page, _, _ = screen
    _status(page)
    posts = _posts(page, {"ok": True, "devices": [DEVICE, SECOND], "id": DEVICE["id"]})
    _edit(page)
    expect(page.locator("#fSnmpUser")).to_have_value(SAVED["username"])
    expect(page.locator("#fSnmpProtocol")).to_have_value(SAVED["auth_protocol"])
    for field in ("#fSnmpAuthPassword", "#fSnmpPrivPassword"):
        expect(page.locator(field)).to_be_visible()
        expect(page.locator(field)).to_be_disabled()
        expect(page.locator(field)).to_have_attribute("type", "password")
        expect(page.locator(field)).to_have_value(re.compile(r"^•+$"))
    expect(page.locator("#fSnmpStatus")).to_have_text("Saved")
    page.fill("#fName", "Renamed")
    page.click("#devSave")
    expect(page.locator("#deviceModal")).to_be_hidden()
    post, = posts
    assert post["name"] == "Renamed"
    assert "snmp_login" not in post


def test_b06_change_login_unlocks_blank_passwords_and_requires_new_login(screen):
    page, _, _ = screen
    _status(page)
    _edit(page)
    page.check("#fSnmpChange")
    expect(page.locator("#fSnmpAuthPassword")).to_be_enabled()
    expect(page.locator("#fSnmpAuthPassword")).to_have_value("")
    expect(page.locator("#devSave")).to_be_disabled()
    page.fill("#fSnmpAuthPassword", "12345678")
    expect(page.locator("#devSave")).to_be_enabled()


def test_b07_address_changes_clear_login_and_reverting_restores_saved(screen):
    page, _, _ = screen
    _status(page)
    _edit(page)
    for field, changed, original in (("#fHost", "192.0.2.4", DEVICE["host"]), ("#fSnmpPort", "1161", "161")):
        expect(page.locator("#fSnmpStatus")).to_have_text("Saved")
        page.fill(field, changed)
        expect(page.get_by_text("New address. Enter the SNMP login again.", exact=True)).to_be_visible()
        expect(page.locator("#fSnmpAuthPassword")).to_be_enabled()
        expect(page.locator("#fSnmpAuthPassword")).to_have_value("")
        expect(page.locator("#fSnmpUser")).to_have_value("")
        expect(page.locator("#fSnmpProtocol")).to_have_value("")
        expect(page.locator("#devSave")).to_be_disabled()
        page.fill("#fSnmpAuthPassword", LOGIN["auth_password"])
        page.fill(field, original)
        expect(page.locator("#fSnmpStatus")).to_have_text("Saved")
        expect(page.locator("#fSnmpProtocol")).to_have_value(SAVED["auth_protocol"])
        expect(page.locator("#fSnmpAuthPassword")).to_be_disabled()


def test_b08_turning_off_snmp_warns_and_does_not_send_a_login(screen):
    page, _, _ = screen
    _status(page)
    updated = {**DEVICE, "snmp": {"enabled": False, "port": 161}}
    posts = _posts(page, {"ok": True, "devices": [updated, SECOND], "id": DEVICE["id"]})
    _edit(page)
    expect(page.locator("#fSnmpStatus")).to_have_text("Saved")
    page.uncheck("#fSnmp")
    expect(page.locator("#fSnmpPort")).to_be_hidden()
    expect(page.get_by_text("Saving removes the saved SNMP login.", exact=True)).to_be_visible()
    page.check("#fSnmp")
    expect(page.locator("#fSnmpStatus")).to_have_text("Saved")
    page.uncheck("#fSnmp")
    page.click("#devSave")
    expect(page.locator("#deviceModal")).to_be_hidden()
    post, = posts
    assert post["snmp"] == {"enabled": False, "port": 161}
    assert "snmp_login" not in post


def test_b09_storage_missing_and_failed_status_lookup_have_distinct_messages(screen):
    page, _, _ = screen
    matcher = "**/snmp-credentials"
    for status, message in (
        ("storage_problem", "The dashboard can't read or save its SNMP login file. Check the server's disk space and health, then try again."),
        ("not_saved", "No SNMP login saved."),
        (None, "Could not check the saved SNMP login."),
    ):
        if status is None:
            page.route(matcher, lambda route: route.abort())
        else:
            _status(page, {"ok": True, "status": status})
        _edit(page)
        expect(page.locator("#fSnmpStatus")).to_have_text(message)
        page.click("#devCancel")
        page.unroute(matcher)


def test_b10_delayed_editor_replies_are_ignored_after_close_or_switch(screen):
    page, _, _ = screen
    pending = []
    page.route("**/snmp-credentials", lambda route: pending.append(route))
    for switch_device in (False, True):
        with page.expect_request("**/snmp-credentials"):
            _edit(page)
        if switch_device:
            # A switch can replace the editor before the first lookup returns.
            _card(page, SECOND).locator("[data-edit]").dispatch_event("click")
        else:
            page.click("#devCancel")
        with page.expect_event("requestfinished", predicate=lambda r: r.url.endswith("/snmp-credentials")):
            pending.pop().fulfill(json=SAVED)
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        if switch_device:
            expect(page.locator("#fName")).to_have_value(SECOND["name"])
            page.check("#fSnmp")
            expect(page.locator("#fSnmpUser")).to_have_value("")
            expect(page.locator("#fSnmpAuthPassword")).to_be_enabled()
        else:
            expect(page.locator("#deviceModal")).to_be_hidden()
            expect(page.locator("#fSnmpStatus")).to_have_text("")

    page.click("#devCancel")
    page.route("**/api/devices", lambda route: pending.append(route))
    _add(page)
    with page.expect_request("**/api/devices"):
        page.click("#devSave")
    _card(page, SECOND).locator("[data-edit]").dispatch_event("click")
    with page.expect_event("requestfinished", predicate=lambda r: r.url.endswith("/api/devices")):
        pending.pop().fulfill(json={"ok": True, "devices": [DEVICE], "id": DEVICE["id"]})
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    expect(page.locator("#deviceModal")).to_be_visible()
    expect(page.locator("#fName")).to_have_value(SECOND["name"])
    expect(_card(page, SECOND)).to_be_attached()


def test_b11_tabs_show_off_notes_persist_per_device_and_send_source(screen):
    page, send, sent = screen
    expect(_node_tab(page)).to_be_visible()
    expect(_snmp_tab(page)).to_be_visible()
    _card(page).click()
    expect(_node_tab(page)).to_have_attribute("aria-pressed", "true")
    _snmp_tab(page).click()
    expect(_snmp_tab(page)).to_have_attribute("aria-pressed", "true")
    assert {"type": "select_device", "id": DEVICE["id"], "source": "snmp"} in sent
    _card(page, SECOND).click()
    panel = page.locator("#statsPanel")
    expect(panel.locator("strong")).to_have_text("Node Exporter isn't turned on for this device.")
    expect(panel).to_contain_text(
        "Install and start Node Exporter on the device itself, click the pencil icon in this "
        "device's card on the left pane, tick Node Exporter, then click Save & Close."
    )
    _snmp_tab(page).click()
    expect(panel.locator("strong")).to_have_text("SNMP isn't turned on for this device.")
    expect(panel).to_contain_text(
        "Enable SNMPv3 on the device itself, click the pencil icon in this device's card on the left pane, "
        "tick SNMP, enter its username and password, then click Save & Close."
    )
    expect(panel.get_by_role("link")).to_have_count(0)
    _node_tab(page).click()
    page.reload()
    _card(page).click()
    expect(_snmp_tab(page)).to_have_attribute("aria-pressed", "true")
    _card(page, SECOND).click()
    expect(_node_tab(page)).to_have_attribute("aria-pressed", "true")
    sent.clear()
    send({"type": "devices", "devices": [DEVICE, {**SECOND, "node_exporter": True}]})
    expect(panel).to_contain_text("Waiting for first poll")
    assert {"type": "select_device", "id": SECOND["id"], "source": "node_exporter"} in sent


def test_b12_metrics_are_isolated_by_pair_and_port_change_drops_cached_readings(screen):
    page, send, _ = screen
    other = {**SECOND, "snmp": {"enabled": True, "port": 161}}
    send({"type": "devices", "devices": [DEVICE, other]})
    _card(page).click()
    _snmp_tab(page).click()
    panel = page.locator("#statsPanel")
    _send_metric(send, source="node_exporter", cpu_percent=23)
    _send_metric(send, device=other, cpu_percent=45)
    _send_metric(send, cpu_percent=67)
    expect(panel).to_contain_text("67%")
    expect(panel).not_to_contain_text(re.compile(r"23%|45%"))
    _node_tab(page).click()
    expect(panel).to_contain_text("23%")
    _snmp_tab(page).click()
    expect(panel).to_contain_text("67%")
    send({"type": "devices", "devices": [{**DEVICE, "snmp": {"enabled": True, "port": 1161}}, other]})
    expect(panel).to_contain_text("Waiting for first poll")
    expect(panel).not_to_contain_text("67%")


def test_b13_updating_marker_follows_server_stale_flag(screen):
    page, send, _ = screen
    _card(page).click()
    _snmp_tab(page).click()
    panel = page.locator("#statsPanel")
    _send_metric(send, stale=True, cpu_percent=14)
    expect(panel.get_by_text("Updating", exact=True)).to_be_visible()
    expect(panel).to_contain_text("14%")
    _send_metric(send, stale=False, cpu_percent=15)
    expect(panel).to_contain_text("15%")
    expect(panel.get_by_text("Updating", exact=True)).to_have_count(0)


def test_b14_snmp_errors_use_readable_source_specific_messages(screen):
    page, send, _ = screen
    _card(page).click()
    _snmp_tab(page).click()
    for category, message in (
        ("snmp login not saved", "No SNMP login saved."),
        ("snmp storage problem", "The dashboard can't read or save its SNMP login file. Check the server's disk space and health, then try again."),
        ("engine id changed", "The SNMP engine ID changed. Please re-enter the SNMP passwords."),
        ("auth failed", "The SNMP device rejected the credentials."),
        ("timeout", "The SNMP device did not respond in time."),
        ("invalid host", "The saved SNMP host is invalid."),
        ("dns timeout", "Looking up the SNMP host timed out."),
        ("dns", "The SNMP host could not be resolved."),
        ("blocked", "The saved SNMP host is not an allowed target."),
        ("bad response", "The SNMP device returned an invalid response."),
        ("no snmp data", "The SNMP device returned no data."),
        ("failed", "Could not read SNMP stats."),
        ("unknown category", "Could not read SNMP stats."),
    ):
        _send_metric(send, error=category)
        expect(page.locator("#statsPanel .err-msg")).to_have_text(message)


def test_new_login_starts_on_protocol_placeholder_and_blocks_save(screen):
    page, _, _ = screen
    posts = _posts(page, {"ok": False, "error": "Test response"})
    _add(page)
    page.check("#fSnmp")
    protocol = page.locator("#fSnmpProtocol")
    expect(protocol).to_have_value("")
    expect(protocol.locator("option:checked")).to_have_text("Select a protocol")
    expect(page.locator("#fSnmpProtocolHint")).to_have_text("Must match the device.")
    expect(page.locator("#devErr")).to_have_text("")
    page.fill("#fSnmpUser", LOGIN["username"])
    page.fill("#fSnmpAuthPassword", LOGIN["auth_password"])
    expect(page.locator("#devErr")).to_have_text("Choose an authentication protocol that matches the device.")
    expect(protocol).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#devSave")).to_be_disabled()
    page.locator("#devSave").dispatch_event("click")
    page.select_option("#fSnmpProtocol", "SHA")
    expect(page.locator("#devErr")).to_have_text("")
    expect(page.locator("#devSave")).to_be_enabled()
    page.click("#devSave")
    expect(page.locator("#devErr")).to_have_text("Test response")
    assert [post["snmp_login"]["auth_protocol"] for post in posts] == ["SHA"]


PASSWORDS = {"empty": "", "short": "1234567", "valid": "valid-password", "long": "a" * 257}
LOGIN_FIELD_IDS = ("#fSnmpUser", "#fSnmpProtocol", "#fSnmpAuthPassword", "#fSnmpPrivPassword")


def _first_login_problem(protocol, user, auth, same, priv):
    """The editor's expected message and flagged field, checked top to bottom."""
    priv = auth if same else priv
    if not (user or protocol or PASSWORDS[auth] or PASSWORDS[priv]):
        return "", None
    for missing, field, message in (
        (not user, "#fSnmpUser", "Enter the SNMP username."),
        (not protocol, "#fSnmpProtocol", "Choose an authentication protocol that matches the device."),
        (auth == "empty", "#fSnmpAuthPassword", "Enter the SNMP password."),
        (auth != "valid", "#fSnmpAuthPassword", "The SNMP password must be 8 to 256 characters."),
        (priv == "empty", "#fSnmpPrivPassword", "Enter the encryption password."),
        (priv != "valid", "#fSnmpPrivPassword", "The encryption password must be 8 to 256 characters."),
    ):
        if missing:
            return message, field
    return "", None


def test_new_login_names_first_missing_field_for_every_combination(screen):
    page, _, _ = screen
    posts = _posts(page, {"ok": False, "error": "Test response"})
    checked = 0
    for protocol in ("", "SHA"):
        _add(page)
        page.check("#fSnmp")
        if protocol:
            page.select_option("#fSnmpProtocol", protocol)
        for user, auth, same in itertools.product(("", "monitor"), PASSWORDS, (True, False)):
            for priv in ((None,) if same else tuple(PASSWORDS)):
                page.fill("#fSnmpUser", user)
                page.fill("#fSnmpAuthPassword", PASSWORDS[auth])
                page.set_checked("#fSnmpSamePassword", same)
                if not same:
                    page.fill("#fSnmpPrivPassword", PASSWORDS[priv])
                message, field = _first_login_problem(protocol, user, auth, same, priv)
                case = f"protocol={protocol!r} user={user!r} auth={auth} same={same} priv={priv}"
                expect(page.locator("#devErr"), case).to_have_text(message)
                for field_id in LOGIN_FIELD_IDS:
                    expect(page.locator(field_id), case).to_have_attribute(
                        "aria-invalid", "true" if field_id == field else "false")
                complete = protocol and user and auth == "valid" and (same or priv == "valid")
                if complete:
                    expect(page.locator("#devSave"), case).to_be_enabled()
                else:
                    expect(page.locator("#devSave"), case).to_be_disabled()
                    page.locator("#devSave").dispatch_event("click")
                checked += 1
        page.click("#devCancel")
    assert checked == 2 * 2 * 4 * (1 + 4)
    assert posts == []


def test_edit_login_messages_follow_the_same_order(screen):
    page, _, _ = screen
    _status(page)
    _edit(page)
    expect(page.locator("#devErr")).to_have_text("")
    page.check("#fSnmpChange")
    expect(page.locator("#fSnmpProtocol")).to_have_value(SAVED["auth_protocol"])
    expect(page.locator("#devErr")).to_have_text("Enter the SNMP password.")
    page.fill("#fSnmpAuthPassword", LOGIN["auth_password"])
    expect(page.locator("#devErr")).to_have_text("")
    page.uncheck("#fSnmpChange")
    expect(page.locator("#devErr")).to_have_text("")
    page.fill("#fHost", "192.0.2.4")
    expect(page.locator("#devErr")).to_have_text("")
    page.fill("#fSnmpAuthPassword", LOGIN["auth_password"])
    expect(page.locator("#devErr")).to_have_text("Enter the SNMP username.")
    page.fill("#fSnmpUser", LOGIN["username"])
    expect(page.locator("#devErr")).to_have_text("Choose an authentication protocol that matches the device.")
    page.select_option("#fSnmpProtocol", "SHA")
    expect(page.locator("#devErr")).to_have_text("")
    expect(page.locator("#devSave")).to_be_enabled()
    page.fill("#fHost", DEVICE["host"])
    expect(page.locator("#fSnmpProtocol")).to_have_value(SAVED["auth_protocol"])
    expect(page.locator("#devErr")).to_have_text("")


def test_optional_login_stays_quiet_until_typed(screen):
    page, _, _ = screen
    _status(page, {"ok": True, "status": "not_saved"})
    _edit(page)
    expect(page.locator("#fSnmpStatus")).to_have_text("No SNMP login saved.")
    page.select_option("#fSnmpProtocol", "SHA")
    expect(page.locator("#devErr")).to_have_text("")
    expect(page.locator("#devSave")).to_be_enabled()
    page.fill("#fSnmpUser", LOGIN["username"])
    expect(page.locator("#devErr")).to_have_text("Enter the SNMP password.")
    expect(page.locator("#devSave")).to_be_disabled()


def test_snmp_encryption_note_follows_snmp_checkbox(screen):
    page, _, _ = screen
    _add(page)
    note = page.locator("#fSnmpEncryptionNote")
    page.check("#fSnmp")
    expect(note).to_be_visible()
    expect(note).to_have_text("Encryption: AES-128 (set the device's privacy protocol to AES)")
    page.uncheck("#fSnmp")
    expect(note).to_be_hidden()


def test_delete_shows_snmp_cleanup_warning(screen):
    page, _, _ = screen
    warning = "The device was deleted, but its SNMP credentials could not be removed."

    def fulfill(route):
        assert route.request.method == "DELETE"
        route.fulfill(json={"ok": True, "devices": [SECOND], "warning": warning})

    page.route(f"**/api/devices/{DEVICE['id']}", fulfill)
    _card(page).locator("[data-del]").click()
    page.click("#confirmYes")
    expect(_card(page)).to_have_count(0)
    expect(page.get_by_text(warning, exact=True)).to_be_visible()
