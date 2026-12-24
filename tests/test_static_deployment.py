"""Executable deployment contracts for the Linux installer."""

from __future__ import annotations

import http.server
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import time

import pytest

from app_files import PACKAGE, installer_copy_list


ROOT = Path(__file__).resolve().parents[1]
LEGACY_MODULES = (
    "auth.py", "config.py", "debug_log.py", "delivery_queue.py", "host_keys.py",
    "main.py", "metrics_poller.py", "persistence.py", "runtime_state.py",
    "session_manager.py", "ssh_manager.py", "ssh_session.py", "terminal_control.py",
    "terminal_history.py", "terminal_run.py", "update_check.py", "ws_manager.py",
)


def _find_bash() -> str | None:
    if os.name == "nt":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        if git_bash.exists():
            return str(git_bash)
    return shutil.which("bash")


BASH = _find_bash()


def _run_install(body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise the installer copy contract")
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", f"source ./install.sh\ninstall() {{ shift 4; command install \"$@\"; }}\n{body}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _flat_layout_setup() -> str:
    legacy_files = " ".join(LEGACY_MODULES)
    return f"""
mkdir -p "$APP_DIR/static" "$APP_DIR/__pycache__" "$APP_DIR/{PACKAGE}"
for filename in {legacy_files}; do
  printf outdated > "$APP_DIR/$filename"
done
printf outdated > "$APP_DIR/static/index.html"
printf stale > "$APP_DIR/{PACKAGE}/removed_module.py"
"""


def test_copy_preserves_unrelated_entries_when_called_directly() -> None:
    result = _run_install(
        f'''\
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
chown() {{ :; }}
chmod() {{ :; }}
{_flat_layout_setup()}
mkdir -p "$APP_DIR/venv"
printf keep > "$APP_DIR/unrelated-file"
copy_application_files
diff -qr {PACKAGE}/static "$APP_DIR/{PACKAGE}/static"
for filename in {' '.join(installer_copy_list())}; do
  cmp -- "$filename" "$APP_DIR/$filename"
done
for filename in {' '.join(LEGACY_MODULES)}; do test -f "$APP_DIR/$filename"; done
test -d "$APP_DIR/static"
test -d "$APP_DIR/__pycache__"
test -d "$APP_DIR/venv"
test -f "$APP_DIR/unrelated-file"
'''
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("failure", ["copy", "move"])
def test_failed_package_swap_preserves_flat_layout_and_leaves_no_staging(failure: str) -> None:
    copy_override = (
        '''
cp() {
  if [ "$1" = "-R" ]; then return 1; fi
  command cp "$@"
}
'''
        if failure == "copy"
        else ""
    )
    move_override = (
        '''
mv() {
  if [ "${@: -2:1}" = "$APP_DIR/.simple_network_dashboard.new" ]; then return 1; fi
  command mv "$@"
}
'''
        if failure == "move"
        else ""
    )
    result = _run_install(
        f'''\
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
chown() {{ :; }}
chmod() {{ :; }}
{_flat_layout_setup()}
{copy_override}
{move_override}
if copy_application_files; then
  exit 10
fi
for filename in {' '.join(LEGACY_MODULES)}; do test -f "$APP_DIR/$filename"; done
test -d "$APP_DIR/static"
test ! -e "$APP_DIR/.simple_network_dashboard.new"
'''
    )

    assert result.returncode == 0, result.stderr


def test_copy_replaces_leftover_staging_directory() -> None:
    result = _run_install(
        f'''\
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
chown() {{ :; }}
chmod() {{ :; }}
mkdir -p "$APP_DIR/.simple_network_dashboard.new"
printf stale > "$APP_DIR/.simple_network_dashboard.new/stale"
copy_application_files
test ! -e "$APP_DIR/.simple_network_dashboard.new"
test -f "$APP_DIR/{PACKAGE}/__main__.py"
test ! -e "$APP_DIR/{PACKAGE}/stale"
'''
    )

    assert result.returncode == 0, result.stderr


def test_copy_replaces_package_without_creating_or_touching_a_previous_copy() -> None:
    result = _run_install(
        f'''\
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
chown() {{ :; }}
chmod() {{ :; }}
mkdir -p "$APP_DIR/{PACKAGE}" "$APP_DIR/.simple_network_dashboard.previous"
printf stale > "$APP_DIR/{PACKAGE}/removed_module.py"
printf keep > "$APP_DIR/.simple_network_dashboard.previous/keep"
copy_application_files
test "$(cat "$APP_DIR/.simple_network_dashboard.previous/keep")" = keep
test ! -e "$APP_DIR/{PACKAGE}/removed_module.py"
test -f "$APP_DIR/{PACKAGE}/__main__.py"
'''
    )

    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# Update rollback and readiness
# ---------------------------------------------------------------------------

_UPDATE_TEMP = r'''
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
'''

_UPDATE_HARNESS = r'''
# Brief Windows file locks can block moves of freshly written folders.
# The installer runs on Linux. Use PATH so test mv functions can override this.
case "$OSTYPE" in
  msys*|cygwin*)
    mkdir "$tmp/mv-retry"
    cat > "$tmp/mv-retry/mv" <<'EOF'
#!/bin/bash
# Drop the shim's directory before invoking the next mv on PATH.
PATH=${PATH#*:}
for ((attempt = 1; attempt < 5; attempt++)); do
  mv "$@" && exit 0
  sleep 0.25
done
exec mv "$@"
EOF
    chmod +x "$tmp/mv-retry/mv"
    export PATH="$tmp/mv-retry:$PATH"
    ;;
esac

APP_DIR="$tmp/app"
UNIT_DEST="$tmp/unit/dashboard.service"
RESET_COMMAND="$tmp/sbin/snd-reset-password"
SERVICE_NAME=simple-network-dashboard
PORT=3001
PUBLIC_ORIGIN=https://dash.lan
DASHBOARD_WAS_ACTIVE=true
READY_TIMEOUT_SECONDS=1
READY_POLL_SECONDS=0
export PIP_RC=0
AUTH_RC=0
READY_RESULTS="0"
ROLLBACK="$APP_DIR.rollback"
OLD_UNIT='ExecStart=/x/python -m simple_network_dashboard --port 3005'
mkdir -p "$APP_DIR/@PACKAGE@" "$APP_DIR/venv/bin" "$tmp/unit" "$tmp/sbin"
printf old-package > "$APP_DIR/@PACKAGE@/old.py"
printf old-auth > "$APP_DIR/@PACKAGE@/auth.py"
printf old-venv > "$APP_DIR/venv/marker"
printf old-req > "$APP_DIR/requirements.txt"
printf old-reset > "$APP_DIR/snd-reset-password"
printf old-uninstall > "$APP_DIR/uninstall.sh"
printf old-reset > "$RESET_COMMAND"
printf '%s' "$OLD_UNIT" > "$UNIT_DEST"

install() {
  if [ -f "$ROLLBACK/restoring" ]; then
    printf '%s\n' "$*" >> "$tmp/restore-install.log"
  fi
  shift 4
  command install "$@"
}
chown() { printf 'chown %s\n' "$*" >> "$tmp/ownership.log"; }
chmod() { printf 'chmod %s\n' "$*" >> "$tmp/ownership.log"; }
mkdir() {
  printf 'mkdir %s\n' "$*" >> "$tmp/mkdir.log"
  # The requested mode is only logged: a real 0700 folder is unreadable to
  # a non-owner Windows test account.
  if [ "$1" = -m ]; then shift 2; fi
  command mkdir "$@"
}
systemctl() { printf 'systemctl %s\n' "$*" >> "$tmp/systemctl.log"; return 0; }
python3() {
  command mkdir -p "$3/bin" && printf new-venv > "$3/marker" || return 1
  printf '#!/bin/bash\nexit "$PIP_RC"\n' > "$3/bin/pip"
  printf '#!/bin/bash\nexit 0\n' > "$3/bin/python"
  command chmod +x "$3/bin/pip" "$3/bin/python"
}
initialize_authentication() { return "$AUTH_RC"; }
install_reset_command() { cp "$APP_DIR/snd-reset-password" "$RESET_COMMAND"; }
wait_for_dashboard_ready() {
  printf 'ready %s\n' "$*" >> "$tmp/ready.log"
  local n results
  n=$(wc -l < "$tmp/ready.log")
  results=($READY_RESULTS)
  return "${results[$((n - 1))]:-0}"
}

check() { "$@" || { echo "CHECK FAILED: $*" >&2; exit 90; }; }
check_not() { if "$@"; then echo "CHECK FAILED (unexpected success): $*" >&2; exit 91; fi; }
content_is() { [ "$(cat "$1")" = "$2" ]; }
run_update() {
  detect_existing_installation
  if prepare_application_update && update_application; then rc=0; else rc=$?; fi
}
check_restored_uninstall() {
  check test -f "$APP_DIR/uninstall.sh"
  check test ! -L "$APP_DIR/uninstall.sh"
  check cmp -s -- uninstall.sh "$APP_DIR/uninstall.sh"
  check grep -Fx -- "-o root -g root -m 0755 uninstall.sh $APP_DIR/uninstall.sh" "$tmp/restore-install.log"
}
check_old_install_back() {
  check content_is "$APP_DIR/@PACKAGE@/old.py" old-package
  check content_is "$APP_DIR/venv/marker" old-venv
  check test ! -e "$APP_DIR/@PACKAGE@/__main__.py"
  check content_is "$APP_DIR/requirements.txt" old-req
  check content_is "$APP_DIR/snd-reset-password" old-reset
  check content_is "$RESET_COMMAND" old-reset
  check content_is "$UNIT_DEST" "$OLD_UNIT"
  check grep -Fx "chown -hR root:root $APP_DIR" "$tmp/ownership.log"
  check grep -Fx "chmod -R go-w $APP_DIR" "$tmp/ownership.log"
}
'''.replace("@PACKAGE@", PACKAGE)


def _run_update(body: str, tmp_path: Path | None = None) -> subprocess.CompletedProcess[str]:
    if tmp_path is None:
        return _run_install(_UPDATE_TEMP + _UPDATE_HARNESS + body)
    setup = f"tmp={shlex.quote(tmp_path.as_posix())}\n" + r'''
case "$OSTYPE" in msys*|cygwin*) tmp=$(cygpath -u "$tmp") || exit 78 ;; esac
'''
    return _run_install(setup + _UPDATE_HARNESS + body)


_UPDATE_MOVE_STUB = r'''
command mkdir "$tmp/move-stub"
cat > "$tmp/move-stub/mv" <<'EOF'
#!/bin/bash
if [ ! -e "$MOVE_ATTEMPT_MARKER" ]; then
  touch "$MOVE_ATTEMPT_MARKER" || exit 78
  echo "first move attempt failed" >&2
  exit 42
fi
if [ "${MOVE_FAIL_ONCE:-0}" = 1 ]; then
  PATH=${PATH#*:}
  exec mv "$@"
fi
echo "later move attempt failed" >&2
exit 43
EOF
command chmod +x "$tmp/move-stub/mv"
export MOVE_ATTEMPT_MARKER="$tmp/move-attempted"
if [ -d "$tmp/mv-retry" ]; then
  export PATH="$tmp/mv-retry:$tmp/move-stub:${PATH#*:}"
else
  export PATH="$tmp/move-stub:$PATH"
fi
printf '%s\n' "$OSTYPE"
'''


def test_update_harness_retries_a_failed_move_on_windows_only() -> None:
    result = _run_update(
        _UPDATE_MOVE_STUB
        + r'''
export MOVE_FAIL_ONCE=1
mkdir "$APP_DIR/new"
printf staged > "$APP_DIR/new/marker"
mv -T -- "$APP_DIR/new" "$APP_DIR/installed"
check content_is "$APP_DIR/installed/marker" staged
'''
    )

    assert "first move attempt failed" in result.stderr
    if result.stdout.strip().startswith(("msys", "cygwin")):
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 42, result.stderr


def test_update_harness_move_failure_still_fails_after_retries() -> None:
    start = time.monotonic()
    result = _run_update(
        _UPDATE_MOVE_STUB
        + r'''
mkdir "$APP_DIR/new"
mv -T -- "$APP_DIR/new" "$APP_DIR/installed"
'''
    )
    elapsed = time.monotonic() - start

    if result.stdout.strip().startswith(("msys", "cygwin")):
        assert result.returncode == 43, result.stderr
        assert result.stderr.rstrip().endswith("later move attempt failed")
    else:
        assert result.returncode == 42, result.stderr
        assert result.stderr.strip() == "first move attempt failed"
    assert elapsed < 3, f"Move failure took {elapsed:.2f} seconds"


@pytest.mark.parametrize("symlink", [False, True])
def test_update_rollback_point_holds_whole_application_and_outside_files(symlink: bool) -> None:
    setup = r'''
printf target > "$tmp/target"
rm "$APP_DIR/uninstall.sh"
ln -s "$tmp/target" "$APP_DIR/uninstall.sh" || exit 77
[ -L "$APP_DIR/uninstall.sh" ] || exit 77
''' if symlink else ""
    result = _run_update(
        setup + r'''
printf planted > "$APP_DIR/planted"
detect_existing_installation
check test "$UPDATE_ELIGIBLE" = true
create_rollback_point
check test -f "$ROLLBACK/ready"
check content_is "$ROLLBACK/app/@PACKAGE@/old.py" old-package
check content_is "$ROLLBACK/app/venv/marker" old-venv
check content_is "$ROLLBACK/app/planted" planted
check test -e "$ROLLBACK/app/uninstall.sh"
check content_is "$ROLLBACK/app/requirements.txt" old-req
check content_is "$ROLLBACK/app/snd-reset-password" old-reset
check test -z "$(ls -A "$APP_DIR")"
check cmp -s -- "$ROLLBACK/files/reset-command" "$RESET_COMMAND"
check cmp -s -- "$ROLLBACK/files/unit" "$UNIT_DEST"
check test "$(ls "$ROLLBACK/files")" = "$(printf 'reset-command\nunit')"
check content_is "$ROLLBACK/port" 3005
check grep -qx 'unit present' "$ROLLBACK/manifest"
check grep -qx 'layout 3' "$ROLLBACK/manifest"
check grep -q -- "mkdir -m 0700 -- $ROLLBACK.discard\$" "$tmp/mkdir.log"
'''.replace("@PACKAGE@", PACKAGE) + ('\ncheck test -L "$ROLLBACK/app/uninstall.sh"\n' if symlink else "")
    )

    if result.returncode == 77:
        pytest.skip("Real symlink creation unavailable")
    assert result.returncode == 0, result.stdout + result.stderr


def test_rollback_point_build_failure_leaves_whole_application_in_place() -> None:
    result = _run_update(
        r'''
detect_existing_installation
mv() {
  if [ "${@: -2:1}" = "$APP_DIR" ]; then return 1; fi
  command mv "$@"
}
if create_rollback_point; then exit 10; fi
unset -f mv
check content_is "$APP_DIR/@PACKAGE@/old.py" old-package
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$ROLLBACK"
'''.replace("@PACKAGE@", PACKAGE)
    )

    assert result.returncode == 0, result.stderr
    assert "could not move the installed application" in result.stdout



def test_rollback_refuses_cross_filesystem_move() -> None:
    result = _run_update(r"""
stat() {
  if [ "$3" = "$APP_DIR" ]; then echo 1; else echo 2; fi
}
detect_existing_installation
if create_rollback_point; then exit 10; fi
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "could not confirm the installed application and rollback folder are on the same filesystem" in result.stdout


def test_pip_failure_restores_previous_package_and_venv() -> None:
    result = _run_update(
        r'''
PIP_RC=1
READY_RESULTS="0 0"
run_update
check test "$rc" -ne 0
check_old_install_back
check_restored_uninstall
check test ! -e "$ROLLBACK"
exit "$rc"
'''
    )

    assert result.returncode == 1, result.stderr
    assert "the dashboard's Python packages could not be installed" in result.stdout
    assert "The previous version is restored and running." in result.stdout


def test_auth_validation_failure_restores_previous_install() -> None:
    result = _run_update(
        r'''
AUTH_RC=1
run_update
check test "$rc" -ne 0
check_old_install_back
check test ! -e "$ROLLBACK"
exit "$rc"
'''
    )

    assert result.returncode == 1, result.stderr
    assert "The previous version is restored and running." in result.stdout


def test_start_failure_restores_previous_install() -> None:
    result = _run_update(
        r'''
READY_RESULTS="1 0"
run_update
check test "$rc" -ne 0
check_old_install_back
check test ! -e "$ROLLBACK"
exit "$rc"
'''
    )

    assert result.returncode == 1, result.stderr
    assert "did not become ready" in result.stdout
    assert "The previous version is restored and running." in result.stdout


def test_restored_version_not_responding_deletes_rollback_and_reports_it() -> None:
    result = _run_update(
        r'''
PIP_RC=1
READY_RESULTS="1"
run_update
check test "$rc" -ne 0
check test ! -e "$ROLLBACK"
check_old_install_back
exit "$rc"
'''
    )

    assert result.returncode == 1, result.stderr
    assert "The previous version was put back but is not responding." in result.stdout
    assert "Next step: sudo journalctl -u simple-network-dashboard -n 50" in result.stdout


@pytest.mark.parametrize(
    ("auth_file", "expected_path"),
    [("@PACKAGE@/auth.py", "/login"), ("auth.py", "/login"), (None, "/")],
)
def test_restored_version_is_checked_on_a_page_it_has(auth_file: str | None, expected_path: str) -> None:
    setup = 'rm -- "$APP_DIR/@PACKAGE@/auth.py"\n'
    if auth_file:
        setup += f'printf old-auth > "$APP_DIR/{auth_file}"\n'
    result = _run_update(
        (setup + r'''
PIP_RC=1
run_update
check test "$rc" -ne 0
check_old_install_back
check test "$(tail -n 1 "$tmp/ready.log")" = "ready 3005 @EXPECTED@"
exit "$rc"
''').replace("@PACKAGE@", PACKAGE).replace("@EXPECTED@", expected_path)
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "The previous version is restored and running." in result.stdout


def test_restore_recreates_original_absence_of_small_file() -> None:
    result = _run_update(
        r'''
rm -f -- "$APP_DIR/uninstall.sh"
PIP_RC=1
run_update
check test "$rc" -ne 0
check_restored_uninstall
check test ! -e "$ROLLBACK"
exit "$rc"
'''
    )

    assert result.returncode == 1, result.stderr
    assert "The previous version is restored and running." in result.stdout


def test_rollback_manifest_records_absent_small_file() -> None:
    result = _run_update(
        r'''
rm -f -- "$UNIT_DEST"
detect_existing_installation
create_rollback_point
check grep -qx 'unit absent' "$ROLLBACK/manifest"
check test ! -e "$ROLLBACK/files/unit"
check content_is "$ROLLBACK/port" ""
'''
    )

    assert result.returncode == 0, result.stderr


def test_restore_restores_both_reset_command_copies() -> None:
    result = _run_update(
        r'''
printf old-wrapper > "$APP_DIR/snd-reset-password"
printf old-wrapper > "$RESET_COMMAND"
AUTH_RC=1
run_update
check test "$rc" -ne 0
check content_is "$APP_DIR/snd-reset-password" old-wrapper
check content_is "$RESET_COMMAND" old-wrapper
check cmp -s -- "$APP_DIR/snd-reset-password" "$RESET_COMMAND"
'''
    )

    assert result.returncode == 0, result.stderr


def test_restore_replaces_reset_wrapper_with_trusted_command() -> None:
    result = _run_update(r'''
cp snd-reset-password "$RESET_COMMAND"
printf '\n# Previous release\n' >> "$RESET_COMMAND"
cp "$RESET_COMMAND" "$tmp/expected-reset"
printf edited-wrapper > "$APP_DIR/snd-reset-password"
stat() {
  if [ "$2" = '%u:%g:%a' ]; then
    echo 0:0:755
  else
    command stat "$@"
  fi
}
PIP_RC=1
run_update
check test "$rc" -eq 1
check test ! -e "$ROLLBACK"
check cmp -s -- "$APP_DIR/snd-reset-password" "$RESET_COMMAND"
check cmp -s -- "$tmp/expected-reset" "$RESET_COMMAND"
check grep -Fx -- "-o root -g root -m 0755 $RESET_COMMAND $APP_DIR/snd-reset-password" "$tmp/restore-install.log"
check verify_reset_command_destination
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version is restored and running." in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="Real symlink creation requires privileges on Windows")
def test_restore_replaces_symlinked_uninstall() -> None:
    result = _run_update(r'''
printf outside > "$tmp/target"
rm -f -- "$APP_DIR/uninstall.sh"
ln -s "$tmp/target" "$APP_DIR/uninstall.sh" || exit 77
[ -L "$APP_DIR/uninstall.sh" ] || exit 77
PIP_RC=1
run_update
check test "$rc" -eq 1
check test ! -e "$ROLLBACK"
check_restored_uninstall
check content_is "$tmp/target" outside
''')
    if result.returncode == 77:
        pytest.skip("Real symlink creation unavailable")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version is restored and running." in result.stdout


def test_restore_replaces_edited_regular_uninstall() -> None:
    result = _run_update(r'''
printf edited-uninstall > "$APP_DIR/uninstall.sh"
PIP_RC=1
run_update
check test "$rc" -eq 1
check test ! -e "$ROLLBACK"
check_restored_uninstall
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version is restored and running." in result.stdout


def test_restore_leaves_wrapper_when_reset_command_was_absent() -> None:
    result = _run_update(r'''
rm -f -- "$RESET_COMMAND"
printf old-wrapper > "$APP_DIR/snd-reset-password"
READY_RESULTS="1 0"
run_update
check test "$rc" -eq 1
check test ! -e "$ROLLBACK"
check test ! -e "$RESET_COMMAND"
check content_is "$APP_DIR/snd-reset-password" old-wrapper
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version is restored and running." in result.stdout


@pytest.mark.parametrize("app_moved_back", [False, True], ids=["saved-app", "moved-back"])
def test_resume_replaces_untrusted_restored_scripts(app_moved_back: bool) -> None:
    move_back = r'''
touch "$ROLLBACK/restoring"
remove_checked_directory "$APP_DIR"
mv -T "$ROLLBACK/app" "$APP_DIR"
''' if app_moved_back else ""
    result = _run_update(r'''
printf edited-wrapper > "$APP_DIR/snd-reset-password"
printf edited-uninstall > "$APP_DIR/uninstall.sh"
run_update
check test "$rc" -eq 0
''' + move_back + r'''
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check test ! -e "$ROLLBACK"
check content_is "$RESET_COMMAND" old-reset
check cmp -s -- "$RESET_COMMAND" "$APP_DIR/snd-reset-password"
check_restored_uninstall
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version was put back after an unfinished update." in result.stdout


@pytest.mark.parametrize("script", ["snd-reset-password", "uninstall.sh"])
def test_restore_script_install_failure_keeps_rollback_for_retry(script: str) -> None:
    result = _run_update('SCRIPT=' + script + r'''
install() {
  if [ -f "$ROLLBACK/restoring" ] && [ "${@: -1}" = "$APP_DIR/$SCRIPT" ]; then
    return 1
  fi
  shift 4
  command install "$@"
}
PIP_RC=1
run_update
check test "$rc" -eq 1
check test -f "$ROLLBACK/restoring"
check test ! -e "$ROLLBACK/app"
check_not grep -q '^systemctl start ' "$tmp/systemctl.log"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Next step: run the installer again" in result.stdout


@pytest.mark.parametrize("script", ["snd-reset-password", "uninstall.sh"])
def test_restore_refuses_script_directory(script: str) -> None:
    result = _run_update('SCRIPT=' + script + r'''
rm -f -- "$APP_DIR/$SCRIPT"
mkdir "$APP_DIR/$SCRIPT"
printf keep > "$APP_DIR/$SCRIPT/marker"
PIP_RC=1
run_update
check test "$rc" -eq 1
check test -f "$ROLLBACK/restoring"
check content_is "$APP_DIR/$SCRIPT/marker" keep
check_not grep -q '^systemctl start ' "$tmp/systemctl.log"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Next step: run the installer again" in result.stdout


def test_restore_probes_previous_port() -> None:
    result = _run_update(
        r'''
PORT=3999
READY_RESULTS="1 0"
run_update
check test "$rc" -ne 0
check test "$(cat "$tmp/ready.log")" = "ready 3999
ready 3005 /login"
'''
    )

    assert result.returncode == 0, result.stderr


def test_restore_resets_failed_state_before_start() -> None:
    result = _run_update(
        r'''
PIP_RC=1
run_update
check test "$rc" -ne 0
check test "$(cat "$tmp/systemctl.log")" = "systemctl stop simple-network-dashboard
systemctl daemon-reload
systemctl reset-failed simple-network-dashboard
systemctl start simple-network-dashboard"
'''
    )

    assert result.returncode == 0, result.stderr


def test_restore_leaves_service_stopped_when_it_was_not_active() -> None:
    result = _run_update(
        r'''
DASHBOARD_WAS_ACTIVE=false
PIP_RC=1
run_update
check test "$rc" -ne 0
check_old_install_back
check test ! -e "$ROLLBACK"
check test ! -e "$tmp/ready.log"
check_not grep -q 'systemctl start' "$tmp/systemctl.log"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "left stopped, as it was before" in result.stdout


def test_legacy_flat_layout_update_restores_without_a_package_folder() -> None:
    result = _run_update(
        r'''
rm -r -- "$APP_DIR/@PACKAGE@"
printf legacy > "$APP_DIR/main.py"
detect_existing_installation
check test "$UPDATE_ELIGIBLE" = true
PIP_RC=1
run_update
check test "$rc" -ne 0
check test ! -e "$APP_DIR/@PACKAGE@"
check content_is "$APP_DIR/main.py" legacy
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$ROLLBACK"
'''.replace("@PACKAGE@", PACKAGE)
    )

    assert result.returncode == 0, result.stderr


def test_leftover_rollback_folder_refuses_before_stopping_service() -> None:
    result = _run_update(
        r'''
command mkdir -p "$ROLLBACK"
printf keep > "$ROLLBACK/saved"
if resume_leftover_rollback_folder; then exit 10; fi
check content_is "$ROLLBACK/saved" keep
check test ! -e "$tmp/systemctl.log"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "a previous update did not finish" in result.stdout
    assert "saved" in result.stdout
    assert "Do not delete it" in result.stdout
    assert "sudo rm" not in result.stdout

    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    main_body = installer[installer.index("\nmain() {"):]
    leftover = main_body.index("if ! resume_leftover_rollback_folder; then")
    assert leftover < main_body.index("if ! preflight_https; then")
    assert leftover < main_body.index('systemctl stop "$SERVICE_NAME"')


@pytest.mark.parametrize(
    ("package_state", "saved", "complete"),
    [
        ("present", ("venv", "simple_network_dashboard"), True),
        ("absent", ("venv",), True),
        ("present", ("venv",), False),
        ("present", ("simple_network_dashboard",), False),
        ("present", (), False),
    ],
    ids=["both", "flat-layout", "package-put-back", "venv-not-moved", "nothing-moved"],
)
def test_older_folder_prints_restore_commands_only_when_complete(
    package_state: str, saved: tuple[str, ...], complete: bool
) -> None:
    folders = "\n".join(
        f'command mkdir "$ROLLBACK/{name}"\nprintf saved > "$ROLLBACK/{name}/marker"' for name in saved
    )
    checks = "\n".join(f'check content_is "$ROLLBACK/{name}/marker" saved' for name in saved)
    result = _run_update(
        f'''
command mkdir "$ROLLBACK"
printf 'package {package_state}\\n' > "$ROLLBACK/manifest"
{folders}
if resume_leftover_rollback_folder; then exit 10; fi
{checks}
check test -f "$ROLLBACK/manifest"
check content_is "$APP_DIR/venv/marker" old-venv
check content_is "$APP_DIR/{PACKAGE}/old.py" old-package
check test ! -e "$tmp/systemctl.log"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert ("sudo rm" in result.stdout) is complete
    assert ("Do not delete it" in result.stdout) is not complete


# Runs the installer's leftover checks after a cut-off. Exit 10 means they
# returned to the install instead of refusing or restoring.
_RUN_LEFTOVER_CHECKS = r'''
: > "$tmp/systemctl.log"
if (remove_discarded_rollback_folder && resume_leftover_rollback_folder && exit 10); then rc=0; else rc=$?; fi
'''


@pytest.mark.parametrize(
    ("cut_off", "left_at"),
    [
        ('printf() { if [ "$1" = "layout 3\\n" ]; then exit 77; fi; builtin printf "$@"; }', "$ROLLBACK.discard"),
        ('mv() { if [ "${@: -1}" = "$ROLLBACK" ]; then exit 77; fi; command mv "$@"; }', "$ROLLBACK.discard"),
        ('mv() { if [ "${@: -1}" = "$ROLLBACK/app" ]; then exit 77; fi; command mv "$@"; }', "$ROLLBACK"),
    ],
    ids=["before-layout-line", "before-rename", "after-rename"],
)
def test_cut_off_before_the_application_move_does_not_block_the_next_run(cut_off: str, left_at: str) -> None:
    result = _run_update(cut_off + r'''
if (create_rollback_point); then cut_rc=0; else cut_rc=$?; fi
unset -f printf mv
check test "$cut_rc" -eq 77
check test -d "@LEFT@"
'''.replace("@LEFT@", left_at) + _RUN_LEFTOVER_CHECKS + r'''
check test "$rc" -eq 10
check test ! -e "$ROLLBACK"
check test ! -e "$ROLLBACK.discard"
check content_is "$APP_DIR/@PACKAGE@/old.py" old-package
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -s "$tmp/systemctl.log"
'''.replace("@PACKAGE@", PACKAGE))

    assert result.returncode == 0, result.stdout + result.stderr


def test_cut_off_after_the_application_move_restores_the_old_version() -> None:
    result = _run_update(r'''
sync() { if [ -d "$ROLLBACK/app" ]; then exit 77; fi; }
if (create_rollback_point); then cut_rc=0; else cut_rc=$?; fi
unset -f sync
check test "$cut_rc" -eq 77
check test ! -e "$APP_DIR"
''' + _RUN_LEFTOVER_CHECKS + r'''
check test "$rc" -eq 0
check_old_install_back
check test ! -e "$ROLLBACK"
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version was put back after an unfinished update" in result.stdout


@pytest.mark.parametrize(
    "failure",
    [
        'sync() { case "$*" in *.discard) return 1 ;; esac; }',
        'mv() { if [ "${@: -1}" = "$ROLLBACK" ]; then return 1; fi; command mv "$@"; }',
        'sync() { case "$*" in *.rollback) return 1 ;; esac; }',
    ],
    ids=["first-flush", "rename", "flush-after-rename"],
)
def test_failure_before_the_application_move_leaves_it_in_place(failure: str) -> None:
    result = _run_update(failure + r'''
run_update
check test "$rc" -ne 0
check content_is "$APP_DIR/@PACKAGE@/old.py" old-package
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$ROLLBACK"
check test ! -e "$ROLLBACK.discard"
check content_is "$tmp/systemctl.log" "systemctl start $SERVICE_NAME"
'''.replace("@PACKAGE@", PACKAGE))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Nothing was changed." in result.stdout
    assert "The dashboard service was started again." in result.stdout


def test_failed_flush_after_the_application_move_restores_the_old_version() -> None:
    result = _run_update(r'''
sync() { if [ "$1" = -f ] && [ -d "$ROLLBACK/app" ]; then return 1; fi; }
run_update
check test "$rc" -ne 0
check_old_install_back
check test ! -e "$ROLLBACK"
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the move of the old application could not be flushed to disk" in result.stdout


def test_rollback_point_is_flushed_around_the_rename_and_the_move() -> None:
    result = _run_update(r'''
sync() { echo "sync $*" >> "$tmp/order.log"; }
mv() { echo "mv ${*: -2}" >> "$tmp/order.log"; command mv "$@"; }
create_rollback_point
unset -f sync mv
check content_is "$tmp/order.log" "sync -f -- $ROLLBACK.discard
mv $ROLLBACK.discard $ROLLBACK
sync -f -- $ROLLBACK
mv $APP_DIR $ROLLBACK/app
sync -f -- $ROLLBACK"
''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_low_disk_space_refuses_before_stopping_service() -> None:
    result = _run_update(
        r'''
df() { printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 9000000 1 %s 1%% /\n' "$FREE_KB"; }
FREE_KB=280000
if check_disk_space_for_update 50000; then exit 10; fi
check test ! -e "$tmp/systemctl.log"
FREE_KB=5000000
check check_disk_space_for_update 50000
'''
    )

    assert result.returncode == 0, result.stderr
    assert "not enough free disk space" in result.stdout

    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    main_body = installer[installer.index("\nmain() {"):]
    assert main_body.index("preflight_python_environment") < main_body.index('systemctl stop "$SERVICE_NAME"')


_READINESS_STUBS = r'''
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
SERVICE_NAME=simple-network-dashboard
# Bash counts whole seconds, so a limit of 1 can be almost no real time. Only
# a test that expects the timeout lowers this.
READY_TIMEOUT_SECONDS=10
READY_POLL_SECONDS=0
probe_n=0
dashboard_probe() { local rc="${PROBE_RC[$probe_n]:-1}"; probe_n=$((probe_n + 1)); return "$rc"; }
systemctl() {
  case "$1" in
    show)
      echo x >> "$tmp/show.log"
      local n
      n=$(wc -l < "$tmp/show.log")
      if [ "$n" -ge "$RESTART_CHANGES_AT" ]; then echo 2; else echo 0; fi
      ;;
    is-active) return "${ACTIVE_RC:-0}" ;;
  esac
  return 0
}
RESTART_CHANGES_AT=99
'''


def test_readiness_accepts_a_steady_service() -> None:
    result = _run_install(
        _READINESS_STUBS
        + r'''
PROBE_RC=(0 0 0 0)
wait_for_dashboard_ready 3000
test "$probe_n" -eq 4
'''
    )

    assert result.returncode == 0, result.stderr


def test_readiness_rejects_restart_count_change() -> None:
    result = _run_install(
        _READINESS_STUBS
        + r'''
PROBE_RC=(0 0 0 0)
RESTART_CHANGES_AT=2
if wait_for_dashboard_ready 3000; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert "restarted while it was being checked" in result.stdout


def test_readiness_rejects_a_service_that_is_not_active_at_the_end() -> None:
    result = _run_install(
        _READINESS_STUBS
        + r'''
PROBE_RC=(0 0 0 0)
ACTIVE_RC=3
if wait_for_dashboard_ready 3000; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert "is not running" in result.stdout


def test_readiness_requires_consecutive_successes() -> None:
    result = _run_install(
        _READINESS_STUBS
        + r'''
PROBE_RC=(0 0 1 0 0 0 0)
wait_for_dashboard_ready 3000
test "$probe_n" -eq 7
READY_TIMEOUT_SECONDS=1
probe_n=0
PROBE_RC=(0 0 0 1 0 0 0 1 0 0 0 1)
if wait_for_dashboard_ready 3000; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert "did not answer steadily" in result.stdout


def test_readiness_probes_the_page_it_is_given() -> None:
    result = _run_install(
        _READINESS_STUBS
        + r'''
dashboard_probe() { printf '%s\n' "$*" >> "$tmp/probe.log"; return 1; }
READY_TIMEOUT_SECONDS=0
if wait_for_dashboard_ready 3000 /; then exit 10; fi
test "$(sort -u "$tmp/probe.log")" = "3000 /"
rm "$tmp/probe.log"
if wait_for_dashboard_ready 3000; then exit 11; fi
test "$(sort -u "$tmp/probe.log")" = "3000 /login"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "did not answer steadily on http://127.0.0.1:3000/ within" in result.stdout
    assert "did not answer steadily on http://127.0.0.1:3000/login within" in result.stdout


def test_readiness_refuses_an_unknown_port() -> None:
    result = _run_install(
        _READINESS_STUBS
        + r'''
PROBE_RC=(0 0 0 0)
if wait_for_dashboard_ready ""; then exit 10; fi
test "$probe_n" -eq 0
'''
    )

    assert result.returncode == 0, result.stderr


def _serve(status: int, location: str | None = None) -> http.server.ThreadingHTTPServer:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server naming
            self.send_response(status)
            if location is not None:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize(
    ("status", "location", "expected"), [(200, None, 0), (302, "/elsewhere", 1), (500, None, 1)]
)
def test_readiness_probe_accepts_only_a_direct_200(
    tmp_path: Path, status: int, location: str | None, expected: int
) -> None:
    server = _serve(status, location)
    try:
        port = server.server_address[1]
        result = _run_install(
            f'APP_DIR="{tmp_path / "app"}"\n'
            f'python3() {{ "{Path(sys.executable).as_posix()}" "$@"; }}\n'
            "READY_REQUEST_TIMEOUT_SECONDS=2\n"
            f"if dashboard_probe {port}; then echo accepted; else echo rejected; fi\n"
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ("accepted" if expected == 0 else "rejected")


def test_fresh_install_failure_keeps_report_and_exit() -> None:
    result = _run_update(
        r'''
rm -r -- "$APP_DIR" "$UNIT_DEST"
command mkdir -p "$APP_DIR"
DASHBOARD_WAS_ACTIVE=false
PIP_RC=1
run_update
check test "$rc" -ne 0
check test "$UPDATE_ELIGIBLE" = false
check test ! -e "$ROLLBACK"
check_not grep -q rollback "$tmp/mkdir.log"
check test ! -e "$tmp/systemctl.log"
exit "$rc"
'''
    )

    assert result.returncode == 1, result.stderr
    assert "the dashboard's Python packages could not be installed" in result.stdout
    assert "The update failed:" not in result.stdout


def test_successful_update_keeps_saved_whole_app_after_readiness() -> None:
    result = _run_update(
        r"""
printf legacy > "$APP_DIR/main.py"
READY_RESULTS="0"
run_update
check test "$rc" -eq 0
check test -d "$ROLLBACK"
check test -f "$ROLLBACK/ready"
check content_is "$APP_DIR/venv/marker" new-venv
check test -f "$APP_DIR/@PACKAGE@/__main__.py"
check grep -q -- "--port 3001" "$UNIT_DEST"
check test "$(cat "$tmp/ready.log")" = "ready 3001"
check test -f "$ROLLBACK/app/main.py"
check test ! -e "$APP_DIR/main.py"
""".replace("@PACKAGE@", PACKAGE)
    )

    assert result.returncode == 0, result.stderr


def _installer_text() -> str:
    return (ROOT / "install.sh").read_text(encoding="utf-8").replace("\r\n", "\n")


def _main_tail() -> str:
    """The part of main() that runs after the update, as a shell function."""
    installer = _installer_text()
    main_body = installer[installer.index("\nmain() {"):]
    start = main_body.index("if ! publish_dashboard_endpoint; then")
    end = main_body.index('echo ""\necho "Simple Network Dashboard is running."')
    return "main_tail() {\n" + main_body[start:end] + "\n}\n"


_LATE_STUBS = r"""
CADDY_RC=0
CERT_RC=0
SNAPSHOT_RC=0
UFW_RC=0
CADDY_DISCARD_RC=0
write_caddy_proxy_config() { echo caddy-write >> "$tmp/late.log"; return "$CADDY_RC"; }
export_caddy_root_certificate() { echo cert-export >> "$tmp/late.log"; return "$CERT_RC"; }
snapshot_dashboard_ufw_rules() { echo ufw-snapshot >> "$tmp/late.log"; return "$SNAPSHOT_RC"; }
configure_ufw_https() { echo ufw-configure >> "$tmp/late.log"; return "$UFW_RC"; }
undo_dashboard_ufw_change() { echo ufw-undo >> "$tmp/late.log"; }
rollback_caddy_proxy_config() { echo caddy-rollback >> "$tmp/late.log"; }
discard_caddy_proxy_rollback() {
  if [ -f "$ROLLBACK/landed" ]; then echo landed >> "$tmp/late.log"; fi
  if [ -e "$ROLLBACK" ]; then echo caddy-discard >> "$tmp/late.log"; else echo caddy-discard-after-rollback-point >> "$tmp/late.log"; fi
  return "$CADDY_DISCARD_RC"
}
"""


@pytest.mark.parametrize(
    ("failing", "expected_log"),
    [
        ("CADDY_RC", ["caddy-write"]),
        ("CERT_RC", ["caddy-write", "cert-export", "caddy-rollback"]),
        ("SNAPSHOT_RC", ["caddy-write", "cert-export", "ufw-snapshot", "caddy-rollback"]),
        ("UFW_RC", ["caddy-write", "cert-export", "ufw-snapshot", "ufw-configure", "ufw-undo", "caddy-rollback"]),
    ],
)
def test_late_step_failure_in_an_update_restores_the_previous_version(
    failing: str, expected_log: list[str]
) -> None:
    result = _run_update(
        _LATE_STUBS
        + _main_tail()
        + f"""
{failing}=1
READY_RESULTS="0 0"
run_update
check test "$rc" -eq 0
check test -d "$ROLLBACK"
check content_is "$APP_DIR/venv/marker" new-venv
if ( main_tail ); then late_rc=0; else late_rc=$?; fi
check test "$late_rc" -eq 1
check_old_install_back
check test ! -e "$ROLLBACK"
check test "$(cat "$tmp/ready.log")" = "ready 3001
ready 3005 /login"
check test "$(cat "$tmp/late.log")" = "{chr(10).join(expected_log)}"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "The previous version is restored and running." in result.stdout
    causes = {
        "CADDY_RC": "the dashboard proxy configuration could not be published",
        "CERT_RC": "Caddy root certificate export failed",
        "SNAPSHOT_RC": "the dashboard firewall rules could not be read",
        "UFW_RC": "the dashboard firewall rules could not be configured",
    }
    assert "The update failed: " + causes[failing] in result.stdout
    assert "Next step: fix the problem above and run the installer again." in result.stdout


def test_late_step_failure_in_a_fresh_install_only_rolls_back_caddy() -> None:
    result = _run_update(
        _LATE_STUBS
        + _main_tail()
        + r"""
rm -r -- "$APP_DIR" "$UNIT_DEST"
command mkdir -p "$APP_DIR"
DASHBOARD_WAS_ACTIVE=false
UFW_RC=1
run_update
check test "$rc" -eq 0
check test "$UPDATE_ELIGIBLE" = false
if ( main_tail ); then late_rc=0; else late_rc=$?; fi
check test "$late_rc" -eq 1
check test ! -e "$ROLLBACK"
check_not grep -q 'reset-failed' "$tmp/systemctl.log"
check test "$(cat "$tmp/late.log")" = "caddy-write
cert-export
ufw-snapshot
ufw-configure
ufw-undo
caddy-rollback"
check content_is "$APP_DIR/venv/marker" new-venv
"""
    )

    assert result.returncode == 0, result.stderr
    assert "The update failed:" not in result.stdout


def test_successful_update_marks_landed_and_discards_saved_whole_app() -> None:
    result = _run_update(
        _LATE_STUBS
        + _main_tail()
        + r"""
printf legacy > "$APP_DIR/main.py"
printf planted > "$APP_DIR/planted"
printf planted > "$APP_DIR/simple_network_dashboard/json.py"
run_update
check test "$rc" -eq 0
check test -d "$ROLLBACK"
check test -f "$ROLLBACK/app/main.py"
check test ! -e "$APP_DIR/main.py"
if ( main_tail ); then late_rc=0; else late_rc=$?; fi
check test "$late_rc" -eq 0
check test ! -e "$ROLLBACK"
check test ! -e "$APP_DIR/planted"
check test ! -e "$APP_DIR/simple_network_dashboard/json.py"
check test "$(cat "$tmp/late.log")" = "caddy-write
cert-export
ufw-snapshot
ufw-configure
landed
caddy-discard"
check content_is "$APP_DIR/venv/marker" new-venv
check_not grep -q 'reset-failed' "$tmp/systemctl.log"
"""
    )

    assert result.returncode == 0, result.stderr



def test_landed_marker_write_failure_restores_application_and_endpoint() -> None:
    result = _run_update(
        _LATE_STUBS + _main_tail() + r"""
configure_ufw_https() {
  echo ufw-configure >> "$tmp/late.log"
  command mkdir "$ROLLBACK/landed"
}
run_update
check test "$rc" -eq 0
if (main_tail); then exit 10; else late_rc=$?; fi
check test "$late_rc" -eq 1
check_old_install_back
check test ! -e "$ROLLBACK"
check test "$(cat "$tmp/late.log")" = "caddy-write
cert-export
ufw-snapshot
ufw-configure
ufw-undo
caddy-rollback"
"""
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The update failed: the finished update could not be recorded." in result.stdout


def test_cleanup_failure_after_a_working_update_exits_without_restoring() -> None:
    result = _run_update(
        _LATE_STUBS
        + _main_tail()
        + r"""
CADDY_DISCARD_RC=1
run_update
check test "$rc" -eq 0
if ( main_tail ); then late_rc=0; else late_rc=$?; fi
check test "$late_rc" -eq 1
check content_is "$APP_DIR/venv/marker" new-venv
check test ! -e "$ROLLBACK"
check_not grep -q 'reset-failed' "$tmp/systemctl.log"
check grep -qx landed "$tmp/late.log"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "Error: could not remove temporary Caddy rollback files." in result.stdout


@pytest.mark.parametrize("removable", [True, False], ids=["removed", "removal-fails"])
def test_landed_flush_failure_respects_marker_removal(tmp_path: Path, removable: bool) -> None:
    result = _run_update(_LATE_STUBS + _main_tail() + f"removable={str(removable).lower()}\n" + r'''
run_update
check test "$rc" -eq 0
cp -R -- "$APP_DIR" "$tmp/live-copy"
cp -R -- "$ROLLBACK/app" "$tmp/saved-copy"
cp -- "$UNIT_DEST" "$tmp/unit-copy"
: > "$tmp/systemctl.log"
flush_filesystem() {
  if [ "$*" = "$ROLLBACK/landed" ]; then
    check test -f "$ROLLBACK/landed"
    return 1
  fi
}
rm() {
  if [ "${@: -1}" = "$ROLLBACK/landed" ] && [ "$removable" = false ]; then return 1; fi
  command rm "$@"
}
mv() {
  if [ "${@: -2:1}" = "$ROLLBACK/app" ]; then check test ! -e "$ROLLBACK/landed"; fi
  command mv "$@"
}
if (main_tail); then rc=0; else rc=$?; fi
check test "$rc" -eq 1
if [ "$removable" = true ]; then
  check_old_install_back
  check test ! -e "$ROLLBACK"
else
  check diff -r -- "$tmp/live-copy" "$APP_DIR"
  check diff -r -- "$tmp/saved-copy" "$ROLLBACK/app"
  check cmp -- "$tmp/unit-copy" "$UNIT_DEST"
  check test -f "$ROLLBACK/landed"
  check test ! -e "$ROLLBACK/restoring"
  check test ! -s "$tmp/systemctl.log"
  check_not grep -Eq '^(ufw-undo|caddy-rollback)$' "$tmp/late.log"
fi
''', tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    if not removable:
        assert "installed and running but could not be confirmed on disk" in result.stdout


def test_main_flow_orders_publication_and_cleanup_after_the_update() -> None:
    installer = _installer_text()

    apply_new_version = installer[installer.index("apply_new_version() {"):installer.index("update_application() {")]
    unit_write = apply_new_version.index("if ! write_service_unit; then")
    reload = apply_new_version.index("systemctl daemon-reload", unit_write)
    enable = apply_new_version.index('systemctl enable "$SERVICE_NAME"', reload)
    start = apply_new_version.index("if ! start_dashboard_backend; then", enable)
    assert unit_write < reload < enable < start

    update_application = installer[installer.index("update_application() {"):installer.index("publish_dashboard_endpoint() {")]
    assert "discard_rollback_point" not in update_application

    publish = installer[installer.index("publish_dashboard_endpoint() {"):installer.index("\nmain() {")]
    assert (
        publish.index("write_caddy_proxy_config")
        < publish.index("export_caddy_root_certificate")
        < publish.index("snapshot_dashboard_ufw_rules")
        < publish.index("configure_ufw_https")
    )

    main_body = installer[installer.index("\nmain() {"):]
    update = main_body.index("if ! update_application; then")
    publish_call = main_body.index("if ! publish_dashboard_endpoint; then")
    restore = main_body.index("restore_after_failed_update", publish_call)
    caddy_discard = main_body.index("if ! discard_caddy_proxy_rollback; then")
    rollback_discard = main_body.index("if ! discard_rollback_point; then")
    landed = main_body.index('/landed"')
    assert update < publish_call < restore < landed < caddy_discard < rollback_discard


def test_main_flow_restores_previous_version_when_a_step_fails() -> None:
    installer = _installer_text()
    apply_new_version = installer[installer.index("apply_new_version() {"):installer.index("update_application() {")]

    for command, error in (
        ("copy_application_files", "Error: application files could not be copied."),
        ('python3 -m venv "$APP_DIR/venv"', "Error: the Python virtual environment could not be created."),
        ('"$APP_DIR/venv/bin/pip" install', "Error: the dashboard's Python packages could not be installed."),
        ('"$APP_DIR/venv/bin/python" -m compileall', "Error: the dashboard's Python package could not be precompiled."),
        ("initialize_authentication", None),
        ("install_reset_command", "Error: dashboard password-reset command installation failed."),
        ("write_service_unit", "Error: the systemd service file could not be written."),
        ("systemctl daemon-reload", "Error: systemd could not reload the service definition."),
        ('systemctl enable "$SERVICE_NAME"', "Error: the dashboard service could not be enabled."),
        ("start_dashboard_backend", None),
    ):
        step = apply_new_version.index(f"if ! {command}")
        block = apply_new_version[step:apply_new_version.index("\n    fi\n", step)]
        assert "return 1" in block, command
        if error is not None:
            assert error in block, command

    update_application = installer[installer.index("update_application() {"):installer.index("publish_dashboard_endpoint() {")]
    failure = update_application.index("if ! apply_new_version; then")
    assert "restore_after_failed_update" in update_application[failure:update_application.index("return 1", failure)]

    main_body = installer[installer.index("\nmain() {"):]
    publish_call = main_body.index("if ! publish_dashboard_endpoint; then")
    block = main_body[publish_call:main_body.index("\nfi\n", publish_call)]
    assert "restore_after_failed_update" in block
    assert "exit 1" in block



# Whole-directory update and interrupted update recovery.

_MAIN_PREFLIGHT_STUBS = r"""
take_setup_lock() { :; }
eval "$(declare -f main | sed 's/"$EUID" -ne 0/0 -ne 0/')"
SUDO_USER=deploy
parse_install_arguments() { :; }
verify_reset_command_destination() { :; }
preflight_https() { HTTPS_HOST=dash.lan; HTTPS_PORT=443; }
install_caddy_if_fresh() { :; }
verify_caddy_persistent_storage() { :; }
select_backend_port() { :; }
check_python_version() { :; }
classify_account_state() { ACCOUNT_STATE=managed-update; }
groups() { echo deploy; }
repair_runtime_storage() { :; }
mktemp() {
  if [ "$*" = '-d /var/lib/.snd-update.XXXXXX' ]; then
    command mktemp -d "$tmp/preflight.XXXXXX"
  else
    command mktemp "$@"
  fi
}
df() { printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 9000000 1 5000000 1%% /\n'; }
python3() {
  if [ "$1" = -c ]; then return 0; fi
  command mkdir -p "$3/bin" && printf new-venv > "$3/marker" || return 1
  local rc="$PIP_RC"
  if [[ "$3" == "$tmp"/preflight.* ]]; then
    rc="$PREFLIGHT_RC"
    printf '%s\n' "$3" > "$tmp/preflight-venv"
  fi
  printf '#!/bin/bash\nprintf "%%s\\n" "$*" >> %q\nexit %s\n' "$tmp/pip.log" "$rc" > "$3/bin/pip"
  printf '#!/bin/bash\nexit 0\n' > "$3/bin/python"
  command chmod +x "$3/bin/pip" "$3/bin/python"
}
PREFLIGHT_RC=0
"""


def test_preflight_pip_failure_leaves_running_application_untouched() -> None:
    result = _run_update(
        _MAIN_PREFLIGHT_STUBS + r"""
PREFLIGHT_RC=1
if (main); then exit 10; else rc=$?; fi
check test "$rc" -eq 1
check content_is "$APP_DIR/simple_network_dashboard/old.py" old-package
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$ROLLBACK"
check_not grep -q 'systemctl stop' "$tmp/systemctl.log"
check test ! -d "$(dirname "$(cat "$tmp/preflight-venv")")"
check grep -Fx 'install --require-hashes -r requirements.txt --quiet --no-cache-dir' "$tmp/pip.log"
exit "$rc"
"""
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Nothing was changed. The dashboard is still running." in result.stdout


@pytest.mark.parametrize("later_failure", [False, True])
def test_preflight_folder_removed_after_update(later_failure: bool) -> None:
    result = _run_update(
        _MAIN_PREFLIGHT_STUBS + _LATE_STUBS + f"""
PIP_RC={int(later_failure)}
if (main); then rc=0; else rc=$?; fi
check test "$rc" -eq {int(later_failure)}
check test ! -d "$(dirname "$(cat "$tmp/preflight-venv")")"
check grep -Fx 'install --require-hashes -r requirements.txt --quiet --no-cache-dir' "$tmp/pip.log"
check grep -Fx "install --require-hashes -r $APP_DIR/requirements.txt --quiet --no-cache-dir" "$tmp/pip.log"
check test ! -e "$ROLLBACK"
"""
    )
    assert result.returncode == 0, result.stdout + result.stderr



def test_fresh_install_preflight_failure_cleans_temp_and_reports_stopped() -> None:
    result = _run_update(_MAIN_PREFLIGHT_STUBS + r"""
remove_checked_directory "$APP_DIR"
rm "$UNIT_DEST" "$RESET_COMMAND"
DASHBOARD_WAS_ACTIVE=false
PREFLIGHT_RC=1
systemctl() { if [ "$1" = stop ]; then exit 10; fi; return 1; }
classify_account_state() { ACCOUNT_STATE=fresh; }
create_managed_snd_account() { exit 10; }
if (main); then exit 10; else rc=$?; fi
check test "$rc" -eq 1
check test ! -e "$APP_DIR"
check test ! -e "$ROLLBACK"
check test ! -d "$(dirname "$(cat "$tmp/preflight-venv")")"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Nothing was changed. The dashboard was not running." in result.stdout


def test_whole_directory_rollback_accepts_untrusted_script_symlinks() -> None:
    result = _run_update(r"""
printf target > "$tmp/target"
for script in uninstall.sh snd-reset-password; do
    rm "$APP_DIR/$script"
    ln -s "$tmp/target" "$APP_DIR/$script" || exit 77
    [ -L "$APP_DIR/$script" ] || exit 77
done
create_rollback_point
check test -L "$ROLLBACK/app/uninstall.sh"
check test -L "$ROLLBACK/app/snd-reset-password"
check content_is "$tmp/target" target
""")
    if result.returncode == 77:
        pytest.skip("Real symlink creation unavailable")
    assert result.returncode == 0, result.stdout + result.stderr


def test_planted_entry_report_filters_release_and_legacy_files() -> None:
    result = _run_update(r"""
command mkdir -p "$APP_DIR/simple_network_dashboard/__pycache__" "$APP_DIR/static"
rm "$APP_DIR/simple_network_dashboard/old.py"
printf released > "$APP_DIR/simple_network_dashboard/auth.py"
printf planted > "$APP_DIR/simple_network_dashboard/json.py"
printf planted > "$APP_DIR/planted"
printf cache > "$APP_DIR/simple_network_dashboard/__pycache__/cache"
printf cache > "$APP_DIR/simple_network_dashboard/old.pyc"
printf legacy > "$APP_DIR/main.py"
report_old_application_entries "$APP_DIR"
rm "$APP_DIR/planted" "$APP_DIR/simple_network_dashboard/json.py"
check test -z "$(report_old_application_entries "$APP_DIR")"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "planted (not in this release)" in result.stdout
    assert "simple_network_dashboard/json.py (not in this release)" in result.stdout
    for ignored in ("auth.py", "__pycache__", ".pyc", "main.py", "static"):
        assert ignored not in result.stdout


def test_planted_entry_report_names_symlinks_without_following_them() -> None:
    result = _run_update(r"""
command mkdir -p "$tmp/outside"
printf secret > "$tmp/outside/secret"
ln -s "$tmp/outside" "$APP_DIR/planted-link" || exit 77
[ -L "$APP_DIR/planted-link" ] || exit 77
report_old_application_entries "$APP_DIR"
""")
    if result.returncode == 77:
        pytest.skip("Real symlink creation unavailable")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "planted-link (symbolic link)" in result.stdout
    assert "secret" not in result.stdout


@pytest.mark.parametrize(
    ("override", "cause"),
    [
        ("copy_application_files() { return 1; }", "application files could not be copied"),
        ("python3() { return 1; }", "the Python virtual environment could not be created"),
        ("PIP_RC=1", "the dashboard's Python packages could not be installed"),
        (
            'python3() { command mkdir -p "$3/bin"; printf "#!/bin/bash\\nexit 0\\n" > "$3/bin/pip"; printf "#!/bin/bash\\nexit 1\\n" > "$3/bin/python"; command chmod +x "$3/bin/pip" "$3/bin/python"; }',
            "the dashboard's Python package could not be precompiled",
        ),
        ("AUTH_RC=1", "dashboard password initialization or validation failed"),
        ("install_reset_command() { printf new > \"$RESET_COMMAND\"; return 1; }", "dashboard password-reset command installation failed"),
        ("write_service_unit() { printf new > \"$UNIT_DEST\"; return 1; }", "the systemd service file could not be written"),
        ('systemctl() { if [ "$1" = start ] && [ ! -e "$tmp/start-failed" ]; then touch "$tmp/start-failed"; return 1; fi; return 0; }', "dashboard service did not start"),
        ('READY_RESULTS="1 0"', "dashboard service did not become ready"),
    ],
    ids=["copy", "venv", "pip", "compile", "auth", "reset", "unit", "start", "ready"],
)
def test_failed_update_step_restores_whole_locked_application(override: str, cause: str) -> None:
    result = _run_update(override + r"""
printf planted > "$APP_DIR/planted"
run_update
check test "$rc" -eq 1
check_old_install_back
check content_is "$APP_DIR/planted" planted
check test ! -e "$ROLLBACK"
exit "$rc"
""")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "The update failed: " + cause in result.stdout
    assert "Next step: fix the problem above and run the installer again." in result.stdout



@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and permissions")
def test_rollback_locks_restored_files_before_service_starts() -> None:
    result = _run_update(r"""
chmod() { command chmod "$@"; }
chown() {
  if [ "$EUID" -eq 0 ]; then command chown "$@"; fi
}
command chmod 2777 "$APP_DIR" "$APP_DIR/venv"
command chmod 0666 "$APP_DIR/requirements.txt"
systemctl() {
  if [ "$1" = start ]; then
    check test "$(stat -c %a "$APP_DIR")" = 755
    check test "$(stat -c %a "$APP_DIR/venv")" = 755
    check test "$(stat -c %a "$APP_DIR/requirements.txt")" = 644
    if [ "$EUID" -eq 0 ]; then
      check test -z "$(find -P "$APP_DIR" ! -uid 0 -o ! -gid 0)"
    fi
    echo locked-before-start
  fi
}
PIP_RC=1
run_update
check test "$rc" -eq 1
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "locked-before-start" in result.stdout


def test_restore_move_failure_keeps_saved_application_for_retry() -> None:
    result = _run_update(r"""
PIP_RC=1
mv() {
  if [ "${@: -2:1}" = "$ROLLBACK/app" ]; then return 1; fi
  command mv "$@"
}
run_update
check test "$rc" -eq 1
check test -f "$ROLLBACK/restoring"
check content_is "$ROLLBACK/app/venv/marker" old-venv
unset -f mv
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check_old_install_back
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Next step: run the installer again (sudo bash install.sh)." in result.stdout



def test_update_over_partial_install_with_no_service_restores_stray_file() -> None:
    result = _run_update(r"""
remove_checked_directory "$APP_DIR"
command mkdir "$APP_DIR"
printf planted > "$APP_DIR/stray"
rm "$UNIT_DEST" "$RESET_COMMAND"
DASHBOARD_WAS_ACTIVE=false
PIP_RC=1
systemctl() {
  case "$1" in
    is-active|stop) return 1 ;;
    *) return 0 ;;
  esac
}
run_update
check test "$rc" -eq 1
check content_is "$APP_DIR/stray" planted
check test ! -e "$APP_DIR/venv"
check test ! -e "$UNIT_DEST"
check test ! -e "$RESET_COMMAND"
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version is restored; the service was left stopped, as it was before." in result.stdout


@pytest.mark.parametrize("state", ["partial-app", "restoring", "landed", "unused"])
def test_resume_layout_two_preserves_the_installed_application(tmp_path: Path, state: str) -> None:
    result = _run_update(_MAIN_PREFLIGHT_STUBS + f"state={state}\n" + r'''
UNINSTALL_MARKER="$tmp/uninstalling"
verify_reset_command_destination() { exit 10; }
mkdir -p "$ROLLBACK/files"
printf 'layout 2\n' > "$ROLLBACK/manifest"
printf '%s' "$OLD_UNIT" > "$ROLLBACK/files/unit"
case "$state" in
  partial-app|landed)
    mkdir "$ROLLBACK/app"
    printf partial > "$ROLLBACK/app/requirements.txt"
    touch "$ROLLBACK/ready"
    if [ "$state" = landed ]; then touch "$ROLLBACK/landed"; fi
    ;;
  restoring) touch "$ROLLBACK/restoring" ;;
esac
cp -R -- "$ROLLBACK" "$tmp/saved-copy"
cp -R -- "$APP_DIR" "$tmp/live-copy"
cp -- "$UNIT_DEST" "$tmp/unit-copy"
if (main); then rc=0; else rc=$?; fi
check diff -r -- "$tmp/live-copy" "$APP_DIR"
check cmp -- "$tmp/unit-copy" "$UNIT_DEST"
check test ! -s "$tmp/systemctl.log"
case "$state" in
  partial-app|restoring)
    check diff -r -- "$tmp/saved-copy" "$ROLLBACK"
    check test "$rc" -eq 1
    ;;
  landed|unused)
    check test ! -e "$ROLLBACK"
    check test "$rc" -eq 10
    ;;
esac
''', tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    if state in {"partial-app", "restoring"}:
        assert ".rollback" in result.stdout
        assert "Nothing was changed." in result.stdout
        assert 'sudo mv -T -- "' in result.stdout
        assert "v1.10.0 installer" in result.stdout


def test_resume_layout_three_restores_saved_application(tmp_path: Path) -> None:
    result = _run_update(r'''
run_update
check test "$rc" -eq 0
check grep -qx 'layout 3' "$ROLLBACK/manifest"
check test -d "$ROLLBACK/app"
check test ! -e "$ROLLBACK/landed"
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check_old_install_back
check test ! -e "$ROLLBACK"
''', tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_restoring_marker_flush_failure_still_puts_the_previous_version_back(tmp_path: Path) -> None:
    result = _run_update(r'''
run_update
check test "$rc" -eq 0
flush_filesystem() {
  if [ "$*" = "$ROLLBACK/restoring" ]; then
    check test -f "$ROLLBACK/restoring"
    check test -d "$ROLLBACK/app"
    printf flushed > "$tmp/marker-flush"
    return 1
  fi
}
restore_previous_installation || true
check content_is "$tmp/marker-flush" flushed
check_old_install_back
''', tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Warning: could not flush the recovery marker to disk." in result.stdout


def test_recovery_keeps_the_saved_files_when_nothing_can_be_flushed(tmp_path: Path) -> None:
    result = _run_update(r'''
run_update
check test "$rc" -eq 0
flush_filesystem() { return 1; }
check_not restore_previous_installation
check_old_install_back
check test -f "$ROLLBACK/restoring"
check test -f "$ROLLBACK/files/unit"
''', tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_resume_landed_discards_saved_copy_and_continues() -> None:
    result = _run_update(r"""
run_update
check test "$rc" -eq 0
touch "$ROLLBACK/landed"
resume_leftover_rollback_folder
check test ! -e "$ROLLBACK"
check content_is "$APP_DIR/venv/marker" new-venv
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Cleared the saved copy left by a finished update." in result.stdout


def test_resume_ready_before_move_discards_saved_copy_and_continues() -> None:
    result = _run_update(r"""
create_rollback_point
rmdir "$APP_DIR"
mv -T "$ROLLBACK/app" "$APP_DIR"
resume_leftover_rollback_folder
check test ! -e "$ROLLBACK"
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$tmp/systemctl.log"
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_resume_app_present_restores_and_exits_without_updating() -> None:
    result = _run_update(_MAIN_PREFLIGHT_STUBS + r"""
run_update
check test "$rc" -eq 0
verify_reset_command_destination() { exit 10; }
preflight_https() { exit 10; }
if (main; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check_old_install_back
check test ! -e "$ROLLBACK"
check test "$(cat "$tmp/ready.log")" = "ready 3001
ready 3005 /login"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The previous version was put back after an unfinished update. Run the installer again to update." in result.stdout



def test_resume_app_present_with_restoring_marker_retries_move() -> None:
    result = _run_update(r"""
run_update
check test "$rc" -eq 0
touch "$ROLLBACK/restoring"
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check_old_install_back
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_resume_restoring_after_app_moved_back_finishes_recovery() -> None:
    result = _run_update(r"""
run_update
check test "$rc" -eq 0
touch "$ROLLBACK/restoring"
remove_checked_directory "$APP_DIR"
mv -T "$ROLLBACK/app" "$APP_DIR"
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check_old_install_back
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr


_CADDY_RECOVERY_SETUP = r'''
create_rollback_point
mkdir "$ROLLBACK/caddy"
record="$ROLLBACK/caddy"
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf '%s\n%s\n:80 { respond "old" }\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$record/Caddyfile"
printf '%s\nreverse_proxy 127.0.0.1:3005\n' "$CADDY_APP_MARKER" > "$record/app-config"
printf '%s\n' "$CADDY_CONFIG_PATH" > "$record/config-path"
printf '%s\n%s\n:80 { respond "new" }\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\nreverse_proxy 127.0.0.1:3001\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
sha256sum "$CADDY_CONFIG_PATH" > "$record/published-caddyfile.sha256"
sha256sum "$CADDY_APP_CONFIG" > "$record/published-app-config.sha256"
touch "$record/saved"
cp "$CADDY_CONFIG_PATH" "$tmp/published-caddy"
cp "$CADDY_APP_CONFIG" "$tmp/published-app"
inspect_caddy_state() { CADDY_BINARY=caddy; CADDY_CONFIG_PATH="$tmp/Caddyfile"; }
stat() {
    if [ "$*" = "-c %u:%g:%a $CADDY_APP_CONFIG" ]; then echo 0:0:644; else command stat "$@"; fi
}
install() {
    if [ "$1" = -o ]; then shift 4; fi
    command install "$@"
}
caddy() {
    check test "$1" = validate
    check test "$2" = --config
    check test "$3" != "$CADDY_CONFIG_PATH"
    check test "$4 $5" = '--adapter caddyfile'
    local proxy
    proxy=$(awk '$1 == "import" { print $2 }' "$3")
    check test "$proxy" != "$CADDY_APP_CONFIG"
    check grep -q '127.0.0.1:3005' "$proxy"
    echo validated >> "$tmp/caddy.log"
}
reload_or_start_caddy() { echo reloaded >> "$tmp/caddy.log"; }
'''


def test_interrupted_update_restores_caddy_to_old_port() -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + r'''
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check_old_install_back
check_not cmp -s "$CADDY_CONFIG_PATH" "$tmp/published-caddy"
check grep -q 'respond "old"' "$CADDY_CONFIG_PATH"
check grep -q '127.0.0.1:3005' "$CADDY_APP_CONFIG"
check content_is "$tmp/caddy.log" "validated
reloaded"
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_interrupted_update_keeps_edited_caddyfile_and_finishes() -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + r'''
printf '\n# administrator edit\n' >> "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/edited"
restore_previous_installation
check cmp "$CADDY_CONFIG_PATH" "$tmp/edited"
check grep -q '127.0.0.1:3005' "$CADDY_APP_CONFIG"
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "edited after the update" in result.stdout
    assert "The dashboard proxy is restored and the dashboard still works." in result.stdout
    assert "import line is missing" not in result.stdout
    assert "auto_https disable_redirects" in result.stdout


@pytest.mark.parametrize("commented_out", [False, True])
def test_recovery_reports_import_missing_from_edited_caddyfile(commented_out: bool) -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + f"\ncommented_out={str(commented_out).lower()}\n" + r'''
printf ':80 { respond "new" }\n' > "$CADDY_CONFIG_PATH"
if [ "$commented_out" = true ]; then
    printf '# %s\n' "$CADDY_IMPORT_LINE" >> "$CADDY_CONFIG_PATH"
fi
cp "$CADDY_CONFIG_PATH" "$tmp/edited"
caddy() { echo validated >> "$tmp/caddy.log"; }
check restore_previous_installation > "$tmp/recovery-output"
cat "$tmp/recovery-output"
check cmp "$CADDY_CONFIG_PATH" "$tmp/edited"
check cmp "$tmp/caddy.log" <(printf 'validated\nreloaded\n')
check grep -A1 -Fx "$CADDY_IMPORT_COMMENT" "$tmp/recovery-output" > "$tmp/shown-lines"
check cmp "$tmp/shown-lines" <(printf '%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE")
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "edited after the update, so it was kept" in result.stdout
    assert "The dashboard import line is missing" in result.stdout
    assert "Next step:" in result.stdout
    assert "still works" not in result.stdout


def test_recovery_refuses_unowned_proxy_file() -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + r'''
printf unowned > "$CADDY_APP_CONFIG"
check_not restore_previous_installation
check test -d "$ROLLBACK"
check content_is "$CADDY_APP_CONFIG" unowned
check cmp "$CADDY_CONFIG_PATH" "$tmp/published-caddy"
check test ! -e "$tmp/caddy.log"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "dashboard.caddy" in result.stdout
    assert "Next step:" in result.stdout


def test_recovery_stops_when_caddy_config_path_differs() -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + r'''
inspect_caddy_state() { CADDY_BINARY=caddy; CADDY_CONFIG_PATH="$tmp/other/Caddyfile"; }
check_not restore_previous_installation
check test -d "$ROLLBACK"
check cmp "$tmp/Caddyfile" "$tmp/published-caddy"
check cmp "$CADDY_APP_CONFIG" "$tmp/published-app"
check test ! -e "$tmp/caddy.log"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "other/Caddyfile" in result.stdout
    assert "Next step:" in result.stdout


def test_recovery_stops_when_restored_caddy_config_is_invalid() -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + r'''
caddy() { echo 'invalid restored configuration' >&2; return 1; }
check_not restore_previous_installation
check test -d "$ROLLBACK"
check cmp "$CADDY_CONFIG_PATH" "$tmp/published-caddy"
check cmp "$CADDY_APP_CONFIG" "$tmp/published-app"
check test ! -e "$tmp/caddy.log"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "invalid restored configuration" in result.stdout
    assert "Next step:" in result.stdout


@pytest.mark.parametrize("had_app", [True, False])
def test_caddy_restore_is_safe_to_run_twice(had_app: bool) -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + f"\nhad_app={str(had_app).lower()}\n" + r'''
if [ "$had_app" = false ]; then
    printf ':80 { respond "old" }\n' > "$record/Caddyfile"
    rm "$record/app-config"
    touch "$record/app-config-absent"
    caddy() {
        check_not grep -q '^import ' "$3"
        echo validated >> "$tmp/caddy.log"
    }
fi
check_restored_proxy() {
    if [ "$had_app" = true ]; then
        check cmp "$record/app-config" "$CADDY_APP_CONFIG"
    else
        check test ! -e "$CADDY_APP_CONFIG"
    fi
}
finish_rollback_recovery "$ROLLBACK"
check cmp "$record/Caddyfile" "$CADDY_CONFIG_PATH"
check_restored_proxy
finish_rollback_recovery "$ROLLBACK"
check cmp "$record/Caddyfile" "$CADDY_CONFIG_PATH"
check_restored_proxy
check content_is "$tmp/caddy.log" "validated
reloaded
validated
reloaded"
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_failed_caddy_restore_keeps_rollback_folder() -> None:
    result = _run_update(_CADDY_RECOVERY_SETUP + r'''
reload_or_start_caddy() { return 1; }
check_not restore_previous_installation
check test -d "$ROLLBACK"
check test -f "$record/saved"
check test -f "$ROLLBACK/restoring"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Next step:" in result.stdout


_CADDY_RECOVERY_ABSENT = _CADDY_RECOVERY_SETUP + r'''
printf ':80 { respond "old" }\n' > "$record/Caddyfile"
rm "$record/app-config"
touch "$record/app-config-absent"
caddy() {
    check test "$1 $2" = 'validate --config'
    check test "$3" != "$CADDY_CONFIG_PATH"
    check test "$4 $5" = '--adapter caddyfile'
    if grep -q '^import ' "$3"; then return 1; fi
    check cmp "$3" "$tmp/expected-caddy"
    echo validated >> "$tmp/caddy.log"
}
'''

_CADDY_RECOVERY_EDITED = _CADDY_RECOVERY_ABSENT + r'''
printf '\n# administrator edit\n\n# final line without newline' >> "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/edited-caddy"
printf ':80 { respond "new" }\n\n# administrator edit\n\n# final line without newline' > "$tmp/expected-caddy"
check_stripped_caddy() {
    check cmp "$CADDY_CONFIG_PATH" "$tmp/expected-caddy"
    check test ! -e "$CADDY_APP_CONFIG"
}
'''


def test_recovery_strips_import_from_edited_caddyfile_when_old_release_had_no_proxy() -> None:
    result = _run_update(_CADDY_RECOVERY_EDITED + r'''
check restore_previous_installation
check_stripped_caddy
check content_is "$tmp/caddy.log" "validated
reloaded"
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "edited after the update, so it was kept" in result.stdout
    assert "dashboard import line was removed from" in result.stdout
    assert "auto_https disable_redirects" in result.stdout


def test_recovery_strips_import_when_proxy_file_already_missing() -> None:
    result = _run_update(_CADDY_RECOVERY_EDITED + r'''
rm "$CADDY_APP_CONFIG"
check restore_previous_installation
check_stripped_caddy
check content_is "$tmp/caddy.log" "validated
reloaded"
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "edited after the update, so it was kept" in result.stdout
    assert "dashboard import line was removed from" in result.stdout
    assert "auto_https disable_redirects" in result.stdout


@pytest.mark.parametrize("duplicate", [False, True])
def test_recovery_refuses_foreign_import_when_old_release_had_no_proxy(duplicate: bool) -> None:
    result = _run_update(_CADDY_RECOVERY_ABSENT + f"\nduplicate={str(duplicate).lower()}\n" + r'''
if [ "$duplicate" = true ]; then
    printf '%s\n%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
else
    printf '%s\n' "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
fi
printf ':80 { respond "new" }\n' >> "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/edited-caddy"
check_not restore_previous_installation > "$tmp/recovery-output"
cat "$tmp/recovery-output"
check cmp "$CADDY_CONFIG_PATH" "$tmp/edited-caddy"
check cmp "$CADDY_APP_CONFIG" "$tmp/published-app"
check test ! -e "$tmp/caddy.log"
check test -d "$ROLLBACK"
check grep -F 'Next step:' "$tmp/recovery-output" | grep -F "$CADDY_IMPORT_LINE"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error:" in result.stdout
    assert "unowned or duplicate dashboard import" in result.stdout


def test_recovery_finishes_after_cut_off_while_stripping_import() -> None:
    result = _run_update(_CADDY_RECOVERY_EDITED + r'''
reload_or_start_caddy() { return 1; }
check_not restore_previous_installation
check_stripped_caddy
check content_is "$tmp/caddy.log" validated
check test -d "$ROLLBACK"
reload_or_start_caddy() { echo reloaded >> "$tmp/caddy.log"; }
check restore_previous_installation
check_stripped_caddy
check content_is "$tmp/caddy.log" "validated
validated
reloaded"
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "dashboard import line was removed from" in result.stdout


def test_recovery_stops_when_stripped_caddyfile_is_invalid() -> None:
    result = _run_update(_CADDY_RECOVERY_EDITED + r'''
caddy() {
    check cmp "$3" "$tmp/expected-caddy"
    echo 'invalid stripped configuration' >&2
    return 1
}
check_not restore_previous_installation
check cmp "$CADDY_CONFIG_PATH" "$tmp/edited-caddy"
check cmp "$CADDY_APP_CONFIG" "$tmp/published-app"
check test -d "$ROLLBACK"
check test ! -e "$tmp/caddy.log"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "invalid stripped configuration" in result.stdout


def test_recovery_keeps_edited_caddyfile_without_import_when_old_release_had_no_proxy() -> None:
    result = _run_update(_CADDY_RECOVERY_ABSENT + r'''
printf ':80 { respond "new" }\n\n# administrator edit\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/expected-caddy"
check restore_previous_installation
check cmp "$CADDY_CONFIG_PATH" "$tmp/expected-caddy"
check test ! -e "$CADDY_APP_CONFIG"
check content_is "$tmp/caddy.log" "validated
reloaded"
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "The restored version does not use Caddy." in result.stdout
    assert "import line was removed" not in result.stdout


def test_legacy_rollback_folder_recovers_without_caddy_or_firewall_steps() -> None:
    result = _run_update(r'''
create_rollback_point
inspect_caddy_state() { exit 10; }
caddy() { exit 10; }
ufw() { exit 10; }
restore_previous_installation
check_old_install_back
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_interrupted_update_restores_firewall_ports() -> None:
    result = _run_update(r'''
create_rollback_point
mkdir "$ROLLBACK/ufw"
printf '8443/tcp\n' > "$ROLLBACK/ufw/ports"
touch "$ROLLBACK/ufw/saved"
ufw() {
    case "$1:${2:-}" in
        status:) echo 'Status: active' ;;
        status:numbered) printf '[ 1] 9443/tcp ALLOW IN Anywhere # %s\n' "$UFW_COMMENT" ;;
        allow:8443/tcp) echo allowed >> "$tmp/ufw.log" ;;
        --force:delete) check test "$3" = 1; echo deleted >> "$tmp/ufw.log" ;;
        *) exit 10 ;;
    esac
}
restore_previous_installation
check content_is "$tmp/ufw.log" "allowed
deleted"
check test ! -e "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_recovery_rejects_malformed_firewall_record() -> None:
    result = _run_update(r'''
create_rollback_point
mkdir "$ROLLBACK/ufw"
printf '8443/tcp\nbad port\n' > "$ROLLBACK/ufw/ports"
touch "$ROLLBACK/ufw/saved"
ufw() { exit 10; }
check_not restore_previous_installation
check test -d "$ROLLBACK"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ufw/ports" in result.stdout
    assert "Next step:" in result.stdout


def test_resume_incomplete_layout_two_before_ready_discards_and_continues() -> None:
    result = _run_update(r"""
command mkdir "$ROLLBACK"
printf 'layout 2\n' > "$ROLLBACK/manifest"
resume_leftover_rollback_folder
check test ! -e "$ROLLBACK"
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$tmp/systemctl.log"
""")
    assert result.returncode == 0, result.stdout + result.stderr



def test_resume_unknown_marker_state_refuses_untouched() -> None:
    result = _run_update(r"""
command mkdir -p "$ROLLBACK/restoring"
printf 'layout 2\n' > "$ROLLBACK/manifest"
if resume_leftover_rollback_folder; then exit 10; fi
check test -d "$ROLLBACK/restoring"
check content_is "$APP_DIR/venv/marker" old-venv
check test ! -e "$tmp/systemctl.log"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "cannot determine the recovery state" in result.stdout
    assert "Next step: inspect it with ls -la" in result.stdout


def test_resume_symlink_rollback_path_refuses_untouched() -> None:
    result = _run_update(r"""
command mkdir "$tmp/outside"
printf keep > "$tmp/outside/marker"
ln -s "$tmp/outside" "$ROLLBACK" || exit 77
[ -L "$ROLLBACK" ] || exit 77
if resume_leftover_rollback_folder; then exit 10; fi
check test -L "$ROLLBACK"
check content_is "$tmp/outside/marker" keep
check test ! -e "$tmp/systemctl.log"
""")
    if result.returncode == 77:
        pytest.skip("Real symlink creation unavailable")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Next step: inspect it with ls -la" in result.stdout


# ---------------------------------------------------------------------------
# Firewall undo
# ---------------------------------------------------------------------------

_FAKE_UFW = r"""
UFW_STATE=active
UFW_STATUS_RC=0
UFW_NUMBERED_RC=0
UFW_ALLOW_RC=0
UFW_DELETE_RC=0
FAKE_IPV6=yes
: > "$tmp/ufw.rules"
: > "$tmp/ufw.log"
add_rule() {
  printf '%s                   ALLOW IN    Anywhere                   # %s\n' "$1" "$2" >> "$tmp/ufw.rules"
}
add_dashboard_half() {
  local line
  if [ "${2:-}" = v6 ]; then
    line="$1 (v6)              ALLOW IN    Anywhere (v6)              # $UFW_COMMENT"
  else
    line="$1                   ALLOW IN    Anywhere                   # $UFW_COMMENT"
  fi
  if ! grep -Fxq -- "$line" "$tmp/ufw.rules"; then
    printf '%s\n' "$line" >> "$tmp/ufw.rules"
  fi
}
add_dashboard_rule() {
  add_dashboard_half "$1"
  if [ "$FAKE_IPV6" = yes ]; then
    add_dashboard_half "$1" v6
  fi
}
ufw() {
  printf 'ufw %s\n' "$*" >> "$tmp/ufw.log"
  case "$1" in
    status)
      if [ "$2" = numbered ]; then
        [ "$UFW_NUMBERED_RC" -eq 0 ] || return "$UFW_NUMBERED_RC"
        local n=0 line
        while IFS= read -r line; do n=$((n + 1)); printf '[%2d] %s\n' "$n" "$line"; done < "$tmp/ufw.rules"
      else
        [ "$UFW_STATUS_RC" -eq 0 ] || return "$UFW_STATUS_RC"
        echo "Status: $UFW_STATE"
      fi
      ;;
    allow)
      [ "$UFW_ALLOW_RC" -eq 0 ] || return "$UFW_ALLOW_RC"
      add_dashboard_rule "$2"
      ;;
    --force)
      [ "$UFW_DELETE_RC" -eq 0 ] || return "$UFW_DELETE_RC"
      sed -i "${3}d" "$tmp/ufw.rules"
      ;;
  esac
}
check() { "$@" || { echo "CHECK FAILED: $*" >&2; exit 90; }; }
ports() { dashboard_ufw_rules | tr '\n' ' '; }
"""

_FIREWALL_UNDO_SETUP = r"""
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
""" + _FAKE_UFW


def test_firewall_undo_completes_a_half_removed_rule() -> None:
    result = _run_install(_FIREWALL_UNDO_SETUP + r"""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
sed -i '/^8443\/tcp (v6)/d' "$tmp/ufw.rules"
check undo_dashboard_ufw_change
check test "$(grep -c '^8443/tcp ' "$tmp/ufw.rules")" -eq 2
check test "$(grep -c '^8443/tcp (v6)' "$tmp/ufw.rules")" -eq 1
check test "$(grep -c '^ufw allow 8443/tcp ' "$tmp/ufw.log")" -eq 1
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_firewall_undo_completes_a_half_removed_ipv4_rule() -> None:
    result = _run_install(_FIREWALL_UNDO_SETUP + r"""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
sed -i '/^8443\/tcp *ALLOW/d' "$tmp/ufw.rules"
check undo_dashboard_ufw_change
check test "$(grep -c '^8443/tcp ' "$tmp/ufw.rules")" -eq 2
check test "$(grep -c '^8443/tcp *ALLOW' "$tmp/ufw.rules")" -eq 1
check test "$(grep -c '^ufw allow 8443/tcp ' "$tmp/ufw.log")" -eq 1
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_firewall_undo_removes_ipv6_rule_added_to_a_kept_port() -> None:
    result = _run_install(_FIREWALL_UNDO_SETUP + r"""
add_dashboard_half 8443/tcp
snapshot_dashboard_ufw_rules
HTTPS_PORT=8443
check configure_ufw_https
check test "$(ports)" = "8443/tcp 8443/tcp (v6) "
check undo_dashboard_ufw_change
check test "$(ports)" = "8443/tcp "
check test "$(wc -l < "$tmp/ufw.rules")" -eq 1
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_firewall_undo_ipv6_only_snapshot() -> None:
    result = _run_install(_FIREWALL_UNDO_SETUP + r"""
add_dashboard_half 8443/tcp v6
snapshot_dashboard_ufw_rules
HTTPS_PORT=9443
check configure_ufw_https
check test "$(ports)" = "9443/tcp 9443/tcp (v6) "
check undo_dashboard_ufw_change
check test "$(ports)" = "8443/tcp (v6) "
check test "$(wc -l < "$tmp/ufw.rules")" -eq 1
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_firewall_undo_reports_rule_still_missing() -> None:
    result = _run_install(_FIREWALL_UNDO_SETUP + r"""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
sed -i '/^8443\/tcp (v6)/d' "$tmp/ufw.rules"
FAKE_IPV6=no
UFW_DEFAULTS_FILE="$tmp/ufw.defaults"
printf 'IPV6=yes\n' > "$UFW_DEFAULTS_FILE"
if undo_dashboard_ufw_change; then exit 10; else check test "$?" -eq 1; fi
check test "$(ports)" = "8443/tcp "
check test "$(grep -c '^ufw allow 8443/tcp ' "$tmp/ufw.log")" -eq 1
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error: the firewall rule for 8443/tcp (IPv6) is still missing." in result.stdout


@pytest.mark.parametrize("setting", ["no", "'no'", '"no"'])
def test_firewall_undo_notes_ipv6_turned_off(setting: str) -> None:
    result = _run_install(_FIREWALL_UNDO_SETUP + r"""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
sed -i '/^8443\/tcp (v6)/d' "$tmp/ufw.rules"
FAKE_IPV6=no
UFW_DEFAULTS_FILE="$tmp/ufw.defaults"
printf '%s\n' "IPV6=@SETTING@" > "$UFW_DEFAULTS_FILE"
check undo_dashboard_ufw_change
check test "$(ports)" = "8443/tcp "
check test "$(grep -c '^ufw allow 8443/tcp ' "$tmp/ufw.log")" -eq 1
""".replace('IPV6=@SETTING@', 'IPV6=' + setting.replace('"', '\\"')))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Note: IPv6 is turned off in " in result.stdout
    assert ", so the IPv6 firewall rule for 8443/tcp was not restored." in result.stdout


def test_interrupted_update_restores_firewall_rules_record() -> None:
    result = _run_update(_FAKE_UFW + r"""
create_rollback_point
mkdir "$ROLLBACK/ufw"
printf '8443/tcp\n8443/tcp (v6)\n' > "$ROLLBACK/ufw/rules"
touch "$ROLLBACK/ufw/saved"
add_dashboard_half 8443/tcp
add_dashboard_rule 9443/tcp
check restore_previous_installation
check test "$(ports)" = "8443/tcp 8443/tcp (v6) "
check test "$(wc -l < "$tmp/ufw.rules")" -eq 2
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_recovery_with_legacy_ports_record_keeps_port_level_behavior() -> None:
    result = _run_update(_FAKE_UFW + r"""
create_rollback_point
mkdir "$ROLLBACK/ufw"
printf '8443/tcp\n' > "$ROLLBACK/ufw/ports"
touch "$ROLLBACK/ufw/saved"
add_dashboard_half 8443/tcp v6
add_dashboard_rule 9443/tcp
check restore_previous_installation
check test "$(ports)" = "8443/tcp (v6) "
check test "$(wc -l < "$tmp/ufw.rules")" -eq 1
if grep -q '^ufw allow' "$tmp/ufw.log"; then exit 11; fi
check test ! -e "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_recovery_rejects_malformed_firewall_rules_record() -> None:
    result = _run_update(r"""
create_rollback_point
mkdir "$ROLLBACK/ufw"
printf '8443/tcp\n8443/tcp (v4)\n' > "$ROLLBACK/ufw/rules"
touch "$ROLLBACK/ufw/saved"
ufw() { exit 10; }
check_not restore_previous_installation
check test -d "$ROLLBACK"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ufw/rules" in result.stdout
    assert "Next step:" in result.stdout


def test_failed_firewall_recovery_keeps_rollback_record() -> None:
    result = _run_update(_FAKE_UFW + r"""
create_rollback_point
mkdir "$ROLLBACK/ufw"
printf '8443/tcp\n8443/tcp (v6)\n' > "$ROLLBACK/ufw/rules"
touch "$ROLLBACK/ufw/saved"
add_dashboard_rule 9443/tcp
UFW_ALLOW_RC=1
check_not restore_previous_installation
check test "$(grep -c '^ufw allow 8443/tcp ' "$tmp/ufw.log")" -eq 1
check test -f "$ROLLBACK/ufw/saved"
check content_is "$ROLLBACK/ufw/rules" "8443/tcp
8443/tcp (v6)"
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error: could not restore the firewall rule for 8443/tcp." in result.stdout


def test_save_ufw_rollback_state_writes_rules_file() -> None:
    result = _run_install(_FIREWALL_UNDO_SETUP + r"""
UFW_SNAPSHOT_RULES="8443/tcp
8443/tcp (v6)"
record="$tmp/record"
check save_ufw_rollback_state "$record"
check test "$(cat "$record/rules")" = "$UFW_SNAPSHOT_RULES"
check test -f "$record/saved"
check test ! -e "$record/ports"
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_firewall_undo_removes_a_port_added_by_the_update() -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + r"""
add_rule 22/tcp ""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
HTTPS_PORT=9443
UFW_DELETE_RC=1
if configure_ufw_https; then exit 10; fi
UFW_DELETE_RC=0
check test "$(ports)" = "8443/tcp 8443/tcp (v6) 9443/tcp 9443/tcp (v6) "
: > "$tmp/ufw.log"
undo_dashboard_ufw_change
check test "$(ports)" = "8443/tcp 8443/tcp (v6) "
check grep -q '22/tcp' "$tmp/ufw.rules"
if grep -q '^ufw allow' "$tmp/ufw.log"; then exit 11; fi
"""
    )

    assert result.returncode == 0, result.stderr


def test_firewall_undo_readds_a_port_the_update_removed() -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + r"""
add_rule 22/tcp ""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
HTTPS_PORT=9443
configure_ufw_https
check test "$(ports)" = "9443/tcp 9443/tcp (v6) "
undo_dashboard_ufw_change
check test "$(ports)" = "8443/tcp 8443/tcp (v6) "
check grep -q '22/tcp' "$tmp/ufw.rules"
check test "$(grep -c '8443/tcp' "$tmp/ufw.rules")" -eq 2
check test "$(grep -c '9443/tcp' "$tmp/ufw.rules")" -eq 0
check grep -q 'ufw allow 8443/tcp comment Simple Network Dashboard HTTPS' "$tmp/ufw.log"
"""
    )

    assert result.returncode == 0, result.stderr


def test_firewall_undo_failure_is_reported_and_returns_one() -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + r"""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
HTTPS_PORT=9443
configure_ufw_https
UFW_ALLOW_RC=1
if undo_dashboard_ufw_change; then exit 10; fi
"""
    )

    assert result.returncode == 0, result.stderr
    assert "Error: could not restore the firewall rule for 8443/tcp." in result.stdout


@pytest.mark.parametrize("failing", ["UFW_STATUS_RC", "UFW_NUMBERED_RC"])
def test_firewall_snapshot_failure_is_reported_and_undo_keeps_existing_rules(failing: str) -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + f"""
add_dashboard_rule 8443/tcp
{failing}=1
if snapshot_dashboard_ufw_rules; then exit 10; fi
{failing}=0
check test "$UFW_SNAPSHOT_TAKEN" = false
undo_dashboard_ufw_change
check test "$(ports)" = "8443/tcp 8443/tcp (v6) "
"""
    )

    assert result.returncode == 0, result.stderr
    assert "could not read the existing firewall rules" in result.stdout


def test_firewall_change_stops_when_its_rules_cannot_be_read() -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + r"""
add_dashboard_rule 8443/tcp
HTTPS_PORT=9443
UFW_NUMBERED_RC=1
if configure_ufw_https; then exit 10; fi
"""
    )

    assert result.returncode == 0, result.stderr


def test_firewall_undo_changes_nothing_when_first_read_fails() -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + r"""
add_dashboard_rule 8443/tcp
snapshot_dashboard_ufw_rules
HTTPS_PORT=9443
configure_ufw_https
: > "$tmp/ufw.log"
cp "$tmp/ufw.rules" "$tmp/expected-rules"
UFW_NUMBERED_RC=1
if undo_dashboard_ufw_change; then exit 10; else check test "$?" -eq 1; fi
check cmp "$tmp/ufw.rules" "$tmp/expected-rules"
if grep -Eq '^ufw (allow|--force)' "$tmp/ufw.log"; then exit 11; fi
"""
    )

    assert result.returncode == 0, result.stderr
    assert "could not read the firewall rules" in result.stdout


def test_firewall_undo_does_nothing_when_ufw_is_inactive() -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + r"""
add_dashboard_rule 8443/tcp
UFW_STATE=inactive
snapshot_dashboard_ufw_rules
HTTPS_PORT=9443
configure_ufw_https
: > "$tmp/ufw.log"
undo_dashboard_ufw_change
check test ! -s "$tmp/ufw.log"
check test "$(ports)" = "8443/tcp 8443/tcp (v6) "
"""
    )

    assert result.returncode == 0, result.stderr


def test_firewall_undo_does_nothing_when_ufw_is_missing() -> None:
    result = _run_install(
        _FIREWALL_UNDO_SETUP
        + r"""
command() {
  if [ "$1" = -v ] && [ "$2" = ufw ]; then return 1; fi
  builtin command "$@"
}
snapshot_dashboard_ufw_rules
undo_dashboard_ufw_change
check test ! -s "$tmp/ufw.log"
"""
    )

    assert result.returncode == 0, result.stderr


def test_uninstaller_removes_leftover_rollback_folder() -> None:
    if BASH is None:
        pytest.skip("Bash is required to exercise the uninstaller")
    result = subprocess.run(
        [
            BASH, "--noprofile", "--norc", "-c",
            r'''
source ./uninstall.sh
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
mkdir -p "$APP_DIR" "$APP_DIR.rollback/venv"
printf saved > "$APP_DIR.rollback/venv/marker"
rollback_folder_is_safe_to_remove
remove_rollback_folder
test ! -e "$APP_DIR.rollback"
test -d "$APP_DIR"
remove_rollback_folder
''',
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Removed the leftover update rollback folder" in result.stdout


def test_uninstaller_refuses_a_rollback_path_that_is_not_a_folder() -> None:
    if BASH is None:
        pytest.skip("Bash is required to exercise the uninstaller")
    result = subprocess.run(
        [
            BASH, "--noprofile", "--norc", "-c",
            r'''
source ./uninstall.sh
tmp=$(mktemp -d) || exit 78
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
mkdir -p "$APP_DIR"
printf notadir > "$APP_DIR.rollback"
if rollback_folder_is_safe_to_remove; then exit 10; fi
test -f "$APP_DIR.rollback"
''',
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def _run_uninstall_functions(body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise the uninstaller")
    return subprocess.run(
        [
            BASH, "--noprofile", "--norc", "-c",
            "source ./uninstall.sh\n"
            "tmp=$(mktemp -d) || exit 78\n"
            "trap 'rm -rf -- \"$tmp\"' EXIT\n"
            'APP_DIR="$tmp/app"\n' + body,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_uninstaller_refuses_a_discard_path_that_is_not_a_folder() -> None:
    result = _run_uninstall_functions(r'''
mkdir -p "$APP_DIR" "$APP_DIR.rollback"
printf notadir > "$APP_DIR.rollback.discard"
if rollback_folder_is_safe_to_remove; then exit 10; fi
rm -- "$APP_DIR.rollback.discard"
ln -s "$APP_DIR" "$APP_DIR.rollback.discard" 2>/dev/null || exit 0
if [ -L "$APP_DIR.rollback.discard" ] && rollback_folder_is_safe_to_remove; then exit 11; fi
''')

    assert result.returncode == 0, result.stderr


def test_uninstaller_sets_rollback_folder_aside_replacing_an_older_discard() -> None:
    result = _run_uninstall_functions(r'''
mkdir -p "$APP_DIR" "$APP_DIR.rollback/app" "$APP_DIR.rollback.discard"
printf current > "$APP_DIR.rollback/app/marker"
printf older > "$APP_DIR.rollback.discard/older"
detach_rollback_folder
test ! -e "$APP_DIR.rollback"
test "$(cat "$APP_DIR.rollback.discard/app/marker")" = current
test ! -e "$APP_DIR.rollback.discard/older"
detach_rollback_folder
report_discarded_rollback_folder
remove_rollback_folder
test ! -e "$APP_DIR.rollback.discard"
test -d "$APP_DIR"
test -z "$(report_discarded_rollback_folder)"
''')

    assert result.returncode == 0, result.stderr
    assert "Cancelled the unfinished update's recovery" in result.stdout
    assert "The previous version's saved copy, or what is left of it, is at" in result.stdout
    assert ".rollback.discard. The uninstall is not finished." in result.stdout
    assert "Removed the leftover update rollback folder" in result.stdout


def test_uninstaller_reports_discarded_copy_when_caddy_cleanup_stops_it() -> None:
    uninstaller = (ROOT / "uninstall.sh").read_text(encoding="utf-8")
    main_body = uninstaller[uninstaller.index("\nmain() {"):]
    for failure in (
        "dashboard Caddy integration cleanup failed. Application files were not removed.",
        "could not remove the verified dashboard password-reset command.",
    ):
        after = main_body[main_body.index(failure):]
        assert after.index("report_discarded_rollback_folder") < after.index("exit 1")


def test_uninstaller_sets_rollback_folder_aside_before_any_removal() -> None:
    uninstaller = (ROOT / "uninstall.sh").read_text(encoding="utf-8")
    main_body = uninstaller[uninstaller.index("\nmain() {"):]
    detach = main_body.index("if ! detach_rollback_folder; then")
    assert main_body.index('read -r -p "Remove Simple Network Dashboard now? [y/N] "') < detach
    assert detach < main_body.index("if ! remove_dashboard_caddy_integration; then")
    assert detach < main_body.index("if ! remove_dashboard_ufw_rules; then")
    assert detach < main_body.index('systemctl stop "$SERVICE_NAME"')
    assert main_body.index("if ! rollback_folder_is_safe_to_remove; then") < detach


def test_installer_ignores_a_rollback_folder_an_uninstall_set_aside() -> None:
    result = _run_update(r'''
detect_existing_installation
check create_rollback_point
check test -f "$ROLLBACK/app/@PACKAGE@/old.py"
check test -d "$ROLLBACK/app"
command mkdir -p "$ROLLBACK/caddy" "$ROLLBACK/ufw"
touch "$ROLLBACK/caddy/saved" "$ROLLBACK/ufw/saved"
( source ./uninstall.sh; APP_DIR="$tmp/app"; detach_rollback_folder ) || exit 92
check test ! -e "$ROLLBACK"
: > "$tmp/systemctl.log"
# Exit 10 means it returned to the install instead of restoring and exiting.
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 10
check test ! -e "$APP_DIR/@PACKAGE@/old.py"
check content_is "$APP_DIR.rollback.discard/app/@PACKAGE@/old.py" old-package
check test ! -s "$tmp/systemctl.log"
remove_discarded_rollback_folder
check test ! -e "$APP_DIR.rollback.discard"
check test -d "$APP_DIR"
'''.replace("@PACKAGE@", PACKAGE))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "put back" not in result.stdout
    assert "Removed a discarded saved copy left by an earlier install or uninstall" in result.stdout

    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    main_body = installer[installer.index("\nmain() {"):]
    assert main_body.index("\nif ! remove_discarded_rollback_folder; then\n    exit 1\n") < main_body.index(
        "if ! resume_leftover_rollback_folder; then"
    )


def test_installer_stops_at_an_unexpected_discard_path() -> None:
    result = _run_update(r'''
printf notadir > "$APP_DIR.rollback.discard"
if remove_discarded_rollback_folder; then exit 10; fi
check content_is "$APP_DIR.rollback.discard" notadir
check content_is "$APP_DIR/venv/marker" old-venv
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "The installed dashboard was not changed." in result.stdout
    assert "Next step: inspect it with sudo ls -la" in result.stdout


def test_installer_stops_when_a_discarded_copy_cannot_be_deleted() -> None:
    result = _run_update(r'''
command mkdir "$APP_DIR.rollback.discard"
rm() { return 1; }
if remove_discarded_rollback_folder; then exit 10; fi
unset -f rm
check test -d "$APP_DIR.rollback.discard"
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "The installed dashboard was not changed." in result.stdout


# Stands in for a power cut: the delete of a saved copy removes its recovery
# files and part of the application, then the run ends.
_CUT_OFF_DELETE = r'''
rm() {
  local target="${@: -1}" item
  case "$target" in
    "$ROLLBACK"|"$ROLLBACK.discard")
      for item in landed restoring manifest app/venv/marker; do
        if [ -e "$target/$item" ]; then command rm -- "$target/$item"; fi
      done
      exit 77
      ;;
  esac
  command rm "$@"
}
'''

_NEXT_RUN_CONTINUES = r'''
unset -f rm
check test ! -e "$ROLLBACK"
check test -d "$ROLLBACK.discard"
: > "$tmp/systemctl.log"
# Exit 10 means it returned to the install instead of restoring and exiting.
if (remove_discarded_rollback_folder && resume_leftover_rollback_folder && exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 10
check test ! -e "$ROLLBACK.discard"
check test ! -s "$tmp/systemctl.log"
'''


def test_cut_off_delete_after_a_good_update_keeps_the_new_version() -> None:
    result = _run_update(_LATE_STUBS + _main_tail() + r'''
run_update
check test "$rc" -eq 0
''' + _CUT_OFF_DELETE + r'''
if (main_tail); then cut_rc=0; else cut_rc=$?; fi
check test "$cut_rc" -eq 77
''' + _NEXT_RUN_CONTINUES + r'''
check content_is "$APP_DIR/venv/marker" new-venv
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "put back" not in result.stdout


def test_cut_off_delete_after_an_undone_update_does_not_block_the_next_run() -> None:
    result = _run_update(_CUT_OFF_DELETE + r'''
PIP_RC=1
if (run_update); then cut_rc=0; else cut_rc=$?; fi
check test "$cut_rc" -eq 77
''' + _NEXT_RUN_CONTINUES + r'''
check content_is "$APP_DIR/venv/marker" old-venv
''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_cut_off_delete_of_a_finished_leftover_does_not_restore_it() -> None:
    result = _run_update(r'''
run_update
check test "$rc" -eq 0
touch "$ROLLBACK/landed"
''' + _CUT_OFF_DELETE + r'''
if (resume_leftover_rollback_folder); then cut_rc=0; else cut_rc=$?; fi
check test "$cut_rc" -eq 77
''' + _NEXT_RUN_CONTINUES + r'''
check content_is "$APP_DIR/venv/marker" new-venv
''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_failed_rename_keeps_the_whole_saved_copy_for_the_next_run() -> None:
    result = _run_update(_LATE_STUBS + _main_tail() + r'''
run_update
check test "$rc" -eq 0
mv() {
  if [ "${@: -1}" = "$ROLLBACK.discard" ]; then return 1; fi
  command mv "$@"
}
if (main_tail); then late_rc=0; else late_rc=$?; fi
check test "$late_rc" -eq 1
unset -f mv
check test -f "$ROLLBACK/landed"
check content_is "$ROLLBACK/app/venv/marker" old-venv
check resume_leftover_rollback_folder
check test ! -e "$ROLLBACK"
check test ! -e "$ROLLBACK.discard"
check content_is "$APP_DIR/venv/marker" new-venv
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error: could not remove the rollback folder" in result.stdout


@pytest.mark.parametrize(
    ("stub", "warning"),
    [
        (
            'sync() { [ "${@: -1}" != "$ROLLBACK.discard" ]; }',
            "Warning: could not flush the disk",
        ),
        (
            'rm() { if [ "${@: -1}" = "$ROLLBACK.discard" ]; then return 1; fi; command rm "$@"; }',
            "Warning: could not fully remove the old saved copy",
        ),
    ],
    ids=["flush", "delete"],
)
def test_failure_after_the_rename_only_warns(stub: str, warning: str) -> None:
    result = _run_update(_LATE_STUBS + _main_tail() + r'''
run_update
check test "$rc" -eq 0
''' + stub + r'''
if (main_tail); then late_rc=0; else late_rc=$?; fi
check test "$late_rc" -eq 0
unset -f sync rm
check test ! -e "$ROLLBACK"
check content_is "$ROLLBACK.discard/app/venv/marker" old-venv
check content_is "$APP_DIR/venv/marker" new-venv
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert warning in result.stdout


_INSTALLED_PATHS = (
    "APP_DIR", "UNIT_DEST", "RESET_COMMAND", "INSTALL_STATE", "DATA_DIR", "CADDY_APP_CONFIG", "CADDY_CONFIG_PATH",
)

# Gives every installed path a folder of its own, so one can fail at a time.
_FLUSH_PATHS = r'''
command mkdir -p "$tmp/f/state" "$tmp/f/data" "$tmp/f/proxy" "$tmp/f/caddy"
INSTALL_STATE="$tmp/f/state/install-state"
DATA_DIR="$tmp/f/data"
CADDY_APP_CONFIG="$tmp/f/proxy/app.caddy"
CADDY_CONFIG_PATH="$tmp/f/caddy/Caddyfile"
touch "$INSTALL_STATE" "$CADDY_APP_CONFIG" "$CADDY_CONFIG_PATH"
'''


@pytest.mark.parametrize("failing", _INSTALLED_PATHS)
def test_installation_flush_reports_a_failure_on_any_installed_path(failing: str) -> None:
    result = _run_update(_FLUSH_PATHS + f'bad="${failing}"\n' + r'''
sync() {
  local path
  [ "$1" = -f ] || return 0
  for path in "${@:3}"; do if [ "$path" = "$bad" ]; then return 1; fi; done
}
if flush_installation; then exit 10; fi
bad=none
check flush_installation
''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_failed_flush_of_a_finished_update_restores_the_previous_version() -> None:
    result = _run_update(_LATE_STUBS + _main_tail() + _FLUSH_PATHS + r'''
READY_RESULTS="0 0"
run_update
check test "$rc" -eq 0
# Linux can report a write error once and then succeed.
sync() {
  if [ "$1" = -f ] && [ "$3" = "$APP_DIR" ] && [ ! -e "$tmp/reported" ]; then
    if [ -e "$ROLLBACK/landed" ]; then exit 98; fi
    touch "$tmp/reported"
    return 1
  fi
}
if (main_tail); then late_rc=0; else late_rc=$?; fi
unset -f sync
check test "$late_rc" -eq 1
check_old_install_back
check test ! -e "$ROLLBACK"
check test "$(tail -n 2 "$tmp/late.log")" = "ufw-undo
caddy-rollback"
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "The update failed: the finished installation could not be flushed to disk." in result.stdout
    assert "The previous version is restored and running." in result.stdout


def test_failed_flush_of_a_fresh_install_is_reported() -> None:
    result = _run_update(_LATE_STUBS + _main_tail() + _FLUSH_PATHS + r'''
command mv -- "$APP_DIR" "$tmp/unused-app"
command mv -- "$UNIT_DEST" "$tmp/unused-unit"
command mkdir -p "$APP_DIR"
DASHBOARD_WAS_ACTIVE=false
run_update
check test "$rc" -eq 0
check test "$UPDATE_ELIGIBLE" = false
sync() { [ "$1" != -f ]; }
if (main_tail); then late_rc=0; else late_rc=$?; fi
check test "$late_rc" -eq 1
check test "$(tail -n 2 "$tmp/late.log")" = "ufw-undo
caddy-rollback"
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error: the finished installation could not be flushed to disk." in result.stdout
    assert "Check the disk before running the installer again." in result.stdout


def test_failed_flush_of_a_restored_version_keeps_recovery_for_the_next_run() -> None:
    result = _run_update(_FLUSH_PATHS + r'''
PIP_RC=1
READY_RESULTS="0 0 0"
sync() { [ "$1" != -f ] || [ "$3" != "$APP_DIR" ]; }
run_update
check test "$rc" -ne 0
check content_is "$APP_DIR/venv/marker" old-venv
check test -f "$ROLLBACK/restoring"
check test ! -e "$ROLLBACK/landed"
unset -f sync
if (resume_leftover_rollback_folder; exit 10); then rc=0; else rc=$?; fi
check test "$rc" -eq 0
check_old_install_back
check test ! -e "$ROLLBACK"
''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the restored previous version could not be flushed to disk" in result.stdout
    assert "The previous version's recovery files were kept in:" in result.stdout


def test_uninstaller_repeats_a_failed_flush_of_the_set_aside_folder() -> None:
    result = _run_uninstall_functions(r'''
mkdir -p "$APP_DIR.rollback/app"
sync() { [ "$1" != -f ] || [ "$3" != "$APP_DIR.rollback.discard" ]; }
if detach_rollback_folder; then exit 10; fi
test ! -e "$APP_DIR.rollback" || exit 13
if detach_rollback_folder; then exit 11; fi
sync() { :; }
detach_rollback_folder || exit 12
test -d "$APP_DIR.rollback.discard" || exit 14
''')

    assert result.returncode == 0, result.stdout + result.stderr
