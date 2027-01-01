"""Tests for the startup-time fixes that run without the image.

Covers:
- ensure_ssh_keys.sh: pre-generated SSH keypairs for the Guacamole SFTP
  side-channel (valid, idempotent, safe under concurrent invocation).
- guard_ollama_host.sh: the OLLAMA_HOST guard repoints an unreachable endpoint
  at 127.0.0.1 quickly instead of letting notebook_intelligence block Jupyter
  startup on it.

ensure_rdp_backend.sh needs a real xrdp service and restore_home_defaults.sh
needs /opt/jovyan_defaults, so both live in
tests/container/test_startup_performance_fixes.py.
"""

import http.server
import os
import shlex
import subprocess
import threading
import time

import pytest

from testlib import repo_path, resolve_source

ENSURE_SSH_KEYS = resolve_source(
    "/opt/neurodesktop/ensure_ssh_keys.sh", "config/ssh/ensure_ssh_keys.sh"
)
BEFORE_NOTEBOOK = resolve_source(
    "/usr/local/bin/before-notebook.d/before_notebook.sh",
    "config/jupyter/before_notebook.sh",
)

OLLAMA_GUARD = resolve_source(
    "/opt/neurodesktop/guard_ollama_host.sh", "config/jupyter/guard_ollama_host.sh"
)


@pytest.mark.parametrize("existing_mhz,mount_status", [(True, 0), (False, 0), (False, 1)])
def test_cpuinfo_workaround_is_root_startup_and_best_effort(tmp_path, existing_mhz, mount_status):
    script = resolve_source("/opt/neurodesktop/prepare_cpuinfo.sh",
                            "config/jupyter/prepare_cpuinfo.sh").read_text()
    cpuinfo = tmp_path / "cpuinfo"
    contents = "processor : 0\n" + ("cpu MHz : 2000\n" if existing_mhz else "") + "\n"
    cpuinfo.write_text(contents)
    runtime = tmp_path / "runtime"
    mounted = tmp_path / "mounted"
    mount_sources = tmp_path / "mount-sources"
    mount = tmp_path / "mount"
    mount.write_text(f'#!/bin/bash\ntest "$1" = --bind || exit 99\n'
                     f'printf "%s\\n" "$2" >> "{mount_sources}"\n'
                     f'cp "$2" "{mounted}"\n'
                     f'if [ {mount_status} -eq 0 ]; then cp "$2" "$3"; fi\n'
                     f'exit {mount_status}\n')
    mount.chmod(0o755)
    script = script.replace("cpuinfo=/proc/cpuinfo", f'cpuinfo="{cpuinfo}"')
    script = script.replace("runtime=/run/neurodesktop/cpuinfo", f'runtime="{runtime}"')
    script = script.replace("/usr/bin/mount", str(mount))
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    if existing_mhz:
        assert cpuinfo.read_text() == contents
        assert not runtime.exists()
        assert not mounted.exists()
    else:
        assert "cpu MHz         : 2245.778" in mounted.read_text()
        assert "processor : 0" in mounted.read_text()
        assert runtime.stat().st_mode & 0o777 == 0o700
        sources = mount_sources.read_text().splitlines()
        assert len(sources) == 1
        prepared = runtime / os.path.basename(sources[0])
        assert sources[0] == str(prepared)
        if mount_status:
            assert list(runtime.iterdir()) == []
            assert cpuinfo.read_text() == contents
        else:
            assert list(runtime.iterdir()) == [prepared]
            assert prepared.stat().st_mode & 0o777 == 0o644
            assert prepared.read_text() == mounted.read_text() == cpuinfo.read_text()
            repeated = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            assert repeated.returncode == 0, repeated.stderr
            assert mount_sources.read_text().splitlines() == sources
            assert list(runtime.iterdir()) == [prepared]
        assert ("[WARN]" in result.stderr) == bool(mount_status)
    startup = BEFORE_NOTEBOOK.read_text()
    assert 'if [ "$EUID" -eq 0 ]; then\n    /usr/bin/python3 -I /opt/neurodesktop/startup_security.py || exit 1\n    /bin/bash /opt/neurodesktop/prepare_cpuinfo.sh' in startup


