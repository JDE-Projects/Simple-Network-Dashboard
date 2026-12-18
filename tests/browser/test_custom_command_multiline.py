"""Multiline custom commands and their command library presentation."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.browser.conftest import SEEDED_DEVICE_ID
from tests.browser.test_live_terminal import _open_connected_page, _send, _start
from tests.browser.test_save_prompt_timing import _run_custom_command

SCRIPT = "if true; then\n    echo hello\nfi"
RUN_URL = "**/api/ssh/run"


def _add_library_command(page, name, command):
    page.locator(f'[data-card="{SEEDED_DEVICE_ID}"]').click()
    page.locator("#addCmdBtn").click()
    page.locator("#cName").fill(name)
    page.locator("#cCmd").fill(command)
    page.locator("#cmdSave").click()
    card = page.locator(".cmd-card", has_text=name)
    expect(card).to_be_visible()
    return card


def _echo(routes, request):
    _send(routes, {
        "type": "ssh_log",
        "device_id": SEEDED_DEVICE_ID,
        "text": "$ " + request["label"],
        "level": "cmd",
        "cmd_id": request["cmd_id"],
    })


@pytest.mark.browser
def test_custom_command_paste_keeps_line_breaks(page, app_server_with_device):
    card, _ = _open_connected_page(page, app_server_with_device)
    page.route(RUN_URL, lambda route: route.fulfill(json={"ok": True}))
    assert _run_custom_command(card, SCRIPT)["command"] == SCRIPT


@pytest.mark.browser
def test_custom_command_shift_enter_adds_line_enter_runs(page, app_server_with_device):
    card, _ = _open_connected_page(page, app_server_with_device)
    requests = []

    def run_route(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={"ok": True})

    page.route(RUN_URL, run_route)
    input_ = card.locator("[data-custom]")
    input_.press_sequentially("echo a")
    input_.press("Shift+Enter")
    input_.press_sequentially("echo b")
    expect(input_).to_have_value("echo a\necho b")
    page.wait_for_timeout(300)
    assert requests == []
    with page.expect_response(RUN_URL):
        input_.press("Enter")
    expect(input_).to_have_value("")
    assert [request["command"] for request in requests] == ["echo a\necho b"]


@pytest.mark.browser
def test_custom_command_strips_windows_line_endings(page, app_server_with_device):
    card, _ = _open_connected_page(page, app_server_with_device)
    page.route(RUN_URL, lambda route: route.fulfill(status=409, json={"ok": False, "error": "Device is busy."}))
    input_ = card.locator("[data-custom]")
    assert _run_custom_command(card, "echo a\r\necho b\r\n")["command"] == "echo a\necho b"
    expect(page.locator("#savePreview")).to_have_text("echo a\necho b")
    page.locator("#saveSkip").click()
    expect(input_).to_have_value("echo a\necho b")

    # Chromium normalizes textarea values itself. Expose a raw value for the
    # next run to exercise the explicit CRLF and lone CR handling in runCustom.
    raw = "echo a\r\necho b\recho c\r\n"
    input_.fill(raw)
    input_.evaluate("""(element, raw) => {
        Object.defineProperty(element, 'value', {
            configurable: true,
            get: () => raw,
            set: value => {
                delete element.value;
                element.value = value;
            }
        });
    }""", raw)
    with page.expect_request(RUN_URL) as request_info:
        card.locator("[data-run]").click()
    cleaned = "echo a\necho b\necho c"
    assert request_info.value.post_data_json["command"] == cleaned
    expect(page.locator("#savePreview")).to_be_visible()
    assert page.locator("#savePreview").text_content() == cleaned
    expect(input_).to_have_value(cleaned)


@pytest.mark.browser
def test_multiline_echo_shows_line_count_and_reveals_script(page, app_server_with_device):
    card, routes = _open_connected_page(page, app_server_with_device)
    page.route(RUN_URL, lambda route: route.fulfill(json={"ok": True}))
    echoes = page.locator(f'[data-console="{SEEDED_DEVICE_ID}"] .ln.custom-cmd')

    _echo(routes, _run_custom_command(card, SCRIPT))
    multiline = echoes.nth(0)
    label = multiline.locator(".msg > span")
    expect(label).to_have_text("$ Custom Command (3 lines)")
    multiline.locator(".reveal-toggle").click()
    expect(multiline.locator(".reveal-toggle")).to_have_text("(hide)")
    assert label.text_content() == "$ " + SCRIPT + " "
    expect(label).to_have_css("white-space", "pre-wrap")
    assert label.evaluate("element => element.nextElementSibling.classList.contains('reveal-toggle')")

    _echo(routes, _run_custom_command(card, "echo single"))
    expect(echoes.nth(1).locator(".msg > span")).to_have_text("$ Custom Command")

    library_card = _add_library_command(page, "Two-line command", "echo one\necho two")
    with page.expect_request(RUN_URL) as request_info:
        library_card.locator(".run").click()
    _echo(routes, request_info.value.post_data_json)
    expect(echoes.nth(2).locator(".msg > span")).to_have_text("$ Library Command (2 lines)")

    with page.expect_download() as downloaded:
        page.locator("#exportBtn").click()
        page.locator("#exportHide").click()
    hidden_export = downloaded.value.path().read_text(encoding="utf-8")
    assert "$ Custom Command\n" in hidden_export
    assert "$ Library Command\n" in hidden_export
    assert "(3 lines)" not in hidden_export
    assert "(2 lines)" not in hidden_export
    assert SCRIPT not in hidden_export


@pytest.mark.browser
def test_save_prompt_preview_keeps_line_breaks(page, app_server_with_device):
    card, routes = _open_connected_page(page, app_server_with_device)
    for index, first_line in enumerate(("echo short", "echo a very long first line of text")):
        run_id = f"multiline-save-{index}"
        command = first_line + "\n" + "\n".join("    echo next" for _ in range(40))
        page.route(RUN_URL, lambda route, *, run_id=run_id: route.fulfill(json={"ok": True, "run_id": run_id}))
        request = _run_custom_command(card, command)
        _start(routes, run_id=run_id, cmd_id=request["cmd_id"])
        _send(routes, {"type": "term_end", "device_id": SEEDED_DEVICE_ID, "run_id": run_id})
        preview = page.locator("#savePreview")
        expect(preview).to_be_visible()
        assert preview.text_content() == command
        expect(preview).to_have_css("white-space", "pre-wrap")
        expect(preview).to_have_css("overflow-y", "auto")
        assert preview.evaluate("element => element.scrollHeight > element.clientHeight")
        expect(page.locator("#saveDo")).to_be_in_viewport(ratio=1)
        expect(page.locator("#saveName")).to_have_value("")
        with page.expect_response(f"**/api/devices/{SEEDED_DEVICE_ID}/commands") as response_info:
            page.locator("#saveDo").click()
        response = response_info.value
        assert response.ok
        assert response.request.post_data_json["commands"][-1]["name"] == first_line[:24]
        assert response.request.post_data_json["commands"][-1]["command"] == command
        expect(page.locator(".cc-name", has_text=first_line[:24])).to_be_visible()


@pytest.mark.browser
def test_library_list_shows_first_line_and_count(connected_device_page):
    page = connected_device_page
    command = "first line\n    second line\nthird line"
    multiline = _add_library_command(page, "Multiline script", command).locator(".cc-cmd")
    expect(multiline).to_have_text("first line (3 lines)")
    assert multiline.get_attribute("title") == command
    single = _add_library_command(page, "Single command", "echo single").locator(".cc-cmd")
    expect(single).to_have_text("echo single")
    expect(single).to_have_attribute("title", "echo single")


@pytest.mark.browser
def test_sudo_toggle_has_root_tip(connected_device_page):
    label = connected_device_page.locator(f'[data-card="{SEEDED_DEVICE_ID}"] label.sudo-tog')
    expect(label).to_have_attribute("title", "Runs the whole command as root, using your SSH password")
