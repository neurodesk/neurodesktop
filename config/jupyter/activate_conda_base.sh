#!/bin/bash
# Fast activation for the image's default /opt/conda base environment.
#
# Standard ``eval "$(conda shell.bash hook)"`` spawns Python twice (once for
# ``conda shell.bash hook`` and again for ``conda shell.posix activate base``),
# adding ~1.1-1.5 s warm (~4-8 s cold) to every container startup. When the
# standard /opt/conda base environment is active with default activation
# settings, export the same variables, define the standard conda shell wrapper,
# and source /opt/conda/etc/conda/activate.d/*.sh directly in bash. Any custom
# conda binary, CONDA_DIR, pre-activated shell, conda-meta/state, or activation
# config falls back to ``eval "$(conda shell.bash hook)"``.

_nd_condarc_customizes_activation() {
    local rc_file="$1"
    local line
    [ -f "${rc_file}" ] || return 1
    while IFS= read -r line || [ -n "${line}" ]; do
        if [[ "${line}" =~ ^[[:space:]]*(auto_activate_base|auto_activate|changeps1|env_prompt)[[:space:]]*: ]]; then
            return 0
        fi
    done < "${rc_file}"
    return 1
}

_nd_dir_has_entries() {
    local dir="$1"
    local entry
    [ -d "${dir}" ] || return 1
    for entry in "${dir}"/*; do
        if [ -e "${entry}" ]; then
            return 0
        fi
    done
    return 1
}

_nd_can_fast_activate_conda_base() {
    local conda_root="/opt/conda"
    local conda_exe
    conda_exe="$(type -P conda 2>/dev/null || true)"
    [ "${conda_exe}" = "${conda_root}/bin/conda" ] || return 1
    [ "${CONDA_DIR:-${conda_root}}" = "${conda_root}" ] || return 1
    [ -x "${conda_root}/bin/python" ] || return 1

    # Fall back if already activated or if environment variables override activation.
    if [ -n "${CONDA_SHLVL+x}" ] || [ -n "${CONDA_PREFIX+x}" ] || [ -n "${CONDA_DEFAULT_ENV+x}" ] \
        || [ -n "${CONDA_AUTO_ACTIVATE_BASE+x}" ] || [ -n "${CONDA_AUTO_ACTIVATE+x}" ] \
        || [ -n "${CONDA_CHANGEPS1+x}" ] || [ -n "${CONDA_ENV_PROMPT+x}" ] \
        || [ -n "${CONDA_AUTO_STACK+x}" ] || [ -n "${CONDARC+x}" ]; then
        return 1
    fi

    # Per-environment variables stored via `conda env config vars set`.
    if [ -e "${conda_root}/conda-meta/state" ]; then
        return 1
    fi

    # Any user, XDG, system, or root condarc override falls back to real conda.
    local xdg_conda=""
    if [ -n "${XDG_CONFIG_HOME:-}" ]; then
        xdg_conda="${XDG_CONFIG_HOME}/conda"
    elif [ -n "${HOME:-}" ]; then
        xdg_conda="${HOME}/.config/conda"
    fi

    if [ -n "${HOME:-}" ]; then
        if [ -e "${HOME}/.condarc" ] || [ -e "${HOME}/.conda/condarc" ] \
            || [ -e "${HOME}/.conda/.condarc" ]; then
            return 1
        fi
    fi
    if [ -n "${xdg_conda}" ]; then
        if [ -e "${xdg_conda}/condarc" ] || [ -e "${xdg_conda}/.condarc" ]; then
            return 1
        fi
    fi
    if [ -e "/etc/conda/condarc" ] || [ -e "/etc/conda/.condarc" ] \
        || _nd_dir_has_entries "/etc/conda/condarc.d" \
        || [ -e "${conda_root}/condarc" ] \
        || _nd_dir_has_entries "${conda_root}/condarc.d"; then
        return 1
    fi
    if _nd_condarc_customizes_activation "${conda_root}/.condarc"; then
        return 1
    fi

    return 0
}

neurodesktop_activate_conda_base() {
    if ! command -v conda >/dev/null 2>&1; then
        return 0
    fi

    if ! _nd_can_fast_activate_conda_base; then
        eval "$(conda shell.bash hook)"
        return $?
    fi

    local conda_root="/opt/conda"
    export CONDA_EXE="${conda_root}/bin/conda"
    export _CONDA_EXE="${conda_root}/bin/conda"
    export _CE_M=''
    export _CE_CONDA=''
    export CONDA_PYTHON_EXE="${conda_root}/bin/python"
    export _CONDA_ROOT="${conda_root}"
    export CONDA_PREFIX="${conda_root}"
    export CONDA_SHLVL='1'
    export CONDA_DEFAULT_ENV='base'
    export CONDA_PROMPT_MODIFIER='(base) '
    PATH="${conda_root}/bin:${conda_root}/condabin${PATH:+:${PATH}}"
    export PATH
    PS1="(base) ${PS1:-}"

    # Provide the standard conda shell wrapper so any subsequent sourced hook
    # calling `conda activate` works without spawning conda on boot.
    # shellcheck disable=SC2317
    __conda_exe() (
        if [ -n "${_CE_M:+x}" ] && [ -n "${_CE_CONDA:+x}" ]; then
            # shellcheck disable=SC2086
            "$CONDA_EXE" $_CE_M $_CE_CONDA "$@"
        else
            "$CONDA_EXE" "$@"
        fi
    )
    # shellcheck disable=SC2317
    __conda_hashr() {
        \hash -r
    }
    # shellcheck disable=SC2317
    __conda_activate() {
        if [ -n "${CONDA_PS1_BACKUP:+x}" ]; then
            PS1="$CONDA_PS1_BACKUP"
            \unset CONDA_PS1_BACKUP
        fi
        \local ask_conda
        ask_conda="$(PS1="${PS1:-}" __conda_exe shell.posix "$@")" || \return
        \eval "$ask_conda"
        __conda_hashr
    }
    # shellcheck disable=SC2317
    conda() {
        \local cmd="${1-__missing__}"
        case "$cmd" in
            activate|deactivate)
                __conda_activate "$@"
                ;;
            install|update|upgrade|remove|uninstall)
                __conda_exe "$@" || \return
                __conda_activate reactivate
                ;;
            *)
                __conda_exe "$@"
                ;;
        esac
    }

    if [ -d "${conda_root}/etc/conda/activate.d" ]; then
        local _nd_nullglob_was_set=0
        local _nd_act
        if shopt -q nullglob; then
            _nd_nullglob_was_set=1
        fi
        shopt -s nullglob
        for _nd_act in "${conda_root}"/etc/conda/activate.d/*.sh; do
            if [ -r "${_nd_act}" ]; then
                # shellcheck source=/dev/null
                . "${_nd_act}"
            fi
        done
        if [ "${_nd_nullglob_was_set}" -eq 0 ]; then
            shopt -u nullglob
        fi
    fi
}
