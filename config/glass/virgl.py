#!/usr/bin/python3 -I
"""Start the Glass VirGL bridge or dispatch a nested Apptainer command."""

import os
from pathlib import Path
import re
import sys

SOCKET = Path("/run/neurodesktop-virgl/vtest.sock")
CLIENT_SOCKET = "/tmp/.virgl_test"
MANIFEST = Path("/etc/neurodesktop/gpu-containers.tsv")
RUNTIME_DIR = Path("/opt/apptainer/bin")
SERVER = "/usr/bin/virgl_test_server"

# Apptainer action options with a separate value. Keep those values out of
# image detection, including when a bind or overlay itself ends in .sif.
VALUE_OPTIONS = set("""
    --app --bind -B --mount --home -H --overlay -o --scratch -S --workdir -W
    --shell -s --cwd --pwd --hostname --network --network-args --dns
    --security --apply-cgroups --containlibs --fusemount --tmpdir --no-mount
    --add-caps --drop-caps --env --env-file --blkio-weight --blkio-weight-device
    --cpu-shares --cpus --cpuset-cpus --cpuset-mems --memory
    --memory-reservation --memory-swap --pids-limit --runscript-timeout
    --netns-path --device --cdi-dirs
""".split())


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


def action_image(args: list[str]) -> tuple[int, str] | None:
    # Global logging flags may precede the action. An unrecognized operation
    # or global option operand leaves the original invocation intact.
    for index, arg in enumerate(args):
        if arg.startswith("-"):
            continue
        if arg not in {"exec", "run", "shell"}:
            return None
        action = index
        break
    else:
        return None

    remaining = iter(args[action + 1:])
    for arg in remaining:
        if arg in VALUE_OPTIONS:
            next(remaining, None)
        elif arg == "--":
            image = next(remaining, None)
            return (action, image) if image else None
        elif not arg.startswith("-"):
            return action, arg
    return None


def allowlisted(image: str, manifest: Path) -> bool:
    if "://" in image or not Path(image).is_file():
        return False
    try:
        rows = manifest.read_text().splitlines()
    except FileNotFoundError:
        return False

    for row in rows:
        fields = row.partition("#")[0].split()
        if len(fields) != 2:
            continue
        target, version = map(re.escape, fields)
        pattern = rf"{target}_{version}(?:_[0-9]{{8}})?\.(?:sif|simg)"
        if re.fullmatch(pattern, Path(image).name):
            return True
    return False


def runtime_args(args: list[str], socket: Path, manifest: Path) -> list[str]:
    if not socket.is_socket():
        return args
    launch = action_image(args)
    if launch is None:
        return args
    action, image = launch
    if not allowlisted(image, manifest):
        return args

    # Bind after Apptainer sets up /tmp, including when a launcher supplies a
    # different /tmp. Both older and newer Mesa clients can use the same path.
    settings = ("LIBGL_DRI3_DISABLE=1,LIBGL_ALWAYS_SOFTWARE=1,"
                f"GALLIUM_DRIVER=virpipe,VTEST_SOCKET_NAME={CLIENT_SOCKET}")
    return [*args[:action + 1], "--bind", f"{socket}:{CLIENT_SOCKET}:ro",
            "--env", settings, *args[action + 1:]]


def main() -> int:
    invoked_as = Path(sys.argv[0]).name
    if invoked_as in {"apptainer", "singularity"}:
        runtime = str(RUNTIME_DIR / invoked_as)
        os.execv(runtime, [runtime, *runtime_args(sys.argv[1:], SOCKET, MANIFEST)])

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
