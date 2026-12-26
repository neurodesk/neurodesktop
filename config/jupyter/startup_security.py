#!/usr/bin/python3 -I
"""Root startup policy. Never grant users sudo access to this program."""

import errno
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import subprocess
import sys
import tempfile


SUDOERS = Path("/etc/sudoers.d")
STATE = Path("/var/lib/neurodesktop/rdp")
RUNTIME = Path("/run/neurodesktop/rdp")
XRDP_CONFIG = Path("/etc/xrdp/xrdp.ini")
XRDP_RUNTIME = Path("/run/xrdp")
ROOT_STORAGE = Path("/neurodesktop-storage")
GLASS_STORAGE = Path("/vmsh-neurodesktop-storage")
SSHD_RUNTIME = Path("/run/sshd")
NEUROCOMMAND = Path("/neurocommand")
ROOT_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"}


def write_private(path, value, uid=0, gid=0):
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(value)
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def configure_sudo(account, mode):
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*\$?", account.pw_name):
        raise ValueError("Unsupported notebook account name")
    mode = mode.lower()
    if mode not in {"packages", "yes", "y", "true", "1", "no", "n", "false", "0"}:
        raise ValueError("GRANT_SUDO must be packages, yes, or no")
    SUDOERS.mkdir(mode=0o755, exist_ok=True)
    # Remove the base image's grant too, including one left by an older startup.
    (SUDOERS / "added-by-start-script").unlink(missing_ok=True)
    policy = SUDOERS / "notebook"
    # Base-notebook's start.sh writes /etc/sudoers.d/path with a global
    # Defaults secure_path; sort after "path" so the per-user secure_path wins.
    path_policy = SUDOERS / "z-notebook-path"
    policy.unlink(missing_ok=True)
    path_policy.unlink(missing_ok=True)
    if mode in {"no", "n", "false", "0"}:
        return
    if mode == "packages":
        rule = (
            f"{account.pw_name} ALL=(root) NOPASSWD: NOSETENV: "
            f"/usr/local/bin/apt, /usr/local/bin/apt-get, /usr/local/libexec/neurodesktop/sudo-bin/rm\n"
        )
        path_rule = (
            f'Defaults:{account.pw_name} secure_path='
            f'"/usr/local/libexec/neurodesktop/sudo-bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n'
        )
    else:
        rule = f"{account.pw_name} ALL=(ALL) NOPASSWD:ALL\n"
        path_rule = None
    write_private(policy, rule)
    policy.chmod(0o440)
    try:
        subprocess.run(["/usr/sbin/visudo", "-cf", str(policy)], env=ROOT_ENV,
                       check=True, stdout=subprocess.DEVNULL)
        if path_rule is not None:
            write_private(path_policy, path_rule)
            path_policy.chmod(0o440)
            subprocess.run(["/usr/sbin/visudo", "-cf", str(path_policy)], env=ROOT_ENV,
                           check=True, stdout=subprocess.DEVNULL)
    except BaseException:
        policy.unlink(missing_ok=True)
        path_policy.unlink(missing_ok=True)
        raise


