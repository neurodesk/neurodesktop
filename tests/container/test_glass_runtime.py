"""Installed Glass support. Default Docker suite never starts native services."""
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess

import pytest


def _is_nested_hpc():
    return (
        any(
            os.environ.get(name)
            for name in (
                "APPTAINER_CONTAINER",
                "SINGULARITY_CONTAINER",
                "APPTAINER_NAME",
                "SINGULARITY_NAME",
            )
        )
        or Path("/.apptainer.d").exists()
        or Path("/.singularity.d").exists()
    )


def _minimal_sandbox(root: Path, name: str = "sandbox") -> Path:
    sandbox = root / name
    for directory in ("dev", "proc", "sys", "tmp", "var/tmp", "home", "etc"):
        (sandbox / directory).mkdir(parents=True, exist_ok=True)
    (sandbox / "etc/passwd").write_text(
        f"scientist:x:{os.getuid()}:{os.getgid()}::/home/scientist:/bin/sh\n",
        encoding="utf-8",
    )
    (sandbox / "etc/group").write_text(
        f"scientist:x:{os.getgid()}:\n", encoding="utf-8"
    )
    shell = Path("/bin/sh").resolve()
    dependencies = subprocess.check_output(["ldd", str(shell)], text=True)
    for source in {shell, *(Path(p) for p in re.findall(r"(/[^\s()]+)", dependencies))}:
        destination = sandbox / str(source).lstrip("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        destination.chmod(0o755)
    (sandbox / "bin").mkdir(exist_ok=True)
    shutil.copyfile(shell, sandbox / "bin/sh")
    (sandbox / "bin/sh").chmod(0o755)
    return sandbox


def _clean_apptainer_env(root: Path, *, runtime: str, extra: dict[str, str] | None = None):
    home = root / "home"
    home.mkdir(exist_ok=True)
    cache = root / "cache"
    cache.mkdir(exist_ok=True)
    tmpdir = root / "apptainer-tmp"
    tmpdir.mkdir(exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("APPTAINER", "SINGULARITY", "LIBGL_", "GALLIUM_", "VTEST_")
        )
    }
    # Mirror environment_variables.sh's APPTAINER_HOME default (issue #804):
    # under rootless Podman the mapped host UID from /proc/self/uid_map has no
    # /etc/passwd entry inside the container, so Apptainer aborts with an empty
    # session-directory home unless APPTAINER_HOME is set explicitly.
    env.update(
        HOME=str(home),
        NEURODESKTOP_RUNTIME=runtime,
        APPTAINER_HOME=str(home),
        APPTAINER_CACHEDIR=str(cache),
        APPTAINER_TMPDIR=str(tmpdir),
        APPTAINER_BINDPATH="",
        APPTAINER_BIND="",
        APPTAINER_NV="0",
    )
    env.pop("NEURODESKTOP_DISABLE_VIRGL", None)
    if extra:
        env.update(extra)
    return env


