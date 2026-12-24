#!/usr/bin/env bash
set -e

APP_DIR="/opt/simple-network-dashboard"
DATA_DIR="/var/lib/simple-network-dashboard"
LOG_DIR="/var/log/simple-network-dashboard"
SERVICE_NAME="simple-network-dashboard"
UNIT_DEST="/etc/systemd/system/${SERVICE_NAME}.service"
INSTALL_STATE_DIR="/etc/simple-network-dashboard"
INSTALL_STATE="${INSTALL_STATE_DIR}/install-state"
UNINSTALL_MARKER="/etc/simple-network-dashboard/uninstalling"
SETUP_LOCK="/run/simple-network-dashboard-setup.lock"
MIN_PYTHON_MAJOR=3
MIN_PYTHON_MINOR=11
PORT_MIN=3000
PORT_MAX=3010
FORCED_PORT=""
HTTPS_PORT=""
HTTPS_PORT_WAS_SET=false
HTTPS_PORT_DEFAULT=443
HTTPS_PORT_MIN=8443
HTTPS_PORT_MAX=8453
HTTPS_HOST=""
HTTPS_BIND=""
HTTPS_HOST_WAS_SET=false
PUBLIC_ORIGIN=""
CADDY_APP_CONFIG="/etc/caddy/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import ${CADDY_APP_CONFIG}"
UFW_COMMENT="Simple Network Dashboard HTTPS"
UFW_DEFAULTS_FILE=/etc/default/ufw
CADDY_APP_MARKER="# Simple Network Dashboard managed proxy v1"
CADDY_IMPORT_COMMENT="# Simple Network Dashboard managed Caddy import"
CADDY_GLOBAL_MARKER="# Simple Network Dashboard managed global options v1"
HTTPS_DISABLE_REDIRECTS=false
# How long apt-get waits for another package manager (such as Ubuntu's daily
# automatic update) to release its lock before giving up, in seconds.
APT_LOCK_WAIT_SECONDS=300
CADDY_HOME="/var/lib/caddy"
CADDY_DATA_HOME="${CADDY_HOME}/.local/share"
CADDY_ROOT_CERT="${CADDY_DATA_HOME}/caddy/pki/authorities/local/root.crt"
DASHBOARD_ROOT_CERT="${DATA_DIR}/caddy-root-ca.crt"
AUTH_FILE="${DATA_DIR}/auth.json"
SESSIONS_FILE="${DATA_DIR}/sessions.json"
SNMP_CREDENTIALS_FILE="${DATA_DIR}/snmp-credentials.json"
RESET_COMMAND="/usr/local/sbin/snd-reset-password"
RESET_COMMAND_MARKER="# Simple Network Dashboard managed password reset command v1"
CADDY_ROLLBACK_CADDYFILE=""
CADDY_ROLLBACK_APP_CONFIG=""
CADDY_ROLLBACK_HAD_APP_CONFIG=false
DASHBOARD_WAS_ACTIVE=false
DASHBOARD_INSTALLED_CADDY=false
# Any non-empty application directory is saved before replacement.
UPDATE_ELIGIBLE=false
ROLLBACK_ACTIVE=false
FAILURE_CAUSE=""
# Extra space beyond the two new environments, in KiB (200 MiB).
DISK_MARGIN_KB=204800
# Readiness check timings, in seconds. Tests shrink them.
READY_TIMEOUT_SECONDS=30
READY_POLL_SECONDS=1
READY_CONFIRMATIONS=3
READY_REQUEST_TIMEOUT_SECONDS=2
READY_PROBE_SCRIPT=$(cat <<'PY'
import sys
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
try:
    with opener.open(sys.argv[1], timeout=float(sys.argv[2])) as response:
        sys.exit(0 if response.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
)

usage() {
    echo "Usage: $0 [--port N] [--https-host HOST] [--https-port N]"
}

is_valid_port() {
    [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]
}

is_valid_ipv4() {
    local address="$1"
    local part
    local -a parts

    IFS='.' read -r -a parts <<< "$address"
    [ "${#parts[@]}" -eq 4 ] || return 1
    for part in "${parts[@]}"; do
        [[ "$part" =~ ^[0-9]{1,3}$ ]] || return 1
        [ "$((10#$part))" -le 255 ] || return 1
    done
}

is_lan_ipv4() {
    local address="$1"
    local first second

    is_valid_ipv4 "$address" || return 1
    IFS='.' read -r first second _ <<< "$address"
    if [ "$first" -eq 10 ]; then
        return 0
    fi
    if [ "$first" -eq 192 ] && [ "$second" -eq 168 ]; then
        return 0
    fi
    if [ "$first" -eq 172 ] && [ "$second" -ge 16 ] && [ "$second" -le 31 ]; then
        return 0
    fi
    return 1
}

detect_lan_ipv4() {
    local address

    while IFS= read -r address; do
        if is_lan_ipv4 "$address"; then
            printf '%s\n' "$address"
            return 0
        fi
    done < <(hostname -I 2>/dev/null | tr ' ' '\n')
    return 1
}

is_local_lan_ipv4() {
    local address="$1"
    local candidate

    while IFS= read -r candidate; do
        if [ "$candidate" = "$address" ] && is_lan_ipv4 "$candidate"; then
            return 0
        fi
    done < <(hostname -I 2>/dev/null | tr ' ' '\n')
    return 1
}

is_valid_https_host() {
    local host="$1"
    local label
    local -a labels

    if is_valid_ipv4 "$host"; then
        is_lan_ipv4 "$host"
        return
    fi
    [[ "$host" =~ ^[0-9]+(\.[0-9]+){3}$ ]] && return 1
    [ "${#host}" -le 253 ] || return 1
    [[ "$host" =~ ^[A-Za-z0-9.-]+$ ]] || return 1
    [[ "$host" != .* ]] && [[ "$host" != *. ]] || return 1
    IFS='.' read -r -a labels <<< "$host"
    for label in "${labels[@]}"; do
        [ -n "$label" ] && [ "${#label}" -le 63 ] || return 1
        [[ "$label" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$ ]] || return 1
    done
}

parse_install_arguments() {
    FORCED_PORT=""
    HTTPS_PORT=""
    HTTPS_PORT_WAS_SET=false
    HTTPS_HOST=""
    HTTPS_BIND=""
    HTTPS_HOST_WAS_SET=false

    while [ $# -gt 0 ]; do
        case "$1" in
            --port|--https-port|--https-host)
                if [ $# -lt 2 ] || [ -z "$2" ]; then
                    echo "Error: $1 requires a value."
                    usage
                    return 1
                fi
                case "$1" in
                    --port) FORCED_PORT="$2" ;;
                    --https-port) HTTPS_PORT="$2"; HTTPS_PORT_WAS_SET=true ;;
                    --https-host) HTTPS_HOST="$2"; HTTPS_HOST_WAS_SET=true ;;
                esac
                shift 2
                ;;
            --port=*) FORCED_PORT="${1#--port=}"; shift ;;
            --https-port=*) HTTPS_PORT="${1#--https-port=}"; HTTPS_PORT_WAS_SET=true; shift ;;
            --https-host=*) HTTPS_HOST="${1#--https-host=}"; HTTPS_HOST_WAS_SET=true; shift ;;
            *)
                echo "Error: unknown argument '$1'."
                usage
                return 1
                ;;
        esac
    done

    if [ -n "$FORCED_PORT" ] && ! is_valid_port "$FORCED_PORT"; then
        echo "Error: --port must be a numeric port between 1 and 65535, got '$FORCED_PORT'."
        return 1
    fi
    if [ "$HTTPS_PORT_WAS_SET" = true ] && ! is_valid_port "$HTTPS_PORT"; then
        echo "Error: --https-port must be a numeric port between 1 and 65535, got '$HTTPS_PORT'."
        return 1
    fi
    if ! HTTPS_BIND=$(detect_lan_ipv4); then
        echo "Error: could not detect a private local IPv4 address for the HTTPS listener."
        return 1
    fi
    if [ "$HTTPS_HOST_WAS_SET" = false ]; then
        HTTPS_HOST="$HTTPS_BIND"
    fi
    if ! is_valid_https_host "$HTTPS_HOST"; then
        echo "Error: --https-host must be a valid IPv4 address or DNS hostname; IPv4 addresses must be private and locally assigned, got '$HTTPS_HOST'."
        usage
        return 1
    fi
    if is_valid_ipv4 "$HTTPS_HOST"; then
        if ! is_local_lan_ipv4 "$HTTPS_HOST"; then
            echo "Error: --https-host must be a valid IPv4 address or DNS hostname; IPv4 addresses must be private and locally assigned, got '$HTTPS_HOST'."
            usage
            return 1
        fi
        HTTPS_BIND="$HTTPS_HOST"
    fi
}

listeners_for_port() {
    local port="$1"

    awk -v port="$port" '
        $1 == "LISTEN" {
            endpoint = $4
            sub(/.*:/, "", endpoint)
            gsub(/]/, "", endpoint)
            if (endpoint == port) print
        }
    ' <<< "$SS_LISTENERS"
}

inspect_caddy_state() {
    local load_state dpkg_status

    CADDY_STATE="fresh"
    CADDY_BINARY=$(command -v caddy 2>/dev/null || true)
    CADDY_CONFIG_PATH=""
    if ! command -v systemctl &>/dev/null; then
        echo "Error: systemctl is required to inspect existing Caddy management."
        return 1
    fi
    if ! load_state=$(systemctl show --property=LoadState --value caddy 2>/dev/null); then
        echo "Error: could not inspect the caddy systemd service."
        return 1
    fi

    if [ "$load_state" = "not-found" ]; then
        if [ -n "$CADDY_BINARY" ]; then
            echo "Error: Caddy binary found at $CADDY_BINARY but no caddy systemd service was found."
            echo "Refusing to modify an unsupported Caddy setup."
            return 1
        fi
        return 0
    fi
    if [ -z "$CADDY_BINARY" ]; then
        if dpkg_status=$(dpkg-query -W -f='${db:Status-Abbrev}' caddy 2>/dev/null) \
            && [ "$dpkg_status" = "rc " ]; then
            echo "Error: Caddy was removed but its configuration was kept."
            echo "Optional: back up /etc/caddy and /var/lib/caddy (the second holds Caddy's certificates)."
            echo "Run sudo apt-get install caddy to restore Caddy while keeping its existing configuration."
            echo "Run this installer again."
            echo "Destructive alternative for a clean start: sudo apt-get purge caddy deletes /etc/caddy and /var/lib/caddy, including Caddy's certificates. Every device that trusts the dashboard's certificate would have to trust a new one."
            return 1
        fi
        echo "Error: a caddy systemd service exists but its Caddy binary could not be found."
        echo "Refusing to modify an unsupported Caddy setup."
        return 1
    fi

    CADDY_EXEC_START=$(systemctl show --property=ExecStart --value caddy 2>/dev/null) || {
        echo "Error: could not inspect the caddy systemd service launch command."
        return 1
    }
    if [[ "$CADDY_EXEC_START" == *"--resume"* ]] \
        || [[ "$CADDY_EXEC_START" == *"--adapter json"* ]] \
        || [[ "$CADDY_EXEC_START" == *".json"* ]]; then
        echo "Error: Caddy uses API/resume or JSON configuration and is not supported by this installer."
        return 1
    fi
    if [[ ! "$CADDY_EXEC_START" =~ caddy[[:space:]]+run[[:space:]] ]]; then
        echo "Error: caddy systemd service is not launched with 'caddy run'."
        echo "Refusing to modify an unsupported Caddy setup."
        return 1
    fi
    # systemd reports the program it starts as path=; it must be the same file
    # as the caddy found on PATH, not just a program whose name ends in caddy.
    if [[ ! "$CADDY_EXEC_START" =~ (^|[[:space:]])path=([^[:space:];]+) ]] \
        || [ ! "${BASH_REMATCH[2]}" -ef "$CADDY_BINARY" ]; then
        echo "Error: caddy systemd service does not start the Caddy binary at $CADDY_BINARY."
        echo "Refusing to modify an unsupported Caddy setup."
        return 1
    fi
    if [[ "$CADDY_EXEC_START" =~ --config[[:space:]]+([^[:space:];]+) ]]; then
        CADDY_CONFIG_PATH="${BASH_REMATCH[1]}"
    fi
    if [[ "$CADDY_CONFIG_PATH" != *Caddyfile ]]; then
        echo "Error: caddy systemd service does not use a Caddyfile configuration."
        echo "Refusing to modify an unsupported Caddy setup."
        return 1
    fi
    CADDY_STATE="compatible"
}

https_port_available() {
    local port="$1"
    local listeners

    listeners=$(listeners_for_port "$port")
    if [ -z "$listeners" ]; then
        return 0
    fi
    # A compatible Caddy already bound to the port is our own listener.
    if [ "$CADDY_STATE" = "compatible" ] && ! grep -qv 'users:(("caddy",' <<< "$listeners"; then
        return 0
    fi
    return 1
}

reload_or_start_caddy() {
    # Reload a running Caddy so existing sites keep serving without a drop.
    # Start it when it is not running, which is the case on a fresh install
    # where Caddy failed to bind its default port 80 because another service
    # already held it. A bare reload cannot bring a stopped Caddy up.
    if systemctl is-active --quiet caddy; then
        systemctl reload caddy
    else
        systemctl start caddy
    fi
}

select_https_port() {
    local candidate recorded

    # An explicit --https-port is honored as chosen, matching --port for the
    # backend: the administrator's selection is used without a free-port search.
    if [ "$HTTPS_PORT_WAS_SET" = true ]; then
        return 0
    fi

    # Updates keep the previously chosen HTTPS port, matching select_backend_port's
    # readback of the backend port from the deployed unit file. The prior port is
    # read from the deployed app config's site-opener line and reused only if it
    # is still available, so a dashboard that moved to a fallback port stays there
    # instead of reverting to 443 whenever 443 later frees up.
    if [ -f "$CADDY_APP_CONFIG" ] && [ ! -L "$CADDY_APP_CONFIG" ]; then
        recorded=$(grep -oE '^[A-Za-z0-9._-]+:[0-9]+ \{$' "$CADDY_APP_CONFIG" | head -n1 | sed -E 's/.*:([0-9]+) \{$/\1/')
        if [ -n "$recorded" ] && is_valid_port "$recorded" && https_port_available "$recorded"; then
            HTTPS_PORT="$recorded"
            return 0
        fi
    fi

    if https_port_available "$HTTPS_PORT_DEFAULT"; then
        HTTPS_PORT="$HTTPS_PORT_DEFAULT"
        return 0
    fi

    candidate=$HTTPS_PORT_MIN
    while [ "$candidate" -le "$HTTPS_PORT_MAX" ]; do
        if https_port_available "$candidate"; then
            HTTPS_PORT="$candidate"
            return 0
        fi
        candidate=$((candidate + 1))
    done

    echo "Error: no free HTTPS port found (tried ${HTTPS_PORT_DEFAULT} and ${HTTPS_PORT_MIN}-${HTTPS_PORT_MAX})."
    return 1
}

preflight_https() {
    if ! command -v ss &>/dev/null; then
        echo "Error: ss is required to inspect HTTPS listeners. Install iproute2 and re-run."
        return 1
    fi
    if ! SS_LISTENERS=$(ss -H -ltnp 2>/dev/null); then
        echo "Error: could not inspect TCP listeners with ss."
        return 1
    fi
    if ! inspect_caddy_state; then
        return 1
    fi
    if ! select_https_port; then
        return 1
    fi

    # Caddy's automatic HTTPS binds port 80 for HTTP-to-HTTPS redirects. If
    # port 80 is held by anything other than our own Caddy, disable those
    # redirects so an occupied port 80 does not break the install.
    if https_port_available 80; then
        HTTPS_DISABLE_REDIRECTS=false
    else
        HTTPS_DISABLE_REDIRECTS=true
    fi
}

