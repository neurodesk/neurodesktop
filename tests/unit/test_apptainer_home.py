"""Regression coverage for Apptainer home initialization."""

import os
import shlex
import subprocess

import pytest

from testlib import resolve_source


ENV_SCRIPT = resolve_source(
    "/opt/neurodesktop/environment_variables.sh",
    "config/jupyter/environment_variables.sh",
)
UNSET = "__UNSET__"


def _source_environment(home=None, apptainer_home=None):
    env = {
        "NEURODESKTOP_ENV_SOURCED": "1",
        "PATH": os.environ["PATH"],
        "USER": "test-user",
    }
    if home is not None:
        env["HOME"] = str(home)
    if apptainer_home is not None:
        env["APPTAINER_HOME"] = str(apptainer_home)

    command = (
        f"source {shlex.quote(str(ENV_SCRIPT))} >/dev/null 2>&1; "
        f"""bash -c 'printf "%s" "${{APPTAINER_HOME-{UNSET}}}"'"""
    )
    result = subprocess.run(
        ["bash", "-c", command],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("initial", [None, "", "/custom/apptainer home"])
def test_child_receives_explicit_or_default_home(tmp_path, initial):
    home = tmp_path / "notebook home"
    home.mkdir()
    assert _source_environment(home=home, apptainer_home=initial) == (initial or str(home))


def test_child_does_not_inherit_an_unusable_home(tmp_path):
    invalid = tmp_path / "ordinary file"
    invalid.touch()
    for home in (None, "", tmp_path / "missing", invalid):
        assert _source_environment(home=home) == UNSET, home
