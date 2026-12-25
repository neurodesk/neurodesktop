#!/bin/bash
set -e

# Image-installed or user-selected dependency is unavailable in the checkout.
# shellcheck source=/dev/null
source /opt/neurodesktop/environment_variables.sh
mkdir -p "$HOME/.jupyter"
jupyter_log="$HOME/.jupyter/kasm-jupyter.log"
# Jupyter logs its access token. Replace any earlier log with a new private file:
# changing its mode would not stop a reader who already has it open.
new_log=$(mktemp "$jupyter_log.XXXXXX")
mv -fT "$new_log" "$jupyter_log"
jupyter lab --ip=127.0.0.1 --port=8888 --no-browser > "$jupyter_log" 2>&1 &
jupyter_pid=$!
startlxde &
desktop_pid=$!
trap 'kill "$jupyter_pid" "$desktop_pid" 2>/dev/null || true' EXIT
trap 'exit 0' TERM INT
wait -n "$jupyter_pid" "$desktop_pid"
