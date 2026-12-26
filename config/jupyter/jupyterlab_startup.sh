#!/bin/bash
# order: start_notebook.sh -> before_notebook.sh -> #### jupyterlab_startup.sh #### -> jupyter_notebook_config.py

# Prevent duplicate execution during the same container lifetime.
# Scope lock/done state per UID inside a mode-0700 directory so co-located users
# on shared-/tmp HPC nodes cannot collide or skip credential rotation.
_startup_uid="$(id -u)"
STARTUP_STATE_DIR="/tmp/neurodesktop-jupyterlab-startup-${_startup_uid}"
if [ -L "$STARTUP_STATE_DIR" ]; then
    echo "[WARN] Refusing symlinked startup state dir ${STARTUP_STATE_DIR}; using private runtime dir." >&2
    STARTUP_STATE_DIR="$(mktemp -d "/tmp/neurodesktop-jupyterlab-startup-${_startup_uid}.XXXXXX")"
    chmod 0700 "$STARTUP_STATE_DIR" 2>/dev/null || true
else
    mkdir -m 0700 "$STARTUP_STATE_DIR" 2>/dev/null || true
    if [ ! -d "$STARTUP_STATE_DIR" ] || [ -L "$STARTUP_STATE_DIR" ] || [ "$(stat -c '%u' "$STARTUP_STATE_DIR" 2>/dev/null)" != "$_startup_uid" ]; then
        STARTUP_STATE_DIR="$(mktemp -d "/tmp/neurodesktop-jupyterlab-startup-${_startup_uid}.XXXXXX")"
        chmod 0700 "$STARTUP_STATE_DIR" 2>/dev/null || true
    else
        chmod 0700 "$STARTUP_STATE_DIR" 2>/dev/null || true
    fi
fi
STARTUP_LOCK_DIR="${STARTUP_STATE_DIR}/lock"
STARTUP_DONE_FILE="${STARTUP_STATE_DIR}/done"
CODESERVER_LOCK_DIR="${STARTUP_STATE_DIR}/codeserver-extensions.lock"
CODESERVER_DONE_FILE="${STARTUP_STATE_DIR}/codeserver-extensions.done"

# Best-effort: install a small set of useful code-server extensions.
ensure_codeserver_extension() {
    local ext_name="$1"
    shift
    local ext_pattern="${1:-${ext_name}-*}"
    if [ "$#" -gt 0 ]; then
        shift
    fi
    if [ "$#" -eq 0 ]; then
        set -- "${ext_name}"
    fi

    local ext_dir="${HOME}/.local/share/code-server/extensions"
    local log_file="${STARTUP_STATE_DIR}/code-server-${ext_name,,}-extension-install.log"

    mkdir -p "${ext_dir}"

    if find "${ext_dir}" -maxdepth 1 -type d -iname "${ext_pattern}" -print -quit | grep -q .; then
        return
    fi

    local ext_id
    for ext_id in "$@"; do
        echo "[INFO] Installing code-server ${ext_name} extension (${ext_id})..."
        if code-server --install-extension "${ext_id}" >"${log_file}" 2>&1; then
            return
        fi
    done

    echo "[WARN] Could not install ${ext_name} extension. Check ${log_file} for details."
}

ensure_codeserver_extensions() {
    if ! command -v code-server >/dev/null 2>&1; then
        return
    fi

    # Prune obsolete extension directories and cached VSIX trash left by
    # earlier sessions, and disable background extension auto-updates on
    # existing homes unless the user explicitly opted in.
    if [ -f /opt/neurodesktop/code_server_ready.py ]; then
        /usr/bin/python3 -I /opt/neurodesktop/code_server_ready.py --prune-extensions || true
    fi

    # Anthropic Claude assistant
    ensure_codeserver_extension "anthropic.claude-code"

    # OpenAI Codex / ChatGPT assistant
    ensure_codeserver_extension "openai.chatgpt"

    # GitHub auth and PR integration
    ensure_codeserver_extension "github.vscode-pull-request-github"

    # Python and Jupyter notebook support
    ensure_codeserver_extension "ms-python.python"
    ensure_codeserver_extension "ms-toolsai.jupyter"

    # CSV table viewer/editor
    ensure_codeserver_extension "ReprEng.csv"

    # NIfTI/medical image viewer
    ensure_codeserver_extension "korbinianeckstein.niivue"

    # slurm extension
    ensure_codeserver_extension "xy-sss.slurm--extension"

    # Clear VSIX archives moved into CachedExtensionVSIXs/.trash during install.
    if [ -f /opt/neurodesktop/code_server_ready.py ]; then
        /usr/bin/python3 -I /opt/neurodesktop/code_server_ready.py --prune-vsix-trash || true
    fi
}

