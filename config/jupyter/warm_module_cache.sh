#!/bin/bash
# Pre-build the notebook user's Lmod spider cache once CVMFS is mounted.
# A cold `ml av` reads about 2,000 modulefiles with one sequential CVMFS request
# each, which takes about a minute from a distant mirror. Afterwards `ml av`
# reads one cache file. Launched in the background; never fails startup.

_user_path="${NEURODESKTOP_USER_PATH:-${PATH}}"
if [ "${1:-}" != "--build" ] && [ "${EUID:-1}" -eq 0 ]; then
    PATH="/usr/sbin:/usr/bin:/sbin:/bin"
    export PATH
fi

MODULES_DIR="${NEURODESKTOP_WARM_MODULES_DIR:-/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules/}"
LMOD_INIT="${NEURODESKTOP_WARM_LMOD_INIT:-/usr/share/lmod/lmod/init/bash}"
ENV_SCRIPT="${NEURODESKTOP_WARM_ENV_SCRIPT:-/opt/neurodesktop/environment_variables.sh}"
TIMEOUT_SECONDS="${NEURODESKTOP_WARM_TIMEOUT_SECONDS:-900}"

log() { echo "[module-cache] $*"; }

build_cache() {
    local config_out cache_dir has_system_cache
    unset NEURODESKTOP_ENV_SOURCED
    # Initialize Lmod before sourcing environment_variables.sh so LMOD_VERSION
    # is known when LMOD_RC is configured.
    # shellcheck source=/dev/null
    source "$LMOD_INIT"
    # shellcheck source=/dev/null
    source "$ENV_SCRIPT" >/dev/null 2>&1
    config_out=$(module --config-json 2>&1 | python3 -c '
import json, os, sys
data = json.load(sys.stdin)
usr_dir = data["configT"]["usrCacheDir"]
has_sys = "no"
for entry in data.get("cache") or []:
    if isinstance(entry, list) and entry:
        cdir = entry[0]
        if any(os.access(os.path.join(cdir, fn), os.R_OK) for fn in ("spiderT.lua", "moduleT.lua")):
            has_sys = "yes"
            break
print(f"{has_sys}\t{usr_dir}")
') || return 1
    IFS=$'\t' read -r has_system_cache cache_dir <<< "$config_out"
    umask 077
    if [ "$has_system_cache" = "yes" ]; then
        # A pre-built CVMFS system spider cache is active. Still invalidate any
        # existing user cache so newly added local modules are never hidden for
        # up to a day, and warm both plain `avail` (system cache file) and
        # `--terse avail` (used by jupyterlmod side panel and tab completion).
        if [ -d "$cache_dir" ]; then
            : > "${cache_dir}/invalidated" || return 1
        fi
        module --quiet avail >/dev/null 2>&1 || return $?
        module --quiet --terse avail >/dev/null 2>&1
        return $?
    fi
    mkdir -p "$cache_dir" || return 1
    # Lmod reuses a user cache for a day. Invalidate it so every start lists
    # tools published since; Lmod removes the marker after it rebuilds.
    : > "${cache_dir}/invalidated" || return 1
    # A short build would otherwise not be written to the user cache.
    LMOD_SHORT_TIME=0 module --quiet avail >/dev/null 2>&1
}

if [ "${1:-}" = "--build" ]; then
    build_cache
    exit $?
fi

if [ "${NEURODESKTOP_LMOD_CACHE_WARMUP:-1}" = "0" ]; then
    log "Disabled by NEURODESKTOP_LMOD_CACHE_WARMUP=0."
    exit 0
fi
[ -d "$MODULES_DIR" ] || { log "CVMFS modules are unavailable; skipping."; exit 0; }
[ -r "$LMOD_INIT" ] || { log "Lmod is unavailable; skipping."; exit 0; }

run=(timeout "$TIMEOUT_SECONDS" nice -n 10 "${BASH_SOURCE[0]}" --build)
if [ "$(id -u)" -eq 0 ]; then
    # Build as the notebook user so the cache belongs to them.
    user="${NB_USER:-jovyan}"
    home=$(getent passwd "$user" | cut -d: -f6)
    if [ -z "$home" ] || [ ! -d "$home" ]; then
        log "Notebook user ${user} has no home directory; skipping."
        exit 0
    fi
    # Start from a clean environment rather than root's startup variables,
    # keeping the notebook user's conda-enabled PATH for Lmod/python3.
    run=(runuser -u "$user" -- env -i PATH="$_user_path" LANG="${LANG:-C.UTF-8}"
         HOME="$home" USER="$user" NB_USER="$user"
         NEURODESK_LMOD_SYSTEM_CACHE="${NEURODESK_LMOD_SYSTEM_CACHE:-1}"
         NEURODESKTOP_WARM_LMOD_INIT="$LMOD_INIT" NEURODESKTOP_WARM_ENV_SCRIPT="$ENV_SCRIPT"
         "${run[@]}")
fi

start=$(date +%s)
if "${run[@]}"; then
    log "Lmod module cache built in $(( $(date +%s) - start ))s."
else
    log "[WARN] Lmod module cache build did not finish; ml av builds it on demand."
fi
exit 0
