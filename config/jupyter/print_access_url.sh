#!/bin/bash
# print_access_url.sh
# Reprint the Jupyter access URL at the end of the startup log.
#
# The ServerApp banner that carries the token URL is printed early and then
# scrolls out of view behind extension and deferred-startup log output, so
# users have to dig through the log to find their login link. This helper is
# launched in the background from before_notebook.sh, waits until the Jupyter
# server actually answers HTTP, lets the startup log burst settle, and then
# prints one final, easy-to-spot access link.
#
# The URL and token are read from the server's own runtime info file
# (jpserver-<pid>.json), so the printed link always matches what the server
# generated. Disable with NEURODESKTOP_PRINT_ACCESS_URL=0.

set -o pipefail

if [ "${EUID:-1}" -eq 0 ]; then
    PATH="/usr/sbin:/usr/bin:/sbin:/bin"
    export PATH
fi

if [ "${NEURODESKTOP_PRINT_ACCESS_URL:-1}" = "0" ]; then
    exit 0
fi

MAX_WAIT="${NEURODESKTOP_ACCESS_URL_MAX_WAIT:-180}"
SETTLE_SECONDS="${NEURODESKTOP_ACCESS_URL_SETTLE:-3}"

# Print each argument as one line ending in CRLF, all in a single write.
# By the time this watcher fires, other startup output may have left the
# container console with ONLCR off, where a bare \n moves down without
# returning to column 0 and the banner renders as a staircase. Explicit
# \r\n is a no-op on a sane console and fixes the raw one; the single
# write keeps concurrent log lines from interleaving mid-banner.
emit_lines() {
    printf '%s\r\n' "$@"
}

# Keep the wait bounded even when a deployment supplies a malformed value.
# Test's integer comparison reports an error for non-numeric or overflowing
# operands and would otherwise leave this background watcher running forever.
if [[ ! "${MAX_WAIT}" =~ ^[0-9]+$ ]] || [ "${#MAX_WAIT}" -gt 6 ]; then
    emit_lines "[WARN] print_access_url.sh: NEURODESKTOP_ACCESS_URL_MAX_WAIT must be an integer from 0 to 999999; no access link printed."
    exit 0
fi

# Newest server info file across the runtime dirs the server may use. The
# watcher can run as root while the server runs as ${NB_USER}, so check both
# HOME-derived locations.
newest_server_info() {
    local dir candidate newest=""
    local -a candidates=()
    for dir in \
        "${JUPYTER_RUNTIME_DIR:-}" \
        "${HOME:-}/.local/share/jupyter/runtime" \
        "/home/${NB_USER:-jovyan}/.local/share/jupyter/runtime"
    do
        if [ -n "${dir}" ] && [ -d "${dir}" ]; then
            for candidate in "${dir}"/jpserver-*.json; do
                # MCP writes jpserver-mcp-<pid>.json in the same directory.
                # Only numeric PID filenames belong to Jupyter ServerApp.
                if [[ "${candidate##*/}" =~ ^jpserver-[0-9]+\.json$ ]]; then
                    candidates+=("${candidate}")
                fi
            done
        fi
    done
    if [ "${#candidates[@]}" -eq 0 ]; then
        return 1
    fi
    for candidate in "${candidates[@]}"; do
        if [ -f "${candidate}" ] && { [ -z "${newest}" ] || [ "${candidate}" -nt "${newest}" ]; }; then
            newest="${candidate}"
        fi
    done
    [ -n "${newest}" ] || return 1
    printf '%s\n' "${newest}"
}

# Emit two lines from the info file: a 127.0.0.1 probe URL and the
# user-facing access URL. Fails (non-zero, no output) on unreadable or
# incomplete files, e.g. one the server is still writing.
urls_from_info() {
    local -a py_cmd=(python3)
    if [ "${EUID:-1}" -eq 0 ] && [ -x /usr/bin/python3 ]; then
        py_cmd=(/usr/bin/python3 -I)
    fi
    "${py_cmd[@]}" - "$1" <<'PY' 2>/dev/null
import json
import os
import re
import stat
import sys

try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as fp:
        meta = os.fstat(fp.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > 65536:
            sys.exit(1)
        raw = fp.read(65537)
        if len(raw) > 65536:
            sys.exit(1)
    info = json.loads(raw)
except (OSError, ValueError):
    sys.exit(1)

if not isinstance(info, dict):
    sys.exit(1)

port = info.get("port")
if type(port) is not int or not 1 <= port <= 65535:
    sys.exit(1)
base_url = info.get("base_url") or "/"
if not isinstance(base_url, str) or not re.fullmatch(r"/[A-Za-z0-9._~/-]*", base_url):
    sys.exit(1)
if not base_url.endswith("/"):
    base_url += "/"

access = f"http://localhost:{port}{base_url}lab"
token = info.get("token") or ""
if not isinstance(token, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
    sys.exit(1)
if token:
    access += f"?token={token}"

print(f"http://127.0.0.1:{port}{base_url}")
print(access)
PY
}

WAITED=0
PROBE_URL=""
while :; do
    INFO_FILE="$(newest_server_info || true)"
    if [ -n "${INFO_FILE}" ]; then
        URLS="$(urls_from_info "${INFO_FILE}")"
        PROBE_URL="$(printf '%s\n' "${URLS}" | sed -n 1p)"
        # Any HTTP response (even a redirect to the login page) means the
        # server is up; no -f so status codes do not matter.
        if [ -n "${PROBE_URL}" ] && \
            curl -so /dev/null --noproxy "*" --proto =http,https --connect-timeout 1 --max-time 2 -- "${PROBE_URL}"; then
            break
        fi
    fi
    if [ "${WAITED}" -ge "${MAX_WAIT}" ]; then
        emit_lines "[WARN] print_access_url.sh: Jupyter did not answer within ${MAX_WAIT}s; no access link printed."
        exit 0
    fi
    sleep 1
    WAITED=$((WAITED + 1))
done

# Let the extension/startup log burst finish so the link lands last.
sleep "${SETTLE_SECONDS}"

# Re-resolve after the wait: a restarted server may have written a newer
# info file (with a new token) in the meantime.
INFO_FILE="$(newest_server_info || true)"
ACCESS_URL=""
if [ -n "${INFO_FILE}" ]; then
    ACCESS_URL="$(urls_from_info "${INFO_FILE}" | sed -n 2p)"
fi
if [ -z "${ACCESS_URL}" ]; then
    ACCESS_URL="$(printf '%s\n' "${URLS}" | sed -n 2p)"
fi
if [ -z "${ACCESS_URL}" ]; then
    emit_lines "[WARN] print_access_url.sh: could not determine the Jupyter access URL."
    exit 0
fi

emit_lines \
    "" \
    "==========================================================================" \
    " Neurodesktop is ready. Open this link in your browser:" \
    "" \
    "     ${ACCESS_URL}" \
    "" \
    "=========================================================================="
