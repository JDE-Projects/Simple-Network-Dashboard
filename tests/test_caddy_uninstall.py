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
    [ "$1" = reload ] || return 0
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
mv() {
    [ "${@: -1}" != "$CADDY_CONFIG_PATH" ] || return 1
    command mv "$@"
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
systemctl() { [ "$1" = is-active ]; }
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
systemctl() { [ "$1" = is-active ]; }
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


@pytest.mark.parametrize(
    ("exit_code", "output", "executable", "expected"),
    [
        (1, "", False, "absent"),
        (0, "not-installed ok", False, "absent"),
        (0, "installed ok", True, "installed"),
        (0, "installed ok", False, "partial"),
        (0, "installed reinstreq", True, "partial"),
        (0, "config-files ok", False, "partial"),
        (0, "half-installed reinstreq", False, "partial"),
        (0, "half-configured ok", True, "partial"),
        (0, "unpacked ok", True, "partial"),
        (0, "triggers-awaited ok", True, "partial"),
        (0, "triggers-pending ok", True, "partial"),
        (2, "installed ok", True, "unknown"),
        (0, "garbage", False, "unknown"),
        (0, "installed garbage", True, "unknown"),
    ],
)
def test_caddy_package_state_reads_dpkg(
    exit_code: int, output: str, executable: bool, expected: str
) -> None:
    result = _run_shell(
        f'''
dpkg-query() {{
    if [[ "$#" != 3 || "$1" != -W || "$2" != '-f=${{db:Status-Status}} ${{db:Status-Eflag}}' || "$3" != caddy ]]; then
        echo unexpected-dpkg-query >&2
        return 2
    fi
    : > "$TEST_ROOT/dpkg-query-called"
    printf '%s' '{output}'
    return {exit_code}
}}
[() {{
    if builtin test "$1" = -x && builtin test "$2" = /usr/bin/caddy; then
        return {0 if executable else 1}
    fi
    builtin [ "$@"
}}
read_caddy_package_state
[ -f "$TEST_ROOT/dpkg-query-called" ]
printf 'state=%s\\n' "$CADDY_PACKAGE_STATE"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "unexpected-dpkg-query" not in result.stderr
    assert result.stdout == f"state={expected}\n"


@pytest.mark.parametrize("path", ["/var/lib/caddy", "/etc/caddy"])
@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_remove_dashboard_caddy_refuses_unsafe_paths_before_purge(path: str, kind: str) -> None:
    result = _run_shell(
        f'''
systemctl() {{ return 1; }}
apt-get() {{ echo purge-called; return 0; }}
rm() {{ return 0; }}
[() {{
    if builtin test "$2" = '{path}'; then
        case "$1" in
            -e) return 0 ;;
            -L) return {0 if kind == "symlink" else 1} ;;
            -d) return 1 ;;
        esac
    fi
    if builtin test "$1" = ! && builtin test "$3" = '{path}'; then
        case "$2" in
            -e) return 1 ;;
            -L) return {1 if kind == "symlink" else 0} ;;
            -d) return 0 ;;
        esac
    fi
    builtin [ "$@"
}}
status=0
remove_dashboard_caddy || status=$?
printf 'status=%s return=%s\\n' "$CADDY_REMOVAL_STATUS" "$status"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "purge-called" not in result.stdout
    assert "status=failed return=1" in result.stdout
    assert f"path {path} was unsafe" in result.stdout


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


_GLOBAL_BLOCK_SETUP = r'''
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
CADDY_APP_CONFIG="$TEST_ROOT/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
GLOBAL_MARKER="# Simple Network Dashboard managed global options v1"
printf '%s\n{\n    auto_https disable_redirects\n}\n\n' "$GLOBAL_MARKER" > "$CADDY_CONFIG_PATH"
add_dashboard_import() {
    printf '%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" >> "$CADDY_CONFIG_PATH"
    printf '%s\nlocalhost { respond "dashboard" }\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
}
stat() { printf '0:0:644\n'; }
caddy() { echo validate >> "$TEST_ROOT/calls"; }
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
active=true
systemctl() {
    echo "$*" >> "$TEST_ROOT/calls"
    case "$1" in
        is-active) [ "$active" = true ] ;;
        reload) return 0 ;;
        *) return 1 ;;
    esac
}
CADDY_REMOVAL_ELIGIBLE=true
CADDY_INTENT=remove
'''


