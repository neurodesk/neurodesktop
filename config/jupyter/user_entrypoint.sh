#!/bin/bash
# Runs as NB_USER after start.sh drops root privileges: restores the user PATH,
# activates conda, and execs the command. Other variables that root startup and
# its hooks exported reach the command unchanged.

_nd_system_path="/usr/sbin:/usr/bin:/sbin:/bin" # As set by entrypoint.sh.
_nd_hook_path="${PATH}"
PATH="${NEURODESKTOP_USER_PATH:-/opt/conda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
unset NEURODESKTOP_USER_PATH
export PATH

# start.sh has already applied JUPYTER_ENV_VARS_TO_UNSET, which accepts commas and
# any whitespace. Note the names that are gone, so that conda cannot bring them back.
_nd_unset_vars=()
IFS=$', \t\n' read -r -d '' -a _nd_listed_vars <<< "${_NEURODESKTOP_ENV_VARS_TO_UNSET:-}"
for _nd_var in "${_nd_listed_vars[@]}"; do
    if [[ "${_nd_var}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ -z "${!_nd_var+x}" ]; then
        _nd_unset_vars+=("${_nd_var}")
    fi
done
unset _NEURODESKTOP_ENV_VARS_TO_UNSET _nd_listed_vars _nd_var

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
unset _nd_conda_bin _nd_conda_hook "${_nd_unset_vars[@]}" _nd_unset_vars

# Take only the PATH order from environment_variables.sh. Root startup already
# exported its other variables, and a later hook may have changed them. Keep
# directories that a hook added before or after root's PATH, or its own PATH.
if [ -f /opt/neurodesktop/environment_variables.sh ]; then
    PATH="$(
        # shellcheck source=/dev/null
        source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1
        PATH="${_nd_hook_path/"${_nd_system_path}"/"${PATH}"}"
        path_deduplicate
        printf '%s' "${PATH}"
    )"
fi

# Non-interactive bash drops PS1, and conda sets its own. Restore the exported one.
unset PS1
while IFS= read -r -d '' _nd_entry; do
    if [[ "${_nd_entry}" == PS1=* ]]; then
        export PS1="${_nd_entry#PS1=}"
    fi
done < /proc/self/environ

if [ "$#" -eq 0 ]; then
    set -- bash
fi

# sudo in start.sh looked for the command in these directories, whatever PATH was.
# With NB_USER=root, start.sh does not use sudo.
_nd_command=""
if [ "${EUID}" -ne 0 ]; then
    _nd_command="$(
        PATH="${CONDA_DIR:-/opt/conda}/bin:/usr/local/sbin:/usr/local/bin:${_nd_system_path}"
        type -P -- "$1"
    )"
fi
exec -a "$1" -- "${_nd_command:-$1}" "${@:2}"
