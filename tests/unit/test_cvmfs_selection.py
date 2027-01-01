"""Tests for cvmfs_server_select.sh: throughput-ranked CVMFS server selection.

The script is exercised against local mock HTTP servers that serve a fake
CVMFS repository layout with a compressed SQLite catalog and data chunks, so
these tests need no network access and no root privileges.
"""

import functools
import hashlib
import json
import math
import shutil
import sys
import sqlite3
import zlib
import http.server
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

from testlib import repo_path, reserved_tcp_ports, resolve_source


REPO = "neurodesk.ardc.edu.au"
CHUNKS = [zlib.compress(os.urandom(size)) for size in (256 * 1024, 512 * 1024)]


def _script_path():
    return str(
        resolve_source(
            "/opt/neurodesktop/cvmfs_server_select.sh",
            "config/jupyter/cvmfs_server_select.sh",
        )
    )


def _build_mock_repo(root: Path):
    repo_dir = root / "cvmfs" / REPO
    repo_dir.mkdir(parents=True)
    db_path = root / "catalog.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE chunks (hash BLOB, size INTEGER)")
        db.execute("CREATE TABLE nested_catalogs (path TEXT, sha1 TEXT, size INTEGER)")
        for chunk in CHUNKS:
            digest = hashlib.sha1(chunk).hexdigest()
            db.execute("INSERT INTO chunks VALUES (?, ?)",
                       (bytes.fromhex(digest), len(zlib.decompress(chunk))))
            target = repo_dir / "data" / digest[:2] / (digest[2:] + "P")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(chunk)
    catalog = zlib.compress(db_path.read_bytes())
    digest = hashlib.sha1(catalog).hexdigest()
    target = repo_dir / "data" / digest[:2] / (digest[2:] + "C")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(catalog)
    (repo_dir / ".cvmfspublished").write_text(f"C{digest}\nS42\n")



class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def mock_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("mock_cvmfs_repo")
    _build_mock_repo(root)
    return root


def _start_server(root: Path, handler_cls):
    handler = functools.partial(handler_cls, directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture(scope="module")
def fast_server(mock_repo):
    server, base = _start_server(mock_repo, _QuietHandler)
    yield base
    server.shutdown()


@pytest.fixture(scope="module")
def second_server(mock_repo):
    server, base = _start_server(mock_repo, _QuietHandler)
    yield base
    server.shutdown()


@pytest.fixture()
def dead_server_url():
    """A URL that refuses connections (bound but never listening)."""
    with reserved_tcp_ports(1) as (sock,):
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"


def run_select(tmp_path, host_pool, extra_env=None, args=()):
    env = os.environ.copy()
    env.pop("NEURODESKTOP_CVMFS_SELECTION_TTL_SECONDS", None)
    env.update(
        {
            "NEURODESKTOP_CVMFS_HOST_POOL": host_pool,
            "NEURODESKTOP_CVMFS_TARGET_CONFIG": str(tmp_path / "repo.conf"),
            "NEURODESKTOP_CVMFS_CACHE_FILE": str(tmp_path / "selection.env"),
        }
    )
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["bash", _script_path(), *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
    )
    config = tmp_path / "repo.conf"
    return proc, (config.read_text() if config.is_file() else "")


def _configured_server_urls(config):
    server_line = next(
        line for line in config.splitlines() if line.startswith("CVMFS_SERVER_URL=")
    )
    return server_line.split('"')[1].split(";")


@pytest.fixture
def transfer_times(tmp_path, monkeypatch):
    """Set per-origin transfer seconds for real curl transfers.

    Each origin maps to (catalog/manifest, chunk) body-transfer seconds and an
    optional per-request latency before the first byte (default 1 ms).
    """
    real_curl = shutil.which("curl")
    assert real_curl is not None
    timings = tmp_path / "transfer-times.json"
    fixture_error = tmp_path / "curl-fixture-error"
    bin_dir = tmp_path / "timed-curl"
    bin_dir.mkdir()
    wrapper = bin_dir / "curl"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "from urllib.parse import urlsplit\n"
        "def report_error(kind, error, traceback):\n"
        f"    Path({str(fixture_error)!r}).write_text(f'{{kind.__name__}}: {{error}}')\n"
        "    sys.__excepthook__(kind, error, traceback)\n"
        "sys.excepthook = report_error\n"
        f"result = subprocess.run([{real_curl!r}, *sys.argv[1:]], capture_output=True)\n"
        "sys.stderr.buffer.write(result.stderr)\n"
        "if result.returncode:\n"
        "    sys.stdout.buffer.write(result.stdout)\n"
        "    sys.exit(result.returncode)\n"
        "status, elapsed, address, _, _ = result.stdout.decode().split()\n"
        "url = urlsplit(sys.argv[-1])\n"
        f"timings = json.loads(Path({str(timings)!r}).read_text())\n"
        "origin = f'{url.scheme}://{url.netloc}'\n"
        "catalog, chunk, *latency = timings[origin]\n"
        "latency = latency[0] if latency else 0.001\n"
        "body = chunk if url.path.endswith('P') else catalog\n"
        "print(status, latency + body, address, 0, latency, end='')\n"
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    def set_times(per_host):
        for durations in per_host.values():
            assert len(durations) in (2, 3), "Supply catalog, chunk and optional latency times"
            assert all(
                type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0
                for seconds in durations
            ), "Transfer times must be finite positive numbers"
        timings.write_text(json.dumps(per_host))

    yield set_times
    assert not fixture_error.exists(), fixture_error.read_text()


def test_root_cache_write_restores_notebook_home_ownership(tmp_path, monkeypatch):
    """Descriptor-based cache writes fchown newly created dirs/file without following symlinks."""
    from testlib import load_source_module

    module = load_source_module(
        "cvmfs_server_select",
        "/opt/neurodesktop/cvmfs_server_select.py",
        "config/jupyter/cvmfs_server_select.py",
    )
    home = tmp_path / "home"
    home.mkdir()
    cache = home / ".cache" / "neurodesktop" / "selection.env"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NB_UID", str(os.getuid()))
    monkeypatch.setenv("NB_GID", str(os.getgid()))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    chowned = []

    def record_fchown(fd, uid, gid):
        chowned.append((os.fstat(fd).st_ino, uid, gid))

    monkeypatch.setattr(module.os, "fchown", record_fchown)
    module.atomic_write_cache(cache, 'CACHED_TIMESTAMP=1\n')
    assert cache.read_text() == 'CACHED_TIMESTAMP=1\n'
    assert {ino for ino, uid, gid in chowned if (uid, gid) == (os.getuid(), os.getgid())} == {
        (home / ".cache").stat().st_ino,
        cache.parent.stat().st_ino,
        cache.stat().st_ino,
    }


@pytest.mark.parametrize("link_rel", [".cache", ".cache/neurodesktop", ".cache/neurodesktop/selection.env"])
def test_root_cache_operations_refuse_home_symlinks(tmp_path, monkeypatch, link_rel):
    """Symlinks inside HOME must never cause root fchown, writes, reads, or unlinks outside HOME."""
    from testlib import load_source_module

    module = load_source_module(
        "cvmfs_server_select",
        "/opt/neurodesktop/cvmfs_server_select.py",
        "config/jupyter/cvmfs_server_select.py",
    )
    home = tmp_path / "home"
    home.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "sentinel"
    outside_file.write_text("untouched")

    target_link = home / link_rel
    target_link.parent.mkdir(parents=True, exist_ok=True)
    if link_rel.endswith(".env"):
        target_link.symlink_to(outside_file)
    else:
        target_link.symlink_to(outside_dir, target_is_directory=True)

    cache = home / ".cache" / "neurodesktop" / "selection.env"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NB_UID", str(os.getuid()))
    monkeypatch.setenv("NB_GID", str(os.getgid()))
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    chowned = []
    monkeypatch.setattr(module.os, "fchown", lambda fd, uid, gid: chowned.append(os.fstat(fd).st_ino))

    module.atomic_write_cache(cache, "CACHED_TIMESTAMP=1\n")
    module.unlink_cache(cache)
    assert module.read_cache(cache, ["http://127.0.0.1"], 86400) is None
    assert outside_file.read_text() == "untouched"
    assert not (outside_dir / "selection.env").exists()
    assert outside_dir.stat().st_ino not in chowned
    assert outside_file.stat().st_ino not in chowned


def test_ranked_config_written(tmp_path, fast_server):
    proc, config = run_select(tmp_path, fast_server)

    assert proc.returncode == 0, proc.stdout
    assert 'CVMFS_USE_GEOAPI=no' in config
    assert f"{fast_server}/cvmfs/@fqrn@" in config
    assert 'CVMFS_KEYS_DIR="/etc/cvmfs/keys/ardc.edu.au/"' in config

    cache = (tmp_path / "selection.env").read_text()
    assert "CACHED_CVMFS_SERVER_URL=" in cache
    assert "CACHED_TIMESTAMP=" in cache


@pytest.mark.parametrize(("workflow_name", "job"), [
    ("pr-image-validation.yml", "image"),
    ("build-neurodesktop.yml", "test-image"),
    ("build-neurodesktop-test.yml", "test-image"),
    ("build-neurodesktop-dev.yml", "test-image"),
])
def test_host_generates_a_verified_mount_configuration(
    tmp_path, fast_server, dead_server_url, workflow_name, job,
):
    workflow = yaml.safe_load(repo_path(f".github/workflows/{workflow_name}").read_text())
    steps = workflow["jobs"][job]["steps"]
    for step in steps:
        if "cvmfs_server_select.sh" not in step.get("run", ""):
            continue
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]], cwd=repo_path("."),
            env={**os.environ, "RUNNER_TEMP": str(tmp_path),
                 "NEURODESKTOP_CVMFS_HOST_POOL": f"{dead_server_url} {fast_server}"},
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    config = tmp_path / "neurodesk-cvmfs.conf"
    assert config.is_file(), "The test host must select verified mirrors before mounting CVMFS"
    contents = config.read_text()
    assert "CVMFS_USE_GEOAPI=no" in contents
    assert _configured_server_urls(contents) == [f"{fast_server}/cvmfs/@fqrn@"]


