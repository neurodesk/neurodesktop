#!/usr/bin/python3 -I
"""The `neurodesk` command: one entry point for the Neurodesktop helpers.

Each helper stays an independent executable under its original name, so its
privilege model, interpreter and existing callers (kernelspecs, the menu's
update.sh, agent guidance) are unchanged. This dispatcher only maps
`neurodesk <command>` onto that executable and adds three read-only commands
of its own: `check`, `test` and `info`.
"""

from __future__ import annotations

import difflib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

BIN_DIR = Path("/usr/local/bin")
TESTS_DIR = Path("/opt/tests")
TEST_PYTHON = Path("/opt/conda/bin/python")
CVMFS_REPOSITORY = Path("/cvmfs/neurodesk.ardc.edu.au")
CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_CGROUP = Path("/proc/self/cgroup")
PROC_MEMINFO = Path("/proc/meminfo")
DOCS_URL = "https://neurodesk.org/getting-started/neurodesktop/neurodesk-cli/"
GROUPS = ("Analysis", "Environment", "Agents")

Exec = Callable[[str, list[str]], object]
Builtin = Callable[[Sequence[str], Exec], int]


@dataclass(frozen=True)
class Command:
    words: tuple[str, ...]
    group: str
    summary: str
    target: str | Builtin

    @property
    def name(self) -> str:
        return " ".join(self.words)


def usage() -> str:
    width = max(len(command.name) for command in COMMANDS) + 2
    lines = [
        "usage: neurodesk <command> [<args>]",
        "",
        "Neurodesk helper commands for Neurodesktop.",
    ]
    for group in GROUPS:
        lines += ["", f"{group}:"]
        lines += [f"  {command.name:<{width}} {command.summary}"
                  for command in COMMANDS if command.group == group]
    lines += [
        "",
        "Run 'neurodesk <command> --help' for the options of a command.",
        "Older names such as neurodesk-cite and neurodesk-kernel keep working.",
        f"Documentation: {DOCS_URL}",
    ]
    return "\n".join(lines) + "\n"


def find(words: Sequence[str]) -> tuple[Command | None, list[Command]]:
    """Return the command named by the leading words and the partial matches."""
    for command in COMMANDS:
        if tuple(words[:len(command.words)]) == command.words:
            return command, []
    partial = [command for command in COMMANDS if words and command.words[0] == words[0]]
    return None, partial


def unknown(name: str) -> int:
    names = sorted({command.words[0] for command in COMMANDS})
    message = f"neurodesk: unknown command '{name}'."
    close = difflib.get_close_matches(name, names, n=1)
    if close:
        message += f" Did you mean '{close[0]}'?"
    print(f"{message}\nRun 'neurodesk --help' to list commands.", file=sys.stderr)
    return 2


# --- check -----------------------------------------------------------------

@dataclass(frozen=True)
class Result:
    status: str  # PASS, FAIL or SKIP
    detail: str


@dataclass(frozen=True)
class HealthCheck:
    """One named health check and its user-facing description."""

    name: str
    summary: str
    handler: Callable[[], Result]


def run(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    """Run argv; return None, without waiting for it to exit, after timeout."""
    try:
        process = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True)
    except OSError as error:
        return subprocess.CompletedProcess(list(argv), 127, "", str(error))
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # A process in uninterruptible CVMFS I/O cannot exit, and a descendant
        # can hold its pipes open, so signal the group and abandon it.
        try:
            os.killpg(process.pid, 9)
        except OSError:
            pass
        return None
    return subprocess.CompletedProcess(list(argv), process.returncode, stdout, stderr)


def first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "no output")


# A hung FUSE mount blocks the caller forever, so every CVMFS read happens in
# a child process that a timeout can abandon.
CVMFS_PROBE = """
import os, sys
root = sys.argv[1]
print(len(os.listdir(os.path.join(root, "neurodesk-modules"))))
try:
    print(os.getxattr(root, "user.host").decode().strip())
except OSError:
    print("")
"""


