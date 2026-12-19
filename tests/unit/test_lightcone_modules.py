import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import venv

import pytest

from testlib import repo_path


class ProjectError(Exception):
    pass


def module_at(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "lightcone.engine.project",
        SimpleNamespace(ProjectError=ProjectError),
    )
    return module_at(
        "neurodesk_modules_test", repo_path("config/lightcone/neurodesk_modules.py")
    )


def declaration(root, value='modules = ["fsl/6.0.7.22"]', extra=""):
    (root / "pyproject.toml").write_text(
        '[project]\nname="test"\nlicense="MIT"\n[tool.neurodesk.lightcone]\n'
        'execution="modules"\n' + value + "\n" + extra
    )


@pytest.mark.parametrize(
    "value",
    [
        "modules=[]",
        'modules=["fsl"]',
        'modules=["fsl/latest"]',
        'modules=["fsl/1", "fsl/1"]',
        'modules="fsl/1"',
    ],
)
def test_profile_requires_exact_pins(modules, tmp_path, value):
    declaration(tmp_path, value)
    with pytest.raises(ProjectError, match="exact"):
        modules.profile(tmp_path)


def test_profile_is_explicit_committed_and_part_of_identity(modules, tmp_path):
    assert modules.profile(tmp_path) is None
    (tmp_path / "pyproject.toml").write_text('[project]\nname="test"')
    assert modules.profile(tmp_path) is None
    declaration(tmp_path)
    first = modules.profile(tmp_path).identity()
    with pytest.raises(ProjectError, match="commit"):
        modules.profile(tmp_path, committed=True)
    declaration(tmp_path, 'modules=["fsl/6.0.7.23"]')
    assert modules.profile(tmp_path).identity() != first
    declaration(tmp_path, extra='[tool.lightcone.image]\nbase="python"')
    with pytest.raises(ProjectError, match="also declare"):
        modules.profile(tmp_path)


@pytest.mark.parametrize("project_path", [".", "analyses/project"])
def test_committed_profile_follows_project_directory(modules, tmp_path, project_path):
    root = tmp_path / project_path
    root.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nname="enclosing-repo"\n')
    declaration(root)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-qm", "committed profile"],
        cwd=tmp_path,
        check=True,
    )
    assert modules.profile(root, committed=True).modules == ("fsl/6.0.7.22",)
    declaration(root, 'modules=["fsl/6.0.7.23"]')
    with pytest.raises(ProjectError, match="commit"):
        modules.profile(root, committed=True)


@pytest.fixture
def helper(tmp_path, monkeypatch, modules):
    root = tmp_path / "project"
    root.mkdir()
    declaration(root)
    for name in ("astra.yaml", "uv.lock", ".python-version"):
        (root / name).touch()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=root,
        check=True,
    )
    dataset = SimpleNamespace(
        require_committer=lambda root: None, status=lambda root: []
    )
    project = SimpleNamespace(ProjectError=ProjectError)
    full_id = "clu_owned-full-identity"

    def decode(value):
        if value != full_id:
            raise ValueError("expected full identity")

    monkeypatch.setitem(
        sys.modules, "lightcone", SimpleNamespace(neurodesk_modules=modules)
    )
    monkeypatch.setitem(
        sys.modules,
        "lightcone.engine",
        SimpleNamespace(dataset=dataset, project=project),
    )
    monkeypatch.setitem(
        sys.modules,
        "lightcone.engine.compute.model",
        SimpleNamespace(Identity=SimpleNamespace(decode=decode)),
    )
    monkeypatch.setattr(
        modules,
        "module_environment",
        lambda declared, root: {"LOADEDMODULES": ":".join(declared.modules)},
    )
    binary = tmp_path / "bin"
    binary.mkdir()
    log = tmp_path / "calls.jsonl"
    (binary / "lc").write_text(f"""#!{sys.executable}
import json, os, sys
args=sys.argv[1:]
with open({str(log)!r}, "a") as stream: stream.write(json.dumps(args)+"\\n")
operation=args[1] if args[0]=="compute" else args[0]
if operation=="launch": print(json.dumps({{"id": os.environ.get("RETURN_ID", {full_id!r})}}))
sys.exit(7 if operation==os.environ.get("FAIL_OPERATION") else 0)
""")
    (binary / "lc").chmod(0o755)
    helper = module_at(
        "lightcone_materialize_test", repo_path("config/slurm/lightcone_materialize.py")
    )
    monkeypatch.setattr(
        helper,
        "sys",
        SimpleNamespace(executable=str(binary / "python"), stderr=sys.stderr),
    )
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    args = SimpleNamespace(
        project=str(root),
        cpus=2,
        memory=8,
        time="2h",
        timeout=10,
        refresh=False,
        targets=["brain#baseline"],
    )
    return helper, args, root, log, full_id, dataset