def test_dashboard_only_global_block_removed() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
add_dashboard_import
active=false
remove_dashboard_caddy_integration
[ ! -s "$CADDY_CONFIG_PATH" ]
[ ! -e "$CADDY_APP_CONFIG" ]
caddy_config_is_safe_to_remove
printf 'validate\nis-active --quiet caddy\nis-failed --quiet caddy\n' > "$TEST_ROOT/expected-calls"
cmp "$TEST_ROOT/calls" "$TEST_ROOT/expected-calls"
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_shared_global_block_kept() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
printf 'example.test { respond "shared" }\n' >> "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
add_dashboard_import
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$CADDY_APP_CONFIG" ]
if caddy_config_is_safe_to_remove; then exit 10; fi
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("Caddy's global options block added by the dashboard was kept because other Caddy configuration remains.") == 1
    assert "Caddy was kept because other sites still use it." in result.stdout


@pytest.mark.parametrize("block", [
    r'{\n    auto_https disable_redirects\n    debug\n}\n\n',
    r'{\n    # extra comment\n    auto_https disable_redirects\n}\n\n',
    r'{\n    auto_https disable_redirects\n',
    r'\n{\n    auto_https disable_redirects\n}\n\n',
    r'{\n    auto_https disable_redirects\n}\r\n\n',
])
def test_changed_global_block_kept(block: str) -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + f'''
printf '%s\\n%b' "$GLOBAL_MARKER" '{block}' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
add_dashboard_import
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$CADDY_APP_CONFIG" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("Caddy's global options block added by the dashboard was kept because it has been changed.") == 1


def test_unmarked_global_block_kept() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
printf '{\n    auto_https disable_redirects\n}\n\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
add_dashboard_import
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$CADDY_APP_CONFIG" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("managed_import", [True, False])
def test_crlf_global_block_kept(managed_import: bool) -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
printf '%s\r\n{\r\n    auto_https disable_redirects\r\n}\r\n\r\n' "$GLOBAL_MARKER" > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
''' + ('add_dashboard_import\n' if managed_import else '') + r'''
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$CADDY_APP_CONFIG" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "was kept because it has been changed." in result.stdout


def test_global_block_after_managed_import_kept() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
: > "$CADDY_CONFIG_PATH"
add_dashboard_import
cat "$TEST_ROOT/expected" >> "$CADDY_CONFIG_PATH"
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$CADDY_APP_CONFIG" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "was kept because it has been changed." in result.stdout


def test_shared_leftover_global_block_returns_without_changes() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
printf 'example.test { respond "shared" }' >> "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$TEST_ROOT/calls" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "was kept because other Caddy configuration remains." in result.stdout


def test_global_block_removed_preserving_admin_comments() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
printf '# Admin comment\n%s\n{\n\t auto_https disable_redirects \t\n  }\t\n\n\n# After block\n' "$GLOBAL_MARKER" > "$CADDY_CONFIG_PATH"
printf '# Admin comment\n\n# After block\n' > "$TEST_ROOT/expected"
add_dashboard_import
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
caddy_config_is_safe_to_remove
''')
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("active", [True, False])
def test_leftover_global_block_removed(active: bool) -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + f'''
active={str(active).lower()}
remove_dashboard_caddy_integration
[ ! -s "$CADDY_CONFIG_PATH" ]
cat "$TEST_ROOT/calls"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == (
        ["validate", "is-active --quiet caddy", "reload caddy"]
        if active
        else [
            "Caddy is not running, so it was left stopped. It will use the cleaned configuration when it next starts.",
            "validate",
            "is-active --quiet caddy",
            "is-failed --quiet caddy",
        ]
    )


def test_dashboard_import_is_never_left_without_its_proxy_config() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
add_dashboard_import
check_pair() {
    if grep -Fxq "$CADDY_IMPORT_LINE" "$CADDY_CONFIG_PATH" && [ ! -f "$CADDY_APP_CONFIG" ]; then
        echo broken-pair
    fi
}
# Every file move is a point where a power cut could stop the run.
mv() {
    local moved=0
    check_pair
    command mv "$@" || moved=$?
    check_pair
    echo moved
    return "$moved"
}
reloads=0
systemctl() {
    case "$1" in
        is-active) return 0 ;;
        reload) reloads=$((reloads + 1)); [ "$reloads" -gt 1 ] ;;
        *) return 1 ;;
    esac
}
if remove_dashboard_caddy_integration; then exit 10; fi
[ -f "$CADDY_APP_CONFIG" ] || exit 11
grep -Fxq "$CADDY_IMPORT_LINE" "$CADDY_CONFIG_PATH" || exit 12
remove_dashboard_caddy_integration || exit 13
[ ! -e "$CADDY_APP_CONFIG" ] || exit 14
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "broken-pair" not in result.stdout
    # Four moves in the run that is undone, two in the run that succeeds.
    assert result.stdout.splitlines().count("moved") == 6


# "import-left" is an import whose proxy config is already gone;
# "proxy-left" is a proxy config that nothing imports any more.
@pytest.mark.parametrize("cutoff", ["none", "import-left", "proxy-left"])
@pytest.mark.parametrize("state", ["stopped", "failed", "will-not-start"])
def test_cleanup_finishes_when_caddy_is_not_running(cutoff: str, state: str) -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + f'''
cutoff={cutoff}
state={state}
''' + r'''
printf 'example.test { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
add_dashboard_import
case "$cutoff" in
    import-left) rm -- "$CADDY_APP_CONFIG" ;;
    proxy-left) cp "$TEST_ROOT/expected" "$CADDY_CONFIG_PATH" ;;