def run_cmd(cmd, env=None, timeout=180):
    """Run a shell command with optional environment overrides."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    process = subprocess.run(
        cmd,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=merged_env,
        timeout=timeout,
    )
    return process.returncode, process.stdout.strip()


def _verified_keypairs(home):
    """Check both published halves agree, ignoring only the optional comment."""
    public_keys = {}
    for name in ("guacamole_rsa", "id_rsa"):
        path = home / ".ssh" / name
        derived = subprocess.run(
            ["ssh-keygen", "-y", "-f", path], capture_output=True, text=True,
            check=True, timeout=30,
        ).stdout.split()[:2]
        stored = path.with_suffix(".pub").read_text().split()[:2]
        assert len(derived) == 2 and stored == derived, name
        public_keys[name] = stored
    return public_keys


def test_ensure_ssh_keys_preserves_valid_keypairs_across_restarts(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path))
    subprocess.run(["bash", ENSURE_SSH_KEYS], env=env, check=True, timeout=180)
    original = _verified_keypairs(tmp_path)
    assert original["guacamole_rsa"] != original["id_rsa"]
    subprocess.run(["bash", ENSURE_SSH_KEYS], env=env, check=True, timeout=180)
    assert _verified_keypairs(tmp_path) == original


def test_ensure_ssh_keys_concurrent_invocations_produce_valid_keys(tmp_path):
    """Boot-time pre-generation may race a desktop click; flock must serialise."""
    home = tmp_path / "home"
    home.mkdir()
    env = os.environ.copy()
    env["HOME"] = str(home)

    processes = [
        subprocess.Popen(
            ["bash", str(ENSURE_SSH_KEYS)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )
        for _ in range(2)
    ]
    for process in processes:
        output, _ = process.communicate(timeout=180)
        assert process.returncode == 0, f"concurrent run failed: {output}"

    _verified_keypairs(home)


def test_ensure_ssh_keys_failed_pub_publish_is_retryable(tmp_path):
    """A failed .pub publish after a winning ln must withdraw the private key.

    Otherwise the existing-target check would skip regeneration forever and
    strand a private key without its public half, which breaks the
    authorized_keys entry guacamole.sh derives from it.
    """
    home = tmp_path / "home"
    home.mkdir()
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    fake_mv = shim_dir / "mv"
    mv_marker = tmp_path / "mv-marker"
    # The marker proves the script reached the .pub publish itself; without it
    # an earlier setup failure could satisfy the same assertions.
    fake_mv.write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$*" > "$FAKE_MV_MARKER"\n'
        "exit 1\n"
    )
    fake_mv.chmod(0o755)

    code, output = run_cmd(
        f"bash {ENSURE_SSH_KEYS}",
        env={
            "HOME": str(home),
            "PATH": f"{shim_dir}:{os.environ['PATH']}",
            "FAKE_MV_MARKER": str(mv_marker),
        },
    )
    assert code != 0, "a failed .pub publish must be reported"
    assert mv_marker.exists(), output
    assert ".pub" in mv_marker.read_text(), output
    for name in ("guacamole_rsa", "id_rsa"):
        assert not (home / ".ssh" / name).exists(), (
            f"{name} survived a failed publish and would never be regenerated"
        )

    code, output = run_cmd(f"bash {ENSURE_SSH_KEYS}", env={"HOME": str(home)})
    assert code == 0, output
    _verified_keypairs(home)


# ---------------------------------------------------------------------------
# guard_ollama_host.sh endpoint readiness
# ---------------------------------------------------------------------------


def test_ollama_guard_is_installed_and_sourced_by_startup():
    dockerfile = repo_path("Dockerfile").read_text()
    assert (
        "install -m 0755 /tmp/jupyter/guard_ollama_host.sh "
        "/opt/neurodesktop/guard_ollama_host.sh"
    ) in dockerfile
    assert "source /opt/neurodesktop/guard_ollama_host.sh" in BEFORE_NOTEBOOK.read_text()


def _run_ollama_guard(tmp_path, ollama_host):
    """Source the installed helper and read the endpoint inherited by Jupyter."""
    driver = tmp_path / "driver.sh"
    driver.write_text(
        f"source {shlex.quote(str(OLLAMA_GUARD))}\n"
        'echo "RESULT_OLLAMA_HOST=${OLLAMA_HOST}"\n'
    )
    start = time.time()
    code, output = run_cmd(
        f"bash {shlex.quote(str(driver))}", env={"OLLAMA_HOST": ollama_host}, timeout=60
    )
    elapsed = time.time() - start
    assert code == 0, output
    return output, elapsed


def test_ollama_guard_repoints_unreachable_host(tmp_path):
    # 10.255.255.1 is a black hole: packets are dropped, not refused, which is
    # exactly the case that blocked Jupyter startup for 60s+.
    output, elapsed = _run_ollama_guard(tmp_path, "http://10.255.255.1:11434")
    assert "RESULT_OLLAMA_HOST=http://127.0.0.1:11434" in output, output
    assert elapsed < 10, f"guard took {elapsed:.1f}s; must fail fast"


@pytest.mark.parametrize("config_var,status", [
    ("HOME", 200), ("CURL_HOME", 200), ("XDG_CONFIG_HOME", 503),
])
def test_ollama_guard_keeps_reachable_hosts_and_ignores_curl_config(tmp_path, config_var, status):
    marker = "neurodesktop-curlrc-marker"
    received = []

    class RecordingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path, self.headers.get("User-Agent", "")))
            # An HTTP error response also proves the configured host answered.
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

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
    # The guard honors proxy variables, so keep an inherited proxy out of the test.
    env["no_proxy"] = env["NO_PROXY"] = "127.0.0.1"
    env["HOME"] = str(home)
    if config_var != "HOME":
        env[config_var] = str(config_dir)

    driver = tmp_path / "driver.sh"
    driver.write_text(
        f"source {shlex.quote(str(OLLAMA_GUARD))}\n"
        'echo "RESULT_OLLAMA_HOST=${OLLAMA_HOST}"\n',
        encoding="utf-8",
    )

    server = http.server.HTTPServer(("127.0.0.1", 0), RecordingHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env["OLLAMA_HOST"] = f"http://127.0.0.1:{port}"
        result = subprocess.run(
            ["bash", str(driver)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert f"RESULT_OLLAMA_HOST=http://127.0.0.1:{port}" in result.stdout, result.stdout
    assert len(received) == 1, received
    path, user_agent = received[0]
    assert path == "/api/version"
    assert user_agent.startswith("curl/") and marker not in user_agent, user_agent
