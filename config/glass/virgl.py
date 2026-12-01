#!/usr/bin/python3 -I
"""Start the Glass VirGL bridge or dispatch a nested Apptainer command."""

import os
from pathlib import Path
import sys

SOCKET = Path("/run/neurodesktop-virgl/vtest.sock")
CLIENT_SOCKET = "/tmp/.virgl_test"
RUNTIME_DIR = Path("/opt/apptainer/bin")
SERVER = "/usr/bin/virgl_test_server"

def render_node(
    driver: Path = Path("/sys/bus/virtio/drivers/virtio_gpu"),
    devices: Path = Path("/dev/dri"),
) -> Path | None:
    for link in sorted(driver.glob("virtio[0-9]*")):
        try:
            features = (link / "features").read_text()
        except FileNotFoundError:
            continue
        # Linux exposes negotiated features starting at bit zero, VIRGL.
        if not features.startswith("1"):
            continue
        device = link.resolve()
        # Older kernels attach DRM minors to the virtio device. Newer
        # kernels can attach them to its transport device.
        for parent in (device, device.parent):
            for entry in sorted((parent / "drm").glob("renderD[0-9]*")):  # codespell:ignore renderd
                node = devices / entry.name
                if node.is_char_device():
                    return node
    return None


def runtime_args(args: list[str], socket: Path) -> list[str]:
    if not socket.is_socket():
        return args

    # Global logging flags may precede the action. Only commands that enter
    # a container need the render socket and client environment.
    for action, arg in enumerate(args):
        if arg.startswith("-"):
            continue
        if arg not in {"exec", "run", "shell"}:
            return args
        # Bind after Apptainer sets up /tmp, including a custom /tmp.
        # Old and new Mesa clients can use the same path.
        settings = ("LIBGL_DRI3_DISABLE=1,LIBGL_ALWAYS_SOFTWARE=1,"
                    f"GALLIUM_DRIVER=virpipe,VTEST_SOCKET_NAME={CLIENT_SOCKET}")
        return [*args[:action + 1], "--bind", f"{socket}:{CLIENT_SOCKET}:ro",
                "--env", settings, *args[action + 1:]]
    return args


def main() -> int:
    invoked_as = Path(sys.argv[0]).name
    if invoked_as in {"apptainer", "singularity"}:
        runtime = str(RUNTIME_DIR / invoked_as)
        os.execv(runtime, [runtime, *runtime_args(sys.argv[1:], SOCKET)])

    node = render_node()
    if sys.argv[1:] == ["check"]:
        return 0 if node is not None else 1
    if sys.argv[1:] != ["serve"] or node is None:
        return 1
    os.execv(SERVER, [SERVER, "--multi-clients", "--use-egl-surfaceless",
                      "--rendernode", str(node), "--socket-path", str(SOCKET)])
    return 1


if __name__ == "__main__":
    sys.exit(main())