def probe_cvmfs(timeout: float = 60) -> tuple[int, str] | str:
    """Return (module categories, active server) or a failure description."""
    result = run([sys.executable, "-I", "-c", CVMFS_PROBE, str(CVMFS_REPOSITORY)], timeout)
    if result is None:
        return f"no response from {CVMFS_REPOSITORY} within {timeout:.0f} s"
    if result.returncode != 0:
        return f"{CVMFS_REPOSITORY}/neurodesk-modules is not readable"
    count, _, host = result.stdout.partition("\n")
    return int(count), host.strip()


def check_cvmfs() -> Result:
    if os.environ.get("CVMFS_DISABLE", "").lower() in {"true", "1"}:
        return Result("SKIP", "CVMFS is disabled (CVMFS_DISABLE=true)")
    probed = probe_cvmfs()
    if isinstance(probed, str):
        return Result("FAIL", probed)
    count, host = probed
    if count == 0:
        return Result("FAIL", f"{CVMFS_REPOSITORY}/neurodesk-modules is empty")
    server = f" from {host}" if host else ""
    return Result("PASS", f"{count} module categories{server}")


def nvidia_devices() -> list[str]:
    if shutil.which("nvidia-smi") is None:
        return []
    result = run(["nvidia-smi", "-L"], 30)
    if result is None or result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line.startswith("GPU ")]


def check_gpu() -> Result:
    # The rendering probe needs NVIDIA EGL, so a CPU-only desktop must skip
    # before reaching it rather than fail.
    devices = nvidia_devices()
    if not devices:
        return Result("SKIP", "no NVIDIA GPU visible in this container")
    gpu_check = BIN_DIR / "neurodesktop-gpu-check"
    if not (os.environ.get("DISPLAY") and gpu_check.exists()):
        return Result("PASS", f"{len(devices)} NVIDIA device(s); run from a desktop "
                              "terminal to also check rendering")
    result = run([str(gpu_check)], 120)
    if result is None:
        return Result("FAIL", "the desktop rendering probe timed out")
    if result.returncode == 0:
        return Result("PASS", f"{len(devices)} NVIDIA device(s); OpenGL rendering works in this desktop")
    return Result("FAIL", first_line(result.stderr or result.stdout))


def check_slurm() -> Result:
    if shutil.which("sinfo") is None:
        return Result("SKIP", "Slurm is not installed")
    result = run(["sinfo", "--noheader", "--format=%P %t"], 15)
    if result is None:
        return Result("FAIL", "sinfo timed out; the controller may still be starting")
    if result.returncode != 0:
        return Result("FAIL", first_line(result.stderr))
    partitions = [line.split()[0] for line in result.stdout.splitlines() if line.split()]
    return Result("PASS", f"partitions: {', '.join(dict.fromkeys(partitions)) or 'none'}")


def check_t3() -> Result:
    setup = BIN_DIR / "t3_neurodesk_setup"
    socket = Path(f"/tmp/tailscale-{os.geteuid()}/tailscaled.sock")
    if not setup.exists():
        return Result("SKIP", "T3 Code is not installed")
    if not socket.exists():
        return Result("SKIP", "remote access is not set up; run 'neurodesk t3' to set it up")
    result = run([str(setup), "--check"], 60)
    if result is None:
        return Result("FAIL", "the T3 check timed out")
    if result.returncode != 0:
        return Result("FAIL", first_line(result.stderr).removeprefix("Setup stopped: "))
    return Result("PASS", "T3 Code and Tailscale are configured")


CHECKS = (
    HealthCheck(
        "cvmfs",
        "the Neurodesk CVMFS repository is mounted and lists modules",
        check_cvmfs,
    ),
    HealthCheck(
        "gpu",
        "an NVIDIA GPU is visible; in a desktop terminal, it renders OpenGL",
        check_gpu,
    ),
    HealthCheck("slurm", "the Slurm controller answers and lists partitions", check_slurm),
    HealthCheck(
        "t3", "T3 Code remote access through Tailscale is configured", check_t3
    ),
)


