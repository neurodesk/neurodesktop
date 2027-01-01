"""Exercise the Bash kernel through Jupyter discovery and notebook execution."""

import json
from pathlib import Path
import subprocess


JUPYTER = "/opt/conda/bin/jupyter"


def test_jupyter_discovers_the_system_bash_kernel():
    result = subprocess.run(
        [JUPYTER, "kernelspec", "list", "--json"],
        capture_output=True, text=True, check=True, timeout=30,
    )
    bash = json.loads(result.stdout)["kernelspecs"]["bash"]
    assert bash["spec"]["language"] == "bash"
    assert Path(bash["resource_dir"]).parent in {
        Path("/opt/conda/share/jupyter/kernels"),
        Path("/usr/local/share/jupyter/kernels"),
        Path("/usr/share/jupyter/kernels"),
    }


def test_bash_notebook_keeps_state_and_reports_the_failing_command(tmp_path):
    """A successful computation must precede the deliberate shell error."""
    sources = [
        "values=(6 7)",
        "printf '%s\\n' $((values[0] * values[1]))",
        "funny-name-tool --version",
    ]
    notebook = {
        "cells": [
            {"cell_type": "code", "id": f"bash-{index}", "source": source,
             "execution_count": None, "metadata": {}, "outputs": []}
            for index, source in enumerate(sources)
        ],
        "metadata": {
            "kernelspec": {"display_name": "Bash", "language": "bash", "name": "bash"}
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    path = tmp_path / "bash.ipynb"
    path.write_text(json.dumps(notebook))
    executed = tmp_path / "executed.ipynb"
    result = subprocess.run(
        [JUPYTER, "nbconvert", "--to", "notebook", "--execute", "--allow-errors",
         "--output", executed.name, path.name],
        capture_output=True, text=True, timeout=120, cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    setup, calculation, failure = json.loads(executed.read_text())["cells"]
    for cell in (setup, calculation, failure):
        assert cell["execution_count"] is not None
    for cell in (setup, calculation):
        assert not any(o["output_type"] == "error" for o in cell["outputs"]), cell["outputs"]
    stdout = "".join(
        "".join(output["text"]) for output in calculation["outputs"]
        if output.get("name") == "stdout"
    )
    assert stdout.splitlines() == ["42"]
    errors = "\n".join(
        "".join(output.get("text", "")) + output.get("evalue", "")
        for output in failure["outputs"]
    )
    assert "funny-name-tool" in errors and "command not found" in errors, errors
