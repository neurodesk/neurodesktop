"""Exercise the local image test mode with command adapters."""

import json
import os
from pathlib import Path
import subprocess
import sys

from testlib import repo_path


def _run_test_mode(tmp_path: Path, **scenario: str):
    commands = tmp_path / "commands"
    commands.mkdir()
    trace = tmp_path / "docker.jsonl"
    docker = commands / "docker"
    docker.write_text(
        f"#!{sys.executable} -S\n"
        + r'''
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with Path(os.environ["DOCKER_TRACE"]).open("a") as stream:
    stream.write(json.dumps(args) + "\n")

if args[0] == "exec" and "curl" in args:
    sys.stdout.write(os.environ["HTTP_STATUS"])
    sys.exit(int(os.environ["CURL_STATUS"]))
if args[0] == "exec" and "pytest" in args:
    sys.exit(int(os.environ["TEST_STATUS"]))
if args[0] == "logs":
    print("test container startup log")
sys.exit(0)
'''
    )
    docker.chmod(0o755)
    sleep_trace = tmp_path / "sleep.log"
    sleep = commands / "sleep"
    sleep.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SLEEP_TRACE"\n')
    sleep.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
        "DOCKER_TRACE": str(trace),
        "SLEEP_TRACE": str(sleep_trace),
        "HTTP_STATUS": "403",
        "CURL_STATUS": "0",
        "TEST_STATUS": "0",
        **scenario,
    }
    result = subprocess.run(
        ["bash", str(repo_path("build_and_run.sh")), "test"],
        cwd=repo_path("."),
        env=env,
        capture_output=True,
        text=True,
        # Guard against hangs. The trace checks the retry count and sleep intervals.
        timeout=60,
    )
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    return result, records, sleep_trace


def _pytest_calls(records):
    return [args for args in records if args[0] == "exec" and "pytest" in args]


def test_test_mode_rejects_readiness_exhaustion_without_running_tests(tmp_path):
    result, records, sleep_trace = _run_test_mode(
        tmp_path, HTTP_STATUS="000", CURL_STATUS="1",
    )

    assert result.returncode == 1
    assert _pytest_calls(records) == []
    assert sum(args[0] == "exec" and "curl" in args for args in records) == 60
    assert sleep_trace.read_text().splitlines() == ["2"] * 60
    assert ["logs", "--tail", "120", "neurodesktop-test"] in records
    assert records[-2:] == [
        ["rm", "-f", "neurodesktop-test"],
        ["volume", "rm", "neurodesktop-test-home"],
    ]


def test_test_mode_cleans_up_after_an_installed_test_failure(tmp_path):
    result, records, sleep_trace = _run_test_mode(tmp_path, TEST_STATUS="23")

    assert result.returncode == 23
    assert len(_pytest_calls(records)) == 1
    assert not sleep_trace.exists()
    assert records[-2:] == [
        ["rm", "-f", "neurodesktop-test"],
        ["volume", "rm", "neurodesktop-test-home"],
    ]
