"""Exercise bounded subprocess handling in the subscription worker."""

import subprocess
import sys
import time

import pytest

from testlib import load_source_module, process_running


@pytest.fixture
def worker():
    return load_source_module(
        "agentic_process_test", "/opt/agentic_worker.py", ".github/scripts/agentic_worker.py"
    )


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_command_stops_a_process_that_exceeds_the_output_limit(worker, monkeypatch, stream):
    monkeypatch.setattr(worker, "MAX_COMMAND_OUTPUT", 1024)
    script = (
        "import sys, time; "
        f"sys.{stream}.write('x' * 65536); sys.{stream}.flush(); "
        "time.sleep(5)"
    )

    with pytest.raises(worker.CommandFailure, match="exited") as failure:
        worker.command([sys.executable, "-c", script], timeout=2)

    assert len(failure.value.output.encode()) <= 2 * worker.MAX_COMMAND_OUTPUT
    assert "output exceeded 1024 bytes" in failure.value.output


def test_command_rejects_a_fast_success_that_exceeds_the_output_limit(worker, monkeypatch):
    monkeypatch.setattr(worker, "MAX_COMMAND_OUTPUT", 1024)

    with pytest.raises(worker.CommandFailure):
        worker.command([sys.executable, "-c", "import os; os.write(1, b'x' * 4096)"])


def test_command_timeout_kills_descendants(worker, tmp_path):
    pid_file = tmp_path / "child.pid"
    # Prove the child started before checking its fate. A slow interpreter
    # startup used to make the absence of a delayed marker look like cleanup.
    command = ["bash", "-c", 'sleep 10 & echo "$!" > "$1"; wait', "parent", str(pid_file)]
    with pytest.raises(subprocess.TimeoutExpired):
        worker.command(command, timeout=1)

    child = int(pid_file.read_text())
    deadline = time.monotonic() + 1
    while process_running(child) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not process_running(child)


def test_command_failure_preserves_output_without_putting_it_in_the_exception(worker):
    secret = "sensitive-child-output"
    script = (
        "import sys; "
        "print('stdout detail'); "
        f"print({secret!r}, file=sys.stderr); "
        "raise SystemExit(7)"
    )

    with pytest.raises(worker.CommandFailure) as failure:
        worker.command([sys.executable, "-c", script])

    assert failure.value.output == f"stdout detail\n{secret}\n"
    assert secret not in str(failure.value)


def test_command_returns_stdout_and_accepts_stdin(worker):
    output = worker.command(
        [sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"],
        data="hello",
    )

    assert output == "HELLO\n"


def test_command_binary_mode_preserves_non_utf8_output(worker):
    expected = b"\x00\xffbinary\x80output\n"

    output = worker.command(
        [sys.executable, "-c", f"import os; os.write(1, {expected!r})"],
        binary=True,
    )

    assert output == expected
