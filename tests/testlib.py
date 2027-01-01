"""Shared helpers for both test tiers.

``tests/unit/`` runs against a repository checkout with no container: it covers
repository sources, importable Python modules, and shell scripts driven against
a temporary ``HOME``. ``tests/container/`` runs inside the built image, where it
is installed at ``/opt/tests/``, and covers only what a running container can
answer: mounts, installed kernels, services, and CVMFS.

Both tiers resolve their subject through the helpers here so that no test has to
know which layout it is running in.
"""

from contextlib import ExitStack, contextmanager
import socket

import importlib.util
import os
import signal
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

TESTS_DIR = Path(__file__).resolve().parent

#: ``/opt/tests`` in the image, ``<checkout>/tests`` on a developer machine.
IN_IMAGE = TESTS_DIR == Path("/opt/tests")

#: The repository checkout, or ``None`` when running from the installed copy.
REPO_ROOT = None if IN_IMAGE else TESTS_DIR.parent

GIB = 1024**3

#: Cgroup v2 trees for every reader of the container's limits. Each case has the
#: process's own group, (memory.max, cpu.max quota) per directory, and the
#: memory limit and CPU count that apply.
CGROUP_V2_CASES = {
    "host-namespace": (
        "/system.slice/docker-abc.scope",
        {"system.slice/docker-abc.scope": (2 * GIB, 150000), "system.slice": ("max", "max")},
        (2 * GIB, 1.5),
    ),
    "parent-only": (
        "/system.slice/docker-abc.scope",
        {"system.slice/docker-abc.scope": ("max", "max"), "system.slice": (3 * GIB, 250000)},
        (3 * GIB, 2.5),
    ),
    "parent-stricter": (
        "/system.slice/docker-abc.scope",
        {"system.slice/docker-abc.scope": (4 * GIB, 300000), "system.slice": (2 * GIB, 150000)},
        (2 * GIB, 1.5),
    ),
    "no-limit": (
        "/system.slice/docker-abc.scope",
        {"system.slice/docker-abc.scope": ("max", "max"), "system.slice": ("max", "max")},
        (None, None),
    ),
    # Slurm setup moves processes here; the container's limits stay at the root.
    "private-namespace-subgroup": (
        "/neurodesktop",
        {"neurodesktop": ("max", "max"), ".": (2 * GIB, 150000)},
        (2 * GIB, 1.5),
    ),
    "outside-namespace": (
        "/../other",
        {"../other": (GIB, 50000), ".": (2 * GIB, 150000)},
        (2 * GIB, 1.5),
    ),
    "missing-directory": (
        "/system.slice/missing.scope",
        {"system.slice": (GIB, 50000), ".": (2 * GIB, 150000)},
        (2 * GIB, 1.5),
    ),
}


def write_cgroup_v2_tree(root, limits):
    """Write memory.max and cpu.max for each directory below *root*."""
    root.mkdir(exist_ok=True)
    for directory, (memory, quota) in limits.items():
        group = root / directory
        group.mkdir(parents=True, exist_ok=True)
        (group / "memory.max").write_text(f"{memory}\n")
        (group / "cpu.max").write_text(f"{quota} 100000\n")



def repo_path(relative):
    """Absolute path to *relative* inside the repository checkout.

    Only valid in the unit tier; the checkout does not exist inside the image.
    """
    if REPO_ROOT is None:
        raise AssertionError(
            f"{relative} is a repository source and is not available inside the "
            "image; this test belongs under tests/unit/"
        )
    return REPO_ROOT / relative


def first_existing_path(*candidates):
    """Return the first candidate that exists, or raise listing all of them."""
    for candidate in candidates:
        path = Path(candidate)
        if path.exists():
            return path
    checked = ", ".join(str(candidate) for candidate in candidates)
    raise AssertionError(f"None of these paths exist: {checked}")


def resolve_source(installed, relative):
    """Resolve a file that the image installs and the checkout also carries.

    *installed* is the absolute path the Dockerfile installs it to — or a
    sequence of them, tried in order, for files with a generated variant that
    should win over the shipped template. *relative* is the path inside the
    repository. The installed copy wins so that container tests assert against
    what actually shipped; the checkout is the fallback so the same test runs in
    the unit tier.
    """
    if isinstance(installed, (str, Path)):
        installed = [installed]
    candidates = [Path(candidate) for candidate in installed]
    if REPO_ROOT is not None:
        candidates.append(REPO_ROOT / relative)
    return first_existing_path(*candidates)


