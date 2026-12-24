"""Installer and reset command contracts for root-owned application files."""

import subprocess

import pytest

from test_account_ownership import BASH, ROOT


def run_shell(tmp_path, body):
    if BASH is None:
        pytest.skip("Bash is required for installer contracts")
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-c",
         'if command -v cygpath >/dev/null; then set -- "$(cygpath -u "$1")"; fi\n' + body,
         "bash", tmp_path.as_posix()],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )


_CADDY_SAVE_SETUP = r'''
source ./install.sh
APP_DIR="$1/app"
record="$APP_DIR.rollback/caddy"
mkdir "$APP_DIR.rollback"
CADDY_CONFIG_PATH="$1/Caddyfile"
CADDY_APP_CONFIG="$1/dashboard.caddy"
CADDY_IMPORT_LINE="import $CADDY_APP_CONFIG"
CADDY_BINARY=caddy
HTTPS_HOST=dashboard.lan
HTTPS_PORT=9443
PORT=3007
printf ':80 { respond "shared" }\n' > "$CADDY_CONFIG_PATH"
cp "$CADDY_CONFIG_PATH" "$1/original-caddy"
stat() { echo 0:0:644; }
chown() { [ "$1" = root:root ]; }
mkdir() {
    [ "$1 $2" = '-p --' ] || return 98
    command mkdir -p -- "$3"
}
chmod() { [ "$1 $2 $3" = "0700 -- $record" ]; }
caddy() { :; }
systemctl() { :; }
sync() { :; }
ROLLBACK_ACTIVE=true
'''