# apt-get update ignores DPkg::Lock::Timeout: while another refresh holds the
# package-list lock (such as Ubuntu's daily one), it fails at once. Retry while
# a lock is the reason, up to APT_LOCK_WAIT_SECONDS. Any other failure stops at
# once. Messages are read in the C locale so the lock error is recognised in
# any language.
apt_get_update_waiting() {
    local output status waited=0

    output=$(mktemp) || return 1
    while true; do
        LC_ALL=C apt-get -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_SECONDS" update 2>&1 | tee -- "$output"
        status=${PIPESTATUS[0]}
        if [ "$status" -eq 0 ]; then
            rm -f -- "$output"
            return 0
        fi
        if ! grep -q '^E: Could not get lock ' -- "$output" \
            || [ "$waited" -ge "$APT_LOCK_WAIT_SECONDS" ]; then
            rm -f -- "$output"
            if [ "$waited" -gt 0 ]; then
                echo "Error: the package lists could not be refreshed after waiting ${waited} seconds for another package manager."
            fi
            return "$status"
        fi
        echo "Another package manager is refreshing the package lists. Waiting for it to finish (${waited} of ${APT_LOCK_WAIT_SECONDS} seconds)..."
        sleep 5
        waited=$((waited + 5))
    done
}

install_caddy_if_fresh() {
    local caddy_key caddy_list base_caddyfile

    if [ "$CADDY_STATE" != "fresh" ]; then
        return 0
    fi
    if ! command -v apt-get &>/dev/null; then
        echo "Error: installing Caddy requires apt-get."
        return 1
    fi

    apt-get -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_SECONDS" install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg || return 1
    if ! command -v curl &>/dev/null || ! command -v gpg &>/dev/null; then
        echo "Error: Caddy prerequisites did not install curl and gpg."
        return 1
    fi
    caddy_key=$(mktemp) || return 1
    caddy_list=$(mktemp) || { rm -f -- "$caddy_key"; return 1; }
    trap 'rm -f -- "$caddy_key" "$caddy_list"' RETURN
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' -o "$caddy_key" || return 1
    gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg "$caddy_key" || return 1
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' -o "$caddy_list" || return 1
    install -m 0644 -- "$caddy_list" /etc/apt/sources.list.d/caddy-stable.list || return 1
    chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg || return 1
    chmod o+r /etc/apt/sources.list.d/caddy-stable.list || return 1
    apt_get_update_waiting || return 1
    apt-get -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_SECONDS" install -y caddy || return 1

    if ! inspect_caddy_state || [ "$CADDY_STATE" != "compatible" ]; then
        echo "Error: installed Caddy is not a compatible Caddyfile-managed systemd service."
        return 1
    fi

    # The apt package ships a stock Caddyfile with a default welcome site bound
    # to port 80. Left in place, that site competes for port 80 on every fresh
    # install, so replace it with a minimal, site-free base before anything is
    # layered on top of it.
    base_caddyfile=$(mktemp "$(dirname "$CADDY_CONFIG_PATH")/.simple-network-dashboard-Caddyfile-base.XXXXXX") || {
        echo "Error: could not stage a replacement Caddyfile."
        return 1
    }
    trap 'rm -f -- "$caddy_key" "$caddy_list" "$base_caddyfile"' RETURN
    if ! printf '# Simple Network Dashboard managed base Caddyfile\n' > "$base_caddyfile"; then
        echo "Error: could not write the replacement Caddyfile."
        return 1
    fi
    if ! publish_caddyfile "$base_caddyfile"; then
        echo "Error: could not publish the replacement Caddyfile."
        return 1
    fi
    DASHBOARD_INSTALLED_CADDY=true
}

verify_caddy_persistent_storage() {
    local service_user service_group service_environment account_home item
    local xdg_data_home_count=0
    local xdg_data_home_value=""
    local -a service_environment_items

    service_user=$(systemctl show --property=User --value caddy 2>/dev/null) || return 1
    service_group=$(systemctl show --property=Group --value caddy 2>/dev/null) || return 1
    service_environment=$(systemctl show --property=Environment --value caddy 2>/dev/null) || return 1
    account_home=$(getent passwd caddy | awk -F: '$1 == "caddy" { print $6; exit }') || return 1
    if [ "$service_user" != "caddy" ] || [ "$service_group" != "caddy" ] \
        || [ "$account_home" != "$CADDY_HOME" ]; then
        echo "Error: Caddy must use the standard caddy:caddy systemd identity and persistent data home ${CADDY_DATA_HOME}."
        echo "Refusing to modify a Caddy installation with non-standard certificate storage."
        return 1
    fi
    read -r -a service_environment_items <<< "$service_environment"
    for item in "${service_environment_items[@]}"; do
        item="${item#\"}"
        item="${item%\"}"
        if [[ "$item" == XDG_DATA_HOME=* ]]; then
            xdg_data_home_count=$((xdg_data_home_count + 1))
            xdg_data_home_value="${item#XDG_DATA_HOME=}"
        fi
    done
    if [ "$xdg_data_home_count" -gt 1 ] \
        || { [ "$xdg_data_home_count" -eq 1 ] && [ "$xdg_data_home_value" != "$CADDY_DATA_HOME" ]; }; then
        echo "Error: Caddy has a non-standard XDG_DATA_HOME override."
        echo "Refusing to modify a Caddy installation with non-standard certificate storage."
        return 1
    fi
    if [ -L "$CADDY_HOME" ] || [ ! -d "$CADDY_HOME" ]; then
        echo "Error: Caddy persistent home is unsafe or missing: $CADDY_HOME"
        return 1
    fi
}

count_caddy_imports() {
    awk -v comment="$CADDY_IMPORT_COMMENT" -v import_line="$CADDY_IMPORT_LINE" '
        $0 == import_line { total++ }
        previous == comment && $0 == import_line { managed++ }
        { previous=$0 }
        END { printf "%d %d\n", total + 0, managed + 0 }
    ' "$1"
}

caddy_global_block_state() {
    local file="$1" line trimmed last_comment=""

    while IFS= read -r line || [ -n "$line" ]; do
        trimmed=$(printf '%s' "$line" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        [ -z "$trimmed" ] && continue
        if [[ "$trimmed" == \#* ]]; then
            last_comment="$trimmed"
            continue
        fi
        if [ "$trimmed" = "{" ]; then
            if [ "$last_comment" = "$CADDY_GLOBAL_MARKER" ]; then
                printf 'ours\n'
            else
                printf 'foreign\n'
            fi
            return 0
        fi
        printf 'none\n'
        return 0
    done < "$file"
    printf 'none\n'
}

# Succeed when the Caddyfile's first global options block already turns Caddy's
# automatic HTTP-to-HTTPS redirects off, so nothing needs adding to it.
caddy_global_block_disables_redirects() {
    local file="$1"

    awk '
        { line=$0; gsub(/^[[:space:]]+|[[:space:]]+$/, "", line) }
        !started {
            if (line == "" || line ~ /^#/) next
            if (line == "{") { started=1; depth=1; next }
            exit 1
        }
        {
            depth += gsub(/{/, "{", line)
            depth -= gsub(/}/, "}", line)
            if (line ~ /^auto_https[[:space:]]+disable_redirects([[:space:]]|$)/) found=1
            if (line ~ /^auto_https[[:space:]]+off([[:space:]]|$)/) found=1
            if (depth <= 0) exit (found ? 0 : 1)
        }
        END { exit (found ? 0 : 1) }
    ' "$file"
}

# Succeed when the marked global options block is exactly what the installer
# wrote: the marker, an opening brace, the redirect option, and a closing brace.
caddy_global_block_is_original() {
    awk -v marker="$CADDY_GLOBAL_MARKER" '
        !start && $0 == marker { start=NR; next }
        !start { next }
        NR == start+1 { ok=($0 == "{"); next }
        NR == start+2 { ok=ok && ($0 ~ /^[ \t]*auto_https[ \t]+disable_redirects[ \t]*$/); next }
        NR == start+3 { closed=ok && ($0 ~ /^[ \t]*}[ \t]*$/); exit }
        END { exit (closed ? 0 : 1) }
    ' "$1"
}

reconcile_caddy_global_block() {
    local file="$1" state dir tmp

    state=$(caddy_global_block_state "$file")
    dir=$(dirname "$file")

    if [ "$HTTPS_DISABLE_REDIRECTS" = true ]; then
        case "$state" in
            foreign)
                if ! caddy_global_block_disables_redirects "$file"; then
                    echo "Error: port 80 is in use, so Caddy's HTTP-to-HTTPS redirect must be turned off, but this Caddyfile already has its own global options block. Add the line 'auto_https disable_redirects' inside that block and re-run the installer." >&2
                    return 1
                fi
                ;;
            none)
                tmp=$(mktemp "$dir/.simple-network-dashboard-global.XXXXXX") || return 1
                if ! { printf '%s\n{\n    auto_https disable_redirects\n}\n\n' "$CADDY_GLOBAL_MARKER"; cat -- "$file"; } > "$tmp"; then
                    rm -f -- "$tmp"
                    return 1
                fi
                if ! cat -- "$tmp" > "$file"; then
                    rm -f -- "$tmp"
                    return 1
                fi
                rm -f -- "$tmp"
                ;;
            ours)
                :
                ;;
        esac
    else
        case "$state" in
            ours)
                if ! caddy_global_block_is_original "$file"; then
                    echo "Note: the Caddyfile's dashboard global options block has been edited, so it was kept. Port 80 is free now, so you can remove 'auto_https disable_redirects' from it by hand to turn Caddy's HTTP-to-HTTPS redirect back on."
                    return 0
                fi
                tmp=$(mktemp "$dir/.simple-network-dashboard-global.XXXXXX") || return 1
                if ! awk -v marker="$CADDY_GLOBAL_MARKER" '
                    {
                        if (!started && $0 == marker) {
                            started = 1
                            removing = 1
                            next
                        }
                        if (removing) {
                            line = $0
                            gsub(/^[ \t]+|[ \t]+$/, "", line)
                            if (line == "}") {
                                removing = 0
                                skip_blank = 1
                            }
                            next
                        }
                        if (skip_blank) {
                            skip_blank = 0
                            if ($0 == "") next
                        }
                        print
                    }
                ' "$file" > "$tmp"; then
                    rm -f -- "$tmp"
                    return 1
                fi
                if ! cat -- "$tmp" > "$file"; then
                    rm -f -- "$tmp"
                    return 1
                fi
                rm -f -- "$tmp"
                ;;
            none|foreign)
                :
                ;;
        esac
    fi
}

discard_caddy_proxy_rollback() {
    if [ -n "$CADDY_ROLLBACK_CADDYFILE" ]; then
        rm -f -- "$CADDY_ROLLBACK_CADDYFILE" || return 1
    fi
    if [ -n "$CADDY_ROLLBACK_APP_CONFIG" ]; then
        rm -f -- "$CADDY_ROLLBACK_APP_CONFIG" || return 1
    fi
    CADDY_ROLLBACK_CADDYFILE=""
    CADDY_ROLLBACK_APP_CONFIG=""
    CADDY_ROLLBACK_HAD_APP_CONFIG=false
}

# Replace the Caddyfile atomically: stage the new content beside it with the
# same owner, group, permissions, and access lists, then rename it over the
# live file, flushing to disk before and after, so a power cut leaves the old
# or new file whole. A second hard link to the Caddyfile keeps the old content.
# The proxy config is flushed first as well, since the Caddyfile may import it
# from another filesystem.
publish_caddyfile() {
    local config_dir staged link_count

    if [ ! -f "$CADDY_CONFIG_PATH" ] || [ -L "$CADDY_CONFIG_PATH" ]; then
        echo "Error: Caddyfile path is not a regular file: $CADDY_CONFIG_PATH"
        return 1
    fi
    config_dir=$(dirname -- "$CADDY_CONFIG_PATH")
    staged=$(mktemp "$config_dir/.simple-network-dashboard-Caddyfile-publish.XXXXXX") || {
        echo "Error: could not stage the new Caddyfile beside $CADDY_CONFIG_PATH"
        return 1
    }
    if ! cp -T -- "$1" "$staged" \
        || ! flush_filesystem "$staged" "$CADDY_APP_CONFIG" \
        || ! cp --attributes-only --preserve=mode,ownership -T -- "$CADDY_CONFIG_PATH" "$staged"; then
        rm -f -- "$staged"
        echo "Error: could not stage the new Caddyfile beside $CADDY_CONFIG_PATH"
        return 1
    fi
    link_count=$(stat -c %h -- "$CADDY_CONFIG_PATH" 2>/dev/null) || link_count=1
    if ! mv -f -T -- "$staged" "$CADDY_CONFIG_PATH"; then
        rm -f -- "$staged"
        echo "Error: could not replace the Caddyfile: $CADDY_CONFIG_PATH"
        return 1
    fi
    if [ "$link_count" -gt 1 ]; then
        echo "Note: the Caddyfile had other hard links; they still hold the previous content: $CADDY_CONFIG_PATH"
    fi
    if ! flush_filesystem "$CADDY_CONFIG_PATH"; then
        echo "Error: could not flush the new Caddyfile to disk: $CADDY_CONFIG_PATH"
        return 1
    fi
}

rollback_caddy_proxy_config() {
    local rollback_failed=false

    if [ -z "$CADDY_ROLLBACK_CADDYFILE" ] || [ -z "$CADDY_ROLLBACK_APP_CONFIG" ]; then
        echo "Error: Caddy rollback state is unavailable."
        return 1
    fi
    publish_caddyfile "$CADDY_ROLLBACK_CADDYFILE" || {
        echo "Error: previous Caddyfile could not be restored."
        rollback_failed=true
    }
    if [ "$CADDY_ROLLBACK_HAD_APP_CONFIG" = true ]; then
        install -m 0644 -- "$CADDY_ROLLBACK_APP_CONFIG" "$CADDY_APP_CONFIG" || {
            echo "Error: previous dashboard proxy config could not be restored."
            rollback_failed=true
        }
    else
        rm -f -- "$CADDY_APP_CONFIG" || {
            echo "Error: partial dashboard proxy config could not be removed."
            rollback_failed=true
        }
    fi
    reload_or_start_caddy || {
        echo "Error: rollback reload of Caddy failed."
        rollback_failed=true
    }
    if [ "$rollback_failed" = true ]; then
        echo "Caddy rollback files were retained at: $CADDY_ROLLBACK_CADDYFILE and $CADDY_ROLLBACK_APP_CONFIG"
        return 1
    fi
    discard_caddy_proxy_rollback
}

is_owned_caddy_app_config() {
    local metadata
    [ -L "$CADDY_APP_CONFIG" ] && return 1
    [ -f "$CADDY_APP_CONFIG" ] || return 1
    metadata=$(stat -c '%u:%g:%a' "$CADDY_APP_CONFIG") || return 1
    [ "$metadata" = "0:0:644" ] || return 1
    [ "$(head -n 1 "$CADDY_APP_CONFIG")" = "$CADDY_APP_MARKER" ]
}

save_caddy_rollback_state() {
    local record="$1" backup_caddyfile="$2" backup_app_config="$3" had_app_config="$4"
    local staged_caddyfile="$5" staged_app_config="$6"

    # Invalidate an earlier record before replacing any of its contents.
    mkdir -p -- "$record" && chown root:root -- "$record" \
        && chmod 0700 -- "$record" || return 1
    if [ -f "$record/saved" ]; then
        rm -f -- "$record/saved" && flush_filesystem "$record" || return 1
    fi
    cp -- "$backup_caddyfile" "$record/Caddyfile" \
        && cmp -s -- "$CADDY_CONFIG_PATH" "$record/Caddyfile" || return 1
    if [ "$had_app_config" = true ]; then
        rm -f -- "$record/app-config-absent" \
            && cp -- "$backup_app_config" "$record/app-config" \
            && cmp -s -- "$CADDY_APP_CONFIG" "$record/app-config" || return 1
    else
        rm -f -- "$record/app-config" && touch "$record/app-config-absent" || return 1
    fi
    printf '%s\n' "$CADDY_CONFIG_PATH" > "$record/config-path" \
        && sha256sum -- "$staged_caddyfile" > "$record/published-caddyfile.sha256" \
        && sha256sum -- "$staged_app_config" > "$record/published-app-config.sha256" \
        && flush_filesystem "$record" && touch "$record/saved" || return 1
    if ! flush_filesystem "$record"; then
        rm -f -- "$record/saved"
        return 1
    fi
}

