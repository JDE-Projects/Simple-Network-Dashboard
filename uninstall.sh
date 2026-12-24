#!/usr/bin/env bash
set -e

APP_DIR="/opt/simple-network-dashboard"
DATA_DIR="/var/lib/simple-network-dashboard"
LOG_DIR="/var/log/simple-network-dashboard"
SERVICE_NAME="simple-network-dashboard"
RESET_COMMAND="/usr/local/sbin/snd-reset-password"
RESET_COMMAND_MARKER="# Simple Network Dashboard managed password reset command v1"
INSTALL_STATE="/etc/simple-network-dashboard/install-state"
UNINSTALL_MARKER="/etc/simple-network-dashboard/uninstalling"
SETUP_LOCK="/run/simple-network-dashboard-setup.lock"
CADDY_APP_CONFIG="/etc/caddy/simple-network-dashboard.caddy"
CADDY_IMPORT_LINE="import ${CADDY_APP_CONFIG}"
UFW_COMMENT="Simple Network Dashboard HTTPS"
CADDY_APP_MARKER="# Simple Network Dashboard managed proxy v1"
CADDY_IMPORT_COMMENT="# Simple Network Dashboard managed Caddy import"
CADDY_GLOBAL_MARKER="# Simple Network Dashboard managed global options v1"
CADDY_HOME="/var/lib/caddy"
CADDY_APT_SOURCE="/etc/apt/sources.list.d/caddy-stable.list"
CADDY_APT_KEYRING="/usr/share/keyrings/caddy-stable-archive-keyring.gpg"
CADDY_CONFIG_DIR="/etc/caddy"
CADDY_TEMP_DIR=""
# How long apt-get waits for another package manager (such as Ubuntu's daily
# automatic update) to release its lock before giving up, in seconds.
APT_LOCK_WAIT_SECONDS=300
# dpkg keeps pending work here; files in it mean a package job was cut off.
DPKG_UPDATES_DIR="/var/lib/dpkg/updates"

# True when an earlier package job was cut off and dpkg needs
# "dpkg --configure -a" before apt will remove anything: either dpkg has
# unfinished work queued, or a package is left half-installed or
# half-configured.
dpkg_was_interrupted() {
    local audit_output

    if [ -d "$DPKG_UPDATES_DIR" ] \
        && [ -n "$(find "$DPKG_UPDATES_DIR" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]; then
        return 0
    fi
    audit_output=$(dpkg --audit 2>/dev/null) || true
    [ -n "$audit_output" ]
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

read_uninstall_marker() {
    local metadata contents
    local -a lines

    [ -f "$UNINSTALL_MARKER" ] && [ ! -L "$UNINSTALL_MARKER" ] || return 1
    metadata=$(stat -c '%u:%g:%a' "$UNINSTALL_MARKER") || return 1
    [ "$metadata" = "0:0:600" ] || return 1
    contents=$(cat -- "$UNINSTALL_MARKER") || return 1
    mapfile -t lines <<< "$contents" || return 1
    [ "${#lines[@]}" -eq 2 ] \
        && [[ "${lines[0]}" =~ ^caddy_intent=(remove|keep)$ ]] \
        && [[ "${lines[1]}" =~ ^account_deletion=(pending|started)$ ]] || return 1
    RECORDED_CADDY_INTENT="${lines[0]#caddy_intent=}"
    ACCOUNT_DELETION="${lines[1]#account_deletion=}"
}

write_uninstall_marker() {
    local state_dir="${UNINSTALL_MARKER%/*}" staged

    if [ ! -e "$state_dir" ] && [ ! -L "$state_dir" ]; then
        mkdir -m 0755 -- "$state_dir" && chown root:root -- "$state_dir" \
            && chmod 0755 -- "$state_dir" || return 1
    fi
    [ -d "$state_dir" ] && [ ! -L "$state_dir" ] || return 1
    staged=$(mktemp "$state_dir/.uninstalling.XXXXXX") || return 1
    if ! printf 'caddy_intent=%s\naccount_deletion=%s\n' "$1" "$2" > "$staged" \
        || ! chown root:root -- "$staged" || ! chmod 0600 -- "$staged" \
        || ! sync "$staged" || ! mv -f -T -- "$staged" "$UNINSTALL_MARKER"; then
        if ! rm -f -- "$staged"; then
            echo "Error: remove the unused marker staging file by hand: $staged"
        fi
        return 1
    fi
    # Flush the rename and, if newly created, the state directory's entry.
    flush_filesystem "$UNINSTALL_MARKER" || return 1
}

report_unfinished_uninstall() {
    local path

    if [ ! -e "$UNINSTALL_MARKER" ] && [ ! -L "$UNINSTALL_MARKER" ]; then
        return 0
    fi
    echo "The uninstall is not finished. The marker remains at $UNINSTALL_MARKER."
    for path in "$APP_DIR" "$APP_DIR.rollback" "$APP_DIR.rollback.discard" \
        "$DATA_DIR" "$LOG_DIR" "/etc/systemd/system/$SERVICE_NAME.service" \
        "$RESET_COMMAND" "$INSTALL_STATE" "$CADDY_APP_CONFIG"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            echo "Remaining path: $path"
        fi
    done
    if [ "${CADDY_REMOVAL_STATUS:-}" = failed ] || [ "${CADDY_INTENT:-keep}" = remove ]; then
        for path in "$CADDY_HOME" "$CADDY_CONFIG_DIR" "$CADDY_APT_SOURCE" "$CADDY_APT_KEYRING"; do
            if [ -e "$path" ] || [ -L "$path" ]; then
                echo "Remaining Caddy path: $path"
            fi
        done
    fi
    if [ "${DPKG_INTERRUPTED:-false}" = true ]; then
        echo "First repair the interrupted package system: sudo dpkg --configure -a"
    fi
    echo "Fix the problem above, then run from this release package folder:"
    if [ "${CADDY_REMOVAL_STATUS:-}" = failed ] \
        || { [ "${CADDY_INTENT:-${RECORDED_CADDY_INTENT:-keep}}" = remove ] \
            && [ "${CADDY_REMOVAL_STATUS:-}" != incomplete ] \
            && [ "${CADDY_REMOVAL_STATUS:-}" != removed ] \
            && [ "${CADDY_REMOVAL_STATUS:-}" != absent ]; }; then
        echo "  sudo bash uninstall.sh --yes --remove-caddy"
    else
        echo "  sudo bash uninstall.sh --yes"
    fi
}

is_owned_caddy_app_config() {
    local metadata
    [ -L "$CADDY_APP_CONFIG" ] && return 1
    [ -f "$CADDY_APP_CONFIG" ] || return 1
    metadata=$(stat -c '%u:%g:%a' "$CADDY_APP_CONFIG") || return 1
    [ "$metadata" = "0:0:644" ] || return 1
    [ "$(head -n 1 "$CADDY_APP_CONFIG")" = "$CADDY_APP_MARKER" ]
}

count_caddy_imports() {
    awk -v comment="$CADDY_IMPORT_COMMENT" -v import_line="$CADDY_IMPORT_LINE" -v BINMODE=3 '
        $0 == import_line { total++ }
        previous == comment && $0 == import_line { managed++ }
        { previous=$0 }
        END { printf "%d %d\n", total + 0, managed + 0 }
    ' "$1"
}

# Return the marker line number when the original four-line block is the
# only configuration. Binary mode preserves CRLF on Windows too.
dashboard_caddy_global_block() {
    awk -v marker="$CADDY_GLOBAL_MARKER" -v BINMODE=3 '
        {
            line=$0
            gsub(/^[ \t]+|[ \t\r]+$/, "", line)
            if (line == marker) marked++
        }
        !first_content && $0 !~ /^[[:space:]]*($|#)/ {
            first_content=NR
            if ($0 == "{" && previous == marker) start=NR-1
        }
        start && NR == start+2 { option_ok=($0 ~ /^[ \t]*auto_https disable_redirects[ \t]*$/) }
        start && NR == start+3 { closing_ok=($0 ~ /^[ \t]*}[ \t]*$/) }
        start && NR > start+3 && $0 !~ /^[[:space:]]*($|#)/ { other_content=1 }
        { previous=$0 }
        END {
            if (!marked) print "absent"
            else if (marked != 1 || !start || !option_ok || !closing_ok) print "changed"
            else if (other_content) print "shared"
            else print start
        }
    ' "$1"
}

inspect_caddy_for_cleanup() {
    local load_state exec_start
    CADDY_INSPECT_FAILURE=""

    command -v caddy &>/dev/null || {
        echo "Error: Caddy is unavailable; dashboard proxy cleanup was not attempted."
        CADDY_INSPECT_FAILURE=missing
        return 1
    }
    load_state=$(systemctl show --property=LoadState --value caddy 2>/dev/null) || {
        CADDY_INSPECT_FAILURE=unchecked
        return 1
    }
    if [ "$load_state" != "loaded" ]; then
        echo "Error: Caddy service is not available; dashboard proxy cleanup was not attempted."
        case "$load_state" in
            not-found) CADDY_INSPECT_FAILURE=missing ;;
            masked) CADDY_INSPECT_FAILURE=masked ;;
            *) CADDY_INSPECT_FAILURE=unchecked ;;
        esac
        return 1
    fi
    exec_start=$(systemctl show --property=ExecStart --value caddy 2>/dev/null) || {
        CADDY_INSPECT_FAILURE=unchecked
        return 1
    }
    if [[ "$exec_start" == *"--resume"* ]] || [[ "$exec_start" == *"--adapter json"* ]] \
        || [[ "$exec_start" == *".json"* ]] \
        || [[ ! "$exec_start" =~ caddy[[:space:]]+run[[:space:]] ]] \
        || [[ ! "$exec_start" =~ --config[[:space:]]+([^[:space:];]+) ]]; then
        echo "Error: Caddy is not a compatible Caddyfile-managed service; dashboard proxy cleanup was not attempted."
        CADDY_INSPECT_FAILURE=unsupported
        return 1
    fi
    CADDY_CONFIG_PATH="${BASH_REMATCH[1]}"
    if [[ "$CADDY_CONFIG_PATH" != *Caddyfile ]] || [ ! -f "$CADDY_CONFIG_PATH" ] \
        || [ -L "$CADDY_CONFIG_PATH" ]; then
        echo "Error: Caddyfile path is unsafe or unsupported; dashboard proxy cleanup was not attempted."
        CADDY_INSPECT_FAILURE=unsupported
        return 1
    fi
    CADDY_BINARY=$(command -v caddy) || {
        CADDY_INSPECT_FAILURE=unchecked
        return 1
    }
    # systemd reports the program it starts as path=; it must be the same file
    # as the caddy found on PATH, not just a program whose name ends in caddy.
    if [[ ! "$exec_start" =~ (^|[[:space:]])path=([^[:space:];]+) ]] \
        || [ ! "${BASH_REMATCH[2]}" -ef "$CADDY_BINARY" ]; then
        echo "Error: Caddy service does not start the Caddy binary at $CADDY_BINARY; dashboard proxy cleanup was not attempted."
        CADDY_INSPECT_FAILURE=unsupported
        return 1
    fi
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

