#!/bin/bash
# Initialize per-user Guacamole config and credentials.
#
# Must run BEFORE JupyterLab loads its config (so the Basic-auth header reads
# the rotated Guacamole web password) and BEFORE guacamole.sh starts Tomcat
# (so Tomcat reads the user-writable mapping file from GUACAMOLE_HOME).
#
# Idempotent: safe to call from both jupyterlab_startup.sh (boot-time) and
# guacamole.sh (first proxy request). Secrets persist across restarts via
# $HOME/.neurodesk/secrets/.
#
# Invocation modes:
#   source /opt/neurodesktop/init_secrets.sh   # exported vars visible to caller
#   /opt/neurodesktop/init_secrets.sh           # standalone (tests)

# NOTE: we do NOT `set -u` at the top level. When this script is sourced from
# jupyterlab_startup.sh the option leaks into the caller and trips on unrelated
# unbound references further down the startup chain (the `$2` crash in the
# backgrounded ensure_codeserver_extensions subshell was an instance of this).
# The critical section below runs inside its own subshell where `set -u` is
# scoped and cannot escape.

_neurodesk_init_secrets() {
    # Intentionally no `set -u` here. Shell options are global, not function-
    # scoped, so enabling nounset persists into the sourcing shell and has
    # crashed jupyterlab_startup.sh on unrelated unbound references (the
    # `line 217: $2: unbound variable` symptom on HPC). All references in this
    # function use `${VAR:-default}` defensive expansion and every failure path
    # returns non-zero explicitly, so nounset was not load-bearing.
    local HOME_DIR="${HOME:-/home/jovyan}"
    local GUACAMOLE_HOME_LOCAL="${GUACAMOLE_HOME:-${HOME_DIR}/.neurodesk/guacamole}"
    local SECRETS_DIR="${HOME_DIR}/.neurodesk/secrets"
    local MAPPING_FILE="${GUACAMOLE_HOME_LOCAL}/user-mapping.xml"
    local PROPERTIES_FILE="${GUACAMOLE_HOME_LOCAL}/guacamole.properties"
    local WEB_USER_FILE="${SECRETS_DIR}/guacamole_web_user"
    local WEB_PASS_FILE="${SECRETS_DIR}/guacamole_web_password"
    local VNC_PASS_FILE="${SECRETS_DIR}/vnc_password"
    local DESKTOP_BACKEND="${NEURODESKTOP_DESKTOP_BACKEND:-both}"
    local MAPPING_TEMPLATE="/etc/guacamole/user-mapping-vnc-rdp.xml"

    while [ "${GUACAMOLE_HOME_LOCAL}" != "/" ] && [ "${GUACAMOLE_HOME_LOCAL%/}" != "${GUACAMOLE_HOME_LOCAL}" ]; do
        GUACAMOLE_HOME_LOCAL="${GUACAMOLE_HOME_LOCAL%/}"
    done
    while [ "${SECRETS_DIR}" != "/" ] && [ "${SECRETS_DIR%/}" != "${SECRETS_DIR}" ]; do
        SECRETS_DIR="${SECRETS_DIR%/}"
    done
    MAPPING_FILE="${GUACAMOLE_HOME_LOCAL}/user-mapping.xml"
    PROPERTIES_FILE="${GUACAMOLE_HOME_LOCAL}/guacamole.properties"
    WEB_USER_FILE="${SECRETS_DIR}/guacamole_web_user"
    WEB_PASS_FILE="${SECRETS_DIR}/guacamole_web_password"
    VNC_PASS_FILE="${SECRETS_DIR}/vnc_password"

    DESKTOP_BACKEND="$(printf '%s' "${DESKTOP_BACKEND}" | tr '[:upper:]' '[:lower:]')"
    case "${DESKTOP_BACKEND}" in
        vnc)
            MAPPING_TEMPLATE="/etc/guacamole/user-mapping-vnc.xml"
            ;;
        rdp|both|all)
            MAPPING_TEMPLATE="/etc/guacamole/user-mapping-vnc-rdp.xml"
            ;;
        *)
            echo "[ERROR] Unsupported NEURODESKTOP_DESKTOP_BACKEND=${NEURODESKTOP_DESKTOP_BACKEND}. Use rdp, vnc, or both." >&2
            return 1
            ;;
    esac

    _neurodesk_require_private_dir() {
        local dir="$1"
        if [ -L "${dir}" ] || [ ! -d "${dir}" ] || ! chmod 700 "${dir}"; then
            echo "[ERROR] Guacamole state directory is not a private directory (check ownership/permissions): ${dir}" >&2
            return 1
        fi
    }

    _neurodesk_require_safe_file() {
        local path="$1"
        local links
        if { [ -e "${path}" ] || [ -L "${path}" ]; } \
            && { [ ! -f "${path}" ] || [ -L "${path}" ]; }; then
            echo "[ERROR] Refusing unsafe Guacamole credential file: ${path}" >&2
            return 1
        fi
        if [ -f "${path}" ]; then
            links="$(stat -c '%h' -- "${path}" 2>/dev/null || echo 0)"
            if [ "${links}" -ne 1 ]; then
                echo "[ERROR] Refusing unsafe Guacamole credential file: ${path}" >&2
                return 1
            fi
        fi
    }

    local NEURODESK_DIR="${HOME_DIR}/.neurodesk"
    if [ -L "${NEURODESK_DIR}" ] || [ -L "${GUACAMOLE_HOME_LOCAL}" ] || [ -L "${SECRETS_DIR}" ]; then
        echo "[ERROR] Refusing linked Guacamole state directory." >&2
        return 1
    fi
    if ! mkdir -p "${GUACAMOLE_HOME_LOCAL}" "${SECRETS_DIR}"; then
        echo "[ERROR] Failed to create private Guacamole state directories." >&2
        return 1
    fi
    if [ -L "${NEURODESK_DIR}" ]; then
        echo "[ERROR] Refusing linked Guacamole state directory: ${NEURODESK_DIR}" >&2
        return 1
    fi
    _neurodesk_require_private_dir "${GUACAMOLE_HOME_LOCAL}" || return 1
    _neurodesk_require_private_dir "${SECRETS_DIR}" || return 1

    _neurodesk_random_token() {
        local length="${1:-24}"
        if command -v openssl >/dev/null 2>&1; then
            openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | head -c "${length}"
        elif [ -r /dev/urandom ]; then
            LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c "${length}"
        else
            date +%s%N | sha256sum | head -c "${length}"
        fi
    }

    _neurodesk_load_or_create_secret() {
        local path="$1"
        local length="${2:-24}"
        local secret
        _neurodesk_require_safe_file "${path}" || return 1
        if [ -s "${path}" ]; then
            secret="$(cat "${path}")" || return 1
            # Older container builds may have written a longer-than-requested
            # value (e.g. 24-char VNC token that got truncated inconsistently
            # between vncpasswd and libguac-client-vnc). Regenerate in that
            # case so the file always matches the current length contract.
            if [ "${#secret}" -ne "${length}" ]; then
                secret="$(_neurodesk_random_token "${length}")"
                ( umask 077 && printf '%s' "${secret}" > "${path}" ) || return 1
            fi
        else
            secret="$(_neurodesk_random_token "${length}")"
            ( umask 077 && printf '%s' "${secret}" > "${path}" ) || return 1
        fi
        if ! chmod 600 "${path}"; then
            echo "[ERROR] Failed to make Guacamole credential owner-only: ${path}" >&2
            return 1
        fi
        printf '%s' "${secret}"
    }

    # Validate and load persistent secrets before rewriting user-mapping.xml so
    # an unsafe credential path fails closed without seeding template defaults.
    local web_user="${NB_USER:-jovyan}"
    _neurodesk_require_safe_file "${WEB_USER_FILE}" || return 1
    if [ ! -s "${WEB_USER_FILE}" ]; then
        ( umask 077 && printf '%s' "${web_user}" > "${WEB_USER_FILE}" ) || return 1
    else
        web_user="$(cat "${WEB_USER_FILE}")" || return 1
    fi
    if ! chmod 600 "${WEB_USER_FILE}"; then
        echo "[ERROR] Failed to make Guacamole credential owner-only (check file ownership): ${WEB_USER_FILE}" >&2
        return 1
    fi

    local web_password vnc_password
    web_password="$(_neurodesk_load_or_create_secret "${WEB_PASS_FILE}" 24)" || return 1
    # VNC's VncAuth is DES-based with a fixed 8-byte key: vncpasswd and every
    # libvnc client truncate past 8 anyway, so generating longer strings just
    # introduces a risk of mismatched truncation between the Xvnc stored value
    # and what Guacamole sends. Keep it at exactly 8 random alphanumerics.
    vnc_password="$(_neurodesk_load_or_create_secret "${VNC_PASS_FILE}" 8)" || return 1

    # Re-seed user-mapping.xml from the build-time template on every run via a
    # private sibling temp file, then atomically replace MAPPING_FILE only after
    # both RDP credentials and the rotated <authorize> attributes are stamped.
    # This ensures a failing run or concurrent Tomcat reload never observes the
    # template's default jovyan/password credentials in the live mapping.
    if [ ! -f "${MAPPING_TEMPLATE}" ]; then
        echo "[ERROR] Guacamole template ${MAPPING_TEMPLATE} not found." >&2
        return 1
    fi
    _neurodesk_require_safe_file "${MAPPING_FILE}" || return 1
    _neurodesk_require_safe_file "${PROPERTIES_FILE}" || return 1

    # Seed properties pointing at the user-writable mapping file before
    # publishing the mapping so a properties failure never leaves partial state.
    if [ ! -s "${PROPERTIES_FILE}" ]; then
        (
            umask 077
            {
                echo "user-mapping: ${MAPPING_FILE}"
                echo "guacd-hostname: 127.0.0.1"
                echo "guacd-port: 4822"
            } > "${PROPERTIES_FILE}"
        ) || {
            echo "[ERROR] Failed to write ${PROPERTIES_FILE}" >&2
            return 1
        }
    fi
    if ! chmod 600 "${PROPERTIES_FILE}"; then
        echo "[ERROR] Failed to make ${PROPERTIES_FILE} owner-only (check file ownership)." >&2
        return 1
    fi

    local tmp_mapping
    tmp_mapping="$(umask 077 && mktemp "${GUACAMOLE_HOME_LOCAL}/.user-mapping.XXXXXX")" || {
        echo "[ERROR] Failed to create private temporary mapping in ${GUACAMOLE_HOME_LOCAL}" >&2
        return 1
    }
    if ! ( umask 077 && cp "${MAPPING_TEMPLATE}" "${tmp_mapping}" ); then
        rm -f "${tmp_mapping}"
        echo "[ERROR] Failed to copy ${MAPPING_TEMPLATE} to ${tmp_mapping}" >&2
        return 1
    fi

    # Only root startup provisions the OS account. Shared-host sessions must
    # never reuse a template password or change a host account's credentials.
    # Web credentials are passed via private process environment variables
    # rather than command-line arguments so they never appear in /proc/*/cmdline.
    local rdp_credentials
    rdp_credentials="/run/neurodesktop/rdp/$(id -u)"
    if ! _NEURODESK_WEB_USER="${web_user}" _NEURODESK_WEB_PASS="${web_password}" \
        _NEURODESK_DESKTOP_BACKEND="${DESKTOP_BACKEND}" \
        python3 - "${tmp_mapping}" "${rdp_credentials}" <<'PY'