write_caddy_proxy_config() {
    local config_dir staged_caddyfile validation_caddyfile staged_app_config backup_caddyfile backup_app_config had_app_config=false import_counts import_count managed_import_count validate_output
    local restore_failed=false

    config_dir=$(dirname "$CADDY_CONFIG_PATH")
    if [ ! -f "$CADDY_CONFIG_PATH" ] || [ -L "$CADDY_CONFIG_PATH" ]; then
        echo "Error: Caddyfile path is not a regular file: $CADDY_CONFIG_PATH"
        return 1
    fi
    if { [ -e "$CADDY_APP_CONFIG" ] || [ -L "$CADDY_APP_CONFIG" ]; } && ! is_owned_caddy_app_config; then
        echo "Error: existing dashboard Caddy proxy config is not a root-owned marked regular file."
        return 1
    fi
    staged_caddyfile=$(mktemp "$config_dir/.simple-network-dashboard-Caddyfile.XXXXXX") || return 1
    staged_app_config=$(mktemp "$config_dir/.simple-network-dashboard-proxy.XXXXXX") || {
        rm -f -- "$staged_caddyfile"
        return 1
    }
    validation_caddyfile=$(mktemp "$config_dir/.simple-network-dashboard-validation.XXXXXX") || { rm -f -- "$staged_caddyfile" "$staged_app_config"; return 1; }
    backup_caddyfile=$(mktemp "$config_dir/.simple-network-dashboard-Caddyfile-backup.XXXXXX") || { rm -f -- "$staged_caddyfile" "$staged_app_config" "$validation_caddyfile"; return 1; }
    backup_app_config=$(mktemp "$config_dir/.simple-network-dashboard-proxy-backup.XXXXXX") || { rm -f -- "$staged_caddyfile" "$staged_app_config" "$validation_caddyfile" "$backup_caddyfile"; return 1; }
    trap 'rm -f -- "$staged_caddyfile" "$validation_caddyfile" "$staged_app_config" "$backup_caddyfile" "$backup_app_config"' RETURN

    cp -- "$CADDY_CONFIG_PATH" "$staged_caddyfile" || return 1
    import_counts=$(count_caddy_imports "$staged_caddyfile") || return 1
    read -r import_count managed_import_count <<< "$import_counts"
    if [ "$import_count" -gt 0 ] && { [ "$import_count" -ne 1 ] || [ "$managed_import_count" -ne 1 ]; }; then
        echo "Error: Caddyfile contains an unowned or duplicate dashboard import; refusing to modify it."
        return 1
    fi
    if [ "$import_count" -eq 0 ]; then
        printf '\n%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE" >> "$staged_caddyfile" || return 1
    fi
    if ! reconcile_caddy_global_block "$staged_caddyfile"; then
        return 1
    fi
    # Caddy calls the X-Forwarded-For header_up unnecessary, but it stays: a
    # shared Caddy whose global options set trusted_proxies would otherwise
    # forward a client-supplied value, and the dashboard trusts the header's
    # first entry from a loopback peer.
    if ! cat > "$staged_app_config" <<EOF
${CADDY_APP_MARKER}
${HTTPS_HOST}:${HTTPS_PORT} {
    tls internal
    reverse_proxy 127.0.0.1:${PORT} {
        header_up X-Forwarded-For {remote_host}
    }
}
EOF
    then
        return 1
    fi
    # Validate the exact combined shape before either managed file is published.
    # The validation copy alone points at the staged app snippet; the published
    # Caddyfile retains the stable app-owned import path.
    sed "s|^import ${CADDY_APP_CONFIG}$|import ${staged_app_config}|" "$staged_caddyfile" > "$validation_caddyfile" || return 1
    # Caddy's output is shown only when the check fails; successful validation
    # otherwise emits routine log chatter and a temporary-file formatting warning.
    if ! validate_output=$("$CADDY_BINARY" validate --config "$validation_caddyfile" --adapter caddyfile 2>&1); then
        printf '%s\n' "$validate_output"
        echo "Error: staged Caddy configuration is invalid; no Caddy configuration was changed."
        return 1
    fi

    cp -- "$CADDY_CONFIG_PATH" "$backup_caddyfile" || return 1
    if [ -f "$CADDY_APP_CONFIG" ]; then
        had_app_config=true
        cp -- "$CADDY_APP_CONFIG" "$backup_app_config" || return 1
    fi
    if [ "$ROLLBACK_ACTIVE" = true ] && ! save_caddy_rollback_state "$(rollback_dir_path)/caddy" \
        "$backup_caddyfile" "$backup_app_config" "$had_app_config" "$staged_caddyfile" "$staged_app_config"; then
        echo "Error: could not save the Caddy rollback state; no Caddy configuration was changed."
        echo "Next step: check available disk space and permissions in $(rollback_dir_path), then run the installer again."
        return 1
    fi
    if ! install -m 0644 -- "$staged_app_config" "$CADDY_APP_CONFIG" \
        || ! publish_caddyfile "$staged_caddyfile"; then
        echo "Error: Caddy configuration publication failed; restoring the previous state."
        if ! publish_caddyfile "$backup_caddyfile"; then
            echo "Error: previous Caddyfile could not be restored."
            restore_failed=true
        fi
        if [ "$had_app_config" = true ]; then
            install -m 0644 -- "$backup_app_config" "$CADDY_APP_CONFIG" || {
                echo "Error: previous dashboard proxy config could not be restored."
                restore_failed=true
            }
        else
            rm -f -- "$CADDY_APP_CONFIG" || {
                echo "Error: partial dashboard proxy config could not be removed."
                restore_failed=true
            }
        fi
        if [ "$restore_failed" = true ]; then
            trap 'rm -f -- "$staged_caddyfile" "$validation_caddyfile" "$staged_app_config"' RETURN
            echo "Caddy backup files were kept at: $backup_caddyfile and $backup_app_config"
        fi
        return 1
    fi
    if ! reload_or_start_caddy; then
        echo "Error: Caddy reload failed; restoring the previous dashboard proxy configuration."
        publish_caddyfile "$backup_caddyfile" || {
            echo "Error: previous Caddyfile could not be restored."
            restore_failed=true
        }
        if [ "$had_app_config" = true ]; then
            install -m 0644 -- "$backup_app_config" "$CADDY_APP_CONFIG" || {
                echo "Error: previous dashboard proxy config could not be restored."
                restore_failed=true
            }
        else
            rm -f -- "$CADDY_APP_CONFIG" || {
                echo "Error: partial dashboard proxy config could not be removed."
                restore_failed=true
            }
        fi
        reload_or_start_caddy || echo "Error: rollback reload of Caddy also failed."
        if [ "$restore_failed" = true ]; then
            trap 'rm -f -- "$staged_caddyfile" "$validation_caddyfile" "$staged_app_config"' RETURN
            echo "Caddy backup files were kept at: $backup_caddyfile and $backup_app_config"
        fi
        return 1
    fi
    if ! systemctl is-active --quiet caddy; then
        echo "Error: Caddy did not come up after configuration; restoring the previous dashboard proxy configuration."
        publish_caddyfile "$backup_caddyfile" || {
            echo "Error: previous Caddyfile could not be restored."
            restore_failed=true
        }
        if [ "$had_app_config" = true ]; then
            install -m 0644 -- "$backup_app_config" "$CADDY_APP_CONFIG" || {
                echo "Error: previous dashboard proxy config could not be restored."
                restore_failed=true
            }
        else
            rm -f -- "$CADDY_APP_CONFIG" || {
                echo "Error: partial dashboard proxy config could not be removed."
                restore_failed=true
            }
        fi
        reload_or_start_caddy || echo "Error: rollback reload of Caddy also failed."
        if [ "$restore_failed" = true ]; then
            trap 'rm -f -- "$staged_caddyfile" "$validation_caddyfile" "$staged_app_config"' RETURN
            echo "Caddy backup files were kept at: $backup_caddyfile and $backup_app_config"
        fi
        return 1
    fi
    CADDY_ROLLBACK_CADDYFILE="$backup_caddyfile"
    CADDY_ROLLBACK_APP_CONFIG="$backup_app_config"
    CADDY_ROLLBACK_HAD_APP_CONFIG="$had_app_config"
    trap 'rm -f -- "$staged_caddyfile" "$validation_caddyfile" "$staged_app_config"' RETURN
}

dashboard_ufw_rule_numbers() {
    local numbered
    numbered=$(ufw status numbered 2>/dev/null) || return 1
    awk -v comment="$UFW_COMMENT" '
        $0 ~ ("# " comment "[[:space:]]*$") { line=$0; sub(/^[[:space:]]*\[/, "", line); sub(/\].*/, "", line); gsub(/^[[:space:]]+|[[:space:]]+$/, "", line); print line }
    ' <<< "$numbered" | sort -rn
}

delete_dashboard_ufw_rule_numbers() {
    local rule_numbers="$1"
    while IFS= read -r rule; do
        [ -n "$rule" ] || continue
        ufw --force delete "$rule" || return 1
    done <<< "$rule_numbers"
}

remove_dashboard_ufw_rules() {
    local rule_numbers
    rule_numbers=$(dashboard_ufw_rule_numbers) || return 1
    delete_dashboard_ufw_rule_numbers "$rule_numbers"
}

stale_dashboard_ufw_rule_numbers() {
    local numbered
    numbered=$(ufw status numbered 2>/dev/null) || return 1
    awk -v comment="$UFW_COMMENT" -v port="$HTTPS_PORT" '
        $0 ~ ("# " comment "[[:space:]]*$") {
            line=$0
            sub(/^[[:space:]]*\[/, "", line)
            number=line
            sub(/\].*/, "", number)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", number)
            sub(/^[^]]*\][[:space:]]*/, "", line)
            if (line !~ ("^" port "/")) print number
        }
    ' <<< "$numbered" | sort -rn
}

configure_ufw_https() {
    local status stale_rule_numbers
    if ! command -v ufw &>/dev/null; then
        return 0
    fi
    status=$(ufw status 2>/dev/null) || return 1
    if ! grep -q '^Status: active' <<< "$status"; then
        return 0
    fi
    if ! ufw allow "${HTTPS_PORT}/tcp" comment "$UFW_COMMENT"; then
        echo "Error: could not add the dashboard HTTPS firewall rule; existing dashboard rules were preserved."
        return 1
    fi
    if ! stale_rule_numbers=$(stale_dashboard_ufw_rule_numbers); then
        echo "Error: could not read the existing firewall rules to remove old dashboard ones."
        return 1
    fi
    if ! delete_dashboard_ufw_rule_numbers "$stale_rule_numbers"; then
        echo "Error: could not remove existing dashboard HTTPS firewall rules."
        return 1
    fi
}

# Existing dashboard firewall rules, one port and address family per line.
# Returns 1 when the rules cannot be read, which is different from there being none.
dashboard_ufw_rules() {
    local numbered
    numbered=$(ufw status numbered 2>/dev/null) || return 1
    awk -v comment="$UFW_COMMENT" '
        $0 ~ ("# " comment "[[:space:]]*$") {
            line=$0
            sub(/^[[:space:]]*\[[^]]*\][[:space:]]*/, "", line)
            split(line, fields, /[[:space:]]+/)
            if (fields[1] != "") print fields[1] (fields[2] == "(v6)" ? " (v6)" : "")
        }
    ' <<< "$numbered" | sort -u
}

# Numbers of dashboard firewall rules outside the recorded list, highest first.
# Legacy snapshots match by port alone.
dashboard_ufw_rule_numbers_outside() {
    local numbered
    numbered=$(ufw status numbered 2>/dev/null) || return 1
    awk -v comment="$UFW_COMMENT" -v keep="$1" -v legacy="$UFW_SNAPSHOT_LEGACY" '
        BEGIN { n = split(keep, kept, "\n"); for (i = 1; i <= n; i++) if (kept[i] != "") allowed[kept[i]] = 1 }
        $0 ~ ("# " comment "[[:space:]]*$") {
            line=$0
            sub(/^[[:space:]]*\[/, "", line)
            number=line
            sub(/\].*/, "", number)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", number)
            sub(/^[^]]*\][[:space:]]*/, "", line)
            split(line, fields, /[[:space:]]+/)
            entry=fields[1] (legacy != "true" && fields[2] == "(v6)" ? " (v6)" : "")
            if (!(entry in allowed)) print number
        }
    ' <<< "$numbered" | sort -rn
}

UFW_SNAPSHOT_TAKEN=false
UFW_SNAPSHOT_RULES=""
UFW_SNAPSHOT_LEGACY=false

# Records the dashboard firewall rules as they are before configure_ufw_https
# changes anything. Nothing is recorded when ufw is absent or inactive, since
# configure_ufw_https changes nothing then. Returns 1 when the rules cannot be
# read, so the firewall is left alone rather than undone to a wrong record.
snapshot_dashboard_ufw_rules() {
    local status
    UFW_SNAPSHOT_TAKEN=false
    UFW_SNAPSHOT_RULES=""
    UFW_SNAPSHOT_LEGACY=false
    if ! command -v ufw &>/dev/null; then
        return 0
    fi
    if ! status=$(ufw status 2>/dev/null); then
        echo "Error: could not read the existing firewall rules, so the firewall was not changed."
        return 1
    fi
    if ! grep -q '^Status: active' <<< "$status"; then
        return 0
    fi
    if ! UFW_SNAPSHOT_RULES=$(dashboard_ufw_rules); then
        UFW_SNAPSHOT_RULES=""
        echo "Error: could not read the existing firewall rules, so the firewall was not changed."
        return 1
    fi
    UFW_SNAPSHOT_TAKEN=true
}

# Restores missing dashboard rules by port, removes unrecorded rule lines, and
# verifies both address families for family-specific snapshots. Legacy snapshots
# restore by port alone. Returns 1 if any step fails, after trying the rest.
undo_dashboard_ufw_change() {
    local status=0 current entry port rule_numbers missing_ports missing extra family
    local defaults_file="${UFW_DEFAULTS_FILE:-/etc/default/ufw}" ipv6_off=false
    if [ "$UFW_SNAPSHOT_TAKEN" != true ]; then
        return 0
    fi
    if ! current=$(dashboard_ufw_rules); then
        echo "Error: could not read the firewall rules, so the firewall was not changed."
        return 1
    fi
    if [ "$UFW_SNAPSHOT_LEGACY" = true ]; then
        current=$(sort -u <<< "${current// (v6)/}")
    fi
    missing_ports=$(
        while IFS= read -r entry; do
            [ -n "$entry" ] || continue
            if ! grep -qxF -- "$entry" <<< "$current"; then
                printf '%s\n' "${entry%% *}"
            fi
        done <<< "$UFW_SNAPSHOT_RULES" | sort -u
    )
    while IFS= read -r port; do
        [ -n "$port" ] || continue
        if ! ufw allow "$port" comment "$UFW_COMMENT"; then
            echo "Error: could not restore the firewall rule for $port."
            status=1
        fi
    done <<< "$missing_ports"
    if ! rule_numbers=$(dashboard_ufw_rule_numbers_outside "$UFW_SNAPSHOT_RULES"); then
        echo "Error: could not read the firewall rules to remove the ones added by the update."
        status=1
    elif ! delete_dashboard_ufw_rule_numbers "$rule_numbers"; then
        echo "Error: could not remove the dashboard firewall rules added by the update."
        status=1
    fi
    if [ "$UFW_SNAPSHOT_LEGACY" = true ]; then
        return "$status"
    fi
    if ! current=$(dashboard_ufw_rules); then
        echo "Error: could not read the firewall rules to verify the restored dashboard rules."
        return 1
    fi
    if ! missing=$(comm -23 <(printf '%s\n' "$UFW_SNAPSHOT_RULES" | sort -u) <(printf '%s\n' "$current")) \
        || ! extra=$(comm -13 <(printf '%s\n' "$UFW_SNAPSHOT_RULES" | sort -u) <(printf '%s\n' "$current")); then
        echo "Error: could not compare the firewall rules to verify the restored dashboard rules."
        return 1
    fi
    if [ -n "$missing" ] && ! grep -qv ' (v6)$' <<< "$missing" \
        && grep -Eq "^IPV6=(no|'no'|\"no\")[[:space:]]*$" "$defaults_file" 2>/dev/null; then
        ipv6_off=true
    fi
    while IFS= read -r entry; do
        [ -n "$entry" ] || continue
        port="${entry%% *}"
        family=IPv4
        if [[ "$entry" == *" (v6)" ]]; then
            family=IPv6
        fi
        if [ "$ipv6_off" = true ]; then
            echo "Note: IPv6 is turned off in $defaults_file, so the IPv6 firewall rule for $port was not restored."
        else
            echo "Error: the firewall rule for $port ($family) is still missing."
            status=1
        fi
    done <<< "$missing"
    while IFS= read -r entry; do
        [ -n "$entry" ] || continue
        port="${entry%% *}"
        family=IPv4
        if [[ "$entry" == *" (v6)" ]]; then
            family=IPv6
        fi
        echo "Error: the firewall rule for $port ($family) is still open."
        status=1
    done <<< "$extra"
    return "$status"
}

