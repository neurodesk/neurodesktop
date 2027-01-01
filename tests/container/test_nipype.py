"""Exercise Nipype in the installed notebook environment."""

from pathlib import Path
import sys

import pytest

from testlib import run_workflow


def test_nipype_node_preserves_image_when_renaming(tmp_path, image_math_case):
    """Exercise the installed engine even when CVMFS is explicitly disabled."""
    from nipype import Node
    from nipype.interfaces.utility import Rename

    source, _ = image_math_case
    node = Node(
        Rename(in_file=str(source), format_string="subject_01", keep_ext=True),
        name="rename", base_dir=str(tmp_path),
    )
    result = Path(node.run().outputs.out_file)
    assert result.name == "subject_01.nii.gz"
    assert result.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("tool", ["fsl", "funny-name-tool"])
def test_nipype_fslmaths(fsl_environment, tmp_path, image_math_case, tool):
    source, check_output = image_math_case
    output_image = tmp_path / "output.nii.gz"
    script = tmp_path / "run_maths.py"
    script.write_text(
        "from pathlib import Path\n"
        "from nipype.interfaces.fsl import ImageMaths\n"
        "Path('interface-entered').touch()\n"
        f"ImageMaths(in_file={str(source)!r}, op_string='-mul 2', "
        f"out_file={str(output_image)!r}).run()\n"
    )
    if tool != "fsl":
        code, output = run_workflow([sys.executable, "-c", "import nipype.interfaces.fsl"])
        assert code == 0, output
    code, output = run_workflow(
        ["bash", "-c", fsl_environment + f'module load {tool} && "{sys.executable}" "{script}"'],
        cwd=tmp_path, timeout=600 if tool == "fsl" else 300,
    )
    if tool == "fsl":
        assert code == 0, output
        check_output(output_image)
    else:
        assert code != 0 and tool in output, output
        assert not (tmp_path / "interface-entered").exists()
        assert not output_image.exists()