def configure_rdp(account, port):
    if not port.isascii() or not port.isdecimal() or not 1024 <= int(port) <= 65535:
        raise ValueError("NEURODESKTOP_RDP_PORT must be a port between 1024 and 65535")
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    state_file = STATE / f"{account.pw_uid}.json"
    if state_file.exists():
        state = json.loads(state_file.read_text())
        if state.get("username") != account.pw_name or not re.fullmatch(r"[a-f0-9]{48}", state.get("password", "")):
            raise ValueError("Invalid saved RDP credential")
    else:
        state = {"username": account.pw_name, "password": secrets.token_hex(24)}
        write_private(state_file, json.dumps(state))
    subprocess.run(["/usr/sbin/chpasswd"],
                   input=f"{account.pw_name}:{state['password']}\n", text=True,
                   env=ROOT_ENV, check=True)
    runtime = RUNTIME / str(account.pw_uid)
    runtime.mkdir(mode=0o755, parents=True, exist_ok=True)
    # /run may be a fresh tmpfs and root's umask may be 077. The user needs
    # traversal to its own private files, without write access to the directory.
    for directory in (RUNTIME.parent, RUNTIME, runtime):
        directory.chmod(0o711)
    # Publish the port only after startup succeeds. Remove any stale readiness
    # marker before retrying; credentials alone do not mean RDP is available.
    (runtime / "port").unlink(missing_ok=True)
    for name, value in state.items():
        write_private(runtime / name, value, account.pw_uid, account.pw_gid)
    try:
        config = XRDP_CONFIG.read_text()
        config, replacements = re.subn(
            r"(?m)^port=.*$", f"port=tcp://127.0.0.1:{port}", config, count=1,
        )
        if replacements != 1:
            raise ValueError("xrdp configuration has no listener port")
        XRDP_CONFIG.write_text(config)
        # A stopped container keeps /run/xrdp/*.pid, and both daemons refuse to
        # start while their PID file exists. Remove each file only when pgrep
        # confirms no process with that exact name is running (exit status 1).
        for daemon in ("xrdp", "xrdp-sesman"):
            pid_file = XRDP_RUNTIME / f"{daemon}.pid"
            if not pid_file.exists():
                continue
            probe = subprocess.run(
                ["/usr/bin/pgrep", "-x", daemon],
                env=ROOT_ENV,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if probe.returncode == 1:
                pid_file.unlink(missing_ok=True)
        subprocess.run(
            ["/usr/sbin/service", "xrdp", "start"],
            env=ROOT_ENV,
            timeout=30,
            check=True,
        )
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print("[WARN] RDP service unavailable; Jupyter and the VNC desktop remain available.", file=sys.stderr)
        return
    write_private(runtime / "port", port, account.pw_uid, account.pw_gid)


def prepare_storage(home, shared=None):
    """Preserve home-backed storage without granting notebook users root access."""
    if ROOT_STORAGE.is_mount():
        return
    target = shared if shared is not None else Path(home) / "neurodesktop-storage"
    if ROOT_STORAGE.is_symlink():
        if shared is not None and ROOT_STORAGE.resolve() != shared.resolve():
            raise ValueError("Existing storage link conflicts with CC share; preserve/migrate it explicitly")
        return
    try:
        if ROOT_STORAGE.is_dir():
            entries = list(ROOT_STORAGE.iterdir())
            legacy = ROOT_STORAGE / "neurodesktop-storage"
            if entries == [legacy] and legacy.is_symlink() and legacy.readlink() == target:
                legacy.unlink()
            ROOT_STORAGE.rmdir()  # Refuse to replace a directory containing user data.
        ROOT_STORAGE.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if shared is not None:
            raise ValueError("Existing storage data conflicts with the CC share; migrate it explicitly") from error
        print("[WARN] Existing root storage was preserved; it could not be linked to the home directory.", file=sys.stderr)


def mount_id(descriptor):
    # A bind mount can have the same device number as the directory around it.
    fields = Path(f"/proc/self/fdinfo/{descriptor}").read_text().split()
    return fields[fields.index("mnt_id:") + 1]


def chown_entry(name, directory, uid, gid, mount):
    """Change the owner of a directory, or of a file without other hard links."""
    try:
        # O_PATH works without permission to read the entry, and does not wait for a named pipe.
        entry = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return  # It was removed after it was listed.
    try:
        metadata = os.fstat(entry)
        if not stat.S_ISDIR(metadata.st_mode) and not (
            stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
        ):
            return
        if (metadata.st_uid, metadata.st_gid) == (uid, gid):
            return
        if mount is not None and mount_id(entry) != mount:
            return
        # fchown does not accept an O_PATH descriptor. This path always leads to the open entry.
        os.chown(f"/proc/self/fd/{entry}", uid, gid)
    finally:
        os.close(entry)


def chown_tree(descriptor, uid, gid, *, one_mount=False, onerror=None):
    """Change the owner of an open directory and its content without following links.

    The directory itself changes last, so an interrupted run is repeated.
    With one_mount, leave everything that is mounted below the directory alone.
    With onerror, report each entry that fails and continue. Without it, raise the
    first failed change and ignore directories that cannot be listed, like os.fwalk.
    """
    mount = mount_id(descriptor) if one_mount else None
    walk = os.fwalk(".", topdown=False, onerror=onerror, follow_symlinks=False, dir_fd=descriptor)
    for _, directories, files, directory in walk:
        if one_mount and mount_id(directory) != mount:
            continue
        for name in directories + files:
            try:
                chown_entry(name, directory, uid, gid, mount)
            except OSError as error:
                error.filename = name
                if onerror is None:
                    raise
                onerror(error)
    os.fchown(descriptor, uid, gid)


def prepare_neurocommand(account):
    metadata = NEUROCOMMAND.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        return
    if (metadata.st_uid, metadata.st_gid) == (account.pw_uid, account.pw_gid):
        return
    descriptor = os.open(NEUROCOMMAND, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        chown_tree(descriptor, account.pw_uid, account.pw_gid)
    finally:
        os.close(descriptor)


def prepare_cvmfs_cache(home):
    """Create HOME/cvmfs_cache for cvmfs:root. Return False if it is not a real directory."""
    # HOME itself may be a link supplied by the runtime, as in Kasm. O_PATH also
    # works if root may enter the directory but not list it, as on some network homes.
    home_descriptor = os.open(home, os.O_PATH | os.O_DIRECTORY)
    try:
        try:
            os.mkdir("cvmfs_cache", 0o755, dir_fd=home_descriptor)
        except FileExistsError:
            pass
        try:
            descriptor = os.open(
                "cvmfs_cache", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_descriptor,
            )
        except OSError as error:
            if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                return False
            raise
        try:
            # The cvmfs user has to reach the cache through HOME. Like chmod 755, keep
            # the bit that makes new files inherit the group of a shared home.
            mode = os.stat(".", dir_fd=home_descriptor).st_mode
            try:
                os.chmod(".", mode & (stat.S_ISUID | stat.S_ISGID) | 0o755, dir_fd=home_descriptor)
            except OSError as error:
                print(f"[WARN] Could not make {home} accessible to CVMFS: {error}", file=sys.stderr)
            failure = None

            def keep_first(error):
                nonlocal failure
                # CVMFS may remove entries during the walk.
                if failure is None and not isinstance(error, FileNotFoundError):
                    failure = error

            owner = pwd.getpwnam("cvmfs").pw_uid
            chown_tree(descriptor, owner, 0, one_mount=True, onerror=keep_first)
            if failure:
                raise failure
        finally:
            os.close(descriptor)
    finally:
        os.close(home_descriptor)
    return True


def cvmfs_cache_command(home):
    """Return 1 only if CVMFS must not use the cache path."""
    try:
        if not prepare_cvmfs_cache(home):
            print(f"[WARN] Refusing CVMFS cache {home}/cvmfs_cache: it is a link or not a directory.", file=sys.stderr)
            return 1
    except (OSError, LookupError, ValueError) as error:
        # Some home file systems do not support ownership changes, and some container
        # runtimes do not report mount IDs. CVMFS may still work.
        print(f"[WARN] Could not fully prepare CVMFS cache {home}/cvmfs_cache: {error}", file=sys.stderr)
    return 0


def main():
    if os.geteuid() != 0:
        raise PermissionError("Security initialization requires root")
    account = pwd.getpwnam(os.environ.get("NB_USER", "jovyan"))
    mode = os.environ.get("NEURODESKTOP_RUNTIME", "container")
    if mode not in {"container", "glass"}:
        raise ValueError("NEURODESKTOP_RUNTIME must be container or glass")
    configure_sudo(account, os.environ.get("GRANT_SUDO", "packages"))
    shared = GLASS_STORAGE if mode == "glass" and GLASS_STORAGE.is_mount() else None
    prepare_storage(account.pw_dir, shared)
    SSHD_RUNTIME.mkdir(mode=0o755, exist_ok=True)
    # Only this exact static service can be activated from the Glass desktop.
    policy = SUDOERS / "neurodesktop-glass-jupyter"
    policy.unlink(missing_ok=True)
    if mode == "glass":
        write_private(policy, f"{account.pw_name} ALL=(root) NOPASSWD: NOSETENV: /usr/bin/systemctl start neurodesktop-jupyter.service\n")
        policy.chmod(0o440)
        subprocess.run(["/usr/sbin/visudo", "-cf", str(policy)], env=ROOT_ENV, check=True,
                       stdout=subprocess.DEVNULL)
    else:
        configure_rdp(account, os.environ.get("NEURODESKTOP_RDP_PORT", "3389"))
    prepare_neurocommand(account)


if __name__ == "__main__":
    if sys.argv[1:2] == ["cvmfs-cache"]:
        raise SystemExit(cvmfs_cache_command(*sys.argv[2:]))
    main()