esac
[ "$cutoff" = none ] || MARKER_EXISTED=true
systemctl() {
    echo "$*" >> "$TEST_ROOT/calls"
    case "$1" in
        is-failed) [ "$state" != stopped ] ;;
        start)
            cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected" || exit 11
            [ "$state" = failed ]
            ;;
        *) return 1 ;;
    esac
}
remove_dashboard_caddy_integration || exit 12
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected" || exit 13
[ ! -e "$CADDY_APP_CONFIG" ] || exit 14
if grep -q reload "$TEST_ROOT/calls"; then exit 15; fi
echo "starts=$(grep -c '^start caddy$' "$TEST_ROOT/calls")"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"starts={0 if state == 'stopped' else 1}" in result.stdout
    message = {
        "stopped": "Caddy is not running, so it was left stopped.",
        "failed": "it was started again with the cleaned configuration.",
        "will-not-start": "Warning: Caddy had failed and could not be started again.",
    }[state]
    assert message in result.stdout


@pytest.mark.parametrize(
    ("resuming", "failed", "starts"),
    [(True, True, 1), (True, False, 0), (False, True, 0)],
)
def test_resume_starts_failed_caddy_when_configuration_is_already_clean(
    resuming: bool, failed: bool, starts: int
) -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + f'''
MARKER_EXISTED={str(resuming).lower()}
failed={str(failed).lower()}
''' + r'''
printf 'example.test { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
: > "$TEST_ROOT/calls"
systemctl() {
    echo "$*" >> "$TEST_ROOT/calls"
    case "$1" in
        is-failed) [ "$failed" = true ] ;;
        start) return 0 ;;
        *) return 1 ;;
    esac
}
remove_dashboard_caddy_integration || exit 12
echo "starts=$(grep -c '^start caddy$' "$TEST_ROOT/calls")"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"starts={starts}" in result.stdout


def test_no_integration_returns_without_changes() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
printf '# Administrator comment without final newline' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
[ ! -e "$TEST_ROOT/calls" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("failure", ["validate", "publish", "reload"])
def test_global_block_cleanup_failure_restores_both_files(failure: str) -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + f'''
add_dashboard_import
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
failure={failure}
reload_count=0
caddy() {{
    # The staged file must already have had the global block removed.
    if [ -s "$3" ]; then echo unexpected-staged-content >&2; return 1; fi
    [ "$failure" != validate ]
}}
mv() {{
    if [ "$failure" = publish ] && [ "${{@: -1}}" = "$CADDY_CONFIG_PATH" ] \\
        && [[ "${{@: -2:1}}" != *-backup.* ]]; then
        # Simulate a failed publication of the cleaned Caddyfile.
        return 1
    fi
    command mv "$@"
}}
systemctl() {{
    [ "$1" = reload ] || return 0
    reload_count=$((reload_count + 1))
    [ "$failure" != reload ] || [ "$reload_count" -gt 1 ]
}}
if remove_dashboard_caddy_integration; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/original-caddy"
cmp "$CADDY_APP_CONFIG" "$TEST_ROOT/original-app"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "unexpected-staged-content" not in result.stdout + result.stderr
    assert {
        "validate": "remaining Caddy configuration is invalid",
        "publish": "Caddy cleanup publication failed",
        "reload": "Caddy reload failed",
    }[failure] in result.stdout