# Start Caddy only when systemd recorded a failure: a leftover dashboard import
# may be what stopped it, and other sites may depend on it. A Caddy that will
# not start does not block the uninstall, because its configuration is already
# clean.
start_caddy_if_failed() {
    command -v caddy &>/dev/null || return 0
    systemctl is-failed --quiet caddy || return 0
    if systemctl start caddy; then
        echo "Caddy had failed, so it was started again with the cleaned configuration."
    else
        echo "Warning: Caddy had failed and could not be started again. Any other sites it serves are still down."
        echo "Check it with: systemctl status caddy"
    fi
}

# Only a running Caddy can be reloaded. One that was stopped on purpose stays
# stopped and reads the cleaned configuration when it next starts.
apply_cleaned_caddy_config() {
    if systemctl is-active --quiet caddy; then
        systemctl reload caddy
        return $?
    fi
    if systemctl is-failed --quiet caddy; then
        start_caddy_if_failed
    else
        echo "Caddy is not running, so it was left stopped. It will use the cleaned configuration when it next starts."
    fi
}

reload_caddy_on_resume() {
    [ "${MARKER_EXISTED:-false}" = true ] || return 0
    if ! systemctl is-active --quiet caddy; then
        start_caddy_if_failed
        return 0
    fi
    if ! systemctl reload caddy; then
        echo "Error: Caddy reload failed while resuming cleanup of ${CADDY_CONFIG_PATH:-$CADDY_CONFIG_DIR}."
        return 1
    fi
}

remove_dashboard_caddy_integration() {
    local config_dir staged_caddyfile backup_caddyfile backup_app_config had_app_config=false import_counts import_count managed_import_count validate_output
    local leftover_only=false global_block block_end

    if { [ -e "$CADDY_APP_CONFIG" ] || [ -L "$CADDY_APP_CONFIG" ]; } && ! is_owned_caddy_app_config; then
        echo "Error: dashboard Caddy proxy config is not a root-owned marked regular file; refusing to remove it."
        return 1
    fi
    if [ ! -e "$CADDY_APP_CONFIG" ] && ! command -v caddy &>/dev/null; then
        reload_caddy_on_resume
        return $?
    fi
    if ! inspect_caddy_for_cleanup; then
        return 1
    fi
    import_counts=$(count_caddy_imports "$CADDY_CONFIG_PATH") || return 1
    read -r import_count managed_import_count <<< "$import_counts"
    if [ "$import_count" -ne "$managed_import_count" ]; then
        echo "Error: Caddyfile contains an unowned dashboard import; refusing cleanup."
        return 1
    fi
    global_block=$(dashboard_caddy_global_block "$CADDY_CONFIG_PATH") || return 1
    if [ "$managed_import_count" -eq 0 ] && [ ! -e "$CADDY_APP_CONFIG" ]; then
        leftover_only=true
        case "$global_block" in
            absent) reload_caddy_on_resume; return $? ;;
            changed)
                echo "Caddy's global options block added by the dashboard was kept because it has been changed."
                reload_caddy_on_resume; return $?
                ;;
            shared)
                echo "Caddy's global options block added by the dashboard was kept because other Caddy configuration remains."
                reload_caddy_on_resume; return $?
                ;;
        esac
    fi

    config_dir=$(dirname "$CADDY_CONFIG_PATH")
    staged_caddyfile=$(mktemp "$config_dir/.simple-network-dashboard-uninstall.XXXXXX") || return 1
    backup_caddyfile=$(mktemp "$config_dir/.simple-network-dashboard-uninstall-backup.XXXXXX") || {
        rm -f -- "$staged_caddyfile"
        return 1
    }
    backup_app_config=$(mktemp "$config_dir/.simple-network-dashboard-proxy-backup.XXXXXX") || {
        rm -f -- "$staged_caddyfile" "$backup_caddyfile"
        return 1
    }
    trap 'rm -f -- "$staged_caddyfile" "$backup_caddyfile" "$backup_app_config"' RETURN
    awk -v comment="$CADDY_IMPORT_COMMENT" -v import_line="$CADDY_IMPORT_LINE" -v BINMODE=3 '
        $0 == comment { pending=1; next }
        pending && $0 == import_line { pending=0; next }
        pending { print comment; pending=0 }
        $0 != import_line { print }
        END { if (pending) print comment }
    ' "$CADDY_CONFIG_PATH" > "$staged_caddyfile" || return 1
    if [ "$global_block" = changed ]; then
        echo "Caddy's global options block added by the dashboard was kept because it has been changed."
    elif [ "$global_block" != absent ]; then
        # Check ownership before and after removing the import, so cleanup
        # cannot turn an edited block into an apparently dashboard-owned one.
        global_block=$(dashboard_caddy_global_block "$staged_caddyfile") || return 1
        if [ "$global_block" = shared ]; then
            echo "Caddy's global options block added by the dashboard was kept because other Caddy configuration remains."
        elif [[ ! "$global_block" =~ ^[0-9]+$ ]]; then
            echo "Caddy's global options block added by the dashboard was kept because it has been changed."
        else
            block_end=$((global_block + 3))
            sed -b -i -e "${global_block},${block_end}d" \
                -e "$((block_end + 1)){ /^[ \t]*$/d; }" "$staged_caddyfile" || return 1
            global_block=removed
        fi
    fi
    if [ "$leftover_only" = true ] && [ "$global_block" != removed ]; then
        reload_caddy_on_resume; return $?
    fi
    # Caddy's output is shown only when the check fails. On success it is
    # routine log chatter, plus a "not formatted" warning about the temporary
    # staged copy that the user has no reason to act on.
    if ! validate_output=$("$CADDY_BINARY" validate --config "$staged_caddyfile" --adapter caddyfile 2>&1); then
        printf '%s\n' "$validate_output"
        echo "Error: remaining Caddy configuration is invalid; no dashboard proxy configuration was removed."
        return 1
    fi

    cp -- "$CADDY_CONFIG_PATH" "$backup_caddyfile" || return 1
    if [ -f "$CADDY_APP_CONFIG" ]; then
        had_app_config=true
    fi
    # Publish the cleaned Caddyfile, which is flushed to disk, before moving the
    # proxy config it used to import. A power cut between the two then leaves
    # an unused file, never an import of a missing one that stops Caddy.
    if ! publish_caddyfile "$staged_caddyfile" \
        || { [ "$had_app_config" = true ] && ! mv -- "$CADDY_APP_CONFIG" "$backup_app_config"; }; then
        echo "Error: Caddy cleanup publication failed; restoring the dashboard proxy configuration."
        if ! publish_caddyfile "$backup_caddyfile"; then
            echo "Error: previous Caddyfile could not be restored."
            trap 'rm -f -- "$staged_caddyfile" "$backup_app_config"' RETURN
            echo "Caddy backup files were kept at: $backup_caddyfile"
        fi
        return 1
    fi
    if ! apply_cleaned_caddy_config; then
        echo "Error: Caddy reload failed; restoring the dashboard proxy configuration."
        # Put the proxy config back before the Caddyfile that imports it.
        if [ "$had_app_config" = true ] && ! mv -- "$backup_app_config" "$CADDY_APP_CONFIG"; then
            echo "Error: dashboard proxy config could not be restored, so the cleaned Caddyfile was left in place."
            trap 'rm -f -- "$staged_caddyfile"' RETURN
            echo "Caddy backup files were kept at: $backup_caddyfile and $backup_app_config"
        elif ! publish_caddyfile "$backup_caddyfile"; then
            echo "Error: previous Caddyfile could not be restored."
            trap 'rm -f -- "$staged_caddyfile" "$backup_app_config"' RETURN
            echo "Caddy backup files were kept at: $backup_caddyfile"
        fi
        systemctl reload caddy || echo "Error: rollback reload of Caddy also failed."
        return 1
    fi
    rm -f -- "$backup_app_config"
}

