"""Policy and process ownership for the T3 Code server.

This module has no Jupyter dependency. The thin server extension owns one
``T3Supervisor`` for the lifetime of Jupyter Server, while checkout tests drive
the same process boundary with a small fake server.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
import ipaddress
import json
import tempfile
import logging
import os
import re
from pathlib import Path
import signal
import socket
from collections.abc import Mapping


DEFAULT_EXECUTABLE = Path("/opt/t3-code/t3")
DEFAULT_PROVIDER_BIN = Path("/opt/neurodesktop/t3-provider-bin")
DEFAULT_PORT = 3773
DEFAULT_STARTUP_TIMEOUT = 120.0
MAX_STARTUP_TIMEOUT = 3600.0
DEFAULT_STARTUP_MODE = "lazy"
STARTUP_MODES = frozenset({"lazy", "eager"})
CLOUD_CLI_DESIRED_LINK_FILE = "cloud-cli-desired-link.bin"
CLOUD_NATIVE_LINK_FILES = (
    "cloud-endpoint-runtime-config.bin",
    "cloud-relay-url.bin",
    "cloud-linked-user-id.bin",
    "cloud-relay-environment-credential.bin",
)
CLOUD_LINK_REVOKED_FILE = "cloud-link-revoked.bin"


def relay_tunnel_limit(output: bytes) -> int | None:
    """Extract only the quota from the pinned relay's public error message."""
    match = re.search(
        rb"Relay managed tunnel limit reached: this account allows at most ([0-9]{1,6}) tunnels",
        output,
    )
    return int(match[1]) if match else None


class ConfigError(ValueError):
    """A deployment supplied an unsafe or unusable configuration."""


@dataclass(frozen=True)
class Policy:
    home: Path
    base_dir: Path
    workdir: Path
    host: str
    port: int
    executable: Path
    provider_bin: Path
    startup_timeout: float
    startup_mode: str = DEFAULT_STARTUP_MODE

    @property
    def readiness_host(self) -> str:
        return "127.0.0.1" if self.host in {"0.0.0.0", "::"} else self.host