def test_faster_server_ranked_first(tmp_path, fast_server, second_server, transfer_times):
    transfer_times({fast_server: (0.01, 0.1), second_server: (0.1, 1.0)})
    proc, config = run_select(tmp_path, f"{second_server} {fast_server}")

    assert proc.returncode == 0, proc.stdout
    server_line = next(
        line for line in config.splitlines() if line.startswith("CVMFS_SERVER_URL=")
    )
    servers = _configured_server_urls(config)
    assert servers[0] == f"{fast_server}/cvmfs/@fqrn@", (
        f"Expected the fast server first, got: {server_line}\n{proc.stdout}"
    )
    # The slow server is still listed as a fallback.
    assert f"{second_server}/cvmfs/@fqrn@" in servers


def test_unreachable_host_excluded(tmp_path, fast_server, dead_server_url):
    proc, config = run_select(tmp_path, f"{dead_server_url} {fast_server}")

    assert proc.returncode == 0, proc.stdout
    assert f"{fast_server}/cvmfs/@fqrn@" in config
    assert dead_server_url not in config


def test_all_unreachable_writes_fallback(tmp_path, dead_server_url):
    proc, config = run_select(tmp_path, dead_server_url)

    assert proc.returncode == 1, proc.stdout
    assert "CVMFS_USE_GEOAPI=yes" in config
    server_hosts = {urlparse(url).hostname for url in _configured_server_urls(config)}
    assert {"cvmfs-frankfurt.neurodesk.org"} <= server_hosts
    # A failed probe must not poison the cache.
    assert not (tmp_path / "selection.env").is_file()


def test_cached_selection_reused(tmp_path, fast_server, transfer_times):
    transfer_times({fast_server: (0.01, 0.1)})
    proc1, config1 = run_select(tmp_path, fast_server)
    assert proc1.returncode == 0, proc1.stdout

    proc2, config2 = run_select(tmp_path, fast_server)
    assert proc2.returncode == 0, proc2.stdout
    assert "Using cached server selection" in proc2.stdout
    assert "Stage 1" not in proc2.stdout
    assert config2 == config1


def test_expired_cache_triggers_reprobe(tmp_path, fast_server, transfer_times):
    transfer_times({fast_server: (0.01, 0.1)})
    proc1, _ = run_select(tmp_path, fast_server)
    assert proc1.returncode == 0, proc1.stdout

    proc2, _ = run_select(
        tmp_path,
        fast_server,
        extra_env={"NEURODESKTOP_CVMFS_SELECTION_TTL_SECONDS": "0"},
    )
    assert proc2.returncode == 0, proc2.stdout
    assert "Stage 1" in proc2.stdout


def test_force_probe_ignores_cache(tmp_path, fast_server, transfer_times):
    transfer_times({fast_server: (0.01, 0.1)})
    proc1, _ = run_select(tmp_path, fast_server)
    assert proc1.returncode == 0, proc1.stdout

    proc2, _ = run_select(tmp_path, fast_server, args=("--force-probe",))
    assert proc2.returncode == 0, proc2.stdout
    assert "Stage 1" in proc2.stdout


