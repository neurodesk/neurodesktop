#!/usr/bin/python3 -I
"""Start the Glass VirGL bridge or dispatch a nested Apptainer command."""

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import sys
import time

SOCKET = Path("/run/neurodesktop-virgl/vtest.sock")
CLIENT_SOCKET = "/tmp/.virgl_test"
RUNTIME_DIR = Path("/opt/apptainer/bin")
SERVER = "/usr/bin/virgl_test_server"
PROC_UNIX = Path("/proc/net/unix")

WAIT_READY_TIMEOUT = 10.0
WAIT_READY_POLL = 0.05

MESA_ENV_VARS = frozenset({
    "LIBGL_DRI3_DISABLE",
    "LIBGL_ALWAYS_SOFTWARE",
    "GALLIUM_DRIVER",
    "VTEST_SOCKET_NAME",
})
MESA_SETTINGS = (
    "LIBGL_DRI3_DISABLE=1,LIBGL_ALWAYS_SOFTWARE=1,"
    f"GALLIUM_DRIVER=virpipe,VTEST_SOCKET_NAME={CLIENT_SOCKET}"
)

BIND_ENV_VARS = (
    "APPTAINER_BIND",
    "APPTAINER_BINDPATH",
    "SINGULARITY_BIND",
    "SINGULARITY_BINDPATH",
)
NO_MOUNT_ENV_VARS = ("APPTAINER_NO_MOUNT", "SINGULARITY_NO_MOUNT")
WRITABLE_ENV_VARS = ("APPTAINER_WRITABLE", "SINGULARITY_WRITABLE")
ENV_FILE_ENV_VARS = ("APPTAINER_ENV_FILE", "SINGULARITY_ENV_FILE")

# Apptainer 1.5.5 global options (before the subcommand).
GLOBAL_VALUE_LONG = frozenset({"--config"})
GLOBAL_VALUE_SHORT = frozenset({"c"})
GLOBAL_BOOL_LONG = frozenset({
    "--build-config",
    "--debug",
    "--nocolor",
    "--quiet",
    "--silent",
    "--verbose",
})
GLOBAL_BOOL_SHORT = frozenset({"d", "q", "s", "v"})
HELP_OR_VERSION_LONG = frozenset({"--help", "--version"})
HELP_OR_VERSION_SHORT = frozenset({"h"})

LAUNCH_ACTIONS = frozenset({"exec", "run", "shell"})

# Apptainer 1.5.5 exec/run/shell options (including the --pwd alias for --cwd).
ACTION_VALUE_LONG = frozenset({
    "--add-caps",
    "--app",
    "--apply-cgroups",
    "--authfile",
    "--bind",
    "--blkio-weight",
    "--blkio-weight-device",
    "--cdi-dirs",
    "--cpu-shares",
    "--cpus",
    "--cpuset-cpus",
    "--cpuset-mems",
    "--cwd",
    "--device",
    "--dns",
    "--docker-host",
    "--drop-caps",
    "--env",
    "--env-file",
    "--fusemount",
    "--home",
    "--hostname",
    "--memory",
    "--memory-reservation",
    "--memory-swap",
    "--mount",
    "--netns-path",
    "--network",
    "--network-args",
    "--no-env",
    "--no-mount",
    "--overlay",
    "--pem-path",
    "--pids-limit",
    "--pwd",
    "--runscript-timeout",
    "--scratch",
    "--security",
    "--shell",
    "--workdir",
})
ACTION_BOOL_LONG = frozenset({
    "--allow-setuid",
    "--cleanenv",
    "--compat",
    "--contain",
    "--containall",
    "--disable-cache",
    "--docker-login",
    "--fakeroot",
    "--ignore-fakeroot-command",
    "--ignore-subuid",
    "--ignore-userns",
    "--intel-hpu",
    "--ipc",
    "--keep-privs",
    "--net",
    "--no-eval",
    "--no-home",
    "--no-https",
    "--no-init",
    "--no-nv",
    "--no-pid",
    "--no-privs",
    "--no-rocm",
    "--no-umask",
    "--nv",
    "--nvccli",
    "--oom-kill-disable",
    "--passphrase",
    "--pid",
    "--rocm",
    "--sharens",
    "--underlay",
    "--unsquash",
    "--userns",
    "--uts",
    "--writable",
    "--writable-tmpfs",
})
ACTION_VALUE_SHORT = frozenset({"B", "H", "S", "W", "o"})
ACTION_BOOL_SHORT = frozenset({
    "C", "c", "e", "f", "i", "n", "p", "u", "w",
})

UNIX_STREAM_TYPE = "0001"
UNIX_ACCEPTCON_FLAG = 0x10000


