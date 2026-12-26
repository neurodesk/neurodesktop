#!/bin/bash
# Activate conda, unless entrypoint.sh left that to user_entrypoint.sh.
if [ "${EUID}" -ne 0 ] || [ -z "${NEURODESKTOP_USER_PATH+x}" ]; then
    eval "$(conda shell.bash hook)"
fi
