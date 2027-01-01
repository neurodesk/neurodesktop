"""Verify the installed Nextflow toolchain and run the FSL workflow."""

import os
from pathlib import Path
import re

import pytest

from testlib import run_workflow


@pytest.mark.parametrize("command", [
    ["nextflow", "-version"],
    ["nf-core", "--version"],
    ["nf-test", "version"],
])
def test_nextflow_tool_versions(command, tmp_path):
    # These entry points must work even on deployments without a CVMFS mount.
    code, output = run_workflow(command, cwd=tmp_path)
    assert code == 0, output
    assert re.search(r"\b\d+\.\d+\.\d+\b", output), output


def test_nf_neuro_modules():
    root = Path(os.environ.get("NF_NEURO_MODULES_DIR", "/opt/nf-neuro/modules"))
    # An empty Git checkout with a README cannot supply any workflow modules.
    modules = list((root / "modules/nf-neuro").glob("**/main.nf"))
    assert modules and all(path.stat().st_size for path in modules), root


@pytest.mark.parametrize("tool", ["fsl", "funny-name-tool"])
def test_nextflow_fslmaths(fsl_environment, tmp_path, image_math_case, tool):
    source, check_output = image_math_case
    (tmp_path / "main.nf").write_text('''
process RUN_FSLMATHS {
    publishDir 'results', mode: 'copy'
    input:
    path 'input.nii.gz'
    output:
    path 'output.nii.gz'
    script:
    """
    set +u
    set -eo pipefail
    source /opt/neurodesktop/environment_variables.sh
    source /usr/share/lmod/lmod/init/bash
    module load ${params.tool}
    touch entered
    fslmaths input.nii.gz -mul 2 output.nii.gz
    """
}

workflow {
    RUN_FSLMATHS(file(params.input))
}
''')
    code, output = run_workflow(
        ["nextflow", "run", "main.nf", "-ansi-log", "false", "--input", str(source),
         "--tool", tool],
        cwd=tmp_path, timeout=600 if tool == "fsl" else 180,
    )
    result = tmp_path / "results/output.nii.gz"
    if tool == "fsl":
        assert code == 0, output
        check_output(result)
    else:
        assert code != 0, output
        # Nextflow quotes the script on any failure. Check the actual task's
        # input and stderr, and make sure it never reached fslmaths.
        errors = list(tmp_path.glob("work/*/*/.command.err"))
        assert len(errors) == 1, output
        task = errors[0].parent
        assert (task / "input.nii.gz").read_bytes() == source.read_bytes()
        assert tool in errors[0].read_text(), output
        assert not (task / "entered").exists()
        assert not (task / "output.nii.gz").exists()
        assert not result.exists()
