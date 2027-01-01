"""Check startup outcomes in the installed image, for its configured mode."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import time

import pytest


LOG = Path("/tmp/neurodesktop-deferred-startup.log")
DONE = Path("/tmp/neurodesktop-deferred-startup.done")
CVMFS_MODE = os.environ.get("NEURODESKTOP_CVMFS_STARTUP_MODE", "lazy")
SLURM_MODE = os.environ.get("NEURODESKTOP_SLURM_STARTUP_MODE", "lazy")


@pytest.fixture(scope="module")
def deferred_log():
    if "lazy" not in (CVMFS_MODE, SLURM_MODE):
        pytest.skip("Neither CVMFS nor Slurm is in lazy mode")

    deadline = time.monotonic() + 5
    while not LOG.is_file() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert LOG.is_file(), f"Deferred worker did not create {LOG} within 5s"

    deadline = time.monotonic() + 180
    while not DONE.is_file() and time.monotonic() < deadline:
        time.sleep(2)
    assert DONE.is_file(), f"Deferred startup did not complete within 180s.\n{LOG.read_text()}"
    # The worker appends to the log across restarts. An earlier external mount
    # or successful wait must not satisfy the checks for the current boot.
    _, start, current = LOG.read_text().rpartition("[TIMING] wait-for-jupyter started")
    assert start, f"Missing Jupyter wait phase in {LOG}"
    return current


def test_deferred_startup_completes_after_jupyter(deferred_log):
    assert "Jupyter did not become available" not in deferred_log, deferred_log
    assert re.search(
        r"\[TIMING\] wait-for-jupyter completed in \d+ms.*"
        r"\[deferred\] Deferred initialization complete\.",
        deferred_log, re.DOTALL,
    ), deferred_log


def test_eager_no_deferred_worker():
    if (CVMFS_MODE, SLURM_MODE) != ("eager", "eager"):
        pytest.skip("Not running in full eager mode")
    assert not LOG.exists() and not DONE.exists()


def test_slurm_responds_after_deferred(deferred_log):
    if SLURM_MODE != "lazy" or os.environ.get("NEURODESKTOP_SLURM_ENABLE") == "0":
        pytest.skip("Deferred Slurm is disabled")
    if os.environ.get("NEURODESKTOP_SLURM_MODE") == "host":
        pytest.skip("Slurm is in host mode")

    deadline = time.monotonic() + 30
    while True:
        ping = subprocess.run(["scontrol", "ping"], capture_output=True, text=True, timeout=30)
        if ping.returncode == 0 and "UP" in ping.stdout.upper().split():
            return
        if time.monotonic() >= deadline:
            pytest.fail(f"Slurm unavailable 30s after startup. {ping.stdout}{ping.stderr}")
        time.sleep(2)


def test_cvmfs_cache_matches_active_server_order(deferred_log):
    if CVMFS_MODE != "lazy" or os.environ.get("CVMFS_DISABLE", "").lower() in ("true", "1"):
        pytest.skip("Deferred CVMFS is disabled")
    assert Path("/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules").is_dir(), deferred_log
    if ("[deferred] CVMFS already mounted. Skipping." in deferred_log
            or "[deferred] CVMFS is ready (external mount)." in deferred_log):
        pytest.skip("External CVMFS mounts do not use Neurodesktop server selection")

    def fields(variable, default):
        path = Path(os.environ.get(variable) or default).expanduser()
        return dict(word.split("=", 1) for word in shlex.split(path.read_text(), comments=True))

    cache = fields("NEURODESKTOP_CVMFS_CACHE_FILE", "~/.cache/neurodesktop/cvmfs-selection.env")
    config = fields("NEURODESKTOP_CVMFS_TARGET_CONFIG", "/etc/cvmfs/config.d/neurodesk.ardc.edu.au.conf")
    assert int(cache["CACHED_TIMESTAMP"]) > 0
    assert cache["CACHED_CVMFS_SERVER_URL"]
    assert cache["CACHED_CVMFS_SERVER_URL"] == config["CVMFS_SERVER_URL"]
