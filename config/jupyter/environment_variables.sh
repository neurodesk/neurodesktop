#!/bin/bash

# This file is sourced once in jupyterlab_startup.sh and once in ~/.bashrc so we get the same environment variables in the jupyter and in the desktop environment
if [ -z "$NEURODESKTOP_ENV_SOURCED" ]; then
    export NEURODESKTOP_ENV_SOURCED=1

    if [[ -z "${NB_USER}" ]]; then
        export NB_USER=${USER}
    fi

if [[ -z "${USER}" ]]; then
    export USER=${NB_USER}
fi

fi

# The Jupyter AI ACP adapters' vendored agent binaries are deleted in the
# Dockerfile (npm ignores --omit=optional for global installs); these
# variables point the adapters at home-first selectors instead. The adapter
# subprocesses inherit the Jupyter server environment, which sources this file
# via before_notebook.sh. The selectors prefer user-managed installs and fall
# back to the image copies.
# restore_home_defaults.sh does not copy these large binaries into every home.
export CODEX_PATH="${CODEX_PATH:-/opt/neurodesktop/codex-exec}"
# Start the Codex persona in "Agent (full access)"; codex-acp otherwise
# hardcodes the sandboxed "Agent" preset regardless of ~/.codex/config.toml,
# while this image already runs Codex without approval prompts inside the
# container boundary. Only codex-acp reads this variable, and users can still
# pick another mode per session in the chat's mode selector.
export INITIAL_AGENT_MODE="${INITIAL_AGENT_MODE:-agent-full-access}"
export CLAUDE_CODE_EXECUTABLE="${CLAUDE_CODE_EXECUTABLE:-/opt/neurodesktop/claude-exec}"

# Keep `ml av` focused on loadable modules, without the extension inventory.
# Users can opt back in with LMOD_AVAIL_EXTENSIONS=yes.
export LMOD_AVAIL_EXTENSIONS="${LMOD_AVAIL_EXTENSIONS:-no}"

# MODULEPATH and CVMFS detection run on every source so that new shells
# pick up CVMFS after a deferred (lazy) mount completes.
export NEURODESKTOP_LOCAL_CONTAINERS="${NEURODESKTOP_LOCAL_CONTAINERS:-/neurodesktop-storage/containers}"
export OFFLINE_MODULES=${NEURODESKTOP_LOCAL_CONTAINERS}/modules/
export CVMFS_MODULES=/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules/
NEURODESK_LMOD_RC=/cvmfs/neurodesk.ardc.edu.au/lmod-cache/lmodrc.lua

_neurodesk_remove_lmod_rc() {
        local target="$1"
        local filtered=""
        local entry
        local -a entries=()
        [ -n "${LMOD_RC:-}" ] || return 0
        IFS=':' read -r -a entries <<< "$LMOD_RC"
        for entry in "${entries[@]}"; do
                [ -n "$entry" ] || continue
                if [ "$entry" != "$target" ]; then
                        filtered="${filtered:+${filtered}:}${entry}"
                fi
        done
        if [ -n "$filtered" ]; then
                export LMOD_RC="$filtered"
        else
                unset LMOD_RC
        fi
}

_neurodesk_configure_lmod_rc() {
        local target="$1"
        if [ "${NEURODESK_LMOD_SYSTEM_CACHE:-1}" = "0" ] || [ ! -r "$target" ]; then
                _neurodesk_remove_lmod_rc "$target"
                return 0
        fi
        case ":${LMOD_RC:-}:" in
                *":${target}:"*)
                        ;;
                "::")
                        export LMOD_RC="$target"
                        ;;
                *)
                        # Lmod 6 reads LMOD_RC as a single filename, whereas Lmod 8+ splits on ':'.
                        case "${LMOD_VERSION:-}" in
                                [89].*|[1-9][0-9].*)
                                        export LMOD_RC="${LMOD_RC}:${target}"
                                        ;;
                        esac
                        ;;
        esac
}

# Nudge autofs so a lazily-mounted CVMFS becomes visible to the `-d` check
# below. Without this, the check can return false on a fresh shell even when
# the path is mountable - in which case MODULEPATH would collapse to the
# local modules only and users would lose access to the CVMFS catalogue.
ls "$CVMFS_MODULES" >/dev/null 2>&1 || true

