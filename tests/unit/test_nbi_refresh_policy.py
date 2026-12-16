"""Contract tests for Notebook Intelligence's disk-change refresh policy default."""

import os
import subprocess

import pytest

from testlib import repo_path, resolve_source


POLICY_ENV_VAR = "NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY"
DEFAULT_POLICY = "force-off"


@pytest.mark.parametrize(
    "override, expected",
    [
        (None, DEFAULT_POLICY),
        ("", DEFAULT_POLICY),
        ("user-choice", "user-choice"),
        ("force-on", "force-on"),
        ("force-off", "force-off"),
    ],
)
def test_nbi_refresh_policy_default_and_override_are_exported(
    tmp_path, override, expected
):
    env_script = resolve_source(
        "/opt/neurodesktop/environment_variables.sh",
        "config/jupyter/environment_variables.sh",
    )
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "USER": "test-user",
        "NEURODESKTOP_ENV_SOURCED": "1",
    }
    if override is not None:
        environment[POLICY_ENV_VAR] = override
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" >/dev/null 2>&1 && '
            f'bash -c \'printf "%s" "${POLICY_ENV_VAR}"\'',
            "test",
            str(env_script),
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


def test_dockerfile_sets_nbi_refresh_policy_default():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")

    assert f"\nENV {POLICY_ENV_VAR}={DEFAULT_POLICY}\n" in dockerfile