import os
from pathlib import Path
import pwd
import sys
from xml.etree import ElementTree

mapping = Path(sys.argv[1])
credentials = Path(sys.argv[2])
web_user = os.environ["_NEURODESK_WEB_USER"]
web_pass = os.environ["_NEURODESK_WEB_PASS"]
desktop_backend = os.environ.get("_NEURODESK_DESKTOP_BACKEND", "both")
tree = ElementTree.parse(mapping)
try:
    username = (credentials / "username").read_text()
    password = (credentials / "password").read_text()
    if username != pwd.getpwuid(os.getuid()).pw_name or not password:
        raise ValueError("RDP credential does not match this user")
except (OSError, ValueError):
    password = None
authorizes = tree.getroot().findall("authorize")
if not authorizes:
    raise RuntimeError("Guacamole template contains no <authorize> element")
for authorize in authorizes:
    authorize.set("username", web_user)
    authorize.set("password", web_pass)
    for connection in list(authorize):
        protocol = (connection.findtext("protocol") or "").strip()
        if protocol == "vnc" and desktop_backend == "rdp":
            authorize.remove(connection)
            continue
        if protocol != "rdp":
            continue
        if password is None:
            authorize.remove(connection)
        else:
            for param in connection.findall("param"):
                if param.get("name") == "username":
                    param.text = username
                elif param.get("name") == "password":
                    param.text = password