class ServiceState(Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    READY = "ready"
    BACKING_OFF = "backing-off"
    PARKED = "parked"


def _absolute_directory(raw: str, name: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ConfigError(f"{name} must name an existing absolute directory")
    return path.resolve()


def policy_from_environment(
    environ: Mapping[str, str], *, euid: int | None = None
) -> Policy:
    """Parse all external settings once, before a T3 process can start."""

    current_uid = os.geteuid() if euid is None else euid
    if current_uid == 0:
        raise ConfigError("T3 Code must run as the Neurodesktop user, not root")

    home = _absolute_directory(environ.get("HOME", ""), "HOME")
    home_stat = home.stat()
    if home_stat.st_uid != current_uid:
        raise ConfigError(f"HOME must be owned by uid {current_uid}")
    if not os.access(home, os.W_OK | os.X_OK):
        raise ConfigError("HOME must be writable by the Neurodesktop user")

    workdir = _absolute_directory(
        environ.get("NEURODESKTOP_T3_CODE_WORKDIR", str(home)),
        "NEURODESKTOP_T3_CODE_WORKDIR",
    )
    base_dir = Path(
        environ.get("NEURODESKTOP_T3_CODE_HOME", str(home / ".t3"))
    ).expanduser()
    if not base_dir.is_absolute():
        raise ConfigError("NEURODESKTOP_T3_CODE_HOME must be an absolute path")

    host = environ.get("NEURODESKTOP_T3_CODE_HOST", "127.0.0.1").strip()
    if not host or any(character.isspace() for character in host):
        raise ConfigError("NEURODESKTOP_T3_CODE_HOST must be a host or interface")

    try:
        port = int(environ.get("NEURODESKTOP_T3_CODE_PORT", str(DEFAULT_PORT)))
    except ValueError as error:
        raise ConfigError("NEURODESKTOP_T3_CODE_PORT must be an integer") from error
    if not 1 <= port <= 65535:
        raise ConfigError("NEURODESKTOP_T3_CODE_PORT must be between 1 and 65535")

    executable = Path(
        environ.get("NEURODESKTOP_T3_CODE_EXECUTABLE", str(DEFAULT_EXECUTABLE))
    )
    if not executable.is_absolute() or not executable.is_file():
        raise ConfigError("NEURODESKTOP_T3_CODE_EXECUTABLE is not an installed file")
    if not os.access(executable, os.X_OK):
        raise ConfigError("NEURODESKTOP_T3_CODE_EXECUTABLE is not executable")

    provider_bin = _absolute_directory(
        environ.get("NEURODESKTOP_T3_CODE_PROVIDER_BIN", str(DEFAULT_PROVIDER_BIN)),
        "NEURODESKTOP_T3_CODE_PROVIDER_BIN",
    )

    try:
        startup_timeout = float(
            environ.get(
                "NEURODESKTOP_T3_CODE_STARTUP_TIMEOUT", str(DEFAULT_STARTUP_TIMEOUT)
            )
        )
    except ValueError as error:
        raise ConfigError(
            "NEURODESKTOP_T3_CODE_STARTUP_TIMEOUT must be a number of seconds"
        ) from error
    if not 0 < startup_timeout <= MAX_STARTUP_TIMEOUT:
        raise ConfigError(
            "NEURODESKTOP_T3_CODE_STARTUP_TIMEOUT must be between 0 and 3600 seconds"
        )
    startup_mode = (
        environ.get("NEURODESKTOP_T3_CODE_STARTUP_MODE", DEFAULT_STARTUP_MODE)
        .strip()
        .lower()
    )
    if startup_mode not in STARTUP_MODES:
        raise ConfigError("NEURODESKTOP_T3_CODE_STARTUP_MODE must be 'lazy' or 'eager'")
    return Policy(
        home=home,
        base_dir=base_dir.resolve(),
        workdir=workdir,
        host=host,
        port=port,
        executable=executable.resolve(),
        provider_bin=provider_bin,
        startup_timeout=startup_timeout,
        startup_mode=startup_mode,
    )


def is_loopback_host(host: str) -> bool:
    """Return True when ``host`` refers to a local loopback interface."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _path_exists_fail_open(path: Path) -> bool:
    """Return True if ``path`` exists or cannot be inspected due to an OS error.

    Uses ``os.stat`` directly because Python 3.14+ ``Path.exists()`` swallows
    ``PermissionError`` and returns ``False`` instead of raising.
    """
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        # Fail open on unreadable state so a linked desktop is never stranded.
        return True


def has_saved_connect_link(base_dir: Path) -> bool:
    """Return True when persisted T3 Connect state warrants eager startup."""
    secrets_dir = base_dir / "userdata" / "secrets"
    if _path_exists_fail_open(secrets_dir / CLOUD_CLI_DESIRED_LINK_FILE):
        return True
    try:
        os.stat(secrets_dir / CLOUD_LINK_REVOKED_FILE)
        return False
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return True
    try:
        for name in CLOUD_NATIVE_LINK_FILES:
            os.stat(secrets_dir / name)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def should_autostart(policy: Policy) -> tuple[bool, str]:
    """Return ``(autostart, reason)`` for Jupyter Server boot."""
    if policy.startup_mode == "eager":
        return True, "NEURODESKTOP_T3_CODE_STARTUP_MODE=eager"
    if not is_loopback_host(policy.host):
        return True, f"non-loopback host {policy.host}"
    if has_saved_connect_link(policy.base_dir):
        return True, "saved T3 Connect link"
    return False, "lazy startup"


def server_command(policy: Policy) -> list[str]:
    """Return the fixed, shell-free argv used for every managed server."""

    return [
        str(policy.executable),
        "serve",
        "--mode",
        "web",
        "--no-browser",
        "--host",
        policy.host,
        "--port",
        str(policy.port),
        "--base-dir",
        str(policy.base_dir),
        str(policy.workdir),
    ]


@dataclass(frozen=True)
class ProviderSeed:
    """A provider instance the image seeds into T3's settings.

    The driver name doubles as the instance id. A missing launcher lets T3
    install and update its own runtime in the user profile.
    """

    driver: str
    launcher: str | None
    # T3 ships some drivers disabled, so their instances need an explicit flag.
    disabled_by_default: bool = False
    # Legacy ``providers.<driver>`` blobs that hold no user configuration.
    # T3 writes ``{"enabled": false}`` for its own default-off drivers.
    inert_legacy: tuple[Mapping[str, object], ...] = ()
    # Earlier images wrote this driver's default into ``providers.<driver>``.
    # Only such a driver can own an entry matching the config seeded below;
    # for every other driver an identical entry was authored by the user.
    promotes_image_default: bool = False
    setup_mode: str | None = None

    def binary_config(self, provider_bin: Path) -> dict[str, str]:
        return (
            {"binaryPath": str(provider_bin / self.launcher)} if self.launcher else {}
        )

    def instance(self, provider_bin: Path) -> dict[str, object]:
        config = self.binary_config(provider_bin)
        if self.setup_mode is not None:
            config["setupMode"] = self.setup_mode
        instance: dict[str, object] = {"driver": self.driver}
        if self.disabled_by_default:
            instance["enabled"] = True
        instance["config"] = config
        return instance

    def prepare_instance(
        self,
        instances: Mapping[str, object],
        providers: Mapping[str, object],
        provider_bin: Path,
    ) -> dict[str, object] | None:
        current = instances.get(self.driver)
        if self.setup_mode is not None and isinstance(current, dict):
            previous: dict[str, object] = {
                "driver": self.driver,
                "config": self.binary_config(provider_bin),
            }
            # T3 can write the enabled flag back when saving a seeded instance.
            if current.get("enabled") is True:
                previous["enabled"] = True
            if current == previous:
                return {**current, **self.instance(provider_bin)}
        if self.is_user_owned(instances, providers, provider_bin):
            return None
        return self.instance(provider_bin)

    def is_user_owned(
        self,
        instances: Mapping[str, object],
        providers: Mapping[str, object],
        provider_bin: Path,
    ) -> bool:
        if self.driver in instances:
            return True
        if any(
            isinstance(instance, dict) and instance.get("driver") == self.driver
            for instance in instances.values()
        ):
            return True
        if self.driver not in providers:
            return False
        legacy = providers[self.driver]
        if self.promotes_image_default and legacy == self.binary_config(provider_bin):
            return False
        return legacy not in self.inert_legacy


CODEX_SEED = ProviderSeed(
    "codex", "codex", promotes_image_default=True, setup_mode="existing"
)
PROVIDER_SEEDS = (
    CODEX_SEED,
    ProviderSeed("claudeAgent", "claude"),
    ProviderSeed("antigravity", None, disabled_by_default=True),
    ProviderSeed(
        "opencode",
        "opencode",
        disabled_by_default=True,
        inert_legacy=({}, {"enabled": False}),
    ),
)


def prepare_startup_settings(policy: Policy) -> None:
    """Seed absent providers without overriding user settings or update preferences."""
    directory = policy.base_dir / "userdata"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "settings.json"
    settings: object
    try:
        settings = json.loads(target.read_text())
    except FileNotFoundError:
        settings = {}
    except (ValueError, UnicodeError):
        return  # Let T3 report malformed user settings without replacing them.
    if not isinstance(settings, dict):
        return
    instances = settings.get("providerInstances", {})
    providers = settings.get("providers", {})
    if (
        isinstance(instances, dict)
        and isinstance(providers, dict)
        and all(isinstance(instance, dict) for instance in instances.values())
    ):
        seeded = {}
        for seed in PROVIDER_SEEDS:
            instance = seed.prepare_instance(instances, providers, policy.provider_bin)
            if instance is not None:
                seeded[seed.driver] = instance
        if seeded:
            updated = {**instances, **seeded}
            settings["providerInstances"] = updated
            # Managed Codex accounts can reject T3's full-access turn even
            # after a successful probe. Seed the shared new-chat default only
            # during setup or migration, preserving later resets in T3.
            codex = updated.get("codex", {})
            if (
                codex.get("driver") == "codex"
                and codex.get("enabled", True)
                and codex.get("config")
                == CODEX_SEED.instance(policy.provider_bin)["config"]
            ):
                settings.setdefault("defaultRuntimeMode", "auto-accept-edits")
            _write_settings(directory, settings)


def _write_settings(directory: Path, settings: Mapping[str, object]) -> None:
    target = directory / "settings.json"
    descriptor, name = tempfile.mkstemp(prefix=".settings-", dir=directory)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(settings, stream, indent=2)
            stream.write("\n")
        os.replace(name, target)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name)


def server_environment(policy: Policy, environ: Mapping[str, str]) -> dict[str, str]:
    """Give T3 quiet, image-owned providers and private persistent state."""

    # A parent T3 desktop or harness exports service-launcher IPC and bearer
    # variables. They belong to that process tree and can make this independent
    # server attach to the wrong launcher or inherit a credential. Rebuild the
    # complete T3 namespace from the policy below.
    child = {
        name: value
        for name, value in environ.items()
        if not name.startswith(("T3_", "T3CODE_"))
    }
    current_path = child.get("PATH", "")
    child.update(
        {
            "HOME": str(policy.home),
            "PATH": str(policy.provider_bin)
            + (os.pathsep + current_path if current_path else ""),
            "CODEX_PATH": str(policy.provider_bin / "codex"),
            "T3CODE_CLOUDFLARED_PATH": "/usr/local/bin/cloudflared",
            "CLAUDE_CODE_EXECUTABLE": str(policy.provider_bin / "claude"),
            "T3CODE_HOME": str(policy.base_dir),
            "T3CODE_HOST": policy.host,
            "T3CODE_PORT": str(policy.port),
            "T3CODE_LOG_LEVEL": "Warn",
            "T3CODE_TRACE_MIN_LEVEL": "Warn",
            "T3CODE_TRACE_TIMING_ENABLED": "false",
            "T3CODE_TRACE_FILE": "/dev/null",
            "T3CODE_NO_BROWSER": "true",
            "T3CODE_AUTO_BOOTSTRAP_PROJECT_FROM_CWD": "false",
        }
    )
    from .naming import environment_label

    child["NEURODESKTOP_T3_CODE_LABEL"] = environment_label(policy, environ)
    return child


def find_free_port() -> int:
    """Reserve and release a loopback port for isolated process tests."""

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


class T3Supervisor:
    """Own exactly one T3 process until Jupyter Server shuts down."""

    def __init__(
        self,
        policy: Policy,
        *,
        environ: Mapping[str, str] | None = None,
        logger: logging.Logger | None = None,
        restart_limit: int = 5,
    ) -> None:
        self.policy = policy
        self.environ = dict(os.environ if environ is None else environ)
        self.log = logger or logging.getLogger(__name__)
        self.restart_limit = restart_limit
        self.state = ServiceState.STOPPED
        self._has_started = False
        self.pid: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self.connect_tunnel_limit: int | None = None
        self._output_reader: asyncio.Task[None] | None = None

    @property
    def has_started(self) -> bool:
        return self._has_started

    async def _read_output(self, stream: asyncio.StreamReader) -> None:
        # Drain continuously so a noisy child cannot block. Raw output is never
        # persisted or logged; retain only a bounded overlap for split messages.
        overlap = b""
        while chunk := await stream.read(4096):
            output = overlap + chunk
            limit = relay_tunnel_limit(output)
            if limit is not None:
                self.connect_tunnel_limit = limit
            overlap = output[-256:]

    async def _stop_output_reader(self) -> None:
        if self._output_reader is not None:
            self._output_reader.cancel()
            with suppress(asyncio.CancelledError):
                await self._output_reader
            self._output_reader = None

    def start(self) -> None:
        """Start ownership once; repeated calls keep the existing task.

        Calling this after the sidecar parks starts a fresh restart budget.
        """

        if self._task is not None and not self._task.done():
            return
        self._has_started = True
        self._ready.clear()
        self.state = ServiceState.STARTING
        self._task = asyncio.create_task(self.run(), name="neurodesk-t3-code")

    async def wait_ready(self, *, timeout: float | None = None) -> None:
        """Wait until T3 answers HTTP requests or the restart budget parks it."""

        await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        if self.state is not ServiceState.READY:
            raise RuntimeError(f"T3 Code did not start: {self.state.value}")

    async def run(self) -> None:
        """Start, monitor, and restart the child within a bounded budget."""

        failures = 0
        # Publish PARKED only after cleanup: Retry starts a new task only once
        # this one has finished.
        parked = False
        try:
            if await self._port_accepting():
                parked = True
                self.log.warning(
                    "T3 Code could not start because %s:%s is in use.",
                    self.policy.host,
                    self.policy.port,
                )
                return

            while failures < self.restart_limit:
                self.state = ServiceState.STARTING
                try:
                    self.policy.base_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    prepare_startup_settings(self.policy)
                    self.connect_tunnel_limit = None
                    self._process = await asyncio.create_subprocess_exec(
                        *server_command(self.policy),
                        env=server_environment(self.policy, self.environ),
                        cwd=self.policy.workdir,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        start_new_session=True,
                    )
                except OSError as error:
                    failures += 1
                    self.log.warning(
                        "T3 Code process could not start (%s); Jupyter remains available.",
                        error.strerror or type(error).__name__,
                    )
                    if failures < self.restart_limit:
                        self.state = ServiceState.BACKING_OFF
                        await asyncio.sleep(min(2 ** (failures - 1), 8))
                    continue
                # stdout=PIPE above guarantees a reader.
                assert self._process.stdout is not None
                self._output_reader = asyncio.create_task(
                    self._read_output(self._process.stdout)
                )
                self.pid = self._process.pid
                if await self._wait_for_listener():
                    self.state = ServiceState.READY
                    self._ready.set()
                    self.log.info(
                        "T3 Code is listening on %s:%s as pid %s.",
                        self.policy.host,
                        self.policy.port,
                        self.pid,
                    )
                    await self._process.wait()
                    self._ready.clear()
                await self._stop_output_reader()
                failures += 1
                self.pid = None
                self._process = None
                if failures < self.restart_limit:
                    self.state = ServiceState.BACKING_OFF
                    await asyncio.sleep(min(2 ** (failures - 1), 8))

            parked = True
            self.log.warning(
                "T3 Code stopped after %s failed starts; Jupyter remains available. "
                "Retry SciGent from the launcher to start it again.",
                failures,
            )
        except Exception as error:
            # Park rather than stop so Retry SciGent can recover once the cause
            # (for example a user settings file) is repaired.
            parked = True
            self.log.warning(
                "T3 Code supervision failed (%s); Jupyter remains available. "
                "Retry SciGent from the launcher to start it again.",
                type(error).__name__,
            )
        finally:
            await self._terminate_process()
            await self._stop_output_reader()
            self.state = ServiceState.PARKED if parked else ServiceState.STOPPED
            # wait_ready() has no default deadline, so every exit must release it.
            self._ready.set()

    async def close(self) -> None:
        """Cancel supervision and stop the complete T3 process group."""

        task = self._task
        if task is None:
            self.state = ServiceState.STOPPED
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        self._task = None
        self.pid = None
        self.state = ServiceState.STOPPED

    async def _wait_for_listener(self) -> bool:
        """Wait for HTTP readiness within the startup deadline, terminating on timeout."""
        deadline = asyncio.get_running_loop().time() + self.policy.startup_timeout
        while asyncio.get_running_loop().time() < deadline:
            if self._process is None or self._process.returncode is not None:
                return False
            if await self._http_responding():
                return True
            await asyncio.sleep(0.1)
        self.log.warning(
            "T3 Code did not answer within %s seconds; stopping this attempt.",
            self.policy.startup_timeout,
        )
        await self._terminate_process()
        return False

    async def _http_responding(self) -> bool:
        """Probe the local environment endpoint without credentials or proxy routing."""
        writer = None
        try:
            async with asyncio.timeout(0.5):
                reader, writer = await asyncio.open_connection(
                    self.policy.readiness_host,
                    self.policy.port,
                )
                writer.write(
                    b"GET /.well-known/t3/environment HTTP/1.1\r\n"
                    b"Host: localhost\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                status = (await reader.readline()).split()
                return (
                    len(status) >= 2
                    and status[0] in {b"HTTP/1.0", b"HTTP/1.1"}
                    and status[1] == b"200"
                )
        except (OSError, TimeoutError, ValueError):
            return False
        finally:
            if writer is not None:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

    async def _port_accepting(self) -> bool:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.policy.readiness_host, self.policy.port),
                timeout=0.25,
            )
        except (TimeoutError, OSError):
            return False
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
        return True

    async def _terminate_process(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            self._process = None
            self.pid = None
            return
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
        except TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        self._process = None
        self.pid = None