@pytest.mark.parametrize("had_app", [True, False])
def test_update_saves_caddy_state_before_publishing(tmp_path, had_app):
    result = run_shell(tmp_path, _CADDY_SAVE_SETUP + f"\nhad_app={str(had_app).lower()}\n" + r'''
if [ "$had_app" = true ]; then
    printf '%s\nreverse_proxy 127.0.0.1:3000\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
    cp "$CADDY_APP_CONFIG" "$1/original-app"
fi
install() {
    [ -f "$record/saved" ] || return 98
    cmp "$record/Caddyfile" "$CADDY_CONFIG_PATH" || return 98
    if [ "$had_app" = true ]; then
        cmp "$record/app-config" "$CADDY_APP_CONFIG" || return 98
        [ ! -e "$record/app-config-absent" ] || return 98
    else
        [ -f "$record/app-config-absent" ] || return 98
        [ ! -e "$record/app-config" ] || return 98
    fi
    command install "$@"
}
write_caddy_proxy_config
cmp "$record/Caddyfile" "$1/original-caddy"
[ "$(cat "$record/config-path")" = "$CADDY_CONFIG_PATH" ]
for entry in caddyfile app-config; do
    if [ "$entry" = caddyfile ]; then path="$CADDY_CONFIG_PATH"; else path="$CADDY_APP_CONFIG"; fi
    read -r digest rest < "$record/published-$entry.sha256"
    actual=$(sha256sum "$path")
    [ "$digest" = "${actual%% *}" ]
done
''')
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("failed_sync", [1, 2])
def test_caddy_state_save_failure_publishes_nothing(tmp_path, failed_sync):
    result = run_shell(tmp_path, _CADDY_SAVE_SETUP + f"\nfailed_sync={failed_sync}\n" + r'''
printf '%s\nold proxy\n' "$CADDY_APP_MARKER" > "$CADDY_APP_CONFIG"
cp "$CADDY_APP_CONFIG" "$1/original-app"
sync_count=0
sync() { [ "$1" = -f ] || return 0; sync_count=$((sync_count + 1)); [ "$sync_count" -ne "$failed_sync" ]; }
if write_caddy_proxy_config; then exit 10; fi
cmp "$CADDY_CONFIG_PATH" "$1/original-caddy"
cmp "$CADDY_APP_CONFIG" "$1/original-app"
[ ! -e "$record/saved" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Next step:" in result.stdout


def test_fresh_install_saves_no_caddy_state(tmp_path):
    result = run_shell(tmp_path, _CADDY_SAVE_SETUP + r'''
ROLLBACK_ACTIVE=false
write_caddy_proxy_config
[ ! -e "$record" ]
''')
    assert result.returncode == 0, result.stdout + result.stderr


def test_second_caddy_save_replaces_previous_record(tmp_path):
    result = run_shell(tmp_path, _CADDY_SAVE_SETUP + r'''
write_caddy_proxy_config
[ -f "$record/app-config-absent" ]
cp "$CADDY_CONFIG_PATH" "$1/first-caddy"
cp "$CADDY_APP_CONFIG" "$1/first-app"
PORT=3008
write_caddy_proxy_config
[ -f "$record/saved" ]
[ ! -e "$record/app-config-absent" ]
cmp "$record/Caddyfile" "$1/first-caddy"
cmp "$record/app-config" "$1/first-app"
grep -q '127.0.0.1:3008' "$CADDY_APP_CONFIG"
''')
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("member", [False, True])
def test_main_creates_root_owned_directories_without_adding_group_member(tmp_path, member):
    result = run_shell(tmp_path, r'''
source <(sed 's/"$EUID" -ne 0/0 -ne 0/' install.sh)
take_setup_lock() { :; }
APP_DIR="$1/app"
UNIT_DEST="$1/unit"
SUDO_USER=deploy
parse_install_arguments() { :; }
verify_reset_command_destination() { :; }
resume_leftover_rollback_folder() { :; }
preflight_https() { HTTPS_HOST=dash.lan; HTTPS_PORT=443; }
install_caddy_if_fresh() { :; }
verify_caddy_persistent_storage() { :; }
select_backend_port() { :; }
check_python_version() { :; }
preflight_python_environment() { :; }
python3() { :; }
classify_account_state() { ACCOUNT_STATE=fresh; }
detect_existing_installation() { UPDATE_ELIGIBLE=false; }
create_managed_snd_account() { :; }
groups() { echo 'deploy : deploy ''' + ('snd' if member else '') + r''' '; }
usermod() { echo "usermod $*"; }
chown() { echo "chown $*"; }
chmod() { echo "chmod $*"; }
systemctl() { return 1; }
repair_runtime_storage() { :; }
update_application() { echo "umask $(umask)"; }
publish_dashboard_endpoint() { :; }
discard_caddy_proxy_rollback() { :; }
discard_rollback_point() { :; }
main
''')
    assert result.returncode == 0, result.stderr
    assert "usermod" not in result.stdout
    ownership = next(line for line in result.stdout.splitlines() if line.startswith("chown root:root "))
    app, package = ownership.removeprefix("chown root:root ").split()
    assert app.endswith("/app")
    assert package == app + "/simple_network_dashboard"
    assert f"chmod 00755 {app} {package}" in result.stdout
    assert "chown snd:snd" not in result.stdout
    assert "umask 0022" in result.stdout
    assert ("sudo gpasswd -d deploy snd" in result.stdout) == member


def test_apply_builds_and_precompiles_as_root(tmp_path):
    result = run_shell(tmp_path, r'''
source ./install.sh
APP_DIR="$1/app"
copy_application_files() { :; }
sudo() { echo "unexpected sudo $*"; return 1; }
python3() {
    echo "python3 $*"
    mkdir -p "$3/bin"
    printf '#!/bin/bash\necho "pip $*"\n' > "$3/bin/pip"
    printf '#!/bin/bash\necho "python $*"\n' > "$3/bin/python"
    command chmod +x "$3/bin/pip" "$3/bin/python"
}
chown() { :; }
chmod() { :; }
initialize_authentication() { :; }
install_reset_command() { :; }
write_service_unit() { :; }
systemctl() { :; }
start_dashboard_backend() { :; }
apply_new_version
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "python3 -m venv " in result.stdout
    assert "pip install --require-hashes" in result.stdout
    assert "--no-cache-dir" in result.stdout
    assert "python -m compileall -q " in result.stdout


def make_symlink(link, target):
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Real symlink creation unavailable: {exc}")


def test_loose_file_replaces_symlink_without_touching_target(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("keep", encoding="utf-8")
    make_symlink(app / "uninstall.sh", outside)
    result = run_shell(tmp_path, r'''
source ./install.sh
APP_DIR="$1/app"
chown() { :; }
install() { shift 4; command install "$@"; }
copy_application_files
''')
    assert result.returncode == 0, result.stderr
    assert not (app / "uninstall.sh").is_symlink()
    assert (app / "uninstall.sh").read_bytes() == (ROOT / "uninstall.sh").read_bytes()
    assert outside.read_text(encoding="utf-8") == "keep"


def test_probe_uses_isolated_system_python(tmp_path):
    result = run_shell(tmp_path, r'''
source ./install.sh
APP_DIR="$1/app"
python3() { [[ "$1" == -I && "$2" == -c ]] || return 99; echo "system probe $4"; }
dashboard_probe 3001
dashboard_probe 3001 /
''')
    assert result.returncode == 0, result.stderr
    assert result.stdout == "system probe http://127.0.0.1:3001/login\nsystem probe http://127.0.0.1:3001/\n"


@pytest.mark.parametrize("failure", ["none", "filesystem", "normalize", "constraints", "verify", "checksum", "chown", "chmod", "publish"])
def test_certificate_stage_is_private_and_cleaned(tmp_path, failure):
    result = run_shell(tmp_path, r'''
source ./install.sh
DATA_DIR="$1/data"
mkdir "$DATA_DIR"
CADDY_ROOT_CERT="$1/root.crt"
DASHBOARD_ROOT_CERT="$DATA_DIR/caddy-root-ca.crt"
printf source > "$CADDY_ROOT_CERT"
FAILURE=''' + failure + r'''
stat() {
    if [ "$2" = '%d' ]; then
        if [ "$FAILURE" = filesystem ] && [ "$3" = "$DATA_DIR" ]; then echo 2; else echo 1; fi
    else
        echo caddy:caddy:600
    fi
}
openssl() {
    case "$*" in
        *'-out '*)
            [[ "${@: -1}" == "${DATA_DIR%/*}/.snd-cert."*/* ]] || return 98
            [[ "$(command stat -c '%a' "$(dirname "${@: -1}")")" == 700 ]] || return 97
            echo normalized >&2
            [[ "$FAILURE" != normalize ]] || return 1
            printf public > "${@: -1}"
            ;;
        *'-ext basicConstraints'*) [[ "$FAILURE" != constraints ]] && echo CA:TRUE ;;
        verify*) [[ "$FAILURE" != verify ]] ;;
    esac
}
sha256sum() { [[ "$FAILURE" != checksum ]] && command sha256sum "$@"; }
chown() { [[ "$FAILURE" != chown ]]; }
chmod() { [[ "$FAILURE" != chmod ]] && command chmod "$@"; }
mv() { [[ "$FAILURE" != publish ]] && command mv "$@"; }
if export_caddy_root_certificate; then echo success; else echo failed; fi
''')
    assert result.returncode == 0, result.stderr
    if failure == "filesystem":
        assert "same filesystem" in result.stdout
        assert "normalized" not in result.stderr
    else:
        assert "normalized" in result.stderr
    assert ("success" in result.stdout) == (failure == "none"), result.stdout
    assert not list(tmp_path.glob(".snd-cert.*"))
    assert not list((tmp_path / "data").glob(".caddy-root-ca.*"))


def test_certificate_stage_never_writes_through_planted_link(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("keep", encoding="utf-8")
    make_symlink(data / ".caddy-root-ca.planted", outside)
    result = run_shell(tmp_path, r'''
source ./install.sh
DATA_DIR="$1/data"
CADDY_ROOT_CERT="$1/root.crt"
DASHBOARD_ROOT_CERT="$DATA_DIR/caddy-root-ca.crt"
printf source > "$CADDY_ROOT_CERT"
stat() { echo caddy:caddy:600; }
chown() { :; }
openssl() {
    case "$*" in
        *'-out '*) [[ "${@: -1}" != "$DATA_DIR/"* ]] && printf public > "${@: -1}" ;;
        *'-ext basicConstraints'*) echo CA:TRUE ;;
        verify*) : ;;
    esac
}
export_caddy_root_certificate
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert outside.read_text(encoding="utf-8") == "keep"
    assert (data / ".caddy-root-ca.planted").is_symlink()
    assert (data / "caddy-root-ca.crt").read_text(encoding="utf-8") == "public"


@pytest.mark.parametrize("unsafe", ["app", "owner", "other", "python", "none"])
def test_reset_guard_checks_tree_and_resolved_python(tmp_path, unsafe):
    result = run_shell(tmp_path, r'''
TEST_ROOT="$1"
APP_DIR="$TEST_ROOT/app"
mkdir -p "$APP_DIR/venv/bin"
touch "$APP_DIR/venv/bin/python" "$APP_DIR/owner" "$APP_DIR/other" "$TEST_ROOT/python"
UNSAFE=''' + unsafe + r'''
find() {
    [[ "$1" == -P ]] || return 99
    if [ "$2" = "$APP_DIR" ]; then
        [[ "$*" == *' ( ! -uid 0 -o ( ! -type l -perm /022 ) ) -print -quit' ]] || return 99
    else
        [[ "$*" == *' -maxdepth 0 ( ! -uid 0 -o -perm /022 ) -print -quit' ]] || return 99
    fi
    case "$2:$UNSAFE" in
        "$APP_DIR:app") echo "$APP_DIR" ;;
        "$APP_DIR:owner") echo "$APP_DIR/owner" ;;
        "$APP_DIR:other") echo "$APP_DIR/other" ;;
        "$TEST_ROOT/python:python") echo "$TEST_ROOT/python" ;;
    esac
}
readlink() { echo "$TEST_ROOT/python"; }
exec() { echo "python executed $*"; }
source <(sed -e 's/"${EUID}" -ne 0/0 -ne 0/' -e 's|APP_DIR="/opt/simple-network-dashboard"|APP_DIR="$TEST_ROOT/app"|' snd-reset-password)
''')
    if unsafe == "none":
        assert result.returncode == 0, result.stderr
        assert "python executed" in result.stdout
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        expected = {"app": "/app", "owner": "/app/owner", "other": "/app/other", "python": "/python"}[unsafe]
        assert expected in result.stderr
        assert "latest installer" in result.stderr
        assert "python executed" not in result.stdout


def test_reset_marker_matches_both_scripts():
    marker = b"# Simple Network Dashboard managed password reset command v1"
    assert (ROOT / "snd-reset-password").read_bytes().splitlines()[1] == marker
    for name in ("install.sh", "uninstall.sh"):
        assert b'RESET_COMMAND_MARKER="' + marker + b'"' in (ROOT / name).read_bytes().splitlines()


def test_backup_reads_as_snd(tmp_path):
    result = run_shell(tmp_path, r'''
source ./uninstall.sh
DATA_DIR="$1/data"
BACKUP_DIR="$1/backup"
mkdir "$DATA_DIR" "$BACKUP_DIR"
printf config > "$DATA_DIR/devices.json"
BACKUP_OWNER=deploy
BACKUP_GROUP=deploy
chown() { :; }
runuser() {
    [[ "$*" == "-u snd -- cat -- $DATA_DIR/devices.json" ]] || return 99
    echo snd-read >&2
    shift 3
    "$@"
}
backup_private_config_file "$DATA_DIR/devices.json"
''')
    assert result.returncode == 0, result.stderr
    assert "snd-read" in result.stderr
    assert (tmp_path / "backup" / "devices.json").read_text(encoding="utf-8") == "config"


def test_backup_refuses_symlink_source(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("private", encoding="utf-8")
    make_symlink(data / "devices.json", outside)
    result = run_shell(tmp_path, r'''
source ./uninstall.sh
DATA_DIR="$1/data"
BACKUP_DIR="$1/backup"
mkdir "$BACKUP_DIR"
runuser() { echo unexpected-read; return 1; }
if backup_private_config_file "$DATA_DIR/devices.json"; then exit 10; fi
test ! -e "$BACKUP_DIR/devices.json"
''')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "unexpected-read" not in result.stdout


@pytest.mark.parametrize("witness", ["snd", "symlink", "missing", "root", "writable", "unowned-command"])
def test_installer_reset_witness_requires_trustworthy_metadata(tmp_path, witness):
    app = tmp_path / "app"
    app.mkdir()
    outside = tmp_path / "reset"
    outside.write_bytes((ROOT / "snd-reset-password").read_bytes())
    wrapper = app / "snd-reset-password"
    if witness == "symlink":
        target = tmp_path / "target"
        target.write_text("modified", encoding="utf-8")
        make_symlink(wrapper, target)
    elif witness != "missing":
        wrapper.write_text("modified", encoding="utf-8")
    result = run_shell(tmp_path, r"""
source ./install.sh
APP_DIR="$1/app"
RESET_COMMAND="$1/reset"
WITNESS=""" + witness + r"""
stat() {
    if [ "$3" = "$RESET_COMMAND" ]; then
        if [ "$WITNESS" = unowned-command ]; then echo 1000:1000:755; else echo 0:0:755; fi
    elif [ "$WITNESS" = snd ]; then
        echo 1000:1000:755
    elif [ "$WITNESS" = writable ]; then
        echo 0:0:775
    else
        echo 0:0:755
    fi
}
verify_reset_command_destination
""")
    if witness in {"root", "unowned-command"}:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Refusing to replace" in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "was not used to verify" in result.stdout


@pytest.mark.parametrize("record_kind", ["caddy", "ufw"])
@pytest.mark.parametrize("failed_sync", [1, 2, 3])
def test_failed_flush_while_replacing_a_record_leaves_it_unusable(tmp_path, record_kind, failed_sync):
    result = run_shell(tmp_path, _CADDY_SAVE_SETUP + f"\nrecord_kind={record_kind}\nfailed_sync={failed_sync}\n" + r"""
chmod() { :; }
chown() { :; }
save_record() {
    if [ "$record_kind" = caddy ]; then
        save_caddy_rollback_state "$record" "$1/original-caddy" "" false "$1/original-caddy" "$1/original-caddy"
    else
        UFW_SNAPSHOT_RULES=8443/tcp
        save_ufw_rollback_state "$record"
    fi
}
save_record "$1" || exit 11
[ -f "$record/saved" ] || exit 12
sync_count=0
sync() {
    [ "$1" = -f ] || return 0
    [ "${@: -1}" = "$record" ] || exit 98
    sync_count=$((sync_count + 1))
    [ "$sync_count" -ne "$failed_sync" ]
}
if save_record "$1"; then exit 10; fi
[ "$sync_count" -eq "$failed_sync" ] || exit 13
[ ! -e "$record/saved" ] || exit 14
""")
    assert result.returncode == 0, result.stdout + result.stderr