def load_source_module(name, installed, relative):
    """Import a Python source file that ships both installed and in the checkout.

    Resolution follows :func:`resolve_source`. The resolved path is recorded on
    the module as ``SOURCE_PATH`` so tests can assert against the file itself.
    """
    path = resolve_source(installed, relative)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.SOURCE_PATH = path
    return module


def assert_jupyterlab_url(current_url, lab_url):
    """Allow Lab's document routes while rejecting navigation outside this app."""
    current = urlsplit(current_url)
    lab = urlsplit(lab_url)
    assert (current.scheme, current.netloc) == (lab.scheme, lab.netloc), current_url
    lab_path = lab.path.rstrip("/")
    assert current.path == lab_path or current.path.startswith(lab_path + "/"), current_url


def reload_browsing_context(bidi, context):
    """Start a BiDi reload and leave application readiness to the caller.

    Waiting for ``interactive`` makes the command fail when an application
    supersedes the requested navigation while it starts.  ``none`` returns
    once the reload commits; browser tests can then wait on their actual
    user-visible readiness condition.
    """
    return bidi.request(
        "browsingContext.reload",
        {"context": context, "wait": "none"},
    )


def run_workflow(args, *, cwd=None, timeout=180):
    """Bound the whole pipeline, including child processes, on timeout."""
    with subprocess.Popen(
        args, cwd=cwd, start_new_session=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            raise
        return process.returncode, output.strip()


def run_cmd(cmd, cwd=None, env=None, timeout=None):
    """Run *cmd* through the shell, returning ``(exit_code, combined_output)``.

    *env* overlays the caller's environment rather than replacing it, so a test
    can override one variable without having to rebuild ``PATH``.
    """
    merged_env = None
    if env is not None:
        merged_env = os.environ.copy()
        merged_env.update(env)
    process = subprocess.run(
        cmd,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=cwd,
        env=merged_env,
        timeout=timeout,
    )
    return process.returncode, process.stdout.strip()


def run_cmd_streams(cmd, cwd=None, env=None, timeout=None):
    """Run *cmd* and return ``(exit_code, stdout, stderr)`` separately.

    Use this when a command's stdout is the value under test and stderr may
    contain diagnostics that must not change that value.
    """
    merged_env = None
    if env is not None:
        merged_env = os.environ.copy()
        merged_env.update(env)
    process = subprocess.run(
        cmd,
        shell=True,
        capture_output=True,
        text=True,
        cwd=cwd,
        env=merged_env,
        timeout=timeout,
    )
    return process.returncode, process.stdout.strip(), process.stderr.strip()


def process_running(pid):
    """Return whether *pid* is running. A dead (X) or zombie (Z) process has exited."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
            fields = stat.read().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        # A process reaped after the open makes the read raise ProcessLookupError.
        return False
    return fields[0] not in ("X", "Z")


@contextmanager
def reserved_tcp_ports(count):
    """Hold distinct loopback ports until callers close them or the scope exits."""
    with ExitStack() as stack:
        reservations = []
        for _ in range(count):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            reservations.append(sock)
        yield reservations


class GuacamoleInstructions:
    """Decode length-prefixed instructions across WebSocket message boundaries."""

    def __init__(self):
        self.buffer = ""
        self.elements = []

    def feed(self, text):
        self.buffer += text
        instructions = []
        while "." in self.buffer:
            dot = self.buffer.index(".")
            length = int(self.buffer[:dot])
            end = dot + 1 + length
            if len(self.buffer) <= end:
                break
            separator = self.buffer[end]
            if separator not in ",;":
                raise ValueError("Invalid Guacamole element separator")
            self.elements.append(self.buffer[dot + 1:end])
            self.buffer = self.buffer[end + 1:]
            if separator == ";":
                instructions.append(self.elements)
                self.elements = []
        return instructions


def guacamole_instruction(*elements):
    return ",".join(f"{len(element)}.{element}" for element in elements) + ";"
