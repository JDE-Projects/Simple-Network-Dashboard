"""Shell contracts for provenance-gated Caddy removal during uninstall."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _find_bash() -> str | None:
    if os.name == "nt":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        if git_bash.exists():
            return str(git_bash)
    return shutil.which("bash")


BASH = _find_bash()


def _run_shell(body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise the Caddy uninstall contracts")

    script = f"""
source ./uninstall.sh
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT
{body}
"""
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


_RESTRICTED_CADDYFILE_SETUP = r'''
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
CADDY_APP_CONFIG="$TEST_ROOT/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf ':80 { respond "shared" }\n%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\nlocalhost { respond "dashboard" }\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
chmod 0640 "$CADDY_CONFIG_PATH"
stat() {
    if [ "${@: -1}" = "$CADDY_APP_CONFIG" ]; then
        printf '0:0:644\n'
    else
        command stat "$@"
    fi
}
caddy() { :; }
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
'''


@pytest.mark.skipif(os.name == "nt", reason="Linux file modes are required")
def test_uninstall_cleanup_preserves_restricted_caddyfile_mode() -> None:
    result = _run_shell(
        _RESTRICTED_CADDYFILE_SETUP
        + r'''
systemctl() { :; }
remove_dashboard_caddy_integration
printf ':80 { respond "shared" }\n' > "$TEST_ROOT/expected"
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$CADDY_APP_CONFIG" ]
[ "$(stat -c %a "$CADDY_CONFIG_PATH")" = 640 ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Linux file modes are required")
def test_uninstall_reload_failure_restore_preserves_restricted_caddyfile_mode() -> None:
    result = _run_shell(
        _RESTRICTED_CADDYFILE_SETUP
        + r'''
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
reload_count=0
systemctl() {
    reload_count=$((reload_count + 1))
    [ "$reload_count" -gt 1 ]
}
if remove_dashboard_caddy_integration; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cmp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
[ "$(stat -c %a "$CADDY_CONFIG_PATH")" = 640 ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Caddy reload failed" in result.stdout


def test_uninstall_failed_publication_and_caddyfile_restore_keeps_backup() -> None:
    result = _run_shell(
        _RESTRICTED_CADDYFILE_SETUP
        + r'''
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
cp() {
    [ "${@: -1}" != "$CADDY_CONFIG_PATH" ] || return 1
    command cp "$@"
}
if remove_dashboard_caddy_integration > "$TEST_ROOT/output"; then exit 10; fi
cat "$TEST_ROOT/output"
backups=("$TEST_ROOT"/.simple-network-dashboard-uninstall-backup.*)
cmp "${backups[0]}" "$TEST_ROOT/original-caddy"
cmp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
grep -Fxq "Caddy backup files were kept at: ${backups[0]}" "$TEST_ROOT/output"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "previous Caddyfile could not be restored" in result.stdout
    assert "kept at" in result.stdout


def test_uninstall_failed_reload_and_app_restore_keeps_backups() -> None:
    result = _run_shell(
        _RESTRICTED_CADDYFILE_SETUP
        + r'''
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
systemctl() { return 1; }
mv() {
    [ "${@: -1}" != "$CADDY_APP_CONFIG" ] || return 1
    command mv "$@"
}
if remove_dashboard_caddy_integration > "$TEST_ROOT/output"; then exit 10; fi
cat "$TEST_ROOT/output"
caddy_backups=("$TEST_ROOT"/.simple-network-dashboard-uninstall-backup.*)
app_backups=("$TEST_ROOT"/.simple-network-dashboard-proxy-backup.*)
cmp "${caddy_backups[0]}" "$TEST_ROOT/original-caddy"
cmp "${app_backups[0]}" "$TEST_ROOT/original-app"
grep -Fxq "Caddy backup files were kept at: ${caddy_backups[0]} and ${app_backups[0]}" "$TEST_ROOT/output"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Caddy reload failed" in result.stdout
    assert "dashboard proxy config could not be restored" in result.stdout
    assert "kept at" in result.stdout


def test_uninstall_failed_reload_with_successful_restore_removes_backups() -> None:
    result = _run_shell(
        _RESTRICTED_CADDYFILE_SETUP
        + r'''
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
systemctl() { return 1; }
if remove_dashboard_caddy_integration; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cmp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
shopt -s nullglob
backups=("$TEST_ROOT"/.simple-network-dashboard-*backup*)
[ "${#backups[@]}" -eq 0 ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Caddy reload failed" in result.stdout
    assert "rollback reload of Caddy also failed" in result.stdout
    assert "kept at" not in result.stdout


def test_blank_or_comment_only_caddyfile_is_safe_to_remove() -> None:
    result = _run_shell(
        """