@pytest.mark.parametrize(
    "fail,operations",
    [
        (None, ["launch", "status", "materialize", "down"]),
        ("launch", ["launch", "down"]),
        ("status", ["launch", "status", "down"]),
        ("materialize", ["launch", "status", "materialize", "down"]),
        ("down", ["launch", "status", "materialize", "down"]),
    ],
)
def test_owned_allocation_cleanup_and_failure_propagation(
    helper, monkeypatch, fail, operations
):
    module, args, root, log, identity, _ = helper
    if fail:
        monkeypatch.setenv("FAIL_OPERATION", fail)
    assert module.materialize(args) == (7 if fail else 0)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [
        argv[1] if argv[0] == "compute" else argv[0] for argv in calls
    ] == operations
    assert calls[-1] == ["compute", "down", identity, "--json"]
    if not fail:
        assert ["materialize", identity, "brain#baseline"] in calls
    assert not (root / "status.json").exists()


@pytest.mark.parametrize(
    "refusal", ["dirty", "competing", "nested", "uncommitted", "image"]
)
def test_refuses_before_allocating(helper, monkeypatch, refusal):
    module, args, root, log, _, dataset = helper
    if refusal == "dirty":
        dataset.status = lambda root: ["dirty"]
    elif refusal == "competing":
        (root / "status.json").write_text("{}")
    elif refusal == "nested":
        monkeypatch.setenv("SLURM_JOB_ID", "123")
    elif refusal == "uncommitted":
        declaration(root, 'modules=["fsl/6.0.7.23"]')
    else:
        declaration(root, extra='[tool.lightcone.image]\nbase="python"')
    with pytest.raises(ProjectError):
        module.materialize(args)
    assert not log.exists()


def test_unknown_launch_identity_never_releases_someone_elses_cluster(
    helper, monkeypatch
):
    module, args, _, log, _, _ = helper
    monkeypatch.setenv("RETURN_ID", "friendly-name")
    with pytest.raises(ValueError, match="full identity"):
        module.materialize(args)
    assert len(log.read_text().splitlines()) == 1


def test_install_keeps_module_patch_separate_from_removed_callback():
    dockerfile = repo_path("Dockerfile").read_text()
    install = dockerfile.split('ARG LIGHTCONE_CLI_VERSION="0.6.0"')[1].split(
        "# Neurodesk's FreeBrowse"
    )[0]
    assert "52e70c3e16c7e7cc9602e05ca185b11bbd9afd699bc058c55a538636f26dbad7" in install
    assert "UV_TOOL_BIN_DIR=/opt/uv/bin" in install
    assert "ln -sf /opt/uv/bin/lc /usr/local/bin/lc" in install
    assert 'test "$(command -v git-annex)" = "/usr/bin/git-annex"' in install
    assert "patch_modules.py" in install
    assert "snakemake" not in install
    assert "packaging==" not in install
    assert not repo_path("config/agents/patch_lightcone_cli.py").exists()