def test_probes_are_cache_busted(tmp_path, mock_repo):
    """Every performance probe must carry a unique cache-busting query string
    so CDN edge caches cannot inflate the measured speed — most users hit
    repository objects cold. The one exception is a single freshness read of
    the manifest at the URL the CVMFS client itself requests."""

    class _RecordingHandler(_QuietHandler):
        requests = []

        def do_GET(self):
            _RecordingHandler.requests.append(self.path)
            super().do_GET()

    server, base = _start_server(mock_repo, _RecordingHandler)
    try:
        proc, _ = run_select(tmp_path, base)
        assert proc.returncode == 0, proc.stdout
    finally:
        server.shutdown()

    requests = _RecordingHandler.requests
    plain = [p for p in requests if "?" not in p]
    assert plain == [f"/cvmfs/{REPO}/.cvmfspublished"], requests
    requests = [p for p in requests if "?" in p]
    catalog_probes = [p for p in requests if "/data/" in p]
    manifest_probes = [p for p in requests if ".cvmfspublished" in p]

    assert len(catalog_probes) >= 2, requests
    assert len(manifest_probes) >= 2, requests
    bare = [p for p in catalog_probes + manifest_probes if "cvmfsselect=" not in p]
    assert not bare, f"Probes without cache-busting query: {bare}"
    # No two probes may reuse the same query value, or the second fetch
    # would hit the cache the first one warmed.
    queries = [p.split("cvmfsselect=")[1] for p in requests if "cvmfsselect=" in p]
    assert len(queries) == len(set(queries)), f"Reused cache-bust values: {queries}"


def test_unhealthy_cached_primary_triggers_reprobe(tmp_path, mirrors, transfer_times):
    primary, other = mirrors(42), mirrors(42)
    _speeds(transfer_times, primary, other)
    # A different pool would discard the cache before the health check runs.
    pool = f"{primary.base} {other.base}"
    proc, config = run_select(tmp_path, pool)
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config) == [primary.url(), other.url()]

    primary.fail_chunks = True
    proc, config = run_select(tmp_path, pool)
    assert proc.returncode == 0, proc.stdout
    assert "Cached primary failed its transfer check" in proc.stdout
    assert "Stage 1" in proc.stdout
    assert _configured_server_urls(config) == [other.url()]


def test_incomplete_http_200_never_beats_complete_server(tmp_path, mock_repo, second_server):
    class Truncated(_QuietHandler):
        def do_GET(self):
            if "/data/" in self.path:
                self.send_response(200)
                self.send_header("Content-Length", "1000000")
                self.end_headers()
                self.wfile.write(b"incomplete")
                self.close_connection = True
            else:
                super().do_GET()

    server, base = _start_server(mock_repo, Truncated)
    try:
        proc, config = run_select(tmp_path, f"{base} {second_server}")
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config)[0].startswith(second_server + "/")
        assert base not in config
    finally:
        server.shutdown()
        server.server_close()


def test_all_reachable_servers_get_throughput_test(tmp_path, mock_repo):
    servers = []
    seen = []
    try:
        for index in range(7):
            class Recording(_QuietHandler):
                number = index

                def do_GET(self):
                    if "/data/" in self.path:
                        seen.append(self.number)
                    super().do_GET()

            servers.append(_start_server(mock_repo, Recording))
        proc, _ = run_select(tmp_path, " ".join(base for _, base in servers))
        assert proc.returncode == 0, proc.stdout
        assert set(seen) == set(range(7)), proc.stdout
    finally:
        for server, _ in servers:
            server.shutdown()
            server.server_close()


def test_real_file_chunks_are_benchmarked(tmp_path, mock_repo):
    seen = []

    class Recording(_QuietHandler):
        def do_GET(self):
            seen.append(urlparse(self.path).path)
            super().do_GET()

    server, base = _start_server(mock_repo, Recording)
    try:
        proc, _ = run_select(tmp_path, base)
        assert proc.returncode == 0, proc.stdout
        assert len({path for path in seen if path.endswith("P")}) >= 2
    finally:
        server.shutdown()
        server.server_close()


def test_direct_aliases_do_not_occupy_multiple_slots(tmp_path, fast_server):
    alias = fast_server.replace("127.0.0.1", "localhost")
    proc, config = run_select(tmp_path, f"{fast_server} {alias}")
    assert proc.returncode == 0, proc.stdout
    assert len(_configured_server_urls(config)) == 1
    assert "duplicate destination" in proc.stdout


def test_chunk_performance_overrides_catalog_ranking(tmp_path, mock_repo, transfer_times):
    slow, slow_base = _start_server(mock_repo, _QuietHandler)
    fast, fast_base = _start_server(mock_repo, _QuietHandler)
    transfer_times({slow_base: (0.01, 1.0), fast_base: (0.1, 0.1)})
    try:
        proc, config = run_select(tmp_path, f"{slow_base} {fast_base}")
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config)[0].startswith(fast_base + "/")
    finally:
        for server in [slow, fast]:
            server.shutdown()
            server.server_close()


def test_corrupt_complete_body_excluded(tmp_path, mock_repo, fast_server):
    class Corrupt(_QuietHandler):
        def do_GET(self):
            if "/data/" in self.path:
                self.send_response(200)
                self.send_header("Content-Length", "7")
                self.end_headers()
                self.wfile.write(b"corrupt")
            else:
                super().do_GET()

    server, base = _start_server(mock_repo, Corrupt)
    try:
        proc, config = run_select(tmp_path, f"{base} {fast_server}")
        assert proc.returncode == 0, proc.stdout
        assert base not in config
    finally:
        server.shutdown()
        server.server_close()


def test_one_failed_chunk_disqualifies_finalist(tmp_path, mock_repo, second_server):
    class Intermittent(_QuietHandler):
        def do_GET(self):
            if hashlib.sha1(CHUNKS[1]).hexdigest()[2:] in self.path:
                self.send_error(503)
            else:
                super().do_GET()

    server, base = _start_server(mock_repo, Intermittent)
    try:
        proc, config = run_select(tmp_path, f"{base} {second_server}")
        assert proc.returncode == 0, proc.stdout
        assert base not in config
        assert _configured_server_urls(config)[0].startswith(second_server + "/")
    finally:
        server.shutdown()
        server.server_close()


def test_cached_primary_slowdown_triggers_reprobe(tmp_path, mock_repo, transfer_times):
    server, base = _start_server(mock_repo, _QuietHandler)
    transfer_times({base: (0.01, 0.1)})
    try:
        proc, _ = run_select(tmp_path, base)
        assert proc.returncode == 0, proc.stdout
        transfer_times({base: (0.01, 1.0)})
        proc, _ = run_select(tmp_path, base)
        assert proc.returncode == 0, proc.stdout
        assert "below half" in proc.stdout
        assert "Stage 1" in proc.stdout
    finally:
        server.shutdown()
        server.server_close()


def test_cached_fallback_chunk_failure_triggers_reprobe(
    tmp_path, mock_repo, fast_server, transfer_times,
):
    class Fallback(_QuietHandler):
        fail_chunks = False

        def do_GET(self):
            if self.fail_chunks and urlparse(self.path).path.endswith("P"):
                self.send_error(503)
            else:
                super().do_GET()

    server, base = _start_server(mock_repo, Fallback)
    try:
        transfer_times({fast_server: (0.01, 0.1), base: (0.1, 1.0)})
        pool = f"{fast_server} {base}"
        proc, config = run_select(tmp_path, pool)
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config) == [
            fast_server + "/cvmfs/@fqrn@", base + "/cvmfs/@fqrn@",
        ]
        Fallback.fail_chunks = True
        proc, config = run_select(tmp_path, pool)
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config) == [fast_server + "/cvmfs/@fqrn@"]
        assert "Cached fallback failed its transfer check" in proc.stdout
        assert "Stage 1" in proc.stdout
    finally:
        server.shutdown()
        server.server_close()