select_backend_port() {
    local candidate listening

    # Updates keep the service's existing backend port so its own listener does
    # not make every reinstall choose a different port.
    if [ -z "$FORCED_PORT" ] && [ -f "$UNIT_DEST" ]; then
        FORCED_PORT=$(grep -o -- '--port [0-9]*' "$UNIT_DEST" | awk '{print $2}')
        # Units installed before --port support always used port 3000.
        if [ -z "$FORCED_PORT" ]; then
            FORCED_PORT=3000
        fi
    fi

    if [ -n "$FORCED_PORT" ]; then
        PORT="$FORCED_PORT"
        return 0
    fi

    PORT=""
    listening=$(ss -tln 2>/dev/null || true)
    candidate=$PORT_MIN
    while [ "$candidate" -le "$PORT_MAX" ]; do
        if ! grep -qE ":${candidate}[[:space:]]" <<< "$listening"; then
            PORT="$candidate"
            return 0
        fi
        candidate=$((candidate + 1))
    done

    echo "Error: no free port found in range ${PORT_MIN}-${PORT_MAX}."
    echo "Free one up, or re-run with --port N to pick one manually."
    return 1
}

start_dashboard_backend() {
    if ! systemctl start "$SERVICE_NAME"; then
        FAILURE_CAUSE="dashboard service did not start on its loopback backend"
        echo "Error: dashboard service did not start on its loopback backend; HTTPS proxy was not published."
        return 1
    fi
    if ! wait_for_dashboard_ready "$PORT"; then
        echo "Error: dashboard service did not become ready on its loopback backend; HTTPS proxy was not published."
        return 1
    fi
}

export_caddy_root_certificate() (
    local staging_dir staged_cert checksum root_metadata data_device parent_device

    if ! command -v openssl &>/dev/null || ! command -v sha256sum &>/dev/null; then
        echo "Error: OpenSSL and sha256sum are required to validate and export Caddy's public root certificate."
        return 1
    fi
    if [ -L "$CADDY_ROOT_CERT" ] || [ ! -f "$CADDY_ROOT_CERT" ]; then
        echo "Error: Caddy's generated root certificate is missing or unsafe: $CADDY_ROOT_CERT"
        return 1
    fi
    root_metadata=$(stat -c '%U:%G:%a' "$CADDY_ROOT_CERT") || return 1
    if [ "$root_metadata" != "caddy:caddy:600" ]; then
        echo "Error: Caddy's generated root certificate has unsafe ownership or permissions."
        return 1
    fi
    if ! is_safe_runtime_file "$DASHBOARD_ROOT_CERT"; then
        echo "Error: dashboard root certificate destination is unsafe: $DASHBOARD_ROOT_CERT"
        return 1
    fi
    data_device=$(stat -c '%d' "$DATA_DIR") || return 1
    parent_device=$(stat -c '%d' "${DATA_DIR%/*}") || return 1
    if [ "$data_device" != "$parent_device" ]; then
        echo "Error: certificate staging and data directory must be on the same filesystem."
        return 1
    fi
    # Keep the staging file inaccessible to snd until the final rename.
    umask 077
    staging_dir=$(mktemp -d "${DATA_DIR%/*}/.snd-cert.XXXXXX") || return 1
    staged_cert="$staging_dir/root.crt"
    trap 'rm -f -- "$staged_cert"; rmdir -- "$staging_dir" || exit 1' EXIT
    if ! openssl x509 -in "$CADDY_ROOT_CERT" -out "$staged_cert" \
        || ! openssl x509 -in "$staged_cert" -noout -ext basicConstraints | grep -q 'CA:TRUE' \
        || ! openssl verify -CAfile "$staged_cert" "$staged_cert"; then
        echo "Error: Caddy's root certificate could not be validated as a CA certificate."
        return 1
    fi
    checksum=$(sha256sum "$staged_cert") || {
        echo "Error: exported Caddy root certificate checksum could not be generated."
        return 1
    }
    checksum="${checksum%% *}"
    if ! chown snd:snd "$staged_cert" || ! chmod 600 "$staged_cert" \
        || ! mv -fT -- "$staged_cert" "$DASHBOARD_ROOT_CERT"; then
        echo "Error: Caddy root certificate could not be published safely."
        return 1
    fi
    echo "Exported Caddy root certificate file SHA-256 checksum: $checksum"
)

record_install_state() {
    local temp_state=""

    (
        umask 077
        mkdir -p "$INSTALL_STATE_DIR" || exit 1
        chown root:root "$INSTALL_STATE_DIR" || exit 1
        chmod 700 "$INSTALL_STATE_DIR" || exit 1
        temp_state=$(mktemp "${INSTALL_STATE_DIR}/.install-state.XXXXXX") || exit 1
        trap 'if [ -n "$temp_state" ]; then rm -f -- "$temp_state"; fi' EXIT
        printf 'RECORD_VERSION=2\nSND_UID=%s\nSND_GID=%s\nDASHBOARD_INSTALLED_CADDY=%s\n' \
            "$CURRENT_SND_UID" "$CURRENT_SND_GROUP_GID" "$DASHBOARD_INSTALLED_CADDY" > "$temp_state" || exit 1
        chown root:root "$temp_state" || exit 1
        chmod 600 "$temp_state" || exit 1
        mv -f "$temp_state" "$INSTALL_STATE" || exit 1
        temp_state=""
    )
}

# This reader validates the whole record but install.sh consumes only the
# recorded IDs. RECORDED_DASHBOARD_INSTALLED_CADDY is set for parity with
# uninstall.sh's reader, which does act on it.
# shellcheck disable=SC2034
read_install_state() {
    local state_metadata
    local -a state_lines

    INSTALL_STATE_ERROR=""
    RECORDED_SND_UID=""
    RECORDED_SND_GID=""
    RECORDED_DASHBOARD_INSTALLED_CADDY=""

    if [ -L "$INSTALL_STATE" ] || [ ! -f "$INSTALL_STATE" ]; then
        INSTALL_STATE_ERROR="unsafe (it must be a regular file)"
        return 1
    fi

    state_metadata=$(stat -c '%u:%g:%a' "$INSTALL_STATE") || {
        INSTALL_STATE_ERROR="unreadable"
        return 1
    }
    if [ "$state_metadata" != "0:0:600" ]; then
        INSTALL_STATE_ERROR="unsafe (it must be owned by root:root with mode 0600)"
        return 1
    fi

    mapfile -t state_lines < "$INSTALL_STATE" || {
        INSTALL_STATE_ERROR="unreadable"
        return 1
    }
    if [ "${state_lines[0]}" = "RECORD_VERSION=2" ]; then
        if [ "${#state_lines[@]}" -ne 4 ] \
            || [[ ! "${state_lines[1]}" =~ ^SND_UID=[0-9]+$ ]] \
            || [[ ! "${state_lines[2]}" =~ ^SND_GID=[0-9]+$ ]] \
            || { [ "${state_lines[3]}" != "DASHBOARD_INSTALLED_CADDY=true" ] \
                && [ "${state_lines[3]}" != "DASHBOARD_INSTALLED_CADDY=false" ]; }; then
            INSTALL_STATE_ERROR="malformed"
            return 1
        fi
        RECORDED_SND_UID="${state_lines[1]#SND_UID=}"
        RECORDED_SND_GID="${state_lines[2]#SND_GID=}"
        RECORDED_DASHBOARD_INSTALLED_CADDY="${state_lines[3]#DASHBOARD_INSTALLED_CADDY=}"
        return 0
    fi

    if [ "${#state_lines[@]}" -ne 2 ] \
        || [[ ! "${state_lines[0]}" =~ ^SND_UID=[0-9]+$ ]] \
        || [[ ! "${state_lines[1]}" =~ ^SND_GID=[0-9]+$ ]]; then
        INSTALL_STATE_ERROR="malformed"
        return 1
    fi

    RECORDED_SND_UID="${state_lines[0]#SND_UID=}"
    RECORDED_SND_GID="${state_lines[1]#SND_GID=}"
    RECORDED_DASHBOARD_INSTALLED_CADDY="unknown"
}

read_current_snd_ids() {
    local group_entry

    CURRENT_SND_UID=""
    CURRENT_SND_PRIMARY_GID=""
    CURRENT_SND_GROUP_GID=""
    if ! id snd &>/dev/null; then
        return 1
    fi
    if ! group_entry=$(getent group snd); then
        return 1
    fi

    CURRENT_SND_UID=$(id -u snd)
    CURRENT_SND_PRIMARY_GID=$(id -g snd)
    CURRENT_SND_GROUP_GID=$(printf '%s\n' "$group_entry" | awk -F: 'NF >= 3 { print $3; exit }')
    if [[ ! "$CURRENT_SND_UID" =~ ^[0-9]+$ ]] \
        || [[ ! "$CURRENT_SND_PRIMARY_GID" =~ ^[0-9]+$ ]] \
        || [[ ! "$CURRENT_SND_GROUP_GID" =~ ^[0-9]+$ ]]; then
        return 1
    fi
}

classify_account_state() {
    local is_fresh_install=false
    local user_exists=false
    local group_exists=false

    [ ! -e "$APP_DIR" ] && [ ! -e "$UNIT_DEST" ] \
        && [ ! -e "$INSTALL_STATE" ] && [ ! -L "$INSTALL_STATE" ] \
        && is_fresh_install=true
    id snd &>/dev/null && user_exists=true
    getent group snd &>/dev/null && group_exists=true

    if [ "$is_fresh_install" = true ]; then
        if [ "$user_exists" = true ] || [ "$group_exists" = true ]; then
            echo "Error: fresh install refused because an unmanaged snd user or group already exists."
            return 1
        fi
        ACCOUNT_STATE="fresh"
        return 0
    fi

    if [ -e "$INSTALL_STATE" ] || [ -L "$INSTALL_STATE" ]; then
        if ! read_install_state; then
            echo "Error: existing installation record is ${INSTALL_STATE_ERROR}. Refusing update."
            return 1
        fi
        if ! read_current_snd_ids; then
            echo "Error: managed installation is missing a valid snd user or group. Refusing update."
            return 1
        fi
        if [ "$CURRENT_SND_UID" != "$RECORDED_SND_UID" ] \
            || [ "$CURRENT_SND_PRIMARY_GID" != "$RECORDED_SND_GID" ] \
            || [ "$CURRENT_SND_GROUP_GID" != "$RECORDED_SND_GID" ]; then
            echo "Error: snd identity IDs do not match the installation record. Refusing update."
            return 1
        fi
        ACCOUNT_STATE="managed-update"
        echo "Verified managed snd account ownership for update."
        return 0
    fi

    if [ "$user_exists" != true ] || [ "$group_exists" != true ]; then
        echo "Error: legacy installation has only one or neither snd identity. Refusing update."
        return 1
    fi
    if ! read_current_snd_ids; then
        echo "Error: legacy installation has invalid snd identity IDs. Refusing update."
        return 1
    fi
    ACCOUNT_STATE="legacy-update"
    echo "Existing installation ownership is unverified; preserving snd identities without creating a record."
}

create_managed_snd_account() {
    local created_group=false
    local created_user=false
    local cleanup_failed=false

    if ! groupadd --system snd; then
        echo "Error: could not create the snd system group."
        return 1
    fi
    created_group=true
    if ! useradd --system --no-create-home --shell /usr/sbin/nologin --gid snd snd; then
        echo "Error: could not create the snd system user."
    else
        created_user=true
        if read_current_snd_ids && record_install_state; then
            echo "Created service account: snd"
            return 0
        fi
        echo "Error: could not verify or record the new snd identities."
    fi

    if [ "$created_user" = true ] && ! userdel snd; then
        echo "Error: cleanup could not remove the newly created snd user."
        cleanup_failed=true
    fi
    if [ "$created_group" = true ] && ! groupdel snd; then
        echo "Error: cleanup could not remove the newly created snd group."
        cleanup_failed=true
    fi
    if [ "$cleanup_failed" = true ]; then
        echo "Error: snd account creation failed and cleanup was incomplete."
    else
        echo "snd account creation failed; newly created identities were removed."
    fi
    return 1
}

is_safe_runtime_directory() {
    [ ! -L "$1" ] && { [ ! -e "$1" ] || [ -d "$1" ]; }
}

is_safe_runtime_file() {
    [ ! -L "$1" ] && { [ ! -e "$1" ] || [ -f "$1" ]; }
}

repair_runtime_storage_metadata() {
    python3 - "$DATA_DIR" "$LOG_DIR" <<'PY'
import os
import grp
import pwd
import stat
import sys

data_dir, log_dir = sys.argv[1:]
uid = pwd.getpwnam("snd").pw_uid
gid = grp.getgrnam("snd").gr_gid

def repair_directory(path):
    before = os.lstat(path)
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise RuntimeError(f"unsafe runtime directory: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise RuntimeError(f"unsafe runtime directory: {path}")
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)

def repair_file(path):
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise RuntimeError(f"unsafe runtime file: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise RuntimeError(f"unsafe runtime file: {path}")
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)

for directory in (data_dir, log_dir):
    repair_directory(directory)
for filename in ("devices.json", "known_hosts", "auth.json", "sessions.json", "snmp-credentials.json"):
    repair_file(os.path.join(data_dir, filename))
PY
}

repair_runtime_storage() {
    local legacy_file
    local destination

    for destination in "$DATA_DIR" "$LOG_DIR"; do
        if ! is_safe_runtime_directory "$destination"; then
            echo "Error: private runtime directory $destination is unsafe. Refusing install."
            return 1
        fi
    done

    for legacy_file in devices.json known_hosts; do
        destination="$DATA_DIR/$legacy_file"
        if ! is_safe_runtime_file "$destination"; then
            echo "Error: private runtime file $destination is unsafe. Refusing install."
            return 1
        fi
        if [ "$ACCOUNT_STATE" != "fresh" ] && ! is_safe_runtime_file "$APP_DIR/$legacy_file"; then
            echo "Error: legacy runtime file $APP_DIR/$legacy_file is unsafe. Refusing install."
            return 1
        fi
    done

    if ! is_safe_runtime_file "$AUTH_FILE"; then
        echo "Error: private runtime file $AUTH_FILE is unsafe. Refusing install."
        return 1
    fi
    if ! is_safe_runtime_file "$SESSIONS_FILE"; then
        echo "Error: private runtime file $SESSIONS_FILE is unsafe. Refusing install."
        return 1
    fi
    if ! is_safe_runtime_file "$SNMP_CREDENTIALS_FILE"; then
        echo "Error: private runtime file $SNMP_CREDENTIALS_FILE is unsafe. Refusing install."
        return 1
    fi

    mkdir -p "$DATA_DIR" "$LOG_DIR"

    if [ "$ACCOUNT_STATE" != "fresh" ]; then
        for legacy_file in devices.json known_hosts; do
            destination="$DATA_DIR/$legacy_file"
            if [ -f "$APP_DIR/$legacy_file" ] && [ ! -e "$destination" ]; then
                mv -nT -- "$APP_DIR/$legacy_file" "$destination"
            fi
        done
    fi

    repair_runtime_storage_metadata
}

