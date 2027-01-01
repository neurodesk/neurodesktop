"""Execute the interactive shell banner that advertises the module commands.

The banner is the only place a terminal user is told how to reach the
Neurodesk catalogue without the Applications menu, so it is driven here as a
shell rather than asserted as source text: a quoting mistake in the message
would leave a source assertion green while every new terminal printed a
mangled line or failed outright.
"""

import os
import subprocess

import pytest

from testlib import repo_path


ENV_SCRIPT = "config/jupyter/environment_variables.sh"
MODULE_INIT = "/usr/share/module.sh"


@pytest.fixture
def banner(tmp_path):
    """Run the script with the image's Lmod initializer replaced by a stub."""
    stub = tmp_path / "module.sh"
    stub.write_text("")
    script = tmp_path / "environment_variables.sh"
    script.write_text(
        repo_path(ENV_SCRIPT).read_text().replace(MODULE_INIT, str(stub))
    )

    def run(interactive=True):
        arguments = ["bash", "--noprofile", "--norc"]
        arguments.append("-ic" if interactive else "-c")
        # Both the system and user shell profiles source the same script.
        arguments.append('source "$1" && source "$1"')
        arguments.extend(["bash", str(script)])
        result = subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "USER": "test-user",
                "NEURODESKTOP_LOCAL_CONTAINERS": str(tmp_path / "containers"),
            },
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    return run


def test_interactive_shell_explains_module_discovery_and_citations_once(banner):
    output = banner()
    for command in (
        '"ml av"',
        '"ml <tool>/<version>"',
        '"ml help <tool>"',
        '"ml keyword <binary>"',
        'run "neurodesk cite" to write CITATIONS.md',
    ):
        assert output.count(command) == 1, output
    assert "If you don't know where a certain binary is available" in output


def test_non_interactive_shells_stay_silent(banner):
    assert banner(interactive=False) == ""