remove_abandoned_caddy_temp_files() {
    local config_dir names name path

    CADDY_TEMP_DIR=""
    if [ -n "$CADDY_CONFIG_PATH" ]; then
        if ! config_dir=$(dirname -- "$CADDY_CONFIG_PATH"); then
            echo "Warning: could not determine the folder for $CADDY_CONFIG_PATH."
            return 0
        fi
    else
        config_dir="$CADDY_CONFIG_DIR"
        if [ -L "$config_dir" ]; then
            echo "Warning: Caddy temporary file cleanup refused the symbolic link $config_dir."
            return 0
        fi
    fi
    if [[ "$config_dir" != /* ]]; then
        echo "Warning: Caddy temporary file cleanup requires an absolute folder path: $config_dir"
        return 0
    fi
    if [ ! -e "$config_dir" ] && [ ! -L "$config_dir" ]; then
        return 0
    fi
    # Only exact working copy names are safe to remove. Keep backup copies.
    if [ ! -d "$config_dir" ] || ! names=$(LC_ALL=C find -H "$config_dir" \
        -regextype posix-extended -mindepth 1 -maxdepth 1 -type f \
        -regex '.*/\.simple-network-dashboard-(uninstall|Caddyfile-publish|Caddyfile|Caddyfile-base|proxy|validation|global)\.[A-Za-z0-9]{6}' \
        -printf '%f\n' 2>/dev/null); then
        echo "Warning: could not list Caddy temporary files in $config_dir."
        return 0
    fi
    CADDY_TEMP_DIR="$config_dir"
    [ -n "$names" ] || return 0
    while IFS= builtin read -r name; do
        path="${config_dir%/}/$name"
        if [ -n "$name" ] && [ -f "$path" ] && [ ! -L "$path" ]; then
            if rm -- "$path"; then
                printf 'Removed abandoned Caddy temporary file: %s\n' "$path"
            else
                printf 'Warning: could not remove Caddy temporary file: %s\n' "$path"
            fi
        fi
    done <<< "$names"
    return 0
}

report_kept_caddy_backups() {
    local names name

    [ -n "$CADDY_TEMP_DIR" ] && [ -d "$CADDY_TEMP_DIR" ] || return 0
    if ! names=$(LC_ALL=C find -H "$CADDY_TEMP_DIR" \
        -regextype posix-extended -mindepth 1 -maxdepth 1 -type f \
        -regex '.*/\.simple-network-dashboard-(uninstall-backup|Caddyfile-backup|proxy-backup)\.[A-Za-z0-9]{6}' \
        -printf '%f\n' 2>/dev/null); then
        echo "Warning: could not list Caddy backup files in $CADDY_TEMP_DIR."
        return 0
    fi
    [ -n "$names" ] || return 0
    echo "These Caddy backup copies were left by an earlier interrupted or failed run and can be deleted if they are no longer needed."
    while IFS= builtin read -r name; do
        printf '%s/%s\n' "${CADDY_TEMP_DIR%/}" "$name"
    done <<< "$names"
    return 0
}

parse_uninstall_flags() {
    AUTO_YES=false
    REMOVE_CADDY_REQUESTED=false

    local flag
    for flag in "$@"; do
        case "$flag" in
            --yes) AUTO_YES=true ;;
            --remove-caddy) REMOVE_CADDY_REQUESTED=true ;;
            *) : ;;
        esac
    done
}

resolve_caddy_removal_eligibility() {
    CADDY_REMOVAL_ELIGIBLE=false
    if [ "${CADDY_INSTALL_STATE_READ_SUCCEEDED:-false}" = true ] \
        && [ "${RECORDED_DASHBOARD_INSTALLED_CADDY:-}" = true ]; then
        CADDY_REMOVAL_ELIGIBLE=true
    fi
}

resolve_caddy_removal_intent() {
    local remove_caddy_answer

    CADDY_INTENT=keep
    if [ "$CADDY_REMOVAL_ELIGIBLE" != true ]; then
        if [ "$REMOVE_CADDY_REQUESTED" = true ] || [ "${RECORDED_CADDY_INTENT:-keep}" = remove ]; then
            echo "Caddy will be kept because there is no record that this dashboard installed it."
        fi
        return 0
    fi

    if [ "$REMOVE_CADDY_REQUESTED" = true ] || [ "${RECORDED_CADDY_INTENT:-keep}" = remove ]; then
        CADDY_INTENT=remove
    elif [ "${MARKER_EXISTED:-false}" = false ] && [ "$AUTO_YES" = false ]; then
        # A closed or non-interactive input stream defaults to keeping Caddy.
        if ! read -r -p "This dashboard installed the Caddy web server. Remove Caddy and its certificate store too? It will be kept if anything else still uses it. [y/N] " remove_caddy_answer; then
            remove_caddy_answer="n"
        fi
        remove_caddy_answer="${remove_caddy_answer:-n}"
        if [[ "$remove_caddy_answer" =~ ^[Yy]$ ]]; then
            CADDY_INTENT=remove
        fi
    fi
}

read_caddy_package_state() {
    local package_state query_status=0

    CADDY_PACKAGE_STATE=unknown
    package_state=$(dpkg-query -W -f='${db:Status-Status} ${db:Status-Eflag}' caddy 2>/dev/null) || query_status=$?
    if [ "$query_status" -eq 1 ]; then
        CADDY_PACKAGE_STATE=absent
        return 0
    elif [ "$query_status" -ne 0 ]; then
        return 0
    fi

    case "$package_state" in
        *" ok"|*" reinstreq") ;;
        *) return 0 ;;
    esac
    case "${package_state% *}" in
        not-installed) CADDY_PACKAGE_STATE=absent ;;
        installed)
            if [ "$package_state" = "installed ok" ] && [ -x /usr/bin/caddy ]; then
                CADDY_PACKAGE_STATE=installed
            else
                CADDY_PACKAGE_STATE=partial
            fi
            ;;
        config-files|half-installed|half-configured|unpacked|triggers-awaited|triggers-pending)
            CADDY_PACKAGE_STATE=partial
            ;;
    esac
}