cat > "$TEST_ROOT/Caddyfile" <<'EOF'
# Caddy configuration left after dashboard removal

    # Another comment
EOF
inspect_caddy_for_cleanup() { CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"; }
CADDY_REMOVAL_ELIGIBLE=true
CADDY_INTENT=remove
caddy_config_is_safe_to_remove
printf 'safe=yes\\n'
"""
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "safe=yes\n"


@pytest.mark.parametrize(
    "caddyfile",
    ["example.test { respond \\\"still in use\\\" }\n", "import /etc/caddy/other-sites.caddy\n"],
)
def test_used_or_foreign_import_caddyfile_is_kept(caddyfile: str) -> None:
    result = _run_shell(
        f"""
printf '%s' '{caddyfile}' > "$TEST_ROOT/Caddyfile"
inspect_caddy_for_cleanup() {{ CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"; }}
CADDY_REMOVAL_ELIGIBLE=true
CADDY_INTENT=remove
if caddy_config_is_safe_to_remove; then exit 10; fi
"""
    )

    assert result.returncode == 0, result.stderr
    assert "Caddy was kept because other sites still use it." in result.stdout


@pytest.mark.parametrize("provenance", ["false", "unknown", ""])
def test_unverified_caddy_provenance_is_never_eligible(provenance: str) -> None:
    result = _run_shell(
        f"""
CADDY_INSTALL_STATE_READ_SUCCEEDED=true
RECORDED_DASHBOARD_INSTALLED_CADDY='{provenance}'
resolve_caddy_removal_eligibility
printf 'eligible=%s\\n' "$CADDY_REMOVAL_ELIGIBLE"
"""
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "eligible=false\n"


def test_remove_caddy_flag_without_verified_provenance_keeps_caddy() -> None:
    result = _run_shell(
        """
CADDY_INSTALL_STATE_READ_SUCCEEDED=true
RECORDED_DASHBOARD_INSTALLED_CADDY=false
parse_uninstall_flags --remove-caddy
resolve_caddy_removal_eligibility
resolve_caddy_removal_intent
printf 'intent=%s\\n' "$CADDY_INTENT"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "no record that this dashboard installed it" in result.stdout
    assert result.stdout.endswith("intent=keep\n")


def test_yes_alone_and_empty_interactive_answer_keep_caddy() -> None:
    result = _run_shell(
        """
CADDY_INSTALL_STATE_READ_SUCCEEDED=true
RECORDED_DASHBOARD_INSTALLED_CADDY=true
parse_uninstall_flags --yes
resolve_caddy_removal_eligibility
resolve_caddy_removal_intent
printf 'yes_intent=%s\\n' "$CADDY_INTENT"
parse_uninstall_flags
resolve_caddy_removal_eligibility
resolve_caddy_removal_intent <<< ''
printf 'interactive_intent=%s\\n' "$CADDY_INTENT"
"""
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "yes_intent=keep\ninteractive_intent=keep\n"


def test_caddy_removal_uses_purge_and_leaves_account_cleanup_to_package() -> None:
    # Purge clears the service masks a plain remove leaves, which would make a
    # later install.sh refuse. The caddy account is deleted by the package's own
    # purge script, never by the uninstaller directly.
    result = _run_shell(
        """
CALLS="$TEST_ROOT/calls"
systemctl() { printf 'systemctl:%s\\n' "$*" >> "$CALLS"; return 1; }
apt-get() { printf 'apt-get:%s\\n' "$*" >> "$CALLS"; }
rm() { printf 'rm:%s\\n' "$*" >> "$CALLS"; }
userdel() { printf 'userdel:%s\\n' "$*" >> "$CALLS"; }
groupdel() { printf 'groupdel:%s\\n' "$*" >> "$CALLS"; }
[() {
    if builtin test "$1" = -e && builtin test "$2" = /var/lib/caddy; then return 0; fi
    if builtin test "$1" = -d && builtin test "$2" = /var/lib/caddy; then return 0; fi
    if builtin test "$1" = -L && builtin test "$2" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = ! && builtin test "$2" = -e && builtin test "$3" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = ! && builtin test "$2" = -d && builtin test "$3" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = ! && builtin test "$2" = -L && builtin test "$3" = /var/lib/caddy; then return 0; fi
    builtin [ "$@"
}
remove_dashboard_caddy
cat "$CALLS"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "apt-get:-o DPkg::Lock::Timeout=300 purge -y caddy" in result.stdout
    assert "apt-get:remove" not in result.stdout
    assert "autoremove" not in result.stdout
    assert "rm:-rf -- /var/lib/caddy" in result.stdout
    assert "rm:-f -- /etc/apt/sources.list.d/caddy-stable.list /usr/share/keyrings/caddy-stable-archive-keyring.gpg" in result.stdout
    assert "userdel:" not in result.stdout
    assert "groupdel:" not in result.stdout
    assert "Caddy, its certificate store, and its caddy service account were removed." in result.stdout


# "failed": the package was not removed, so a rerun can still finish the job.
# "incomplete": the package was removed but a leftover could not be deleted.
@pytest.mark.parametrize(("failure", "status"), [("remove", "failed"), ("home", "incomplete")])
def test_caddy_removal_failure_is_loud_and_never_claims_success(failure: str, status: str) -> None:
    result = _run_shell(
        f"""
apt-get() {{ [ '{failure}' = remove ] && return 1; return 0; }}
rm() {{
    if [ '{failure}' = home ] && [ "$1" = -rf ] && [ "$3" = /var/lib/caddy ]; then return 1; fi
    return 0
}}
[() {{
    if builtin test "$1" = -e && builtin test "$2" = /var/lib/caddy; then return 0; fi
    if builtin test "$1" = -d && builtin test "$2" = /var/lib/caddy; then return 0; fi
    if builtin test "$1" = -L && builtin test "$2" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = ! && builtin test "$2" = -e && builtin test "$3" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = ! && builtin test "$2" = -d && builtin test "$3" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = ! && builtin test "$2" = -L && builtin test "$3" = /var/lib/caddy; then return 0; fi
    builtin [ "$@"
}}
if remove_dashboard_caddy; then exit 10; fi
printf 'status=%s\\n' "$CADDY_REMOVAL_STATUS"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "Error: Caddy cleanup incomplete:" in result.stdout
    assert "were removed." not in result.stdout
    assert result.stdout.endswith(f"status={status}\n")


def test_caddy_purge_hides_only_the_mail_spool_notice() -> None:
    # The purge script's userdel reports a missing mail spool for the caddy
    # account. That one line is dropped; all other package output still shows.
    result = _run_shell(
        """
systemctl() { return 1; }
apt-get() {
    echo "Purging configuration files for caddy (2.11.7)"
    printf 'userdel: caddy mail spool (/var/mail/caddy) not found\\r\\n'
    echo "userdel: caddy mail spool (/var/spool/mail/caddy) not found" >&2
    echo "dpkg: warning: something else" >&2
}
rm() { return 0; }
remove_dashboard_caddy
printf 'status=%s\\n' "$CADDY_REMOVAL_STATUS"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "mail spool" not in result.stdout + result.stderr
    assert "Purging configuration files for caddy" in result.stdout
    assert "dpkg: warning: something else" in result.stdout
    assert "status=removed\n" in result.stdout


def test_caddy_removal_treats_already_removed_store_as_success() -> None:
    # apt-get purge deletes /var/lib/caddy and /etc/caddy via package hooks
    # before this code runs. An already-absent path must count as success, not a
    # false failure, and the apt source files must still be removed.
    result = _run_shell(
        """
CALLS="$TEST_ROOT/calls"
systemctl() { return 1; }
apt-get() { printf 'apt-get:%s\\n' "$*" >> "$CALLS"; return 0; }
rm() { printf 'rm:%s\\n' "$*" >> "$CALLS"; return 0; }
[() {
    if builtin test "$1" = -e && builtin test "$2" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = -L && builtin test "$2" = /var/lib/caddy; then return 1; fi
    if builtin test "$1" = ! && builtin test "$2" = -e && builtin test "$3" = /var/lib/caddy; then return 0; fi
    if builtin test "$1" = ! && builtin test "$2" = -L && builtin test "$3" = /var/lib/caddy; then return 0; fi
    builtin [ "$@"
}
remove_dashboard_caddy
printf 'status=%s\\n' "$CADDY_REMOVAL_STATUS"
cat "$CALLS"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "Error:" not in result.stdout
    assert "rm:-rf -- /var/lib/caddy" not in result.stdout
    assert "rm:-f -- /etc/apt/sources.list.d/caddy-stable.list /usr/share/keyrings/caddy-stable-archive-keyring.gpg" in result.stdout
    assert "status=removed\n" in result.stdout
