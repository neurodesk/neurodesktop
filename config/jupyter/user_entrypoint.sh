#!/bin/bash
# Runs as NB_USER after start.sh drops root privileges: restores the user PATH,
# activates conda, and execs the command. Every other variable that root startup
# and its hooks exported reaches the command unchanged.

_nd_system_path="/usr/sbin:/usr/bin:/sbin:/bin" # As set by entrypoint.sh.
_nd_hook_path="${PATH}"
PATH="${NEURODESKTOP_USER_PATH:-/opt/conda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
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

# Take only the PATH order from environment_variables.sh. Root startup already
# exported its other variables, and a later hook may have changed them.
if [ -f /opt/neurodesktop/environment_variables.sh ]; then
    PATH="$(
        # shellcheck source=/dev/null
        source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1
        printf '%s' "${PATH}"
    )"
fi
# Keep directories that a hook added before or after root's PATH, or its own PATH.
PATH="${_nd_hook_path/"${_nd_system_path}"/"${PATH}"}"
unset _nd_system_path _nd_hook_path

# Non-interactive bash drops PS1, and conda sets its own. Restore the exported one.
unset PS1
while IFS= read -r -d '' _nd_entry; do
    if [[ "${_nd_entry}" == PS1=* ]]; then
        export PS1="${_nd_entry#PS1=}"
    fi
done < /proc/self/environ
unset _nd_entry

# start.sh applied JUPYTER_ENV_VARS_TO_UNSET before conda was activated. Apply it
# again. It accepts commas and any whitespace, including newlines.
if [ -n "${_NEURODESKTOP_ENV_VARS_TO_UNSET:-}" ]; then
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
