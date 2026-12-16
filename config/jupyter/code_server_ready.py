#!/usr/bin/python3 -I
"""Expose code-server's Unix socket only after its routes are registered.

code-server 4.138.0 listens and applies ``--socket-mode`` before it registers
``/healthz`` and the editor routes. jupyter-server-proxy 4.5.0 treats any HTTP
response as ready, so it could forward a user's first request to the empty
router and show a 404. Start code-server on a staging socket beside the
proxy's path and rename it into place once ``/healthz`` answers 200.

Usage: code_server_ready.py CODE_SERVER [ARGS...] --socket PATH [ARGS...]
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import ctypes
import fcntl
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path


PR_SET_PDEATHSIG = 1
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class SocketPublication:
    """Own one launch's staging path and any socket it publishes.

    The target path can outlive this launcher when a successor replaces it.
    Holding an ``O_PATH`` reference to the published inode prevents inode reuse
    while this launch is alive, and serializing target mutations with a sibling
    lock file keeps cleanup scoped to the socket this instance placed there.
    """

    def __init__(self, command: list[str], target: Path, staging: Path) -> None:
        self.command = command
        self.target = target
        self.staging = staging
        self._lock_path = target.with_name(f".{target.name}.lock")
        self._published_identity: tuple[int, int] | None = None
        self._published_fd: int | None = None

    def __del__(self) -> None:
        fd = getattr(self, "_published_fd", None)
        if fd is not None:
            self._published_fd = None
            try:
                os.close(fd)
            except OSError:
                pass

    def _release_published(self) -> None:
        self._published_identity = None
        if self._published_fd is not None:
            fd = self._published_fd
            self._published_fd = None
            os.close(fd)

    @classmethod
    def from_command(cls, command: list[str]) -> SocketPublication:
        if command.count("--socket") != 1:
            raise ValueError("expected exactly one '--socket PATH' argument")
        index = command.index("--socket")
        if index == 0 or not command[0] or index + 1 >= len(command):
            raise ValueError("expected executable and '--socket PATH' argument")
        raw_target = command[index + 1]
        if os.path.basename(raw_target) in ("", ".", ".."):
            raise ValueError("expected '--socket PATH' to name a socket file")
        target = Path(raw_target)
        # A per-launch name keeps an orphan from a timed-out launch, which
        # libuv unlinks by path on shutdown, from removing this launch's socket.
        staging = target.with_name(f".{target.name}.{os.getpid()}.starting")
        staged_command = [
            *command[: index + 1],
            str(staging),
            *command[index + 2 :],
        ]
        return cls(staged_command, target, staging)

    @staticmethod
    def _identity(path: Path) -> tuple[int, int]:
        status = path.lstat()
        return status.st_dev, status.st_ino

    @contextmanager
    def _target_lock(self) -> Iterator[None]:
        # Keep the lock file in place; unlinking it would let concurrent
        # launchers open and lock distinct inodes for the same target path.
        fd = os.open(
            self._lock_path,
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def prepare(self) -> None:
        """Remove paths left by an earlier launch before starting the child."""
        with self._target_lock():
            for stale in (self.target, self.staging):
                stale.unlink(missing_ok=True)
            self._release_published()

    def publish(self) -> None:
        """Move the ready socket into place and remember that exact socket."""
        with self._target_lock():
            published_fd = os.open(
                self.staging, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
            )
            try:
                status = os.fstat(published_fd)
                identity = (status.st_dev, status.st_ino)
                os.replace(self.staging, self.target)
            except BaseException:
                os.close(published_fd)
                raise
            self._release_published()
            self._published_fd = published_fd
            self._published_identity = identity

    def cleanup(self) -> None:
        """Remove this launch's paths without touching a successor's target."""
        self.staging.unlink(missing_ok=True)
        if self._published_identity is None:
            return
        try:
            with self._target_lock():
                try:
                    if self._identity(self.target) == self._published_identity:
                        self.target.unlink()
                except FileNotFoundError:
                    pass
                self._release_published()
        except FileNotFoundError:
            self._release_published()


def staging_command(command: list[str]) -> tuple[list[str], Path, Path]:
    """Return *command* listening on a staging socket, and both socket paths."""
    publication = SocketPublication.from_command(command)
    return publication.command, publication.target, publication.staging


def healthz_status(endpoint: Path) -> int | None:
    """Return the HTTP status of ``GET /healthz``, or None if unreachable."""
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(endpoint))
            client.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            response = b""
            while b"\r\n" not in response and (chunk := client.recv(4096)):
                response += chunk
    except OSError:
        return None
    fields = response.split(b"\r\n", 1)[0].split(b" ")
    return int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None


def _die_with_parent(parent: int) -> None:
    # Jupyter Server Proxy may SIGKILL this launcher; take code-server with it.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
    if os.getppid() != parent:
        os._exit(1)


def run(command: list[str], poll_interval: float = 0.05) -> int:
    publication = SocketPublication.from_command(command)
    publication.prepare()

    parent = os.getpid()
    child = subprocess.Popen(
        publication.command, preexec_fn=lambda: _die_with_parent(parent)
    )
    for signum in FORWARDED_SIGNALS:
        signal.signal(signum, lambda received, _frame: child.send_signal(received))

    try:
        while child.poll() is None:
            if healthz_status(publication.staging) == 200:
                try:
                    publication.publish()
                except FileNotFoundError:
                    # The child may have unlinked its staging socket while
                    # shutting down right after answering /healthz; wait for it
                    # to exit and report its actual status.
                    pass
                break
            time.sleep(poll_interval)
        returncode = child.wait()
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait()
        publication.cleanup()
    return 128 - returncode if returncode < 0 else returncode


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    return run(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
