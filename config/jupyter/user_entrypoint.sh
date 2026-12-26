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

# As in the base image, a PATH without conda means no activation.
if [ -r /opt/neurodesktop/activate_conda_base.sh ]; then
    # shellcheck source=/dev/null
    . /opt/neurodesktop/activate_conda_base.sh
    neurodesktop_activate_conda_base
elif command -v conda >/dev/null 2>&1; then
    eval "$(conda shell.bash hook)"
fi
unset "${_nd_unset_vars[@]}" _nd_unset_vars

# Take only the PATH order from environment_variables.sh. Root startup already
# exported its other variables, and a later hook may have changed them. Keep
# directories that a hook added before or after root's PATH, or its own PATH.
if [ -f /opt/neurodesktop/environment_variables.sh ]; then
    PATH="$(
        # shellcheck source=/dev/null
        source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1
        _nd_hook_path=":${_nd_hook_path}:"
        PATH="${_nd_hook_path/":${_nd_system_path}:"/":${PATH}:"}"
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

# sudo in start.sh accepts NAME=value arguments and "--" before the command.
_nd_assignments=()
while [[ "${1:-}" =~ ^[^-/=][^=]*= ]]; do
    _nd_assignments+=("$1")
    shift
done
if [ "${1:-}" = "--" ]; then
    shift
fi
if [ "$#" -eq 0 ]; then
    set -- bash
fi

# sudo looked for the command in these directories, whatever PATH was.
# With NB_USER=root, start.sh does not use sudo.
_nd_command=""
if [ "${EUID}" -ne 0 ]; then
    _nd_command="$(
        PATH="${CONDA_DIR:-/opt/conda}/bin:/usr/local/sbin:/usr/local/bin:${_nd_system_path}:/snap/bin"
        type -P -- "$1"
    )"
fi
if ! _nd_command="${_nd_command:-$(type -P -- "$1")}"; then
    printf '%s: command not found\n' "$1" >&2
    exit 1 # As sudo does.
fi
if [ "${#_nd_assignments[@]}" -gt 0 ]; then
    # Bash gives names such as UID and RANDOM a meaning of their own. Perl does not.
    # shellcheck disable=SC2016
    exec /usr/bin/perl -e '
        my ($command, $count) = splice @ARGV, 0, 2;
        for (splice @ARGV, 0, $count) {
            my ($name, $value) = split /=/, $_, 2;
            $ENV{$name} = $value;
        }
        exec { $command } @ARGV or die "$command: $!\n";
    ' -- "${_nd_command}" "${#_nd_assignments[@]}" "${_nd_assignments[@]}" "$@"
fi
exec -a "$1" -- "${_nd_command}" "${@:2}"
