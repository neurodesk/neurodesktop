"""Installed commands and Unix-socket isolation, including a second UID as root."""

import os
from pathlib import Path
import pwd
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
from types import SimpleNamespace

import pytest

from testlib import resolve_source


def notebook_command(*arguments):
    if os.geteuid() == 0:
        return ["runuser", "-u", os.environ.get("NB_USER", "jovyan"), "--", *arguments]
    return list(arguments)


def test_restricted_sudo_rejects_shells_and_apt_overrides():
    if any(os.environ.get(name) for name in (
        "APPTAINER_CONTAINER", "SINGULARITY_CONTAINER", "APPTAINER_NAME", "SINGULARITY_NAME",
    )) or Path("/.apptainer.d").exists() or Path("/.singularity.d").exists():
        pytest.skip("Unprivileged HPC startup cannot grant container sudo permissions")
    if os.environ.get("GRANT_SUDO", "packages") != "packages":
        pytest.skip("Requires the package-only sudo profile")
    allowed = subprocess.run(notebook_command("sudo", "-n", "-l", "/usr/local/bin/apt", "install", "curl"),
                             capture_output=True)
    assert allowed.returncode == 0, allowed.stderr.decode()
    rm_helper = Path("/usr/local/libexec/neurodesktop/sudo-bin/rm")
    assert rm_helper.stat().st_uid == 0
    assert rm_helper.stat().st_mode & 0o022 == 0
    assert rm_helper.read_text().splitlines()[0] == "#!/usr/bin/python3 -I"
    assert shutil.which("rm") != str(rm_helper)
    allowed_rm = subprocess.run(
        notebook_command("sudo", "-n", "-l", str(rm_helper)),
        capture_output=True,
    )
    assert allowed_rm.returncode == 0, allowed_rm.stderr.decode()
    for arguments in (
        ["/bin/sh", "-c", "true"], ["/usr/bin/apt-get", "update"],
        ["/bin/bash", "-c", "true"], ["/usr/bin/git", "--version"],
        ["/usr/bin/rm", "--version"], ["/bin/rm", "--version"],
        ["-l", "/opt/neurodesktop/startup_security.py"],
        ["/usr/local/bin/apt", "install", "-o", "APT::Update::Pre-Invoke::=/bin/sh"],
        ["/usr/local/bin/apt", "install", "/tmp/package.deb"],
    ):
        result = subprocess.run(notebook_command("sudo", "-n", *arguments), capture_output=True)
        assert result.returncode != 0, arguments
    blocked_rm = subprocess.run(
        notebook_command("sudo", "-n", "rm", "-rf", "/etc/hosts"),
        capture_output=True,
        text=True,
    )
    assert blocked_rm.returncode != 0
    assert "Refusing to remove" in blocked_rm.stderr, blocked_rm.stderr
    assert Path("/etc/hosts").exists()

    if os.geteuid() == 0:
        account = pwd.getpwnam(os.environ.get("NB_USER", "jovyan"))
        home = Path(account.pw_dir)
        target = Path(tempfile.mkdtemp(prefix=".neurodesktop-sudo-rm-test-", dir=home))
        nested = target / "root-owned"
        nested.mkdir(mode=0o700)
        secret = nested / "locked.txt"
        secret.write_text("root-owned")
        secret.chmod(0o600)
        try:
            removed = subprocess.run(
                notebook_command("sudo", "-n", "rm", "-rf", "--", str(target)),
                capture_output=True,
                text=True,
            )
            assert removed.returncode == 0, removed.stderr
            assert not target.exists()
        finally:
            if target.exists():
                shutil.rmtree(target)


