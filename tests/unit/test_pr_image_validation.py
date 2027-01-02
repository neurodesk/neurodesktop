import os
import re
import subprocess
import sys

import pytest
import yaml

from testlib import repo_path

GATE = "needs.detect.outputs.build == 'true'"


def _jobs():
    return yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())["jobs"]


def test_pull_requests_build_and_test_native_candidates_without_publishing():
    workflow = yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    assert "pull_request" in triggers
    assert "pull_request_target" not in triggers
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["image"]
    assert job["runs-on"] == f"${{{{ {GATE} && matrix.runner || 'ubuntu-latest' }}}}"
    platforms = job["strategy"]["matrix"]["include"]
    assert [(row["arch"], " ".join(row["runner"].split())) for row in platforms] == [
        ("amd64", "ubuntu-24.04"),
        ("arm64", (
            "${{ github.repository == 'neurodesk/neurodesktop' && "
            "(github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository) && "
            "'ibm-arm-neurodesktop' || 'ubuntu-24.04-arm' }}"
        )),
    ]
    steps = job["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    build = next(step for step in steps if step.get("uses", "").startswith("docker/build-push-action@"))
    assert build["with"]["load"] is True
    assert build["with"]["push"] is False
    assert build["with"]["tags"] == "${{ env.IMAGE_REF }}"
    assert "github.run_id" in job["env"]["IMAGE_REF"]
    assert "github.run_attempt" in job["env"]["IMAGE_REF"]
    assert "matrix.arch" in job["env"]["IMAGE_REF"]
    runtime = [step for step in steps if "validate_image_runtime.sh" in step.get("run", "")]
    assert len(runtime) == 3
    assert all('"$IMAGE_REF"' in step["run"] for step in runtime)
    assert runtime[0]["if"] == GATE and "regular true packages false" in runtime[0]["run"]
    assert runtime[1]["if"] == GATE and " hpc" in runtime[1]["run"]
    assert runtime[1]["env"]["TMPDIR"] == "${{ runner.temp }}"
    for name in ("Make room on the disposable runner", "Set up Docker Buildx"):
        assert next(step for step in steps if step["name"] == name)["if"] == f"{GATE} && runner.environment == 'github-hosted'"
    assert runtime[2]["if"] == f"{GATE} && matrix.arch == 'amd64'"
    assert " acceptance" in runtime[2]["run"]
    source = repo_path(".github/workflows/pr-image-validation.yml").read_text()
    assert "secrets." not in source
    assert "docker/login" not in source
    assert "self-hosted" not in source


@pytest.mark.parametrize("original_policy", ["1", "0"])
@pytest.mark.parametrize("failure", ["", "read", "write"])
def test_runtime_host_policy_precedes_regular_checks_and_is_restored(tmp_path, original_policy, failure):
    steps = yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())["jobs"]["image"]["steps"]
    regular = next(index for index, step in enumerate(steps)
                   if step.get("run", "").endswith(" regular true packages false"))
    before = [step for step in steps[:regular]
              if "apparmor_restrict_unprivileged_userns" in step.get("run", "")]
    after = [step for step in steps[regular + 1:]
             if "apparmor_restrict_unprivileged_userns" in step.get("run", "")]
    assert len(before) == 1, "Both architectures need namespaces before the regular suite"
    assert len(after) == 1, "Both architectures must restore the captured host policy"
    commands = tmp_path / "bin"
    commands.mkdir()
    policy = tmp_path / "policy"
    policy.write_text(original_policy)
    sysctl = commands / "sysctl"
    sysctl.write_text(f"#!{sys.executable}\n" + """
import os
from pathlib import Path
import sys
state = Path(os.environ["TEST_HOST_POLICY"])
failure = os.environ["TEST_POLICY_FAILURE"]
if failure == "read" and sys.argv[1] == "-n":
    sys.exit(42)
if failure == "write" and sys.argv[1:] == ["-w", "kernel.apparmor_restrict_unprivileged_userns=0"]:
    sys.exit(42)
if sys.argv[1:] == ["-n", "kernel.apparmor_restrict_unprivileged_userns"]:
    print(state.read_text())
elif sys.argv[1] == "-w" and sys.argv[2].startswith("kernel.apparmor_restrict_unprivileged_userns="):
    value = sys.argv[2].split("=", 1)[1]
    assert value in {"0", "1"}
    state.write_text(value)
else:
    raise AssertionError(sys.argv)
""")
    sysctl.chmod(0o755)
    sudo = commands / "sudo"
    sudo.write_text('#!/bin/sh\nexec "$@"\n')
    sudo.chmod(0o755)
    env = {**os.environ, "PATH": str(commands) + os.pathsep + os.environ["PATH"],
           "RUNNER_TEMP": str(tmp_path), "TEST_HOST_POLICY": str(policy),
           "TEST_POLICY_FAILURE": failure}
    for step in before:
        assert step["if"] == f"{GATE} && runner.environment == 'github-hosted'"
        result = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, check=False)
        assert result.returncode == (42 if failure else 0)
    assert policy.read_text() == (original_policy if failure else "0")
    env["TEST_POLICY_FAILURE"] = ""
    for step in after:
        assert step["if"] == f"always() && {GATE} && runner.environment == 'github-hosted'"
        subprocess.run(["bash", "-e", "-c", step["run"]], env=env, check=True)
    assert policy.read_text() == original_policy