copy_application_files() {
    local staged_package old_package

    if [ -z "${APP_DIR:-}" ] || [ "$APP_DIR" = "/" ]; then
        echo "Error: APP_DIR is empty or unsafe. Refusing to replace application files."
        return 1
    fi
    umask 022

    staged_package="$APP_DIR/.simple_network_dashboard.new"
    old_package="$APP_DIR/simple_network_dashboard"

    if [ -e "$staged_package" ] || [ -L "$staged_package" ]; then
        if [ ! -d "$staged_package" ] || [ -L "$staged_package" ]; then
            echo "Error: staged application path $staged_package is not a directory."
            return 1
        fi
        if ! rm -rf -- "$staged_package"; then
            echo "Error: could not remove leftover staged application path $staged_package."
            return 1
        fi
    fi

    if ! rm -f -- "$APP_DIR/snd-reset-password" "$APP_DIR/requirements.txt" "$APP_DIR/uninstall.sh"; then
        return 1
    fi
    if ! install -o root -g root -m 0755 snd-reset-password "$APP_DIR/snd-reset-password"; then
        return 1
    fi
    if ! install -o root -g root -m 0644 requirements.txt "$APP_DIR/requirements.txt"; then
        return 1
    fi
    if ! install -o root -g root -m 0755 uninstall.sh "$APP_DIR/uninstall.sh"; then
        return 1
    fi
    if ! cp -R --no-preserve=ownership simple_network_dashboard "$staged_package"; then
        rm -rf -- "$staged_package"
        return 1
    fi
    if [ -e README.txt ]; then
        if ! cp --no-preserve=ownership README.txt "$staged_package/README.txt"; then
            rm -rf -- "$staged_package"
            return 1
        fi
    else
        echo 'README.txt is not in this package; Help > View README will report it missing.'
    fi
    if ! chown -hR root:root "$staged_package" || ! chmod -R go-w "$staged_package"; then
        rm -rf -- "$staged_package"
        return 1
    fi
    if ! find -P "$staged_package" -type d -exec chmod 00755 {} +; then
        rm -rf -- "$staged_package"
        return 1
    fi

    # On an update the previous package is already saved in the rollback
    # folder, so only an empty or unusable leftover can be in the way here.
    if [ -e "$old_package" ] || [ -L "$old_package" ]; then
        if [ ! -d "$old_package" ] || [ -L "$old_package" ]; then
            echo "Error: installed application path $old_package is not a directory."
            rm -rf -- "$staged_package"
            return 1
        fi
        if ! rm -rf -- "$old_package"; then
            echo "Error: could not remove the old application path $old_package."
            rm -rf -- "$staged_package"
            return 1
        fi
    fi

    if ! mv -T -- "$staged_package" "$old_package"; then
        rm -rf -- "$staged_package"
        return 1
    fi
}

