"""Run Snakemake's dependency planner and the same workflow with real modules."""

import pytest

from testlib import run_workflow


SNAKEFILE = """
rule run_fslmaths:
    input: "input.nii.gz"
    output: "output.nii.gz"
    params: tool=config["tool"]
    shell:
        '''
        set +u
        set -eo pipefail
        source /opt/neurodesktop/environment_variables.sh
        source /usr/share/lmod/lmod/init/bash
        module load {params.tool:q} 2> module.log
        touch entered
        fslmaths {input:q} -mul 2 {output:q}
        '''
"""


def _run_snakemake(directory, tool, *options):
    (directory / "Snakefile").write_text(SNAKEFILE)
    return run_workflow(
        ["snakemake", "--cores", "1", *options, "--config", f"tool={tool}"],
        cwd=directory, timeout=600,
    )


def test_snakemake_plans_workflow_without_running_fsl(tmp_path, image_math_case):
    code, output = _run_snakemake(tmp_path, "fsl", "--dry-run")
    assert code == 0, output
    assert "run_fslmaths" in output and "output.nii.gz" in output, output
    assert not (tmp_path / "output.nii.gz").exists()


@pytest.mark.parametrize("tool", ["fsl", "funny-name-tool"])
def test_snakemake_fslmaths(fsl_environment, tmp_path, image_math_case, tool):
    _, check_output = image_math_case
    code, output = _run_snakemake(tmp_path, tool)
    result = tmp_path / "output.nii.gz"
    if tool == "fsl":
        assert code == 0, output
        check_output(result)
    else:
        assert code != 0, output
        # A Snakemake exception echoes the command even on unrelated errors.
        # Only Lmod's own diagnostic establishes which module failed.
        assert tool in (tmp_path / "module.log").read_text(), output
        assert not (tmp_path / "entered").exists()
        assert not result.exists()