ensure_codeserver_extensions_after_jupyter() {
    if [ -f "$CODESERVER_DONE_FILE" ]; then
        return 0
    fi

    # Kernel-held flock ensures only one waiter/installer runs at a time while
    # automatically releasing on container stop/restart if interrupted mid-wait.
    local lock_status=0
    { mkdir -p "$CODESERVER_LOCK_DIR" && exec 9<"$CODESERVER_LOCK_DIR" && flock -n -E 200 9; } || lock_status=$?
    if [ "$lock_status" -eq 200 ]; then
        return 0
    elif [ "$lock_status" -ne 0 ]; then
        echo "[WARN] Could not lock ${CODESERVER_LOCK_DIR}; continuing code-server extension setup without lock." >&2
    fi

    if [ -f "$CODESERVER_DONE_FILE" ]; then
        exec 9<&- 2>/dev/null || true
        return 0
    fi

    # In Glass mode Jupyter starts on demand rather than at boot, so do not
    # block background extension installs on a server that may not launch.
    # In container mode wait up to 300s (matching HEALTHCHECK --start-period)
    # so first-run VS Code extension downloads/extractions do not contend with
    # slow cold starts, then proceed as a bounded fallback if readiness times out.
    if [ "${NEURODESKTOP_RUNTIME:-container}" != glass ] && [ -f /opt/neurodesktop/wait_for_jupyter.py ]; then
        local -a wait_py=(python3)
        if [ -x /usr/bin/python3 ]; then
            wait_py=(/usr/bin/python3 -I)
        fi
        "${wait_py[@]}" /opt/neurodesktop/wait_for_jupyter.py --timeout 300 9<&- >/dev/null 2>&1 || true
    fi
    ensure_codeserver_extensions 9<&-
    touch "$CODESERVER_DONE_FILE" 2>/dev/null || true
    exec 9<&- 2>/dev/null || true
}

if [ -f "$STARTUP_DONE_FILE" ]; then
    if [ ! -f "$CODESERVER_DONE_FILE" ]; then
        ensure_codeserver_extensions_after_jupyter &
    fi
    echo "[INFO] jupyterlab_startup already completed. Skipping."
    exit 0
fi

if ! mkdir "$STARTUP_LOCK_DIR" 2>/dev/null; then
    echo "[INFO] jupyterlab_startup is already running. Skipping duplicate invocation."
    exit 0
fi

cleanup_startup_lock() {
    rmdir "$STARTUP_LOCK_DIR" 2>/dev/null || true
}
trap cleanup_startup_lock EXIT

# Restore default home directory files (per-file, not bulk copy)
# Each file is copied if missing, or migrated when image defaults are newer.
# Image-installed or user-selected dependency is unavailable in the checkout.
# shellcheck source=/dev/null
source /opt/neurodesktop/restore_home_defaults.sh

# Initialize per-user Guacamole config and random credentials BEFORE Jupyter
# reads jupyter_notebook_config.py - the config's Basic-auth header for the
# /neurodesktop proxy is derived from ${HOME}/.neurodesk/secrets files written
# by this script. Skipping this step would cause Jupyter to send stale
# jovyan/password credentials and result in a 401 from the rotated Guacamole.
if [ "${NEURODESKTOP_RUNTIME:-container}" != glass ] && [ -x /opt/neurodesktop/init_secrets.sh ]; then
    # shellcheck disable=SC1091
    # Image-installed or user-selected dependency is unavailable in the checkout.
    # shellcheck source=/dev/null
    source /opt/neurodesktop/init_secrets.sh || \
        echo "[WARN] init_secrets.sh failed; Guacamole web auth may fall back to the static default."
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

# Home ownership is handled by before_notebook.sh (fix_home_ownership_if_needed).

# Wrap any user-installed Jupyter kernel specs with kernel_wrapper.sh so they
# re-source environment_variables.sh at kernel spawn time. Docker-stacks
# kernels under /opt/conda are wrapped at image build time; this catches
# kernels installed into HOME after the image is built (e.g. via
# `python -m ipykernel install --user --name myenv`).
if [ -d "${HOME}/.local/share/jupyter/kernels" ] || { [ -n "${JUPYTER_DATA_DIR:-}" ] && [ -d "${JUPYTER_DATA_DIR}/kernels" ]; }; then
python3 - <<'PY' 2>/dev/null || true
import json, os
from pathlib import Path