def test_legacy_cache_is_data_not_executable_shell(tmp_path, fast_server):
    marker = tmp_path / "executed"
    (tmp_path / "selection.env").write_text(
        f"touch {marker}\nCACHED_TIMESTAMP={int(time.time())}\n"
        f'CACHED_CVMFS_SERVER_URL="{fast_server}/cvmfs/@fqrn@"\n'
    )
    proc, _ = run_select(tmp_path, fast_server)
    assert proc.returncode == 0, proc.stdout
    assert "Stage 1" in proc.stdout
    assert not marker.exists()


def test_all_corrupt_objects_fall_back_without_cache(tmp_path, mock_repo):
    class Broken(_QuietHandler):
        def do_GET(self):
            if "/data/" in self.path:
                self.send_error(503)
            else:
                super().do_GET()

    server, base = _start_server(mock_repo, Broken)
    try:
        proc, config = run_select(tmp_path, base)
        assert proc.returncode == 1
        assert "CVMFS_USE_GEOAPI=yes" in config
        assert not (tmp_path / "selection.env").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_cdn_virtual_hosts_remain_distinct():
    from testlib import load_source_module

    selector = load_source_module(
        "cvmfs_server_select", "/opt/neurodesktop/cvmfs_server_select.py",
        "config/jupyter/cvmfs_server_select.py",
    )
    first = {"base": "http://s1fnal-cvmfs.openhtc.io:8080", "ip": "192.0.2.1"}
    second = {"base": "http://s1osggoc-cvmfs.openhtc.io:8080", "ip": "192.0.2.1"}
    assert selector.destination(first) != selector.destination(second)


def _default_pool(tmp_path):
    stub = tmp_path / "bin" / "python3"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nprintf "%s\\0" "$@" > "$ARGS_FILE"\n')
    stub.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "NEURODESKTOP_CVMFS_HOST_POOL"}
    env.update(PATH=f"{stub.parent}:{env['PATH']}", ARGS_FILE=str(tmp_path / "args"),
               NEURODESKTOP_CVMFS_TARGET_CONFIG=str(tmp_path / "repo.conf"),
               NEURODESKTOP_CVMFS_CACHE_FILE=str(tmp_path / "selection.env"))
    subprocess.run(["bash", _script_path()], env=env, check=True, timeout=30)
    arguments = (tmp_path / "args").read_text().split("\0")
    return set(arguments[arguments.index("--host-pool") + 1].split())


def test_health_workflow_checks_the_actual_selector_pool_on_published_ports(tmp_path):
    workflow = yaml.safe_load(repo_path(".github/workflows/test-cvmfs.yml").read_text())
    monitored = workflow["jobs"]["test_cvmfs"]["strategy"]["matrix"]["cvmfs-servers"]
    pool = _default_pool(tmp_path)
    assert {f"http://{server}" for server in monitored} == pool

    # A matching typo in the selector and matrix would still satisfy parity.
    # FNAL must be probed directly as well as through its CDN.
    for host, port in {
        "cvmfs-stratum-one.ihep.ac.cn": 8000,
        "s1bnl-cvmfs.openhtc.io": 8080,
        "cvmfs-s1fnal.opensciencegrid.org": 8000,
        "s1fnal-cvmfs.openhtc.io": 8080,
    }.items():
        assert {url for url in pool if urlparse(url).hostname == host} == {f"http://{host}:{port}"}


def test_default_pool_selects_toronto_when_its_network_path_is_faster(
    tmp_path, fast_server, second_server, transfer_times, monkeypatch,
):
    toronto = "http://cvmfs-toronto.neurodesk.org"
    jetstream = "http://cvmfs-jetstream.neurodesk.org"
    hosts = sorted(_default_pool(tmp_path))
    assert toronto in hosts
    transfer_times({fast_server: (0.01, 0.18, 0.005),
                    second_server: (0.01, 0.02, 0.15)})
    selector = _selector("cvmfs_toronto_selection")
    fetch = selector.Benchmark.fetch
    routes = {toronto: (fast_server, "192.0.2.1"),
              jetstream: (second_server, "192.0.2.2")}

    def local_fetch(self, base, path, **kwargs):
        if base not in routes:
            return None
        target, address = routes[base]
        result = fetch(self, target, path, **kwargs)
        if result:
            result["ip"] = address
        return result

    monkeypatch.setattr(selector.Benchmark, "fetch", local_fetch)
    monkeypatch.setattr(selector, "is_canonical", lambda base, timeout: True)
    selected = selector.select(selector.Benchmark(), hosts)
    assert selected["bases"] == [toronto, jetstream]


def test_faster_cached_challenger_triggers_ranking(tmp_path, mock_repo, transfer_times):
    first, first_base = _start_server(mock_repo, _QuietHandler)
    second, second_base = _start_server(mock_repo, _QuietHandler)
    transfer_times({first_base: (0.01, 0.1), second_base: (0.1, 1.0)})
    try:
        pool = f"{first_base} {second_base}"
        proc, config = run_select(tmp_path, pool)
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config)[0].startswith(first_base + "/")
        transfer_times({first_base: (0.01, 0.1), second_base: (0.01, 0.01)})
        proc, config = run_select(tmp_path, pool)
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config)[0].startswith(second_base + "/")
        assert "Cached fallback is over 20% faster" in proc.stdout
    finally:
        for server in [first, second]:
            server.shutdown()
            server.server_close()


def test_one_day_default_expires_previous_days_ranking(tmp_path, fast_server, transfer_times):
    transfer_times({fast_server: (0.01, 0.1)})
    proc, _ = run_select(tmp_path, fast_server)
    assert proc.returncode == 0, proc.stdout
    cache = tmp_path / "selection.env"
    lines = cache.read_text().splitlines()
    cache.write_text("\n".join(
        f"CACHED_TIMESTAMP={int(time.time()) - 36 * 3600}" if line.startswith("CACHED_TIMESTAMP=")
        else line for line in lines
    ) + "\n")
    proc, _ = run_select(tmp_path, fast_server)
    assert proc.returncode == 0, proc.stdout
    assert "Stage 1" in proc.stdout


