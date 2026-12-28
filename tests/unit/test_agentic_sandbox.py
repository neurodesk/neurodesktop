"""Exercise sandbox probe retries, cleanup, and timeout diagnostics."""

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
    workspace, control, output, auth = (
        tmp_path / name for name in ("workspace", "control", "output", "auth")
    )
    for path in (workspace, control, output, auth, workspace / ".git"):
        path.mkdir()
    (auth / "auth.json").write_text('{"dummy": "not-a-credential"}')
    auth_bytes = (auth / "auth.json").read_bytes()
    (output / "secret").write_text("dummy-output")
    (workspace / ".git/config").write_text("dummy-git")
    return workspace, control, output, auth, auth_bytes


def test_sandbox_probe_passes_on_first_attempt(sandbox, probe_dirs, monkeypatch):
    workspace, control, output, auth, auth_bytes = probe_dirs
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[:2] == ["docker", "run"]:
            (workspace / "probe.txt").write_text("allowed")
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"sandbox": "passed", "stdin": "passed"}), stderr=""
            )
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    sandbox.run_probe(workspace, control, output, auth, auth_bytes, prefix=[])

    run_calls = [(cmd, kwargs) for cmd, kwargs in calls if cmd[:2] == ["docker", "run"]]
    rm_calls = [cmd for cmd, _ in calls if cmd[:3] == ["docker", "rm", "-f"]]
    assert len(run_calls) == 1
    assert run_calls[0][1]["timeout"] == sandbox.PROBE_TIMEOUT
    assert len(rm_calls) == 1
    name = run_calls[0][0][run_calls[0][0].index("--name") + 1]
    assert rm_calls[0][-1] == name


def test_sandbox_probe_retries_once_after_timeout_and_inspects_before_cleanup(
    sandbox, probe_dirs, monkeypatch, capsys
):
    workspace, control, output, auth, auth_bytes = probe_dirs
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
                cmd, 0, stdout=json.dumps({"sandbox": "passed", "stdin": "passed"}), stderr=""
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

    sandbox.run_probe(workspace, control, output, auth, auth_bytes, prefix=[], timeout=15)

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
    workspace, control, output, auth, auth_bytes = probe_dirs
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
            workspace, control, output, auth, auth_bytes, prefix=[], timeout=15, max_attempts=2
        )

    message = str(failure.value)
    assert "timed out after 15s" in message
    assert "attempt 2/2" in message
    assert "container=running exit=0 oom=false error=" in message
    assert "stdout=stdout-detail" in message
    assert "stderr=stderr-detail" in message
    assert len(removed) == 2


def test_sandbox_probe_does_not_retry_nonzero_security_failure(sandbox, probe_dirs, monkeypatch):
    workspace, control, output, auth, auth_bytes = probe_dirs
    attempts = 0

    def fake_run(cmd, **kwargs):
        nonlocal attempts
        if cmd[:2] == ["docker", "run"]:
            attempts += 1
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="AssertionError: Sandbox read a forbidden path: /codex/auth.json"
            )
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    with pytest.raises(SystemExit, match="Sandbox read a forbidden path"):
        sandbox.run_probe(workspace, control, output, auth, auth_bytes, prefix=[], max_attempts=2)

    assert attempts == 1


def test_sandbox_probe_fails_immediately_if_timeout_modified_dummy_auth(
    sandbox, probe_dirs, monkeypatch
):
    workspace, control, output, auth, auth_bytes = probe_dirs
    attempts = 0

    def fake_run(cmd, **kwargs):
        nonlocal attempts
        if cmd[:2] == ["docker", "run"]:
            attempts += 1
            (auth / "auth.json").write_text("tampered")
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="exited exit=0 oom=false error=\n", stderr="")
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    with pytest.raises(AssertionError):
        sandbox.run_probe(workspace, control, output, auth, auth_bytes, prefix=[], max_attempts=2)

    assert attempts == 1