def test_interrupted_readiness_still_releases_owned_allocation(helper, monkeypatch):
    module, args, _, log, identity, _ = helper
    real_run = subprocess.run

    def interrupted(argv, **kwargs):
        if argv[1:3] == ["compute", "status"]:
            raise KeyboardInterrupt
        return real_run(argv, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        module.materialize(args)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls[-1] == ["compute", "down", identity, "--json"]


def test_module_policy_retains_private_home_and_gpu_mask(
    modules, tmp_path, monkeypatch
):
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Policy:
        env: dict
        tmp_home: object

    runtime = SimpleNamespace(root=tmp_path, env_dir=tmp_path / ".venv")
    ordinary = Policy(
        {
            "HOME": "/private/task",
            "CUDA_VISIBLE_DEVICES": "",
            "TMPDIR": "/private/task/tmp",
        },
        tmp_path / "task",
    )
    (tmp_path / "pyproject.toml").write_text('[project]\nname="test"')
    assert modules.policy_for(runtime, ordinary) is ordinary
    declared = modules.ModuleProfile(("fsl/6.0.7.22",))
    monkeypatch.setattr(modules, "profile", lambda *args, **kwargs: declared)
    monkeypatch.setattr(
        modules,
        "module_environment",
        lambda *args: {
            "PATH": "/external/bin:/usr/bin",
            "HOME": "/user/home",
            "BASH_ENV": "/untrusted",
            "CUDA_VISIBLE_DEVICES": "0,1",
        },
    )
    policy = modules.policy_for(runtime, ordinary)
    assert policy.env["PATH"] == f"{runtime.env_dir}/bin:/external/bin:/usr/bin"
    assert policy.env["HOME"] == "/private/task"
    assert policy.env["CUDA_VISIBLE_DEVICES"] == ""
    assert policy.env["BASH_ENV"] == ""
    assert policy.env["APPTAINER_HOME"] == f"{ordinary.tmp_home}:/user/home"
    assert policy.env["SINGULARITY_HOME"] == f"{ordinary.tmp_home}:/user/home"
    assert policy.env["APPTAINER_BINDPATH"] == str(tmp_path.resolve())
    assert policy.env["SINGULARITY_BINDPATH"] == str(tmp_path.resolve())
    assert policy.env["TMP"] == "/private/task/tmp"
    assert policy.env["TEMP"] == "/private/task/tmp"
    assert policy.env["TEMPDIR"] == "/private/task/tmp"


def test_module_policy_binds_staged_root_and_annex_targets_for_apptainer(
    modules, tmp_path, monkeypatch
):
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Policy:
        env: dict
        tmp_home: object

    project = tmp_path / "analysis"
    stage = project / ".lightcone/runs/run-1"
    (stage / "data").mkdir(parents=True)
    annex_root = project / ".git/annex/objects"
    annex_obj = (
        annex_root
        / "KJ/fk/SHA256E-s222--abc.nii.gz/SHA256E-s222--abc.nii.gz"
    )
    annex_obj.parent.mkdir(parents=True)
    annex_obj.write_bytes(b"nifti-bytes")
    linked_input = stage / "data/input.nii.gz"
    linked_input.symlink_to(annex_obj)

    external_dir = tmp_path / "external"
    external_dir.mkdir()
    external_real = external_dir / "real.nii.gz"
    external_real.write_bytes(b"external-bytes")
    external_hop = external_dir / "hop.nii.gz"
    external_hop.symlink_to(external_real)
    chained_input = stage / "data/chained.nii.gz"
    chained_input.symlink_to(external_hop)

    rel_target = tmp_path / "relative_outside.nii.gz"
    rel_target.write_bytes(b"rel-bytes")
    rel_input = stage / "data/relative.nii.gz"
    rel_input.symlink_to(
        os.path.relpath(rel_target, start=rel_input.parent)
    )

    dangling_input = stage / "data/dangling.nii.gz"
    dangling_input.symlink_to(tmp_path / "missing.nii.gz")

    in_tree_input = stage / "data/params.json"
    in_tree_input.write_text("{}")

    stage_alias = tmp_path / "stage_alias"
    stage_alias.symlink_to(stage)

    runtime = SimpleNamespace(root=stage_alias, env_dir=stage / ".venv")
    ordinary = Policy(
        {
            "HOME": str(tmp_path / "lc-home"),
            "TMPDIR": str(tmp_path / "lc-home/.tmp"),
            "CUDA_VISIBLE_DEVICES": "",
        },
        tmp_path / "lc-home",
    )
    declared = modules.ModuleProfile(("fsl/6.0.7.22",))
    monkeypatch.setattr(modules, "profile", lambda *args, **kwargs: declared)
    monkeypatch.setattr(
        modules,
        "module_environment",
        lambda *args: {
            "PATH": "/cvmfs/fsl/bin:/usr/bin",
            "APPTAINER_BINDPATH": "/data,/mnt,/neurodesktop-storage,/tmp,/cvmfs",
            "SINGULARITY_BINDPATH": "/stale-hpc-scratch,/tmp:/tmp:rw",
            "TEMPDIR": "/host/scratch/tmp",
        },
    )

    policy = modules.policy_for(
        runtime,
        ordinary,
        [linked_input, chained_input, rel_input, dangling_input, in_tree_input],
    )
    entries = policy.env["APPTAINER_BINDPATH"].split(",")
    assert policy.env["SINGULARITY_BINDPATH"] == policy.env["APPTAINER_BINDPATH"]
    assert "/tmp" not in entries
    assert "/stale-hpc-scratch" not in entries
    assert entries[:4] == [
        "/data",
        "/mnt",
        "/neurodesktop-storage",
        "/cvmfs",
    ]
    assert str(stage.resolve()) in entries
    resolved_annex = str(annex_root.resolve())
    assert f"{resolved_annex}:{resolved_annex}:ro" in entries
    assert f"{external_real.resolve()}:{external_hop}:ro" in entries
    assert f"{external_real.resolve()}:{external_real.resolve()}:ro" in entries
    assert f"{rel_target.resolve()}:{rel_target.resolve()}:ro" in entries
    assert not any("dangling" in entry or "missing" in entry for entry in entries)
    assert not any(
        entry.startswith(f"{in_tree_input.resolve()}:") for entry in entries
    )
    assert policy.env["TMPDIR"] == str(tmp_path / "lc-home/.tmp")
    assert policy.env["TEMPDIR"] == str(tmp_path / "lc-home/.tmp")
    assert policy.env["TMP"] == str(tmp_path / "lc-home/.tmp")
    assert policy.env["TEMP"] == str(tmp_path / "lc-home/.tmp")

    # Fallback to SINGULARITY_BINDPATH when APPTAINER_BINDPATH is unset, and
    # self-bind a per-task home outside /tmp.
    job_tmp_home = tmp_path / "scratch-lc-home"
    job_tmp_home.mkdir()
    monkeypatch.setattr(
        modules,
        "module_environment",
        lambda *args: {
            "PATH": "/cvmfs/fsl/bin:/usr/bin",
            "HOME": "/tmp/user-home",
            "SINGULARITY_BINDPATH": "/scratch,/tmp:/tmp:rw",
        },
    )
    fallback = modules.policy_for(
        runtime,
        Policy(
            {
                "HOME": str(job_tmp_home),
                "TMPDIR": str(job_tmp_home / ".tmp"),
                "CUDA_VISIBLE_DEVICES": "",
            },
            job_tmp_home,
        ),
        [linked_input],
    )
    fallback_entries = fallback.env["APPTAINER_BINDPATH"].split(",")
    assert fallback_entries[0] == "/scratch"
    assert "/tmp:/tmp:rw" not in fallback_entries
    assert fallback.env["SINGULARITY_BINDPATH"] == fallback.env["APPTAINER_BINDPATH"]
    assert fallback.env["APPTAINER_HOME"] == str(job_tmp_home)
    assert fallback.env["SINGULARITY_HOME"] == str(job_tmp_home)
    if not job_tmp_home.resolve().is_relative_to(Path("/tmp")):
        assert str(job_tmp_home.resolve()) in fallback_entries


def test_apptainer_home_edge_cases(modules):
    tmp_home = Path("/tmp/lc-home-123")
    assert modules._apptainer_home({}, tmp_home) == str(tmp_home)
    assert modules._apptainer_home({"HOME": "relative/home"}, tmp_home) == str(tmp_home)
    assert modules._apptainer_home({"HOME": "/bad:home"}, tmp_home) == str(tmp_home)
    assert modules._apptainer_home({"HOME": str(tmp_home)}, tmp_home) == str(tmp_home)
    assert modules._apptainer_home({"HOME": "/tmp"}, tmp_home) == str(tmp_home)
    assert modules._apptainer_home({"HOME": "/tmp/sub"}, tmp_home) == str(tmp_home)
    assert (
        modules._apptainer_home({"HOME": "/user/home/"}, tmp_home)
        == f"{tmp_home}:/user/home"
    )


def test_module_policy_collapses_many_annexed_inputs_and_rejects_unbindable_paths(
    modules, tmp_path, monkeypatch
):
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Policy:
        env: dict
        tmp_home: object

    project = tmp_path / "many"
    stage = project / ".lightcone/runs/run-1"
    (stage / "data").mkdir(parents=True)
    annex_root = project / ".git/annex/objects"
    inputs = []
    for idx in range(300):
        key = f"SHA256E-s1024--{idx:064x}.nii.gz"
        obj = annex_root / f"A{idx % 9}" / f"B{idx % 7}" / key / key
        obj.parent.mkdir(parents=True, exist_ok=True)
        obj.write_bytes(b"x")
        link = stage / f"data/sub-{idx:03d}.nii.gz"
        link.symlink_to(obj)
        inputs.append(link)

    tmp_home = tmp_path / "lc-home"
    tmp_home.mkdir()
    runtime = SimpleNamespace(root=stage, env_dir=stage / ".venv")
    ordinary = Policy(
        {"HOME": str(tmp_home), "TMPDIR": str(tmp_home / ".tmp")},
        tmp_home,
    )
    declared = modules.ModuleProfile(("fsl/6.0.7.22",))
    monkeypatch.setattr(modules, "profile", lambda *args, **kwargs: declared)
    monkeypatch.setattr(
        modules,
        "module_environment",
        lambda *args: {
            "PATH": "/cvmfs/fsl/bin:/usr/bin",
            "APPTAINER_BINDPATH": "/data,/tmp,/cvmfs",
        },
    )

    policy = modules.policy_for(runtime, ordinary, inputs)
    bindpath = policy.env["APPTAINER_BINDPATH"]
    assert len(bindpath) < 4096
    resolved_annex = str(annex_root.resolve())
    assert bindpath.split(",").count(f"{resolved_annex}:{resolved_annex}:ro") == 1

    bad_root = tmp_path / "bad,dir"
    bad_root.mkdir()
    bad_home = tmp_path / "bad-home"
    bad_home.mkdir()
    with pytest.raises(ProjectError, match="cannot be bound into Apptainer"):
        modules.policy_for(
            SimpleNamespace(root=bad_root, env_dir=bad_root / ".venv"),
            Policy({"TMPDIR": str(bad_home / ".tmp")}, bad_home),
        )
    assert not bad_home.exists()

    bad_input_dir = tmp_path / "ext:bad"
    bad_input_dir.mkdir()
    bad_file = bad_input_dir / "scan.nii.gz"
    bad_file.write_bytes(b"x")
    bad_link = stage / "data/bad.nii.gz"
    bad_link.symlink_to(bad_file)
    bad_home_2 = tmp_path / "bad-home-2"
    bad_home_2.mkdir()
    with pytest.raises(ProjectError, match="cannot be bound into Apptainer"):
        modules.policy_for(
            runtime,
            Policy({"TMPDIR": str(bad_home_2 / ".tmp")}, bad_home_2),
            [bad_link],
        )
    assert not bad_home_2.exists()


def test_patch_refuses_source_drift_before_writing(tmp_path):
    patcher = module_at(
        "lightcone_patch_test", repo_path("config/lightcone/patch_modules.py")
    )
    engine = tmp_path / "src/lightcone/engine"
    engine.mkdir(parents=True)
    path = engine / "container.py"
    path.write_text("changed upstream")
    with pytest.raises(ValueError, match="source drift"):
        patcher.patch(tmp_path)
    assert path.read_text() == "changed upstream"


def test_profile_refusal_cleans_allocated_task_home(modules, tmp_path):
    declaration(tmp_path)
    home = tmp_path / "task-home"
    home.mkdir()
    runtime = SimpleNamespace(root=tmp_path)
    ordinary = SimpleNamespace(tmp_home=home)
    with pytest.raises(ProjectError, match="commit"):
        modules.policy_for(runtime, ordinary)
    assert not home.exists()


@pytest.fixture
def rerun_runtime(modules, tmp_path, monkeypatch):
    runtime = tmp_path / "image runtime"
    venv.EnvBuilder(with_pip=False).create(runtime)
    package = next(runtime.glob("lib/python*/site-packages")) / "lightcone"
    (package / "engine").mkdir(parents=True)
    adapter = package / "neurodesk_modules.py"
    shutil.copyfile(modules.__file__, adapter)
    worker = package / "engine/worker.py"
    worker.write_text(
        "import json\nfrom pathlib import Path\n"
        "def main(argv):\n"
        "    Path('executed.json').write_text(json.dumps(argv))\n"
        "    return 0\n"
    )
    python = runtime / "bin/python"
    monkeypatch.setattr(modules, "__file__", str(adapter))
    monkeypatch.setattr(modules, "sys", SimpleNamespace(executable=str(python)))
    return python, adapter, worker


@pytest.mark.parametrize(
    "change", [None, "adapter", "worker", "missing-adapter", "missing-runtime"]
)
def test_generated_rerun_requires_recorded_engine(
    modules, tmp_path, rerun_runtime, change
):
    python, adapter, worker = rerun_runtime
    declared = modules.ModuleProfile(("neurodesk-fixture/1.1",))
    before = declared.identity()
    command = modules.rerun_command("answer#baseline").format()
    if change in {"adapter", "worker"}:
        path = adapter if change == "adapter" else worker
        path.write_text(path.read_text() + "\n")
        assert declared.identity() != before
    elif change == "missing-adapter":
        adapter.unlink()
    elif change == "missing-runtime":
        python.unlink()
    result = subprocess.run(
        command, shell=True, cwd=tmp_path, capture_output=True, text=True
    )
    if change:
        assert result.returncode != 0
        assert "Neurodesk Lightcone" in result.stderr
        assert "use the original Neurodesktop image" in result.stderr
        assert not (tmp_path / "executed.json").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads((tmp_path / "executed.json").read_text()) == [
            "answer#baseline"
        ]


def test_engine_identity_is_independent_of_install_location(
    modules, tmp_path, rerun_runtime, monkeypatch
):
    _, adapter, _ = rerun_runtime
    before = modules.engine_identity()
    relocated = tmp_path / "relocated"
    shutil.copytree(adapter.parent, relocated)
    monkeypatch.setattr(modules, "__file__", str(relocated / adapter.name))
    assert modules.engine_identity() == before


def test_interpreter_version_changes_module_identity(modules, rerun_runtime, monkeypatch):
    declared = modules.ModuleProfile(("neurodesk-fixture/1.1",))
    before = declared.identity()
    monkeypatch.setattr(modules.platform, "python_version", lambda: "0.0.0")
    assert declared.identity() != before
