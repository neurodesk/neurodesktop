#!/bin/bash
# Prepare the /data link, .bashrc and VNC password file in the home directory.
# before_notebook.sh runs this as NB_USER, also when the container starts as root.

set -u

SKIP_BASHRC_SYMLINK=0
for arg in "$@"; do
    case "$arg" in
        --no-follow-bashrc-symlink)
            SKIP_BASHRC_SYMLINK=1
            ;;
        *)
            echo "[WARN] prepare_home.sh: ignoring unknown argument: ${arg}" >&2
            ;;
    esac
done

HOME_DIR="${HOME:-/home/${NB_USER:-jovyan}}"

link_data_dir_if_present() {
    local source_dir="/data"
    local target_link="${HOME_DIR}/data"

    if [ ! -d "$source_dir" ] || [ ! -d "$HOME_DIR" ]; then
        return 0
    fi

    if [ -L "$target_link" ]; then
        if [ "$(readlink "$target_link")" = "$source_dir" ]; then
            return 0
        fi
        echo "[WARN] ${target_link} already exists as a symlink to a different location. Skipping."
        return 0
    fi

    if [ -e "$target_link" ]; then
        echo "[WARN] ${target_link} already exists and is not a symlink. Skipping."
        return 0
    fi

    if ! ln -s "$source_dir" "$target_link"; then
        echo "[WARN] Failed to link ${target_link} to ${source_dir}." >&2
        return 1
    fi
}

# An older image or a file copy can leave a .bashrc that belongs to root. The user
# cannot change its owner, but can replace a readable file with a copy.
replace_with_own_copy() {
    local file="$1"
    local copy

    copy="$(mktemp "${file}.XXXXXX")" || return 1
    # Some file systems report one fixed owner for every file. A copy does not help there.
    if [ -O "$copy" ] && cp --preserve=mode "$file" "$copy" \
        && chmod u+rw "$copy" && mv -fT "$copy" "$file"; then
        return 0
    fi
    rm -f "$copy"
    return 1
}

ensure_bashrc_entries() {
    local bashrc_file="${HOME_DIR}/.bashrc"
    local init_modules="if [ -f '/usr/share/module.sh' ]; then source /usr/share/module.sh; fi"
    local persistent_history_marker="# Neurodesk persistent bash history"

    if [ "$SKIP_BASHRC_SYMLINK" -eq 1 ] && [ -L "$bashrc_file" ]; then
        echo "[WARN] Skipping symlinked ${bashrc_file}."
        return 0
    fi

    if [ -e "$bashrc_file" ] && [ ! -f "$bashrc_file" ]; then
        echo "[WARN] Skipping non-regular ${bashrc_file}."
        return 0
    fi

    if [ -f "$bashrc_file" ] && [ ! -L "$bashrc_file" ] && [ ! -O "$bashrc_file" ] \
        && ! replace_with_own_copy "$bashrc_file"; then
        echo "[WARN] Failed to fix ownership of ${bashrc_file}." >&2
    fi

    # Without reading the file, every start would add the same entries again.
    if [ -e "$bashrc_file" ] && { [ ! -r "$bashrc_file" ] || [ ! -w "$bashrc_file" ]; }; then
        echo "[WARN] Skipping ${bashrc_file}, which ${NB_USER:-jovyan} cannot read and write." >&2
        return 1
    fi

    if [ ! -e "$bashrc_file" ]; then
        if ! touch "$bashrc_file"; then
            echo "[WARN] Failed to create ${bashrc_file}." >&2
            return 1
        fi
    fi

    # Add module.sh if not already in .bashrc
    if ! grep -qF "$init_modules" "$bashrc_file"; then
        if ! echo "$init_modules" >> "$bashrc_file"; then
            echo "[WARN] Failed to update ${bashrc_file}." >&2
            return 1
        fi
    fi

    # Ensure bash history is durable across terminal and session restarts.
    if ! grep -qF "$persistent_history_marker" "$bashrc_file"; then
        if ! cat >> "$bashrc_file" <<'EOF'

# Neurodesk persistent bash history
if [[ $- == *i* ]]; then
    shopt -s histappend
    if [ -d "${HOME}/neurodesktop-storage" ] && [ -w "${HOME}/neurodesktop-storage" ]; then
        export HISTFILE="${HOME}/neurodesktop-storage/.bash_history"
    elif [ -d "/neurodesktop-storage" ] && [ -w "/neurodesktop-storage" ]; then
        export HISTFILE="/neurodesktop-storage/.bash_history"
    else
        export HISTFILE="${HISTFILE:-$HOME/.bash_history}"
    fi
    export HISTSIZE=100000
    export HISTFILESIZE=200000
    export HISTCONTROL=ignoredups:erasedups

    # Persist history continuously so abrupt terminal/session closes do not lose commands.
    if [[ "${PROMPT_COMMAND:-}" != *"history -a"* ]]; then
        if [ -n "${PROMPT_COMMAND:-}" ]; then
            export PROMPT_COMMAND="history -a; history -n; ${PROMPT_COMMAND}"
        else
            export PROMPT_COMMAND="history -a; history -n"
        fi
    fi
fi
EOF
        then
            echo "[WARN] Failed to append persistent history settings to ${bashrc_file}." >&2
            return 1
        fi
    fi
}

ensure_vnc_passwd_permissions() {
    local vnc_passwd_path="${HOME_DIR}/.vnc/passwd"
    local current_mode

    if [ ! -L "$vnc_passwd_path" ] && [ -f "$vnc_passwd_path" ]; then
        current_mode="$(stat -c %a "$vnc_passwd_path" 2>/dev/null || true)"
        if [ "$current_mode" != "600" ]; then
            if ! chmod 600 "$vnc_passwd_path"; then
                echo "[WARN] Failed to update permissions on ${vnc_passwd_path}." >&2
                return 1
            fi
        fi
    fi
}

status=0
if ! link_data_dir_if_present; then
    status=1
fi
if ! ensure_bashrc_entries; then
    status=1
fi
if ! ensure_vnc_passwd_permissions; then
    status=1
fi

exit "$status"