caddy_config_is_safe_to_remove() {
    local import_counts import_count managed_import_count

    CADDY_KEEP_REASON=""
    if [ "$CADDY_REMOVAL_ELIGIBLE" != true ] || [ "$CADDY_INTENT" != remove ]; then
        return 1
    fi
    if ! inspect_caddy_for_cleanup; then
        CADDY_KEEP_REASON="Caddy was kept because it is not a supported Caddyfile-managed service."
        echo "$CADDY_KEEP_REASON"
        return 1
    fi
    if [ ! -r "$CADDY_CONFIG_PATH" ]; then
        CADDY_KEEP_REASON="Caddy was kept because its Caddyfile could not be read."
        echo "$CADDY_KEEP_REASON"
        return 1
    fi
    import_counts=$(count_caddy_imports "$CADDY_CONFIG_PATH") || {
        CADDY_KEEP_REASON="Caddy was kept because its Caddyfile could not be read."
        echo "$CADDY_KEEP_REASON"
        return 1
    }
    read -r import_count managed_import_count <<< "$import_counts"
    if [[ ! "$import_count" =~ ^[0-9]+$ ]] || [[ ! "$managed_import_count" =~ ^[0-9]+$ ]]; then
        CADDY_KEEP_REASON="Caddy was kept because its Caddyfile could not be read."
        echo "$CADDY_KEEP_REASON"
        return 1
    fi
    if [ "$import_count" -ne 0 ] \
        || ! awk '/^[[:space:]]*$/ { next } /^[[:space:]]*#/ { next } { exit 1 }' "$CADDY_CONFIG_PATH"; then
        CADDY_KEEP_REASON="Caddy was kept because other sites still use it."
        echo "$CADDY_KEEP_REASON"
        return 1
    fi
}

caddy_owned_dir_is_safe() {
    # An already-absent path is safe (a package hook may have removed it).
    # Existing paths must be real directories at the expected absolute path.
    local path="$1" expected="$2" label="$3"

    if [ ! -e "$path" ] && [ ! -L "$path" ]; then
        return 0
    fi
    if [ "$path" != "$expected" ] || [ -L "$path" ] || [ ! -d "$path" ]; then
        echo "Error: the Caddy ${label} path ${path} was unsafe or not a real directory; it was left in place."
        return 1
    fi
}

remove_caddy_owned_dir() {
    local path="$1" expected="$2" label="$3"

    if [ ! -e "$path" ] && [ ! -L "$path" ]; then
        return 0
    fi
    caddy_owned_dir_is_safe "$path" "$expected" "$label" || return 1
    if ! rm -rf -- "$path"; then
        echo "Error: the Caddy ${label} at ${path} could not be removed."
        return 1
    fi
}

remove_dashboard_caddy() {
    local failures="" purge_status

    CADDY_REMOVAL_STATUS=failed

    caddy_owned_dir_is_safe "$CADDY_HOME" "/var/lib/caddy" "certificate store" || return 1
    caddy_owned_dir_is_safe "$CADDY_CONFIG_DIR" "/etc/caddy" "config directory" || return 1

    if systemctl is-active --quiet caddy 2>/dev/null; then
        systemctl stop caddy || echo "Error: could not stop the Caddy service before removal."
    fi
    if systemctl is-enabled --quiet caddy 2>/dev/null; then
        systemctl disable caddy --quiet || echo "Error: could not disable the Caddy service before removal."
    fi

    # Purge, not plain remove: the package's own removal script masks
    # caddy.service and caddy-api.service on a plain remove, and a later
    # install.sh refuses a masked service with no Caddy binary. The purge script
    # clears those masks and deletes the caddy service account, /var/lib/caddy,
    # /var/log/caddy, and /etc/caddy. Reinstalling Caddy recreates the account.
    # The directory removals below are a backstop for anything purge left.
    # The purge script's userdel reports that the caddy account never had a
    # mail spool; that one harmless notice is filtered out. apt relays package
    # script output through a pseudo-terminal, so the line ends in a carriage
    # return.
    apt-get -o DPkg::Lock::Timeout="$APT_LOCK_WAIT_SECONDS" purge -y caddy 2>&1 \
        | { grep -v -E '^userdel: caddy mail spool \(.*\) not found[[:space:]]*$' || true; }
    purge_status=${PIPESTATUS[0]}
    if [ "$purge_status" -ne 0 ]; then
        echo "Error: Caddy cleanup incomplete: the Caddy package was not removed; its certificate store at $CADDY_HOME and Caddy apt source files ($CADDY_APT_SOURCE, $CADDY_APT_KEYRING) were left in place."
        if dpkg_was_interrupted; then
            DPKG_INTERRUPTED=true
            echo "The package system was interrupted, so apt cannot remove packages until it is repaired with: sudo dpkg --configure -a"
        fi
        return 1
    fi

    remove_caddy_owned_dir "$CADDY_HOME" "/var/lib/caddy" "certificate store" \
        || failures="${failures:+$failures, }certificate store"
    remove_caddy_owned_dir "$CADDY_CONFIG_DIR" "/etc/caddy" "config directory" \
        || failures="${failures:+$failures, }config directory"

    # rm -f treats an already-absent file as success.
    if ! rm -f -- "$CADDY_APT_SOURCE" "$CADDY_APT_KEYRING"; then
        echo "Error: one or more Caddy apt source files could not be removed: $CADDY_APT_SOURCE $CADDY_APT_KEYRING"
        failures="${failures:+$failures, }apt source files"
    fi

    if [ -n "$failures" ]; then
        # The package is gone, so a rerun has no Caddy to recognise; the error
        # names what is left for the administrator to remove.
        CADDY_REMOVAL_STATUS=incomplete
        echo "Error: Caddy cleanup incomplete: the Caddy package was removed, but these were left in place: ${failures}."
        return 1
    fi

    CADDY_REMOVAL_STATUS=removed
    echo "Caddy, its certificate store, and its caddy service account were removed."
}

remove_dashboard_ufw_rules() {
    local numbered rule_numbers

    command -v ufw &>/dev/null || return 0
    # Read the rules on their own first: a failed lookup must be reported as
    # a failure, not read as "no dashboard rules to remove".
    if ! numbered=$(ufw status numbered 2>/dev/null); then
        echo "Error: could not read the firewall rules to find the dashboard HTTPS rule."
        return 1
    fi
    rule_numbers=$(awk -v comment="$UFW_COMMENT" '
        $0 ~ ("# " comment "[[:space:]]*$") { line=$0; sub(/^[[:space:]]*\[/, "", line); sub(/\].*/, "", line); gsub(/^[[:space:]]+|[[:space:]]+$/, "", line); print line }
    ' <<< "$numbered" | sort -rn) || return 1
    while IFS= read -r rule; do
        [ -n "$rule" ] || continue
        if ! ufw --force delete "$rule"; then
            echo "Error: could not delete firewall rule ${rule}, the dashboard HTTPS rule."
            return 1
        fi
    done <<< "$rule_numbers"
}

# Printed as the uninstaller exits, on any path, once firewall cleanup failed.
report_ufw_cleanup_failure() {
    echo ""
    echo "Warning: the dashboard HTTPS firewall rule may still be open."
    echo "The uninstaller could not read or delete the firewall rules. To finish by hand:"
    echo "  sudo ufw status numbered"
    echo "  sudo ufw delete <number>   (for each rule labelled \"${UFW_COMMENT}\")"
}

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
    if ! id snd &>/dev/null || ! group_entry=$(getent group snd); then
        return 1
    fi
    CURRENT_SND_UID=$(id -u snd)
    CURRENT_SND_PRIMARY_GID=$(id -g snd)
    CURRENT_SND_GROUP_GID=$(printf '%s\n' "$group_entry" | awk -F: 'NF >= 3 { print $3; exit }')
    [[ "$CURRENT_SND_UID" =~ ^[0-9]+$ ]] \
        && [[ "$CURRENT_SND_PRIMARY_GID" =~ ^[0-9]+$ ]] \
        && [[ "$CURRENT_SND_GROUP_GID" =~ ^[0-9]+$ ]]
}