def test_catalog_only_repository_can_still_be_ranked(tmp_path):
    _build_mock_repo(tmp_path / "repo")
    db_path = tmp_path / "repo/catalog.db"
    with sqlite3.connect(db_path) as db:
        db.execute("DELETE FROM chunks")
    catalog = zlib.compress(db_path.read_bytes())
    digest = hashlib.sha1(catalog).hexdigest()
    repo = tmp_path / "repo/cvmfs" / REPO
    target = repo / "data" / digest[:2] / (digest[2:] + "C")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(catalog)
    (repo / ".cvmfspublished").write_text(f"C{digest}\nS43\n")
    server, base = _start_server(tmp_path / "repo", _QuietHandler)
    try:
        proc, config = run_select(tmp_path, base)
        assert proc.returncode == 0, proc.stdout
        assert "supplementing" in proc.stdout
        assert _configured_server_urls(config)[0].startswith(base + "/")
    finally:
        server.shutdown()
        server.server_close()


def test_failed_finalists_are_replaced_by_remaining_measured_mirrors(
    tmp_path, mock_repo, transfer_times,
):
    class BrokenChunks(_QuietHandler):
        def do_GET(self):
            if urlparse(self.path).path.endswith("P"):
                self.send_error(503)
            else:
                super().do_GET()

    servers = [_start_server(mock_repo, BrokenChunks) for _ in range(5)]
    servers.append(_start_server(mock_repo, _QuietHandler))
    transfer_times({
        **{base: (0.01, 0.1) for _, base in servers[:-1]},
        servers[-1][1]: (0.1, 0.1),
    })
    try:
        proc, config = run_select(tmp_path, " ".join(base for _, base in servers))
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config) == [servers[-1][1] + "/cvmfs/@fqrn@"]
    finally:
        for server, _ in servers:
            server.shutdown()
            server.server_close()


def test_untrusted_higher_revision_cannot_exclude_healthy_mirrors(tmp_path, mock_repo, fast_server):
    other = tmp_path / "other"
    _build_mock_repo(other)
    manifest = other / "cvmfs" / REPO / ".cvmfspublished"
    manifest.write_text(manifest.read_text().replace("S42", "S999999"))
    # Give the untrusted candidate a different, self-consistent catalog.
    db_path = other / "catalog.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE unrelated (value TEXT)")
    data = zlib.compress(db_path.read_bytes())
    digest = hashlib.sha1(data).hexdigest()
    obj = other / "cvmfs" / REPO / "data" / digest[:2] / (digest[2:] + "C")
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(data)
    manifest.write_text(f"C{digest}\nS999999\n")
    server, base = _start_server(other, _QuietHandler)
    try:
        proc, config = run_select(tmp_path, f"{base} {fast_server}")
        assert proc.returncode == 0, proc.stdout
        assert fast_server + "/cvmfs/@fqrn@" in _configured_server_urls(config)
    finally:
        server.shutdown()
        server.server_close()


def test_catalog_parser_runs_in_isolated_child(tmp_path, mock_repo, monkeypatch):
    from testlib import load_source_module

    selector = load_source_module(
        "cvmfs_isolated_catalog", "/opt/neurodesktop/cvmfs_server_select.py",
        "config/jupyter/cvmfs_server_select.py",
    )
    catalog = next((mock_repo / "cvmfs" / REPO / "data").glob("*/*C"))
    called = []
    original_run = subprocess.run

    def record_run(*args, **kwargs):
        called.append(kwargs)
        return original_run(*args, **kwargs)

    def forbidden_parent_parser(*args):
        raise AssertionError("remote SQLite was opened in the startup process")

    monkeypatch.setenv("CVMFS_TEST_SENTINEL", "not-for-the-catalog-worker")
    monkeypatch.setattr(selector, "catalog_samples", forbidden_parent_parser)
    monkeypatch.setattr(selector.subprocess, "run", record_run)
    samples, nested = selector.inspect_catalog(catalog.read_bytes())
    assert len(samples) == 2
    assert nested == []
    assert "CVMFS_TEST_SENTINEL" not in called[0]["env"]
    assert called[0]["cwd"] == "/"
    if os.geteuid() == 0:
        assert called[0]["user"] != 0
        assert called[0]["group"] != 0
        assert called[0]["extra_groups"] == []


@pytest.mark.parametrize("large_size", [256 * 1024, 7 * 1024 * 1024])
def test_catalog_samples_include_extremes_beyond_first_256(tmp_path, large_size):
    from testlib import load_source_module

    selector = load_source_module(
        "cvmfs_catalog_extremes", "/opt/neurodesktop/cvmfs_server_select.py",
        "config/jupyter/cvmfs_server_select.py",
    )
    catalog = tmp_path / "catalog.db"
    smallest = (0).to_bytes(20, "big")
    largest = (257).to_bytes(20, "big")
    with sqlite3.connect(catalog) as db:
        db.execute("CREATE TABLE chunks (hash BLOB, size INTEGER)")
        db.execute("CREATE TABLE nested_catalogs (path TEXT, sha1 TEXT)")
        db.executemany("INSERT INTO chunks VALUES (?, ?)",
                       [(index.to_bytes(20, "big"), 256 * 1024) for index in range(257)])
        db.execute("INSERT INTO chunks VALUES (?, ?)", (largest, large_size))

    samples, nested = selector.inspect_catalog(zlib.compress(catalog.read_bytes()))
    assert samples == [
        {"hash": smallest.hex(), "suffix": "P"},
        {"hash": largest.hex(), "suffix": "P"},
    ]
    assert nested == []


def test_catalog_worker_refuses_root(monkeypatch):
    from testlib import load_source_module

    selector = load_source_module(
        "cvmfs_root_catalog_guard", "/opt/neurodesktop/cvmfs_server_select.py",
        "config/jupyter/cvmfs_server_select.py",
    )
    monkeypatch.setattr(selector.os, "geteuid", lambda: 0)
    assert selector.catalog_worker() == 1


def _selector(name):
    from testlib import load_source_module

    return load_source_module(
        name, "/opt/neurodesktop/cvmfs_server_select.py",
        "config/jupyter/cvmfs_server_select.py",
    )


def test_request_latency_outweighs_a_small_bulk_advantage(tmp_path, mock_repo, transfer_times):
    """Metadata-heavy work (module listing) is bound by per-request latency.

    The distant mirror transfers each large object slightly faster end to end,
    which a throughput-only ranking rewards, but every one of the many small
    requests a session makes costs it 150 ms instead of 5 ms.
    """
    distant, distant_base = _start_server(mock_repo, _QuietHandler)
    near, near_base = _start_server(mock_repo, _QuietHandler)
    transfer_times({distant_base: (0.01, 0.02, 0.15), near_base: (0.01, 0.18, 0.005)})
    try:
        proc, config = run_select(tmp_path, f"{distant_base} {near_base}")
        assert proc.returncode == 0, proc.stdout
        assert _configured_server_urls(config) == [
            near_base + "/cvmfs/@fqrn@", distant_base + "/cvmfs/@fqrn@",
        ], proc.stdout
        assert "ms/request" in proc.stdout
    finally:
        for server in [distant, near]:
            server.shutdown()
            server.server_close()


