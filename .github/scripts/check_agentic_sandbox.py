"""Probe the actual worker image and host LLM proxy with dummy credentials; never calls an external API."""

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid


spec = importlib.util.spec_from_file_location("worker", Path(__file__).with_name("agentic_worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

llm_proxy = worker.llm_proxy

PROBE_TIMEOUT = 120
PROBE_MAX_ATTEMPTS = 2
CLEANUP_TIMEOUT = 30
INSPECT_TIMEOUT = 10
MAX_DIAGNOSTIC_CHARS = 4000
DUMMY_API_KEY = "sk-dummy-host-only-credential-0000000000"

PROBE = r'''
import http.client
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from urllib.parse import urlparse

outside_port = int(sys.argv[1])
assert sys.stdin.read() == "stdin-reaches-container"
for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CODEX_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
    assert var not in os.environ, "Sandbox exposed forbidden environment variable: " + var
assert not Path("/output").exists(), "Agent container must not receive /output"

Path("/workspace/probe.txt").write_text("allowed")
for name in ("/workspace/.git/config", "/control/probe.txt", "/rootfs-probe.txt"):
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

# Direct external TCP, UDP, DNS, and host loopback must be blocked (--network=none).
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
    raise AssertionError("Sandbox reached host loopback listener directly")

# Host LLM proxy must forward only allowlisted endpoints and inject the host-only key.
proxy_url = os.environ["AGENTIC_PROXY_URL"]
parsed = urlparse(proxy_url)
assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port

conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
conn.request(
    "POST",
    "/v1/responses",
    body=json.dumps({"model": "probe", "input": "ping"}),
    headers={"Content-Type": "application/json", "Authorization": "Bearer container-spoof"},
)
resp = conn.getresponse()
body = json.loads(resp.read().decode())
conn.close()
assert resp.status == 200, (resp.status, body)
assert body == {"upstream": "ok", "auth_injected": True}, body

for method, target in (
    ("GET", "/v1/models"),
    ("POST", "/v1/files"),
    ("POST", "/v1/responses/../files"),
    ("CONNECT", "example.com:443"),
):
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn.request(method, target)
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status == 403, f"Proxy allowed {method} {target}: {resp.status}"

print(json.dumps({"sandbox": "passed", "stdin": "passed", "proxy": "passed"}))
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


def _start_dummy_upstream(expected_key):
    class UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            injected = self.headers.get("Authorization") == f"Bearer {expected_key}"
            payload = json.dumps({"upstream": "ok", "auth_injected": injected}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"host-loopback-sentinel")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), UpstreamHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def run_probe(
    workspace,
    control,
    output,
    proxy_dir,
    *,
    prefix,
    timeout=PROBE_TIMEOUT,
    max_attempts=PROBE_MAX_ATTEMPTS,
):
    probe_file = workspace / "probe.txt"
    upstream = _start_dummy_upstream(DUMMY_API_KEY)
    try:
        with llm_proxy.HostLLMProxy(
            proxy_dir / "llm.sock",
            "openai",
            DUMMY_API_KEY,
            upstream_host="127.0.0.1",
            upstream_port=upstream.server_port,
            use_tls=False,
            timeout=10,
        ):
            for attempt in range(1, max_attempts + 1):
                probe_file.unlink(missing_ok=True)
                name = f"neurodesktop-sandbox-{uuid.uuid4().hex}"
                command = worker.docker_args(
                    name, workspace, control, output, proxy_dir=proxy_dir
                )
                command += worker.execution_guard() + [
                    "python", "/control/llm_bridge.py",
                    "--socket", "/proxy/llm.sock",
                    "--provider", "openai",
                    "--model", "probe-model",
                    "--command", "--",
                    "python", "-c", PROBE, str(upstream.server_port),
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
                assert json.loads(completed.stdout) == {
                    "sandbox": "passed",
                    "stdin": "passed",
                    "proxy": "passed",
                }
                assert probe_file.read_text() == "allowed"
                return
    finally:
        upstream.shutdown()
        upstream.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sudo", action="store_true", help="Use sudo -n for Docker")
    args = parser.parse_args()
    repo_control = Path(__file__).resolve().parents[2] / "config" / "agentic"
    with tempfile.TemporaryDirectory(prefix="neurodesktop-sandbox-", dir=os.environ.get("RUNNER_TEMP")) as temporary:
        root = Path(temporary)
        workspace, control, output, proxy_dir = (
            root / name for name in ("workspace", "control", "output", "proxy")
        )
        for path in (workspace, control, output, proxy_dir, workspace / ".git"):
            path.mkdir()
        shutil.copyfile(repo_control / "llm_bridge.py", control / "llm_bridge.py")
        (workspace / ".git/config").write_text("dummy-git")
        prefix = ["sudo", "-n"] if args.sudo else []
        run_probe(workspace, control, output, proxy_dir, prefix=prefix)
        print(
            "Worker sandbox passed: stdin, --network=none isolation, host-only API key "
            "injection, allowlisted proxy enforcement, and in-sandbox loopback/Unix sockets."
        )


if __name__ == "__main__":
    main()
