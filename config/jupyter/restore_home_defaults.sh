#!/bin/bash
# restore_home_defaults.sh
# Restores default home directory files if they don't exist
# and migrates them when image defaults are newer.
# Called from jupyterlab_startup.sh

DEFAULTS_DIR="/opt/jovyan_defaults"
HOME_DIR="${HOME:-/home/jovyan}"

log_info() {
    echo "[restore_home_defaults] $1"
}

log_warn() {
    echo "[restore_home_defaults] WARN: $1" >&2
}

# Copy file with sudo fallback for permission-constrained homes.
copy_file_with_fallback() {
    local src="$1"
    local dest="$2"

    if cp -p "$src" "$dest" 2>/dev/null; then
        return 0
    fi

    # Fallback path for permission-constrained homes.
    if sudo -n true 2>/dev/null; then
        if sudo cp -p "$src" "$dest" 2>/dev/null; then
            if [ -n "$NB_UID" ] && [ -n "$NB_GID" ]; then
                sudo chown "$NB_UID:$NB_GID" "$dest" 2>/dev/null || true
            fi
            return 0
        fi
    fi

    return 1
}

# HOME itself may legitimately be a symlink supplied by the runtime.
destination_has_symlink_component() {
    local candidate="$1"
    local home_root="${HOME_DIR%/}"
    local parent

    if [ -z "$home_root" ]; then
        home_root="/"
    fi

    while [ "${candidate%/}" != "$home_root" ]; do
        if [ -L "$candidate" ]; then
            return 0
        fi
        parent="${candidate%/*}"
        if [ "$parent" = "$candidate" ]; then
            break
        fi
        candidate="${parent:-/}"
    done

    return 1
}

# Ensure a destination file exists and is updated when defaults are newer.
sync_file_from_defaults() {
    local src="$1"
    local dest="$2"
    local seed_only="${3:-0}"
    local dest_dir
    local action

    dest_dir="${dest%/*}"

    if destination_has_symlink_component "$dest"; then
        log_info "Preserving user-managed symbolic link path: $dest"
        return 0
    fi

    # Create parent directory if needed
    if [ ! -d "$dest_dir" ]; then
        mkdir -p "$dest_dir" 2>/dev/null || true
    fi

    # If the directory still doesn't exist, try with sudo (home mounts can have strict ownership)
    if [ ! -d "$dest_dir" ] && sudo -n true 2>/dev/null; then
        sudo mkdir -p "$dest_dir" 2>/dev/null || true
        if [ -n "$NB_UID" ] && [ -n "$NB_GID" ]; then
            sudo chown "$NB_UID:$NB_GID" "$dest_dir" 2>/dev/null || true
        fi
    fi

    action=""
    if [ ! -e "$dest" ]; then
        action="Restoring missing file"
    elif [ "$seed_only" != "1" ] && [ "$src" -nt "$dest" ]; then
        action="Migrating updated default"
    fi

    if [ -z "$action" ]; then
        return 0
    fi

    log_info "${action}: $dest"

    if copy_file_with_fallback "$src" "$dest"; then
        return 0
    fi

    log_warn "Failed to update $dest from $src"
    return 1
}

# Handle .bashrc append (special case - append content with marker detection)
handle_bashrc_append() {
    local append_file="${DEFAULTS_DIR}/.bashrc_append"
    local bashrc="${HOME_DIR}/.bashrc"
    local marker="# Neurodesk bashrc additions"

    if destination_has_symlink_component "$bashrc"; then
        log_info "Preserving user-managed symbolic link path: $bashrc"
        return 0
    fi

    if [ ! -f "$append_file" ]; then
        return 0
    fi

    if [ -e "$bashrc" ] && [ ! -f "$bashrc" ]; then
        log_warn "Not a regular file, skipping: $bashrc"
        return 0
    fi

    # Check if marker already exists in .bashrc
    if [ -f "$bashrc" ] && grep -q "$marker" "$bashrc"; then
        return 0
    fi

    log_info "Appending Neurodesk additions to .bashrc"

    # Create .bashrc if it doesn't exist
    if [ ! -f "$bashrc" ]; then
        if ! touch "$bashrc" 2>/dev/null; then
            if sudo -n true 2>/dev/null; then
                sudo touch "$bashrc" 2>/dev/null || true
                if [ -n "$NB_UID" ] && [ -n "$NB_GID" ]; then
                    sudo chown "$NB_UID:$NB_GID" "$bashrc" 2>/dev/null || true
                fi
            else
                log_warn "Cannot create $bashrc: permission denied."
                return 1
            fi
        fi
    fi

    # Append with marker, using sudo fallback for permission-constrained homes
    if { echo ""; echo "$marker"; cat "$append_file"; } >> "$bashrc" 2>/dev/null; then
        return 0
    fi

    if sudo -n true 2>/dev/null; then
        local tmp_append
        tmp_append="$(mktemp)" || return 1
        { echo ""; echo "$marker"; cat "$append_file"; } > "$tmp_append"
        # The current user owns tmp_append; only the destination write needs sudo.
        # shellcheck disable=SC2024
        if sudo tee -a "$bashrc" < "$tmp_append" >/dev/null 2>&1; then
            rm -f "$tmp_append"
            return 0
        fi
        rm -f "$tmp_append"
    fi

    log_warn "Failed to append Neurodesk additions to $bashrc"
    return 1
}

# Create empty directories if they don't exist
create_directories() {
    local dirs=(
        "${HOME_DIR}/.config/matplotlib-mpldir"
        "${HOME_DIR}/Desktop"
    )

    for dir in "${dirs[@]}"; do
        if [ ! -d "$dir" ]; then
            log_info "Creating directory: $dir"
            mkdir -p "$dir"
        fi
    done

    # Restrict access at the cache root without walking its generated contents.
    chmod 700 "${HOME_DIR}/.config/matplotlib-mpldir" 2>/dev/null || true
}