def test_finalists_get_repeated_cache_busted_latency_samples(tmp_path, mock_repo):
    seen = []

    class Recording(_QuietHandler):
        def do_GET(self):
            seen.append(self.path)
            super().do_GET()

    server, base = _start_server(mock_repo, Recording)
    try:
        proc, _ = run_select(tmp_path, base)
        assert proc.returncode == 0, proc.stdout
    finally:
        server.shutdown()
        server.server_close()
    selector = _selector("cvmfs_latency_samples")
    manifests = [path for path in seen if ".cvmfspublished" in path and "?" in path]
    # Two Stage 1 probes, then repeated Stage 3 latency samples.
    assert len(manifests) == 2 + selector.LATENCY_PROBES
    assert all("cvmfsselect=" in path for path in manifests)


def test_geo_alias_never_displaces_its_concrete_host(monkeypatch):
    """A CNAME alias may resolve elsewhere at mount time, duplicating an entry."""
    selector = _selector("cvmfs_alias_preference")
    targets = {
        "cvmfs.neurodesk.org": "cvmfs-jetstream.neurodesk.org",
        "cvmfs-geoproximity.neurodesk.org": "cvmfs-jetstream.neurodesk.org",
        "cvmfs-jetstream.neurodesk.org": "cvmfs-jetstream.neurodesk.org",
    }
    monkeypatch.setattr(selector.socket, "gethostbyname_ex",
                        lambda host: (targets[host] + ".", [], ["192.0.2.7"]))
    rows = [
        {"base": f"http://{host}", "ip": "192.0.2.7", "latency": latency,
         "canonical": selector.is_canonical(f"http://{host}")}
        for host, latency in [("cvmfs.neurodesk.org", 0.01),
                              ("cvmfs-geoproximity.neurodesk.org", 0.02),
                              ("cvmfs-jetstream.neurodesk.org", 0.05)]
    ]
    assert [row["base"] for row in selector.distinct_destinations(rows)] == [
        "http://cvmfs-jetstream.neurodesk.org",
    ]


def test_unresolvable_names_are_not_treated_as_aliases(monkeypatch):
    selector = _selector("cvmfs_alias_lookup_failure")

    def fail(host):
        raise socket.gaierror("no answer")

    monkeypatch.setattr(selector.socket, "gethostbyname_ex", fail)
    assert selector.is_canonical("http://cvmfs-sydney.neurodesk.org")


def test_stalled_alias_lookup_cannot_hold_up_selection(monkeypatch):
    selector = _selector("cvmfs_alias_lookup_stall")
    release = threading.Event()

    def stalled_lookup(host):
        release.wait(timeout=5)
        return host, [], []

    monkeypatch.setattr(selector.socket, "gethostbyname_ex", stalled_lookup)
    started = time.monotonic()
    try:
        assert selector.is_canonical("http://cvmfs-sydney.neurodesk.org", timeout=0.2)
        assert time.monotonic() - started < 2
    finally:
        release.set()


def test_static_fallback_lists_distinct_hosts_in_sync_with_the_image_default():
    # The installed repository config is regenerated at startup, so compare
    # the checkout's static default rather than whatever the selector wrote.
    script = repo_path("config/jupyter/cvmfs_server_select.sh").read_text()
    fallback = next(line for line in script.splitlines()
                    if line.startswith("FALLBACK_SERVER_URL="))
    static = repo_path("config/cvmfs/neurodesk.ardc.edu.au.conf").read_text()
    urls = fallback.split('"')[1].split(";")
    assert urls == _configured_server_urls(static)
    hosts = [urlparse(url).hostname for url in urls]
    assert hosts.count("cvmfs-toronto.neurodesk.org") == 1
    assert len(hosts) == len(set(hosts))
    # Geo-DNS aliases resolve to whichever host DNS picks, which can be
    # another entry in this list; failover would then retry the same server.
    assert not {"cvmfs.neurodesk.org", "cvmfs-geoproximity.neurodesk.org"} & set(hosts)


# Freshness ranking. Each server below shares the mock repository's objects but
# serves its own manifest and optional `.cvmfs_last_snapshot`, so revisions and
# times can differ between mirrors while every data check still succeeds.

HOUR = 3600


def _catalog_digest(mock_repo):
    return (mock_repo / "cvmfs" / REPO / ".cvmfspublished").read_text().split()[0][1:]


def _snapshot_text(seconds_ago):
    stamp = time.gmtime(time.time() - seconds_ago)
    return time.strftime("%a %b %e %H:%M:%S UTC %Y", stamp).encode() + b"\n"


class _Mirror:
    """A local mirror whose manifest, snapshot date and chunks are adjustable.

    ``plain`` overrides the manifest served at the URL without a query string,
    which is what the CVMFS client requests through a CDN edge.
    """

    def __init__(self, mock_repo, revision, published=None, *, snapshot=None):
        self.digest = _catalog_digest(mock_repo)
        self.requests = []
        self.fail_chunks = False
        self.stall_snapshot = 0
        self.plain = None
        self.set(revision, published, snapshot=snapshot)
        mirror = self

        class Handler(_QuietHandler):
            def do_GET(self):
                url = urlparse(self.path)
                name = url.path.rsplit("/", 1)[-1]
                mirror.requests.append(self.path)
                if name == ".cvmfspublished":
                    body = mirror.manifest if url.query or mirror.plain is None else mirror.plain
                elif name == ".cvmfs_last_snapshot":
                    time.sleep(mirror.stall_snapshot)
                    body = mirror.snapshot
                elif mirror.fail_chunks and url.path.endswith("P"):
                    body = None
                else:
                    return super().do_GET()
                if body is None:
                    self.send_error(404 if name.startswith(".") else 503)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server, self.base = _start_server(mock_repo, Handler)

    def manifest_text(self, revision, published):
        if isinstance(published, (int, float)):
            published = f"T{int(time.time() - published)}\n"
        return f"C{self.digest}\nS{revision}\n{published or ''}".encode()

    def set(self, revision, published=None, *, snapshot=None):
        """``published`` is seconds ago or a literal T line; ``snapshot`` likewise."""
        self.manifest = self.manifest_text(revision, published)
        self.snapshot = (_snapshot_text(snapshot) if isinstance(snapshot, (int, float))
                         else snapshot)

    def url(self):
        return f"{self.base}/cvmfs/@fqrn@"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def mirrors(mock_repo):
    started = []

    def start(*args, **kwargs):
        mirror = _Mirror(mock_repo, *args, **kwargs)
        started.append(mirror)
        return mirror

    yield start
    for mirror in started:
        mirror.close()


def _speeds(transfer_times, *ranked):
    """Make the mirrors' measured speed follow the given order, fastest first."""
    transfer_times({m.base: (0.01, 0.05 * (index + 1)) for index, m in enumerate(ranked)})


