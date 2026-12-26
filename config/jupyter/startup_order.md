The startup order is currently:

entrypoint.sh -> start.sh (start_notebook.sh -> 10activate-conda-env.sh -> before_notebook.sh (prepare_home.sh) -> jupyterlab_startup.sh) -> user_entrypoint.sh -> jupyter_notebook_config.py

When started as root, `entrypoint.sh` saves the incoming `PATH` in `NEURODESKTOP_USER_PATH`, switches root startup to system directories (`/usr/sbin:/usr/bin:/sbin:/bin`), and wraps the container command with `user_entrypoint.sh`. `10activate-conda-env.sh` returns early for that root path, and `user_entrypoint.sh` restores `PATH` and activates conda (via `activate_conda_base.sh`, which activates the default `/opt/conda` base environment in bash without spawning `conda` twice and falls back to `conda shell.bash hook` when customized) after `start.sh` drops privileges to `NB_USER`. Other variables exported by root startup and its hooks reach the command, except those that conda activation sets. `before_notebook.sh` runs `prepare_home.sh`, which changes files in the home directory, as `NB_USER` through `runuser`. Root hooks must not change files under `HOME` by path. If a step needs root, use open directory descriptors, as `startup_security.py cvmfs-cache` does. Non-root starts delegate directly to `/usr/local/bin/start.sh`.

But make sure to check this here: https://github.com/jupyter/docker-stacks/blob/main/images/docker-stacks-foundation/start.sh