report_old_application_entries() (
    local app="$1" path relative reported=false
    set -o pipefail

    find -P "$app" -mindepth 1 -path "$app/venv" -type d -prune -o -print0 |
    while IFS= read -r -d '' path; do
        relative=${path#"$app/"}
        if [ ! -L "$path" ]; then
            case "$relative" in
                simple_network_dashboard|venv|requirements.txt|snd-reset-password|uninstall.sh|static|__pycache__) continue ;;
                auth.py|config.py|debug_log.py|delivery_queue.py|host_keys.py|main.py|metrics_poller.py|persistence.py|runtime_state.py|session_manager.py|ssh_manager.py|ssh_session.py|terminal_control.py|terminal_history.py|terminal_run.py|update_check.py|ws_manager.py) continue ;;
                */*)
                    case "$relative" in
                        simple_network_dashboard/*)
                            case "$relative" in */__pycache__/*|*.pyc) continue ;; esac
                            [ ! -d "$path" ] || continue
                            [ -e "$relative" ] && continue
                            if [ "$relative" = simple_network_dashboard/README.txt ] && [ -f README.txt ]; then
                                continue
                            fi
                            ;;
                        *) continue ;;
                    esac
                    ;;
            esac
        fi
        if [ "$reported" = false ]; then
            echo "These files in the old installation are not part of this release and will be deleted with the saved copy:"
            reported=true
        fi
        if [ -L "$path" ]; then
            printf '  %q (symbolic link)\n' "$relative"
        else
            printf '  %q (not in this release)\n' "$relative"
        fi
    done
)

is_owned_reset_command() {
    local metadata

    [ -f "$RESET_COMMAND" ] && [ ! -L "$RESET_COMMAND" ] || return 1
    metadata=$(stat -c '%u:%g:%a' "$RESET_COMMAND") || return 1
    [ "$metadata" = "0:0:755" ] || return 1
    [ "$(sed -n '2p' "$RESET_COMMAND")" = "$RESET_COMMAND_MARKER" ]
}

verify_reset_command_destination() {
    local witness="$APP_DIR/snd-reset-password" metadata

    if [ ! -e "$RESET_COMMAND" ] && [ ! -L "$RESET_COMMAND" ]; then
        return 0
    fi
    if is_owned_reset_command; then
        if [ -f "$witness" ] && [ ! -L "$witness" ] \
            && metadata=$(stat -c '%u:%g:%a' "$witness") \
            && [[ "$metadata" =~ ^0:0:([0-7]+)$ ]] \
            && (( (8#${BASH_REMATCH[1]} & 022) == 0 )); then
            if cmp -s -- "$RESET_COMMAND" "$witness"; then
                return 0
            fi
        else
            echo "Note: $witness was not used to verify $RESET_COMMAND, because the service account could change it."
            return 0
        fi
    fi
    echo "Error: existing $RESET_COMMAND is not the dashboard-owned root command."
    echo "Refusing to replace it without a matching deployed dashboard wrapper."
    return 1
}

install_reset_command() {
    if { [ -e "$RESET_COMMAND" ] || [ -L "$RESET_COMMAND" ]; } \
        && ! is_owned_reset_command; then
        return 1
    fi
    install -o root -g root -m 0755 "$APP_DIR/snd-reset-password" "$RESET_COMMAND"
}

rollback_dir_path() {
    printf '%s\n' "${APP_DIR}.rollback"
}

# A saved copy is built here before it is renamed into place, and renamed back
# here before it is deleted. Nothing is ever restored from this path, so a
# build or delete that is cut off partway is harmless.
discarded_rollback_dir_path() {
    printf '%s\n' "${APP_DIR}.rollback.discard"
}

# Delete only an application or discarded rollback directory, never a symlink.
# The rollback folder itself is refused: discard_rollback_folder renames it
# first.
remove_checked_directory() {
    local path="$1" discard_dir

    if [ -z "${APP_DIR:-}" ] || [ "$APP_DIR" = "/" ]; then
        echo "Error: APP_DIR is empty or unsafe. Refusing to delete $path."
        return 1
    fi
    discard_dir=$(discarded_rollback_dir_path)
    case "$path" in
        "$APP_DIR"|"$discard_dir") ;;
        *)
            echo "Error: refusing to delete unexpected path $path."
            return 1
            ;;
    esac
    if [ -L "$path" ]; then
        echo "Error: $path is a symbolic link, not a directory. It was not removed."
        return 1
    fi
    if [ ! -e "$path" ]; then
        return 0
    fi
    if [ ! -d "$path" ]; then
        echo "Error: $path is not a directory. It was not removed."
        return 1
    fi
    rm -rf -- "$path"
}

# Print the commands that put a saved copy back by hand.
print_rollback_restore_help() {
    local rollback_dir="$1"

    echo "To restore the previous version by hand:"
    echo "  sudo systemctl stop $SERVICE_NAME"
    echo "  sudo rm -r -- \"$APP_DIR/venv\" \"$APP_DIR/simple_network_dashboard\""
    echo "  sudo mv -T -- \"$rollback_dir/venv\" \"$APP_DIR/venv\""
    echo "  sudo mv -T -- \"$rollback_dir/simple_network_dashboard\" \"$APP_DIR/simple_network_dashboard\""
    echo "  (skip the last mv if the folder has no simple_network_dashboard; the file manifest lists what existed)"
    echo "  Then copy each saved file in $rollback_dir/files back with sudo cp -p, using these destinations"
    echo "  (remove the destination instead when the manifest marks it absent):"
    echo "    requirements -> $APP_DIR/requirements.txt"
    echo "    app-reset -> $APP_DIR/snd-reset-password"
    echo "    uninstall -> $APP_DIR/uninstall.sh"
    echo "    reset-command -> $RESET_COMMAND"
    echo "    unit -> $UNIT_DEST"
    echo "  sudo systemctl daemon-reload"
    echo "  sudo systemctl reset-failed $SERVICE_NAME"
    echo "  sudo systemctl start $SERVICE_NAME"
    echo "Once the restored dashboard is confirmed working, remove the saved copy:"
    echo "  sudo rm -r -- \"$rollback_dir\""
}

# True when an older installer's folder holds everything it moved out of the
# application folder. It moved the Python environment last, and its restore put
# the package back first, so both have to be checked.
legacy_rollback_folder_is_complete() {
    local rollback_dir="$1" name

    for name in venv simple_network_dashboard; do
        if [ -L "$rollback_dir/$name" ]; then
            return 1
        fi
    done
    [ -d "$rollback_dir/venv" ] || return 1
    [ -d "$rollback_dir/simple_network_dashboard" ] \
        || grep -qx 'package absent' "$rollback_dir/manifest" 2>/dev/null
}

# Runs before anything is changed. The folder may hold the only copy of the
# previous version, so it is never overwritten or deleted. The restore commands
# delete installed files, so they are printed only when the folder holds what
# replaces them.
refuse_legacy_rollback_folder() {
    local rollback_dir

    rollback_dir=$(rollback_dir_path)
    if [ ! -e "$rollback_dir" ] && [ ! -L "$rollback_dir" ]; then
        return 0
    fi
    echo "Error: a previous update did not finish. The folder it used to save the old version is still at:"
    echo "  $rollback_dir"
    echo "Nothing was changed, and the installer will not overwrite or delete that folder."
    if [ -d "$rollback_dir" ] && [ ! -L "$rollback_dir" ]; then
        echo "It contains:"
        find "$rollback_dir" -mindepth 1 -maxdepth 1 -printf '  %M %u:%g %s %f\n' || true
    else
        echo "It is not a normal folder. Inspect it with: ls -la -- \"$rollback_dir\""
    fi
    if legacy_rollback_folder_is_complete "$rollback_dir"; then
        print_rollback_restore_help "$rollback_dir"
    else
        echo "It does not hold a complete copy of the old version that this installer recognizes."
        echo "Do not delete it or $APP_DIR until you know which one holds the working version."
        echo "Next step: compare them with: sudo ls -la -- \"$rollback_dir\" \"$APP_DIR\""
    fi
    return 1
}

# A cut-off install or uninstall can leave a discarded saved copy. It has to be
# gone before an update starts, because the update needs the path at its end.
remove_discarded_rollback_folder() {
    local discard_dir

    discard_dir=$(discarded_rollback_dir_path)
    if [ ! -e "$discard_dir" ] && [ ! -L "$discard_dir" ]; then
        return 0
    fi
    if ! remove_checked_directory "$discard_dir"; then
        echo "Error: could not clear $discard_dir, which the installer needs. The installed dashboard was not changed."
        echo "Next step: inspect it with sudo ls -la -- \"$discard_dir\", move or remove it, and run the installer again."
        return 1
    fi
    echo "Removed a discarded saved copy left by an earlier install or uninstall: $discard_dir"
}

# Rename the saved copy out of the recovery path in one step, then delete it.
# Fails only while the saved copy is still at the recovery path. Once renamed,
# a leftover is never restored from, so a failed flush or delete is a warning
# and the next run clears it.
discard_rollback_folder() {
    local rollback_dir discard_dir

    if [ -z "${APP_DIR:-}" ] || [ "$APP_DIR" = "/" ]; then
        echo "Error: APP_DIR is empty or unsafe. Refusing to discard a rollback folder."
        return 1
    fi
    rollback_dir=$(rollback_dir_path)
    discard_dir=$(discarded_rollback_dir_path)
    if [ ! -e "$rollback_dir" ] && [ ! -L "$rollback_dir" ]; then
        return 0
    fi
    if [ -L "$rollback_dir" ] || [ ! -d "$rollback_dir" ]; then
        echo "Error: $rollback_dir is not a real directory. It was not removed."
        return 1
    fi
    remove_checked_directory "$discard_dir" || return 1
    mv -T -- "$rollback_dir" "$discard_dir" || return 1
    if ! flush_filesystem "$discard_dir"; then
        echo "Warning: could not flush the disk, so the old saved copy was kept at $discard_dir. The next installer run removes it."
        return 0
    fi
    if ! remove_checked_directory "$discard_dir"; then
        echo "Warning: could not fully remove the old saved copy at $discard_dir. It is no longer used, and the next installer run tries again."
    fi
    return 0
}

resume_leftover_rollback_folder() {
    local rollback_dir marker old_layout=false
    rollback_dir=$(rollback_dir_path)
    if [ ! -e "$rollback_dir" ] && [ ! -L "$rollback_dir" ]; then
        return 0
    fi
    if [ -L "$rollback_dir" ] || [ ! -d "$rollback_dir" ]; then
        echo "Error: $rollback_dir is not a real directory."
        echo "Next step: inspect it with ls -la -- \"$rollback_dir\" and remove it."
        return 1
    fi
    if [ -L "$rollback_dir/manifest" ] || [ ! -f "$rollback_dir/manifest" ]; then
        refuse_legacy_rollback_folder
        return 1
    fi
    if grep -qx 'layout 2' "$rollback_dir/manifest" 2>/dev/null; then
        old_layout=true
    elif ! grep -qx 'layout 3' "$rollback_dir/manifest" 2>/dev/null; then
        refuse_legacy_rollback_folder
        return 1
    fi
    for marker in ready restoring landed; do
        if [ -L "$rollback_dir/$marker" ] || { [ -e "$rollback_dir/$marker" ] && [ ! -f "$rollback_dir/$marker" ]; }; then
            echo "Error: cannot determine the recovery state at $rollback_dir."
            echo "Next step: inspect it with ls -la -- \"$rollback_dir\"."
            return 1
        fi
    done
    if [ -f "$rollback_dir/landed" ]; then
        if ! discard_rollback_folder; then
            echo "Error: could not remove the saved copy a finished update left at $rollback_dir."
            echo "Next step: fix the problem above and run the installer again."
            return 1
        fi
        echo "Cleared the saved copy left by a finished update."
        return 0
    fi
    if [ -L "$rollback_dir/app" ] || { [ -e "$rollback_dir/app" ] && [ ! -d "$rollback_dir/app" ]; }; then
        echo "Error: the saved application at $rollback_dir/app is unsafe."
        echo "Next step: inspect it with ls -la -- \"$rollback_dir\"."
        return 1
    fi
    if [ "$old_layout" = true ] && { [ -d "$rollback_dir/app" ] || [ -f "$rollback_dir/restoring" ] \
        || [ ! -d "$APP_DIR" ] || [ -L "$APP_DIR" ]; }; then
        echo "Error: found a saved copy from v1.10.0 at $rollback_dir. Nothing was changed."
        echo "If the dashboard works, the last update finished and this is a leftover."
        echo "Move it aside and run this installer again:"
        echo "  sudo mv -T -- \"$rollback_dir\" \"$rollback_dir.old\""
        echo "Delete the .old folder once the dashboard works."
        echo "If the dashboard does not work, the v1.10.0 update was cut off."
        echo "Run the v1.10.0 installer to put the previous version back, then run this installer."
        return 1
    fi
    if [ -d "$rollback_dir/app" ] || [ -f "$rollback_dir/restoring" ]; then
        if [ ! -d "$rollback_dir/app" ] && { [ ! -d "$APP_DIR" ] || [ -L "$APP_DIR" ]; }; then
            echo "Error: cannot determine the recovery state at $rollback_dir."
            echo "Next step: inspect it with ls -la -- \"$rollback_dir\"."
            return 1
        fi
        DASHBOARD_WAS_ACTIVE=false
        if systemctl is-enabled --quiet "$SERVICE_NAME"; then
            DASHBOARD_WAS_ACTIVE=true
        fi
        if restore_previous_installation; then
            echo "The previous version was put back after an unfinished update. Run the installer again to update."
            exit 0
        fi
        exit 1
    fi
    if [ -d "$APP_DIR" ] && [ ! -L "$APP_DIR" ]; then
        if ! discard_rollback_folder; then
            echo "Error: could not remove the unused saved copy at $rollback_dir."
            echo "Next step: fix the problem above and run the installer again."
            return 1
        fi
        return 0
    fi
    echo "Error: cannot determine the recovery state at $rollback_dir."
    echo "Next step: inspect it with ls -la -- \"$rollback_dir\"."
    return 1
}

report_preflight_failure() {
    echo "Error: $1."
    if [ "$DASHBOARD_WAS_ACTIVE" = true ]; then
        echo "Nothing was changed. The dashboard is still running."
    else
        echo "Nothing was changed. The dashboard was not running."
    fi
}

check_disk_space_for_update() {
    local venv_kb="$1" free_kb needed_kb filesystem="$APP_DIR"
    if [[ ! "$venv_kb" =~ ^[0-9]+$ ]]; then
        report_preflight_failure "could not measure the Python environment"
        return 1
    fi
    if [ ! -d "$filesystem" ]; then
        filesystem=${APP_DIR%/*}
    fi
    if ! free_kb=$(df -Pk -- "$filesystem" | awk 'NR == 2 { print $4 }') \
        || [[ ! "$free_kb" =~ ^[0-9]+$ ]]; then
        report_preflight_failure "could not read the free disk space for $APP_DIR"
        return 1
    fi
    needed_kb=$((2 * venv_kb + DISK_MARGIN_KB))
    if [ "$free_kb" -lt "$needed_kb" ]; then
        report_preflight_failure "not enough free disk space to update safely. $((free_kb / 1024)) MB free, $((needed_kb / 1024)) MB needed"
        return 1
    fi
}

preflight_python_environment() (
    local staging_dir venv_kb
    set -o pipefail
    staging_dir=$(mktemp -d /var/lib/.snd-update.XXXXXX) || {
        report_preflight_failure "could not create the temporary Python environment folder"
        return 1
    }
    trap 'if ! rm -rf -- "$staging_dir"; then echo "Error: could not remove the temporary Python environment."; exit 1; fi' EXIT
    trap 'report_preflight_failure "the Python package preflight was interrupted"; exit 1' HUP INT TERM
    if ! chown root:root "$staging_dir" || ! chmod 00700 "$staging_dir"; then
        report_preflight_failure "could not secure the temporary Python environment folder"
        return 1
    fi
    if ! python3 -m venv "$staging_dir/venv"; then
        report_preflight_failure "the temporary Python environment could not be created"
        return 1
    fi
    if ! PIP_ROOT_USER_ACTION=ignore "$staging_dir/venv/bin/pip" install --require-hashes -r requirements.txt --quiet --no-cache-dir; then
        report_preflight_failure "the dashboard's Python packages could not be installed in the temporary environment"
        return 1
    fi
    if ! venv_kb=$(du -sk -- "$staging_dir/venv" | awk 'NR == 1 { print $1 }'); then
        report_preflight_failure "could not measure the temporary Python environment"
        return 1
    fi
    if ! rm -rf -- "$staging_dir"; then
        report_preflight_failure "could not remove the temporary Python environment"
        return 1
    fi
    trap - EXIT
    check_disk_space_for_update "$venv_kb"
)

detect_existing_installation() {
    UPDATE_ELIGIBLE=false
    if [ -L "$APP_DIR" ] || { [ -e "$APP_DIR" ] && [ ! -d "$APP_DIR" ]; }; then
        echo "Error: $APP_DIR is not a real directory."
        return 1
    fi
    local entry
    if [ -d "$APP_DIR" ]; then
        entry=$(find -P "$APP_DIR" -mindepth 1 -maxdepth 1 -print -quit) || return 1
        if [ -n "$entry" ]; then
            UPDATE_ELIGIBLE=true
        fi
    fi
}

rollback_small_file_path() {
    case "$1" in
        reset-command) printf '%s\n' "$RESET_COMMAND" ;;
        unit) printf '%s\n' "$UNIT_DEST" ;;
        *) return 1 ;;
    esac
}

# The backend port the currently installed unit uses, empty when no unit exists.
read_unit_backend_port() {
    local port

    if [ ! -f "$UNIT_DEST" ]; then
        return 0
    fi
    port=$(grep -o -- '--port [0-9]*' "$UNIT_DEST" | awk '{print $2}' | head -n 1)
    # Units installed before --port support always used port 3000.
    printf '%s\n' "${port:-3000}"
}

# Before the directory move the saved copies can simply be discarded, whether
# or not the folder was already renamed into place.
abandon_rollback_point_build() {
    local build_dir

    build_dir=$(discarded_rollback_dir_path)
    if ! discard_rollback_folder || ! remove_checked_directory "$build_dir"; then
        echo "Error: could not remove the unfinished rollback folder."
        echo "Next step: fix the problem above and run the installer again."
    fi
    return 1
}

# Flush every filesystem holding the given paths. Plain sync cannot report a
# write error. A path that no longer exists stands for its nearest existing
# parent folder, so a removal can be flushed too.
flush_filesystem() {
    local path
    local -a targets=()

    for path in "$@"; do
        while [ ! -e "$path" ] && [[ "$path" == /?* ]]; do
            path="${path%/*}"
            path="${path:-/}"
        done
        targets+=("$path")
    done
    sync -f -- "${targets[@]}"
}

# Flush everything an install or a restore writes. The saved copy of the previous
# version may be given up only after this succeeds.
flush_installation() {
    flush_filesystem "$APP_DIR" "$UNIT_DEST" "$RESET_COMMAND" "$INSTALL_STATE" "$DATA_DIR" \
        "$CADDY_APP_CONFIG" "${CADDY_CONFIG_PATH:-$CADDY_APP_CONFIG}"
}

# Build the saved copy at the discard path, which every run clears and nothing is
# restored from, and rename it to the recovery path only once it is complete.
create_rollback_point() {
    local rollback_dir build_dir key source_path port app_device rollback_device

    ROLLBACK_ACTIVE=false
    if [ -z "${APP_DIR:-}" ] || [ "$APP_DIR" = "/" ]; then
        echo "Error: APP_DIR is empty or unsafe. Refusing to build a rollback point."
        return 1
    fi
    rollback_dir=$(rollback_dir_path)
    if [ -e "$rollback_dir" ] || [ -L "$rollback_dir" ]; then
        echo "Error: $rollback_dir already exists. Nothing was changed."
        return 1
    fi
    build_dir=$(discarded_rollback_dir_path)
    if ! remove_checked_directory "$build_dir"; then
        echo "Error: could not clear $build_dir. Nothing was changed."
        return 1
    fi
    if ! mkdir -m 0700 -- "$build_dir"; then
        echo "Error: could not create the rollback folder $build_dir. Nothing was changed."
        return 1
    fi
    if ! chown root:root -- "$build_dir" || ! chmod 00700 -- "$build_dir" \
        || ! mkdir -m 0700 -- "$build_dir/files"; then
        echo "Error: could not secure the rollback folder $build_dir."
        abandon_rollback_point_build
        return 1
    fi

    if ! app_device=$(stat -c %d "$APP_DIR") \
        || ! rollback_device=$(stat -c %d "$build_dir") \
        || [ "$app_device" != "$rollback_device" ]; then
        echo "Error: could not confirm the installed application and rollback folder are on the same filesystem. Nothing was changed."
        abandon_rollback_point_build
        return 1
    fi

    : > "$build_dir/manifest" || { abandon_rollback_point_build; return 1; }
    for key in reset-command unit; do
        source_path=$(rollback_small_file_path "$key") || { abandon_rollback_point_build; return 1; }
        if [ -L "$source_path" ] || { [ -e "$source_path" ] && [ ! -f "$source_path" ]; }; then
            echo "Error: $source_path is not a regular file. Nothing was changed."
            abandon_rollback_point_build
            return 1
        fi
        if [ -e "$source_path" ]; then
            if ! cp -p -- "$source_path" "$build_dir/files/$key" \
                || ! cmp -s -- "$source_path" "$build_dir/files/$key" \
                || ! printf '%s present\n' "$key" >> "$build_dir/manifest"; then
                echo "Error: could not save a verified copy of $source_path. Nothing was changed."
                abandon_rollback_point_build
                return 1
            fi
        elif ! printf '%s absent\n' "$key" >> "$build_dir/manifest"; then
            echo "Error: could not write the rollback manifest. Nothing was changed."
            abandon_rollback_point_build
            return 1
        fi
    done

    if ! port=$(read_unit_backend_port) || ! printf '%s\n' "$port" > "$build_dir/port"; then
        echo "Error: could not record the current backend port. Nothing was changed."
        abandon_rollback_point_build
        return 1
    fi
    if ! printf 'layout 3\n' >> "$build_dir/manifest" || ! touch "$build_dir/ready"; then
        echo "Error: could not finish the rollback point."
        abandon_rollback_point_build
        return 1
    fi
    # The folder is flushed before it is renamed, so a power cut cannot leave
    # an empty manifest at the recovery path. The rename is flushed before the
    # application moves in.
    if ! flush_filesystem "$build_dir"; then
        echo "Error: could not flush the rollback folder to disk. Nothing was changed."
        abandon_rollback_point_build
        return 1
    fi
    if ! mv -T -- "$build_dir" "$rollback_dir" || ! flush_filesystem "$rollback_dir"; then
        echo "Error: could not put the finished rollback folder in place. Nothing was changed."
        abandon_rollback_point_build
        return 1
    fi
    if ! mv -T -- "$APP_DIR" "$rollback_dir/app"; then
        echo "Error: could not move the installed application into the rollback folder."
        abandon_rollback_point_build
        return 1
    fi
    ROLLBACK_ACTIVE=true
    # The service file and reset command can be on another filesystem, so the
    # move has to be on disk before either is replaced.
    if ! flush_filesystem "$rollback_dir"; then
        FAILURE_CAUSE="the move of the old application could not be flushed to disk"
        echo "Error: $FAILURE_CAUSE."
        return 1
    fi
    if ! mkdir -m 00755 -- "$APP_DIR" || ! chown root:root "$APP_DIR" || ! chmod 00755 "$APP_DIR"; then
        FAILURE_CAUSE="the new application directory could not be created"
        echo "Error: $FAILURE_CAUSE."
        return 1
    fi
    if ! report_old_application_entries "$rollback_dir/app"; then
        FAILURE_CAUSE="the old application entries could not be listed"
        echo "Error: $FAILURE_CAUSE."
        return 1
    fi
}

discard_rollback_point() {
    local rollback_dir

    if [ "$ROLLBACK_ACTIVE" != true ]; then
        return 0
    fi
    rollback_dir=$(rollback_dir_path)
    if ! discard_rollback_folder; then
        echo "Error: could not remove the rollback folder $rollback_dir."
        echo "Next step: run the installer again to finish handling the saved copy."
        return 1
    fi
    ROLLBACK_ACTIVE=false
}

restore_rollback_small_file() {
    local rollback_dir="$1" key="$2" destination state temp_file

    destination=$(rollback_small_file_path "$key") || return 1
    state=$(awk -v key="$key" '$1 == key { print $2; exit }' "$rollback_dir/manifest") || return 1
    case "$state" in
        present)
            if [ -L "$rollback_dir/files/$key" ] || [ ! -f "$rollback_dir/files/$key" ]; then
                return 1
            fi
            temp_file="${destination}.restore.$$"
            if ! cp -p -- "$rollback_dir/files/$key" "$temp_file" \
                || ! cmp -s -- "$rollback_dir/files/$key" "$temp_file" \
                || ! mv -fT -- "$temp_file" "$destination"; then
                rm -f -- "$temp_file"
                return 1
            fi
            ;;
        absent)
            if [ -d "$destination" ] && [ ! -L "$destination" ]; then
                return 1
            fi
            rm -f -- "$destination"
            ;;
        *)
            return 1
            ;;
    esac
}

service_restart_count() {
    local count

    count=$(systemctl show -p NRestarts --value "$SERVICE_NAME") || return 1
    [[ "$count" =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "$count"
}

# One GET of a page (default /login) on the loopback backend: no proxy, no
# redirects, short timeout. Succeeds only on HTTP 200.
dashboard_probe() {
    python3 -I -c "$READY_PROBE_SCRIPT" \
        "http://127.0.0.1:${1}${2:-/login}" "$READY_REQUEST_TIMEOUT_SECONDS"
}

# The page that answers 200 without signing in on the installed version.
# Releases before v1.5.0 have no sign-in module and no /login page; their main
# page at / answers 200 instead. Later releases redirect / to /login.
installed_ready_path() {
    if [ -f "$APP_DIR/simple_network_dashboard/auth.py" ] || [ -f "$APP_DIR/auth.py" ]; then
        printf '/login\n'
    else
        printf '/\n'
    fi
}

# Ready means: after the first HTTP 200, READY_CONFIRMATIONS more in a row,
# the service still active, and systemd's restart count unchanged since this
# check began (a crash loop restarts between probes). Gives up after
# READY_TIMEOUT_SECONDS.
wait_for_dashboard_ready() {
    local port="$1" path="${2:-/login}" restarts_before restarts_after streak=0 needed deadline

    if ! is_valid_port "$port"; then
        echo "Error: no valid backend port is known, so the dashboard cannot be checked."
        return 1
    fi
    if ! restarts_before=$(service_restart_count); then
        echo "Error: could not read the dashboard service restart count."
        return 1
    fi
    needed=$((READY_CONFIRMATIONS + 1))
    deadline=$((SECONDS + READY_TIMEOUT_SECONDS))
    while true; do
        if dashboard_probe "$port" "$path"; then
            streak=$((streak + 1))
        else
            streak=0
        fi
        if [ "$streak" -ge "$needed" ]; then
            break
        fi
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo "Error: the dashboard did not answer steadily on http://127.0.0.1:${port}${path} within ${READY_TIMEOUT_SECONDS} seconds."
            return 1
        fi
        sleep "$READY_POLL_SECONDS"
    done
    if ! restarts_after=$(service_restart_count) || [ "$restarts_before" != "$restarts_after" ]; then
        echo "Error: the dashboard service restarted while it was being checked."
        return 1
    fi
    if ! systemctl is-active --quiet "$SERVICE_NAME"; then
        echo "Error: the dashboard service is not running."
        return 1
    fi
}

restore_saved_caddy_state() (
    local record="$1" saved_path current_hash saved_hash published_hash caddyfile app_config validation_caddyfile validate_output
    local restore_caddyfile=false edited_caddyfile=false
    local import_counts import_count managed_import_count import_comment_line=""

    if ! inspect_caddy_state; then
        echo "Error: could not inspect Caddy for rollback recovery."
        echo "Next step: fix the Caddy service configuration reported above and run the installer again."
        return 1
    fi
    if ! saved_path=$(cat "$record/config-path"); then
        echo "Error: could not read $record/config-path."
        echo "Next step: restore the saved Caddy configuration path record and run the installer again."
        return 1
    fi
    if [ "$CADDY_CONFIG_PATH" != "$saved_path" ]; then
        echo "Error: Caddy uses '$CADDY_CONFIG_PATH', but the rollback record expects '$saved_path'."
        echo "Next step: restore Caddy's systemd service to use '$saved_path' and run the installer again."
        return 1
    fi
    if { [ -e "$CADDY_APP_CONFIG" ] || [ -L "$CADDY_APP_CONFIG" ]; } && ! is_owned_caddy_app_config; then
        echo "Error: $CADDY_APP_CONFIG is not a root-owned marked regular file."
        echo "Next step: move '$CADDY_APP_CONFIG' aside to an unused backup path, then run the installer again to restore the saved dashboard proxy."
        return 1
    fi
    if [ ! -f "$CADDY_CONFIG_PATH" ] || [ -L "$CADDY_CONFIG_PATH" ]; then
        echo "Error: Caddyfile path is not a regular file: $CADDY_CONFIG_PATH"
        echo "Next step: restore a regular Caddyfile at this path and run the installer again."
        return 1
    fi
    if ! current_hash=$(sha256sum -- "$CADDY_CONFIG_PATH") \
        || ! saved_hash=$(sha256sum -- "$record/Caddyfile") \
        || ! read -r published_hash _ < "$record/published-caddyfile.sha256" \
        || [[ ! "$published_hash" =~ ^[0-9a-f]{64}$ ]]; then
        echo "Error: could not read the Caddyfile or its saved fingerprints at $record."
        echo "Next step: check the saved Caddy rollback files and run the installer again."
        return 1
    fi
    caddyfile="$CADDY_CONFIG_PATH"
    if [ "${current_hash%% *}" != "${saved_hash%% *}" ]; then
        if [ "${current_hash%% *}" = "$published_hash" ]; then
            caddyfile="$record/Caddyfile"
            restore_caddyfile=true
        else
            edited_caddyfile=true
        fi
    fi
    app_config="$record/app-config"
    if [ ! -f "$record/app-config-absent" ] && [ ! -f "$app_config" ]; then
        echo "Error: saved dashboard proxy configuration is missing at $app_config."
        echo "Next step: restore the saved proxy file and run the installer again."
        return 1
    fi
    if [ "$edited_caddyfile" = true ]; then
        import_counts=$(count_caddy_imports "$caddyfile") || return 1
        read -r import_count managed_import_count <<< "$import_counts"
        if [ -f "$record/app-config-absent" ] && [ "$import_count" -ne 0 ]; then
            if [ "$import_count" -ne 1 ] || [ "$managed_import_count" -ne 1 ]; then
                echo "Error: Caddyfile contains an unowned or duplicate dashboard import."
                echo "Next step: delete the line '$CADDY_IMPORT_LINE' and run the installer again."
                return 1
            fi
            import_comment_line=$(awk -v comment="$CADDY_IMPORT_COMMENT" -v import_line="$CADDY_IMPORT_LINE" '
                previous == comment && $0 == import_line { print NR - 1; exit }
                { previous=$0 }
            ' "$caddyfile") || return 1
        fi
    fi

    # Keep relative imports based in the live Caddyfile's directory. Validate
    # the stripped Caddyfile or use the saved dashboard snippet before publishing.
    if ! validation_caddyfile=$(mktemp "$(dirname "$CADDY_CONFIG_PATH")/.simple-network-dashboard-validation.XXXXXX"); then
        echo "Error: could not create a Caddy recovery validation file."
        echo "Next step: check disk space and permissions in $(dirname "$CADDY_CONFIG_PATH"), then run the installer again."
        return 1
    fi
    trap 'rm -f -- "$validation_caddyfile"' EXIT
    if [ -n "$import_comment_line" ]; then
        # Delete just the managed pair, preserving the rest of the edited file.
        if ! sed -b "${import_comment_line},$((import_comment_line + 1))d" "$caddyfile" > "$validation_caddyfile"; then
            echo "Error: could not prepare the edited Caddyfile for validation."
            echo "Next step: check the Caddyfile and run the installer again."
            return 1
        fi
    elif ! sed "s|^import ${CADDY_APP_CONFIG}$|import ${app_config}|" "$caddyfile" > "$validation_caddyfile"; then
        echo "Error: could not prepare the saved Caddy configuration for validation."
        echo "Next step: check the Caddy rollback files and run the installer again."
        return 1
    fi
    if ! validate_output=$("$CADDY_BINARY" validate --config "$validation_caddyfile" --adapter caddyfile 2>&1); then
        printf '%s\n' "$validate_output"
        echo "Error: restored Caddy configuration is invalid; no Caddy configuration was changed."
        echo "Next step: correct the configuration reported above and run the installer again."
        return 1
    fi
    if [ ! -f "$record/app-config-absent" ] && ! cmp -s -- "$app_config" "$CADDY_APP_CONFIG" \
        && ! install -m 0644 -- "$app_config" "$CADDY_APP_CONFIG"; then
        echo "Error: could not restore $CADDY_APP_CONFIG."
        echo "Next step: check disk space and directory permissions, then run the installer again."
        return 1
    fi
    if [ "$restore_caddyfile" = true ] && ! publish_caddyfile "$caddyfile"; then
        echo "Error: could not restore $CADDY_CONFIG_PATH."
        echo "Next step: check disk space and Caddyfile permissions, then run the installer again."
        return 1
    fi
    if [ -f "$record/app-config-absent" ]; then
        if [ -n "$import_comment_line" ] && ! publish_caddyfile "$validation_caddyfile"; then
            echo "Error: could not remove the dashboard import from $CADDY_CONFIG_PATH."
            echo "Next step: check disk space and Caddyfile permissions, then run the installer again."
            return 1
        fi
        if [ -n "$import_comment_line" ]; then
            echo "Note: the dashboard import line was removed from $CADDY_CONFIG_PATH because the restored version does not use Caddy."
        fi
        if ! rm -f -- "$CADDY_APP_CONFIG"; then
            echo "Error: could not remove $CADDY_APP_CONFIG."
            echo "Next step: check its directory permissions and run the installer again."
            return 1
        fi
    fi
    if ! reload_or_start_caddy; then
        echo "Error: could not reload or start Caddy during rollback recovery."
        echo "Next step: inspect sudo journalctl -u caddy -n 50, fix the reported problem, and run the installer again."
        return 1
    fi
    if [ "$edited_caddyfile" = true ]; then
        if [ -f "$record/app-config-absent" ]; then
            echo "Note: $CADDY_CONFIG_PATH was edited after the update, so it was kept. The restored version does not use Caddy."
        elif [ "$import_count" -eq 0 ]; then
            echo "Note: $CADDY_CONFIG_PATH was edited after the update, so it was kept. The dashboard import line is missing from it, so the dashboard may not open over HTTPS."
            echo "Next step: run the installer again, which adds the line back. To add it by hand instead, put these two lines at the end of $CADDY_CONFIG_PATH and run sudo systemctl reload caddy:"
            printf '%s\n%s\n' "$CADDY_IMPORT_COMMENT" "$CADDY_IMPORT_LINE"
        else
            echo "Note: $CADDY_CONFIG_PATH was edited after the update, so it was kept. The dashboard proxy is restored and the dashboard still works."
        fi
        echo "If Caddy's HTTP-to-HTTPS redirect setting needs changing, check the dashboard's auto_https disable_redirects block by hand."
    fi
)

restore_saved_ufw_state() {
    local record="$1" port status
    if [ -e "$record/rules" ]; then
        UFW_SNAPSHOT_LEGACY=false
        if ! UFW_SNAPSHOT_RULES=$(cat "$record/rules"); then
            echo "Error: could not read $record/rules."
            echo "Next step: restore the saved firewall rule record and run the installer again."
            return 1
        fi
        # An empty file is a valid snapshot with no dashboard rules.
        while IFS= read -r port || [ -n "$port" ]; do
            if [[ ! "$port" =~ ^[0-9]+/tcp(\ \(v6\))?$ ]]; then
                echo "Error: malformed firewall rule in $record/rules: '$port'."
                echo "Next step: correct the saved record to contain one TCP rule per line (for example, 8443/tcp or 8443/tcp (v6)), then run the installer again."
                return 1
            fi
        done < "$record/rules"
    elif [ -e "$record/ports" ]; then
        UFW_SNAPSHOT_LEGACY=true
        if ! UFW_SNAPSHOT_RULES=$(cat "$record/ports"); then
            echo "Error: could not read $record/ports."
            echo "Next step: restore the saved firewall port record and run the installer again."
            return 1
        fi
        # An empty file is a valid snapshot with no dashboard rules.
        while IFS= read -r port || [ -n "$port" ]; do
            if [[ ! "$port" =~ ^[0-9]+/tcp$ ]]; then
                echo "Error: malformed firewall rule in $record/ports: '$port'."
                echo "Next step: correct the saved record to contain one TCP port per line (for example, 8443/tcp), then run the installer again."
                return 1
            fi
        done < "$record/ports"
    else
        echo "Error: neither $record/rules nor $record/ports exists."
        echo "Next step: restore the saved firewall rule record and run the installer again."
        return 1
    fi
    if ! command -v ufw &>/dev/null; then
        echo "Note: ufw is missing, so firewall rollback was skipped."
        return 0
    fi
    if ! status=$(ufw status 2>/dev/null); then
        echo "Error: could not read ufw status during rollback recovery."
        echo "Next step: fix sudo ufw status and run the installer again."
        return 1
    fi
    if ! grep -q '^Status: active' <<< "$status"; then
        echo "Note: ufw is inactive, so firewall rollback was skipped."
        return 0
    fi
    UFW_SNAPSHOT_TAKEN=true
    if ! undo_dashboard_ufw_change; then
        echo "Error: could not restore the saved dashboard firewall rules."
        echo "Next step: inspect sudo ufw status numbered, fix the reported firewall problem, and run the installer again."
        return 1
    fi
}

# A restoring marker makes a retry safe even after the saved app moves back. If
# it cannot be flushed, recovery still goes on, because stopping here could leave
# no installed application. The flush at the end decides whether the saved files
# can be given up.
finish_rollback_recovery() {
    local rollback_dir="$1" key reset_command_state
    touch "$rollback_dir/restoring" || return 1
    if ! flush_filesystem "$rollback_dir/restoring"; then
        echo "Warning: could not flush the recovery marker to disk. Putting the previous version back anyway."
    fi
    if [ -e "$UNIT_DEST" ] || systemctl is-active --quiet "$SERVICE_NAME"; then
        if ! systemctl stop "$SERVICE_NAME"; then
            echo "Error: could not stop the dashboard service."
            return 1
        fi
    fi
    if [ -d "$rollback_dir/app" ] && [ ! -L "$rollback_dir/app" ]; then
        if ! remove_checked_directory "$APP_DIR"; then
            echo "Error: could not remove the half-installed new version."
            return 1
        fi
        if ! mv -T -- "$rollback_dir/app" "$APP_DIR"; then
            echo "Error: could not move the previous application back."
            return 1
        fi
    fi
    if [ ! -d "$APP_DIR" ] || [ -L "$APP_DIR" ]; then
        return 1
    fi
    for key in reset-command unit; do
        if ! restore_rollback_small_file "$rollback_dir" "$key"; then
            echo "Error: could not restore $(rollback_small_file_path "$key")."
            return 1
        fi
    done
    # The restored copy is locked to root, so files the service account could have replaced must come from a trusted source.
    reset_command_state=$(awk '$1 == "reset-command" { print $2; exit }' "$rollback_dir/manifest") || return 1
    if [ "$reset_command_state" = present ]; then
        if ! rm -f -- "$APP_DIR/snd-reset-password" \
            || ! install -o root -g root -m 0755 "$RESET_COMMAND" "$APP_DIR/snd-reset-password"; then
            echo "Error: could not restore $APP_DIR/snd-reset-password."
            return 1
        fi
    fi
    if ! rm -f -- "$APP_DIR/uninstall.sh" \
        || ! install -o root -g root -m 0755 uninstall.sh "$APP_DIR/uninstall.sh"; then
        echo "Error: could not restore $APP_DIR/uninstall.sh."
        return 1
    fi
    if ! chown -hR root:root "$APP_DIR" || ! chmod -R go-w "$APP_DIR" \
        || ! find -P "$APP_DIR" -type d -exec chmod 00755 {} +; then
        echo "Error: could not lock the restored application files."
        return 1
    fi
    if [ -f "$rollback_dir/caddy/saved" ] && ! restore_saved_caddy_state "$rollback_dir/caddy"; then
        return 1
    fi
    if [ -f "$rollback_dir/ufw/saved" ] && ! restore_saved_ufw_state "$rollback_dir/ufw"; then
        return 1
    fi
    if ! systemctl daemon-reload; then
        echo "Error: systemd could not reload the restored service definition."
        return 1
    fi
    systemctl reset-failed "$SERVICE_NAME" || true
}

restore_previous_installation() {
    local rollback_dir old_port responding=true
    rollback_dir=$(rollback_dir_path)
    ROLLBACK_ACTIVE=true
    if ! finish_rollback_recovery "$rollback_dir"; then
        if [ -n "$FAILURE_CAUSE" ]; then
            echo "The update failed: $FAILURE_CAUSE."
        fi
        echo "The previous version's saved files are in: $rollback_dir"
        echo "Next step: run the installer again (sudo bash install.sh). It will finish putting the previous version back."
        return 1
    fi
    if [ "$DASHBOARD_WAS_ACTIVE" = true ]; then
        old_port=$(tr -d '[:space:]' < "$rollback_dir/port") || old_port=""
        if ! systemctl start "$SERVICE_NAME" || ! wait_for_dashboard_ready "$old_port" "$(installed_ready_path)"; then
            responding=false
        fi
    fi
    if ! flush_installation; then
        echo "Error: the restored previous version could not be flushed to disk."
        if [ -n "$FAILURE_CAUSE" ]; then
            echo "The update failed: $FAILURE_CAUSE."
        fi
        echo "The previous version's recovery files were kept in: $rollback_dir"
        echo "Next step: check the disk, then run the installer again (sudo bash install.sh). It will finish putting the previous version back."
        return 1
    fi
    if ! discard_rollback_point; then
        return 1
    fi
    if [ -n "$FAILURE_CAUSE" ]; then
        echo "The update failed: $FAILURE_CAUSE."
    fi
    if [ "$responding" = false ]; then
        echo "The previous version was put back but is not responding."
        echo "Next step: sudo journalctl -u $SERVICE_NAME -n 50"
        return 1
    fi
    if [ -n "$FAILURE_CAUSE" ]; then
        if [ "$DASHBOARD_WAS_ACTIVE" = true ]; then
            echo "The previous version is restored and running."
        else
            echo "The previous version is restored; the service was left stopped, as it was before."
        fi
        echo "Next step: fix the problem above and run the installer again."
    fi
}

# Called when an update step fails. Fresh installs have no rollback point and
# keep the plain report-and-exit behavior.
restore_after_failed_update() {
    if [ "$ROLLBACK_ACTIVE" != true ]; then
        return 0
    fi
    restore_previous_installation
}

initialize_authentication() {
    if [ -e "$AUTH_FILE" ]; then
        if ! (cd "$APP_DIR" && "$APP_DIR/venv/bin/python" -m simple_network_dashboard.auth validate --auth-file "$AUTH_FILE"); then
            FAILURE_CAUSE="existing authentication state is malformed or unsafe"
            echo "Error: existing authentication state is malformed or unsafe. It was not changed."
            echo "Inspect $AUTH_FILE and restore a valid state before re-running the installer."
            return 1
        fi
        echo "Existing dashboard password state was preserved."
        return 0
    fi

    if ! (cd "$APP_DIR" && "$APP_DIR/venv/bin/python" -m simple_network_dashboard.auth initialize --auth-file "$AUTH_FILE"); then
        FAILURE_CAUSE="dashboard password initialization did not complete"
        echo "Error: dashboard password initialization did not complete. See the error above before continuing."
        return 1
    fi
}

check_python_version() {
    local version major minor
    version=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null) || version=""
    if ! [[ "$version" =~ ^[0-9]+\.[0-9]+$ ]]; then
        echo "Error: could not read the version of python3."
        return 1
    fi
    major="${version%%.*}"
    minor="${version#*.}"
    if (( major < MIN_PYTHON_MAJOR || (major == MIN_PYTHON_MAJOR && minor < MIN_PYTHON_MINOR) )); then
        echo "Error: Python ${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR} or newer is required; this system has Python ${version}."
        echo "Use an operating system release that ships it, such as Debian 12, Raspberry Pi OS (Debian 12 based), or Ubuntu 24.04."
        return 1
    fi
}

write_service_unit() {
    local temp_unit

    temp_unit=$(mktemp "${UNIT_DEST}.XXXXXX") || return 1
    if ! cat > "$temp_unit" << EOF
[Unit]
Description=Simple Network Dashboard
After=network.target

[Service]
User=snd
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python -m simple_network_dashboard --port ${PORT}
Environment=SND_PUBLIC_ORIGIN=${PUBLIC_ORIGIN}
Restart=always
UMask=0077

# Sandbox: the dashboard writes only its data and log folders and needs no
# special rights, devices, or kernel access. It only makes outbound
# connections (SSH, Node Exporter, SNMP, update check) and listens on loopback.
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ReadWritePaths=$DATA_DIR $LOG_DIR
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectProc=invisible
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
RestrictNamespaces=yes
LockPersonality=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM

[Install]
WantedBy=multi-user.target
EOF
    then
        rm -f -- "$temp_unit"
        return 1
    fi
    if ! chmod 0644 "$temp_unit" || ! mv -fT -- "$temp_unit" "$UNIT_DEST"; then
        rm -f -- "$temp_unit"
        return 1
    fi
}

# Every step is checked and reports its own error; any failure returns 1 so
# the caller can restore the previous version.
apply_new_version() {
    umask 022
    if ! copy_application_files; then
        FAILURE_CAUSE="application files could not be copied"
        echo "Error: application files could not be copied."
        return 1
    fi

    # Virtual environments embed absolute paths in their scripts, so the new one
    # is built at its final location. The old one only ever moves back to its
    # original path.
    if ! python3 -m venv "$APP_DIR/venv"; then
        FAILURE_CAUSE="the Python virtual environment could not be created"
        echo "Error: the Python virtual environment could not be created."
        return 1
    fi
    if ! chown root:root "$APP_DIR/venv" || ! chmod 00755 "$APP_DIR/venv"; then
        FAILURE_CAUSE="the Python virtual environment permissions could not be set"
        echo "Error: the Python virtual environment permissions could not be set."
        return 1
    fi
    # Root builds the environment on purpose, so pip's warning about it is noise.
    export PIP_ROOT_USER_ACTION=ignore
    if ! "$APP_DIR/venv/bin/pip" install --require-hashes -r "$APP_DIR/requirements.txt" --quiet --no-cache-dir; then
        FAILURE_CAUSE="the dashboard's Python packages could not be installed"
        echo "Error: the dashboard's Python packages could not be installed."
        return 1
    fi
    if ! chown -hR root:root "$APP_DIR/venv" || ! chmod -R go-w "$APP_DIR/venv" \
        || ! find -P "$APP_DIR/venv" -type d -exec chmod 00755 {} +; then
        FAILURE_CAUSE="the Python virtual environment permissions could not be set"
        echo "Error: the Python virtual environment permissions could not be set."
        return 1
    fi
    if ! "$APP_DIR/venv/bin/python" -m compileall -q "$APP_DIR/simple_network_dashboard"; then
        FAILURE_CAUSE="the dashboard's Python package could not be precompiled"
        echo "Error: the dashboard's Python package could not be precompiled."
        return 1
    fi

    FAILURE_CAUSE="dashboard password initialization or validation failed"
    if ! initialize_authentication; then
        return 1
    fi
    FAILURE_CAUSE="dashboard password-reset command installation failed"
    if ! install_reset_command; then
        echo "Error: dashboard password-reset command installation failed."
        return 1
    fi

    # Create systemd service file
    if ! write_service_unit; then
        FAILURE_CAUSE="the systemd service file could not be written"
        echo "Error: the systemd service file could not be written."
        return 1
    fi
    if ! systemctl daemon-reload; then
        FAILURE_CAUSE="systemd could not reload the service definition"
        echo "Error: systemd could not reload the service definition."
        return 1
    fi
    if ! systemctl enable "$SERVICE_NAME" --quiet; then
        FAILURE_CAUSE="the dashboard service could not be enabled"
        echo "Error: the dashboard service could not be enabled."
        return 1
    fi
    FAILURE_CAUSE="dashboard service did not become ready on its loopback backend"
    if ! start_dashboard_backend; then
        return 1
    fi
    FAILURE_CAUSE=""
}

# Updates save the entire old application and the two outside files before anything is
# replaced, so a failed update can put the working version back. The saved copy
# is kept until main() has published the dashboard and the update has fully
# landed. Returns 1 on any failure, after restoring the previous version when
# there is one.
prepare_application_update() {
    if [ "$UPDATE_ELIGIBLE" = true ]; then
        if ! create_rollback_point; then
            if [ "$ROLLBACK_ACTIVE" = true ]; then
                restore_after_failed_update || true
                return 1
            fi
            echo "Error: the rollback point could not be built, so the update was not started."
            if [ "$DASHBOARD_WAS_ACTIVE" = true ]; then
                if systemctl start "$SERVICE_NAME"; then
                    echo "The dashboard service was started again."
                else
                    echo "Error: the dashboard service could not be started again. Run: sudo systemctl status $SERVICE_NAME"
                fi
            fi
            return 1
        fi
    fi
}

update_application() {
    if ! apply_new_version; then
        restore_after_failed_update || true
        return 1
    fi
}

save_ufw_rollback_state() {
    local record="$1"
    mkdir -p -- "$record" && chmod 0700 -- "$record" || return 1
    if [ -f "$record/saved" ]; then
        rm -f -- "$record/saved" && flush_filesystem "$record" || return 1
    fi
    if [ -n "$UFW_SNAPSHOT_RULES" ]; then
        printf '%s\n' "$UFW_SNAPSHOT_RULES" > "$record/rules" || return 1
    else
        : > "$record/rules" || return 1
    fi
    flush_filesystem "$record" && touch "$record/saved" || return 1
    if ! flush_filesystem "$record"; then
        rm -f -- "$record/saved"
        return 1
    fi
}

# Publishes the dashboard through Caddy and the firewall. Returns 1 on any
# failure, after restoring the Caddy configuration and the firewall rules this
# step changed. The caller restores the previous version.
publish_dashboard_endpoint() {
    if ! write_caddy_proxy_config; then
        FAILURE_CAUSE="the dashboard proxy configuration could not be published"
        return 1
    fi
    if ! export_caddy_root_certificate; then
        FAILURE_CAUSE="Caddy root certificate export failed"
        echo "Error: Caddy root certificate export failed; restoring the dashboard proxy configuration before firewall changes."
        if ! rollback_caddy_proxy_config; then
            echo "Error: Caddy rollback after certificate export failure was incomplete."
        fi
        return 1
    fi
    if ! snapshot_dashboard_ufw_rules; then
        FAILURE_CAUSE="the dashboard firewall rules could not be read"
        if ! rollback_caddy_proxy_config; then
            echo "Error: Caddy rollback after the firewall read failure was incomplete."
        fi
        return 1
    fi
    if [ "$ROLLBACK_ACTIVE" = true ] && [ "$UFW_SNAPSHOT_TAKEN" = true ] \
        && ! save_ufw_rollback_state "$(rollback_dir_path)/ufw"; then
        FAILURE_CAUSE="the dashboard firewall rollback state could not be saved"
        echo "Error: $FAILURE_CAUSE; no firewall rules were changed."
        echo "Next step: check available disk space and permissions in $(rollback_dir_path), then run the installer again."
        if ! rollback_caddy_proxy_config; then
            echo "Error: Caddy rollback after the firewall save failure was incomplete. Run the installer again to finish recovery."
        fi
        return 1
    fi
    if ! configure_ufw_https; then
        FAILURE_CAUSE="the dashboard firewall rules could not be configured"
        undo_dashboard_ufw_change || true
        if ! rollback_caddy_proxy_config; then
            echo "Error: Caddy rollback after firewall failure was incomplete."
        fi
        return 1
    fi
}

# Hold one lock for the whole run so an install and an uninstall never overlap.
# The kernel releases it when this script and every program it started have
# ended. The file is private so other accounts cannot hold the lock, and it is
# never deleted, because two runs could then lock different files.
take_setup_lock() {
    local previous_umask opened=true status=0

    if ! command -v flock &>/dev/null; then
        echo "Error: flock not found, so a second install or uninstall could not be ruled out. No setup changes were made."
        echo "Install it with: sudo apt install util-linux"
        return 1
    fi
    previous_umask=$(umask)
    umask 077
    { exec 9>>"$SETUP_LOCK"; } 2>/dev/null || opened=false
    umask "$previous_umask"
    if [ "$opened" = false ]; then
        echo "Error: could not open the setup lock file $SETUP_LOCK. No setup changes were made."
        return 1
    fi
    flock -n -E 75 9 || status=$?
    if [ "$status" -eq 75 ]; then
        echo "Error: another Simple Network Dashboard install or uninstall is running. No setup changes were made."
        echo "Let it finish, including any question it is waiting on, then run this again."
        echo "If it was stopped partway, a program it started, such as apt-get, may still be finishing."
        return 1
    fi
    if [ "$status" -ne 0 ]; then
        echo "Error: could not lock $SETUP_LOCK (flock exit code $status). No setup changes were made."
        return 1
    fi
}

main() {
if [ "$EUID" -ne 0 ]; then
    echo "Run with sudo: sudo bash install.sh"
    exit 1
fi

if ! take_setup_lock; then
    exit 1
fi

if [ -e "$UNINSTALL_MARKER" ] || [ -L "$UNINSTALL_MARKER" ]; then
    echo "Error: an earlier uninstall did not finish. Marker: $UNINSTALL_MARKER. Nothing was changed."
    echo "Finish it by running sudo bash uninstall.sh --yes from this release package folder."
    exit 1
fi

INSTALL_USER="${SUDO_USER:-$(logname 2>/dev/null || echo '')}"
if [ -z "$INSTALL_USER" ]; then
    echo "Error: could not determine the user who invoked sudo."
    exit 1
fi

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
if ! parse_install_arguments "$@"; then
    exit 1
fi
if ! remove_discarded_rollback_folder; then
    exit 1
fi
if ! resume_leftover_rollback_folder; then
    exit 1
fi
if ! verify_reset_command_destination; then
    exit 1
fi

# This preflight deliberately precedes account classification and every
# installation mutation so a port or Caddy conflict is safe to resolve.
if ! preflight_https; then
    exit 1
fi
PUBLIC_ORIGIN="https://${HTTPS_HOST,,}"
if [ "$HTTPS_PORT" -ne 443 ]; then
    PUBLIC_ORIGIN="${PUBLIC_ORIGIN}:${HTTPS_PORT}"
fi
echo "Installing Simple Network Dashboard..."

# Check Python 3
if ! command -v python3 &>/dev/null; then
    echo "Error: python3 not found. Install it with: sudo apt install python3 python3-venv"
    exit 1
fi

if ! check_python_version; then
    exit 1
fi

# Check venv module
if ! python3 -c "import venv" &>/dev/null; then
    echo "Error: python3-venv not found. Install it with: sudo apt install python3-venv"
    exit 1
fi

# Classify account ownership before any installation mutation.
if ! classify_account_state; then
    exit 1
fi

# Decide from what is actually installed whether this is an update that can be
# rolled back, before anything below creates files in the application folder.
if ! detect_existing_installation; then
    exit 1
fi
if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
    DASHBOARD_WAS_ACTIVE=true
fi
if ! preflight_python_environment; then
    exit 1
fi

if ! install_caddy_if_fresh; then
    exit 1
fi
if ! verify_caddy_persistent_storage; then
    exit 1
fi

# ---------------------------------------------------------------------------
# Pick a port
# ---------------------------------------------------------------------------
if ! select_backend_port; then
    exit 1
fi

if [ "$ACCOUNT_STATE" = "managed-update" ] && [ "$DASHBOARD_INSTALLED_CADDY" = true ]; then
    if ! record_install_state; then
        echo "Error: could not record that this dashboard installation installed Caddy."
        exit 1
    fi
fi

if [ "$ACCOUNT_STATE" = "fresh" ]; then
    create_managed_snd_account
fi

# Existing group membership is no longer needed for deployment.
if groups "$INSTALL_USER" | grep -qw snd; then
    echo "Note: $INSTALL_USER no longer needs membership in the snd group. To remove it, run: sudo gpasswd -d $INSTALL_USER snd"
fi

# Stop the service (handles re-runs for updates). An update stops it even when
# it is not active, so a crash-looping service cannot restart over the files
# being moved. The stop must succeed before any file is touched.
if [ -e "$UNIT_DEST" ]; then
    if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
        DASHBOARD_WAS_ACTIVE=true
    fi
    if ! systemctl stop "$SERVICE_NAME"; then
        echo "Error: could not stop the dashboard service. No files were changed."
        exit 1
    fi
elif systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
    DASHBOARD_WAS_ACTIVE=true
    if ! systemctl stop "$SERVICE_NAME"; then
        echo "Error: could not stop the dashboard service. No files were changed."
        exit 1
    fi
fi

# Migrate legacy runtime files before moving the entire application folder.
umask 022
repair_runtime_storage

if ! prepare_application_update; then
    exit 1
fi
if ! mkdir -p "$APP_DIR/simple_network_dashboard" \
    || ! chown root:root "$APP_DIR" "$APP_DIR/simple_network_dashboard" \
    || ! chmod 00755 "$APP_DIR" "$APP_DIR/simple_network_dashboard"; then
    FAILURE_CAUSE="the application directory permissions could not be set"
    echo "Error: $FAILURE_CAUSE."
    restore_after_failed_update || true
    exit 1
fi

if ! update_application; then
    exit 1
fi
if ! publish_dashboard_endpoint; then
    restore_after_failed_update || true
    exit 1
fi
# The new version is fully working. Confirm it is on disk, then mark it before
# deleting the saved copy.
if ! flush_installation; then
    FAILURE_CAUSE="the finished installation could not be flushed to disk"
    echo "Error: $FAILURE_CAUSE."
    undo_dashboard_ufw_change || true
    rollback_caddy_proxy_config || true
    restore_after_failed_update || true
    echo "Check the disk before running the installer again."
    exit 1
fi
if [ "$ROLLBACK_ACTIVE" = true ]; then
    landed_marker="$(rollback_dir_path)/landed"
    if ! : > "$landed_marker" || ! flush_filesystem "$landed_marker"; then
        if ! rm -f -- "$landed_marker" && ! { [ -d "$landed_marker" ] && rmdir -- "$landed_marker"; }; then
            echo "Error: the new version is installed and running but could not be confirmed on disk."
            echo "Could not remove the update marker at $landed_marker."
            exit 1
        fi
        FAILURE_CAUSE="the finished update could not be recorded"
        undo_dashboard_ufw_change || true
        rollback_caddy_proxy_config || true
        restore_after_failed_update || true
        exit 1
    fi
fi
cleanup_failed=false
if ! discard_caddy_proxy_rollback; then
    echo "Error: could not remove temporary Caddy rollback files."
    cleanup_failed=true
fi
if ! discard_rollback_point; then
    exit 1
fi
if [ "$cleanup_failed" = true ]; then
    exit 1
fi

echo ""
echo "Simple Network Dashboard is running."
echo "Open https://${HTTPS_HOST}:${HTTPS_PORT} in your browser."
echo "Certificate setup: https://${HTTPS_HOST}:${HTTPS_PORT}/certificate-setup"
echo "That page has step-by-step trust instructions for Windows, Linux, and macOS."
echo "Verify the certificate against the SHA-256 checksum printed above before importing it."
echo "To uninstall later: sudo bash $APP_DIR/uninstall.sh"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
