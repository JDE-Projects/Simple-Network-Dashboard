"""Shell contracts for durable and resumable uninstall markers."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
GIT_BASH = Path(r"C:\Program Files\Git\bin\bash.exe")
BASH = str(GIT_BASH) if os.name == "nt" and GIT_BASH.exists() else shutil.which("bash")


def run_shell(tmp_path: Path, body: str, script: str = "uninstall.sh") -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise uninstall markers")
    root = 'TEST_ROOT=$(cygpath -u "$1")' if os.name == "nt" else 'TEST_ROOT="$1"'
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", f"source ./{script}\n{root}\n{body}", "test", str(tmp_path)],
        cwd=ROOT, text=True, capture_output=True, check=False,
        env={**os.environ, "MSYS": "winsymlinks:lnk"} if os.name == "nt" else None,
    )


SETUP = r'''
APP_DIR="$TEST_ROOT/app"
DATA_DIR="$TEST_ROOT/data"
LOG_DIR="$TEST_ROOT/logs"
RESET_COMMAND="$TEST_ROOT/reset"
INSTALL_STATE="$TEST_ROOT/state/install-state"
UNINSTALL_MARKER="$TEST_ROOT/state/uninstalling"
CADDY_APP_CONFIG="$TEST_ROOT/proxy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
CADDY_HOME="$TEST_ROOT/caddy-home"
CADDY_CONFIG_DIR="$TEST_ROOT/caddy-config"
CADDY_APT_SOURCE="$TEST_ROOT/caddy-source"
CADDY_APT_KEYRING="$TEST_ROOT/caddy-keyring"
SERVICE_NAME="snd-marker-test-$$"
mkdir -p "$APP_DIR" "$DATA_DIR" "$LOG_DIR" "$TEST_ROOT/state"
require_root() { :; }
take_setup_lock() { :; }
SUDO_USER=tester
MOCK_USER=false
MOCK_GROUP=false
MOCK_GID=998
id() {
    case "$1" in
        -gn) echo tester ;;
        snd) [ "$MOCK_USER" = true ] ;;
        -u) [ "$MOCK_USER" = true ] && echo 999 ;;
        -g) [ "$MOCK_USER" = true ] && echo "$MOCK_GID" ;;
        *) return 1 ;;
    esac
}
getent() {
    if [ "$1" = group ] && [ "$MOCK_GROUP" = true ]; then
        printf 'snd:x:%s:\n' "$MOCK_GID"
    else
        return 2
    fi
}
stat() { echo 0:0:600; }
chown() { :; }
sync() { echo "sync:$*" >> "$TEST_ROOT/calls"; }
systemctl() {
    echo "systemctl:$*" >> "$TEST_ROOT/calls"
    case "$1" in daemon-reload|reset-failed) return 0 ;; *) return 1 ;; esac
}
userdel() { echo userdel >> "$TEST_ROOT/calls"; MOCK_USER=false; }
groupdel() { echo groupdel >> "$TEST_ROOT/calls"; MOCK_GROUP=false; }
remove_dashboard_ufw_rules() { :; }
read_caddy_package_state() { CADDY_PACKAGE_STATE=installed; }
caddy_config_is_safe_to_remove() { :; }
remove_dashboard_caddy() { echo purge >> "$TEST_ROOT/calls"; CADDY_REMOVAL_STATUS=removed; }
seed_marker() { printf 'caddy_intent=%s\naccount_deletion=%s\n' "$1" "$2" > "$UNINSTALL_MARKER"; }
seed_record() { printf 'RECORD_VERSION=2\nSND_UID=999\nSND_GID=998\nDASHBOARD_INSTALLED_CADDY=%s\n' "$1" > "$INSTALL_STATE"; }
'''


def run_uninstall(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    return run_shell(tmp_path, SETUP + body)


def assert_status(result: subprocess.CompletedProcess[str], status: int = 0) -> None:
    assert result.returncode == status, result.stdout + result.stderr


def marker(tmp_path: Path) -> Path:
    return tmp_path / "state" / "uninstalling"


def calls(tmp_path: Path) -> list[str]:
    path = tmp_path / "calls"
    return path.read_text().splitlines() if path.exists() else []


INSTALL_SETUP = r'''
UNINSTALL_MARKER="$TEST_ROOT/uninstalling"
take_setup_lock() { :; }
eval "$(declare -f main | sed 's/"$EUID" -ne 0/0 -ne 0/')"
parse_install_arguments() { echo parsed >> "$TEST_ROOT/calls"; return 1; }
'''


def test_installer_refuses_when_marker_present(tmp_path):
    result = run_shell(tmp_path, INSTALL_SETUP + '\ntouch "$UNINSTALL_MARKER"\nmain --invalid\n', "install.sh")
    assert_status(result, 1)
    assert "sudo bash uninstall.sh --yes" in result.stdout
    assert "Nothing was changed" in result.stdout
    assert calls(tmp_path) == []


def test_installer_refuses_when_marker_is_link(tmp_path):
    result = run_shell(tmp_path, INSTALL_SETUP + r'''
ln -s "$TEST_ROOT/missing" "$UNINSTALL_MARKER" || exit 77
[ -L "$UNINSTALL_MARKER" ] || exit 77
main --invalid
''', "install.sh")
    if result.returncode == 77:
        pytest.skip("Symbolic links unavailable in this Bash environment")
    assert_status(result, 1)
    assert "sudo bash uninstall.sh --yes" in result.stdout
    assert "Nothing was changed" in result.stdout
    assert calls(tmp_path) == []


def test_marker_written_before_rollback_detach(tmp_path):
    result = run_uninstall(tmp_path, r'''
detach_rollback_folder() {
    [ -f "$UNINSTALL_MARKER" ] && grep -Fxq caddy_intent=keep "$UNINSTALL_MARKER" \
        && grep -Fxq account_deletion=pending "$UNINSTALL_MARKER" && echo detached
}
main --yes
''')
    assert_status(result)
    assert "detached" in result.stdout


def test_marker_write_failure_removes_nothing(tmp_path):
    result = run_uninstall(tmp_path, r'''
mv() { return 1; }
detach_rollback_folder() { echo detach-called; }
remove_dashboard_caddy_integration() { echo removal-called; }
main --yes
''')
    assert_status(result, 1)
    assert "Nothing was removed" in result.stdout
    assert "detach-called" not in result.stdout
    assert "removal-called" not in result.stdout
    assert (tmp_path / "app").is_dir()


def test_rerun_uses_recorded_remove_intent_with_yes(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_marker remove pending
seed_record true
detach_rollback_folder() { echo "intent=$CADDY_INTENT"; }
read() { echo unexpected-prompt >&2; return 1; }
main --yes
''')
    assert_status(result)
    assert "intent=remove" in result.stdout
    assert "unexpected-prompt" not in result.stderr
    assert "purge" in calls(tmp_path)


def test_rerun_remove_caddy_flag_upgrades_keep(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_marker keep pending
seed_record true
detach_rollback_folder() {
    [ "$CADDY_INTENT" = remove ] && grep -Fxq caddy_intent=remove "$UNINSTALL_MARKER"
}
main --yes --remove-caddy
''')
    assert_status(result)
    assert "purge" in calls(tmp_path)


def test_rerun_without_verified_record_never_removes_caddy(tmp_path):
    result = run_uninstall(tmp_path, 'seed_marker remove pending\nmain --yes\n')
    assert_status(result)
    assert "Caddy will be kept" in result.stdout
    assert "purge" not in calls(tmp_path)


def test_account_deletion_marks_started_before_userdel(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_record false
MOCK_USER=true
MOCK_GROUP=true
userdel() {
    grep -Fxq account_deletion=started "$UNINSTALL_MARKER" || return 1
    echo userdel >> "$TEST_ROOT/calls"
    MOCK_USER=false
}
main --yes
''')
    assert_status(result)
    assert "userdel" in calls(tmp_path)
    assert not (tmp_path / "state" / "install-state").exists()


def test_rerun_started_removes_leftover_matching_group_and_record(tmp_path):
    result = run_uninstall(tmp_path, 'seed_marker keep started\nseed_record false\nMOCK_GROUP=true\nmain --yes\n')
    assert_status(result)
    assert "groupdel" in calls(tmp_path)
    assert "userdel" not in calls(tmp_path)
    assert not (tmp_path / "state" / "install-state").exists()


def test_rerun_started_both_gone_removes_record(tmp_path):
    result = run_uninstall(tmp_path, 'seed_marker keep started\nseed_record false\nmain --yes\n')
    assert_status(result)
    assert not (tmp_path / "state" / "install-state").exists()
    assert "groupdel" not in calls(tmp_path)


def test_rerun_started_mismatched_group_kept(tmp_path):
    result = run_uninstall(tmp_path, 'seed_marker keep started\nseed_record false\nMOCK_GROUP=true\nMOCK_GID=1000\nmain --yes\n')
    assert_status(result, 1)
    assert "GID does not match" in result.stdout
    assert "groupdel" not in calls(tmp_path)
    assert (tmp_path / "state" / "install-state").exists()
    assert marker(tmp_path).exists()


def test_without_started_missing_snd_keeps_record(tmp_path):
    result = run_uninstall(tmp_path, 'seed_marker keep pending\nseed_record false\nmain --yes\n')
    assert_status(result)
    assert "Retaining snd user and group" in result.stdout
    assert (tmp_path / "state" / "install-state").exists()
    assert "groupdel" not in calls(tmp_path)


RESUME_CADDY = r'''
seed_marker keep pending
printf '# retained configuration\n' > "$CADDY_CONFIG_PATH"
caddy() { :; }
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
systemctl() {
    echo "systemctl:$*" >> "$TEST_ROOT/calls"
    case "$1 $2 $3" in
        'is-active --quiet caddy') return 0 ;;
        'reload caddy ') return "${RELOAD_STATUS:-0}" ;;
        'daemon-reload  '|'reset-failed '*) return 0 ;;
        *) return 1 ;;
    esac
}
'''


def test_resume_reloads_caddy_when_nothing_left(tmp_path):
    result = run_uninstall(tmp_path, RESUME_CADDY + '\nmain --yes\n')
    assert_status(result)
    assert "systemctl:reload caddy" in calls(tmp_path)


def test_resumed_uninstall_removes_abandoned_temp_files(tmp_path):
    result = run_uninstall(tmp_path, RESUME_CADDY + r'''
working="$TEST_ROOT/.simple-network-dashboard-uninstall.Ab12Cd"
backup="$TEST_ROOT/.simple-network-dashboard-uninstall-backup.Ab12Cd"
printf 'working copy' > "$working"
printf 'saved configuration' > "$backup"
main --yes
''')
    assert_status(result)
    assert not (tmp_path / ".simple-network-dashboard-uninstall.Ab12Cd").exists()
    assert (tmp_path / ".simple-network-dashboard-uninstall-backup.Ab12Cd").read_text() == "saved configuration"
    assert any(line.strip().endswith(f"/{tmp_path.name}/.simple-network-dashboard-uninstall-backup.Ab12Cd")
               for line in result.stdout.splitlines())
    assert "interrupted or failed run" in result.stdout
    assert "systemctl:reload caddy" in calls(tmp_path)
    assert not marker(tmp_path).exists()


def test_resume_reload_failure_fails_caddy_step(tmp_path):
    result = run_uninstall(tmp_path, RESUME_CADDY + '\nRELOAD_STATUS=1\nmain --yes\n')
    assert_status(result, 1)
    assert "Caddy reload failed" in result.stdout
    assert marker(tmp_path).exists()
    assert "sudo bash uninstall.sh --yes" in result.stdout


def test_daemon_reload_runs_when_unit_already_gone(tmp_path):
    result = run_uninstall(tmp_path, '\n[ ! -e "/etc/systemd/system/$SERVICE_NAME.service" ]\nmain --yes\n')
    assert_status(result)
    assert "systemctl:daemon-reload" in calls(tmp_path)
    assert any(call.startswith("systemctl:reset-failed") for call in calls(tmp_path))


def test_marker_cleared_on_success_and_state_dir_removed(tmp_path):
    result = run_uninstall(tmp_path, r'''
rm() {
    if [ "${@: -1}" = "$UNINSTALL_MARKER" ]; then
        echo clear >> "$TEST_ROOT/calls"
    fi
    command rm "$@"
}
main --yes
''')
    assert_status(result)
    assert not marker(tmp_path).exists()
    assert not marker(tmp_path).parent.exists()
    history = calls(tmp_path)
    assert history[history.index("clear") - 1].startswith("sync:-f -- ")


def test_marker_cleared_when_only_ufw_failed(tmp_path):
    result = run_uninstall(tmp_path, '\nremove_dashboard_ufw_rules() { return 1; }\nmain --yes\n')
    assert_status(result, 1)
    assert not marker(tmp_path).exists()
    assert "sudo ufw status numbered" in result.stdout


def test_final_uninstall_flush_failure_reports_unconfirmed_removal(tmp_path):
    result = run_uninstall(tmp_path, r'''
flush_filesystem() {
    if [ "$*" = "$UNINSTALL_MARKER" ] && [ ! -e "$UNINSTALL_MARKER" ]; then
        printf failed > "$TEST_ROOT/final-flush"
        return 1
    fi
}
main --yes
''')
    assert not (tmp_path / "app").exists()
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "logs").exists()
    assert not marker(tmp_path).parent.exists()
    assert_status(result, 1)
    assert (tmp_path / "final-flush").read_text() == "failed"
    assert "has been removed" not in result.stdout
    assert "the disk could not confirm" in result.stdout
    assert "sudo bash uninstall.sh --yes" in result.stdout


def test_uninstall_announces_success_after_marker_removal_is_flushed(tmp_path):
    result = run_uninstall(tmp_path, r'''
flush_filesystem() {
    if [ "$*" = "$UNINSTALL_MARKER" ] && [ ! -e "$UNINSTALL_MARKER" ]; then
        [ ! -e "${UNINSTALL_MARKER%/*}" ] || exit 10
        printf flushed > "$TEST_ROOT/final-flush"
    fi
}
echo() {
    if [ "$*" = "Simple Network Dashboard has been removed." ]; then
        [ ! -e "$UNINSTALL_MARKER" ] && [ -f "$TEST_ROOT/final-flush" ] || exit 11
    fi
    builtin echo "$@"
}
main --yes
''')
    assert_status(result)
    assert not (tmp_path / "app").exists()
    assert not marker(tmp_path).parent.exists()
    assert "Simple Network Dashboard has been removed." in result.stdout


def test_marker_kept_when_caddy_failed(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_record true
remove_dashboard_caddy() { CADDY_REMOVAL_STATUS=failed; return 1; }
main --yes --remove-caddy
''')
    assert_status(result, 1)
    assert marker(tmp_path).exists()
    assert "sudo bash uninstall.sh --yes --remove-caddy" in result.stdout
    assert "uninstall is not finished" in result.stdout


def test_marker_kept_when_caddy_incomplete_lists_paths(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_record true
mkdir "$CADDY_HOME" "$CADDY_CONFIG_DIR"
touch "$CADDY_APT_SOURCE" "$CADDY_APT_KEYRING"
remove_dashboard_caddy() { CADDY_REMOVAL_STATUS=incomplete; return 1; }
main --yes --remove-caddy
''')
    assert_status(result, 1)
    assert marker(tmp_path).exists()
    for path in ("caddy-home", "caddy-config", "caddy-source", "caddy-keyring"):
        assert f"/{path}" in result.stdout
    assert "Remove them by hand" in result.stdout
    assert "sudo bash uninstall.sh --yes" in result.stdout


def test_remove_install_state_keeps_dir_while_marker_present(tmp_path):
    result = run_uninstall(tmp_path, 'seed_marker keep pending\nseed_record false\nremove_install_state\n')
    assert_status(result)
    assert marker(tmp_path).exists()
    assert not (tmp_path / "state" / "install-state").exists()


def test_discarded_rollback_message_says_rerun_uninstaller(tmp_path):
    result = run_uninstall(tmp_path, 'mkdir "$APP_DIR.rollback.discard"\nreport_discarded_rollback_folder\n')
    assert_status(result)
    assert "sudo bash uninstall.sh --yes" in result.stdout
    assert "uninstall is not finished" in result.stdout
    assert "installer will not restore" not in result.stdout


def test_rerun_partial_caddy_with_missing_service_offers_working_recovery(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_marker remove pending
seed_record true
caddy() { :; }
read_caddy_package_state() { CADDY_PACKAGE_STATE=partial; }
systemctl() {
    if [ "$1" = show ]; then echo not-found; else return 1; fi
}
main --yes
''')
    assert_status(result, 1)
    assert "sudo apt-get purge caddy" in result.stdout
    assert "sudo bash uninstall.sh --yes --remove-caddy" in result.stdout
    assert marker(tmp_path).exists()
    assert (tmp_path / "app").is_dir()


def test_incomplete_caddy_retains_record_until_leftovers_are_cleared(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_record true
MOCK_USER=true
MOCK_GROUP=true
mkdir "$CADDY_HOME"
remove_dashboard_caddy() { CADDY_REMOVAL_STATUS=incomplete; return 1; }
status=0
(main --yes --remove-caddy) || status=$?
[ "$status" = 1 ]
[ -f "$INSTALL_STATE" ] && [ -f "$UNINSTALL_MARKER" ]
grep -Fxq account_deletion=started "$UNINSTALL_MARKER"
MOCK_USER=false
MOCK_GROUP=false
read_caddy_package_state() { CADDY_PACKAGE_STATE=absent; }
status=0
(main --yes) || status=$?
[ "$status" = 1 ]
[ -f "$INSTALL_STATE" ] && [ -f "$UNINSTALL_MARKER" ]
rmdir "$CADDY_HOME"
main --yes
''')
    assert_status(result)
    assert not marker(tmp_path).exists()
    assert not (tmp_path / "state" / "install-state").exists()
    assert "Caddy is no longer installed" in result.stdout


def test_marker_creation_flushes_file_before_rename(tmp_path):
    result = run_uninstall(tmp_path, r'''
rmdir "${UNINSTALL_MARKER%/*}"
mv() {
    if [ "${@: -1}" = "$UNINSTALL_MARKER" ]; then
        grep -Fqx "sync:${@: -2:1}" "$TEST_ROOT/calls" || return 1
        echo publish-marker >> "$TEST_ROOT/calls"
    fi
    command mv "$@"
}
detach_rollback_folder() {
    [ -f "$UNINSTALL_MARKER" ] && [ "$(tail -n 1 "$TEST_ROOT/calls")" = "sync:-f -- $UNINSTALL_MARKER" ]
}
main --yes
''')
    assert_status(result)
    history = calls(tmp_path)
    assert history[history.index("publish-marker") + 1].startswith("sync:-f -- ")


def test_failed_marker_flush_removes_nothing(tmp_path):
    result = run_uninstall(tmp_path, r'''
sync() { [ "$1" != -f ] || [ "${@: -1}" != "$UNINSTALL_MARKER" ]; }
main --yes
''')
    assert_status(result, 1)
    assert "could not write uninstall marker" in result.stdout
    assert (tmp_path / "app").is_dir()
    assert (tmp_path / "data").is_dir()


def test_failed_backup_flush_removes_nothing(tmp_path):
    result = run_uninstall(tmp_path, r'''
has_private_config() { return 0; }
create_private_backup_dir() { BACKUP_DIR="$TEST_ROOT/backup"; mkdir "$BACKUP_DIR"; }
backup_private_config() { :; }
finalize_private_backup_dir() { :; }
sync() { [ "$1" != -f ] || [ "${@: -1}" != "$TEST_ROOT/backup" ]; }
main --yes
''')
    assert_status(result, 1)
    assert "configuration backup could not be completed safely. Nothing was removed." in result.stdout
    assert "Config backed up to" not in result.stdout
    assert (tmp_path / "app").is_dir()
    assert (tmp_path / "data").is_dir()
    assert not marker(tmp_path).exists()


def test_failed_account_flush_keeps_the_record_and_a_rerun_finishes(tmp_path):
    result = run_uninstall(tmp_path, r'''
seed_record false
MOCK_USER=true
MOCK_GROUP=true
sync() { [ "$1" != -f ] || [ "${@: -1}" != /etc ]; }
if (main --yes); then exit 10; else [ "$?" -eq 1 ] || exit 11; fi
[ -f "$INSTALL_STATE" ] && [ -f "$UNINSTALL_MARKER" ] || exit 12
MOCK_USER=false
MOCK_GROUP=false
sync() { :; }
main --yes
''')
    assert_status(result)
    assert "could not flush snd account deletion" in result.stdout
    assert not marker(tmp_path).exists()


@pytest.mark.parametrize("name", [
    "app", "data", "logs", "reset", "state", "caddy-home", "caddy-source", "caddy-keyring", "proxy", "Caddyfile",
])
def test_failed_removal_flush_keeps_the_marker_and_a_rerun_finishes(tmp_path, name):
    result = run_uninstall(tmp_path, f"bad={name}\n" + r'''
# Sees the original paths, so each one can fail on its own.
flush_filesystem() {
    local path
    [ "$#" -gt 1 ] || return 0
    for path in "$@"; do
        case "$path" in "$TEST_ROOT/$bad"|"$TEST_ROOT/$bad"/*) return 1 ;; esac
    done
}
if (main --yes); then exit 10; else [ "$?" -eq 1 ] || exit 11; fi
[ -f "$UNINSTALL_MARKER" ] || exit 12
bad=none
main --yes
''')
    assert_status(result)
    assert "could not flush the removal to disk" in result.stdout
    assert not marker(tmp_path).exists()