# MODULEPATH is built to match the transparent-singularity module layout:
# each `<category>` subdirectory of CVMFS_MODULES becomes its own MODULEPATH
# entry so Lmod presents modules as `<tool>/<version>` rather than
# `<category>/<tool>/<version>`.
if [ -d "$CVMFS_MODULES" ]; then
        _neurodesk_cvmfs_dirs=()
        for _neurodesk_dir in "${CVMFS_MODULES}"*/; do
                [ -d "$_neurodesk_dir" ] || continue
                _neurodesk_cvmfs_dirs+=("${_neurodesk_dir%/}")
        done
        if [ "${#_neurodesk_cvmfs_dirs[@]}" -gt 0 ]; then
                cvmfs_expanded=$(IFS=:; echo "${_neurodesk_cvmfs_dirs[*]}")
                if [ -d "$OFFLINE_MODULES" ]; then
                        export MODULEPATH="${OFFLINE_MODULES}:${cvmfs_expanded}"
                else
                        export MODULEPATH="${cvmfs_expanded}"
                fi
                export CVMFS_DISABLE=false
                _neurodesk_configure_lmod_rc "$NEURODESK_LMOD_RC"
                unset cvmfs_expanded
        else
                export MODULEPATH="${OFFLINE_MODULES}"
                export CVMFS_DISABLE=true
                _neurodesk_remove_lmod_rc "$NEURODESK_LMOD_RC"
        fi
        unset _neurodesk_cvmfs_dirs _neurodesk_dir
else
        # CVMFS genuinely unavailable (offline install / disabled).
        export MODULEPATH="${OFFLINE_MODULES}"
        export CVMFS_DISABLE=true
        _neurodesk_remove_lmod_rc "$NEURODESK_LMOD_RC"
fi
unset -f _neurodesk_configure_lmod_rc _neurodesk_remove_lmod_rc
unset NEURODESK_LMOD_RC

# Show informational messages in interactive terminals (outside the NEURODESKTOP_ENV_SOURCED guard so they show on each new terminal)
# Use a separate guard to prevent duplicate messages when sourced from both /etc/bash.bashrc and ~/.bashrc
if [ -z "$NEURODESKTOP_MSG_SHOWN" ] && [ -f '/usr/share/module.sh' ]; then
        if [[ $- == *i* || -t 1 ]]; then
                export NEURODESKTOP_MSG_SHOWN=1
                # Check for local containers
                if [ -d "${OFFLINE_MODULES}" ] && [ -d "${CVMFS_MODULES}" ]; then
                        echo "Found local container installations in $OFFLINE_MODULES. Using installed containers with a higher priority over CVMFS."
                fi

                echo 'Neuroimaging tools are accessible via the Neurodesktop Applications menu and running them through the menu will provide help and setup instructions. If you are familiar with the tools and you want to combine multiple tools in one script, you can run "ml av" to see which tools are available and then use "ml <tool>/<version>" to load them. You can use "ml help <tool>" to get a detailed description of the module. If you don'"'"'t know where a certain binary is available, you can use "ml keyword <binary>" to find which module contains it. '
                echo 'To cite the tools you loaded, run "neurodesk cite" to write CITATIONS.md with methods text and references.'

                # check if $CVMFS_DISABLE is set to true
                if [[ "$CVMFS_DISABLE" == "true" ]]; then
                        echo "CVMFS not yet available. Using local containers stored in ${OFFLINE_MODULES} (CVMFS will be picked up automatically once mounted)."
                        if [ ! -d "${OFFLINE_MODULES}" ]; then
                                echo 'Neurodesk tools not yet downloaded. Choose tools to install from the Neurodesktop Application menu.'
                        fi
                fi
        fi
fi

# This also needs to be set in the Dockerfile, so it is available in a jupyter notebook
export APPTAINER_BINDPATH=/data,/mnt,/neurodesktop-storage,/tmp,/cvmfs
# This also needs to be set in the Dockerfile, so it is available in a jupyter notebook

