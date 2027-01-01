"""Exercise the mounted CVMFS catalogue and FSL in the notebook shell."""

from pathlib import Path

from testlib import run_workflow


def test_cvmfs_fsl_container_exists(fsl_environment):
    containers = Path("/cvmfs/neurodesk.ardc.edu.au/containers")
    assert any(containers.glob("fsl_*")), f"No FSL container under {containers}"


def test_nonexistent_module_stops_work_and_allows_recovery(fsl_environment, image_math_case, tmp_path):
    """Preserve the failed command's status while checking the same shell can recover."""
    source, _ = image_math_case
    script = f"""
module load funny-name-tool && touch entered && fslmaths "{source}" -mul 2 unexpected.nii.gz
status=$?
module load fsl && command -v fslmaths > recovered
exit "$status"
"""
    code, output = run_workflow(["bash", "-c", fsl_environment + script], cwd=tmp_path, timeout=300)
    assert code != 0 and "funny-name-tool" in output, output
    assert not (tmp_path / "entered").exists()
    assert not (tmp_path / "unexpected.nii.gz").exists()
    assert (tmp_path / "recovered").read_text().strip(), output


def test_fslmaths_arithmetic(fsl_environment, image_math_case, tmp_path):
    source, check_output = image_math_case
    code, output = run_workflow(
        ["bash", "-c", fsl_environment + f'module load fsl && fslmaths "{source}" -mul 2 output.nii.gz'],
        cwd=tmp_path, timeout=600,
    )
    assert code == 0, output
    check_output(tmp_path / "output.nii.gz")
