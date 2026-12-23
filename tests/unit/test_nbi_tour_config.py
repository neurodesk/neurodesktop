import json
import os
import shutil
import subprocess
import sys

import pytest

from testlib import repo_path, resolve_source


NBI_TOUR_CONFIG_PATH = "/opt/jovyan_defaults/.jupyter/nbi/tour_config.json"
KNOWN_TOUR_STEPS = {
    "welcome",
    "new-chat",
    "claude-history",
    "settings-gear",
    "slash-commands",
    "add-context",
    "upload-file",
    "drag-and-drop",
    "chat-mode",
    "launcher-tiles",
    "done",
}


def test_nbi_tour_config_disables_all_known_steps():
    tour_config = resolve_source(
        NBI_TOUR_CONFIG_PATH, "config/agents/nbi_tour_config.json"
    )

    payload = json.loads(tour_config.read_text(encoding="utf-8"))
    steps = payload.get("steps")

    assert set(steps) == KNOWN_TOUR_STEPS
    for step_id, step_config in steps.items():
        assert step_config == {"enabled": False}, step_id


OVERRIDES = pytest.mark.parametrize("override, expected", [
    (None, NBI_TOUR_CONFIG_PATH),
    ("", NBI_TOUR_CONFIG_PATH),
    ("/tmp/custom-tour.json", "/tmp/custom-tour.json"),
])


@OVERRIDES
def test_nbi_tour_config_default_and_override_are_exported(tmp_path, override, expected):
    env_script = resolve_source(
        "/opt/neurodesktop/environment_variables.sh",
        "config/jupyter/environment_variables.sh",
    )
    environment = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path),
        "USER": "test-user", "NEURODESKTOP_ENV_SOURCED": "1",
    }
    if override is not None:
        environment["NBI_TOUR_CONFIG_PATH"] = override
    result = subprocess.run(
        ["bash", "-c", 'source "$1" >/dev/null 2>&1 && '
         'bash -c \'printf "%s" "$NBI_TOUR_CONFIG_PATH"\'', "test", str(env_script)],
        env=environment, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@OVERRIDES
def test_servers_started_by_tests_inherit_the_startup_tour_config(tmp_path, override, expected):
    """CI runs pytest through ``docker exec``, which skips the startup exports."""
    shutil.copy(repo_path("tests/conftest.py"), tmp_path)
    (tmp_path / "test_server.py").write_text(
        "import os, subprocess\n"
        "def test_server():\n"
        "    command = ['bash', '-c', 'printf \"%s\" \"$NBI_TOUR_CONFIG_PATH\"']\n"
        "    assert subprocess.check_output(command, text=True) == "
        f"{expected!r}\n"
    )
    environment = {**os.environ}
    environment.pop("NBI_TOUR_CONFIG_PATH", None)
    if override is not None:
        environment["NBI_TOUR_CONFIG_PATH"] = override
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(tmp_path)], cwd=tmp_path,
        env=environment, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_dockerfile_installs_nbi_tour_config():
    dockerfile = repo_path("Dockerfile")

    assert (
        "install -m 0644 /tmp/agents/nbi_tour_config.json "
        f"{NBI_TOUR_CONFIG_PATH}"
    ) in dockerfile.read_text(encoding="utf-8")