classify_uninstall_account_state() {
    REMOVE_SND_IDENTITIES=false
    RETAIN_SND_REASON=""
    CADDY_INSTALL_STATE_READ_SUCCEEDED=false

    if [ ! -e "$INSTALL_STATE" ] && [ ! -L "$INSTALL_STATE" ]; then
        RETAIN_SND_REASON="the ownership record is absent"
    else
        if ! read_install_state; then
            RETAIN_SND_REASON="the ownership record is ${INSTALL_STATE_ERROR}"
        else
            CADDY_INSTALL_STATE_READ_SUCCEEDED=true
            if ! read_current_snd_ids; then
                RETAIN_SND_REASON="the snd user or group is missing or has invalid IDs"
            elif [ "$CURRENT_SND_UID" != "$RECORDED_SND_UID" ] \
                || [ "$CURRENT_SND_PRIMARY_GID" != "$RECORDED_SND_GID" ] \
                || [ "$CURRENT_SND_GROUP_GID" != "$RECORDED_SND_GID" ]; then
                RETAIN_SND_REASON="the current snd IDs do not match the ownership record"
            else
                REMOVE_SND_IDENTITIES=true
            fi
        fi
    fi
}

remove_install_state() {
    if [ -f "$INSTALL_STATE" ] || [ -L "$INSTALL_STATE" ]; then
        rm -f "$INSTALL_STATE" || return 1
    fi
}

remove_snd_identities_if_verified() {
    SND_IDENTITIES_REMOVED=false
    classify_uninstall_account_state
    local group_entry group_status=0 user_status=0
    if [ "$REMOVE_SND_IDENTITIES" != true ]; then
        if [ "${ACCOUNT_DELETION:-pending}" != started ] \
            || { [ ! -e "$INSTALL_STATE" ] && [ ! -L "$INSTALL_STATE" ]; }; then
            echo "Retaining snd user and group because ${RETAIN_SND_REASON}."
            return 0
        fi
        getent passwd snd >/dev/null || user_status=$?
        if [ "$CADDY_INSTALL_STATE_READ_SUCCEEDED" != true ] || [ "$user_status" -ne 2 ] || id snd &>/dev/null; then
            echo "Error: cannot resume snd account cleanup because ${RETAIN_SND_REASON}. Record retained at $INSTALL_STATE."
            return 1
        fi
    else
        if ! write_uninstall_marker "${RECORDED_CADDY_INTENT:-keep}" started; then
            echo "Error: could not mark snd account deletion as started at $UNINSTALL_MARKER. The snd identities were not removed."
            return 1
        fi
        ACCOUNT_DELETION=started
        # No -r: the account was created with --no-create-home. userdel may
        # remove the group too. Filter only its notice about remaining members.
        if ! userdel snd 2> >(grep -v -F 'not removed because it has other members' >&2); then
            echo "Error: could not remove the verified snd user; the installation record was retained at $INSTALL_STATE."
            return 1
        fi
    fi
    group_entry=$(getent group snd) || group_status=$?
    if [ "$group_status" -eq 0 ]; then
        if [ "$(printf '%s\n' "$group_entry" | awk -F: 'NF >= 3 { print $3; exit }')" != "$RECORDED_SND_GID" ]; then
            echo "Error: the snd group GID does not match the ownership record at $INSTALL_STATE. The group and record were retained."
            return 1
        fi
        if ! groupdel snd; then
            echo "Error: snd user was removed but the snd group remains; the installation record was retained at $INSTALL_STATE."
            return 1
        fi
    elif [ "$group_status" -ne 2 ]; then
        echo "Error: could not check the remaining snd group; the installation record was retained at $INSTALL_STATE."
        return 1
    fi
    # The account files are in /etc.
    if ! flush_filesystem /etc; then
        echo "Error: could not flush snd account deletion. The record was retained at $INSTALL_STATE."
        return 1
    fi
    # Keep the provenance record until any Caddy leftovers have been cleared.
    # On a rerun, the started marker allows the already-deleted identities.
    if [ "${CADDY_REMOVAL_STATUS:-}" = incomplete ]; then
        echo "The installation record at $INSTALL_STATE was retained until Caddy cleanup finishes."
    elif ! remove_install_state; then
        echo "Error: snd identities were removed but the installation record could not be safely removed: $INSTALL_STATE."
        return 1
    fi
    SND_IDENTITIES_REMOVED=true
}

is_private_config_file() {
    [ -f "$1" ] && [ ! -L "$1" ]
}

has_private_config() {
    is_private_config_file "$DATA_DIR/devices.json" \
        || is_private_config_file "$DATA_DIR/known_hosts"
}

create_private_backup_dir() {
    if [ -z "${BACKUP_OWNER:-}" ] || [ -z "${BACKUP_GROUP:-}" ]; then
        echo "Error: could not determine the sudo user's backup ownership."
        return 1
    fi
    if ! mkdir -m 0700 -- "$BACKUP_DIR"; then
        echo "Error: could not create private backup directory: $BACKUP_DIR"
        return 1
    fi
}

backup_private_config_file() {
    local source_file="$1"
    local backup_file="$BACKUP_DIR/${source_file##*/}"

    if ! is_private_config_file "$source_file"; then
        echo "Error: private configuration is not a regular file: $source_file"
        return 1
    fi
    # The subshell's restrictive umask keeps the root-created copy private
    # until ownership is transferred to the sudo user below.
    if ! (umask 077; runuser -u snd -- cat -- "$source_file" > "$backup_file"); then
        echo "Error: could not copy private configuration: $source_file"
        return 1
    fi
    if ! is_private_config_file "$backup_file"; then
        echo "Error: backup copy is not a regular file: $backup_file"
        rm -f -- "$backup_file"
        return 1
    fi
    if ! chmod 0600 -- "$backup_file"; then
        echo "Error: could not set private backup file permissions: $backup_file"
        return 1
    fi
    if ! chown --no-dereference -- "$BACKUP_OWNER:$BACKUP_GROUP" "$backup_file"; then
        echo "Error: could not set backup file ownership: $backup_file"
        return 1
    fi
}

backup_private_config() {
    if is_private_config_file "$DATA_DIR/devices.json"; then
        backup_private_config_file "$DATA_DIR/devices.json" || return 1
    fi
    if is_private_config_file "$DATA_DIR/known_hosts"; then
        backup_private_config_file "$DATA_DIR/known_hosts" || return 1
    fi
}

finalize_private_backup_dir() {
    if ! chown -- "$BACKUP_OWNER:$BACKUP_GROUP" "$BACKUP_DIR"; then
        echo "Error: could not set backup directory ownership: $BACKUP_DIR"
        return 1
    fi
}

require_root() {
    if [ "$EUID" -ne 0 ]; then
        echo "Run with sudo: sudo bash uninstall.sh"
        return 1
    fi
}

is_owned_reset_command() {
    local metadata

    [ -f "$RESET_COMMAND" ] && [ ! -L "$RESET_COMMAND" ] || return 1
    [ -f "$APP_DIR/snd-reset-password" ] && [ ! -L "$APP_DIR/snd-reset-password" ] || return 1
    metadata=$(stat -c '%u:%g:%a' "$RESET_COMMAND") || return 1
    [ "$metadata" = "0:0:755" ] || return 1
    [ "$(sed -n '2p' "$RESET_COMMAND")" = "$RESET_COMMAND_MARKER" ] \
        && cmp -s -- "$RESET_COMMAND" "$APP_DIR/snd-reset-password"
}

remove_owned_reset_command() {
    if [ ! -e "$RESET_COMMAND" ] && [ ! -L "$RESET_COMMAND" ]; then
        return 0
    fi
    if ! is_owned_reset_command; then
        echo "Retaining $RESET_COMMAND because it is not the verified dashboard-owned reset command."
        return 0
    fi
    rm -- "$RESET_COMMAND"
}

# An unfinished update can leave a saved copy of the old version beside the
# application folder, which the next install uses to put the old version
# back. Once removal is confirmed, uninstall renames it to the discard path
# in one step, so a cut-off uninstall never leaves the installer a folder to
# restore from. Both are root-owned directories; a symbolic link or other file
# at either path is never followed or deleted.
rollback_dir_path() {
    printf '%s\n' "${APP_DIR}.rollback"
}

