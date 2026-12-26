#!/bin/bash
# Container entrypoint that keeps root startup on system programs only.
# Non-root starts delegate directly to docker-stacks' start.sh.
set -e

START_SH="/usr/local/bin/start.sh"
USER_ENTRYPOINT="/opt/neurodesktop/user_entrypoint.sh"

if [ "${EUID}" -ne 0 ]; then
    exec "${START_SH}" "$@"
fi

# An inherited value makes start.sh run the command at once, still as root.
unset _START_SH_EXECUTED

# Normalize zero-padded decimal UIDs/GIDs before start.sh compares them as text.
if [[ "${NB_UID:-}" =~ ^0+([0-9]+)$ ]]; then
    export NB_UID="${BASH_REMATCH[1]}"
fi
if [[ "${NB_GID:-}" =~ ^0+([0-9]+)$ ]]; then
    export NB_GID="${BASH_REMATCH[1]}"
fi

# Preserve the incoming PATH for the user command and deferred worker while
# confining root startup (start.sh and its hooks) to system directories.
export NEURODESKTOP_USER_PATH="${PATH:-}"
if [ -n "${JUPYTER_ENV_VARS_TO_UNSET:-}" ]; then
    export _NEURODESKTOP_ENV_VARS_TO_UNSET="${JUPYTER_ENV_VARS_TO_UNSET}"
fi
export PATH="/usr/sbin:/usr/bin:/sbin:/bin"

exec "${START_SH}" "${USER_ENTRYPOINT}" "$@"
