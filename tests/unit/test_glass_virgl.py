import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory

import pytest

from testlib import load_source_module

virgl = load_source_module(
    "glass_virgl", "/opt/neurodesktop/glass/virgl.py", "config/glass/virgl.py"
)


@pytest.mark.parametrize("attach_to_transport", [False, True])
def test_render_node_requires_negotiated_virgl(tmp_path, attach_to_transport):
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

    features.write_text("0101\n")
    assert virgl.render_node(driver, devices) is None

    features.write_text("1101\n")
    assert virgl.render_node(driver, devices) == node

    node.unlink()
    assert virgl.render_node(driver, devices) is None


@pytest.fixture
def endpoint():
    # Keep below the Unix socket path length limit even on macOS.
    with TemporaryDirectory(prefix="virgl-", dir="/tmp") as directory:
        path = Path(directory) / "vtest"
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path))
            yield path


@pytest.mark.parametrize("launcher", ["apptainer", "singularity"])
def test_dispatches_an_arbitrarily_named_image(monkeypatch, endpoint, launcher):
    args = ["--silent", "exec", "--cleanenv", "--bind", "/custom-tmp:/tmp",
            "--pwd", "/work", "/data/new build.sif", "viewer", "a file.sif"]
    monkeypatch.setattr(virgl.sys, "argv", [f"/usr/local/bin/{launcher}", *args])
    monkeypatch.setattr(virgl, "SOCKET", endpoint)
    dispatched = []
    monkeypatch.setattr(virgl.os, "execv", lambda path, argv: dispatched.append((path, argv)))
    virgl.main()
    runtime = f"/opt/apptainer/bin/{launcher}"
    assert dispatched == [(runtime, [
        runtime, "--silent", "exec",
        "--bind", f"{endpoint}:/tmp/.virgl_test:ro",
        "--env", "LIBGL_DRI3_DISABLE=1,LIBGL_ALWAYS_SOFTWARE=1,"
                 "GALLIUM_DRIVER=virpipe,VTEST_SOCKET_NAME=/tmp/.virgl_test",
        *args[2:],
    ])]


@pytest.mark.parametrize("command", ["run", "shell"])
def test_injects_before_end_of_options(command, endpoint):
    args = [command, "--", "/data/viewer_arm64.simg"]
    amended = virgl.runtime_args(args, endpoint)
    assert amended[1] == "--bind"
    assert amended[-2:] == args[-2:]


def test_preserves_software_launch_without_a_socket(tmp_path):
    args = ["exec", "/data/viewer.sif", "viewer"]
    assert virgl.runtime_args(args, tmp_path / "missing") == args


@pytest.mark.parametrize("operation", ["inspect", "build", "pull", "instance"])
def test_non_launch_commands_remain_intact(operation, endpoint):
    args = ["--silent", operation, "/data/viewer.sif", "exec"]
    assert virgl.runtime_args(args, endpoint) == args