discarded_rollback_dir_path() {
    printf '%s\n' "${APP_DIR}.rollback.discard"
}

path_is_absent_or_real_dir() {
    if [ ! -e "$1" ] && [ ! -L "$1" ]; then
        return 0
    fi
    [ -d "$1" ] && [ ! -L "$1" ]
}

rollback_folder_is_safe_to_remove() {
    path_is_absent_or_real_dir "$(rollback_dir_path)" \
        && path_is_absent_or_real_dir "$(discarded_rollback_dir_path)"
}

# Called after the removal is confirmed and before anything is removed.
detach_rollback_folder() {
    local rollback_dir discard_dir

    if [ -z "${APP_DIR:-}" ] || [ "$APP_DIR" = "/" ]; then
        return 1
    fi
    rollback_dir=$(rollback_dir_path)
    discard_dir=$(discarded_rollback_dir_path)
    if [ ! -d "$rollback_dir" ] || [ -L "$rollback_dir" ]; then
        # An earlier run may have renamed the folder and then failed to flush it.
        if [ -d "$discard_dir" ] && [ ! -L "$discard_dir" ]; then
            flush_filesystem "$discard_dir" || return 1
        fi
        return 0
    fi
    # A copy discarded by an earlier, cut-off run is older than this one.
    if [ -d "$discard_dir" ] && [ ! -L "$discard_dir" ]; then
        rm -rf -- "$discard_dir" || return 1
    fi
    mv -T -- "$rollback_dir" "$discard_dir" || return 1
    flush_filesystem "$discard_dir" || return 1
    echo "Cancelled the unfinished update's recovery. Its saved copy of the previous version is at $discard_dir until removal finishes."
}

remove_rollback_folder() {
    local path

    if [ -z "${APP_DIR:-}" ] || [ "$APP_DIR" = "/" ]; then
        return 1
    fi
    for path in "$(rollback_dir_path)" "$(discarded_rollback_dir_path)"; do
        if [ -d "$path" ] && [ ! -L "$path" ]; then
            rm -rf -- "$path" || return 1
            echo "Removed the leftover update rollback folder: $path"
        fi
    done
}

# A discarded copy comes from an unfinished update this uninstaller cancelled,
# or from an installer cleanup that was cut off. A stopped uninstall cannot tell
# which, so it says where the copy is and what the application folder may hold.
report_discarded_rollback_folder() {
    local discard_dir

    discard_dir=$(discarded_rollback_dir_path)
    if [ -d "$discard_dir" ] && [ ! -L "$discard_dir" ]; then
        echo "If the last update did not finish, the application folder may hold a half-finished update."
        echo "The previous version's saved copy, or what is left of it, is at $discard_dir. The uninstall is not finished."
        echo "Fix the problem above and run the uninstaller again to remove the saved copy: sudo bash uninstall.sh --yes"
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
if ! require_root; then
    report_unfinished_uninstall
    return 1
fi

# A run that is still going is not an unfinished uninstall, so no report here.
if ! take_setup_lock; then
    exit 1
fi

parse_uninstall_flags "$@"
MARKER_EXISTED=false
RECORDED_CADDY_INTENT=keep
ACCOUNT_DELETION=pending
CADDY_REMOVAL_STATUS=""
if [ -e "$UNINSTALL_MARKER" ] || [ -L "$UNINSTALL_MARKER" ]; then
    MARKER_EXISTED=true
    if ! read_uninstall_marker; then
        echo "Error: unsafe, malformed or unreadable uninstall marker: $UNINSTALL_MARKER. Nothing was removed."
        echo "Inspect and repair the marker before retrying: sudo ls -l -- \"$UNINSTALL_MARKER\""
        report_unfinished_uninstall
        exit 1
    fi
fi

INSTALL_USER="${SUDO_USER:-$(logname 2>/dev/null || id -un)}"
BACKUP_OWNER="$INSTALL_USER"
BACKUP_GROUP=$(id -gn "$BACKUP_OWNER") || {
    echo "Error: could not determine the sudo user's backup group."
    report_unfinished_uninstall
    exit 1
}

# Decide account deletion before any removal mutation.
classify_uninstall_account_state

# Resolve the optional Caddy removal before the summary.
resolve_caddy_removal_eligibility
resolve_caddy_removal_intent
CADDY_PARTLY_REMOVED=false
if [ "$CADDY_REMOVAL_ELIGIBLE" = true ]; then
    read_caddy_package_state
    if [ "$CADDY_PACKAGE_STATE" = partial ] || [ "$CADDY_PACKAGE_STATE" = unknown ]; then
        CADDY_PARTLY_REMOVED=true
    fi
fi

# Checked before the summary so an unsafe path stops the run before anything
# is removed.
if ! rollback_folder_is_safe_to_remove; then
    echo "Error: ${APP_DIR}.rollback or ${APP_DIR}.rollback.discard is not a normal folder, so it was not touched. Nothing was removed."
    echo "Inspect it, remove it yourself, and run the uninstaller again."
    report_unfinished_uninstall
    exit 1
fi

# Check Caddy before creating a backup so an unavailable or unsupported
# service does not leave repeated backups while the administrator repairs it.
if { [ -e "$CADDY_APP_CONFIG" ] || [ -L "$CADDY_APP_CONFIG" ] || command -v caddy &>/dev/null; } \
    && ! inspect_caddy_for_cleanup; then
    echo "Nothing was removed."
    case "$CADDY_INSPECT_FAILURE" in
        masked)
            echo "The Caddy service is masked, so it cannot start. To keep Caddy, unmask it and make sure it is running:"
            echo "  sudo systemctl unmask caddy"
            echo "  sudo systemctl enable --now caddy"
            echo "Then run the uninstaller again."
            ;;
        unchecked)
            echo "The uninstaller could not read the Caddy service from systemd. Check what is wrong with:"
            echo "  systemctl status caddy"
            echo "Fix the Caddy service, then run the uninstaller again."
            ;;
        unsupported)
            echo "Caddy is set up in a way the uninstaller cannot clean up, so reinstalling Caddy is unlikely to help."
            echo "The uninstaller supports a caddy systemd service that runs Caddy from a Caddyfile, for example:"
            echo "  caddy run --config /etc/caddy/Caddyfile --adapter caddyfile"
            echo "To keep Caddy and its other sites, point the caddy service back at a Caddyfile. Check for service overrides with: systemctl cat caddy"
            echo "Then reload and restart it:"
            echo "  sudo systemctl daemon-reload"
            echo "  sudo systemctl restart caddy"
            echo "Then run the uninstaller again."
            ;;
        *)
            echo "To keep Caddy, restore it and make sure it is running:"
            echo "  sudo apt-get install --reinstall caddy"
            echo "  sudo systemctl enable --now caddy"
            echo "Then run the uninstaller again."
            ;;
    esac
    if [ "$CADDY_REMOVAL_ELIGIBLE" = true ]; then
        if [ "$CADDY_PACKAGE_STATE" = unknown ]; then
            echo "The Caddy package state could not be read from dpkg; check it with: dpkg -s caddy"
        else
            echo "Or, if nothing else uses Caddy, remove it completely. This deletes /etc/caddy (including any other sites) and the certificates in /var/lib/caddy:"
            echo "  sudo apt-get purge caddy"
            if [ "$MARKER_EXISTED" = true ]; then
                echo "If purge leaves $CADDY_APP_CONFIG, remove that leftover file by hand before retrying."
                echo "  sudo rm -- \"$CADDY_APP_CONFIG\""
            fi
            echo "  sudo bash uninstall.sh --yes --remove-caddy"
        fi
    fi
    report_unfinished_uninstall
    exit 1
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

echo ""
echo "This will remove:"
echo "  - systemd service: $SERVICE_NAME"
echo "  - application directory: $APP_DIR (including venv)"
if [ -e "${APP_DIR}.rollback" ] || [ -L "${APP_DIR}.rollback" ]; then
    echo "  - leftover update rollback folder: ${APP_DIR}.rollback"