def test_required_image_checks_always_report():
    """A path filter or job condition would leave the required checks pending."""
    workflow = yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())
    assert workflow.get("on", workflow.get(True))["pull_request"] == {"branches": ["main"]}
    job = workflow["jobs"]["image"]
    assert job["name"] == "Installed image (${{ matrix.arch }})"
    assert job["needs"] == "detect"
    assert "if" not in job and "if" not in workflow["jobs"]["detect"]
    notice, *validation = job["steps"]
    assert notice["if"] == "needs.detect.outputs.build != 'true'"
    for step in validation:
        # The cache steps depend on a step that only runs for a changed image.
        assert GATE in step["if"] or "steps.cvmfs-cache-prepare.outcome == 'success'" in step["if"], step["name"]


def _git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True,
    )


@pytest.fixture
def detect(tmp_path):
    """Run the detection step on a pull request merge commit that applies *change*."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for name in ("README.md", "Dockerfile", "config/app.sh", "tests/unit/test_app.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("original\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    step = next(step for step in _jobs()["detect"]["steps"] if step.get("id") == "changes")

    def run(change, *, event="pull_request", merge=True):
        _git(repo, "checkout", "-qb", "candidate")
        change(repo)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "change")
        if merge:
            _git(repo, "checkout", "-q", "main")
            _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "candidate")
        output = tmp_path / "output"
        subprocess.run(["bash", "-e", "-c", step["run"]], cwd=repo, check=True,
                       env={**os.environ, "EVENT_NAME": event, "GITHUB_OUTPUT": str(output)})
        return output.read_text()

    return run


def _write(name):
    def change(repo):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("changed\n")
    return change


@pytest.mark.parametrize("name", ["README.md", "docs/testing.md", "tests/unit/test_app.py",
                                  ".github/workflows/unit-tests.yml"])
def test_changes_outside_the_image_skip_validation(detect, name):
    assert detect(_write(name)) == "build=false\n"


@pytest.mark.parametrize("change", [
    _write("Dockerfile"),
    _write(".trivyignore.yaml"),
    _write("config/app.sh"),
    _write("tests/container/test_new.py"),
    _write(".github/workflows/pr-image-validation.yml"),
    lambda repo: (repo / "config/app.sh").unlink(),
    lambda repo: (repo / "config/app.sh").rename(repo / "app.sh"),
], ids=["dockerfile", "scan-policy", "config", "container-test", "workflow", "deleted", "moved-out"])
def test_changed_image_inputs_are_validated(detect, change):
    assert detect(change) == "build=true\n"


def test_manual_runs_and_unexpected_commits_are_validated(detect):
    assert detect(_write("README.md"), event="workflow_dispatch") == "build=true\n"


def test_a_commit_without_a_base_is_validated(detect):
    assert detect(_write("README.md"), merge=False) == "build=true\n"


def test_failed_detection_validates_the_image(tmp_path):
    job = _jobs()["detect"]
    assert all(step["continue-on-error"] is True for step in job["steps"])
    # An output that was never written is not 'false'.
    assert job["outputs"]["build"] == "${{ steps.changes.outputs.build != 'false' }}"
    step = next(step for step in job["steps"] if step.get("id") == "changes")
    output = tmp_path / "output"
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, check=True,
                   env={**os.environ, "EVENT_NAME": "pull_request", "GITHUB_OUTPUT": str(output),
                        "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)})
    assert output.read_text() == "build=true\n"


def test_detection_covers_every_source_of_the_image():
    run = next(step for step in _jobs()["detect"]["steps"] if step.get("id") == "changes")["run"]
    inputs = run.split("image_inputs=(", 1)[1].split(")", 1)[0].split()
    assert all(repo_path(name).exists() for name in inputs)
    sources = set()
    for line in repo_path("Dockerfile").read_text().splitlines():
        mount = re.search(r"--mount=type=bind,source=([^,]+)", line)
        if mount:
            sources.add(mount[1])
        elif line.startswith(("COPY ", "ADD ")) and "--from=" not in line:
            sources.update(word for word in line.split()[1:-1] if not word.startswith("--"))
    assert len(sources) > 50
    covered = tuple(name for name in inputs if name.endswith("/"))
    assert [name for name in sorted(sources)
            if name not in inputs and not f"{name}/".startswith(covered)] == []