def check_help() -> str:
    """Render help from the same registry used to dispatch health checks."""
    choices = " | ".join(check.name for check in CHECKS)
    width = max(len(check.name) for check in CHECKS) + 2
    descriptions = "\n".join(
        f"  {check.name:<{width}}{check.summary}" for check in CHECKS
    )
    return f"""usage: neurodesk check [{choices}] ...

Run read-only health checks; with no names, run all of them.
Each check prints PASS, FAIL or SKIP. The exit status is 1 when a check fails.

{descriptions}
"""


def command_check(args: Sequence[str], _execv: Exec = os.execv) -> int:
    if any(arg in {"-h", "--help"} for arg in args):
        print(check_help(), end="")
        return 0
    checks = {check.name: check for check in CHECKS}
    unknown_names = [name for name in args if name not in checks]
    if unknown_names:
        print(f"neurodesk check: unknown check '{unknown_names[0]}'. "
              f"Choose from: {', '.join(checks)}.", file=sys.stderr)
        return 2
    names = list(dict.fromkeys(args)) or list(checks)
    failed = False
    for name in names:
        result = checks[name].handler()
        failed |= result.status == "FAIL"
        print(f"[{result.status}] {name:<6} {result.detail}", flush=True)
    return 1 if failed else 0


# --- test ------------------------------------------------------------------

TEST_HELP = f"""usage: neurodesk test [PYTEST_ARGS ...]

Run the image's container test suite in {TESTS_DIR} with pytest.
With no arguments, run every test. The full suite takes a while and some
tests need network access, CVMFS or a running desktop. Pass pytest options to
narrow it, for example:

  neurodesk test -k cvmfs
  neurodesk test -x -q
"""


def command_test(args: Sequence[str], execv: Exec = os.execv) -> int:
    if any(arg in {"-h", "--help"} for arg in args):
        print(TEST_HELP, end="")
        return 0
    if not (TESTS_DIR / "pytest.ini").is_file():
        print(f"neurodesk test: no installed test suite at {TESTS_DIR}.", file=sys.stderr)
        return 1
    # The suite is root-owned, so pytest's cache cannot be written there.
    execv(str(TEST_PYTHON), [str(TEST_PYTHON), "-m", "pytest", "-p", "no:cacheprovider",
                             "--rootdir", str(TESTS_DIR), str(TESTS_DIR), *args])
    return 0


# --- info ------------------------------------------------------------------

def read_text(path: str | Path) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def cgroup_dirs() -> list[Path]:
    group = next((line[3:] for line in read_text(PROC_CGROUP).splitlines()
                  if line.startswith("0::")), "").rstrip("/")
    dirs: list[Path] = []
    if group.startswith("/") and ".." not in group.split("/"):
        path = CGROUP_ROOT.joinpath(*group.lstrip("/").split("/"))
        if path.is_dir():
            while path != CGROUP_ROOT:
                dirs.append(path)
                path = path.parent
    dirs.append(CGROUP_ROOT)
    return dirs


def memory_limit() -> str:
    total_kib = next((int(line.split()[1]) for line in read_text(PROC_MEMINFO).splitlines()
                      if line.startswith("MemTotal:")), 0)
    limits = [int(v) for d in cgroup_dirs() if (v := read_text(d / "memory.max")).isdigit()]
    if total_kib:
        limits.append(total_kib * 1024)
    limit_bytes = min(limits, default=0)
    return f"{limit_bytes / 2**30:.1f} GiB" if limit_bytes else "unknown"


def cpu_limit() -> str:
    limits: list[float] = [len(os.sched_getaffinity(0))]
    for d in cgroup_dirs():
        quota, _, period = read_text(d / "cpu.max").partition(" ")
        if quota.isdigit() and period.strip().isdigit() and int(period):
            limits.append(int(quota) / int(period))
    return f"{min(limits):g}"