fi
if [ -e "${APP_DIR}.rollback.discard" ] || [ -L "${APP_DIR}.rollback.discard" ]; then
    echo "  - discarded rollback folder left by an earlier install or uninstall: ${APP_DIR}.rollback.discard"
fi
echo "  - private runtime data: $DATA_DIR"
echo "  - debug logs: $LOG_DIR"
if [ "$REMOVE_SND_IDENTITIES" = true ]; then
    echo "  - verified service account and group: snd"
elif [ "$ACCOUNT_DELETION" = started ] && [ "${CADDY_INSTALL_STATE_READ_SUCCEEDED:-false}" = true ]; then
    echo "  - service account and group: resume interrupted cleanup if remaining IDs match"
else
    echo "  - service account and group: retained because ${RETAIN_SND_REASON}"
fi
if [ "$CADDY_PARTLY_REMOVED" = true ] && [ "$CADDY_INTENT" = remove ]; then
    echo "  - partly removed Caddy web server: finished if it can be checked safely"
elif [ "$CADDY_PARTLY_REMOVED" = true ]; then
    echo "  - Caddy web server: partly removed; it stays that way until a rerun with --remove-caddy"
elif [ "$CADDY_REMOVAL_ELIGIBLE" = true ] && [ "$CADDY_INTENT" = remove ]; then
    echo "  - Caddy web server and certificate store: if nothing else still uses it"
else
    echo "  - Caddy web server: kept"
fi
echo ""

# ---------------------------------------------------------------------------
# Config backup
# ---------------------------------------------------------------------------

BACKUP_DIR=""
HAS_CONFIG=false

if has_private_config; then
    HAS_CONFIG=true
fi

if [ "$HAS_CONFIG" = true ]; then
    DO_BACKUP="y"
    if [ "$AUTO_YES" = false ]; then
        # A closed or non-interactive input stream defaults to backing up,
        # the safe choice, instead of letting set -e abort on the read.
        if ! read -r -p "Back up devices.json and known_hosts before removing? [Y/n] " DO_BACKUP; then
            DO_BACKUP="y"
        fi
        DO_BACKUP="${DO_BACKUP:-y}"
    fi

    if [[ "$DO_BACKUP" =~ ^[Yy]$ ]] || [ -z "$DO_BACKUP" ]; then
        TIMESTAMP=$(date +%Y%m%d-%H%M%S)

        # Determine backup destination
        if [ -n "$INSTALL_USER" ] && [ -d "/home/$INSTALL_USER" ]; then
            BACKUP_DIR="/home/$INSTALL_USER/snd-backup-$TIMESTAMP"
        else
            BACKUP_DIR="$(pwd)/snd-backup-$TIMESTAMP"
            echo "Note: could not determine user home directory; backing up to $BACKUP_DIR"
        fi

        if ! create_private_backup_dir \
            || ! backup_private_config \
            || ! finalize_private_backup_dir \
            || ! flush_filesystem "$BACKUP_DIR"; then
            echo "Error: configuration backup could not be completed safely. Nothing was removed."
            report_unfinished_uninstall
            exit 1
        fi

        echo "Config backed up to: $BACKUP_DIR"
        echo ""
    fi
fi

# ---------------------------------------------------------------------------
# Confirm removal
# ---------------------------------------------------------------------------

if [ "$AUTO_YES" = false ]; then
    # A closed or non-interactive input stream must fail loudly here rather
    # than let set -e abort silently before this confirmation is answered.
    if ! read -r -p "Remove Simple Network Dashboard now? [y/N] " CONFIRM; then
        echo "No confirmation received on a non-interactive input stream. Nothing was removed."
        echo "For an unattended removal, re-run with: sudo bash uninstall.sh --yes"
        report_unfinished_uninstall
        exit 1
    fi
    CONFIRM="${CONFIRM:-n}"
    if [[ ! "$CONFIRM" =~ ^[Yy]$ ]]; then
        echo "Aborted. Nothing was removed."
        report_unfinished_uninstall
        exit 0
    fi
fi

if [ "$CADDY_INTENT" = remove ]; then
    RECORDED_CADDY_INTENT=remove
fi
if ! write_uninstall_marker "$RECORDED_CADDY_INTENT" "$ACCOUNT_DELETION"; then
    echo "Error: could not write uninstall marker at $UNINSTALL_MARKER. Nothing was removed."
    if [ "$CADDY_INTENT" = remove ]; then
        echo "Check the state directory, then run sudo bash uninstall.sh --yes --remove-caddy from this release package folder."
    else
        echo "Check the state directory, then run sudo bash uninstall.sh --yes from this release package folder."
    fi
    report_unfinished_uninstall
    exit 1
fi

# Cancel an unfinished update's recovery before anything is removed, so the
# next install cannot put back what this uninstall has already taken away.
if ! detach_rollback_folder; then
    echo "Error: could not set aside ${APP_DIR}.rollback. Nothing was removed."
    echo "Inspect it with: ls -la -- \"${APP_DIR}.rollback\" \"${APP_DIR}.rollback.discard\""
    report_unfinished_uninstall
    exit 1
fi

# Remove only the dashboard-owned proxy integration and labelled firewall
# rules before application files are touched. A failed Caddy cleanup leaves
# the installation in place for an administrator to inspect and retry. A
# failed firewall cleanup does not: removal carries on, and the manual
# firewall steps are printed as the uninstaller exits, which is then non-zero.
if ! remove_dashboard_caddy_integration; then
    echo "Error: dashboard Caddy integration cleanup failed. Application files were not removed."
    report_discarded_rollback_folder
    report_unfinished_uninstall
    exit 1
fi
remove_abandoned_caddy_temp_files
UFW_CLEANUP_FAILED=false
if ! remove_dashboard_ufw_rules; then
    UFW_CLEANUP_FAILED=true
    echo "Warning: dashboard HTTPS firewall cleanup failed. Continuing with the removal; the steps to finish it by hand are shown at the end."
    trap report_ufw_cleanup_failure EXIT
fi

# ---------------------------------------------------------------------------
# Removal
# ---------------------------------------------------------------------------

echo "Removing Simple Network Dashboard..."

# Stop service
if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
    if ! systemctl stop "$SERVICE_NAME"; then
        echo "Error: could not stop $SERVICE_NAME. Check with: systemctl status $SERVICE_NAME"
        report_unfinished_uninstall
        exit 1
    fi
fi

# Disable service
if systemctl is-enabled --quiet "$SERVICE_NAME" 2>/dev/null; then
    if ! systemctl disable "$SERVICE_NAME" --quiet; then
        echo "Error: could not disable $SERVICE_NAME. Check with: systemctl status $SERVICE_NAME"
        report_unfinished_uninstall
        exit 1
    fi
fi

# Remove service file
if [ -f "/etc/systemd/system/$SERVICE_NAME.service" ]; then
    if ! rm "/etc/systemd/system/$SERVICE_NAME.service"; then
        echo "Error: could not remove /etc/systemd/system/$SERVICE_NAME.service."
        report_unfinished_uninstall
        exit 1
    fi
fi
if [ ! -e "/etc/systemd/system/$SERVICE_NAME.service" ] \
    && [ ! -L "/etc/systemd/system/$SERVICE_NAME.service" ]; then
    if ! systemctl daemon-reload; then
        echo "Error: systemd daemon-reload failed after removing /etc/systemd/system/$SERVICE_NAME.service."
        report_unfinished_uninstall
        exit 1
    fi
else
    echo "Error: /etc/systemd/system/$SERVICE_NAME.service remains. Inspect and remove it by hand before retrying."
    report_unfinished_uninstall
    exit 1
fi
systemctl reset-failed "$SERVICE_NAME" 2>/dev/null || true

# Remove app directory
if ! remove_owned_reset_command; then
    echo "Error: could not remove the verified dashboard password-reset command. Application files were not removed."
    report_discarded_rollback_folder
    report_unfinished_uninstall
    exit 1
fi

if [ -d "$APP_DIR" ]; then
    if ! rm -rf "$APP_DIR"; then
        echo "Error: could not remove $APP_DIR."
        report_unfinished_uninstall
        exit 1
    fi
fi
if ! remove_rollback_folder; then
    echo "Error: could not remove the leftover update rollback folder. Run the uninstaller again, or remove ${APP_DIR}.rollback.discard yourself."
    report_unfinished_uninstall
    exit 1
