import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import threading
import time

import pytest

from testlib import load_source_module

virgl = load_source_module(
    "glass_virgl", "/opt/neurodesktop/glass/virgl.py", "config/glass/virgl.py"
)

GLASS_ENV = {"NEURODESKTOP_RUNTIME": "glass"}
EXPECTED_MESA = (
    "LIBGL_DRI3_DISABLE=1,LIBGL_ALWAYS_SOFTWARE=1,"
    "GALLIUM_DRIVER=virpipe,VTEST_SOCKET_NAME=/tmp/.virgl_test"
)


def _socket_temp_dir():
    """Prefer TMPDIR, falling back to /tmp only when AF_UNIX path length requires it."""
    candidate = TemporaryDirectory(prefix="virgl-")
    if len(os.fsencode(str(Path(candidate.name) / "vtest.sock"))) < 100:
        return candidate
    candidate.cleanup()
    return TemporaryDirectory(prefix="virgl-", dir="/tmp")


@pytest.fixture
def endpoint():
    with _socket_temp_dir() as directory:
        path = Path(directory) / "vtest.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen(1)
            yield path


@pytest.mark.parametrize("attach_to_transport", [False, True])
def test_render_node_requires_negotiated_virgl_and_rw_access(
    tmp_path, monkeypatch, attach_to_transport
):
    driver = tmp_path / "driver"
    driver.mkdir()
    transport = tmp_path / "transport"
    device = transport / "virtio3"
    device.mkdir(parents=True)
    (driver / device.name).symlink_to(device)
    drm = (transport if attach_to_transport else device) / "drm"
    drm.mkdir()
    (drm / "renderD129").touch()
    devices = tmp_path / "dri"
    devices.mkdir()
    node = devices / "renderD129"
    node.symlink_to(os.devnull)
    features = device / "features"

    # Missing features file skips cleanly.
    assert virgl.render_node(driver, devices) is None

    # Feature bit 0 off skips.
    features.write_text("0101\n", encoding="utf-8")
    assert virgl.render_node(driver, devices) is None

    # Feature bit 0 on with R/W access succeeds.
    features.write_text("1101\n", encoding="utf-8")
    assert virgl.render_node(driver, devices) == node

    # Inaccessible first GPU falls through to a second accessible GPU.
    second_device = transport / "virtio4"
    second_device.mkdir(parents=True)
    (driver / second_device.name).symlink_to(second_device)
    (second_device / "features").write_text("1000\n", encoding="utf-8")
    (second_device / "drm").mkdir()
    (second_device / "drm" / "renderD130").touch()
    second_node = devices / "renderD130"
    second_node.symlink_to(os.devnull)

    monkeypatch.setattr(
        virgl.os, "access", lambda path, mode: Path(path) == second_node
    )
    assert virgl.render_node(driver, devices) == second_node

    # Unlinked char device returns None.
    second_node.unlink()
    assert virgl.render_node(driver, devices) is None


def test_socket_ready_distinguishes_listening_bound_stale_and_missing(tmp_path):
    assert not virgl.socket_ready(tmp_path / "missing.sock")

    with _socket_temp_dir() as directory:
        path = Path(directory) / "vtest.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            # Bound, not yet listening -> not ready.
            assert not virgl.socket_ready(path)

            server.listen(1)
            assert virgl.socket_ready(path)

            # Missing /proc/net/unix fails closed.
            assert not virgl.socket_ready(path, proc_unix=tmp_path / "no-proc")

            # Unwritable socket fails closed (non-root).
            if os.geteuid() != 0:
                path.chmod(0o400)
                try:
                    assert not virgl.socket_ready(path)
                finally:
                    path.chmod(0o600)
        finally:
            server.close()

        # Stale socket file left on disk after server closed -> not ready.
        assert path.is_socket()
        assert not virgl.socket_ready(path)


def test_wait_ready_succeeds_and_times_out(tmp_path):
    assert not virgl.wait_ready(tmp_path / "never.sock", timeout=0.05, poll=0.01)

    with _socket_temp_dir() as directory:
        path = Path(directory) / "delayed.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        started = threading.Event()

        def start_listener():
            time.sleep(0.05)
            server.bind(str(path))
            server.listen(1)
            started.set()

        thread = threading.Thread(target=start_listener, daemon=True)
        thread.start()
        try:
            assert virgl.wait_ready(path, timeout=2.0, poll=0.01)
            assert started.is_set()
        finally:
            thread.join(timeout=2.0)
            server.close()