WRAPPER = "/opt/neurodesktop/kernel_wrapper.sh"
home = Path(os.path.expanduser("~"))
candidate_roots = [
    home / ".local/share/jupyter/kernels",
    Path(os.environ.get("JUPYTER_DATA_DIR", "")) / "kernels" if os.environ.get("JUPYTER_DATA_DIR") else None,
]

for root in candidate_roots:
    if root is None or not root.is_dir():
        continue
    for spec_file in root.glob("*/kernel.json"):
        try:
            spec = json.loads(spec_file.read_text())
        except (ValueError, OSError, RecursionError):
            continue
        if not isinstance(spec, dict):
            continue
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or argv[0] == WRAPPER:
            continue
        spec["argv"] = [WRAPPER] + argv
        try:
            spec_file.write_text(json.dumps(spec, indent=1))
            print(f"[INFO] Wrapped user kernel spec: {spec_file}")
        except OSError:
            pass
PY
fi

sanitize_jupyterlab_workspaces() {
    local workspace_dir="${HOME}/.jupyter/lab/workspaces"
    [ -d "${workspace_dir}" ] || return 0

    python3 - "${workspace_dir}" <<'PYTHON'
import json
import os
from pathlib import Path
import stat
import sys
import time

suffix = f".invalid-{time.strftime('%Y%m%d%H%M%S')}-{os.getpid()}"
for workspace in Path(sys.argv[1]).glob("*.jupyterlab-workspace"):
    try:
        if not stat.S_ISREG(workspace.lstat().st_mode):
            continue
        with workspace.open(encoding="utf-8") as stream:
            json.load(stream)
    except (ValueError, OSError, RecursionError):
        backup = workspace.with_name(workspace.name + suffix)
        try:
            workspace.rename(backup)
            print(f"[WARN] Invalid JupyterLab workspace JSON detected. Moved {workspace} to {backup}.")
        except OSError:
            try:
                workspace.unlink(missing_ok=True)
                print(f"[WARN] Invalid JupyterLab workspace JSON detected. Removed {workspace}.")
            except OSError:
                print(f"[WARN] Unable to quarantine invalid JupyterLab workspace {workspace}.")
PYTHON
}

sanitize_jupyterlab_workspaces

ensure_jupyterlab_page_config() {
    local labconfig_dir="${HOME}/.jupyter/labconfig"
    local page_config="${labconfig_dir}/page_config.json"
    local supporter_flag="${HOME}/.config/neurodesk_supporter"
    local updater_script="/opt/neurodesktop/update_page_config.py"

    mkdir -p "${labconfig_dir}" 2>/dev/null || true

    if [ ! -f "${updater_script}" ]; then
        echo "[WARN] ${updater_script} not found."
        return
    fi

    if ! python3 "${updater_script}" "${page_config}" "${supporter_flag}" >/dev/null 2>&1
    then
        echo "[WARN] Failed to ensure JupyterLab page config in ${page_config}."
    fi
}

ensure_jupyterlab_page_config

# Fix jupyter-sshd-proxy host key permissions (generated on first use without explicit chmod)
if [ -f "${HOME}/.ssh/jupyter_sshd_hostkey" ]; then
    chmod 600 "${HOME}/.ssh/jupyter_sshd_hostkey"
fi
if [ -f "${HOME}/.ssh/jupyter_sshd_hostkey.pub" ]; then
    chmod 644 "${HOME}/.ssh/jupyter_sshd_hostkey.pub"
fi

# Pre-generate the SSH keypairs guacamole.sh needs for the SFTP side-channel
# so the first desktop open does not pay two RSA-4096 generations (~3s).
# ensure_ssh_keys.sh serialises against a concurrent guacamole.sh via flock.
if [ -x /opt/neurodesktop/ensure_ssh_keys.sh ]; then
    /opt/neurodesktop/ensure_ssh_keys.sh >/dev/null 2>&1 &
fi

# Create a symlink in home if /data is mounted
if mountpoint -q /data; then
    if [ ! -L "${HOME}/data" ]; then
        ln -s /data "${HOME}/"
    fi
fi