fi

# Remove private state only after the optional backup above completes.
if [ -d "$DATA_DIR" ]; then
    if ! rm -rf "$DATA_DIR"; then
        echo "Error: could not remove $DATA_DIR."
        report_unfinished_uninstall
        exit 1
    fi
fi
if [ -d "$LOG_DIR" ]; then
    if ! rm -rf "$LOG_DIR"; then
        echo "Error: could not remove $LOG_DIR."
        report_unfinished_uninstall
        exit 1
    fi
fi

CADDY_REMOVAL_STATUS=kept
if [ "$CADDY_REMOVAL_ELIGIBLE" = true ]; then
    if [ "$CADDY_PARTLY_REMOVED" = true ] && [ "$CADDY_INTENT" != remove ]; then
        CADDY_REMOVAL_STATUS=failed
        if [ "$CADDY_PACKAGE_STATE" = unknown ]; then
            echo "Error: could not read the Caddy package state from dpkg, so the record that this dashboard installed Caddy was kept."
        else
            echo "Error: Caddy is only partly removed, so it cannot be kept as it is. Run the uninstaller again with --remove-caddy to finish removing it."
        fi
    elif [ "$CADDY_INTENT" = remove ]; then
        case "$CADDY_PACKAGE_STATE" in
            unknown)
                CADDY_REMOVAL_STATUS=failed
                echo "Error: could not read the Caddy package state from dpkg, so Caddy was not removed."
                ;;
            absent)
                # The package is already gone, for example after a manual
                # purge. Only the dashboard's own apt source files are
                # removed here; Caddy folders are reported, never deleted
                # without the package's own checks.
                CADDY_REMOVAL_STATUS=absent
                if ! rm -f -- "$CADDY_APT_SOURCE" "$CADDY_APT_KEYRING"; then
                    CADDY_REMOVAL_STATUS=incomplete
                    echo "Error: one or more Caddy apt source files could not be removed: $CADDY_APT_SOURCE $CADDY_APT_KEYRING"
                fi
                for leftover in "$CADDY_HOME" "$CADDY_CONFIG_DIR"; do
                    if [ -e "$leftover" ] || [ -L "$leftover" ]; then
                        CADDY_REMOVAL_STATUS=incomplete
                        echo "Error: the Caddy package is no longer installed, but $leftover was left in place."
                    fi
                done
                ;;
            installed)
                if caddy_config_is_safe_to_remove; then
                    remove_dashboard_caddy || true
                fi
                ;;
            partial)
                # The usual "Caddy was kept" wording would be wrong here, so
                # the check runs quietly and its reason goes into one error.
                if caddy_config_is_safe_to_remove > /dev/null; then
                    remove_dashboard_caddy || true
                else
                    CADDY_REMOVAL_STATUS=failed
                    partial_reason="${CADDY_KEEP_REASON#Caddy was kept because }"
                    partial_reason="${partial_reason%.}"
                    echo "Error: Caddy is only partly removed and could not be checked safely (${partial_reason:-its configuration could not be inspected}), so nothing more was removed. Finish by hand with: sudo apt-get purge caddy"
                    echo "Then run: sudo bash uninstall.sh --yes --remove-caddy"
                fi
                ;;
        esac
    fi
fi

# A failed Caddy removal keeps the snd account and the installation record:
# the record is what shows this dashboard installed Caddy, so running the
# uninstaller again can finish the removal. Otherwise, re-check ownership at
# the point of account deletion, after prompts and removal.
SND_IDENTITIES_REMOVED=false
if [ "$CADDY_REMOVAL_STATUS" = failed ]; then
    RETAIN_SND_REASON="the Caddy removal did not finish"
    echo "Retaining snd user and group because ${RETAIN_SND_REASON}."
elif ! remove_snd_identities_if_verified; then
    echo ""
    echo "Application files were removed, but snd account cleanup was incomplete."
    report_unfinished_uninstall
    exit 1
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------

if [ "$CADDY_REMOVAL_STATUS" != failed ] && [ "$CADDY_REMOVAL_STATUS" != incomplete ]; then
    if ! flush_filesystem "$APP_DIR" "$DATA_DIR" "$LOG_DIR" "$RESET_COMMAND" "$INSTALL_STATE" \
        "/etc/systemd/system/$SERVICE_NAME.service" "$CADDY_HOME" "$CADDY_APT_SOURCE" \
        "$CADDY_APT_KEYRING" "$CADDY_APP_CONFIG" "${CADDY_CONFIG_PATH:-$CADDY_CONFIG_DIR}"; then
        echo "Error: could not flush the removal to disk."
        report_unfinished_uninstall
        exit 1
    fi
    if ! rm -f -- "$UNINSTALL_MARKER"; then
        echo "Error: could not clear the uninstall marker at $UNINSTALL_MARKER."
        report_unfinished_uninstall
        exit 1
    fi
    # Leave any unexpected state files in place.
    if ! rmdir "${UNINSTALL_MARKER%/*}" 2>/dev/null && [ -d "${UNINSTALL_MARKER%/*}" ]; then
        echo "The state directory remains at ${UNINSTALL_MARKER%/*}. Inspect its contents with: sudo ls -la -- \"${UNINSTALL_MARKER%/*}\""
    fi
    if ! flush_filesystem "$UNINSTALL_MARKER"; then
        echo "Error: everything was removed, but the disk could not confirm it."
        echo "If a later install says an uninstall is unfinished, run sudo bash uninstall.sh --yes."
        exit 1
    fi
fi

echo ""
echo "Simple Network Dashboard has been removed."
case "$CADDY_REMOVAL_STATUS" in
    removed)
        echo "Caddy, its certificate store at $CADDY_HOME, and its caddy service account were removed."
        ;;
    absent)
        echo "Caddy is no longer installed."
        ;;
    kept)
        if [ "$CADDY_REMOVAL_ELIGIBLE" != true ]; then
            echo "The Caddy package and persistent CA storage at $CADDY_HOME were preserved."
        elif [ "$CADDY_INTENT" = remove ]; then
            echo "${CADDY_KEEP_REASON:-Caddy was kept because its configuration could not be safely inspected.}"
        else
            echo "The Caddy package and persistent CA storage at $CADDY_HOME were preserved."
        fi
        ;;
    failed)
        echo "Caddy was not removed; see the error above. The snd account and the installation"
        echo "record were kept, so the uninstaller can finish removing Caddy."
        if [ "${DPKG_INTERRUPTED:-false}" = true ]; then
            echo "The package system was left interrupted. Repair it first with:"
            echo "  sudo dpkg --configure -a"
            echo "Then run the uninstaller again:"
        else
            echo "If another package manager was running, wait for it to finish. Then run the uninstaller again:"
        fi
        echo "  sudo bash uninstall.sh --yes --remove-caddy"
        ;;
    incomplete)
        echo "Caddy was removed, but some of its files were left in place; see the error above."
        for leftover in "$CADDY_HOME" "$CADDY_CONFIG_DIR" "$CADDY_APT_SOURCE" "$CADDY_APT_KEYRING"; do
            if [ -e "$leftover" ] || [ -L "$leftover" ]; then
                echo "Caddy leftover: $leftover"
            fi
        done
        echo "Remove them by hand."
        echo "Then run from this release package folder: sudo bash uninstall.sh --yes"
        ;;
esac
report_kept_caddy_backups
echo ""
if [ "$SND_IDENTITIES_REMOVED" = true ]; then
    echo "If your account was previously added to the snd group, that membership"
    echo "is now gone. Log out and back in to refresh your group state."
else
    echo "The snd identities were retained because ${RETAIN_SND_REASON}."
    echo "Any existing snd group membership remains in place."
fi
if [ -n "$BACKUP_DIR" ]; then
    echo ""
    echo "Config backup: $BACKUP_DIR"
fi
if [ "$CADDY_REMOVAL_STATUS" = failed ] || [ "$CADDY_REMOVAL_STATUS" = incomplete ]; then
    report_unfinished_uninstall
    exit 1
fi
if [ "$UFW_CLEANUP_FAILED" = true ]; then
    exit 1
fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    # Only a path found by inspecting Caddy may choose the cleanup folder,
    # never one inherited from the environment.
    CADDY_CONFIG_PATH=""
    main "$@"
fi