def test_global_block_cleanup_can_be_repeated() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
add_dashboard_import
remove_dashboard_caddy_integration
[ ! -s "$CADDY_CONFIG_PATH" ]
[ ! -e "$CADDY_APP_CONFIG" ]
cp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
cp "$TEST_ROOT/calls" "$TEST_ROOT/expected-calls"
remove_dashboard_caddy_integration
cmp "$CADDY_CONFIG_PATH" "$TEST_ROOT/expected"
cmp "$TEST_ROOT/calls" "$TEST_ROOT/expected-calls"
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_leftover_global_block_removed_without_caddy_removal_eligibility() -> None:
    result = _run_shell(_GLOBAL_BLOCK_SETUP + r'''
unset CADDY_INSTALL_STATE_READ_SUCCEEDED RECORDED_DASHBOARD_INSTALLED_CADDY
parse_uninstall_flags --yes --remove-caddy
resolve_caddy_removal_eligibility
resolve_caddy_removal_intent
remove_dashboard_caddy_integration
[ ! -s "$CADDY_CONFIG_PATH" ]
[ "$CADDY_REMOVAL_ELIGIBLE" = false ]
[ "$CADDY_INTENT" = keep ]
if caddy_config_is_safe_to_remove; then exit 10; fi
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no record that this dashboard installed it" in result.stdout


# A purge cut off by a power loss leaves dpkg needing "dpkg --configure -a";
# until then every apt removal fails, so rerunning alone would loop.
@pytest.mark.parametrize("cause", ["updates", "audit"])
def test_interrupted_dpkg_purge_failure_names_the_repair(cause: str) -> None:
    result = _run_shell(
        f"""
DPKG_UPDATES_DIR="$TEST_ROOT/updates"
mkdir -p "$DPKG_UPDATES_DIR"
[ '{cause}' = updates ] && : > "$DPKG_UPDATES_DIR/0001"
dpkg() {{ [ '{cause}' = audit ] && echo "caddy  half-configured"; return 0; }}
apt-get() {{ return 100; }}
caddy_owned_dir_is_safe() {{ :; }}
systemctl() {{ return 1; }}
if remove_dashboard_caddy; then exit 10; fi
printf 'status=%s interrupted=%s\\n' "$CADDY_REMOVAL_STATUS" "$DPKG_INTERRUPTED"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "sudo dpkg --configure -a" in result.stdout
    assert result.stdout.endswith("status=failed interrupted=true\n")


def test_ordinary_purge_failure_does_not_claim_dpkg_interrupted() -> None:
    result = _run_shell(
        """
DPKG_UPDATES_DIR="$TEST_ROOT/updates"
mkdir -p "$DPKG_UPDATES_DIR"
dpkg() { return 0; }
apt-get() { return 100; }
caddy_owned_dir_is_safe() { :; }
systemctl() { return 1; }
if remove_dashboard_caddy; then exit 10; fi
printf 'status=%s interrupted=%s\\n' "$CADDY_REMOVAL_STATUS" "${DPKG_INTERRUPTED:-false}"
"""
    )

    assert result.returncode == 0, result.stderr
    assert "dpkg --configure -a" not in result.stdout
    assert result.stdout.endswith("status=failed interrupted=false\n")


def test_unfinished_uninstall_report_puts_dpkg_repair_first() -> None:
    result = _run_shell(
        """
UNINSTALL_MARKER="$TEST_ROOT/uninstalling"
: > "$UNINSTALL_MARKER"
APP_DIR="$TEST_ROOT/app" DATA_DIR="$TEST_ROOT/data" LOG_DIR="$TEST_ROOT/logs"
INSTALL_STATE="$TEST_ROOT/install-state" CADDY_APP_CONFIG="$TEST_ROOT/app.caddy"
CADDY_HOME="$TEST_ROOT/caddy-home" CADDY_CONFIG_DIR="$TEST_ROOT/caddy-config"
CADDY_REMOVAL_STATUS=failed
DPKG_INTERRUPTED=true
report_unfinished_uninstall
"""
    )

    assert result.returncode == 0, result.stderr
    repair = result.stdout.index("sudo dpkg --configure -a")
    rerun = result.stdout.index("sudo bash uninstall.sh --yes --remove-caddy")
    assert repair < rerun


@pytest.mark.parametrize("kind", [
    "uninstall", "Caddyfile-publish", "Caddyfile", "Caddyfile-base",
    "proxy", "validation", "global",
])
def test_abandoned_temp_files_removed(kind: str) -> None:
    result = _run_shell(f'''
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
path="$TEST_ROOT/.simple-network-dashboard-{kind}.Ab12Cd"
touch "$path"
remove_abandoned_caddy_temp_files
[ ! -e "$path" ]
printf 'expected path: %s\\n' "$path"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    deletion, expected = result.stdout.splitlines()
    assert expected.removeprefix("expected path: ") in deletion


@pytest.mark.parametrize("kind", ["uninstall-backup", "Caddyfile-backup", "proxy-backup"])
def test_backups_survive_temp_cleanup(kind: str) -> None:
    result = _run_shell(f'''
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
path="$TEST_ROOT/.simple-network-dashboard-{kind}.Ab12Cd"
printf 'saved configuration' > "$path"
remove_abandoned_caddy_temp_files
[ "$(cat "$path")" = 'saved configuration' ]
# The listing must use the same folder even if Caddy was inspected again.
CADDY_CONFIG_PATH="$TEST_ROOT/other/Caddyfile"
report_kept_caddy_backups
printf 'expected path: %s\\n' "$path"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    heading, path, expected = result.stdout.splitlines()
    assert "interrupted or failed run" in heading
    assert "deleted if" in heading
    assert path.strip() == expected.removeprefix("expected path: ")


def test_lookalike_names_survive_temp_cleanup() -> None:
    result = _run_shell(r'''
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
names=(.simple-network-dashboard-uninstall.Ab12C
       .simple-network-dashboard-uninstall.Ab12Cd7
       .simple-network-dashboard-uninstall.Ab12-d
       .simple-network-dashboard-unknown.Ab12Cd
       simple-network-dashboard-uninstall.Ab12Cd
       .simple-network-dashboard-uninstall.Ab12Cd.extra
       .simple-network-dashboard-Uninstall.Ab12Cd
       .simple-network-dashboard-uninstall.Ab12Cé)
for name in "${names[@]}"; do touch "$TEST_ROOT/$name"; done
mkdir "$TEST_ROOT/nested"
touch "$TEST_ROOT/nested/.simple-network-dashboard-uninstall.Ab12Cd"
shopt -s failglob nocasematch
options_before=$(shopt -p || true)
remove_abandoned_caddy_temp_files
[ "$(shopt -p || true)" = "$options_before" ]
for name in "${names[@]}"; do [ -f "$TEST_ROOT/$name" ]; done
[ -f "$TEST_ROOT/nested/.simple-network-dashboard-uninstall.Ab12Cd" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""


def test_links_and_folders_survive_temp_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        monkeypatch.setenv("MSYS", "winsymlinks:lnk")
    result = _run_shell(r'''
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
target="$TEST_ROOT/target"
link="$TEST_ROOT/.simple-network-dashboard-uninstall.Ab12Cd"
folder="$TEST_ROOT/.simple-network-dashboard-proxy.Ab12Cd"
touch "$target"
mkdir "$folder"
ln -s "$target" "$link" || exit 77
[ -L "$link" ] || exit 77
remove_abandoned_caddy_temp_files
[ -L "$link" ]
[ -f "$target" ]
[ -d "$folder" ]
''')
    if os.name == "nt" and result.returncode == 77:
        pytest.skip("Symbolic links unavailable in this Bash environment")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""


def test_temp_cleanup_uses_real_caddyfile_folder() -> None:
    result = _run_shell(r'''
CADDY_CONFIG_PATH="$TEST_ROOT/real/Caddyfile"
CADDY_CONFIG_DIR="$TEST_ROOT/default"
name=.simple-network-dashboard-uninstall.Ab12Cd
mkdir "$TEST_ROOT/real" "$CADDY_CONFIG_DIR"
touch "$TEST_ROOT/real/$name" "$CADDY_CONFIG_DIR/$name"
remove_abandoned_caddy_temp_files
[ ! -e "$TEST_ROOT/real/$name" ]
[ -f "$CADDY_CONFIG_DIR/$name" ]
[ "$CADDY_TEMP_DIR" = "$TEST_ROOT/real" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "/real/.simple-network-dashboard-uninstall.Ab12Cd" in result.stdout
    assert "/default/" not in result.stdout


def test_temp_cleanup_falls_back_to_config_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_shell(r'''
CADDY_CONFIG_PATH=""
CADDY_CONFIG_DIR="$TEST_ROOT/default"
name=.simple-network-dashboard-uninstall.Ab12Cd
mkdir "$CADDY_CONFIG_DIR"
touch "$CADDY_CONFIG_DIR/$name"
remove_abandoned_caddy_temp_files
[ ! -e "$CADDY_CONFIG_DIR/$name" ]
[ "$CADDY_TEMP_DIR" = "$CADDY_CONFIG_DIR" ]
CADDY_CONFIG_DIR="$TEST_ROOT/missing"
remove_abandoned_caddy_temp_files > "$TEST_ROOT/output" 2>&1
[ ! -s "$TEST_ROOT/output" ]
[ -z "$CADDY_TEMP_DIR" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "/default/.simple-network-dashboard-uninstall.Ab12Cd" in result.stdout

    result = _run_shell(r'''
CADDY_CONFIG_PATH="relative/Caddyfile"
CADDY_CONFIG_DIR="$TEST_ROOT/default"
mkdir "$CADDY_CONFIG_DIR"
path="$CADDY_CONFIG_DIR/.simple-network-dashboard-uninstall.Ab12Cd"
touch "$path"
remove_abandoned_caddy_temp_files
[ -f "$path" ]
[ -z "$CADDY_TEMP_DIR" ]
CADDY_CONFIG_PATH=""
find() { return 1; }
remove_abandoned_caddy_temp_files
[ -f "$path" ]
[ -z "$CADDY_TEMP_DIR" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert any("Warning:" in line and "relative" in line for line in result.stdout.splitlines())
    assert any("Warning:" in line and "/default" in line for line in result.stdout.splitlines())

    if os.name == "nt":
        monkeypatch.setenv("MSYS", "winsymlinks:lnk")
    result = _run_shell(r'''
CADDY_CONFIG_PATH=""
CADDY_CONFIG_DIR="$TEST_ROOT/link"
mkdir "$TEST_ROOT/real"
path="$TEST_ROOT/real/.simple-network-dashboard-uninstall.Ab12Cd"
touch "$path"
ln -s "$TEST_ROOT/real" "$CADDY_CONFIG_DIR" || exit 77
[ -L "$CADDY_CONFIG_DIR" ] || exit 77
remove_abandoned_caddy_temp_files
[ -f "$path" ]
[ -z "$CADDY_TEMP_DIR" ]
''')
    if os.name != "nt" or result.returncode != 77:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Warning:" in result.stdout
        assert "/link" in result.stdout


def test_failed_temp_delete_warns_and_continues() -> None:
    result = _run_shell(r'''
set -e
CADDY_CONFIG_PATH="$TEST_ROOT/Caddyfile"
first="$TEST_ROOT/.simple-network-dashboard-uninstall.Ab12Cd"
second="$TEST_ROOT/.simple-network-dashboard-uninstall.Ef34Gh"
touch "$first" "$second"
failed=""
rm() {
    if [ -z "$failed" ]; then
        failed="${@: -1}"
        return 1
    fi
    command rm "$@"
}
remove_abandoned_caddy_temp_files
[ -f "$failed" ]
if [ "$failed" = "$first" ]; then
    [ ! -e "$second" ]
else
    [ "$failed" = "$second" ]
    [ ! -e "$first" ]
fi
printf 'failed path: %s\n' "$failed"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    warning, deletion, failed = result.stdout.splitlines()
    assert "Warning:" in warning
    assert failed.removeprefix("failed path: ") in warning
    assert failed.removeprefix("failed path: ") not in deletion
    assert "Removed abandoned Caddy temporary file:" in deletion


def test_no_backups_prints_nothing() -> None:
    result = _run_shell(r'''
CADDY_TEMP_DIR="$TEST_ROOT"
report_kept_caddy_backups
CADDY_TEMP_DIR=""
report_kept_caddy_backups
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout + result.stderr == ""