def test_neurodesk_update_launcher_and_checkout_permissions():
    helper = Path("/usr/local/bin/neurodesk-update")
    assert helper.stat().st_uid == 0
    assert helper.stat().st_mode & 0o022 == 0
    assert helper.read_text().splitlines()[0] == "#!/usr/bin/python3 -I"
    checkout = Path("/neurocommand")
    launcher = checkout / "local/bin/update.sh"
    assert "/usr/local/bin/neurodesk-update" in launcher.read_text()
    assert os.access(launcher, os.X_OK)
    desktop = Path("/usr/share/applications/neurodesk/update.desktop")
    exec_lines = [line.removeprefix("Exec=") for line in desktop.read_text().splitlines()
                  if line.startswith("Exec=")]
    assert len(exec_lines) == 1, exec_lines
    # neurocommand may pass bash options (menu entries use `bash -i` to load bind paths).
    shell, *options, script = shlex.split(exec_lines[0])
    assert shell == "/bin/bash"
    assert all(option.startswith("-") for option in options), options
    assert script == str(launcher)
    # Foreign-UID HPC startup cannot change ownership of the image checkout.
    if any(os.environ.get(name) for name in (
        "APPTAINER_CONTAINER", "SINGULARITY_CONTAINER", "APPTAINER_NAME", "SINGULARITY_NAME",
    )) or Path("/.apptainer.d").exists() or Path("/.singularity.d").exists():
        return
    account = pwd.getpwnam(os.environ.get("NB_USER", "jovyan"))
    for path in (checkout, checkout / ".git", checkout / "build.sh", launcher):
        assert (path.stat().st_uid, path.stat().st_gid) == (account.pw_uid, account.pw_gid)
    writable = subprocess.run(notebook_command(
        "/usr/bin/python3", "-I", "-c",
        "import os; assert all(os.access(p, os.W_OK) for p in "
        "('/neurocommand', '/neurocommand/.git', '/neurocommand/local/bin'))",
    ), capture_output=True, text=True)
    assert writable.returncode == 0, writable.stderr


def test_neurodesk_update_rejects_root():
    if os.geteuid() != 0:
        pytest.skip("Root refusal is checked by the root image profile")
    result = subprocess.run(["/usr/local/bin/neurodesk-update"],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert "not root" in result.stderr
    assert "Traceback" not in result.stderr


def test_code_server_private_socket_serves_owner_and_rejects_other_uid():
    config = resolve_source("/opt/neurodesktop/jupyter_notebook_config.py.template",
                            "config/jupyter/jupyter_notebook_config.py.template").read_text()
    c = SimpleNamespace(**{name: SimpleNamespace() for name in (
        "ServerProxy", "ServerApp", "FileContentsManager", "ResourceUseDisplay",
    )})
    exec(compile(config, "jupyter_notebook_config.py.template", "exec"), {"c": c})
    server = c.ServerProxy.servers["vscode"]
    assert server["unix_socket"] is True
    with tempfile.TemporaryDirectory(prefix="vscode-security-") as directory:
        root = Path(directory)
        endpoint = root / "vscode.sock"
        command = [part.replace("{unix_socket}", str(endpoint)) for part in server["command"]]
        command.extend(["--user-data-dir", str(root / "data"), "--extensions-dir", str(root / "extensions")])
        with (root / "server.log").open("w+") as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 45
                while not endpoint.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.1)
                log.flush()
                log.seek(0)
                assert endpoint.exists(), log.read()
                # code-server applies --socket-mode only after listen() creates the socket.
                while endpoint.stat().st_mode & 0o777 != 0o600 and time.monotonic() < deadline:
                    time.sleep(0.1)
                assert endpoint.stat().st_mode & 0o777 == 0o600
                assert root.stat().st_mode & 0o777 == 0o700
                status = b"No health response"
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        with socket.socket(socket.AF_UNIX) as client:
                            for operation, argument in (
                                (client.connect, str(endpoint)),
                                (client.sendall, b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"),
                            ):
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError
                                client.settimeout(min(10, remaining))
                                operation(argument)
                            response = b""
                            while b"\r\n" not in response:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError
                                client.settimeout(min(10, remaining))
                                chunk = client.recv(4096)
                                if not chunk:
                                    break
                                response += chunk
                            status = response.split(b"\r\n", 1)[0] if b"\r\n" in response else b"Incomplete health response"
                            if status.split()[1:2] == [b"200"] and time.monotonic() >= deadline:
                                raise TimeoutError
                    except TimeoutError:
                        status = b"Health request timed out"
                    if status.split()[1:2] == [b"200"]:
                        break
                    time.sleep(min(0.1, max(0, deadline - time.monotonic())))
                else:
                    log.seek(0)
                    pytest.fail(f"code-server health check failed: {status!r}; exit={process.poll()}\n{log.read()}")
                if os.geteuid() == 0:
                    other_uid = pwd.getpwnam("nobody").pw_uid
                    probe = (
                        "import os,socket,sys; os.setgroups([]); "
                        f"os.setgid({other_uid}); os.setuid({other_uid}); "
                        "s=socket.socket(socket.AF_UNIX); "
                        "\ntry: s.connect(sys.argv[1])"
                        "\nexcept PermissionError: sys.exit(0)"
                        "\nelse: sys.exit(1)"
                    )
                    result = subprocess.run(["/usr/bin/python3", "-I", "-c", probe, str(endpoint)])
                    assert result.returncode == 0
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
