import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest
import yaml

LC = "/opt/uv/tools/lightcone-cli/bin/lc"
CATALOG = "/opt/neurodesktop/lightcone-compute.yaml"


def command(root, *args, env=None, timeout=360):
    result = subprocess.run(
        args,
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, (args, result.stdout, result.stderr)
    return result.stdout


def commit(root):
    command(root, "git", "add", "-A")
    command(root, "git", "commit", "-qm", "Define execution case")


def wait_ended(root, cluster, env):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        snapshot = json.loads(
            command(root, LC, "compute", "status", cluster, "--json", env=env)
        )
        if snapshot["phase"] == "ended":
            return
        time.sleep(1)
    pytest.fail(f"owned allocation did not reach ended state: {snapshot}")


RECIPE_MEMORY_MB = 1024  # the project() recipe requests 1Gi


def node_fitting_catalog(tmp_path):
    """Copy the installed offer, shrunk to what its Slurm partition can allocate.

    The installed catalog requests a fixed two-CPU, 8-GiB shape. Hosts with
    less (Docker Desktop's default VM, a memory-limited container) reject that
    job, so exercise the same partition and interpreter at the node's size.
    """
    catalog = yaml.safe_load(Path(CATALOG).read_text())
    (offer,) = catalog["offers"]
    resources = offer["resources"]
    node = command(
        Path.cwd(), "sinfo", "-h", "-p", offer["config"]["partition"], "-o", "%c %m"
    ).split()
    cpus = min(int(resources["cpus"]), int(node[0]))
    memory_mb = min(int(resources["memory"] * 1024), int(node[1]))
    if memory_mb < RECIPE_MEMORY_MB:
        pytest.skip(
            f"Slurm node offers {memory_mb} MiB; the test recipe needs "
            f"{RECIPE_MEMORY_MB} MiB"
        )
    resources.update(cpus=cpus, memory=f"{memory_mb}MB")
    path = tmp_path / "compute.yaml"
    path.write_text(yaml.safe_dump(catalog))
    return path, str(cpus), f"{memory_mb}MB"


def project(tmp_path, recipe, *, modules=False, fmt="txt"):
    root = tmp_path / "analysis"
    root.mkdir()
    command(root, "git", "init", "-q")
    command(root, "git", "config", "user.name", "Neurodesk image acceptance")
    command(root, "git", "config", "user.email", "image-test@example.invalid")
    command(root, LC, "init", ".", "--json")
    if modules:
        path = root / "pyproject.toml"
        path.write_text(
            path.read_text()
            + '\n[tool.neurodesk.lightcone]\nexecution = "modules"\nmodules = ["fsl/6.0.7.22"]\n'
        )
    (root / "astra.yaml").write_text(
        'spec_version: "0.1.0"\nlabel: "Image execution"\noutputs:\n'
        f"  answer:\n    type: data\n    format: {fmt}\n    recipe:\n"
        f'      command: {json.dumps(recipe)}\n      resources: {{cpus: 1, memory: "1Gi"}}\n'
    )
    commit(root)
    return root


def test_lc06_installed_native_contract():
    assert command(Path.cwd(), LC, "--version").strip() == "lc, version 0.6.0"
    assert shutil.which("git-annex") == "/usr/bin/git-annex"
    assert Path("/usr/local/bin/neurodesk-lc-materialize").is_file()
    assert not Path("/opt/neurodesktop/astra_lc_run.sbatch").exists()
    command(
        Path.cwd(),
        LC,
        "compute",
        "launch",
        "--cpus",
        "2",
        "--memory",
        "8",
        "--dry-run",
        "--json",
        env={**os.environ, "LC_COMPUTE_CONFIG": CATALOG},
    )


def test_lc06_connections_are_private_without_changing_home():
    before = Path.home().stat().st_mode
    command(
        Path.cwd(),
        "/opt/uv/tools/lightcone-cli/bin/python",
        "-c",
        """import os, stat, tempfile
from pathlib import Path
from lightcone.engine.compute.runtime import DEFAULT_CONNECTION_ROOT, private_directory
from lightcone.engine.compute.model import ComputeError
root = Path(DEFAULT_CONNECTION_ROOT)
assert root == Path('/tmp') / f'neurodesk-lightcone-{os.getuid()}'
private_directory(root, create=True)
assert root.stat().st_uid == os.getuid()
assert stat.S_IMODE(root.stat().st_mode) == 0o700
with tempfile.TemporaryDirectory() as scratch:
    unsafe = Path(scratch) / 'shared'
    unsafe.mkdir()
    unsafe.chmod(0o777)
    try:
        private_directory(unsafe / 'connections', create=True)
    except ComputeError:
        pass
    else:
        raise AssertionError('writable ancestors must still be rejected')
""",
    )
    assert Path.home().stat().st_mode == before


def test_native_slurm_materializes_and_rebuilds(tmp_path):
    from neurodesk_astra_view.graph import build_graph

    if os.environ.get("NEURODESKTOP_SLURM_ENABLE", "1") in {"0", "false", "no"}:
        pytest.skip("Slurm is explicitly disabled")
    if os.environ.get("NEURODESKTOP_SLURM_MODE", "local") != "local":
        pytest.skip("the installed catalog targets the integrated local queue")
    command(Path.cwd(), "scontrol", "ping")
    catalog, cpus, memory = node_fitting_catalog(tmp_path)
    root = project(
        tmp_path,
        "python -c \"from pathlib import Path; Path('{output}').write_text('42')\"",
    )
    env = {**os.environ, "LC_COMPUTE_CONFIG": str(catalog)}
    launched = json.loads(
        command(
            root,
            LC,
            "compute",
            "launch",
            "--cpus",
            cpus,
            "--memory",
            memory,
            "--json",
            env=env,
        )
    )
    cluster = launched["id"]
    try:
        command(root, LC, "compute", "status", cluster, "--wait", "--json", env=env)
        command(
            root, LC, "run", cluster, "--", "python", "-c", "print('ready')", env=env
        )
        command(root, LC, "materialize", cluster, "answer", env=env)
        assert (root / "results/answer.txt").read_text() == "42"
        record = root / ".astra/records/answer.txt.json"
        before = record.read_bytes()
        assert json.loads(before)["generated_by"]["runner"]["version"] == "0.6.0"
        command(root, LC, "materialize", cluster, "answer", env=env)
        assert record.read_bytes() == before
        command(root, LC, "materialize", "--check", "answer", env=env)
        graph = build_graph(root / "astra.yaml")
        assert not graph["errors"]
        assert graph["meta"]["run_source"] == "astra-0.1"
        assert graph["trust"]["level"] == "executed-unverified"
        spec = root / "astra.yaml"
        spec.write_text(spec.read_text().replace("42", "43"))
        commit(root)
        status = json.loads(command(root, LC, "status", "--json", env=env))
        assert status["results"][0]["state"] == "stale"
        command(root, LC, "materialize", cluster, "answer", env=env)
        assert (root / "results/answer.txt").read_text() == "43"
    finally:
        command(root, LC, "compute", "down", cluster, "--json", env=env)
        wait_ended(root, cluster, env)


@pytest.mark.skipif(
    os.environ.get("NEURODESKTOP_TEST_LIGHTCONE_SCIENCE") != "1",
    reason="Enable the native Slurm/CVMFS/Apptainer science gate explicitly",
)
@pytest.mark.parametrize("location", ["tmp", "home"])
def test_fsl_module_materializes_through_real_worker(tmp_path, location):
    from contextlib import nullcontext
    import tempfile

    import nibabel as nib
    import numpy as np
    from neurodesk_astra_view.graph import build_graph

    command(Path.cwd(), "scontrol", "ping")
    assert Path("/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules").is_dir()
    base_ctx = (
        tempfile.TemporaryDirectory(dir=Path.home(), prefix=".lc-science-test-")
        if location == "home"
        else nullcontext(tmp_path)
    )
    with base_ctx as base_dir:
        base_path = Path(base_dir)
        root = project(
            base_path,
            "bash src/double.sh {inputs.image} {output}",
            modules=True,
            fmt="nii.gz",
        )
        (root / "src").mkdir()
        (root / "src/double.sh").write_text(
            "#!/bin/bash\nset -euo pipefail\n"
            'test -d "$TMPDIR" && mktemp >/dev/null && test -d "$XDG_CACHE_HOME"\n'
            'case "$(command -v fslmaths)" in /cvmfs/*) ;; *) exit 1 ;; esac\n'
            'fslmaths "$1" -mul 2 "$2"\n'
        )
        data = np.arange(1, 61, dtype=np.float32).reshape(3, 4, 5)
        nib.save(nib.Nifti1Image(data, np.eye(4)), root / "data/input.nii.gz")
        spec = root / "astra.yaml"
        spec.write_text(
            spec.read_text()
            .replace(
                'label: "Image execution"\n',
                'label: "Image execution"\ninputs:\n  image:\n    path: data/input.nii.gz\n',
            )
            .replace(
                "    type: data\n    format:",
                "    type: data\n    inputs: [image]\n    format:",
            )
        )
        commit(root)
        env = {**os.environ, "LC_COMPUTE_CONFIG": CATALOG}
        transcript = command(
            root, "neurodesk-lc-materialize", "answer", env=env, timeout=900
        )
        events = [
            json.loads(line) for line in transcript.splitlines() if line.startswith("{")
        ]
        assert events[-1]["termination_requested"] is True
        assert events[0]["id"] == events[-1]["id"]
        wait_ended(root, events[-1]["id"], env)
        output = root / "results/answer.nii.gz"
        np.testing.assert_array_equal(nib.load(output).get_fdata(), data * 2)
        record_path = root / ".astra/records/answer.nii.gz.json"
        record = json.loads(record_path.read_text())
        assert record["generated_by"]["runner"]["version"] == "0.6.0"
        graph = build_graph(root / "astra.yaml")
        assert not graph["errors"]
        assert graph["meta"]["run_source"] == "astra-0.1"
        assert graph["trust"]["level"] == "executed-unverified"
        assert not (root / "status.json").exists()
        run_commit = command(
            root, "git", "log", "-1", "--format=%H", "--grep=^\\[DATALAD RUNCMD\\]"
        ).strip()
        assert run_commit
        command(root, "datalad", "rerun", run_commit, env=env, timeout=900)
        rerun = json.loads(record_path.read_text())
        np.testing.assert_array_equal(nib.load(output).get_fdata(), data * 2)
        assert rerun["generated_by"]["started"] != record["generated_by"]["started"]
        assert rerun["generated_by"]["environment"] == record["generated_by"]["environment"]