@pytest.mark.parametrize("launcher", ["apptainer", "singularity"])
def test_dispatches_an_arbitrarily_named_image(monkeypatch, endpoint, launcher):
    args = [
        "--silent",
        "exec",
        "--cleanenv",
        "--bind",
        "/custom-tmp:/tmp",
        "--pwd",
        "/work",
        "/data/new build.sif",
        "viewer",
        "a file.sif",
    ]
    monkeypatch.setattr(virgl.sys, "argv", [f"/opt/neurodesktop/glass/bin/{launcher}", *args])
    monkeypatch.setattr(virgl, "SOCKET", endpoint)
    monkeypatch.setenv("NEURODESKTOP_RUNTIME", "glass")
    monkeypatch.delenv("NEURODESKTOP_DISABLE_VIRGL", raising=False)
    for var in virgl.MESA_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(f"APPTAINERENV_{var}", raising=False)
        monkeypatch.delenv(f"SINGULARITYENV_{var}", raising=False)
    dispatched = []
    monkeypatch.setattr(
        virgl.os, "execv", lambda path, argv: dispatched.append((path, argv))
    )
    virgl.main()
    runtime = f"/opt/apptainer/bin/{launcher}"
    assert dispatched == [
        (
            runtime,
            [
                runtime,
                "--silent",
                "exec",
                "--bind",
                f"{endpoint}:/tmp/.virgl_test:ro",
                "--env",
                EXPECTED_MESA,
                *args[2:],
            ],
        )
    ]


@pytest.mark.parametrize(
    ("args", "action_idx"),
    [
        (["-c", "site.conf", "exec", "/data/viewer.sif", "glxinfo"], 2),
        (["-csite.conf", "exec", "/data/viewer.sif", "glxinfo"], 1),
        (["--config", "site.conf", "run", "/data/viewer.sif"], 2),
        (["--config=site.conf", "shell", "/data/viewer.sif"], 1),
        (["-qc", "site.conf", "exec", "/data/viewer.sif", "glxinfo"], 2),
    ],
)
def test_global_config_option_forms_still_inject(args, action_idx, endpoint):
    amended = virgl.runtime_args(args, endpoint, env=GLASS_ENV)
    assert amended[: action_idx + 1] == args[: action_idx + 1]
    assert amended[action_idx + 1 : action_idx + 5] == [
        "--bind",
        f"{endpoint}:/tmp/.virgl_test:ro",
        "--env",
        EXPECTED_MESA,
    ]
    assert amended[action_idx + 5 :] == args[action_idx + 1 :]


@pytest.mark.parametrize(
    "args",
    [
        ["exec", "-c", "/data/viewer.sif", "viewer"],
        ["exec", "--contain", "--writable-tmpfs", "/data/viewer.sif", "viewer"],
        ["exec", "--containall", "--cleanenv", "/data/viewer.sif", "viewer"],
        ["exec", "--underlay", "--no-nv", "--no-rocm", "/data/viewer.sif", "viewer"],
        ["exec", "--no-mount", "home", "/data/viewer.sif", "viewer"],
        ["run", "--", "/data/viewer_arm64.simg"],
        ["shell", "--", "/data/viewer_arm64.simg"],
        ["shell", "-s", "/bin/sh", "/data/viewer.sif"],
        # Application arguments resembling Apptainer options must not suppress injection.
        [
            "exec",
            "/data/viewer.sif",
            "viewer",
            "--writable",
            "-w",
            "--env-file",
            "app.env",
            "--env",
            "GALLIUM_DRIVER=llvmpipe",
            "-B",
            "/x:/tmp/.virgl_test",
        ],
    ],
)
def test_supported_action_options_and_app_args_inject(args, endpoint):
    amended = virgl.runtime_args(args, endpoint, env=GLASS_ENV)
    assert amended[0] == args[0]
    assert amended[1:5] == [
        "--bind",
        f"{endpoint}:/tmp/.virgl_test:ro",
        "--env",
        EXPECTED_MESA,
    ]
    assert amended[5:] == args[1:]