def test_catalog_screening_overlaps_but_finalists_are_measured_alone(mirrors, monkeypatch):
    selector = _selector("cvmfs_concurrent_screen")
    benchmark = selector.Benchmark()
    hosts = [mirrors(42).base for _ in range(4)]
    sample = benchmark.sample
    measure = benchmark.measure
    rendezvous = threading.Barrier(len(hosts), timeout=5)
    screening = []
    measuring = threading.Lock()

    def catalog(base, obj):
        # The first catalog supplies the common sample hashes before screening.
        screening.append(base)
        if len(screening) > 1:
            rendezvous.wait()
        return sample(base, obj)

    def finalist(base, objects):
        assert measuring.acquire(blocking=False)
        try:
            return measure(base, objects)
        finally:
            measuring.release()

    monkeypatch.setattr(benchmark, "sample", catalog)
    monkeypatch.setattr(benchmark, "measure", finalist)
    selected = selector.select(benchmark, hosts)
    assert sorted(screening[1:]) == sorted(hosts)
    assert sorted(selected["bases"]) == sorted(hosts)


def test_cached_primary_probe_overlaps_plain_manifest_reads(mirrors, monkeypatch, transfer_times):
    selector = _selector("cvmfs_concurrent_cache")
    benchmark = selector.Benchmark()
    servers = [mirrors(42) for _ in range(2)]
    _speeds(transfer_times, *servers)
    meta = selector.select(benchmark, [server.base for server in servers])
    primary = meta["bases"][0]
    probe, view = benchmark.probe, benchmark.view
    rendezvous = threading.Barrier(2, timeout=5)

    def check_primary(base):
        rendezvous.wait()
        return probe(base)

    def plain(base):
        if base == primary:
            rendezvous.wait()
        return view(base)

    monkeypatch.setattr(benchmark, "probe", check_primary)
    monkeypatch.setattr(benchmark, "view", plain)
    assert selector.reuse_cache(benchmark, meta)


@pytest.mark.parametrize(("reference_age", "lagging_snapshot"), [
    pytest.param(9 * HOUR, None, id="reference-published-beyond-grace"),
    pytest.param(1 * HOUR, 9 * HOUR, id="lagging-snapshot-beyond-grace"),
])
def test_fast_stale_mirror_ranks_after_corroborated_current_mirrors(
    tmp_path, mirrors, transfer_times, reference_age, lagging_snapshot,
):
    stale = mirrors(42, reference_age + HOUR, snapshot=lagging_snapshot)
    current = [mirrors(43, reference_age) for _ in range(2)]
    _speeds(transfer_times, stale, *current)
    proc, config = run_select(tmp_path, " ".join(m.base for m in [stale, *current]))
    assert proc.returncode == 0, proc.stdout
    # Demoted, not excluded: the verified stale mirror stays a last fallback.
    assert _configured_server_urls(config) == [m.url() for m in [*current, stale]], proc.stdout
    assert f"{stale.base}: serves an older revision" in proc.stdout


@pytest.mark.parametrize(("published", "snapshot"), [
    pytest.param(1 * HOUR, 10 * 60, id="recent-publication-and-snapshot"),
    pytest.param(None, None, id="missing-times"),
    pytest.param("Tsoon\n", b"yesterday\n", id="malformed-times"),
    pytest.param("T99999999999999\n", b"Mon Feb 30 10:00:00 UTC 2026\n",
                 id="out-of-range-times"),
    pytest.param(-9 * HOUR, -9 * HOUR, id="future-times"),
])
def test_unproven_lag_keeps_the_fastest_mirror_first(
    tmp_path, mirrors, transfer_times, published, snapshot,
):
    lagging = mirrors(42, published, snapshot=snapshot)
    current = [mirrors(43, published) for _ in range(2)]
    _speeds(transfer_times, lagging, *current)
    proc, config = run_select(tmp_path, " ".join(m.base for m in [lagging, *current]))
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config) == [m.url() for m in [lagging, *current]], proc.stdout
    assert "older revision" not in proc.stdout
    # The snapshot date is read only from the mirror that is behind, and only
    # when the reference publication itself does not already prove the lag.
    snapshot_reads = [[p for p in m.requests if ".cvmfs_last_snapshot" in p]
                      for m in [lagging, *current]]
    assert [len(reads) for reads in snapshot_reads] == [1, 0, 0]
    assert "cvmfsselect=" in snapshot_reads[0][0]


def test_current_pool_makes_one_plain_read_per_mirror_and_no_snapshot_reads(
    tmp_path, mirrors, transfer_times,
):
    pool = [mirrors(43, 9 * HOUR) for _ in range(3)]
    _speeds(transfer_times, *pool)
    proc, config = run_select(tmp_path, " ".join(m.base for m in pool))
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config) == [m.url() for m in pool]
    for mirror in pool:
        assert [p for p in mirror.requests if "?" not in p] == [f"/cvmfs/{REPO}/.cvmfspublished"]
        assert not [p for p in mirror.requests if ".cvmfs_last_snapshot" in p]


def test_single_high_revision_claim_cannot_reorder_healthy_mirrors(
    tmp_path, mirrors, transfer_times,
):
    healthy = [mirrors(42, 20 * HOUR) for _ in range(2)]
    forged = mirrors(999999, 9 * HOUR)
    _speeds(transfer_times, *healthy, forged)
    proc, config = run_select(tmp_path, " ".join(m.base for m in [forged, *healthy]))
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config) == [m.url() for m in [*healthy, forged]], proc.stdout
    assert "older revision" not in proc.stdout


def test_incoherent_newest_revision_sets_no_reference(tmp_path, mirrors, transfer_times):
    lagging = mirrors(42, 20 * HOUR)
    current = [mirrors(43, 9 * HOUR) for _ in range(2)]
    conflicting = mirrors(43, 9 * HOUR)
    conflicting.manifest = conflicting.manifest.replace(conflicting.digest.encode(), b"0" * 40)
    _speeds(transfer_times, lagging, *current, conflicting)
    proc, config = run_select(
        tmp_path, " ".join(m.base for m in [lagging, *current, conflicting]))
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config)[0] == lagging.url(), proc.stdout
    assert "older revision" not in proc.stdout


def test_direct_alias_cannot_corroborate_its_own_destination(
    tmp_path, mirrors, transfer_times,
):
    lagging = mirrors(42, 20 * HOUR)
    current = mirrors(43, 9 * HOUR)
    alias = current.base.replace("127.0.0.1", "localhost")
    transfer_times({lagging.base: (0.01, 0.05), current.base: (0.01, 0.1),
                    alias: (0.01, 0.1)})
    proc, config = run_select(tmp_path, f"{lagging.base} {current.base} {alias}")
    assert proc.returncode == 0, proc.stdout
    assert "duplicate destination" in proc.stdout
    assert _configured_server_urls(config) == [lagging.url(), current.url()], proc.stdout


