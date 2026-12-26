#!/bin/bash
# Fast activation for the image's default /opt/conda base environment.
#
# Standard ``eval "$(conda shell.bash hook)"`` spawns Python twice (once for
# ``conda shell.bash hook`` and again for ``conda shell.posix activate base``),
# adding ~1.1-1.5 s warm (~4-8 s cold) to every container startup. When the
# standard /opt/conda base environment is active with unmodified image-default
# configuration, source Conda's own ``etc/profile.d/conda.sh`` shell wrapper,
# export the base environment variables, and source ``etc/conda/activate.d/*.sh``
# directly in bash. Any custom conda binary, CONDA_DIR, pre-activated shell,
# conda-meta/state, env_vars.d entry, or condarc override falls back to
# ``eval "$(conda shell.bash hook)"``.

_nd_dir_has_entries() {
    local dir="$1"
    local entry
    local had_nullglob=0
    local had_dotglob=0
    local found=1
    [ -d "${dir}" ] || return 1
    shopt -q nullglob && had_nullglob=1
    shopt -q dotglob && had_dotglob=1
    shopt -s nullglob dotglob
    for entry in "${dir}"/*; do
        if [ -e "${entry}" ] || [ -L "${entry}" ]; then
            found=0
            break
        fi
    done
    [ "${had_nullglob}" -eq 0 ] && shopt -u nullglob
    [ "${had_dotglob}" -eq 0 ] && shopt -u dotglob
    return "${found}"
}

_nd_has_condarc_in_dir() {
    local dir="$1"
    [ -e "${dir}/.condarc" ] || [ -e "${dir}/condarc" ] || _nd_dir_has_entries "${dir}/condarc.d"
}

_nd_can_fast_activate_conda_base() {
    local conda_root="/opt/conda"
    local default_condarc="/opt/neurodesktop/default-condarc"
    local conda_exe
    # Inherited `set -f` (noglob) or non-empty GLOBIGNORE alters pathname expansion
    # for condarc.d / env_vars.d / activate.d.
    [[ $- != *f* ]] || return 1
    [ -z "${GLOBIGNORE:-}" ] || return 1
    # Respect any caller-defined shell function or alias named `conda`.
    [ "$(type -t conda 2>/dev/null || true)" = "file" ] || return 1
    conda_exe="$(type -P conda 2>/dev/null || true)"
    [ "${conda_exe}" = "${conda_root}/bin/conda" ] || return 1
    [ "${CONDA_DIR:-${conda_root}}" = "${conda_root}" ] || return 1
    [ -x "${conda_root}/bin/python" ] || return 1
    [ -r "${conda_root}/etc/profile.d/conda.sh" ] || return 1

    # Fall back if already activated or if environment variables override activation
    # or config discovery (matches Conda 26.x activation & SEARCH_PATH settings).
    if [ -n "${CONDA_SHLVL+x}" ] || [ -n "${CONDA_PREFIX+x}" ] || [ -n "${CONDA_DEFAULT_ENV+x}" ] \
        || [ -n "${CONDA_AUTO_ACTIVATE_BASE+x}" ] || [ -n "${CONDA_AUTO_ACTIVATE+x}" ] \
        || [ -n "${CONDA_DEFAULT_ACTIVATION_ENV+x}" ] \
        || [ -n "${CONDA_CHANGEPS1+x}" ] || [ -n "${CONDA_ENV_PROMPT+x}" ] \
        || [ -n "${CONDA_AUTO_STACK+x}" ] || [ -n "${CONDARC+x}" ] \
        || [ -n "${CONDA_ROOT+x}" ]; then
        return 1
    fi

    # Per-environment variables stored via `conda env config vars set` or
    # package-provided activation variables under etc/conda/env_vars.d.
    if [ -e "${conda_root}/conda-meta/state" ] \
        || _nd_dir_has_entries "${conda_root}/etc/conda/env_vars.d"; then
        return 1
    fi

    # Check every Conda SEARCH_PATH config location (system, /var/lib/conda,
    # root, XDG, ~/.config/conda, ~/.conda, and ~/.condarc).
    if _nd_has_condarc_in_dir "/etc/conda" \
        || _nd_has_condarc_in_dir "/var/lib/conda" \
        || [ -e "${conda_root}/condarc" ] \
        || _nd_dir_has_entries "${conda_root}/condarc.d"; then
        return 1
    fi

    if [ -n "${XDG_CONFIG_HOME:-}" ]; then
        if _nd_has_condarc_in_dir "${XDG_CONFIG_HOME}/conda"; then
            return 1
        fi
    fi

    if [ -n "${HOME:-}" ]; then
        if [ -e "${HOME}/.condarc" ] \
            || _nd_has_condarc_in_dir "${HOME}/.conda" \
            || _nd_has_condarc_in_dir "${HOME}/.config/conda"; then
            return 1
        fi
    fi

    # Accept the root .condarc only when it is absent or byte-identical to the
    # image build snapshot (verified at build time to have no activation overrides).
    if [ -e "${conda_root}/.condarc" ]; then
        if [ ! -f "${default_condarc}" ] || ! cmp -s "${conda_root}/.condarc" "${default_condarc}"; then
            return 1
        fi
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

    # Source Conda's own shell wrapper (exports CONDA_EXE, _CONDA_EXE, _CE_M,
    # _CE_CONDA, CONDA_PYTHON_EXE, _CONDA_ROOT, prepends condabin to PATH, and
    # defines conda() without spawning Python).
    # shellcheck source=/dev/null
    . "${conda_root}/etc/profile.d/conda.sh"

    export CONDA_PREFIX="${conda_root}"
    export CONDA_SHLVL='1'
    export CONDA_DEFAULT_ENV='base'
    export CONDA_PROMPT_MODIFIER='(base) '
    PATH="${conda_root}/bin${PATH:+:${PATH}}"
    export PATH
    PS1="(base) ${PS1:-}"

    # Collect activate.d/*.sh (including dotfiles) in C-locale byte-sorted order,
    # then restore shell options and LC_ALL BEFORE sourcing any script.
    if [ -d "${conda_root}/etc/conda/activate.d" ]; then
        local _nd_had_nullglob=0
        local _nd_had_dotglob=0
        local _nd_had_lc_all=0
        local _nd_saved_lc_all=""
        local _nd_act
        local -a _nd_act_scripts=()

        shopt -q nullglob && _nd_had_nullglob=1
        shopt -q dotglob && _nd_had_dotglob=1
        if [ -n "${LC_ALL+x}" ]; then
            _nd_had_lc_all=1
            _nd_saved_lc_all="${LC_ALL}"
        fi

        LC_ALL=C
        shopt -s nullglob dotglob
        for _nd_act in "${conda_root}"/etc/conda/activate.d/*.sh; do
            if [ -f "${_nd_act}" ] && [ -r "${_nd_act}" ]; then
                _nd_act_scripts+=("${_nd_act}")
            fi
        done

        [ "${_nd_had_nullglob}" -eq 0 ] && shopt -u nullglob
        [ "${_nd_had_dotglob}" -eq 0 ] && shopt -u dotglob
        if [ "${_nd_had_lc_all}" -eq 1 ]; then
            LC_ALL="${_nd_saved_lc_all}"
        else
            unset LC_ALL
        fi

        for _nd_act in "${_nd_act_scripts[@]}"; do
            # shellcheck source=/dev/null
            . "${_nd_act}"
        done
    fi
}
