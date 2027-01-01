"""Regression coverage for automatic Apptainer NVIDIA library binding."""

import os
import subprocess

import pytest

from testlib import resolve_source


ENV_SCRIPT = resolve_source(
    "/opt/neurodesktop/environment_variables.sh",
    "config/jupyter/environment_variables.sh",
)


@pytest.mark.parametrize("driver,explicit,expected", [
    (True, None, "1"),
    (False, None, None),
    (True, "0", "0"),
    (True, "", ""),
    (False, "1", "1"),
])
def test_apptainer_child_inherits_gpu_policy(tmp_path, driver, explicit, expected):
    driver_file = tmp_path / "version"
    if driver:
        driver_file.touch()
    # Redirect only the hardware probe, so the real source-time invocation
    # must export the setting, including on hosts with their own NVIDIA driver.
    script = tmp_path / "environment.sh"
    script.write_text(ENV_SCRIPT.read_text().replace("/proc/driver/nvidia/version", str(driver_file)))
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "USER": "test-user"}
    if explicit is not None:
        env["APPTAINER_NV"] = explicit
    result = subprocess.run(
        ["bash", "-c", 'source "$1" >/dev/null && env -0', "bash", str(script)],
        capture_output=True, text=True, env=env, timeout=30, check=True,
    )
    child = dict(entry.split("=", 1) for entry in result.stdout.split("\0") if entry)
    assert child.get("APPTAINER_NV") == expected