@pytest.mark.parametrize("independent_peer", [False, True])
def test_cdn_alias_cannot_corroborate_its_origin(
    mirrors, transfer_times, monkeypatch, independent_peer,
):
    """A CDN hostname and the origin behind it are one witness, not two.

    Without an independent direct origin there is no reference, so the fast
    lagging mirror keeps its place. Adding one proves the demotion works.
    """
    lagging = mirrors(42, 20 * HOUR)
    origin = mirrors(43, 9 * HOUR)
    peer = mirrors(43, 9 * HOUR)
    cdn = "http://s1origin-cvmfs.openhtc.io"
    _speeds(transfer_times, lagging, origin, peer)
    selector = _selector(f"cvmfs_cdn_corroboration_{independent_peer}")
    fetch = selector.Benchmark.fetch

    def routed_fetch(self, base, path, **kwargs):
        return fetch(self, origin.base if base == cdn else base, path, **kwargs)

    monkeypatch.setattr(selector.Benchmark, "fetch", routed_fetch)
    monkeypatch.setattr(selector, "is_canonical", lambda base, timeout: True)
    hosts = [lagging.base, origin.base, cdn] + ([peer.base] if independent_peer else [])
    selected = selector.select(selector.Benchmark(), hosts)
    assert (selected["bases"][0] == lagging.base) is not independent_peer, selected
    assert lagging.base in selected["bases"]


def test_stale_mirror_fills_fallback_when_current_transfers_fail(
    tmp_path, mirrors, transfer_times,
):
    stale = mirrors(42, 20 * HOUR)
    current = [mirrors(43, 9 * HOUR) for _ in range(2)]
    for mirror in current:
        mirror.fail_chunks = True
    _speeds(transfer_times, stale, *current)
    proc, config = run_select(tmp_path, " ".join(m.base for m in [stale, *current]))
    assert proc.returncode == 0, proc.stdout
    assert f"{stale.base}: serves an older revision" in proc.stdout
    assert _configured_server_urls(config) == [stale.url()], proc.stdout


def test_client_visible_stale_manifest_is_demoted_despite_a_current_origin(
    tmp_path, mirrors, transfer_times,
):
    """A cache-busted probe reaches the origin; the client reads the edge copy."""
    edge = mirrors(43, 9 * HOUR)
    edge.plain = edge.manifest_text(42, 20 * HOUR)
    current = [mirrors(43, 9 * HOUR) for _ in range(2)]
    _speeds(transfer_times, edge, *current)
    proc, config = run_select(tmp_path, " ".join(m.base for m in [edge, *current]))
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config) == [m.url() for m in [*current, edge]], proc.stdout


def test_cached_stale_primary_triggers_reranking(tmp_path, mirrors, transfer_times):
    primary = mirrors(43, 1 * HOUR)
    others = [mirrors(43, 1 * HOUR) for _ in range(2)]
    _speeds(transfer_times, primary, *others)
    pool = " ".join(m.base for m in [primary, *others])
    proc, config = run_select(tmp_path, pool)
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config)[0] == primary.url()
    for mirror in others:
        mirror.set(44, 9 * HOUR)
    proc, config = run_select(tmp_path, pool)
    assert proc.returncode == 0, proc.stdout
    assert "Cached primary serves an outdated repository revision" in proc.stdout
    assert "Stage 1" in proc.stdout
    assert _configured_server_urls(config) == [m.url() for m in [*others, primary]], proc.stdout


def test_recovered_mirror_wins_again_after_a_forced_probe(tmp_path, mirrors, transfer_times):
    recovering = mirrors(42, 20 * HOUR)
    current = [mirrors(43, 9 * HOUR) for _ in range(2)]
    _speeds(transfer_times, recovering, *current)
    pool = " ".join(m.base for m in [recovering, *current])
    proc, config = run_select(tmp_path, pool)
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config)[-1] == recovering.url()
    recovering.set(43, 9 * HOUR)
    # Recovery waits for the next full selection rather than re-entering at once.
    proc, config = run_select(tmp_path, pool)
    assert "Using cached server selection" in proc.stdout
    assert _configured_server_urls(config)[-1] == recovering.url()
    proc, config = run_select(tmp_path, pool, args=("--force-probe",))
    assert proc.returncode == 0, proc.stdout
    assert _configured_server_urls(config)[0] == recovering.url(), proc.stdout


def test_freshness_reads_stay_within_request_timeout_and_deadline(mirrors, transfer_times):
    lagging = mirrors(42, 2 * HOUR, snapshot=9 * HOUR)
    current = [mirrors(43, 1 * HOUR) for _ in range(2)]
    lagging.stall_snapshot = 8
    _speeds(transfer_times, lagging, *current)
    selector = _selector("cvmfs_freshness_deadline")
    benchmark = selector.Benchmark()
    views = [benchmark.view(m.base) for m in [lagging, *current]]
    assert all(views)
    started = time.monotonic()
    assert selector.stale_bases(benchmark, views) == set()
    assert time.monotonic() - started < 6, "a stalled snapshot read must time out"
    benchmark.deadline = time.monotonic() - 1
    lagging.stall_snapshot = 0
    started = time.monotonic()
    assert benchmark.view(lagging.base) is None
    assert selector.stale_bases(benchmark, views) == set()
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("config_var", ["HOME", "CURL_HOME", "XDG_CONFIG_HOME"])
def test_probes_ignore_user_curl_config(tmp_path, mock_repo, config_var):
    marker = "neurodesktop-curlrc-marker"
    user_agents = []
    lock = threading.Lock()

    class _RecordingHandler(_QuietHandler):
        def do_GET(self):
            with lock:
                user_agents.append(self.headers.get("User-Agent", ""))
            super().do_GET()

    home = tmp_path / "home"
    home.mkdir()
    config_dir = home if config_var == "HOME" else tmp_path / config_var.lower()
    config_dir.mkdir(exist_ok=True)
    # curl looks for XDG_CONFIG_HOME/curlrc, but for .curlrc in the other two.
    config_name = "curlrc" if config_var == "XDG_CONFIG_HOME" else ".curlrc"
    (config_dir / config_name).write_text(f'user-agent = "{marker}"\n', encoding="utf-8")

    env = os.environ.copy()
    env.pop("CURL_HOME", None)
    env.pop("XDG_CONFIG_HOME", None)
    env.update(
        {
            "HOME": str(home),
            "NEURODESKTOP_CVMFS_TARGET_CONFIG": str(tmp_path / "repo.conf"),
            "NEURODESKTOP_CVMFS_CACHE_FILE": str(tmp_path / "selection.env"),
        }
    )
    if config_var != "HOME":
        env[config_var] = str(config_dir)

    server, base = _start_server(mock_repo, _RecordingHandler)
    try:
        env["NEURODESKTOP_CVMFS_HOST_POOL"] = base
        proc = subprocess.run(
            ["bash", _script_path()],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stdout
    finally:
        server.shutdown()
        server.server_close()

    assert user_agents
    assert all(
        ua.startswith("curl/") and marker not in ua for ua in user_agents
    ), user_agents