def test_glass_support_is_installed_but_not_enabled_for_container_startup():
    directory = Path("/opt/neurodesktop/glass")
    assert directory.stat().st_mode & 0o777 == 0o755
    assert directory.stat().st_uid == 0
    for name in ("runtime.py", "jupyter.py", "virgl.py", "xorg.conf", "jupyterlab.desktop"):
        path = directory / name
        assert path.stat().st_mode & 0o777 == 0o644, path
        assert path.stat().st_uid == 0, path
        assert path.read_bytes(), path
    for path in (
        "/usr/local/bin/glass-clipboard",
        "/usr/local/bin/glass-resize",
        "/usr/local/bin/neurodesktop-start-jupyter",
        "/usr/lib/xorg/Xorg",
        "/usr/bin/systemctl",
        "/usr/bin/virgl_test_server",
    ):
        assert os.access(path, os.X_OK), path
    assert subprocess.run(
        ["/usr/bin/systemctl", "--version"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.startswith("systemd ")
    units = [
        "/etc/systemd/system/neurodesktop-prepare.service",
        "/etc/systemd/system/neurodesktop-glass.service",
        "/etc/systemd/system/neurodesktop-jupyter.service",
        "/etc/systemd/system/neurodesktop-virgl.service",
        "/etc/systemd/system/glass.target",
    ]
    subprocess.run(
        ["/usr/bin/systemd-analyze", "verify", *units],
        check=True,
        capture_output=True,
    )

    wrapper = Path("/usr/local/libexec/neurodesktop-container-runtime")
    assert wrapper.stat().st_uid == 0
    assert wrapper.stat().st_mode & 0o777 == 0o755

    glass_bin = Path("/opt/neurodesktop/glass/bin")
    assert glass_bin.stat().st_uid == 0
    assert glass_bin.stat().st_mode & 0o777 == 0o755

    for launcher in ("apptainer", "singularity"):
        global_link = Path("/usr/local/bin") / launcher
        assert os.readlink(global_link) == f"/opt/apptainer/bin/{launcher}"
        assert global_link.resolve() == (Path("/opt/apptainer/bin") / launcher).resolve()
        global_version = subprocess.check_output([str(global_link), "--version"], text=True)
        assert global_version.strip()

        glass_link = glass_bin / launcher
        assert glass_link.resolve() == wrapper
        glass_version = subprocess.check_output([str(glass_link), "--version"], text=True)
        assert glass_version.strip() == global_version.strip()

    compatibility_file = Path("/etc/neurodesktop/gpu-containers.tsv")
    assert compatibility_file.stat().st_uid == 0
    assert compatibility_file.stat().st_size == 0
    assert os.access(compatibility_file, os.R_OK)

    # Verify PATH isolation across container, Glass login, sourced non-login, and Jupyter-style shells.
    base_env = {
        "HOME": os.environ.get("HOME", "/home/jovyan"),
        "USER": os.environ.get("USER", "jovyan"),
        "PATH": "/opt/conda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    }
    container_path = subprocess.check_output(
        ["/bin/bash", "-c", "source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1; command -v apptainer"],
        env={**base_env, "NEURODESKTOP_RUNTIME": "container"},
        text=True,
    ).strip()
    assert container_path == "/usr/local/bin/apptainer"

    for shell_flag in ("-c", "-lc"):
        glass_path = subprocess.check_output(
            ["/bin/bash", shell_flag, "source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1; command -v apptainer"],
            env={**base_env, "NEURODESKTOP_RUNTIME": "glass"},
            text=True,
        ).strip()
        assert glass_path == "/opt/neurodesktop/glass/bin/apptainer"

    jupyter_style_path = subprocess.check_output(
        ["/bin/bash", "-c", "command -v apptainer"],
        env={
            **base_env,
            "NEURODESKTOP_RUNTIME": "glass",
            "PATH": "/opt/neurodesktop/glass/bin:/opt/conda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        },
        text=True,
    ).strip()
    assert jupyter_style_path == "/opt/neurodesktop/glass/bin/apptainer"

    assert not Path("/etc/systemd/system/default.target").is_symlink() or (
        "glass.target" not in os.readlink("/etc/systemd/system/default.target")
    )
    assert not Path(
        "/etc/systemd/system/multi-user.target.wants/neurodesktop-glass.service"
    ).exists()


def test_glass_virgl_software_fallback_without_bridge(tmp_path):
    """Without a live VirGL socket, the Glass launchers pass software invocations through."""
    if os.getuid() == 0 or _is_nested_hpc():
        pytest.skip("Requires non-root regular container with user namespaces")
    if Path("/run/neurodesktop-virgl/vtest.sock").exists():
        pytest.skip("Live VirGL bridge socket is active in this environment")

    sandbox = _minimal_sandbox(tmp_path)
    env = _clean_apptainer_env(tmp_path, runtime="glass")
    probe = (
        'printf "SOCK=%s|DRI3=%s|SW=%s|DRV=%s|VTEST=%s\\n" '
        '"$(test -S /tmp/.virgl_test && echo 1 || echo 0)" '
        '"${LIBGL_DRI3_DISABLE:-}" "${LIBGL_ALWAYS_SOFTWARE:-}" '
        '"${GALLIUM_DRIVER:-}" "${VTEST_SOCKET_NAME:-}"'
    )
    for launcher in ("apptainer", "singularity"):
        result = subprocess.run(
            [
                f"/opt/neurodesktop/glass/bin/{launcher}",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "SOCK=0|DRI3=|SW=|DRV=|VTEST="


@pytest.mark.skipif(
    os.environ.get("NEURODESKTOP_TEST_VIRGL") != "1",
    reason="Requires explicit live VirGL bridge container profile (NEURODESKTOP_TEST_VIRGL=1)",
)
def test_live_virgl_bridge(tmp_path):
    """Exercise real virgl_test_server readiness and nested Apptainer/Singularity plumbing."""
    assert os.getuid() != 0, "Run live VirGL bridge test as the notebook user"
    render_node = Path(os.environ.get("NEURODESKTOP_TEST_RENDER_NODE", "/dev/dri/renderD128"))
    assert render_node.is_char_device(), f"Missing render node {render_node}"
    assert os.access(render_node, os.R_OK | os.W_OK), f"Inaccessible render node {render_node}"

    socket_path = Path("/run/neurodesktop-virgl/vtest.sock")
    assert socket_path.parent.is_dir(), "Mount /run/neurodesktop-virgl tmpfs for jovyan"
    socket_path.unlink(missing_ok=True)

    sandbox = _minimal_sandbox(tmp_path)
    probe = (
        'printf "SOCK=%s|DRI3=%s|SW=%s|DRV=%s|VTEST=%s|MARK=%s\\n" '
        '"$(test -S /tmp/.virgl_test && echo 1 || echo 0)" '
        '"${LIBGL_DRI3_DISABLE:-}" "${LIBGL_ALWAYS_SOFTWARE:-}" '
        '"${GALLIUM_DRIVER:-}" "${VTEST_SOCKET_NAME:-}" '
        '"$(test -f /tmp/custom-marker && echo 1 || echo 0)"'
    )
    expected_virgl = "SOCK=1|DRI3=1|SW=1|DRV=virpipe|VTEST=/tmp/.virgl_test|MARK=0"
    expected_plain = "SOCK=0|DRI3=|SW=|DRV=|VTEST=|MARK=0"

    server = subprocess.Popen(
        [
            "/usr/bin/virgl_test_server",
            "--multi-clients",
            "--use-egl-surfaceless",
            "--rendernode",
            str(render_node),
            "--socket-path",
            str(socket_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        wait_result = subprocess.run(
            ["/usr/bin/python3", "-I", "/opt/neurodesktop/glass/virgl.py", "wait-ready"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if wait_result.returncode != 0:
            server_out = ""
            if server.poll() is not None:
                out, err = server.communicate(timeout=5)
                server_out = f"server rc={server.returncode} stdout={out!r} stderr={err!r}"
            pytest.fail(f"wait-ready failed: {wait_result.stderr} {server_out}")

        glass_env = _clean_apptainer_env(tmp_path, runtime="glass")

        # 1. Both Glass launchers inject VirGL under --cleanenv --writable-tmpfs.
        for launcher in ("apptainer", "singularity"):
            res = subprocess.run(
                [
                    f"/opt/neurodesktop/glass/bin/{launcher}",
                    "exec",
                    "--userns",
                    "--cleanenv",
                    "--writable-tmpfs",
                    str(sandbox),
                    "/bin/sh",
                    "-ec",
                    probe,
                ],
                env=glass_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert res.returncode == 0, res.stderr
            assert res.stdout.strip() == expected_virgl

        # 2. Direct /usr/local/bin/apptainer bypasses the wrapper completely.
        res = subprocess.run(
            [
                "/usr/local/bin/apptainer",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env=glass_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == expected_plain

        # 3. NEURODESKTOP_DISABLE_VIRGL=1 opts out per invocation.
        res = subprocess.run(
            [
                "/opt/neurodesktop/glass/bin/apptainer",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env={**glass_env, "NEURODESKTOP_DISABLE_VIRGL": "1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == expected_plain

        # 4. --contain and --containall both receive the nested socket and Mesa settings.
        for flag in ("--contain", "--containall"):
            res = subprocess.run(
                [
                    "/opt/neurodesktop/glass/bin/apptainer",
                    "exec",
                    "--userns",
                    flag,
                    "--writable-tmpfs",
                    str(sandbox),
                    "/bin/sh",
                    "-ec",
                    probe,
                ],
                env=glass_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert res.returncode == 0, f"{flag}: {res.stderr}"
            assert res.stdout.strip() == expected_virgl

        # 5. Custom /tmp bind keeps its marker AND exposes the nested VirGL socket.
        custom_tmp = tmp_path / "custom-tmp"
        custom_tmp.mkdir()
        (custom_tmp / "custom-marker").write_text("ok", encoding="utf-8")
        res = subprocess.run(
            [
                "/opt/neurodesktop/glass/bin/apptainer",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                "--bind",
                f"{custom_tmp}:/tmp",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env=glass_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert (
            res.stdout.strip()
            == "SOCK=1|DRI3=1|SW=1|DRV=virpipe|VTEST=/tmp/.virgl_test|MARK=1"
        )

        # 6. Normal image APPTAINER_BINDPATH (which includes /tmp) still exposes the nested socket.
        bind_dirs = [str(tmp_path / name) for name in ("data", "mnt", "storage", "cvmfs")]
        for bind_dir in bind_dirs:
            Path(bind_dir).mkdir(exist_ok=True)
        full_bindpath = ",".join([*bind_dirs, "/tmp"])
        res = subprocess.run(
            [
                "/opt/neurodesktop/glass/bin/apptainer",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env={**glass_env, "APPTAINER_BINDPATH": full_bindpath},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == expected_virgl

        # 7. Explicit --env GALLIUM_DRIVER=llvmpipe suppresses VirGL injection.
        res = subprocess.run(
            [
                "/opt/neurodesktop/glass/bin/apptainer",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                "--env",
                "GALLIUM_DRIVER=llvmpipe",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env=glass_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "SOCK=0|DRI3=|SW=|DRV=llvmpipe|VTEST=|MARK=0"

        # 8. --writable passes through without injecting the socket.
        writable_sandbox = _minimal_sandbox(tmp_path, "writable-sandbox")
        res = subprocess.run(
            [
                "/opt/neurodesktop/glass/bin/apptainer",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable",
                str(writable_sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env=glass_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == expected_plain

        # 9. Split global config option (`-c`) still injects VirGL.
        res = subprocess.run(
            [
                "/opt/neurodesktop/glass/bin/apptainer",
                "-c",
                "/opt/apptainer/etc/apptainer/apptainer.conf",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env=glass_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == expected_virgl

        # 10. --no-mount tmp suppresses injection so virpipe is never set without a socket.
        res = subprocess.run(
            [
                "/opt/neurodesktop/glass/bin/apptainer",
                "exec",
                "--userns",
                "--cleanenv",
                "--writable-tmpfs",
                "--no-mount",
                "tmp",
                str(sandbox),
                "/bin/sh",
                "-ec",
                probe,
            ],
            env=glass_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == expected_plain
    finally:
        if server.poll() is None:
            os.killpg(server.pid, signal.SIGTERM)
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(server.pid, signal.SIGKILL)
                server.wait(timeout=5)

    # 11. After server termination (even if a stale socket inode remains), wrapper falls back cleanly.
    res = subprocess.run(
        [
            "/opt/neurodesktop/glass/bin/apptainer",
            "exec",
            "--userns",
            "--cleanenv",
            "--writable-tmpfs",
            str(sandbox),
            "/bin/sh",
            "-ec",
            probe,
        ],
        env=_clean_apptainer_env(tmp_path, runtime="glass"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == expected_plain


@pytest.mark.skipif(
    os.environ.get("NEURODESKTOP_TEST_GLASS_VM") != "1",
    reason="Requires an explicitly selected native CC VM candidate",
)
def test_native_glass_session_and_token_authenticated_jupyter():
    assert Path("/tmp/.X11-unix/X0").is_socket()
    subprocess.run(["/usr/bin/xrandr", "--query"], check=True, capture_output=True)
    token = Path("/run/user/1000/neurodesktop/jupyter.token")
    assert token.stat().st_mode & 0o777 == 0o600
    # This profile requires the caller to activate the Jupyter service first.
    import urllib.request
    from urllib.error import HTTPError

    url = "http://127.0.0.1:8888/api/status"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with pytest.raises(HTTPError) as error:
        opener.open(url, timeout=5)
    assert error.value.code in (401, 403)
    request = urllib.request.Request(
        url, headers={"Authorization": "token " + token.read_text()}
    )
    with opener.open(request, timeout=5) as response:
        assert response.status == 200