# Returns success if directory exists and has no entries.
dir_is_empty() {
    local dir="$1"
    [ -d "$dir" ] && [ -z "$(find "$dir" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]
}

NEURODESKTOP_HOME_STORAGE="${HOME}/neurodesktop-storage"
NEURODESKTOP_ROOT_STORAGE="/neurodesktop-storage"

# Create/repair neurodesktop-storage links.
if mountpoint -q "${NEURODESKTOP_ROOT_STORAGE}"; then
    if [ -L "${NEURODESKTOP_HOME_STORAGE}" ]; then
        :
    elif [ ! -e "${NEURODESKTOP_HOME_STORAGE}" ]; then
        ln -s "${NEURODESKTOP_ROOT_STORAGE}/" "${NEURODESKTOP_HOME_STORAGE}"
    elif dir_is_empty "${NEURODESKTOP_HOME_STORAGE}"; then
        rmdir "${NEURODESKTOP_HOME_STORAGE}" \
            && ln -s "${NEURODESKTOP_ROOT_STORAGE}/" "${NEURODESKTOP_HOME_STORAGE}"
    else
        echo "[WARN] ${NEURODESKTOP_HOME_STORAGE} exists and is not a symlink; leaving it unchanged."
    fi
else
    if [ ! -d "${NEURODESKTOP_HOME_STORAGE}" ]; then
        mkdir -p "${NEURODESKTOP_HOME_STORAGE}/containers"
    fi

    # Root startup links /neurodesktop-storage to this home when it is unmounted.

fi

# Create a symlink to the neurodesktop-storage directory if it doesn't exist yet:
# Neurocommand also uses a real directory here for its bundled module files.
if [ ! -e "/neurocommand/local/containers" ] && [ ! -L "/neurocommand/local/containers" ]; then
  ln -sT "${NEURODESKTOP_LOCAL_CONTAINERS:-/neurodesktop-storage/containers}" "/neurocommand/local/containers"
fi

# ensure overlay directory exists
mkdir -p /tmp/apptainer_overlay

# ensure goose config directory exists
mkdir -p "${HOME}/.config/goose"

# ensure opencode config directory exists
mkdir -p "${HOME}/.config/opencode"

# Align Notebook Intelligence's provider/model with the model selected in
# OpenCode (~/.config/opencode/opencode.json) and inject NEURODESK_API_KEY
# from env or ~/.bashrc if available.
if [ -x /opt/neurodesktop/nbi_setup.sh ]; then
    /opt/neurodesktop/nbi_setup.sh --no-refresh || \
        echo "[WARN] nbi_setup.sh failed; Notebook Intelligence may require manual configuration."
fi

ensure_codeserver_extensions_after_jupyter &

# Conda shell hooks are already provided by the base image/defaults.
# Avoid mutating shell config on each startup.

if [ "${NEURODESKTOP_RUNTIME:-container}" != glass ]; then
# Setup VNC directory and ensure files exist (should be restored from defaults)
echo "[INFO] Setting up VNC..."
mkdir -p "${HOME}/.vnc"
if sudo -n true 2>/dev/null; then
    if ! is_apptainer_runtime; then
        sudo -n chown "${NB_USER}" "${HOME}/.vnc" 2>/dev/null || true
    fi
fi

# Generate VNC password if not existing (fallback if restore failed)
if [ ! -f "${HOME}/.vnc/passwd" ]; then
    echo "[INFO] Generating VNC password (not found in restored defaults)..."
    /usr/bin/printf '%s\n%s\n%s\n' 'password' 'password' 'n' | vncpasswd
fi

# Create xstartup if not existing (fallback if restore failed)
if [ ! -f "${HOME}/.vnc/xstartup" ]; then
    echo "[INFO] Creating VNC xstartup (not found in restored defaults)..."
    # Keep command substitution literal for the generated xstartup script.
    # shellcheck disable=SC2016
    printf '%s\n' '#!/bin/sh' 'eval "$(dbus-launch --sh-syntax)"' 'export DBUS_SESSION_BUS_ADDRESS' '/usr/bin/startlxde' 'vncconfig -nowin -noiconic &' > "${HOME}/.vnc/xstartup"
fi

# Ensure correct permissions
chmod 600 "${HOME}/.vnc/passwd" 2>/dev/null || true
chmod +x "${HOME}/.vnc/xstartup"

# echo "[INFO] VNC setup complete. Contents of ${HOME}/.vnc:"
# ls -la "${HOME}/.vnc/"

fi

touch "$STARTUP_DONE_FILE"
