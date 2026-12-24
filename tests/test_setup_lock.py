"""The installer and uninstaller share one lock and refuse to overlap."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
GIT_BASH = Path(r"C:\Program Files\Git\bin\bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")
SCRIPTS = ("install.sh", "uninstall.sh")
REAL_FLOCK = pytest.mark.skipif(
    os.name == "nt" or shutil.which("flock") is None, reason="needs the Linux flock command"
)
SETUP = r'''
SETUP_LOCK="$TEST_ROOT/setup.lock"
UNINSTALL_MARKER="$TEST_ROOT/uninstalling"
require_root() { :; }
eval "$(declare -f main | sed 's/"$EUID" -ne 0/0 -ne 0/')"
'''


def run_shell(tmp_path: Path, script: str, body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise the setup lock")
    root = 'TEST_ROOT=$(cygpath -u "$1")' if os.name == "nt" else 'TEST_ROOT="$1"'
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", f"source ./{script}\n{root}\n{SETUP}\n{body}", "test", str(tmp_path)],
        cwd=ROOT, text=True, capture_output=True, check=False, timeout=60,
    )


def lock_function(script: str) -> str:
    text = (ROOT / script).read_text(encoding="utf-8")
    start = text.index("\ntake_setup_lock() {")
    return text[start:text.index("\n}\n", start)]


def test_both_scripts_use_the_same_lock() -> None:
    assert lock_function("install.sh") == lock_function("uninstall.sh")
    for script in SCRIPTS:
        text = (ROOT / script).read_text(encoding="utf-8")
        assert '\nSETUP_LOCK="/run/simple-network-dashboard-setup.lock"\n' in text


@pytest.mark.parametrize("script", SCRIPTS)
def test_running_setup_is_refused_before_the_marker_is_read(tmp_path, script) -> None:
    (tmp_path / "uninstalling").write_text("caddy_intent=keep\n", encoding="utf-8")
    result = run_shell(tmp_path, script, "flock() { return 75; }\nmain --yes\n")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "another Simple Network Dashboard install or uninstall is running" in result.stdout
    assert "No setup changes were made" in result.stdout
    assert "did not finish" not in result.stdout
    assert "not finished" not in result.stdout
    assert "marker" not in result.stdout.lower()


@pytest.mark.parametrize("script", SCRIPTS)
def test_other_lock_errors_are_not_reported_as_a_running_setup(tmp_path, script) -> None:
    result = run_shell(tmp_path, script, "flock() { return 71; }\nmain --yes\n")
    assert result.returncode == 1
    assert "flock exit code 71" in result.stdout
    assert "is running" not in result.stdout


@pytest.mark.parametrize("script", SCRIPTS)
def test_unopenable_lock_file_stops_the_run(tmp_path, script) -> None:
    result = run_shell(
        tmp_path, script, 'flock() { :; }\nSETUP_LOCK="$TEST_ROOT/missing/setup.lock"\nmain --yes\n'
    )
    assert result.returncode == 1
    assert "could not open the setup lock file" in result.stdout


@pytest.mark.parametrize("script", SCRIPTS)
def test_missing_flock_stops_the_run(tmp_path, script) -> None:
    result = run_shell(
        tmp_path, script,
        'command() { [ "$2" != flock ] && builtin command "$@"; }\nmain --yes\n',
    )
    assert result.returncode == 1
    assert "flock not found" in result.stdout
    assert not (tmp_path / "setup.lock").exists()


@pytest.mark.parametrize("script", SCRIPTS)
def test_taking_the_lock_restores_the_umask(tmp_path, script) -> None:
    result = run_shell(tmp_path, script, "flock() { :; }\numask 022\ntake_setup_lock\numask\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "0022"


@REAL_FLOCK
@pytest.mark.parametrize("holder", SCRIPTS)
@pytest.mark.parametrize("second", SCRIPTS)
def test_real_lock_refuses_a_second_run_until_the_first_ends(tmp_path, holder, second) -> None:
    result = run_shell(tmp_path, holder, f'''
take_setup_lock || exit 90
if ( exec 9>&-; source ./{second}; SETUP_LOCK="$TEST_ROOT/setup.lock"; take_setup_lock ); then exit 91; fi
exec 9>&-
( source ./{second}; SETUP_LOCK="$TEST_ROOT/setup.lock"; take_setup_lock ) || exit 92
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "is running" in result.stdout
    assert (tmp_path / "setup.lock").stat().st_mode & 0o777 == 0o600


@REAL_FLOCK
def test_real_lock_outlives_a_killed_run_only_while_its_child_runs(tmp_path) -> None:
    result = run_shell(tmp_path, "install.sh", r'''
( take_setup_lock || exit 1; sleep 20 >/dev/null 2>&1 & echo $! > "$TEST_ROOT/child"; kill -9 $BASHPID ) || true
child=$(cat "$TEST_ROOT/child")
if ( take_setup_lock ); then kill "$child"; exit 91; fi
kill "$child"
for _ in 1 2 3 4 5 6 7 8 9 10; do
    if ( take_setup_lock ) >/dev/null; then exit 0; fi
    sleep 0.2
done
exit 92
''')
    assert result.returncode == 0, result.stdout + result.stderr