def command_info(args: Sequence[str], _execv: Exec = os.execv) -> int:
    if args:
        print("usage: neurodesk info\n\nShow the image version, resources, GPU and CVMFS state.",
              file=sys.stdout if args[0] in {"-h", "--help"} else sys.stderr)
        return 0 if args[0] in {"-h", "--help"} else 2
    rows = [
        ("Neurodesktop", os.environ.get("NEURODESKTOP_VERSION", "unknown")),
        ("User", f"{os.environ.get('USER') or os.getuid()} (home {Path.home()})"),
        ("CPUs", cpu_limit()),
        ("Memory", memory_limit()),
    ]
    storage = Path("/neurodesktop-storage")
    if storage.is_dir():
        usage_ = shutil.disk_usage(storage)
        rows.append(("Storage", f"{storage}: {usage_.free / 2**30:.1f} GiB free "
                                f"of {usage_.total / 2**30:.1f} GiB"))
    rows.append(("GPU", "; ".join(nvidia_devices()) or "none visible"))
    if os.environ.get("CVMFS_DISABLE", "").lower() in {"true", "1"}:
        rows.append(("CVMFS", "disabled"))
    else:
        probed = probe_cvmfs(timeout=20)
        rows.append(("CVMFS", probed if isinstance(probed, str) else
                     f"mounted, server {probed[1] or 'unknown'}"))
    width = max(len(label) for label, _ in rows) + 1
    for label, value in rows:
        print(f"{label + ':':<{width}} {value}")
    return 0


# --- dispatch ----------------------------------------------------------------

COMMANDS = (
    Command(("cite",), "Analysis", "Write CITATIONS.md for the Neurodesk tools you loaded",
            target="neurodesk-cite"),
    Command(("kernel",), "Analysis", "Use a tool container's Python as a notebook kernel",
            target="neurodesk-kernel"),
    Command(("uv",), "Analysis", "Create per-project uv notebook environments",
            target="neurodesk-uv"),
    Command(("jobs",), "Analysis", "Run analyses on remote SSH/Slurm sites (experimental)",
            target="neurodesk-jobs"),
    Command(("update",), "Environment", "Update the Neurodesk application menu",
            target="neurodesk-update"),
    Command(("check",), "Environment", "Check CVMFS, GPU, Slurm and T3 remote access",
            target=command_check),
    Command(("test",), "Environment", "Run the installed image test suite",
            target=command_test),
    Command(("info",), "Environment", "Show image version, resources, GPU and CVMFS",
            target=command_info),
    Command(("t3",), "Environment", "Set up T3 Code remote access through Tailscale",
            target="t3_neurodesk_setup"),
    Command(("agent", "preflight"), "Agents",
            "Show modules and Slurm limits before agent analysis",
            target="neurodesk-agent-preflight"),
    Command(("astra",), "Agents", "Publish ASTRA outputs and check their provenance",
            target="neurodesk-astra-provenance"),
    Command(("lightcone", "materialize"), "Agents",
            "Materialize a Lightcone output outside sbatch",
            target="neurodesk-lc-materialize"),
)


def main(argv: Sequence[str] | None = None, execv: Exec = os.execv) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(usage(), end="")
        return 0
    if args[0] == "--version":
        print(f"neurodesk {os.environ.get('NEURODESKTOP_VERSION', 'unknown')}")
        return 0
    if args[0] == "help":
        if len(args) == 1:
            print(usage(), end="")
            return 0
        args = [*args[1:], "--help"]

    command, partial = find(args)
    if command is None:
        if partial:
            names = ", ".join(f"'neurodesk {match.name}'" for match in partial)
            print(f"neurodesk {args[0]}: choose a command: {names}.", file=sys.stderr)
            return 2
        return unknown(args[0])
    rest = args[len(command.words):]
    if not isinstance(command.target, str):
        return command.target(rest, execv)
    target = BIN_DIR / command.target
    if not os.access(target, os.X_OK):
        print(f"neurodesk {command.name}: {target} is not installed in this image.", file=sys.stderr)
        return 1
    execv(str(target), [str(target), *rest])
    return 0


if __name__ == "__main__":
    sys.exit(main())
