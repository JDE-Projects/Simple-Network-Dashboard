"""Executable contracts for the Caddy proxy and firewall integration."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _find_bash() -> str | None:
    if os.name == "nt":
        candidate = Path(r"C:\Program Files\Git\bin\bash.exe")
        if candidate.exists():
            return str(candidate)
    return shutil.which("bash")


BASH = _find_bash()


def _run_install(body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise proxy installer contracts")
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", f"source ./install.sh\n{body}"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def _run_uninstall(body: str) -> subprocess.CompletedProcess[str]:
    if BASH is None:
        pytest.skip("Bash is required to exercise proxy uninstall contracts")
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c", f"source ./uninstall.sh\n{body}"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def test_cut_off_during_caddy_recovery_never_leaves_a_missing_import(tmp_path: Path) -> None:
    result = _run_install(f"tmp={shlex.quote(tmp_path.as_posix())}\n" + r'''
case "$OSTYPE" in msys*|cygwin*) tmp=$(cygpath -u "$tmp") || exit 78 ;; esac
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/proxy"
CADDY_BINARY=caddy
record="$tmp/saved"
mkdir "$record"
printf ':80 {\n    respond ok\n}\n' > "$record/Caddyfile"
printf 'import %s\n' "$CADDY_APP_CONFIG" > "$CADDY_CONFIG_PATH"
printf 'dashboard proxy\n' > "$CADDY_APP_CONFIG"
printf '%s\n' "$CADDY_CONFIG_PATH" > "$record/config-path"
sha256sum -- "$CADDY_CONFIG_PATH" > "$record/published-caddyfile.sha256"
touch "$record/app-config-absent"
inspect_caddy_state() { :; }
is_owned_caddy_app_config() { :; }
caddy() { :; }
sync() { :; }
eval "$(declare -f publish_caddyfile | sed '1s/^publish_caddyfile /publish_before_cutoff /')"
publish_caddyfile() { publish_before_cutoff "$@" || return 1; exit 77; }
rm() {
    command rm "$@" || return 1
    if [ "${@: -1}" = "$CADDY_APP_CONFIG" ]; then exit 77; fi
}
restore_saved_caddy_state "$record"
''')
    assert result.returncode == 77, result.stdout + result.stderr
    caddyfile = tmp_path / "Caddyfile"
    assert caddyfile.read_bytes() == (tmp_path / "saved" / "Caddyfile").read_bytes()
    assert (tmp_path / "proxy").read_text() == "dashboard proxy\n"


def test_backend_port_selection_covers_auto_override_update_and_exhaustion() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
UNIT_DEST="$tmp/service"
ss() { printf 'LISTEN 0 128 127.0.0.1:3000 0.0.0.0:*\nLISTEN 0 128 127.0.0.1:3001 0.0.0.0:*\n'; }
FORCED_PORT=""
select_backend_port
printf 'auto=%s\n' "$PORT"
FORCED_PORT=4123
select_backend_port
printf 'forced=%s\n' "$PORT"
FORCED_PORT=""
printf 'ExecStart=/app/venv/bin/python -m simple_network_dashboard --port 3008\n' > "$UNIT_DEST"
select_backend_port
printf 'update=%s\n' "$PORT"
rm -f "$UNIT_DEST"
FORCED_PORT=""
ss() { for port in $(seq 3000 3010); do printf 'LISTEN 0 128 127.0.0.1:%s 0.0.0.0:*\n' "$port"; done; }
if select_backend_port; then exit 10; fi
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "auto=3002" in result.stdout
    assert "forced=4123" in result.stdout
    assert "update=3008" in result.stdout
    assert "no free port found in range 3000-3010" in result.stdout


def test_proxy_config_preserves_caddyfile_and_validates_before_publishing() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=8443
PORT=3007
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
caddy() { echo validated >> "$tmp/calls"; }
systemctl() {
    [ "$1" = is-active ] && return 0
    [ "$1" = reload ] && echo reloaded >> "$tmp/calls"
}
write_caddy_proxy_config
cat "$CADDY_CONFIG_PATH"
cat "$CADDY_APP_CONFIG"
cat "$tmp/calls"
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert ':80 { respond "shared" }' in result.stdout
    assert "import " in result.stdout
    assert "dashboard.lan:8443" in result.stdout
    assert "bind " not in result.stdout
    assert "reverse_proxy 127.0.0.1:3007" in result.stdout
    assert result.stdout.index("validated") < result.stdout.index("reloaded")


def test_successful_caddy_check_hides_caddy_output() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=8443
PORT=3007
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
caddy() {
    echo "Valid configuration"
    echo '{"level":"warn","msg":"Caddyfile input is not formatted"}' >&2
}
systemctl() { :; }
write_caddy_proxy_config
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "Valid configuration" not in result.stdout
    assert "not formatted" not in result.stdout + result.stderr


def test_failed_caddy_check_shows_caddy_output_and_does_not_publish() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=8443
PORT=3007
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
caddy() {
    echo "Error: validating config: invalid directive"
    echo "Error: adapting config: unrecognized directive: bogus" >&2
    return 1
}
if write_caddy_proxy_config; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
[ ! -e "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "Error: validating config: invalid directive" in result.stdout
    assert "unrecognized directive: bogus" in result.stdout
    assert result.stdout.index("unrecognized directive") < result.stdout.index(
        "staged Caddy configuration is invalid"
    )


def test_reload_or_start_caddy_reloads_a_running_caddy() -> None:
    result = _run_install(
        r'''
systemctl() {
    if [ "$1" = is-active ]; then return 0; fi
    printf 'systemctl %s\n' "$*"
}
reload_or_start_caddy
'''
    )

    assert result.returncode == 0, result.stderr
    assert "systemctl reload caddy" in result.stdout
    assert "systemctl start caddy" not in result.stdout


def test_reload_or_start_caddy_starts_a_stopped_caddy() -> None:
    result = _run_install(
        r'''
systemctl() {
    if [ "$1" = is-active ]; then return 1; fi
    printf 'systemctl %s\n' "$*"
}
reload_or_start_caddy
'''
    )

    assert result.returncode == 0, result.stderr
    assert "systemctl start caddy" in result.stdout
    assert "systemctl reload caddy" not in result.stdout


def test_proxy_publication_starts_caddy_instead_of_reloading_when_not_active() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=8443
PORT=3007
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
caddy() { echo validated; }
started=false
systemctl() {
    if [ "$1" = is-active ]; then
        [ "$started" = true ] && return 0
        return 1
    fi
    if [ "$1" = start ]; then started=true; fi
    printf 'systemctl %s\n' "$*"
}
write_caddy_proxy_config
cat "$CADDY_CONFIG_PATH"
cat "$CADDY_APP_CONFIG"
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "dashboard.lan:8443" in result.stdout
    assert "reverse_proxy 127.0.0.1:3007" in result.stdout
    assert "systemctl start caddy" in result.stdout
    assert "systemctl reload caddy" not in result.stdout


def test_ufw_active_replaces_only_labelled_rules_with_https_rule() -> None:
    result = _run_install(
        r'''
HTTPS_PORT=8443
PORT=3007
ufw() {
    if [ "$1" = status ] && [ "${2:-}" = numbered ]; then
        printf '[ 2] 3000/tcp ALLOW IN Anywhere # Simple Network Dashboard HTTPS\n'
        printf '[ 1] 22/tcp ALLOW IN Anywhere\n'
    elif [ "$1" = status ]; then
        printf 'Status: active\n'
    else
        printf 'ufw %s\n' "$*"
    fi
}
configure_ufw_https
'''
    )

    assert result.returncode == 0, result.stderr
    assert "ufw --force delete 2" in result.stdout
    assert "ufw allow 8443/tcp comment Simple Network Dashboard HTTPS" in result.stdout
    assert result.stdout.index("ufw allow") < result.stdout.index("ufw --force delete")
    assert "3007/tcp" not in result.stdout


def test_ufw_replacement_deletes_only_stale_rules_after_allow_renumbers_them() -> None:
    result = _run_install(
        r'''
HTTPS_PORT=8443
rule_state=before
deleted=""
ufw() {
    if [ "$1" = status ] && [ "${2:-}" = numbered ]; then
        if [ "$rule_state" = before ]; then
            printf '[ 4] 443/tcp (v6) ALLOW IN Anywhere (v6) # Simple Network Dashboard HTTPS\n'
            printf '[ 3] 443/tcp ALLOW IN Anywhere # Simple Network Dashboard HTTPS\n'
            printf '[ 2] 22/tcp ALLOW IN Anywhere\n'
        else
            printf '[ 6] 8443/tcp (v6) ALLOW IN Anywhere (v6) # Simple Network Dashboard HTTPS\n'
            printf '[ 5] 8443/tcp ALLOW IN Anywhere # Simple Network Dashboard HTTPS\n'
            printf '[ 4] 443/tcp (v6) ALLOW IN Anywhere (v6) # Simple Network Dashboard HTTPS\n'
            printf '[ 3] 443/tcp ALLOW IN Anywhere # Simple Network Dashboard HTTPS\n'
            printf '[ 2] 22/tcp ALLOW IN Anywhere\n'
        fi
    elif [ "$1" = status ]; then
        printf 'Status: active\n'
    elif [ "$1" = allow ]; then
        rule_state=after
        printf 'allowed %s\n' "$*"
    elif [ "$1" = --force ] && [ "$2" = delete ]; then
        case "$3" in
            4|3) deleted="${deleted}${3} " ;;
            *) echo "unexpected-delete-$3"; return 1 ;;
        esac
    fi
}
configure_ufw_https
printf 'deleted=%s\n' "$deleted"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "allowed allow 8443/tcp comment Simple Network Dashboard HTTPS" in result.stdout
    assert result.stdout.index("allowed allow") < result.stdout.index("deleted=4 3")
    assert "deleted=4 3" in result.stdout
    assert "unexpected-delete" not in result.stdout


def test_ufw_inactive_is_not_changed() -> None:
    result = _run_install(
        r'''
HTTPS_PORT=8443
ufw() { printf 'Status: inactive\n'; }
configure_ufw_https
'''
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


_FIREWALL_SAVE_SETUP = r'''
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
mkdir "$APP_DIR.rollback"
record="$APP_DIR.rollback/ufw"
ROLLBACK_ACTIVE=true
HTTPS_PORT=9443
write_caddy_proxy_config() { :; }
export_caddy_root_certificate() { :; }
sync() { :; }
mkdir() {
    [ "$1 $2" = '-p --' ] || return 98
    command mkdir -p -- "$3"
}
chmod() { [ "$1 $2" = "0700 --" ] || return 97; }
ufw() {
    case "$1:${2:-}" in
        status:numbered)
            printf '[ 1] 8443/tcp ALLOW IN Anywhere # %s\n' "$UFW_COMMENT" ;;
        status:) printf 'Status: %s\n' "$state" ;;
        allow:9443/tcp)
            [ -f "$record/saved" ] && [ "$(cat "$record/rules")" = 8443/tcp ] || return 99
            echo allowed ;;
        --force:delete) echo deleted ;;
        *) return 98 ;;
    esac
}
'''


def test_update_saves_firewall_rules_before_changing_rules() -> None:
    result = _run_install(_FIREWALL_SAVE_SETUP + r'''
state=active
publish_dashboard_endpoint
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "allowed" in result.stdout
    assert "deleted" in result.stdout


def test_firewall_save_skipped_when_ufw_inactive() -> None:
    result = _run_install(_FIREWALL_SAVE_SETUP + r'''
state=inactive
publish_dashboard_endpoint
[ ! -e "$record" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""


def test_ufw_allow_failure_preserves_old_rules_and_caddy_is_rolled_back() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_ROLLBACK_CADDYFILE="$tmp/old-Caddyfile"
CADDY_ROLLBACK_APP_CONFIG="$tmp/old-app.caddy"
CADDY_ROLLBACK_HAD_APP_CONFIG=true
printf 'new caddy\n' > "$CADDY_CONFIG_PATH"
printf 'new app\n' > "$CADDY_APP_CONFIG"
printf 'old caddy\n' > "$CADDY_ROLLBACK_CADDYFILE"
printf 'old app\n' > "$CADDY_ROLLBACK_APP_CONFIG"
HTTPS_PORT=8443
ufw() {
    if [ "$1" = status ] && [ "${2:-}" = numbered ]; then
        printf '[ 2] 443/tcp ALLOW IN Anywhere # Simple Network Dashboard HTTPS\n'
    elif [ "$1" = status ]; then
        printf 'Status: active\n'
    elif [ "$1" = allow ]; then
        echo allow-failed
        return 1
    else
        echo unexpected-delete
    fi
}
systemctl() { echo caddy-reloaded; }
if configure_ufw_https; then exit 10; fi
rollback_caddy_proxy_config
grep -Fxq 'old caddy' "$CADDY_CONFIG_PATH"
grep -Fxq 'old app' "$CADDY_APP_CONFIG"
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "allow-failed" in result.stdout
    assert "existing dashboard rules were preserved" in result.stdout
    assert "unexpected-delete" not in result.stdout
    assert "caddy-reloaded" in result.stdout

    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    failure = installer.index("if ! configure_ufw_https; then")
    assert installer.index("rollback_caddy_proxy_config", failure) > failure


def test_phase_two_uses_official_caddy_repository_and_https_output() -> None:
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")

    assert "dl.cloudsmith.io/public/caddy/stable/gpg.key" in installer
    assert "dl.cloudsmith.io/public/caddy/stable/debian.deb.txt" in installer
    assert "/usr/share/keyrings/caddy-stable-archive-keyring.gpg" in installer
    assert "/etc/apt/sources.list.d/caddy-stable.list" in installer
    assert 'apt-get -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_SECONDS" install -y caddy' in installer
    assert 'echo "Open https://${HTTPS_HOST}:${HTTPS_PORT} in your browser."' in installer
    assert "reverse_proxy 127.0.0.1:${PORT}" in installer
    assert "tls internal" in installer


def test_fresh_caddy_install_uses_prerequisites_and_reinspects() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_STATE=fresh
apt-get() { printf 'apt %s\n' "$*"; }
curl() { printf 'curl %s\n' "$*"; }
gpg() { cat >/dev/null; }
chmod() { :; }
install() { :; }
printf 'stock\n' > "$tmp/Caddyfile"
inspect_caddy_state() { CADDY_STATE=compatible; CADDY_BINARY=caddy; CADDY_CONFIG_PATH="$tmp/Caddyfile"; }
install_caddy_if_fresh
'''
    )

    assert result.returncode == 0, result.stderr
    assert "apt -o DPkg::Lock::Timeout=300 install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg" in result.stdout
    assert "stable/debian.deb.txt" in result.stdout
    assert "apt -o DPkg::Lock::Timeout=300 update" in result.stdout
    assert "apt -o DPkg::Lock::Timeout=300 install -y caddy" in result.stdout


def test_fresh_caddy_install_rejects_incompatible_post_install_state() -> None:
    result = _run_install(
        r'''
CADDY_STATE=fresh
apt-get() { :; }
curl() { : > "${@: -1}"; }
gpg() { :; }
install() { :; }
chmod() { :; }
inspect_caddy_state() { CADDY_STATE=fresh; }
if install_caddy_if_fresh; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert "not a compatible Caddyfile-managed systemd service" in result.stdout


def test_fresh_caddy_install_stops_when_official_repository_download_fails() -> None:
    result = _run_install(
        r'''
CADDY_STATE=fresh
apt-get() { printf 'apt %s\n' "$*"; }
curl() { echo download-failed; return 1; }
gpg() { echo unexpected-gpg; }
if install_caddy_if_fresh; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert "download-failed" in result.stdout
    assert "unexpected-gpg" not in result.stdout
    assert "apt -o DPkg::Lock::Timeout=300 install -y caddy" not in result.stdout


def test_fresh_caddy_install_replaces_stock_welcome_site() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_STATE=fresh
apt-get() { :; }
curl() { : > "${@: -1}"; }
gpg() { :; }
chmod() { :; }
printf ':80 {\n\troot * /usr/share/caddy\n\tfile_server\n}\n' > "$tmp/Caddyfile"
install() { :; }
inspect_caddy_state() { CADDY_STATE=compatible; CADDY_BINARY=caddy; CADDY_CONFIG_PATH="$tmp/Caddyfile"; }
install_caddy_if_fresh
cat "$tmp/Caddyfile"
leftovers=("$tmp"/.simple-network-dashboard-Caddyfile-*)
[ ! -e "${leftovers[0]}" ] || echo leftover-temp-file
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "file_server" not in result.stdout
    assert ":80" not in result.stdout


@pytest.mark.parametrize("kind", ["unowned", "symlink"])
def test_existing_unowned_or_symlink_proxy_config_is_refused(kind: str) -> None:
    setup = (
        'printf "not ours\\n" > "$CADDY_APP_CONFIG"\n'
        'stat() { printf "1000:1000:644\\n"; }'
        if kind == "unowned"
        else 'ln -s target "$CADDY_APP_CONFIG" || exit 77'
    )
    result = _run_install(
        f'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf ':80 {{ respond "shared" }}\\n' > "$CADDY_CONFIG_PATH"
{setup}
if write_caddy_proxy_config; then exit 10; fi
rm -rf "$tmp"
'''
    )

    if result.returncode == 77:
        pytest.skip("The current Windows test account cannot create symlinks")
    assert result.returncode == 0, result.stderr
    assert "not a root-owned marked regular file" in result.stdout


def test_bare_dashboard_import_is_refused_instead_of_adopted() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf '%s\n' "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
if write_caddy_proxy_config; then exit 10; fi
cat "$CADDY_CONFIG_PATH"
[ ! -e "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "unowned or duplicate dashboard import" in result.stdout


def test_validation_happens_before_caddy_configuration_publication() -> None:
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")

    validation = installer.index('validate --config "$validation_caddyfile" --adapter caddyfile')
    publication = installer.index('install -m 0644 -- "$staged_app_config" "$CADDY_APP_CONFIG"')
    reload = installer.index("reload_or_start_caddy", publication)
    assert validation < publication < reload


_CADDY_PUBLICATION_SETUP = r'''
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=443
PORT=3000
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
caddy() { :; }
systemctl() { :; }
'''


def test_proxy_publication_never_installs_over_caddyfile() -> None:
    result = _run_install(
        _CADDY_PUBLICATION_SETUP
        + r'''
install() {
    printf '%s\n' "${@: -1}" >> "$tmp/install-destinations"
    [ "${@: -1}" != "$CADDY_CONFIG_PATH" ] || return 1
    command install "$@"
}
write_caddy_proxy_config
grep -Fxq "$CADDY_IMPORT_LINE" "$CADDY_CONFIG_PATH"
grep -Fxq "$CADDY_APP_CONFIG" "$tmp/install-destinations"
if grep -Fxq "$CADDY_CONFIG_PATH" "$tmp/install-destinations"; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_proxy_failed_publication_and_caddyfile_restore_keeps_backups() -> None:
    result = _run_install(
        _CADDY_PUBLICATION_SETUP
        + r'''
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
mv() {
    [ "${@: -1}" != "$CADDY_CONFIG_PATH" ] || return 1
    command mv "$@"
}
if write_caddy_proxy_config > "$tmp/output"; then exit 10; fi
cat "$tmp/output"
backups=("$tmp"/.simple-network-dashboard-Caddyfile-backup.*)
cmp "${backups[0]}" "$tmp/original-caddy"
grep -Fq "kept at: ${backups[0]}" "$tmp/output"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "previous Caddyfile could not be restored" in result.stdout
    assert "kept at" in result.stdout


def test_proxy_failed_reload_and_app_restore_keeps_backups() -> None:
    result = _run_install(
        _CADDY_PUBLICATION_SETUP
        + r'''
printf '%s\nlocalhost { respond "dashboard" }\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
cp "$CADDY_APP_CONFIG" "$tmp/original-app"
stat() {
    if [ "${@: -1}" = "$CADDY_APP_CONFIG" ]; then
        printf '0:0:644\n'
    else
        command stat "$@"
    fi
}
systemctl() { [ "$1" = is-active ]; }
install() {
    if [ "${@: -1}" = "$CADDY_APP_CONFIG" ] && [[ "${@: -2:1}" == */.simple-network-dashboard-proxy-backup.* ]]; then
        return 1
    fi
    command install "$@"
}
if write_caddy_proxy_config > "$tmp/output"; then exit 10; fi
cat "$tmp/output"
caddy_backups=("$tmp"/.simple-network-dashboard-Caddyfile-backup.*)
app_backups=("$tmp"/.simple-network-dashboard-proxy-backup.*)
cmp "${caddy_backups[0]}" "$tmp/original-caddy"
cmp "${app_backups[0]}" "$tmp/original-app"
grep -Fxq "Caddy backup files were kept at: ${caddy_backups[0]} and ${app_backups[0]}" "$tmp/output"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Caddy reload failed" in result.stdout
    assert "previous dashboard proxy config could not be restored" in result.stdout
    assert "kept at" in result.stdout


def test_proxy_failed_reload_with_successful_restore_removes_backups() -> None:
    result = _run_install(
        _CADDY_PUBLICATION_SETUP
        + r'''
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
systemctl() { [ "$1" = is-active ]; }
if write_caddy_proxy_config; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
[ ! -e "$CADDY_APP_CONFIG" ]
shopt -s nullglob
backups=("$tmp"/.simple-network-dashboard-*backup*)
[ "${#backups[@]}" -eq 0 ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Caddy reload failed" in result.stdout
    assert "rollback reload of Caddy also failed" in result.stdout
    assert "kept at" not in result.stdout


@pytest.mark.parametrize("script", ["install", "uninstall"])
@pytest.mark.parametrize("kind", ["symlink", "missing"])
def test_publish_caddyfile_refuses_unsafe_destination(script: str, kind: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    setup = (
        'MSYS=winsymlinks:nativestrict ln -s "$tmp/target" "$CADDY_CONFIG_PATH" || exit 77\n'
        '[ -L "$CADDY_CONFIG_PATH" ] || exit 77\n'
        if kind == "symlink"
        else ''
    )
    check = (
        '[ -L "$CADDY_CONFIG_PATH" ]'
        if kind == "symlink"
        else '[ ! -e "$CADDY_CONFIG_PATH" ] && [ ! -L "$CADDY_CONFIG_PATH" ]'
    )
    result = run(
        r'''
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
printf 'original\n' > "$tmp/target"
cp "$tmp/target" "$tmp/original"
printf 'replacement\n' > "$tmp/source"
'''
        + setup
        + r'''
if output=$(publish_caddyfile "$tmp/source" 2>&1); then exit 10; fi
printf '%s\n' "$output"
[[ "$output" == *"$CADDY_CONFIG_PATH"* ]]
cmp "$tmp/target" "$tmp/original"
'''
        + check
    )

    if result.returncode == 77 and os.name == "nt":
        pytest.skip("The current Windows test account cannot create symlinks")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error:" in result.stdout


@pytest.mark.parametrize("script", ["install", "uninstall"])
def test_publish_caddyfile_replaces_by_rename_and_cleans_up(script: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    result = run(
        r"""
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
printf 'original\n' > "$CADDY_CONFIG_PATH"
printf 'replacement\n' > "$tmp/source"
mv() { printf 'mv %s\n' "${@: -1}"; command mv "$@"; }
publish_caddyfile "$tmp/source"
cmp "$CADDY_CONFIG_PATH" "$tmp/source"
leftovers=("$tmp"/.simple-network-dashboard-Caddyfile-*)
[ ! -e "${leftovers[0]}" ]
"""
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "mv " in result.stdout
    assert "Note:" not in result.stdout


@pytest.mark.parametrize("script", ["install", "uninstall"])
@pytest.mark.parametrize("step", ["copy", "rename", "flush"])
def test_failed_publish_caddyfile_keeps_original_whole(script: str, step: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    failure = {
        "copy": 'cp() { [ "${@: -2:1}" != "$tmp/source" ] || return 1; command cp "$@"; }',
        "rename": 'mv() { return 1; }',
        "flush": 'sync() { [ "$1" != -f ]; }',
    }[step]
    result = run(
        r"""
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
printf 'original\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/original"
printf 'replacement\n' > "$tmp/source"
"""
        + failure
        + r"""
