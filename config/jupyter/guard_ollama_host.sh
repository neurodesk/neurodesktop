#!/bin/bash
# Sourced by before_notebook.sh so the guarded endpoint reaches Jupyter.

# Guard against a black-holed OLLAMA_HOST. notebook_intelligence probes the
# Ollama API synchronously while Jupyter loads its server extensions, and a
# host that silently drops packets (e.g. host.docker.internal without a route
# on Linux) blocks server startup for 60s+. When the configured endpoint is
# not reachable within 1s, repoint this server process at 127.0.0.1, which
# refuses instantly (or is correct anyway when a local Ollama is running).
# Keep --disable as curl's first argument so startup probes ignore user curl
# configuration files.
if [ -n "${OLLAMA_HOST:-}" ]; then
	_ollama_display="${OLLAMA_HOST}"
	if [[ "${_ollama_display}" =~ ^(https?://)[^/@]+@(.+)$ ]]; then
		_ollama_display="${BASH_REMATCH[1]}***@${BASH_REMATCH[2]}"
	fi
	if [[ ! "${OLLAMA_HOST}" =~ ^https?://[^[:space:][:cntrl:]]+$ ]]; then
		echo "[INFO] OLLAMA_HOST has an unsupported scheme or syntax; using http://127.0.0.1:11434 for the Jupyter server."
		export OLLAMA_HOST="http://127.0.0.1:11434"
	elif ! curl --disable -so /dev/null --connect-timeout 1 --max-time 2 --proto =http,https -- "${OLLAMA_HOST%/}/api/version" 2>/dev/null; then
		echo "[INFO] OLLAMA_HOST=${_ollama_display} is unreachable; using http://127.0.0.1:11434 for the Jupyter server so extension startup cannot block on it."
		export OLLAMA_HOST="http://127.0.0.1:11434"
	fi
	unset _ollama_display
fi
