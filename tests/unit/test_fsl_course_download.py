"""Behavioral tests for the weekly FSL course download check."""

import gzip
import io
import socket
import subprocess
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from testlib import repo_path


CHECKER = repo_path("scripts/check_fsl_course_download.sh")
WORKFLOW = repo_path(".github/workflows/test-fsl-course-download.yml")
REPORTER_WORKFLOW = repo_path(".github/workflows/report-workflow-failure.yml")
IMAGE = "fsl_course_data/intro/structural.nii.gz"


def _archive(member=IMAGE, content=None):
    content = gzip.compress(b"nifti" * 1000) if content is None else content
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo(member)
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


@pytest.fixture
def serve():
    """Serve one response from a loopback HTTP server and count the requests."""
    servers = []

    def start(body, status=200, declared_length=None):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(status)
                self.send_header("Content-Length", str(declared_length or len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}/preCourse.tar.gz", requests

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _run(url, tmp_path):
    result = subprocess.run(
        ["bash", str(CHECKER), url],
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "TMPDIR": str(tmp_path), "no_proxy": "127.0.0.1"},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert list(tmp_path.iterdir()) == [], "the check must remove its download"
    return result


def test_valid_archive_passes(serve, tmp_path):
    url, _ = serve(_archive())
    result = _run(url, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "http=200" in result.stdout
    assert "downloaded and verified" in result.stdout


def test_http_error_fails_without_a_retry(serve, tmp_path):
    url, requests = serve(b"unavailable", status=503)
    result = _run(url, tmp_path)
    assert result.returncode == 1
    assert "http=503" in result.stdout
    assert "download failed (curl status 22)" in result.stdout
    assert len(requests) == 1


def test_interrupted_transfer_fails(serve, tmp_path):
    body = _archive()
    url, _ = serve(body[:len(body) // 2], declared_length=len(body))
    result = _run(url, tmp_path)
    assert result.returncode == 1
    assert "download failed (curl status 18)" in result.stdout


def test_refused_connection_fails(tmp_path):
    # A bound socket that never listens keeps the port reserved and refuses connections.
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        result = _run(f"http://127.0.0.1:{reserved.getsockname()[1]}/preCourse.tar.gz", tmp_path)
    assert result.returncode == 1
    assert "download failed (curl status 7)" in result.stdout


@pytest.mark.parametrize(("body", "message"), [
    (_archive()[:-20], "corrupt or does not contain"),
    (b"<html>Maintenance</html>", "corrupt or does not contain"),
    (_archive(member="fsl_course_data/other.nii.gz"), "corrupt or does not contain"),
    (_archive(content=b"not gzip"), "structural.nii.gz in the FSL course archive is corrupt"),
], ids=["truncated", "html-page", "missing-image", "corrupt-image"])
def test_unusable_archive_fails(serve, tmp_path, body, message):
    url, _ = serve(body)
    result = _run(url, tmp_path)
    assert result.returncode == 1
    assert message in result.stdout


def test_workflow_is_weekly_reported_and_needs_no_secrets():
    source = WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(source)
    triggers = workflow[True]  # YAML 1.1 reads the key "on" as a boolean.
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    [schedule] = triggers["schedule"]
    assert schedule["cron"].split()[2:] == ["*", "*", "1"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in source

    reporter = yaml.safe_load(REPORTER_WORKFLOW.read_text(encoding="utf-8"))
    assert workflow["name"] in reporter[True]["workflow_run"]["workflows"]