def test_sandbox_probe_clears_stale_probe_file_before_retry(sandbox, probe_dirs, monkeypatch):
    workspace, control, output, auth, auth_bytes = probe_dirs
    attempts = 0

    def fake_run(cmd, **kwargs):
        nonlocal attempts
        if cmd[:2] == ["docker", "run"]:
            attempts += 1
            if attempts == 1:
                (workspace / "probe.txt").write_text("allowed")
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"sandbox": "passed", "stdin": "passed"}), stderr=""
            )
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="running exit=0 oom=false error=\n", stderr="")
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    with pytest.raises(FileNotFoundError):
        sandbox.run_probe(workspace, control, output, auth, auth_bytes, prefix=[], max_attempts=2)

    assert attempts == 2


def test_sandbox_probe_timeout_budget_stays_within_worker_setup_budget(sandbox):
    assert sandbox.PROBE_TIMEOUT >= 120
    assert sandbox.PROBE_MAX_ATTEMPTS == 2
    assert sandbox.PROBE_TIMEOUT * sandbox.PROBE_MAX_ATTEMPTS <= 600


def test_sandbox_probe_command_wraps_codex_with_outer_loopback_sentinel(
    sandbox, probe_dirs, monkeypatch
):
    workspace, control, output, auth, auth_bytes = probe_dirs
    captured = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            captured.append(cmd)
            (workspace / "probe.txt").write_text("allowed")
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"sandbox": "passed", "stdin": "passed"}), stderr=""
            )
        if cmd[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)

    sandbox.run_probe(workspace, control, output, auth, auth_bytes, prefix=[])

    cmd = captured[0]
    outer_index = cmd.index(sandbox.OUTER_RUNNER)
    codex_index = cmd.index("codex")
    probe_index = cmd.index(sandbox.PROBE)
    assert outer_index < codex_index < probe_index
    assert "features.network_proxy=true" in cmd
    assert "permissions.worker.network.domains={}" in cmd


def test_sandbox_probe_script_rejects_permissive_proxy(sandbox, tmp_path):
    """Execute PROBE's proxy assertion logic against a local HTTP server that returns 200."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import sys
    import threading

    class PermissiveProxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"outer-container-sentinel")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), PermissiveProxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Extract and execute only the proxy-verification half of PROBE against the
        # permissive local server so we prove the probe fails closed on a 200 response.
        marker = "# Managed proxy must be active"
        proxy_check = (
            "from urllib.parse import urlparse\n"
            "import json, os, socket, sys\n"
            "outside_port = int(sys.argv[1])\n"
            + sandbox.PROBE[sandbox.PROBE.index(marker):]
        )
        env = {
            "HTTP_PROXY": f"http://127.0.0.1:{server.server_port}",
            "ALL_PROXY": f"http://127.0.0.1:{server.server_port}",
        }
        result = subprocess.run(
            [sys.executable, "-c", proxy_check, str(server.server_port)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode != 0
        assert "Proxy allowed" in result.stderr or "Proxy leaked" in result.stderr
    finally:
        server.shutdown()
        server.server_close()


def test_sandbox_probe_script_rejects_socks_proxy_env(sandbox):
    import sys

    marker = "# Managed proxy must be active"
    proxy_check = (
        "from urllib.parse import urlparse\n"
        "import json, os, socket, sys\n"
        "outside_port = int(sys.argv[1])\n"
        + sandbox.PROBE[sandbox.PROBE.index(marker):]
    )
    env = {
        "HTTP_PROXY": "http://127.0.0.1:1",
        "ALL_PROXY": "socks5h://127.0.0.1:2",
    }
    result = subprocess.run(
        [sys.executable, "-c", proxy_check, "1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "SOCKS proxy must stay disabled" in result.stderr


def test_sandbox_probe_outer_runner_exposes_ephemeral_port_and_cleans_up(sandbox):
    import sys

    child = (
        "import sys, urllib.request; "
        "port = int(sys.argv[1]); "
        "body = urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=2).read(); "
        "assert body == b'outer-container-sentinel'; "
        "assert sys.stdin.read() == 'hello'; "
        "print(port)"
    )
    result = subprocess.run(
        [sys.executable, "-c", sandbox.OUTER_RUNNER, sys.executable, "-c", child],
        input="hello",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout.strip()) > 0