@pytest.mark.parametrize(
    ("args", "env"),
    [
        # Runtime isolation and explicit opt-out.
        (["exec", "/data/viewer.sif", "viewer"], {}),
        (["exec", "/data/viewer.sif", "viewer"], {"NEURODESKTOP_RUNTIME": "container"}),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {"NEURODESKTOP_RUNTIME": "glass", "NEURODESKTOP_DISABLE_VIRGL": "1"},
        ),
        # Non-launch commands and help/version.
        (["--silent", "inspect", "/data/viewer.sif", "exec"], GLASS_ENV),
        (["build", "out.sif", "in.def"], GLASS_ENV),
        (["pull", "docker://alpine"], GLASS_ENV),
        (["instance", "start", "/data/viewer.sif", "demo"], GLASS_ENV),
        (["--version"], GLASS_ENV),
        (["exec", "--help"], GLASS_ENV),
        (["exec", "-h"], GLASS_ENV),
        # Incompatible launch modes.
        (["exec", "--writable", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "-w", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "-ew", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--env-file", "vars.env", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--env-file=vars.env", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--no-mount", "tmp", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--no-mount=home,bind-paths", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--no-mount", "/tmp/.virgl_test", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "APPTAINER_WRITABLE": "1"},
        ),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "SINGULARITY_ENV_FILE": "vars.env"},
        ),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "APPTAINER_NO_MOUNT": "tmp"},
        ),
        (["exec", "instance://running", "viewer"], GLASS_ENV),
        # Explicit client socket bind overrides.
        (["exec", "-B", "/other:/tmp/.virgl_test", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "-eB/other:/tmp/.virgl_test", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--bind=/a:/b,/other:/tmp/.virgl_test:ro", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (
            ["exec", "--mount", "type=bind,source=/other,destination=/tmp/.virgl_test", "/data/viewer.sif", "viewer"],
            GLASS_ENV,
        ),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "APPTAINER_BIND": "/other:/tmp/.virgl_test"},
        ),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "APPTAINER_BINDPATH": "/tmp,/other:/tmp/.virgl_test"},
        ),
        # Explicit Mesa environment overrides.
        (["exec", "--env", "GALLIUM_DRIVER=llvmpipe", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--env=FOO=1,LIBGL_DRI3_DISABLE=0", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "GALLIUM_DRIVER": "llvmpipe"},
        ),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "APPTAINERENV_GALLIUM_DRIVER": "llvmpipe"},
        ),
        (
            ["exec", "/data/viewer.sif", "viewer"],
            {**GLASS_ENV, "SINGULARITYENV_VTEST_SOCKET_NAME": "/custom"},
        ),
        # Unknown or malformed invocations pass through untouched.
        (["--unknown-global", "exec", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec", "--unknown-action-flag", "/data/viewer.sif", "viewer"], GLASS_ENV),
        (["exec"], GLASS_ENV),
        (["-c"], GLASS_ENV),
    ],
)
def test_bypass_and_override_conditions_pass_through_unchanged(args, env, endpoint):
    assert virgl.runtime_args(args, endpoint, env=env) == args


def test_preserves_software_launch_without_a_socket(tmp_path):
    args = ["exec", "/data/viewer.sif", "viewer"]
    assert virgl.runtime_args(args, tmp_path / "missing", env=GLASS_ENV) == args


def test_cli_diagnostics_and_quiet_check(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(virgl, "render_node", lambda: None)
    monkeypatch.setattr(virgl, "SOCKET", tmp_path / "missing.sock")
    monkeypatch.setattr(virgl, "WAIT_READY_TIMEOUT", 0.02)
    monkeypatch.setattr(virgl, "WAIT_READY_POLL", 0.01)

    # `check` fails quietly for systemd ExecCondition.
    monkeypatch.setattr(virgl.sys, "argv", ["/opt/neurodesktop/glass/virgl.py", "check"])
    assert virgl.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    # `serve` emits a clear stderr error when no render node exists.
    monkeypatch.setattr(virgl.sys, "argv", ["/opt/neurodesktop/glass/virgl.py", "serve"])
    assert virgl.main() == 1
    assert "no accessible virtio-gpu VirGL render node" in capsys.readouterr().err

    # `wait-ready` emits a timeout message on stderr.
    monkeypatch.setattr(virgl.sys, "argv", ["/opt/neurodesktop/glass/virgl.py", "wait-ready"])
    assert virgl.main() == 1
    assert "did not become ready" in capsys.readouterr().err

    # Unexpected invocation emits usage on stderr.
    monkeypatch.setattr(virgl.sys, "argv", ["unexpected-name", "bogus"])
    assert virgl.main() == 1
    assert "Usage:" in capsys.readouterr().err