# Tell Apptainer the home directory explicitly instead of letting it look one
# up in the password database.
#
# Apptainer resolves the default home with getpwuid() on the host uid it derives
# from /proc/self/uid_map, not on the uid inside the container. Under the
# rootless Podman setup reported in issue #804, that mapped uid has no
# /etc/passwd entry inside the container. The lookup then fails silently, the
# home path comes out empty, and nested tool containers die with:
#   FATAL: container creation failed: failed to add  as session directory:
#          path . is not an absolute path
# Defaulting APPTAINER_HOME to an existing HOME makes the home a user-supplied
# path and skips the failed lookup while preserving any explicit override.
if [ -n "${HOME:-}" ] && [ -d "${HOME}" ] && [ -z "${APPTAINER_HOME:-}" ]; then
        export APPTAINER_HOME="${HOME}"
fi

export APPTAINERENV_SUBJECTS_DIR=${HOME}/freesurfer-subjects-dir
export MPLCONFIGDIR=${HOME}/.config/matplotlib-mpldir
export NBI_TOUR_CONFIG_PATH="${NBI_TOUR_CONFIG_PATH:-/opt/jovyan_defaults/.jupyter/nbi/tour_config.json}"
# Disable Notebook Intelligence's disk-change polling watcher by default.
# With jupyter-collaboration active, server-side saves advance the on-disk
# timestamp without updating each tab's contentsModel.last_modified, causing
# repeated reload toasts during notebook execution. Preserve explicit overrides
# such as user-choice or force-on.
export NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY="${NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY:-force-off}"

# A deployment can prepend a directory that the base image already put on PATH
# (Apptainer and some Jupyter launchers both do this). Keep the first occurrence
# so command discovery and image tests describe executables, not repeated PATH
# entries.
path_deduplicate() {
        local entry deduplicated_path=""
        local -a path_entries
        IFS=: read -r -a path_entries <<< "${PATH}"
        for entry in "${path_entries[@]}"; do
                [ -n "${entry}" ] || continue
                if [[ ":${deduplicated_path}:" != *":${entry}:"* ]]; then
                        deduplicated_path="${deduplicated_path}${deduplicated_path:+:}${entry}"
                fi
        done
        PATH="${deduplicated_path}"
}

# Keep agent wrappers in /usr/local/sbin ahead of user-level installs in ~/.local/bin.
path_prepend() {
        local dir="$1"
        PATH=":${PATH}:"
        PATH="${PATH//:${dir}:/:}"
        PATH="${PATH#:}"
        PATH="${PATH%:}"
        PATH="${dir}${PATH:+:${PATH}}"
}

path_append_if_missing() {
        local dir="$1"
        case ":${PATH}:" in
                *":${dir}:"*) ;;
                *) PATH="${PATH}${PATH:+:}${dir}" ;;
        esac
}

path_deduplicate
if [ "${NEURODESKTOP_RUNTIME:-container}" = glass ]; then
        path_prepend "/opt/neurodesktop/glass/bin"
fi
path_prepend "/usr/local/sbin"
path_append_if_missing "${HOME}/.local/bin"
path_append_if_missing "/opt/conda/bin"
path_append_if_missing "/opt/conda/condabin"
export PATH

# Default to host Ollama from inside Docker unless explicitly overridden.
# before_notebook.sh repoints this at 127.0.0.1 when the host is unreachable.
if [ -z "${OLLAMA_HOST}" ]; then
        export OLLAMA_HOST="http://host.docker.internal:11434"
fi

is_apptainer_runtime() {
        [ -n "${SINGULARITY_NAME:-}" ] || \
        [ -n "${APPTAINER_NAME:-}" ] || \
        [ -n "${APPTAINER_CONTAINER:-}" ] || \
        [ -n "${SINGULARITY_CONTAINER:-}" ] || \
        [ -n "${APPTAINER_COMMAND:-}" ] || \
        [ -n "${SINGULARITY_COMMAND:-}" ] || \
        [ -d "/.apptainer.d" ] || \
        [ -d "/.singularity.d" ]
}

is_macos_host_runtime() {
        [ "$(uname -s 2>/dev/null)" = "Darwin" ] && return 0
        [ -r /proc/self/mountinfo ] && grep -Eq '(/host_mnt|/run/desktop/mnt/host)/(Users|private|Volumes)(/|[[:space:]])' /proc/self/mountinfo && return 0
        [ -r /proc/sys/kernel/osrelease ] && grep -qi 'linuxkit' /proc/sys/kernel/osrelease && [ "$(uname -m 2>/dev/null)" = "aarch64" ]
}

