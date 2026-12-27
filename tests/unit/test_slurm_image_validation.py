"""Execute the default-permission Slurm image check and its cleanup paths."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from testlib import repo_path


DOCKER = '''
import json
import os
import sys

args = sys.argv[1:]
failure = os.environ["FAIL_STAGE"]
trace = os.environ["DOCKER_TRACE"]
with open(trace, "a") as stream:
    stream.write(json.dumps(args) + "\\n")
calls = [json.loads(line) for line in open(trace)]
command = " ".join(args)
output = ""
if any(arg.startswith("ndcg-slurm-") for arg in args):
    stage = "limits-" + args[0]
    if args[0] == "exec":
        stage = "limits-job" if "srun" in args else "limits-setup"
elif args[0] in ("run", "kill", "start", "stop"):
    stage = args[0]
elif args[0] == "rm":
    stage = "cleanup"
elif "[ -e /etc/munge/munge.key ]" in command:
    stage = "no-image-key"
elif "check-munge-key" in args:
    stage = "munge-key-" + args[args.index("check-munge-key") + 1]
elif args[-1] == "/opt/neurodesktop/setup_and_start_slurm.sh":
    if "NEURODESKTOP_SLURM_USE_CGROUP=1" in args:
        stage = "cgroup-fallback-setup"
        if failure != "no-fallback-message":
            output = "[WARN] SLURM fallback activated: auto fallback"
    else:
        restarted = any(call[0] == "start" for call in calls)
        stage = "restarted-setup" if restarted else "setup"
elif "proctrack/linuxproc" in command:
    stage = "cgroup-fallback-config"
elif "check-accounting" in args:
    stage = "accounting " + " ".join(args[args.index("check-accounting") + 1:])
elif "sbatch" in command:
    stage = "held-job" if "--hold" in command else "job"
    submitted = sum("sbatch" in " ".join(call) for call in calls)
    output = 1 if failure == "reused-id" else submitted
elif "[ ! -e assoc_usage ]" in command:
    stage = "early-state"
elif "ls clustername assoc_usage" in command:
    stage = "complete-state"
elif "squeue" in args:
    stage = "queue"
    output = "" if failure == "lost-queue" else "PENDING"
elif "pytest" in args:
    stage = "tests"
else:
    stage = "other"
print(output)
with open(trace + ".stages", "a") as stream:
    stream.write(stage + "\\n")
sys.exit(37 if failure and stage.split()[0] == failure else 0)
'''


@pytest.fixture
def validate(tmp_path):
    """Run the image check against a Docker stand-in that fails at one stage."""
    commands = tmp_path / "bin"
    commands.mkdir()
    trace = tmp_path / "docker.jsonl"
    docker = commands / "docker"
    docker.write_text(f"#!{sys.executable}\n{DOCKER}")
    docker.chmod(0o755)

    def run(failure="", **env):
        result = subprocess.run(
            ["bash", str(repo_path("scripts/verify_slurm_image.sh")), "candidate:slurm"],
            env={**os.environ, "PATH": f"{commands}:{os.environ['PATH']}",
                 "DOCKER_TRACE": str(trace), "FAIL_STAGE": failure, "DOCKER_HOST": "", **env},
            capture_output=True, text=True, timeout=20,
        )
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        stages = Path(f"{trace}.stages").read_text().splitlines()
        return result, calls, [stage for stage in stages if stage != "other"]
    return run


def test_slurm_image_validation_restarts_before_the_suites_and_cleans_up(validate):
    result, calls, stages = validate()
    assert result.returncode == 0, result.stderr
    run = calls[0]
    name = run[run.index("--name") + 1]
    assert name.startswith("neurodesktop-slurm-test-")
    assert run == ["run", "-d", "--init", "--user", "root", "--name", name,
                   "-e", "NEURODESKTOP_SLURM_ENABLE=1", "-e", "NEURODESKTOP_SLURM_MODE=local",
                   "--entrypoint", "/bin/bash", "candidate:slurm", "-c", "sleep infinity"]
    assert stages == [
        "run", "no-image-key", "setup", "munge-key-cp", "job", "early-state",
        "kill", "start", "restarted-setup", "munge-key-cmp", "accounting 1",
        "job", "held-job", "complete-state",
        "stop", "start", "restarted-setup", "munge-key-cmp", "accounting 1 2",
        "queue", "job",
        "tests", "tests",
        "stop", "start", "cgroup-fallback-setup", "cgroup-fallback-config", "job",
        "limits-run", "limits-setup", "limits-job", "limits-stop", "limits-rm", "cleanup",
    ]
    limits_run, setup, job, stop, remove = calls[-6:-1]
    limits_name = limits_run[limits_run.index("--name") + 1]
    assert "--cgroupns=private" in limits_run and "writable-cgroups=true" in limits_run
    assert "NEURODESKTOP_SLURM_USE_CGROUP=1" in limits_run
    assert setup == ["exec", limits_name, "/opt/neurodesktop/setup_and_start_slurm.sh"]
    assert "--mem=100" in job and "104857600" in job[-1]
    assert stop == ["stop", limits_name] and remove == ["rm", limits_name]
    assert ["exec", "--user", "jovyan", name, "pytest", "/opt/tests/test_slurm.py", "-v"] in calls
    assert ["exec", name, "pytest", "/opt/tests/test_slurm_multiuser.py", "-v"] in calls
    assert [
        "exec", "-e", "NEURODESKTOP_SLURM_USE_CGROUP=1",
        "-e", "NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT=/tmp/nd-fake-cgroup",
        name, "/opt/neurodesktop/setup_and_start_slurm.sh",
    ] in calls
    assert "SLURM fallback activated" in result.stdout
    assert calls[-1] == ["rm", "-f", name]


@pytest.mark.parametrize("failure, status, last", [
    ("run", 37, "run"),
    ("no-image-key", 37, "no-image-key"),
    ("setup", 37, "setup"),
    ("munge-key-cp", 37, "munge-key-cp"),
    ("job", 37, "job"),
    ("early-state", 1, "early-state"),
    ("complete-state", 1, "complete-state"),
    ("restarted-setup", 37, "restarted-setup"),
    ("munge-key-cmp", 37, "munge-key-cmp"),
    ("accounting", 37, "accounting 1"),
    ("reused-id", 1, "job"),
    ("lost-queue", 1, "queue"),
    ("tests", 37, "tests"),
    ("cgroup-fallback-setup", 37, "cgroup-fallback-setup"),
    ("no-fallback-message", 1, "cgroup-fallback-setup"),
    ("cgroup-fallback-config", 37, "cgroup-fallback-config"),
    ("cleanup", 1, "cleanup"),
])
def test_slurm_image_validation_stops_at_the_first_failure(validate, failure, status, last):
    result, calls, stages = validate(failure)
    assert result.returncode == status, result.stderr
    assert calls[-1][:2] == ["rm", "-f"]
    assert [stage for stage in stages if stage != "cleanup" or failure == "cleanup"][-1] == last


@pytest.mark.parametrize("failure", ["limits-run", "limits-setup", "limits-job"])
def test_slurm_limits_failure_propagates_and_cleans_up(validate, failure):
    result, _, stages = validate(failure)
    assert result.returncode == 37
    assert stages[-4:] == [failure, "limits-stop", "limits-rm", "cleanup"]


def test_rootless_fusion_warns_when_it_cannot_test_limits(validate):
    result, _, stages = validate(RUNNER_ARCH="ARM64", DOCKER_HOST="unix:///run/arc-docker/docker.sock")
    assert result.returncode == 0
    assert stages[-3:] == ["cgroup-fallback-config", "job", "cleanup"]
    assert "::warning::Skipping Slurm limit enforcement" in result.stdout


def test_pr_candidates_run_default_permission_slurm_check():
    workflow = yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())
    steps = workflow["jobs"]["image"]["steps"]
    assert any(step.get("run") == 'exec bash scripts/verify_slurm_image.sh "$IMAGE_REF"'
               for step in steps)
