The startup order is currently:

entrypoint.sh -> start.sh (start_notebook.sh -> 10activate-conda-env.sh -> before_notebook.sh -> jupyterlab_startup.sh) -> user_entrypoint.sh -> jupyter_notebook_config.py

When started as root, `entrypoint.sh` saves the incoming `PATH` in `NEURODESKTOP_USER_PATH`, switches root startup to system directories (`/usr/sbin:/usr/bin:/sbin:/bin`), and wraps the container command with `user_entrypoint.sh`. `10activate-conda-env.sh` returns early for that root path, and `user_entrypoint.sh` restores `PATH`, activates conda, and sources `environment_variables.sh` after `start.sh` drops privileges to `NB_USER`. Non-root starts delegate directly to `/usr/local/bin/start.sh`.

But make sure to check this here: https://github.com/jupyter/docker-stacks/blob/main/images/docker-stacks-foundation/start.sh
