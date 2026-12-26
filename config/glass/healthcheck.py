#!/usr/bin/python3
"""Jupyter health in containers; display health in explicit Glass mode."""
import os
import pwd
import socket

DISPLAY_SOCKET = "/tmp/.X11-unix/X0"
DOCKER_HEALTHCHECK = "/etc/jupyter/docker_healthcheck.py"


def drop_to_notebook_user():
    """Run the container health check as the notebook user."""
    if os.geteuid() != 0:
        return
    user = os.environ.get("NB_USER", "jovyan")
    if user == "root":
        return
    account = pwd.getpwnam(user)
    # Startup recreates the account when NB_UID or NB_GID changes. A process
    # running under the old IDs would block that, so fail until they match.
    for name, actual in (("NB_UID", account.pw_uid), ("NB_GID", account.pw_gid)):
        if int(os.environ.get(name, actual)) != actual:
            raise RuntimeError(f"{user} does not have the configured {name} yet")
    os.initgroups(account.pw_name, account.pw_gid)
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)


def main():
    mode = os.environ.get("NEURODESKTOP_RUNTIME", "container")
    if mode == "container":
        drop_to_notebook_user()
        os.execv(DOCKER_HEALTHCHECK, ["docker_healthcheck.py"])
    elif mode == "glass":
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(1)
            connection.connect(DISPLAY_SOCKET)
    else:
        raise ValueError("Unknown Neurodesktop runtime mode")


if __name__ == "__main__":
    main()