tree.write(mapping, encoding="unicode")
PY
    then
        rm -f "${tmp_mapping}"
        echo "[ERROR] Failed to render Guacamole mapping credentials." >&2
        return 1
    fi

    if ! chmod 600 "${tmp_mapping}" || ! mv -f "${tmp_mapping}" "${MAPPING_FILE}"; then
        rm -f "${tmp_mapping}"
        echo "[ERROR] Failed to publish private ${MAPPING_FILE}" >&2
        return 1
    fi

    # Stamp ${HOME}/.vnc/passwd from the rotated token immediately, not lazily
    # at first Neurodesktop click. restore_home_defaults.sh migrates the build-
    # time .vnc/passwd (hash of literal "password") into $HOME on every start
    # whenever the image default is newer, which creates a cross-user auth
    # window on shared HPC nodes between container boot and the user opening
    # the desktop. Keeping .vnc/passwd in sync with the rotated secret from
    # the first second of the session closes that window.
    local vnc_dir="${HOME_DIR}/.vnc"
    local vnc_passwd_file="${vnc_dir}/passwd"
    if [ ! -L "${vnc_dir}" ] && mkdir -p "${vnc_dir}" 2>/dev/null && chmod 700 "${vnc_dir}" 2>/dev/null; then
        if command -v vncpasswd >/dev/null 2>&1; then
            # `vncpasswd -f` reads plaintext on stdin and writes the DES-obfuscated
            # form Xvnc expects. We do NOT have an interactive fallback here on
            # purpose: plain `vncpasswd` (without -f) reads via getpass() from
            # /dev/tty and cannot be fed via a pipe, so piping would silently
            # write a garbage hash and break VNC auth with CLIENT_UNAUTHORIZED.
            local tmp_passwd
            tmp_passwd="$(umask 077 && mktemp "${vnc_dir}/.passwd.tmp.XXXXXX" 2>/dev/null)" || tmp_passwd=""
            if [ -n "${tmp_passwd}" ] \
                && [ ! -d "${vnc_passwd_file}" ] \
                && ( umask 077 && printf '%s\n' "${vnc_password}" | vncpasswd -f > "${tmp_passwd}" 2>/dev/null ) \
                && [ -s "${tmp_passwd}" ] \
                && chmod 600 "${tmp_passwd}" \
                && mv -Tf "${tmp_passwd}" "${vnc_passwd_file}"; then
                :
            else
                [ -n "${tmp_passwd}" ] && rm -f "${tmp_passwd}" 2>/dev/null || true
                echo "[WARN] vncpasswd -f failed; guacamole.sh will retry at click time." >&2
            fi
        fi
    fi

    export GUACAMOLE_HOME="${GUACAMOLE_HOME_LOCAL}"
    export NEURODESKTOP_GUACAMOLE_USER="${web_user}"
    export NEURODESKTOP_GUACAMOLE_PASSWORD="${web_password}"
    export NEURODESKTOP_VNC_PASSWORD="${vnc_password}"
    return 0
}

_neurodesk_init_secrets
_neurodesk_init_secrets_status=$?

# Only `exit` when run as a standalone script; when sourced, let the caller
# decide what to do with the non-zero return.
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
    exit "${_neurodesk_init_secrets_status}"
else
    return "${_neurodesk_init_secrets_status}"
fi