if publish_caddyfile "$tmp/source"; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original"
leftovers=("$tmp"/.simple-network-dashboard-Caddyfile-*)
[ ! -e "${leftovers[0]}" ]
"""
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Error:" in result.stdout


@pytest.mark.parametrize("script", ["install", "uninstall"])
def test_failed_final_flush_after_rename_is_reported(script: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    result = run(
        r"""
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
printf 'original\n' > "$CADDY_CONFIG_PATH"
printf 'replacement\n' > "$tmp/source"
sync_count=0
sync() { [ "$1" = -f ] || return 0; sync_count=$((sync_count + 1)); [ "$sync_count" -lt 2 ]; }
if publish_caddyfile "$tmp/source"; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/source"
"""
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "could not flush the new Caddyfile to disk" in result.stdout


@pytest.mark.parametrize("script", ["install", "uninstall"])
def test_publish_caddyfile_notes_other_hard_links(script: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    result = run(
        r"""
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
printf 'original\n' > "$CADDY_CONFIG_PATH"
ln "$CADDY_CONFIG_PATH" "$tmp/second-name" || exit 77
[ "$(stat -c %h "$CADDY_CONFIG_PATH")" -gt 1 ] || exit 77
printf 'replacement\n' > "$tmp/source"
publish_caddyfile "$tmp/source"
cmp "$CADDY_CONFIG_PATH" "$tmp/source"
"""
    )

    if result.returncode == 77:
        pytest.skip("This file system cannot make hard links")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Note: the Caddyfile had other hard links" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="Linux file modes are required")
@pytest.mark.parametrize("script", ["install", "uninstall"])
def test_publish_caddyfile_keeps_owner_mode_and_access_list(script: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    result = run(
        r"""
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
printf 'original\n' > "$CADDY_CONFIG_PATH"
chmod 0640 "$CADDY_CONFIG_PATH"
has_acl=false
if command -v setfacl >/dev/null && setfacl -m u:root:r "$CADDY_CONFIG_PATH" 2>/dev/null; then
    has_acl=true
