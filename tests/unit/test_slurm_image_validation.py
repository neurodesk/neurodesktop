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
if "limits-id" in args or "--cgroupns=private" in args:
    stage = "limits-" + args[0]
    if args[0] == "exec":
        stage = "limits-job" if "srun" in args else "limits-setup"
elif args[0] == "start":
    stage = "restart" if sum(call == ["start", "slurm-id"] for call in calls) > 1 else "start"
elif args[0] in ("create", "kill", "stop"):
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
        restarted = sum(call == ["start", "slurm-id"] for call in calls) > 1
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
if args[0] == "create":
    output = "limits-id" if stage == "limits-create" else "slurm-id"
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
    create = calls[0]
    name = create[create.index("--name") + 1]
    assert name.startswith("neurodesktop-slurm-test-")
    assert create == ["create", "--init", "--user", "root", "--name", name,
                      "-e", "NEURODESKTOP_SLURM_ENABLE=1", "-e", "NEURODESKTOP_SLURM_MODE=local",
                      "--entrypoint", "/bin/bash", "candidate:slurm", "-c", "sleep infinity"]
    assert calls[1] == ["start", "slurm-id"]
    assert stages == [
        "create", "start", "no-image-key", "setup", "munge-key-cp", "job", "early-state",
        "kill", "restart", "restarted-setup", "munge-key-cmp", "accounting 1",
        "job", "held-job", "complete-state",
        "stop", "restart", "restarted-setup", "munge-key-cmp", "accounting 1 2",
        "queue", "job",
        "tests", "tests",
        "stop", "restart", "cgroup-fallback-setup", "cgroup-fallback-config", "job",
        "limits-create", "limits-start", "limits-setup", "limits-job",
        "stop", "cleanup", "limits-stop", "limits-rm",
    ]
    limits_create, limits_start, setup, job = calls[-8:-4]
    assert limits_create[0] == "create"
    assert "--cgroupns=private" in limits_create and "writable-cgroups=true" in limits_create
    assert "NEURODESKTOP_SLURM_USE_CGROUP=1" in limits_create
    assert limits_start == ["start", "limits-id"]
    assert setup == ["exec", "limits-id", "/opt/neurodesktop/setup_and_start_slurm.sh"]
    assert "--mem=100" in job and "104857600" in job[-1]
    assert ["exec", "--user", "jovyan", "slurm-id", "pytest", "/opt/tests/test_slurm.py", "-v"] in calls
    assert ["exec", "slurm-id", "pytest", "/opt/tests/test_slurm_multiuser.py", "-v"] in calls
    assert [
        "exec", "-e", "NEURODESKTOP_SLURM_USE_CGROUP=1",
        "-e", "NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT=/tmp/nd-fake-cgroup",
        "slurm-id", "/opt/neurodesktop/setup_and_start_slurm.sh",
    ] in calls
    assert "SLURM fallback activated" in result.stdout
    assert calls[-4:] == [
        ["stop", "slurm-id"], ["rm", "slurm-id"], ["stop", "limits-id"], ["rm", "limits-id"],
    ]


@pytest.mark.parametrize("failure, status, last", [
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
])
def test_slurm_image_validation_stops_at_the_first_failure(validate, failure, status, last):
    result, calls, stages = validate(failure)
    assert result.returncode == status, result.stderr
    assert calls[-2:] == [["stop", "slurm-id"], ["rm", "slurm-id"]]
    assert stages[-3] == last


@pytest.mark.parametrize("failure", ["create", "limits-create"])
def test_failed_create_does_not_clean_up_an_unowned_container(validate, failure):
    result, calls, stages = validate(failure)
    assert result.returncode == 37
    if failure == "create":
        assert stages == ["create"]
    else:
        assert calls[-3][0] == "create"
        assert calls[-2:] == [["stop", "slurm-id"], ["rm", "slurm-id"]]


@pytest.mark.parametrize("failure", ["start", "limits-start"])
def test_failed_first_start_cleans_up_created_container(validate, failure):
    result, calls, stages = validate(failure)
    assert result.returncode == 37
    if failure == "start":
        assert stages == ["create", "start", "stop", "cleanup"]
        assert calls[-3:] == [["start", "slurm-id"], ["stop", "slurm-id"], ["rm", "slurm-id"]]
    else:
        assert stages[-6:] == [
            "limits-create", "limits-start", "stop", "cleanup", "limits-stop", "limits-rm",
        ]
        assert calls[-5:] == [
            ["start", "limits-id"],
            ["stop", "slurm-id"], ["rm", "slurm-id"],
            ["stop", "limits-id"], ["rm", "limits-id"],
        ]


@pytest.mark.parametrize("failure", ["cleanup", "limits-rm"])
def test_cleanup_failure_still_attempts_both_containers(validate, failure):
    result, _, stages = validate(failure)
    assert result.returncode == 1
    assert stages[-4:] == ["stop", "cleanup", "limits-stop", "limits-rm"]


@pytest.mark.parametrize("failure", ["limits-setup", "limits-job"])
def test_slurm_limits_failure_propagates_and_cleans_up(validate, failure):
    result, _, stages = validate(failure)
    assert result.returncode == 37
    assert stages[-5:] == [failure, "stop", "cleanup", "limits-stop", "limits-rm"]


def test_rootless_fusion_warns_when_it_cannot_test_limits(validate):
    result, _, stages = validate(RUNNER_ARCH="ARM64", DOCKER_HOST="unix:///run/arc-docker/docker.sock")
    assert result.returncode == 0
    assert stages[-4:] == ["cgroup-fallback-config", "job", "stop", "cleanup"]
    assert "::warning::Skipping Slurm limit enforcement" in result.stdout


def test_pr_candidates_run_default_permission_slurm_check():
    workflow = yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())
    steps = workflow["jobs"]["image"]["steps"]
    assert any(step.get("run") == 'exec bash scripts/verify_slurm_image.sh "$IMAGE_REF"'
               for step in steps)
