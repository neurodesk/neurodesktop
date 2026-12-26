#!/bin/bash
# Runs as NB_USER after start.sh drops root privileges: restores the user PATH,
# activates conda, refreshes environment_variables.sh, and execs the command.

if [ -n "${NEURODESKTOP_USER_PATH:-}" ]; then
    PATH="${NEURODESKTOP_USER_PATH}"
else
    PATH="/opt/conda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
fi
unset NEURODESKTOP_USER_PATH
export PATH

_nd_conda_bin=""
if command -v conda >/dev/null 2>&1; then
    _nd_conda_bin="$(command -v conda)"
elif [ -x "${CONDA_DIR:-/opt/conda}/bin/conda" ]; then
    _nd_conda_bin="${CONDA_DIR:-/opt/conda}/bin/conda"
fi
if [ -n "${_nd_conda_bin}" ]; then
    if _nd_conda_hook="$("${_nd_conda_bin}" shell.bash hook)"; then
        eval "${_nd_conda_hook}"
    else
        echo "[WARN] Failed to initialize conda hook from ${_nd_conda_bin}; continuing without conda activation." >&2
    fi
fi
unset _nd_conda_bin _nd_conda_hook

# Source after conda activation so environment_variables.sh exports PS1 (stripped
# by non-interactive bash) and sets the final PATH order, then re-apply
# JUPYTER_ENV_VARS_TO_UNSET for anything recreated above.
if [ -f /opt/neurodesktop/environment_variables.sh ]; then
    # shellcheck source=/dev/null
    source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1
fi

if [ -n "${_NEURODESKTOP_ENV_VARS_TO_UNSET:-}" ]; then
    # start.sh accepts commas and any whitespace, including newlines.
    IFS=$', \t\n' read -r -d '' -a _nd_unset_vars <<< "${_NEURODESKTOP_ENV_VARS_TO_UNSET}"
    for _nd_var in "${_nd_unset_vars[@]}"; do
        if [[ "${_nd_var}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ "${_nd_var}" != "PATH" ]; then
            unset "${_nd_var}"
        fi
    done
    unset _nd_unset_vars _nd_var
fi
unset _NEURODESKTOP_ENV_VARS_TO_UNSET

if [ "$#" -eq 0 ]; then
    set -- bash
fi

exec -- "$@"
