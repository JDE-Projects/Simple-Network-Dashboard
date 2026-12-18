"""Every apt-get call in the installer and uninstaller waits for apt's lock.

apt-get fails at once when another package manager holds its lock, such as
Ubuntu's daily automatic update. Each call passes DPkg::Lock::Timeout so it
waits for the lock instead of leaving Caddy half installed or half removed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WAIT = 'apt-get -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_SECONDS" '


def _blank_quoted(line: str) -> str:
    """Replace quoted text with spaces, keeping every other character's position."""
    return re.sub(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'', lambda m: " " * len(m.group()), line)


def _apt_get_calls(script: str) -> list[str]:
    """Return each line where apt-get runs as a command (not in a message or lookup)."""
    calls = []
    for line in (ROOT / script).read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        blanked = _blank_quoted(line)
        for match in re.finditer(r"(?<![\w-])apt-get(?![\w-])", blanked):
            if blanked[: match.start()].rstrip().endswith("command -v"):
                continue
            calls.append(line[match.start():])
    return calls


@pytest.mark.parametrize(
    ("script", "expected_calls"),
    [("install.sh", 3), ("uninstall.sh", 1)],
)
def test_every_apt_get_call_waits_for_the_lock(script: str, expected_calls: int) -> None:
    calls = _apt_get_calls(script)

    # The count proves the search finds the calls, so an empty match can never
    # pass as "every call waits".
    assert len(calls) == expected_calls, calls
    for call in calls:
        assert call.startswith(WAIT), call


@pytest.mark.parametrize("script", ["install.sh", "uninstall.sh"])
def test_lock_wait_is_a_positive_number_of_seconds(script: str) -> None:
    text = (ROOT / script).read_text(encoding="utf-8")

    values = re.findall(r"^APT_LOCK_WAIT_SECONDS=(\S*)$", text, re.MULTILINE)
    assert values == ["300"]


def test_call_finder_skips_messages_and_lookups() -> None:
    blanked = _blank_quoted('echo "Run sudo apt-get install caddy" && apt-get update')

    assert "apt-get install" not in blanked
    assert blanked.endswith("apt-get update")


def _find_bash() -> str | None:
    if os.name == "nt":
        candidate = Path(r"C:\Program Files\Git\bin\bash.exe")
        if candidate.exists():
            return str(candidate)
    return shutil.which("bash")


BASH = _find_bash()
LOCK_ERROR = "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 42 (apt-get)"


def _run_update(apt_get_body: str, scratch: Path) -> subprocess.CompletedProcess[str]:
    """Run apt_get_update_waiting with a stand-in apt-get and a sleep that only counts.

    apt-get runs inside a pipeline, so its try count is kept in a file. TRIES
    holds the current try number inside the stand-in. Temporary files go to
    the scratch folder so a leftover can be seen.
    """
    if BASH is None:
        pytest.skip("Bash is required to exercise the installer's list refresh")
    script = f"""
source ./install.sh
export TMPDIR="$1"
COUNT="$2"
echo 0 > "$COUNT"
SLEEPS=0
apt-get() {{
    TRIES=$(( $(cat "$COUNT") + 1 ))
    echo "$TRIES" > "$COUNT"
    {apt_get_body}
}}
sleep() {{ SLEEPS=$((SLEEPS + 1)); }}
status=0
apt_get_update_waiting || status=$?
printf 'status=%s tries=%s sleeps=%s\\n' "$status" "$(cat "$COUNT")" "$SLEEPS"
"""
    temp = scratch / "temp"
    temp.mkdir()
    result = subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", script, "bash", temp.as_posix(), (scratch / "tries").as_posix()],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    # No temporary output file is left behind on any path.
    assert list(temp.iterdir()) == []
    return result


def test_list_refresh_waits_while_another_refresh_holds_the_lock(tmp_path: Path) -> None:
    result = _run_update(
        f'if [ "$TRIES" -le 2 ]; then echo "{LOCK_ERROR}" >&2; return 100; fi\n'
        "    printf 'locale=%s args=%s\\n' \"$LC_ALL\" \"$*\"",
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.count("Another package manager is refreshing the package lists.") == 2
    assert "(0 of 300 seconds)" in result.stdout
    assert "(5 of 300 seconds)" in result.stdout
    # Lock errors from the waiting tries still reach the screen.
    assert result.stdout.count(LOCK_ERROR) == 2
    assert "locale=C args=-o DPkg::Lock::Timeout=300 update" in result.stdout
    assert result.stdout.endswith("status=0 tries=3 sleeps=2\n")


def test_list_refresh_stops_at_once_on_a_failure_that_is_not_a_lock(tmp_path: Path) -> None:
    result = _run_update('echo "E: Failed to fetch https://example.invalid" >&2; return 100', tmp_path)

    assert result.returncode == 0, result.stderr
    assert "E: Failed to fetch" in result.stdout
    assert "Another package manager" not in result.stdout
    assert "Error: the package lists could not be refreshed" not in result.stdout
    assert result.stdout.endswith("status=100 tries=1 sleeps=0\n")


def test_list_refresh_gives_up_loudly_when_the_lock_never_clears(tmp_path: Path) -> None:
    result = _run_update(f'echo "{LOCK_ERROR}" >&2; return 100', tmp_path)

    assert result.returncode == 0, result.stderr
    assert (
        "Error: the package lists could not be refreshed after waiting 300 seconds "
        "for another package manager." in result.stdout
    )
    assert result.stdout.endswith("status=100 tries=61 sleeps=60\n")
