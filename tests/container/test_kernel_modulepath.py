"""Regression tests for the notebook MODULEPATH bug.

The bug: installing a local container (creating
/neurodesktop-storage/containers/modules/) caused the notebook kernels to
see only that directory on MODULEPATH, hiding the CVMFS catalogue. The fix
is twofold:

  1. environment_variables.sh no longer collapses MODULEPATH to
     OFFLINE_MODULES when CVMFS is temporarily invisible; it nudges autofs
     and expands the per-category CVMFS subdirectories (transparent-
     singularity layout) when CVMFS is mounted.
  2. Every installed Jupyter kernelspec is wrapped with
     /opt/neurodesktop/kernel_wrapper.sh so each kernel spawn re-sources
     environment_variables.sh and picks up the current CVMFS state -
     mirroring what /etc/bash.bashrc does for terminal shells.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest


WRAPPER = "/opt/neurodesktop/kernel_wrapper.sh"
CVMFS_MODULES_PARENT = "/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules"
SYSTEM_KERNEL_ROOTS = (
    "/opt/conda/share/jupyter/kernels",
    "/usr/local/share/jupyter/kernels",
    "/usr/share/jupyter/kernels",
)


def _cvmfs_disabled():
    return os.environ.get("CVMFS_DISABLE", "false").lower() in ("true", "1")


def _discover_kernel_specs(roots):
    for root in roots:
        root_path = Path(root)
        if not root_path.is_dir():
            continue
        yield from root_path.glob("*/kernel.json")


def test_system_kernel_specs_are_wrapped():
    """Every kernelspec shipped in the image must invoke kernel_wrapper.sh.

    Without this, notebook kernels inherit a stale MODULEPATH from the
    Jupyter server (baked in lazy-CVMFS mode before the mount completed).
    """
    specs = list(_discover_kernel_specs(SYSTEM_KERNEL_ROOTS))
    assert specs, "No Jupyter kernel specs found under the system roots"

    unwrapped = []
    for spec_file in specs:
        spec = json.loads(spec_file.read_text())
        argv = spec.get("argv") or []
        if not argv or argv[0] != WRAPPER:
            unwrapped.append(str(spec_file))
    assert not unwrapped, (
        "These kernelspecs are missing the kernel_wrapper.sh prefix and "
        "will not refresh MODULEPATH at kernel spawn time: "
        + ", ".join(unwrapped)
    )


def test_wrapper_refreshes_the_child_environment_and_forwards_arguments(tmp_path):
    """Kernel startup must replace a stale server path and preserve argv and status."""
    local = tmp_path / "local containers"
    (local / "modules").mkdir(parents=True)
    result = subprocess.run(
        [WRAPPER, "/bin/bash", "-c", 'printf "%s\\n" "$MODULEPATH" "$@"; exit 37',
         "kernel", "two words", "", "*.ipynb"],
        env={**os.environ, "MODULEPATH": "/stale", "NEURODESKTOP_LOCAL_CONTAINERS": str(local)},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 37, result.stderr
    modulepath, *arguments = result.stdout.splitlines()
    assert arguments == ["two words", "", "*.ipynb"]
    paths = modulepath.split(":")
    assert paths[0] == f"{local}/modules/"
    assert "/stale" not in paths
    if _cvmfs_disabled():
        return
    assert any(path.startswith(CVMFS_MODULES_PARENT + "/") for path in paths[1:]), paths


def test_wrapper_sets_modulepath_with_cvmfs_expansion():
    """When CVMFS is mounted, the wrapper must produce a MODULEPATH that
    contains per-category subdirectories, not just the bare CVMFS parent
    (which would cause Lmod to show modules as <category>/<tool>/<version>
    instead of <tool>/<version>).
    """
    if _cvmfs_disabled():
        pytest.skip("CVMFS is disabled")

    result = subprocess.run(
        [WRAPPER, "/bin/bash", "-c", 'printf "%s" "$MODULEPATH"'],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    modulepath_entries = [e for e in result.stdout.split(":") if e]

    # Verify the glob expanded to multiple per-category entries, not the
    # bare parent directory (which would have the wrong Lmod namespace).
    cvmfs_entries = [e for e in modulepath_entries if e.startswith(CVMFS_MODULES_PARENT)]
    assert cvmfs_entries, (
        f"MODULEPATH lacks any CVMFS entries: {modulepath_entries!r}"
    )
    bare_parent = {CVMFS_MODULES_PARENT, CVMFS_MODULES_PARENT + "/"}
    assert not (set(cvmfs_entries) <= bare_parent), (
        "MODULEPATH contains only the bare CVMFS parent, not per-category "
        f"subdirectories. Entries: {cvmfs_entries!r}"
    )
    # A real deployment has dozens of categories; require at least a few
    # to guard against the glob silently failing.
    assert len(cvmfs_entries) >= 3, (
        f"Expected multiple CVMFS per-category MODULEPATH entries, got: "
        f"{cvmfs_entries!r}"
    )
