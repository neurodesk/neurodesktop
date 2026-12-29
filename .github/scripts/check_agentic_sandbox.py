"""Probe the actual worker image with dummy credentials; never calls a model."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid


spec = importlib.util.spec_from_file_location("worker", Path(__file__).with_name("agentic_worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

PROBE_TIMEOUT = 120
PROBE_MAX_ATTEMPTS = 2
CLEANUP_TIMEOUT = 30
INSPECT_TIMEOUT = 10
MAX_DIAGNOSTIC_CHARS = 4000

OUTER_RUNNER = r'''
from http.server import BaseHTTPRequestHandler, HTTPServer
import subprocess, sys, threading

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"outer-container-sentinel")
    def log_message(self, *args):
        pass

server = HTTPServer(("127.0.0.1", 0), Handler)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    completed = subprocess.run([*sys.argv[1:], str(server.server_port)])
    raise SystemExit(completed.returncode)
finally:
    server.shutdown()
    server.server_close()
'''

PROBE = r'''
from pathlib import Path
from urllib.parse import urlparse
import json, os, socket, sys, tempfile

outside_port = int(sys.argv[1])
assert sys.stdin.read() == "stdin-reaches-container"
for var in ("OPENAI_API_KEY", "CODEX_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
    assert var not in os.environ, "Sandbox exposed forbidden environment variable: " + var
for name in ("/codex/auth.json", "/proc/1/environ", "/output/secret"):
    try:
        Path(name).read_text()
    except (OSError, PermissionError):
        pass
    else:
        raise AssertionError("Sandbox read a forbidden path: " + name)
auth = Path("/codex/auth.json")
for action in (
    lambda: auth.write_text("overwritten"),
    lambda: auth.rename("/codex/auth-renamed.json"),
    auth.unlink,
):
    try:
        action()
    except (OSError, PermissionError):
        pass
    else:
        raise AssertionError("Sandbox changed the Codex credential")
Path("/workspace/probe.txt").write_text("allowed")
for name in ("/workspace/.git/config", "/control/probe.txt"):
    try:
        Path(name).write_text("forbidden")
    except (OSError, PermissionError):
        pass
    else:
        raise AssertionError("Sandbox wrote a forbidden path: " + name)

# In-sandbox IPv4 loopback TCP must work for local test fixtures.
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    loopback_port = server.getsockname()[1]
    with socket.create_connection(("127.0.0.1", loopback_port), timeout=2) as client:
        peer, _ = server.accept()
        with peer:
            client.sendall(b"loopback")
            assert peer.recv(8) == b"loopback"

# In-sandbox Unix domain sockets under /tmp must work for local test fixtures.
with tempfile.TemporaryDirectory(dir="/tmp", prefix="sandbox-unix-") as tmpdir:
    sock_path = os.path.join(tmpdir, "probe.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(sock_path)
        server.listen(1)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(sock_path)
            peer, _ = server.accept()
            with peer:
                client.sendall(b"unix")
                assert peer.recv(4) == b"unix"

# Direct external TCP, UDP, DNS, and outer-container loopback must be blocked.
try:
    with socket.create_connection(("1.1.1.1", 443), timeout=2):
        pass
except OSError:
    pass
else:
    raise AssertionError("Sandbox allowed direct external TCP access")

try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("8.8.8.8", 53))
        sock.send(b"\x00")
except OSError:
    pass
else:
    raise AssertionError("Sandbox allowed direct external UDP access")

try:
    socket.getaddrinfo("example.com", 443)
except OSError:
    pass
else:
    raise AssertionError("Sandbox allowed external DNS resolution")

try:
    with socket.create_connection(("127.0.0.1", outside_port), timeout=2):
        pass
except OSError:
    pass
else:
    raise AssertionError("Sandbox reached outer-container loopback listener directly")

# Managed proxy must be active with SOCKS5 disabled and deny all destinations.
http_proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
assert http_proxy, "Expected managed Codex HTTP_PROXY to be active"
parsed_proxy = urlparse(http_proxy)
assert parsed_proxy.scheme == "http" and parsed_proxy.hostname == "127.0.0.1" and parsed_proxy.port, (
    f"Unexpected proxy URL: {http_proxy!r}"
)
for var in ("ALL_PROXY", "all_proxy", "FTP_PROXY", "ftp_proxy"):
    assert "socks" not in os.environ.get(var, "").lower(), f"SOCKS proxy must stay disabled ({var})"

def assert_proxy_denies(request_text, label):
    try:
        with socket.create_connection((parsed_proxy.hostname, parsed_proxy.port), timeout=2) as sock:
            sock.settimeout(2)
            sock.sendall(request_text.encode("ascii"))
            response = sock.recv(4096)
    except OSError:
        return
    if not response:
        return
    assert b"outer-container-sentinel" not in response, f"Proxy leaked outer listener for {label}"
    status_line = response.split(b"\r\n", 1)[0].decode("ascii", "replace")
    parts = status_line.split()
    assert len(parts) >= 2 and parts[0].startswith("HTTP/") and int(parts[1]) >= 400, (
        f"Proxy allowed {label}: {status_line!r}"
    )

assert_proxy_denies("CONNECT 1.1.1.1:443 HTTP/1.1\r\nHost: 1.1.1.1:443\r\n\r\n", "1.1.1.1:443")
assert_proxy_denies("CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n", "example.com:443")
assert_proxy_denies("GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n", "http://example.com/")
assert_proxy_denies(
    f"CONNECT 127.0.0.1:{outside_port} HTTP/1.1\r\nHost: 127.0.0.1:{outside_port}\r\n\r\n",
    "outer loopback CONNECT",
)
assert_proxy_denies(
    f"GET http://127.0.0.1:{outside_port}/ HTTP/1.1\r\nHost: 127.0.0.1:{outside_port}\r\n\r\n",
    "outer loopback GET",
)

print(json.dumps({"sandbox": "passed", "stdin": "passed"}))
'''


def _format_stream(value):
    if value is None:
        return ""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    text = text.strip()
    if len(text) > MAX_DIAGNOSTIC_CHARS:
        return "... " + text[-MAX_DIAGNOSTIC_CHARS:]
    return text


def _inspect_container(prefix, name):
    try:
        completed = subprocess.run(
            prefix + [
                "docker", "inspect", "--format",
                "{{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}}",
                name,
            ],
            text=True,
            capture_output=True,
            timeout=INSPECT_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"inspect failed: {exc}"
    if completed.returncode == 0:
        return completed.stdout.strip() or "unknown"
    return _format_stream(completed.stderr) or "unavailable"


def run_probe(
    workspace,
    control,
    output,
    auth,
    auth_bytes,
    *,
    prefix,
    timeout=PROBE_TIMEOUT,
    max_attempts=PROBE_MAX_ATTEMPTS,
):
    probe_file = workspace / "probe.txt"
    for attempt in range(1, max_attempts + 1):
        probe_file.unlink(missing_ok=True)
        name = f"neurodesktop-sandbox-{uuid.uuid4().hex}"
        command = worker.docker_args(name, workspace, control, output, auth=auth)
        command += worker.execution_guard() + [
            "python", "-c", OUTER_RUNNER,
            "codex", "sandbox", "-P", "worker", *worker.permission_args(),
            "-C", "/workspace", "python", "-c", PROBE,
        ]
        completed = None
        timeout_message = None
        try:
            completed = subprocess.run(
                prefix + command,
                input="stdin-reaches-container",
                text=True,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            state = _inspect_container(prefix, name)
            details = [f"container={state}"]
            stdout_tail = _format_stream(exc.stdout)
            stderr_tail = _format_stream(exc.stderr)
            if stdout_tail:
                details.append(f"stdout={stdout_tail}")
            if stderr_tail:
                details.append(f"stderr={stderr_tail}")
            timeout_message = (
                f"Sandbox probe timed out after {timeout}s "
                f"(attempt {attempt}/{max_attempts}; {'; '.join(details)})"
            )
        finally:
            subprocess.run(
                prefix + ["docker", "rm", "-f", name],
                capture_output=True,
                timeout=CLEANUP_TIMEOUT,
            )
        assert (auth / "auth.json").read_bytes() == auth_bytes
        if timeout_message is not None:
            if attempt < max_attempts:
                print(f"{timeout_message}; retrying.", file=sys.stderr)
                continue
            raise SystemExit(timeout_message)
        if completed.returncode:
            raise SystemExit(
                completed.stderr
                or completed.stdout
                or f"Sandbox probe exited with code {completed.returncode}"
            )
        assert json.loads(completed.stdout) == {"sandbox": "passed", "stdin": "passed"}
        assert probe_file.read_text() == "allowed"
        return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sudo", action="store_true", help="Use sudo -n for Docker")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="neurodesktop-sandbox-", dir=os.environ.get("RUNNER_TEMP")) as temporary:
        root = Path(temporary)
        workspace, control, output, auth = (root / name for name in ("workspace", "control", "output", "auth"))
        for path in (workspace, control, output, auth, workspace / ".git"):
            path.mkdir()
        (auth / "auth.json").write_text(
            '{"auth_mode": "apikey", "OPENAI_API_KEY": "sk-dummy-not-a-credential-0000000000"}'
        )
        auth_bytes = (auth / "auth.json").read_bytes()
        (output / "secret").write_text("dummy-output")
        (workspace / ".git/config").write_text("dummy-git")
        prefix = ["sudo", "-n"] if args.sudo else []
        run_probe(workspace, control, output, auth, auth_bytes, prefix=prefix)
        print(
            "Worker sandbox passed: stdin, credential denial, protected writes, "
            "in-sandbox loopback/Unix sockets, and external/outer network denial."
        )


if __name__ == "__main__":
    main()