fi
before_owner=$(stat -c '%u:%g' "$CADDY_CONFIG_PATH")
before_mode=$(stat -c %a "$CADDY_CONFIG_PATH")
printf 'replacement\n' > "$tmp/source"
chmod 0600 "$tmp/source"
publish_caddyfile "$tmp/source"
cmp "$CADDY_CONFIG_PATH" "$tmp/source"
[ "$(stat -c '%u:%g' "$CADDY_CONFIG_PATH")" = "$before_owner" ]
[ "$(stat -c %a "$CADDY_CONFIG_PATH")" = "$before_mode" ]
if [ "$has_acl" = true ]; then
    getfacl -c "$CADDY_CONFIG_PATH" | grep -Fxq 'user:root:r--'
fi
"""
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Linux file modes are required")
def test_proxy_publication_preserves_restricted_caddyfile_mode() -> None:
    result = _run_install(
        _CADDY_PUBLICATION_SETUP
        + r'''
chmod 0640 "$CADDY_CONFIG_PATH"
write_caddy_proxy_config
grep -Fxq "$CADDY_IMPORT_LINE" "$CADDY_CONFIG_PATH"
[ "$(stat -c %a "$CADDY_CONFIG_PATH")" = 640 ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Linux file modes are required")
def test_failed_proxy_publication_restore_preserves_restricted_caddyfile_mode() -> None:
    result = _run_install(
        _CADDY_PUBLICATION_SETUP
        + r'''
chmod 0640 "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/original"
rename_count=0
mv() {
    command mv "$@" || return 1
    if [ "${@: -1}" = "$CADDY_CONFIG_PATH" ]; then
        rename_count=$((rename_count + 1))
        # The new Caddyfile lands, then publication reports failure.
        [ "$rename_count" -ne 1 ] || return 1
    fi
}
if write_caddy_proxy_config; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original"
[ ! -e "$CADDY_APP_CONFIG" ]
[ "$(stat -c %a "$CADDY_CONFIG_PATH")" = 640 ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "publication failed" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="Linux file modes are required")
def test_proxy_rollback_preserves_restricted_caddyfile_mode() -> None:
    result = _run_install(
        _CADDY_PUBLICATION_SETUP
        + r'''
chmod 0640 "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/original"
CADDY_ROLLBACK_CADDYFILE="$tmp/backup-caddy"
CADDY_ROLLBACK_APP_CONFIG="$tmp/backup-app"
CADDY_ROLLBACK_HAD_APP_CONFIG=false
cp "$CADDY_CONFIG_PATH" "$CADDY_ROLLBACK_CADDYFILE"
: > "$CADDY_ROLLBACK_APP_CONFIG"
printf '%s\n' "$CADDY_IMPORT_LINE" >> "$CADDY_CONFIG_PATH"
printf '%s\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
rollback_caddy_proxy_config
cmp "$CADDY_CONFIG_PATH" "$tmp/original"
[ ! -e "$CADDY_APP_CONFIG" ]
[ "$(stat -c %a "$CADDY_CONFIG_PATH")" = 640 ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_backend_must_start_before_proxy_and_firewall_are_attempted() -> None:
    result = _run_install(
        r'''
systemctl() { printf 'systemctl %s\n' "$*"; return 1; }
write_caddy_proxy_config() { echo proxy-published; }
configure_ufw_https() { echo firewall-opened; }
if start_dashboard_backend && write_caddy_proxy_config && configure_ufw_https; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert "systemctl start simple-network-dashboard" in result.stdout
    assert "proxy-published" not in result.stdout
    assert "firewall-opened" not in result.stdout

    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert installer.index("if ! start_dashboard_backend; then") < installer.index(
        "if ! write_caddy_proxy_config; then"
    ) < installer.index("if ! configure_ufw_https; then")


@pytest.mark.parametrize("failed_publication", [1, 2])
def test_proxy_publication_failure_restores_prior_state(failed_publication: int) -> None:
    result = _run_install(
        rf'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=443
PORT=3000
printf ':80 {{ respond "shared" }}\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/original"
caddy() {{ :; }}
systemctl() {{ echo unexpected-reload; return 0; }}
publish_count=0
install() {{
    publish_count=$((publish_count + 1))
    if [ "$publish_count" -eq {failed_publication} ]; then return 1; fi
    command cp "${{@: -2:1}}" "${{@: -1}}"
}}
mv() {{
    if [ "${{@: -1}}" = "$CADDY_CONFIG_PATH" ]; then
        publish_count=$((publish_count + 1))
        if [ "$publish_count" -eq {failed_publication} ]; then return 1; fi
    fi
    command mv "$@"
}}
if write_caddy_proxy_config; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original"
[ ! -e "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "publication failed" in result.stdout
    assert "unexpected-reload" not in result.stdout


def test_proxy_reload_failure_restores_existing_empty_owned_snippet() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=443
PORT=3000
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
printf '%s\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
cp "$CADDY_APP_CONFIG" "$tmp/original-app"
stat() { printf '0:0:644\n'; }
caddy() { :; }
reload_count=0
systemctl() {
    [ "$1" = is-active ] && return 0
    reload_count=$((reload_count + 1))
    [ "$reload_count" -gt 1 ]
}
if write_caddy_proxy_config; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
cmp "$CADDY_APP_CONFIG" "$tmp/original-app"
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "reload failed" in result.stdout


def test_proxy_publication_restores_state_when_caddy_does_not_become_active() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=443
PORT=3000
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
caddy() { :; }
is_active_count=0
systemctl() {
    if [ "$1" = is-active ]; then
        is_active_count=$((is_active_count + 1))
        [ "$is_active_count" -eq 1 ]
        return
    fi
    return 0
}
if write_caddy_proxy_config; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
[ ! -e "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "did not come up" in result.stdout


@pytest.mark.parametrize("failed_copy", [1, 2])
def test_proxy_staging_or_backup_copy_failure_stops_before_publication(
    failed_copy: int,
) -> None:
    result = _run_install(
        rf'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=443
PORT=3000
printf ':80 {{ respond "shared" }}\n' > "$CADDY_CONFIG_PATH"
copy_count=0
cp() {{
    copy_count=$((copy_count + 1))
    if [ "$copy_count" -eq {failed_copy} ]; then return 1; fi
    command cp "$@"
}}
caddy() {{ :; }}
install() {{ echo unexpected-publication; return 0; }}
systemctl() {{ echo unexpected-reload; return 0; }}
if write_caddy_proxy_config; then exit 10; fi
[ ! -e "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "unexpected-publication" not in result.stdout
    assert "unexpected-reload" not in result.stdout


def test_proxy_restoration_failure_is_reported() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_BIND=10.0.0.4
HTTPS_PORT=443
PORT=3000
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
caddy() { :; }
install() {
    command cp "${@: -2:1}" "${@: -1}"
}
mv() {
    [ "${@: -1}" != "$CADDY_CONFIG_PATH" ] || return 1
    command mv "$@"
}
if write_caddy_proxy_config; then exit 10; fi
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "previous Caddyfile could not be restored" in result.stdout


def test_uninstall_removes_only_owned_caddy_and_ufw_integration() -> None:
    uninstaller = (ROOT / "uninstall.sh").read_text(encoding="utf-8")

    assert 'CADDY_APP_CONFIG="/etc/caddy/simple-network-dashboard.caddy"' in uninstaller
    assert 'CADDY_IMPORT_LINE="import ${CADDY_APP_CONFIG}"' in uninstaller
    assert 'UFW_COMMENT="Simple Network Dashboard HTTPS"' in uninstaller
    assert 'awk -v comment="$CADDY_IMPORT_COMMENT" -v import_line="$CADDY_IMPORT_LINE"' in uninstaller
    assert 'validate --config "$staged_caddyfile" --adapter caddyfile' in uninstaller
    # The dashboard-owned proxy import is removed here; a dashboard-installed
    # Caddy package is purged, never plain-removed (which leaves its services
    # masked and blocks a later install).
    assert 'apt-get -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_SECONDS" purge -y caddy' in uninstaller
    assert "apt-get remove" not in uninstaller
    assert 'CADDY_HOME="/var/lib/caddy"' in uninstaller


def test_uninstall_executes_owned_cleanup_and_preserves_shared_config() -> None:
    result = _run_uninstall(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf ':80 { respond "shared" }\nimport /etc/caddy/other.caddy\n%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\nlocalhost { respond "dashboard" }\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
stat() { printf '0:0:644\n'; }
caddy() {
    echo validate-called >> "$tmp/calls"
    echo "Valid configuration"
    echo '{"level":"warn","msg":"Caddyfile input is not formatted"}' >&2
}
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
systemctl() { echo reloaded >> "$tmp/calls"; }
remove_dashboard_caddy_integration
cat "$CADDY_CONFIG_PATH"
cat "$tmp/calls"
[ ! -e "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert ':80 { respond "shared" }' in result.stdout
    assert "import /etc/caddy/other.caddy" in result.stdout
    assert "managed Caddy import" not in result.stdout
    # A passing check prints none of Caddy's own output.
    assert "Valid configuration" not in result.stdout
    assert "not formatted" not in result.stdout + result.stderr
    assert result.stdout.index("validate-called") < result.stdout.index("reloaded")


def test_uninstall_failed_caddy_check_shows_caddy_output() -> None:
    result = _run_uninstall(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf ':80 { respond "shared" }\n%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\nlocalhost { respond "dashboard" }\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
stat() { printf '0:0:644\n'; }
caddy() { echo 'Error: adapting config: unrecognized directive: bogus' >&2; return 1; }
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
if remove_dashboard_caddy_integration; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
[ -f "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "unrecognized directive: bogus" in result.stdout
    assert result.stdout.index("unrecognized directive") < result.stdout.index(
        "remaining Caddy configuration is invalid"
    )


@pytest.mark.parametrize("failure", ["move", "publish", "reload"])
def test_uninstall_failure_restores_owned_proxy(failure: str) -> None:
    failure_override = {
        # Only moving the proxy config aside fails; moving it back still works.
        "move": 'mv() { [ "${@: -2:1}" != "$CADDY_APP_CONFIG" ] || return 1; command mv "$@"; }',
        # Only publishing the cleaned Caddyfile fails; restoring the backup works.
        "publish": (
            'publish_count=0; mv() { if [ "${@: -1}" = "$CADDY_CONFIG_PATH" ]; then '
            'publish_count=$((publish_count + 1)); [ "$publish_count" -gt 1 ] || return 1; fi; command mv "$@"; }'
        ),
        "reload": 'systemctl() { [ "$1" = reload ] || return 0; reload_count=$((reload_count + 1)); [ "$reload_count" -gt 1 ]; }',
    }[failure]
    result = _run_uninstall(
        f'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf ':80 {{ respond "shared" }}\n%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\nlocalhost {{ respond "dashboard" }}\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
cp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
cp "$CADDY_APP_CONFIG" "$tmp/original-app"
stat() {{ printf '0:0:644\n'; }}
caddy() {{ :; }}
inspect_caddy_for_cleanup() {{ CADDY_BINARY=caddy; }}
reload_count=0
{failure_override}
if remove_dashboard_caddy_integration; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$tmp/original-caddy"
cmp "$CADDY_APP_CONFIG" "$tmp/original-app"
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    problem = "Caddy reload failed" if failure == "reload" else "Caddy cleanup publication failed"
    assert f"{problem}; restoring the dashboard proxy configuration" in result.stdout


def test_multiple_labelled_ufw_rules_delete_descending_and_failure_is_reported() -> None:
    result = _run_uninstall(
        r'''
ufw() {
    if [ "$1" = status ]; then
        printf '[ 4] 443/tcp (v6) ALLOW IN Anywhere (v6) # Simple Network Dashboard HTTPS\n'
        printf '[ 3] 22/tcp ALLOW IN Anywhere\n'
        printf '[ 2] 443/tcp ALLOW IN Anywhere # Simple Network Dashboard HTTPS\n'
    elif [ "$3" = 2 ]; then
        printf 'delete-failed-%s\n' "$3"
        return 1
    else
        printf 'deleted-%s\n' "$3"
    fi
}
if remove_dashboard_ufw_rules; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.index("deleted-4") < result.stdout.index("delete-failed-2")
    assert "deleted-3" not in result.stdout


def test_uninstall_ufw_lookup_failure_is_reported_and_deletes_nothing() -> None:
    result = _run_uninstall(
        r'''
ufw() {
    if [ "$1" = status ]; then
        printf '[ 2] 443/tcp ALLOW IN Anywhere # Simple Network Dashboard HTTPS\n'
        return 1
    fi
    printf 'deleted-%s\n' "$3"
}
if remove_dashboard_ufw_rules; then exit 10; fi
'''
    )

    assert result.returncode == 0, result.stderr
    assert "could not read the firewall rules" in result.stdout
    assert "deleted-" not in result.stdout


# Runs the whole uninstall with every system-changing helper replaced, so only
# the order of steps, the messages, and the exit status are exercised.
_FULL_UNINSTALL_STUBS = r'''
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
APP_DIR="$tmp/app"
DATA_DIR="$tmp/data"
LOG_DIR="$tmp/logs"
UNINSTALL_MARKER="$tmp/state/uninstalling"
INSTALL_STATE="$tmp/state/install-state"
chown() { :; }
sync() { :; }
stat() { printf '0:0:600\n'; }
mkdir -p "$APP_DIR" "$DATA_DIR" "$LOG_DIR"
require_root() { :; }
take_setup_lock() { :; }
id() { echo tester; }
classify_uninstall_account_state() { REMOVE_SND_IDENTITIES=false; RETAIN_SND_REASON="this is a test"; }
has_private_config() { return 1; }
remove_dashboard_caddy_integration() { :; }
systemctl() { [ "$1" = daemon-reload ]; }
remove_owned_reset_command() { :; }
remove_snd_identities_if_verified() { SND_IDENTITIES_REMOVED=false; }
'''


def _caddy_preflight_stubs(tmp_path: Path) -> str:
    tmp = shlex.quote(tmp_path.as_posix())
    if os.name == "nt":
        tmp = f"$(cygpath -u {tmp})"
    return (
        _FULL_UNINSTALL_STUBS.replace(
            'tmp=$(mktemp -d)\ntrap \'rm -rf -- "$tmp"\' EXIT',
            f"tmp={tmp}",
        ).replace("remove_dashboard_caddy_integration() { :; }\n", "")
        + r'''
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
SERVICE_NAME="snd-preflight-test-$$"
[ ! -e "/etc/systemd/system/$SERVICE_NAME.service" ]
resolve_caddy_removal_eligibility() { CADDY_REMOVAL_ELIGIBLE=true; }
read_caddy_package_state() { CADDY_PACKAGE_STATE=partial; }
has_private_config() { return 0; }
create_private_backup_dir() { echo backup-made; }
backup_private_config() { :; }
finalize_private_backup_dir() { :; }
stat() {
    if [ "${@: -1}" = "$UNINSTALL_MARKER" ]; then printf '0:0:600\n'; else printf '0:0:644\n'; fi
}
# Restrict command lookup while retaining the tools needed for the test.
rm_binary=$(command -v rm)
date_binary=$(command -v date)
head_binary=$(command -v head)
# Marker operations use real tools, even with Caddy lookup restricted.
for marker_tool in mkdir mktemp chmod mv rmdir cat; do
    marker_binary=$(command -v "$marker_tool")
    eval "$marker_tool() { \"$marker_binary\" \"\$@\"; }"
done
PATH="$tmp"
rm() { "$rm_binary" "$@"; }
date() { "$date_binary" "$@"; }
head() { "$head_binary" "$@"; }
if command -v caddy &>/dev/null; then exit 10; fi
printf '%s\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
'''
    )


def _assert_caddy_reinstall_route(output: str) -> None:
    assert "To keep Caddy, restore it and make sure it is running:" in output
    assert "sudo apt-get install --reinstall caddy" in output
    assert "sudo systemctl enable --now caddy" in output
    assert "Then run the uninstaller again." in output


def _assert_caddy_masked_route(output: str) -> None:
    assert "The Caddy service is masked, so it cannot start. To keep Caddy, unmask it and make sure it is running:" in output
    assert "  sudo systemctl unmask caddy" in output
    assert "  sudo systemctl enable --now caddy" in output
    assert "Then run the uninstaller again." in output
    assert "sudo apt-get install --reinstall caddy" not in output


def _assert_caddy_unchecked_route(output: str) -> None:
    assert "The uninstaller could not read the Caddy service from systemd. Check what is wrong with:" in output
    assert "  systemctl status caddy" in output
    assert "Fix the Caddy service, then run the uninstaller again." in output
    assert "sudo apt-get install --reinstall caddy" not in output


def _assert_caddy_unsupported_route(output: str) -> None:
    assert "Caddy is set up in a way the uninstaller cannot clean up, so reinstalling Caddy is unlikely to help." in output
    assert "The uninstaller supports a caddy systemd service that runs Caddy from a Caddyfile, for example:" in output
    assert "  caddy run --config /etc/caddy/Caddyfile --adapter caddyfile" in output
    assert "To keep Caddy and its other sites, point the caddy service back at a Caddyfile. Check for service overrides with: systemctl cat caddy" in output
    assert "Then reload and restart it:" in output
    assert "  sudo systemctl daemon-reload" in output
    assert "  sudo systemctl restart caddy" in output
    assert "Then run the uninstaller again." in output
    assert "sudo apt-get install --reinstall caddy" not in output


def _assert_caddy_preflight_stopped(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Nothing was removed." in result.stdout
    assert "backup-made" not in result.stdout
    assert "This will remove:" not in result.stdout


def test_uninstall_stops_before_backup_when_caddy_program_is_missing(tmp_path: Path) -> None:
    result = _run_uninstall(_caddy_preflight_stubs(tmp_path) + "main --yes\n")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Caddy is unavailable" in result.stdout
    assert "Nothing was removed." in result.stdout
    _assert_caddy_reinstall_route(result.stdout)
    assert "This deletes /etc/caddy (including any other sites) and the certificates in /var/lib/caddy:" in result.stdout
    assert "sudo apt-get purge caddy" in result.stdout
    assert "sudo bash uninstall.sh --yes --remove-caddy" in result.stdout
    assert (
        result.stdout.index("Caddy is unavailable")
        < result.stdout.index("Nothing was removed.")
        < result.stdout.index("To keep Caddy")
        < result.stdout.index("sudo apt-get purge caddy")
    )
    assert "backup-made" not in result.stdout
    assert "This will remove:" not in result.stdout
    assert all((tmp_path / folder).is_dir() for folder in ("app", "data", "logs"))


def test_uninstall_missing_caddy_not_dashboard_installed_offers_only_reinstall(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
resolve_caddy_removal_eligibility() { CADDY_REMOVAL_ELIGIBLE=false; }
main --yes
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Caddy is unavailable" in result.stdout
    assert "Nothing was removed." in result.stdout
    _assert_caddy_reinstall_route(result.stdout)
    assert "apt-get purge caddy" not in result.stdout
    assert "backup-made" not in result.stdout
    assert "This will remove:" not in result.stdout
    assert all((tmp_path / folder).is_dir() for folder in ("app", "data", "logs"))


def test_uninstall_missing_caddy_unknown_package_state_names_dpkg_check(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
read_caddy_package_state() { CADDY_PACKAGE_STATE=unknown; }
main --yes --remove-caddy
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Caddy is unavailable" in result.stdout
    assert "Nothing was removed." in result.stdout
    _assert_caddy_reinstall_route(result.stdout)
    assert "dpkg -s caddy" in result.stdout
    assert "apt-get purge caddy" not in result.stdout
    assert "sudo bash uninstall.sh --yes --remove-caddy" not in result.stdout
    assert "backup-made" not in result.stdout


def test_uninstall_stops_when_caddy_service_is_not_loaded(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
read_caddy_package_state() { CADDY_PACKAGE_STATE=installed; }
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo masked
    else
        return 1
    fi
}
main --yes --remove-caddy
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Caddy service is not available" in result.stdout
    assert "Nothing was removed." in result.stdout
    _assert_caddy_masked_route(result.stdout)
    assert "sudo apt-get purge caddy" in result.stdout
    assert "sudo bash uninstall.sh --yes --remove-caddy" in result.stdout
    assert "backup-made" not in result.stdout
    assert "This will remove:" not in result.stdout


def test_uninstall_missing_caddy_service_offers_reinstall(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo not-found
    else
        return 1
    fi
}
main --yes
'''
    )

    _assert_caddy_preflight_stopped(result)
    assert "Caddy service is not available" in result.stdout
    _assert_caddy_reinstall_route(result.stdout)


def test_uninstall_failed_caddy_load_state_lookup_offers_systemd_check(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
systemctl() { return 1; }
main --yes
'''
    )

    _assert_caddy_preflight_stopped(result)
    assert "Error:" not in result.stdout
    _assert_caddy_unchecked_route(result.stdout)


def test_uninstall_caddy_load_state_error_offers_systemd_check(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo error
    else
        return 1
    fi
}
main --yes
'''
    )

    _assert_caddy_preflight_stopped(result)
    assert "Caddy service is not available" in result.stdout
    _assert_caddy_unchecked_route(result.stdout)


def test_uninstall_failed_caddy_exec_start_lookup_offers_systemd_check(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo loaded
    else
        return 1
    fi
}
main --yes
'''
    )

    _assert_caddy_preflight_stopped(result)
    assert "Error:" not in result.stdout
    _assert_caddy_unchecked_route(result.stdout)


def test_uninstall_caddy_resume_offers_caddyfile_and_purge_routes(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
read_caddy_package_state() { CADDY_PACKAGE_STATE=installed; }
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo loaded
    elif [ "$1" = show ] && [ "$2" = --property=ExecStart ]; then
        echo 'caddy run --resume'
    else
        return 1
    fi
}
main --yes --remove-caddy
'''
    )

    _assert_caddy_preflight_stopped(result)
    assert "Caddy is not a compatible Caddyfile-managed service" in result.stdout
    _assert_caddy_unsupported_route(result.stdout)
    assert "This deletes /etc/caddy (including any other sites) and the certificates in /var/lib/caddy:" in result.stdout
    assert "sudo apt-get purge caddy" in result.stdout
    assert "sudo bash uninstall.sh --yes --remove-caddy" in result.stdout


def test_uninstall_caddy_json_config_offers_caddyfile_route(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo loaded
    elif [ "$1" = show ] && [ "$2" = --property=ExecStart ]; then
        echo 'caddy run --config /etc/caddy/caddy.json --adapter json'
    else
        return 1
    fi
}
main --yes
'''
    )

    _assert_caddy_preflight_stopped(result)
    assert "Caddy is not a compatible Caddyfile-managed service" in result.stdout
    _assert_caddy_unsupported_route(result.stdout)


@pytest.mark.parametrize("kind", ["missing", "symlink"])
def test_uninstall_unsafe_caddyfile_path_offers_caddyfile_route(tmp_path: Path, kind: str) -> None:
    if kind == "symlink":
        target = tmp_path / "target"
        target.write_text(":80 { respond \"shared\" }\n", encoding="utf-8")
        try:
            (tmp_path / "Caddyfile").symlink_to(target)
        except OSError as exc:
            pytest.skip(f"Cannot create a Caddyfile symlink: {exc}")

    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
caddy() { :; }
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo loaded
    elif [ "$1" = show ] && [ "$2" = --property=ExecStart ]; then
        echo "caddy run --config $tmp/Caddyfile --adapter caddyfile"
    else
        return 1
    fi
}
main --yes
'''
    )

    _assert_caddy_preflight_stopped(result)
    assert "Caddyfile path is unsafe or unsupported" in result.stdout
    _assert_caddy_unsupported_route(result.stdout)


def _caddy_service_files(tmp_path: Path, program: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("caddy", program):
        binary = bin_dir / name
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        binary.chmod(0o755)
    (tmp_path / "Caddyfile").write_text(":80 { respond \"shared\" }\n", encoding="utf-8")


_SYSTEMD_CADDY_SERVICE = r'''
PATH="$tmp/bin"
systemctl() {
    if [ "$1" = show ] && [ "$2" = --property=LoadState ]; then
        echo loaded
    elif [ "$1" = show ] && [ "$2" = --property=ExecStart ]; then
        echo "{ path=$tmp/bin/$PROGRAM ; argv[]=$tmp/bin/$PROGRAM run --environ --config $tmp/Caddyfile --adapter caddyfile ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }"
    else
        return 1
    fi
}
'''


def test_uninstall_caddy_service_running_another_program_offers_caddyfile_route(tmp_path: Path) -> None:
    _caddy_service_files(tmp_path, "relative-caddy")
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + "PROGRAM=relative-caddy\n"
        + _SYSTEMD_CADDY_SERVICE
        + "main --yes\n"
    )

    _assert_caddy_preflight_stopped(result)
    assert "Caddy service does not start the Caddy binary at" in result.stdout
    _assert_caddy_unsupported_route(result.stdout)


def test_uninstall_caddy_service_running_the_found_caddy_passes_inspection(tmp_path: Path) -> None:
    _caddy_service_files(tmp_path, "caddy")
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + "PROGRAM=caddy\n"
        + _SYSTEMD_CADDY_SERVICE
        + r'''
if inspect_caddy_for_cleanup; then
    [ "$CADDY_BINARY" = "$tmp/bin/caddy" ] && echo inspected-ok
fi
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "inspected-ok" in result.stdout
    assert "Error:" not in result.stdout


def test_uninstall_with_no_caddy_and_no_proxy_file_continues(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
rm -- "$CADDY_APP_CONFIG"
resolve_caddy_removal_eligibility() { CADDY_REMOVAL_ELIGIBLE=false; }
main --yes
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Simple Network Dashboard has been removed." in result.stdout
    assert "backup-made" in result.stdout


def test_uninstall_with_passing_caddy_check_continues(tmp_path: Path) -> None:
    result = _run_uninstall(
        _caddy_preflight_stubs(tmp_path)
        + r'''
read_caddy_package_state() { CADDY_PACKAGE_STATE=installed; }
inspect_caddy_for_cleanup() { echo caddy-checked; }
remove_dashboard_caddy_integration() { echo integration-removed; }
main --yes
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Simple Network Dashboard has been removed." in result.stdout
    assert "backup-made" in result.stdout
    assert "integration-removed" in result.stdout
    assert result.stdout.index("caddy-checked") < result.stdout.index("backup-made")


@pytest.mark.parametrize("failure", ["lookup", "delete"])
def test_uninstall_finishes_and_warns_when_firewall_cleanup_fails(failure: str) -> None:
    ufw_stub = (
        "ufw() { [ \"$1\" = status ] && return 1; echo deleted; }"
        if failure == "lookup"
        else "ufw() { if [ \"$1\" = status ]; then printf '[ 2] 8443/tcp ALLOW IN Anywhere "
        "# Simple Network Dashboard HTTPS\\n'; else return 1; fi; }"
    )
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + ufw_stub
        + r'''
status=0
(main --yes) || status=$?
[ ! -e "$APP_DIR" ] && [ ! -e "$DATA_DIR" ] && [ ! -e "$LOG_DIR" ] && echo files-removed
exit "$status"
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "files-removed" in result.stdout
    assert "Simple Network Dashboard has been removed." in result.stdout
    warning = result.stdout.index("Warning: the dashboard HTTPS firewall rule may still be open.")
    assert warning > result.stdout.index("Simple Network Dashboard has been removed.")
    tail = result.stdout[warning:]
    assert "sudo ufw status numbered" in tail
    assert "sudo ufw delete <number>" in tail
    assert '"Simple Network Dashboard HTTPS"' in tail


def test_uninstall_warns_about_firewall_when_a_later_step_stops_it() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + r'''
ufw() { [ "$1" = status ] && return 1; echo deleted; }
remove_snd_identities_if_verified() { return 1; }
main --yes
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "snd account cleanup was incomplete" in result.stdout
    assert "Warning: the dashboard HTTPS firewall rule may still be open." in result.stdout


def test_uninstall_with_clean_firewall_exits_zero_without_warning() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + r'''
ufw() { [ "$1" = status ] && printf 'Status: inactive\n'; }
main --yes
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Simple Network Dashboard has been removed." in result.stdout
    assert "firewall rule may still be open" not in result.stdout


_CADDY_REMOVAL_STUBS = r'''
ufw() { [ "$1" = status ] && printf 'Status: inactive\n'; }
resolve_caddy_removal_eligibility() { CADDY_REMOVAL_ELIGIBLE=true; }
read_caddy_package_state() { CADDY_PACKAGE_STATE=installed; }
caddy_config_is_safe_to_remove() { :; }
remove_snd_identities_if_verified() { echo snd-removed; SND_IDENTITIES_REMOVED=true; }
'''


def test_uninstall_keeps_snd_record_when_caddy_was_not_removed() -> None:
    # The installation record is what shows this dashboard installed Caddy.
    # Keeping it (and the snd account it describes) lets a rerun finish.
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
remove_dashboard_caddy() { CADDY_REMOVAL_STATUS=failed; echo "Error: purge failed"; return 1; }
main --yes --remove-caddy
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "snd-removed" not in result.stdout
    assert "Retaining snd user and group because the Caddy removal did not finish." in result.stdout
    assert "Simple Network Dashboard has been removed." in result.stdout
    assert "sudo bash uninstall.sh --yes --remove-caddy" in result.stdout
    assert "were removed." not in result.stdout


def test_uninstall_removes_snd_and_fails_when_caddy_leftovers_remain() -> None:
    # The package is gone, so a rerun could not recognise Caddy: the record is
    # not kept, and the leftovers are for the administrator to remove.
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
remove_dashboard_caddy() { CADDY_REMOVAL_STATUS=incomplete; echo "Error: leftovers"; return 1; }
main --yes --remove-caddy
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "snd-removed" in result.stdout
    assert "some of its files were left in place" in result.stdout
    assert "Remove them by hand." in result.stdout
    assert "uninstall.sh --yes --remove-caddy" not in result.stdout


def test_uninstall_with_caddy_removed_exits_zero() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
remove_dashboard_caddy() { CADDY_REMOVAL_STATUS=removed; }
main --yes --remove-caddy
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "snd-removed" in result.stdout
    assert "Caddy, its certificate store at /var/lib/caddy, and its caddy service account were removed." in result.stdout


def test_uninstall_partial_caddy_retry_removes_then_drops_record() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
read_caddy_package_state() { CADDY_PACKAGE_STATE=partial; }
# Copy of the normal output, so the marker shows even when the check runs quietly.
exec 3>&1
caddy_config_is_safe_to_remove() { echo "checked-state=$CADDY_PACKAGE_STATE" >&3; }
remove_dashboard_caddy() { CADDY_REMOVAL_STATUS=removed; }
main --yes --remove-caddy
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "checked-state=partial" in result.stdout
    assert "snd-removed" in result.stdout
    assert "Caddy, its certificate store at /var/lib/caddy, and its caddy service account were removed." in result.stdout


def test_uninstall_partial_caddy_without_remove_flag_keeps_record() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
read_caddy_package_state() { CADDY_PACKAGE_STATE=partial; }
remove_dashboard_caddy() { echo unexpected-removal; }
main --yes
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "snd-removed" not in result.stdout
    assert "record were kept" in result.stdout
    assert "only partly removed" in result.stdout
    assert "--remove-caddy" in result.stdout
    assert "Caddy web server: partly removed; it stays that way until a rerun with --remove-caddy" in result.stdout
    assert "Caddy web server: kept" not in result.stdout
    assert "unexpected-removal" not in result.stdout


def test_uninstall_partial_caddy_unsafe_check_keeps_record() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
read_caddy_package_state() { CADDY_PACKAGE_STATE=partial; }
caddy_config_is_safe_to_remove() {
    CADDY_KEEP_REASON="Caddy was kept because it is not a supported Caddyfile-managed service."
    echo "$CADDY_KEEP_REASON"
    return 1
}
remove_dashboard_caddy() { echo unexpected-removal; }
main --yes --remove-caddy
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "snd-removed" not in result.stdout
    assert "record were kept" in result.stdout
    assert "partly removed Caddy web server: finished if it can be checked safely" in result.stdout
    assert "Caddy was kept because" not in result.stdout
    assert (
        "could not be checked safely (it is not a supported Caddyfile-managed service), "
        "so nothing more was removed."
    ) in result.stdout
    assert "sudo apt-get purge caddy" in result.stdout
    assert "sudo bash uninstall.sh --yes --remove-caddy" in result.stdout
    assert "unexpected-removal" not in result.stdout


def test_uninstall_unknown_caddy_state_keeps_record() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
read_caddy_package_state() { CADDY_PACKAGE_STATE=unknown; }
caddy_config_is_safe_to_remove() { echo unexpected-check; }
remove_dashboard_caddy() { echo unexpected-removal; }
main --yes --remove-caddy
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "snd-removed" not in result.stdout
    assert "record were kept" in result.stdout
    assert "could not read the Caddy package state from dpkg" in result.stdout
    assert "unexpected-check" not in result.stdout
    assert "unexpected-removal" not in result.stdout


def test_uninstall_absent_caddy_drops_record_and_exits_zero() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
caddy_tmp=$(mktemp -d)
CADDY_HOME="$caddy_tmp/missing-home"
CADDY_CONFIG_DIR="$caddy_tmp/missing-config"
CADDY_APT_SOURCE="$caddy_tmp/caddy-stable.list"
CADDY_APT_KEYRING="$caddy_tmp/caddy-stable-archive-keyring.gpg"
: > "$CADDY_APT_SOURCE"
: > "$CADDY_APT_KEYRING"
read_caddy_package_state() { CADDY_PACKAGE_STATE=absent; }
caddy_config_is_safe_to_remove() { echo unexpected-check; }
remove_dashboard_caddy() { echo unexpected-removal; }
status=0
(main --yes --remove-caddy) || status=$?
[ -e "$CADDY_APT_SOURCE" ] || [ -e "$CADDY_APT_KEYRING" ] || echo apt-files-removed
exit "$status"
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "snd-removed" in result.stdout
    assert "Caddy is no longer installed." in result.stdout
    assert "apt-files-removed" in result.stdout
    assert "unexpected-check" not in result.stdout
    assert "unexpected-removal" not in result.stdout


def test_uninstall_absent_caddy_reports_leftover_folders_without_deleting() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
caddy_tmp=$(mktemp -d)
CADDY_HOME="$caddy_tmp/home"
CADDY_CONFIG_DIR="$caddy_tmp/missing-config"
CADDY_APT_SOURCE="$caddy_tmp/caddy-stable.list"
CADDY_APT_KEYRING="$caddy_tmp/caddy-stable-archive-keyring.gpg"
mkdir "$CADDY_HOME"
read_caddy_package_state() { CADDY_PACKAGE_STATE=absent; }
remove_dashboard_caddy() { echo unexpected-removal; }
status=0
(main --yes --remove-caddy) || status=$?
builtin test -d "$CADDY_HOME" && echo home-kept
exit "$status"
'''
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "snd-removed" in result.stdout
    assert "home was left in place." in result.stdout
    assert "Remove them by hand." in result.stdout
    assert "home-kept" in result.stdout
    assert "unexpected-removal" not in result.stdout


def test_uninstall_purge_failure_after_binary_gone_then_retry() -> None:
    result = _run_uninstall(
        _FULL_UNINSTALL_STUBS
        + _CADDY_REMOVAL_STUBS
        + r'''
INSTALL_STATE="$tmp/install-state"
printf 'DASHBOARD_INSTALLED_CADDY=true\n' > "$INSTALL_STATE"
CADDY_HOME="$tmp/caddy-home"
CADDY_CONFIG_DIR="$tmp/caddy-config"
CADDY_APT_SOURCE="$tmp/caddy-source"
CADDY_APT_KEYRING="$tmp/caddy-keyring"
resolve_caddy_removal_eligibility() {
    CADDY_REMOVAL_ELIGIBLE=false
    if [ -f "$INSTALL_STATE" ]; then CADDY_REMOVAL_ELIGIBLE=true; fi
}
read_caddy_package_state() {
    if [ -f "$tmp/binary-gone" ]; then
        CADDY_PACKAGE_STATE=partial
    else
        CADDY_PACKAGE_STATE=installed
    fi
}
# Copy of the normal output, so the marker shows even when the check runs quietly.
exec 3>&1
caddy_config_is_safe_to_remove() { echo "checked-state=$CADDY_PACKAGE_STATE" >&3; }
apt-get() {
    if [ ! -f "$tmp/binary-gone" ]; then
        : > "$tmp/binary-gone"
        echo purge-failed
        return 1
    fi
    echo purge-succeeded
}
remove_snd_identities_if_verified() {
    rm -f -- "$INSTALL_STATE"
    echo snd-removed
    SND_IDENTITIES_REMOVED=true
}
status=0
(main --yes --remove-caddy) || status=$?
[ "$status" = 1 ]
[ -f "$tmp/binary-gone" ]
[ -f "$INSTALL_STATE" ]
echo first-run-record-kept
(main --yes --remove-caddy)
[ ! -e "$INSTALL_STATE" ]
echo second-run-record-removed
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr
    first, second = result.stdout.split("first-run-record-kept")
    assert "checked-state=installed" in first
    assert "purge-failed" in first
    assert "record were kept" in first
    assert "snd-removed" not in first
    assert "checked-state=partial" in second
    assert "purge-succeeded" in second
    assert "snd-removed" in second
    assert "second-run-record-removed" in second


def test_uninstall_refuses_bare_dashboard_import() -> None:
    result = _run_uninstall(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf '%s\n' "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
stat() { printf '0:0:644\n'; }
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
if remove_dashboard_caddy_integration; then exit 10; fi
grep -Fxq "$CADDY_IMPORT_LINE" "$CADDY_CONFIG_PATH"
[ -f "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "unowned dashboard import" in result.stdout


def test_uninstall_backup_copy_failure_stops_before_mutation() -> None:
    result = _run_uninstall(
        r'''
tmp=$(mktemp -d)
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf '%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
stat() { printf '0:0:644\n'; }
caddy() { :; }
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
cp() { return 1; }
mv() { echo unexpected-move; return 0; }
install() { echo unexpected-publication; return 0; }
if remove_dashboard_caddy_integration; then exit 10; fi
[ -f "$CADDY_APP_CONFIG" ]
rm -rf "$tmp"
'''
    )

    assert result.returncode == 0, result.stderr
    assert "unexpected-move" not in result.stdout
    assert "unexpected-publication" not in result.stdout


def test_installed_global_block_round_trip() -> None:
    result = _run_install(
        r'''
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
CADDY_CONFIG_PATH="$tmp/Caddyfile"
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
printf '%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" > "$CADDY_CONFIG_PATH"
printf '%s\nlocalhost { respond "dashboard" }\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
HTTPS_DISABLE_REDIRECTS=true
reconcile_caddy_global_block "$CADDY_CONFIG_PATH"
grep -Fxq "$CADDY_GLOBAL_MARKER" "$CADDY_CONFIG_PATH"
source ./uninstall.sh
CADDY_APP_CONFIG="$tmp/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
stat() { printf '0:0:644\n'; }
caddy() { :; }
inspect_caddy_for_cleanup() { CADDY_BINARY=caddy; }
systemctl() { :; }
remove_dashboard_caddy_integration
[ ! -s "$CADDY_CONFIG_PATH" ]
[ ! -e "$CADDY_APP_CONFIG" ]
'''
    )

    assert result.returncode == 0, result.stdout + result.stderr


def _shell_tmp(tmp_path: Path) -> str:
    path = shlex.quote(tmp_path.as_posix())
    return f'tmp="$(cygpath -u {path})"\n' if os.name == "nt" else f"tmp={path}\n"


@pytest.mark.parametrize("script", ["install", "uninstall"])
def test_publish_caddyfile_flushes_the_proxy_config_before_the_rename(tmp_path: Path, script: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    result = run(
        _shell_tmp(tmp_path)
        + r"""