# Slurm mode:
# - local: use the in-container single-node Slurm queue.
# - host: rely on host cluster Slurm configuration provided from outside.
if [[ -z "${NEURODESKTOP_SLURM_MODE}" ]]; then
        if is_apptainer_runtime; then
                export NEURODESKTOP_SLURM_MODE=host
        else
                export NEURODESKTOP_SLURM_MODE=local
        fi
else
        NEURODESKTOP_SLURM_MODE="$(printf '%s' "${NEURODESKTOP_SLURM_MODE}" | tr '[:upper:]' '[:lower:]')"
        export NEURODESKTOP_SLURM_MODE
fi

case "${NEURODESKTOP_SLURM_MODE}" in
        host)
                # In host mode we keep host-provided SLURM_CONF and account defaults.
                # shellcheck source=/dev/null
                source /opt/neurodesktop/host_slurm_environment.sh
                configure_host_slurm_environment
                ;;
        *)
                # Local Slurm configuration used by the in-container single-node queue.
                export NEURODESKTOP_SLURM_MODE=local
                export SLURM_CONF=/etc/slurm/slurm.conf
                if [[ -z "${NEURODESKTOP_SLURM_PARTITION}" ]]; then
                        export NEURODESKTOP_SLURM_PARTITION=neurodesktop
                fi
                # Clear inherited account defaults from host environments so sbatch jobs inside the container
                # use the local slurmdbd's "default" account rather than a host-cluster account name.
                unset SBATCH_ACCOUNT
                unset SLURM_ACCOUNT
                ;;
esac

# This is needed to make containers writable as a workaround for macos with Apple Silicon.
# Directory overlays are only used for macOS root-managed Docker sessions. On HPC
# and Glass, Apptainer runs as the calling user with a private tmpfs per invocation.
if is_apptainer_runtime && [ "${EUID}" -ne 0 ]; then
        export neurodesk_singularity_opts=" --writable-tmpfs "
elif [ "${NEURODESKTOP_RUNTIME:-container}" = glass ] && [ "${EUID}" -ne 0 ]; then
        export neurodesk_singularity_opts=" --writable-tmpfs "
        glass_cpuinfo="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/neurodesktop/cpuinfo"
        if [ -r "$glass_cpuinfo" ]; then
                export neurodesk_singularity_opts="${neurodesk_singularity_opts} --bind ${glass_cpuinfo}:/proc/cpuinfo:ro "
        fi
        export MCR_CACHE_ROOT="${HOME}/.cache/neurodesktop-mcr"
        install -d -m 0700 "$MCR_CACHE_ROOT"
        export APPTAINERENV_MCR_CACHE_ROOT="$MCR_CACHE_ROOT"
        export SINGULARITYENV_MCR_CACHE_ROOT="$MCR_CACHE_ROOT"
        unset glass_cpuinfo
elif is_macos_host_runtime; then
        export neurodesk_singularity_opts=" --overlay /tmp/apptainer_overlay "
else
        export neurodesk_singularity_opts=""
fi
# export neurodesk_singularity_opts=" -w " THIS DOES NOT WORK FOR SIMG FILES IN OFFLINE MODE
# There is a small delay in using --overlay in comparison to -w - maybe it would be faster to use a fixed size overlay file instead?

# !echo $neurodesk_singularity_opts
# test if the workaround is still needed: ml fsl; fslmaths or 
# import lmod
# await lmod.load('fsl/6.0.4')
# await lmod.list()
# !fslmaths

# An NVIDIA-driven X server selects libGLX_nvidia.so.0 for every OpenGL GUI,
# but Neurodesk images only ship Mesa's GLX vendor library. Enable Apptainer's
# NVIDIA library binds when the proprietary driver is loaded. Preserve every
# explicit value, including APPTAINER_NV=0, so users can opt out when a host
# library needs a newer glibc than the tool container provides.
configure_apptainer_nv() {
        local driver_version_file="${1:-/proc/driver/nvidia/version}"

        if [ -f "${driver_version_file}" ] && [ -z "${APPTAINER_NV+x}" ]; then
                export APPTAINER_NV=1
        fi
}
configure_apptainer_nv

export PS1='\u@neurodesktop-$NEURODESKTOP_VERSION:\w$ '

alias ll='ls -la'