# Setup SSH directory with proper permissions and ACLs
setup_ssh_directory() {
    local ssh_dir="${HOME_DIR}/.ssh"
    mkdir -p "$ssh_dir"
    if [ -d "$ssh_dir" ]; then
        chmod 700 "$ssh_dir"
        # Set default ACLs for new files in .ssh directory
        setfacl -dRm u::rwx,g::0,o::0 "$ssh_dir" 2>/dev/null || true
    fi
}

# Setup git config if not already configured
setup_git_config() {
    if ! git config --global user.email > /dev/null 2>&1; then
        log_info "Setting default git config"
        git config --global user.email "user@neurodesk.org"
        git config --global user.name "Neurodesk User"
    fi

    # Enable GitHub authentication flow via GitHub CLI for git operations.
    # This gives code-server a working auth path for clone/push against github.com.
    if command -v gh >/dev/null 2>&1; then
        current_helper="$(git config --global --get credential.\"https://github.com\".helper 2>/dev/null || true)"
        if [ "$current_helper" != "!gh auth git-credential" ]; then
            log_info "Configuring git credential helper for github.com via gh"
            git config --global credential."https://github.com".helper '!gh auth git-credential'
        fi
    fi
}

# Migrate retired Lightcone `reproduction` plugin state to `lightcone`
migrate_lightcone_plugins() {
    local helper="/opt/neurodesktop/migrate_lightcone_plugins.py"
    local py_bin=""
    local needs_migration=0
    local retired_dir candidate

    if [ ! -f "$helper" ]; then
        return 0
    fi

    for retired_dir in \
        "${HOME_DIR}/.config/opencode/skills/assess-reproducibility" \
        "${HOME_DIR}/.config/opencode/skills/reproduce" \
        "${HOME_DIR}/.config/opencode/skills/figure-comparison" \
        "${HOME_DIR}/.claude/plugins/cache/lightcone-research/reproduction" \
        "${HOME_DIR}/.codex/plugins/cache/lightcone-research/reproduction"
    do
        if [ -d "$retired_dir" ] && [ ! -L "$retired_dir" ]; then
            needs_migration=1
            break
        fi
    done

    if [ "$needs_migration" -eq 0 ]; then
        for candidate in \
            "${HOME_DIR}/.claude/settings.json" \
            "${HOME_DIR}/.claude/plugins/installed_plugins.json" \
            "${HOME_DIR}/.codex/config.toml" \
            "${HOME_DIR}/.config/opencode/plugins/lightcone-hooks.js"
        do
            # Also fall back to Python when a config file contains Unicode
            # escapes (e.g. "\u0072eproduction@lightcone-research" in JSON).
            if [ -f "$candidate" ] && [ ! -L "$candidate" ] \
                && { grep -qF "reproduction" "$candidate" 2>/dev/null || grep -qF '\u' "$candidate" 2>/dev/null; }; then
                needs_migration=1
                break
            fi
        done
    fi

    if [ "$needs_migration" -eq 0 ]; then
        return 0
    fi

    if [ -x /usr/bin/python3 ]; then
        py_bin="/usr/bin/python3"
    elif [ -x /opt/conda/bin/python ]; then
        py_bin="/opt/conda/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
        py_bin="$(command -v python3)"
    else
        return 0
    fi

    "$py_bin" "$helper" "$HOME_DIR" "$DEFAULTS_DIR" || log_warn "Lightcone plugin migration failed"
}

# Main restoration logic
restore_defaults() {
    # Check if defaults directory exists
    if [ ! -d "$DEFAULTS_DIR" ]; then
        log_info "Defaults directory not found: $DEFAULTS_DIR"
        setup_ssh_directory
        return 1
    fi

    # log_info "Starting restoration from $DEFAULTS_DIR"
    # log_info "Contents of defaults directory:"
    # find "$DEFAULTS_DIR" -type f 2>&1 | head -20

    # Ensure home directory exists
    mkdir -p "$HOME_DIR"

    # Iterate through all files in defaults directory
    while IFS= read -r -d '' src_file; do
        # Skip the special .bashrc_append file
        if [[ "$src_file" == *".bashrc_append" ]]; then
            continue
        fi

        # Skip the Claude fallback (~230MB). The executable selector uses it
        # directly until the user runs `claude update`. Copying it into every
        # possibly network-mounted home would slow startup and would overwrite
        # a user-managed installation when the image default changes.
        if [[ "$src_file" == *"/.local/bin/claude" ]]; then
            continue
        fi

        # Calculate relative path and destination
        rel_path="${src_file#"${DEFAULTS_DIR}/"}"
        dest_file="${HOME_DIR}/${rel_path}"

        log_info "Processing: $rel_path"
        # Seed user-owned JSON configs only when missing; dedicated startup
        # hooks merge new defaults without erasing user overrides.
        if [ "$rel_path" = ".jupyter/labconfig/page_config.json" ] \
            || [ "$rel_path" = ".local/share/code-server/User/settings.json" ]; then
            sync_file_from_defaults "$src_file" "$dest_file" 1
        else
            sync_file_from_defaults "$src_file" "$dest_file"
        fi
    done < <(find "$DEFAULTS_DIR" -type f -print0)

    # Handle special cases
    migrate_lightcone_plugins
    handle_bashrc_append
    create_directories
    setup_ssh_directory
    setup_git_config

    log_info "Home directory defaults restoration complete"
}

# Run the restoration
restore_defaults
