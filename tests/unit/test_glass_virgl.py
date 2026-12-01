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
def test_scopes_socket_and_mesa_to_an_exact_allowed_launch(tmp_path, monkeypatch, endpoint, launcher):
    image = tmp_path / "qupath_arm64_0.7.0_20261013.simg"
    image.touch()
    manifest = tmp_path / "gpu-containers.tsv"
    manifest.write_text("qupath\t0.7.0\n")
    args = ["--silent", "exec", "--cleanenv", "--bind", "/custom-tmp:/tmp",
            "--pwd", "/work", str(image), "QuPath", "a file.sif"]
    assert virgl.runtime_args(args, endpoint, manifest) == args

    manifest.write_text("qupath\t0.7.0\nqupath_arm64\t0.7.0\n")
    monkeypatch.setattr(virgl.sys, "argv", [f"/usr/local/bin/{launcher}", *args])
    monkeypatch.setattr(virgl, "SOCKET", endpoint)
    monkeypatch.setattr(virgl, "MANIFEST", manifest)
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

    endpoint.unlink()
    assert virgl.runtime_args(args, endpoint, manifest) == args


@pytest.mark.parametrize("command", ["run", "shell"])
def test_injects_before_end_of_options(tmp_path, command, endpoint):
    image = tmp_path / "mrtrix3_3.0.8.sif"
    image.touch()
    manifest = tmp_path / "gpu-containers.tsv"
    manifest.write_text("mrtrix3\t3.0.8 # release\n")
    args = [command, "--", str(image)]
    amended = virgl.runtime_args(args, endpoint, manifest)
    assert amended[1] == "--bind"
    assert amended[-2:] == args[-2:]


def test_ignores_an_image_in_an_overlay_flag_or_command_argument(tmp_path, endpoint):
    allowed = tmp_path / "mrtrix3_3.0.8_20260107.sif"
    other = tmp_path / "mrtrix3_3.0.80_20260107.sif"
    for image in (allowed, other):
        image.touch()
    manifest = tmp_path / "gpu-containers.tsv"
    manifest.write_text("mrtrix3\t3.0.8\n")
    for args in (
        ["exec", "--overlay", str(allowed), str(other), "app", str(allowed)],
        ["exec", str(other), "app", str(allowed)],
        ["inspect", str(allowed)],
    ):
        assert virgl.runtime_args(args, endpoint, manifest) == args
