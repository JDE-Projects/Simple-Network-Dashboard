"""The installed README is bounded, private, and served as UTF-8 text."""

import pytest

from simple_network_dashboard import main
from test_http_protection import _authenticated_client, _configured_client


@pytest.fixture
def readme_path(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    return package / "README.txt"


@pytest.fixture
def readme_client(readme_path, tmp_path, monkeypatch):
    client = _authenticated_client(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "BASE_DIR", str(readme_path.parent))
    return client


def test_serves_installed_readme(readme_path, readme_client):
    text = "Simple Network Dashboard\r\nRésumé: https://example.com/x\r\n"
    readme_path.write_bytes(text.encode("utf-8"))

    response = readme_client.get("/api/readme")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "text": text}


@pytest.mark.parametrize(("contents", "status", "error", "log_reason"), [
    (None, 404, "The README file isn't installed.", "FileNotFoundError"),
    (b"private text\xff", 500, "Couldn't read the README file.", "UnicodeDecodeError"),
    (b"x" * (256 * 1024 + 1), 500, "Couldn't read the README file.", "size limit"),
], ids=["missing", "invalid-utf8", "over-limit"])
def test_readme_failure(readme_path, readme_client, monkeypatch, capsys, contents, status, error, log_reason):
    if contents is not None:
        readme_path.write_bytes(contents)
    debug_messages = []
    monkeypatch.setattr(main.debug_log, "_debug_write", debug_messages.append)

    response = readme_client.get("/api/readme")

    assert response.status_code == status
    assert response.json() == {"ok": False, "error": error}
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("README READ FAILED:")]
    assert len(lines) == 1 and log_reason in lines[0]
    assert lines[0] in debug_messages


def test_signed_out_request_does_not_open_readme(readme_path, tmp_path, monkeypatch):
    readme_path.write_text("private README", encoding="utf-8")
    client, _ = _configured_client(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "BASE_DIR", str(readme_path.parent))

    def unexpected_open(*args, **kwargs):
        pytest.fail("signed-out request attempted to open README.txt")

    monkeypatch.setattr(main, "open", unexpected_open, raising=False)
    assert client.get("/api/readme").status_code == 401
