import os
import subprocess
import sys

import pytest

from testlib import repo_path


SCRIPT = repo_path("scripts/verify_remote_jobs.py")


def _write_executable(path, contents):
    path.write_text(contents)
    path.chmod(0o755)


@pytest.fixture
def synthetic_site(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "datalad",
        """#!/usr/bin/env python3
import pathlib
import sys

if sys.argv[1] == "create":
    pathlib.Path(sys.argv[-1]).mkdir(parents=True)
""",
    )
    _write_executable(
        bin_dir / "neurodesk-jobs",
        """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

arguments = sys.argv[1:]
if arguments[0] == "--state":
    action = arguments[2]
    action_arguments = arguments[3:]
else:
    action = arguments[0]
    action_arguments = arguments[1:]
case = os.environ["SYNTHETIC_SITE_CASE"]

if action == "prepare":
    reply = {"run_id": "run-1"}
elif action == "stage":
    reply = {}
elif action == "submit":
    counter = Path(os.environ["SUBMIT_COUNTER"])
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    reply = {
        "state": "rejected" if case == "submission-state" else "accepted",
        "job_id": "job-2" if case == "duplicate-job" and count == 2 else "job-1",
    }
elif action == "status":
    reply = {"scheduler": {"state": "COMPLETED"}}
elif action == "collect":
    collection = Path(os.environ["COLLECTION"])
    collection.mkdir()
    value = "wrong" if case == "collection" else "2.000000"
    (collection / "mean.txt").write_text(value + "\\n")
    reply = {"path": str(collection)}
elif action == "archive":
    reply = {"path": os.environ["ARCHIVE"]}
elif action == "restore":
    restored = Path(action_arguments[-1]) / "output"
    restored.mkdir(parents=True)
    value = "wrong" if case == "restoration" else "2.000000"
    (restored / "mean.txt").write_text(value + "\\n")
    reply = {}
else:
    raise RuntimeError(action)

print(json.dumps(reply))
""",
    )
    return bin_dir


def _run_acceptance(tmp_path, synthetic_site, case):
    env = os.environ.copy()
    env.update(
        {
            "ARCHIVE": str(tmp_path / "archive.tar.gz"),
            "COLLECTION": str(tmp_path / "collection"),
            "PATH": f"{synthetic_site}:{env['PATH']}",
            "SUBMIT_COUNTER": str(tmp_path / "submit-counter"),
            "SYNTHETIC_SITE_CASE": case,
        }
    )
    return subprocess.run(
        [
            sys.executable,
            "-O",
            str(SCRIPT),
            "--state",
            str(tmp_path / "state"),
            "--image",
            str(tmp_path / "tool.sif"),
            "--workspace",
            str(tmp_path / "workspace"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_optimized_acceptance_verifies_complete_run(tmp_path, synthetic_site):
    result = _run_acceptance(tmp_path, synthetic_site, "valid")

    assert result.returncode == 0, result.stderr
    assert '"verified": true' in result.stdout


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("submission-state", "submission was not accepted"),
        ("duplicate-job", "repeated submission changed job ID"),
        ("collection", "collected output has an unexpected mean"),
        ("restoration", "restored output has an unexpected mean"),
    ],
)
def test_optimized_acceptance_rejects_invalid_evidence(
    tmp_path, synthetic_site, case, message
):
    result = _run_acceptance(tmp_path, synthetic_site, case)

    assert result.returncode != 0
    assert message in result.stderr
