"""Regression coverage for Apptainer home initialization."""

import importlib.util
import os
from pathlib import Path
import shlex
import subprocess

import pytest

from testlib import repo_path, resolve_source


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


def test_glass_runtime_clean_apptainer_env_sets_apptainer_home(tmp_path, monkeypatch):
    path = repo_path("tests/container/test_glass_runtime.py")
    spec = importlib.util.spec_from_file_location("glass_runtime_container", path)
    assert spec is not None and spec.loader is not None
    glass_runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(glass_runtime)
    monkeypatch.setenv("APPTAINER_HOME", "/stale/inherited-home")
    monkeypatch.setenv("SINGULARITY_HOME", "/stale/singularity-home")
    monkeypatch.setenv("GALLIUM_DRIVER", "llvmpipe")
    monkeypatch.setenv("NEURODESKTOP_DISABLE_VIRGL", "1")

    env = glass_runtime._clean_apptainer_env(tmp_path, runtime="glass")

    expected_home = str(tmp_path / "home")
    assert env["HOME"] == expected_home
    assert env["APPTAINER_HOME"] == expected_home
    assert Path(env["APPTAINER_HOME"]).is_dir()
    assert env["NEURODESKTOP_RUNTIME"] == "glass"
    assert "SINGULARITY_HOME" not in env
    assert "GALLIUM_DRIVER" not in env
    assert "NEURODESKTOP_DISABLE_VIRGL" not in env

    monkeypatch.delenv("APPTAINER_HOME", raising=False)
    custom_home = tmp_path / "custom-home"
    custom_home.mkdir()
    overridden = glass_runtime._clean_apptainer_env(
        tmp_path,
        runtime="glass",
        extra={"APPTAINER_HOME": str(custom_home)},
    )
    assert overridden["APPTAINER_HOME"] == str(custom_home)