def render_node(
    driver: Path = Path("/sys/bus/virtio/drivers/virtio_gpu"),
    devices: Path = Path("/dev/dri"),
) -> Path | None:
    """Return an accessible DRM render node whose virtio-gpu negotiated VirGL."""
    for link in sorted(driver.glob("virtio[0-9]*")):
        try:
            features = (link / "features").read_text(encoding="utf-8")
        except OSError:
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
                try:
                    is_char = node.is_char_device()
                except OSError:
                    continue
                if is_char and os.access(node, os.R_OK | os.W_OK):
                    return node
    return None


def socket_ready(
    socket_path: Path = SOCKET,
    proc_unix: Path = PROC_UNIX,
) -> bool:
    """Check passively that the VirGL Unix stream socket exists, is writable, and is listening."""
    try:
        if not socket_path.is_socket():
            return False
    except OSError:
        return False
    if not os.access(socket_path, os.W_OK):
        return False

    expected = {str(socket_path)}
    try:
        expected.add(str(socket_path.resolve()))
    except OSError:
        pass

    try:
        table = proc_unix.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    for line in table.splitlines()[1:]:
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        try:
            flags = int(parts[3], 16)
        except ValueError:
            continue
        if (flags & UNIX_ACCEPTCON_FLAG) and parts[4] == UNIX_STREAM_TYPE and parts[7] in expected:
            return True
    return False


def wait_ready(
    socket_path: Path = SOCKET,
    timeout: float = WAIT_READY_TIMEOUT,
    poll: float = WAIT_READY_POLL,
    proc_unix: Path = PROC_UNIX,
) -> bool:
    """Wait up to timeout seconds for the bridge socket to begin listening."""
    deadline = time.monotonic() + timeout
    while True:
        if socket_ready(socket_path, proc_unix=proc_unix):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll, remaining))


def _bind_spec_targets_client_socket(spec: str) -> bool:
    for entry in spec.split(","):
        item = entry.strip()
        if not item:
            continue
        parts = item.split(":")
        destination = parts[1] if len(parts) >= 2 and parts[1] else parts[0]
        if os.path.normpath(destination) == CLIENT_SOCKET:
            return True
    return False


def _mount_spec_targets_client_socket(spec: str) -> bool:
    for entry in spec.split(","):
        key, sep, value = entry.partition("=")
        if not sep:
            continue
        if key.strip() in {"destination", "dst", "target"}:
            if os.path.normpath(value.strip()) == CLIENT_SOCKET:
                return True
    return False


def _env_spec_overrides_mesa(spec: str) -> bool:
    for entry in spec.split(","):
        name = entry.split("=", 1)[0].strip()
        if name in MESA_ENV_VARS:
            return True
    return False


def _no_mount_spec_blocks_client_socket(spec: str) -> bool:
    for entry in spec.split(","):
        item = entry.strip()
        if not item:
            continue
        if item in {"tmp", "bind-paths"}:
            return True
        normalized = os.path.normpath(item)
        if normalized in {"/tmp", CLIENT_SOCKET}:
            return True
    return False


def _host_env_suppresses_injection(env: Mapping[str, str]) -> bool:
    for var in MESA_ENV_VARS:
        if (
            var in env
            or f"APPTAINERENV_{var}" in env
            or f"SINGULARITYENV_{var}" in env
        ):
            return True
    for bind_var in BIND_ENV_VARS:
        value = env.get(bind_var, "")
        if value and _bind_spec_targets_client_socket(value):
            return True
    for no_mount_var in NO_MOUNT_ENV_VARS:
        value = env.get(no_mount_var, "")
        if value and _no_mount_spec_blocks_client_socket(value):
            return True
    for writable_var in WRITABLE_ENV_VARS:
        if env.get(writable_var, "").strip().lower() in {"1", "true", "yes"}:
            return True
    for env_file_var in ENV_FILE_ENV_VARS:
        if env.get(env_file_var, "").strip():
            return True
    return False


def _find_action_index(args: Sequence[str]) -> int | None:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            return None
        if arg.startswith("--"):
            flag, has_eq, _ = arg.partition("=")
            if flag in HELP_OR_VERSION_LONG:
                return None
            if flag in GLOBAL_VALUE_LONG:
                if has_eq:
                    index += 1
                else:
                    if index + 1 >= len(args):
                        return None
                    index += 2
                continue
            if flag in GLOBAL_BOOL_LONG and not has_eq:
                index += 1
                continue
            return None
        if arg.startswith("-") and arg != "-":
            cluster = arg[1:]
            consumed_next = False
            for pos, short in enumerate(cluster):
                if short in HELP_OR_VERSION_SHORT:
                    return None
                if short in GLOBAL_VALUE_SHORT:
                    if pos + 1 == len(cluster):
                        if index + 1 >= len(args):
                            return None
                        consumed_next = True
                    break
                if short in GLOBAL_BOOL_SHORT:
                    continue
                return None
            index += 2 if consumed_next else 1
            continue
        if arg in LAUNCH_ACTIONS:
            return index
        return None
    return None


