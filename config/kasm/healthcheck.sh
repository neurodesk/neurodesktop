#!/bin/bash
set -e
pgrep -x 'Xvnc|Xkasmvnc' >/dev/null
pgrep -x lxsession >/dev/null
printf 'user = "kasm_user:%s"\n' "${VNC_PW}" | curl --config - --fail --insecure --silent --output /dev/null --max-time 3 \
    "https://127.0.0.1:${NO_VNC_PORT:-6901}/"
curl --fail --silent --output /dev/null --max-time 3 http://127.0.0.1:8888/login