mkdir "$tmp/custom" "$tmp/caddy"
CADDY_CONFIG_PATH="$tmp/custom/Caddyfile"
CADDY_APP_CONFIG="$tmp/caddy/proxy.caddy"
printf 'original\n' > "$CADDY_CONFIG_PATH"
printf 'proxy\n' > "$CADDY_APP_CONFIG"
printf 'replacement\n' > "$tmp/source"
sync() { echo "sync ${*: -2}" >> "$tmp/order"; }
mv() { echo rename >> "$tmp/order"; command mv "$@"; }
publish_caddyfile "$tmp/source" || exit 10
mapfile -t order < "$tmp/order"
[ "${#order[@]}" -eq 3 ] || exit 11
[[ "${order[0]}" == "sync $tmp/custom/.simple-network-dashboard-Caddyfile-publish."*" $CADDY_APP_CONFIG" ]] || exit 12
[ "${order[1]}" = rename ] || exit 13
[ "${order[2]}" = "sync -- $CADDY_CONFIG_PATH" ] || exit 14
"""
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("script", ["install", "uninstall"])
def test_flush_uses_the_nearest_existing_folder_for_a_removed_path(tmp_path: Path, script: str) -> None:
    run = _run_install if script == "install" else _run_uninstall
    result = run(
        _shell_tmp(tmp_path)
        + r"""
touch "$tmp/kept file"
sync() { printf '<%s>' "$@"; }
flushed=$(flush_filesystem "$tmp/kept file" "$tmp/gone/deeper/file" /snd-missing-folder/file)
[ "$flushed" = "<-f><--><$tmp/kept file><$tmp></>" ] || { echo "$flushed"; exit 10; }
"""
    )

    assert result.returncode == 0, result.stdout + result.stderr