def _should_inject_for_action(
    action: str,
    post_action: Sequence[str],
    env: Mapping[str, str],
) -> bool:
    if _host_env_suppresses_injection(env):
        return False

    value_short = ACTION_VALUE_SHORT | ({"s"} if action == "shell" else set())
    bool_short = ACTION_BOOL_SHORT

    index = 0
    image_arg: str | None = None
    while index < len(post_action):
        arg = post_action[index]
        if arg == "--":
            if index + 1 < len(post_action):
                image_arg = post_action[index + 1]
            break
        if arg.startswith("--"):
            flag, has_eq, attached = arg.partition("=")
            if flag in {"--help", "--writable", "--env-file"}:
                return False
            if flag in ACTION_VALUE_LONG:
                if has_eq:
                    value = attached
                    index += 1
                else:
                    if index + 1 >= len(post_action):
                        return False
                    value = post_action[index + 1]
                    index += 2
                if flag == "--bind" and _bind_spec_targets_client_socket(value):
                    return False
                if flag == "--mount" and _mount_spec_targets_client_socket(value):
                    return False
                if flag == "--no-mount" and _no_mount_spec_blocks_client_socket(value):
                    return False
                if flag == "--env" and _env_spec_overrides_mesa(value):
                    return False
                continue
            if flag in ACTION_BOOL_LONG:
                if has_eq and attached.lower() not in {"true", "false", "1", "0"}:
                    return False
                index += 1
                continue
            return False
        if arg.startswith("-") and arg != "-":
            cluster = arg[1:]
            consumed_next = False
            for pos, short in enumerate(cluster):
                if short in {"h", "w"}:
                    return False
                if short in value_short:
                    if pos + 1 < len(cluster):
                        value = cluster[pos + 1 :]
                    else:
                        if index + 1 >= len(post_action):
                            return False
                        value = post_action[index + 1]
                        consumed_next = True
                    if short == "B" and _bind_spec_targets_client_socket(value):
                        return False
                    break
                if short in bool_short:
                    continue
                return False
            index += 2 if consumed_next else 1
            continue
        image_arg = arg
        break

    if not image_arg or image_arg.startswith("instance://"):
        return False
    return True


def runtime_args(
    args: list[str],
    socket: Path = SOCKET,
    env: Mapping[str, str] | None = None,
    proc_unix: Path = PROC_UNIX,
) -> list[str]:
    """Return Apptainer/Singularity argv with VirGL bind and Mesa env when eligible."""
    active_env = os.environ if env is None else env
    if active_env.get("NEURODESKTOP_RUNTIME") != "glass":
        return args
    if active_env.get("NEURODESKTOP_DISABLE_VIRGL") == "1":
        return args
    if not socket_ready(socket, proc_unix=proc_unix):
        return args

    action = _find_action_index(args)
    if action is None:
        return args
    if not _should_inject_for_action(args[action], args[action + 1 :], active_env):
        return args

    # Bind after Apptainer sets up /tmp, including a custom /tmp.
    # Old and new Mesa clients can use the same legacy socket path.
    return [
        *args[: action + 1],
        "--bind",
        f"{socket}:{CLIENT_SOCKET}:ro",
        "--env",
        MESA_SETTINGS,
        *args[action + 1 :],
    ]


def main() -> int:
    invoked_as = Path(sys.argv[0]).name
    if invoked_as in {"apptainer", "singularity"}:
        runtime = str(RUNTIME_DIR / invoked_as)
        os.execv(runtime, [runtime, *runtime_args(sys.argv[1:], SOCKET)])

    if sys.argv[1:] == ["check"]:
        return 0 if render_node() is not None else 1
    if sys.argv[1:] == ["wait-ready"]:
        if wait_ready(SOCKET, timeout=WAIT_READY_TIMEOUT, poll=WAIT_READY_POLL):
            return 0
        print(
            f"virgl.py: bridge socket {SOCKET} did not become ready within "
            f"{WAIT_READY_TIMEOUT:.0f}s",
            file=sys.stderr,
        )
        return 1
    if sys.argv[1:] == ["serve"]:
        node = render_node()
        if node is None:
            print(
                "virgl.py: no accessible virtio-gpu VirGL render node found",
                file=sys.stderr,
            )
            return 1
        os.execv(
            SERVER,
            [
                SERVER,
                "--multi-clients",
                "--use-egl-surfaceless",
                "--rendernode",
                str(node),
                "--socket-path",
                str(SOCKET),
            ],
        )

    print(
        "Usage: virgl.py {check|serve|wait-ready} "
        "(or invoke via apptainer/singularity symlink)",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
