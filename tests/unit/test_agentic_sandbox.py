"""Exercise sandbox probe retries, cleanup, host proxy isolation, and timeout diagnostics."""

import json
import subprocess

import pytest

from testlib import load_source_module


@pytest.fixture
def sandbox():
    return load_source_module(
        "agentic_sandbox_test",
        "/opt/check_agentic_sandbox.py",
        ".github/scripts/check_agentic_sandbox.py",
    )


@pytest.fixture
def probe_dirs(tmp_path):
    workspace, control, output, proxy_dir = (
        tmp_path / name for name in ("workspace", "control", "output", "proxy")
    )
    for path in (workspace, control, output, proxy_dir, workspace / ".git"):
        path.mkdir()
    (workspace / ".git/config").write_text("dummy-git")
    return workspace, control, output, proxy_dir


def test_sandbox_probe_passes_on_first_attempt(sandbox, probe_dirs, monkeypatch):
    workspace, control, output, proxy_dir = probe_dirs
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[:2] == ["docker", "run"]:
            assert "--network=none" in cmd
            assert "unconfined" not in " ".join(cmd)
            assert sandbox.DUMMY_API_KEY not in " ".join(cmd)
            (workspace / "probe.txt").write_text("allowed")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"sandbox": "passed", "stdin": "passed", "proxy": "passed"}),
                stderr="",
            )
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    sandbox.run_probe(workspace, control, output, proxy_dir, prefix=[])

    run_calls = [(cmd, kwargs) for cmd, kwargs in calls if cmd[:2] == ["docker", "run"]]
    rm_calls = [cmd for cmd, _ in calls if cmd[:3] == ["docker", "rm", "-f"]]
    assert len(run_calls) == 1
    assert run_calls[0][1]["timeout"] == sandbox.PROBE_TIMEOUT
    assert len(rm_calls) == 1
    name = run_calls[0][0][run_calls[0][0].index("--name") + 1]
    assert rm_calls[0][-1] == name
    assert not (proxy_dir / "llm.sock").exists()


def test_sandbox_probe_retries_once_after_timeout_and_inspects_before_cleanup(
    sandbox, probe_dirs, monkeypatch, capsys
):
    workspace, control, output, proxy_dir = probe_dirs
    events = []
    container_names = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            name = cmd[cmd.index("--name") + 1]
            container_names.append(name)
            events.append(("run", name))
            if len(container_names) == 1:
                raise subprocess.TimeoutExpired(
                    cmd, kwargs["timeout"], output="partial-out", stderr="partial-err"
                )
            (workspace / "probe.txt").write_text("allowed")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"sandbox": "passed", "stdin": "passed", "proxy": "passed"}),
                stderr="",
            )
        if cmd[:2] == ["docker", "inspect"]:
            name = cmd[-1]
            events.append(("inspect", name))
            return subprocess.CompletedProcess(
                cmd, 0, stdout="running exit=0 oom=false error=\n", stderr=""
            )
        if cmd[:3] == ["docker", "rm", "-f"]:
            name = cmd[-1]
            events.append(("rm", name))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    sandbox.run_probe(workspace, control, output, proxy_dir, prefix=[], timeout=15)

    assert len(container_names) == 2
    assert container_names[0] != container_names[1]
    assert events == [
        ("run", container_names[0]),
        ("inspect", container_names[0]),
        ("rm", container_names[0]),
        ("run", container_names[1]),
        ("rm", container_names[1]),
    ]
    stderr = capsys.readouterr().err
    assert "attempt 1/2" in stderr
    assert "running exit=0 oom=false" in stderr
    assert "partial-out" in stderr
    assert "partial-err" in stderr
    assert "retrying" in stderr


def test_sandbox_probe_reports_container_state_and_output_when_all_attempts_time_out(
    sandbox, probe_dirs, monkeypatch
):
    workspace, control, output, proxy_dir = probe_dirs
    removed = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(
                cmd, kwargs["timeout"], output=b"stdout-detail", stderr=b"stderr-detail"
            )
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="running exit=0 oom=false error=\n", stderr=""
            )
        if cmd[:3] == ["docker", "rm", "-f"]:
            removed.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as failure:
        sandbox.run_probe(
            workspace, control, output, proxy_dir, prefix=[], timeout=15, max_attempts=2
        )

    message = str(failure.value)
    assert "timed out after 15s" in message
    assert "attempt 2/2" in message
    assert "container=running exit=0 oom=false error=" in message
    assert "stdout=stdout-detail" in message
    assert "stderr=stderr-detail" in message
    assert len(removed) == 2


def test_sandbox_probe_does_not_retry_nonzero_security_failure(sandbox, probe_dirs, monkeypatch):
    workspace, control, output, proxy_dir = probe_dirs
    attempts = 0

    def fake_run(cmd, **kwargs):
        nonlocal attempts
        if cmd[:2] == ["docker", "run"]:
            attempts += 1
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="AssertionError: Proxy allowed GET /v1/models"
            )
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    with pytest.raises(SystemExit, match="Proxy allowed GET /v1/models"):
        sandbox.run_probe(workspace, control, output, proxy_dir, prefix=[], max_attempts=2)

    assert attempts == 1


def test_sandbox_probe_clears_stale_probe_file_before_retry(sandbox, probe_dirs, monkeypatch):
    workspace, control, output, proxy_dir = probe_dirs
    attempts = 0

    def fake_run(cmd, **kwargs):
        nonlocal attempts
        if cmd[:2] == ["docker", "run"]:
            attempts += 1
            if attempts == 1:
                (workspace / "probe.txt").write_text("allowed")
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"sandbox": "passed", "stdin": "passed", "proxy": "passed"}),
                stderr="",
            )
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="running exit=0 oom=false error=\n", stderr="")
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    with pytest.raises(FileNotFoundError):
        sandbox.run_probe(workspace, control, output, proxy_dir, prefix=[], max_attempts=2)

    assert attempts == 2


def test_sandbox_probe_timeout_budget_stays_within_worker_setup_budget(sandbox):
    assert sandbox.PROBE_TIMEOUT >= 120
    assert sandbox.PROBE_MAX_ATTEMPTS == 2
    assert sandbox.PROBE_TIMEOUT * sandbox.PROBE_MAX_ATTEMPTS <= 600
