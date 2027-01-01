"""Make :mod:`testlib` importable from both test tiers.

``tests/unit/`` and ``tests/container/`` are plain directories, and the image
installs the container tier next to this file at ``/opt/tests/``. Putting this
directory on ``sys.path`` explicitly means ``from testlib import ...`` resolves
the same way in every layout.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# ``docker exec ... pytest`` skips environment_variables.sh. Without this export,
# the first-run tour can cover JupyterLab and take the clicks of a browser test.
os.environ["NBI_TOUR_CONFIG_PATH"] = (
    os.environ.get("NBI_TOUR_CONFIG_PATH")
    or "/opt/jovyan_defaults/.jupyter/nbi/tour_config.json"
)


import pytest


@pytest.fixture(scope="session")
def fsl_environment():
    """Check the installed module catalogue before any positive or negative workflow."""
    from testlib import run_workflow

    if os.environ.get("CVMFS_DISABLE", "").lower() in {"true", "1"}:
        pytest.skip("CVMFS is disabled")
    assert Path("/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules").is_dir()
    setup = (
        "source /opt/neurodesktop/environment_variables.sh && "
        "source /usr/share/lmod/lmod/init/bash && "
    )
    # A cold CVMFS catalogue can take several minutes to traverse.
    code, output = run_workflow(
        ["bash", "-c", setup + "type module && module load fsl && command -v fslmaths"],
        timeout=300,
    )
    assert code == 0, f"Working Lmod and FSL required for pipeline tests.\n{output}"
    return setup


@pytest.fixture
def image_math_case(tmp_path):
    """A valid, nonzero image and an independent voxel/affine assertion."""
    import nibabel as nib
    import numpy as np

    data = np.arange(1, 28, dtype=np.float32).reshape(3, 3, 3)
    affine = np.diag([2.0, 2.0, 2.0, 1.0])
    source = tmp_path / "input.nii.gz"
    nib.save(nib.Nifti1Image(data, affine), source)

    def check_output(path):
        assert path.is_file(), f"Missing image output: {path}"
        result = nib.load(path)
        np.testing.assert_allclose(result.get_fdata(), data * 2, rtol=1e-6)
        np.testing.assert_allclose(result.affine, affine)

    return source, check_output
