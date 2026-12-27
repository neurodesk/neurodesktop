#!/usr/bin/python3 -I
"""Root startup policy. Never grant users sudo access to this program."""

import contextlib
import errno
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import ssl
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


def complete_rdp_key(path):
    # xrdp-keygen writes four comma-separated byte arrays in order. A stopped
    # generator can leave even the last line present but incomplete.
    if not path.is_file():
        return False
    lines = path.read_bytes().splitlines()
    if len(lines) != 5 or lines[0] != b"[keys]":
        return False
    fields = (b"pub_exp", b"pub_mod", b"pub_sig", b"pri_exp")
    sizes = []
    for line, name in zip(lines[1:], fields, strict=True):
        if not line.startswith(name + b"="):
            return False
        values = line[len(name) + 1:].split(b",")
        if not all(re.fullmatch(rb"0x[0-9a-fA-F]{2}", v) for v in values):
            return False
        sizes.append(len(values))
    # xrdp-keygen uses matching modulus and private exponent sizes for 512 and 2048 bits.
    return sizes in ([4, 64, 64, 64], [4, 256, 64, 256])


def ensure_rdp_keys():
    def generate(*args):
        subprocess.run(args, env=ROOT_ENV, umask=0o077, timeout=10, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    rsa = XRDP_CONFIG.with_name("rsakeys.ini")
    if not complete_rdp_key(rsa):
        generate("/usr/bin/xrdp-keygen", "xrdp", str(rsa))
        if not complete_rdp_key(rsa):
            raise ValueError("Incomplete xrdp key")

    cert = XRDP_CONFIG.with_name("cert.pem")
    key = XRDP_CONFIG.with_name("key.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert, key, password=b"")
    except (FileNotFoundError, ssl.SSLError):
        generate("/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-days", "3650", "-subj", "/CN=localhost", "-addext",
                 "subjectAltName=DNS:localhost,IP:127.0.0.1", "-keyout", str(key), "-out", str(cert))
        context.load_cert_chain(cert, key, password=b"")

    # A previous start may have stopped between generation and permission setup.
    for path, owner, group, mode in (
        (rsa, "xrdp", "root", 0o600),
        (key, "root", "ssl-cert", 0o640),
        (cert, "root", "root", 0o644),
    ):
        shutil.chown(path, owner, group)
        path.chmod(mode)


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
        ensure_rdp_keys()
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
    except (OSError, LookupError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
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


def prepare_neurocommand(account):
    metadata = NEUROCOMMAND.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        return
    if (metadata.st_uid, metadata.st_gid) == (account.pw_uid, account.pw_gid):
        return
    descriptor = os.open(NEUROCOMMAND, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for _, _, files, directory in os.fwalk(".", topdown=False, follow_symlinks=False, dir_fd=descriptor):
            for name in files:
                metadata = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                    try:
                        file_descriptor = os.open(
                            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory,
                        )
                    except OSError as error:
                        if error.errno == errno.ELOOP:
                            continue
                        raise
                    try:
                        metadata = os.fstat(file_descriptor)
                        if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                            os.fchown(file_descriptor, account.pw_uid, account.pw_gid)
                    finally:
                        os.close(file_descriptor)
            os.fchown(directory, account.pw_uid, account.pw_gid)
    finally:
        os.close(descriptor)


def mount_id(descriptor):
    # A bind mount can have the same device number as the directory around it.
    fields = Path(f"/proc/self/fdinfo/{descriptor}").read_text().split()
    return fields[fields.index("mnt_id:") + 1]


def change_owner(descriptor, uid, gid):
    # fchown does not accept an O_PATH descriptor. This path always leads to the open entry.
    os.chown(f"/proc/self/fd/{descriptor}", uid, gid)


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
        if mount_id(entry) != mount:
            return
        change_owner(entry, uid, gid)
    finally:
        os.close(entry)


def chown_content(descriptor, uid, gid, *, topdown, onerror):
    """Change the owner of everything below an open directory without following links.

    Leave everything that is mounted below the directory alone. Pass the error of
    each entry that fails to onerror, and continue.
    """
    mount = mount_id(descriptor)
    walk = os.fwalk(".", topdown=topdown, onerror=onerror, follow_symlinks=False, dir_fd=descriptor)
    for _, directories, files, directory in walk:
        if mount_id(directory) != mount:
            continue
        for name in directories + files:
            try:
                chown_entry(name, directory, uid, gid, mount)
            except OSError as error:
                error.filename = name
                onerror(error)


def open_cvmfs_cache(home_descriptor):
    """Open cvmfs_cache, or create it. Raise NotADirectoryError for a link or a file."""
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open("cvmfs_cache", flags, dir_fd=home_descriptor)
    except FileNotFoundError:
        with contextlib.suppress(FileExistsError):
            os.mkdir("cvmfs_cache", 0o755, dir_fd=home_descriptor)
    return os.open("cvmfs_cache", flags, dir_fd=home_descriptor)


def allow_access_through(home, home_descriptor):
    """Set the mode of HOME like chmod 755, which keeps the setgid bit of a shared home."""
    mode = os.fstat(home_descriptor).st_mode & (stat.S_ISUID | stat.S_ISGID) | 0o755
    try:
        os.chmod(f"/proc/self/fd/{home_descriptor}", mode)
    except OSError as error:
        print(f"[WARN] Could not make {home} accessible to CVMFS: {error.strerror}", file=sys.stderr)


def prepare_cvmfs_cache(home):
    """Create HOME/cvmfs_cache for cvmfs:root, and let the cvmfs user reach it through HOME.

    A step that fails does not prevent the next one. Raise the first error at the end.
    """
    failure = None

    def keep_first(error):
        nonlocal failure
        # CVMFS may remove entries during the walk.
        if failure is None and not isinstance(error, FileNotFoundError):
            failure = error

    descriptor = None
    # HOME itself may be a link supplied by the runtime, as in Kasm. O_PATH also
    # works if root may not list the directory, as on some network homes.
    home_descriptor = os.open(home, os.O_PATH | os.O_DIRECTORY)
    try:
        # Without CAP_DAC_OVERRIDE, root can enter a private home only after its mode changes.
        with contextlib.suppress(PermissionError):
            descriptor = open_cvmfs_cache(home_descriptor)
        allow_access_through(home, home_descriptor)
        if descriptor is None:
            descriptor = open_cvmfs_cache(home_descriptor)
        owner = pwd.getpwnam("cvmfs").pw_uid
        # Without CAP_DAC_OVERRIDE, root can list some directories only before their owner
        # changes, and others only after their group is root. The second pass covers the latter.
        for topdown in (False, True):
            failure = None
            try:
                chown_content(descriptor, owner, 0, topdown=topdown, onerror=keep_first)
            except (OSError, ValueError) as error:
                # Root cannot list the cache, or this container runtime does not report mount IDs.
                keep_first(error)
            change_owner(descriptor, owner, 0)
            if failure is None:
                break
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(home_descriptor)
    if failure is not None:
        raise failure


def cvmfs_cache_command(home):
    """Return 1 only if CVMFS must not use the cache path."""
    try:
        prepare_cvmfs_cache(home)
    except NotADirectoryError:
        print(f"[WARN] Refusing CVMFS cache {home}/cvmfs_cache: it is a link or not a directory.", file=sys.stderr)
        return 1
    except (OSError, LookupError, ValueError) as error:
        # Some home file systems do not support ownership changes. CVMFS may still work.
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
