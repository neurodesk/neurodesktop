#!/bin/bash
# Activate conda, unless entrypoint.sh left that to user_entrypoint.sh.
if [ "${EUID}" -ne 0 ] || [ -z "${NEURODESKTOP_USER_PATH+x}" ]; then
    if [ -r /opt/neurodesktop/activate_conda_base.sh ]; then
        # shellcheck source=/dev/null
        . /opt/neurodesktop/activate_conda_base.sh
        neurodesktop_activate_conda_base
    elif command -v conda >/dev/null 2>&1; then
        eval "$(conda shell.bash hook)"
    fi
fi
