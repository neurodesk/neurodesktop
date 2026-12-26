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


def _public_key_of(private_key_path):
    code, output = run_cmd(f"ssh-keygen -y -f {private_key_path}")
    assert code == 0, f"ssh-keygen -y failed for {private_key_path}: {output}"
    return output


# ---------------------------------------------------------------------------
# ensure_ssh_keys.sh
# ---------------------------------------------------------------------------


def test_ensure_ssh_keys_generates_valid_keypairs(tmp_path):
    home = tmp_path / "home"
    home.mkdir()

    code, output = run_cmd(f"bash {ENSURE_SSH_KEYS}", env={"HOME": str(home)})
    assert code == 0, f"ensure_ssh_keys.sh failed: {output}"

    for name in ("guacamole_rsa", "id_rsa"):
        private_key = home / ".ssh" / name
        assert private_key.is_file(), f"{name} was not generated"
        assert (home / ".ssh" / f"{name}.pub").is_file(), f"{name}.pub missing"
        # A valid private key must yield its public half.
        _public_key_of(private_key)


def test_ensure_ssh_keys_is_idempotent(tmp_path):
    home = tmp_path / "home"
    home.mkdir()

    code, output = run_cmd(f"bash {ENSURE_SSH_KEYS}", env={"HOME": str(home)})
    assert code == 0, output

    first_contents = {
        name: (home / ".ssh" / name).read_bytes()
        for name in ("guacamole_rsa", "id_rsa")
    }

    code, output = run_cmd(f"bash {ENSURE_SSH_KEYS}", env={"HOME": str(home)})
    assert code == 0, output

    for name, contents in first_contents.items():
        assert (home / ".ssh" / name).read_bytes() == contents, (
            f"{name} was regenerated on a second run"
        )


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

    for name in ("guacamole_rsa", "id_rsa"):
        private_key = home / ".ssh" / name
        derived_public = _public_key_of(private_key)
        stored_public = (home / ".ssh" / f"{name}.pub").read_text().strip()
        # The stored .pub must belong to the stored private key - a lost race
        # would leave halves from two different generations.
        assert stored_public.startswith(derived_public.split()[0])
        assert derived_public.split()[1] in stored_public, (
            f"{name}.pub does not match the private key"
        )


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
    for name in ("guacamole_rsa", "id_rsa"):
        derived_public = _public_key_of(home / ".ssh" / name)
        stored_public = (home / ".ssh" / f"{name}.pub").read_text().strip()
        assert derived_public.split()[1] in stored_public, (
            f"{name}.pub does not match the private key after the retry"
        )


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


def test_ollama_guard_leaves_empty_host_unset(tmp_path):
    output, _ = _run_ollama_guard(tmp_path, "")
    assert output == "RESULT_OLLAMA_HOST="


def test_ollama_guard_keeps_reachable_host(tmp_path):
    server = http.server.HTTPServer(
        ("127.0.0.1", 0), http.server.BaseHTTPRequestHandler
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Any HTTP response (even an error status) proves reachability.
        output, _ = _run_ollama_guard(tmp_path, f"http://127.0.0.1:{port}")
    finally:
        server.shutdown()
        server.server_close()

    assert f"RESULT_OLLAMA_HOST=http://127.0.0.1:{port}" in output, output


@pytest.mark.parametrize("config_var", ["HOME", "CURL_HOME", "XDG_CONFIG_HOME"])
def test_ollama_guard_ignores_user_curl_config(tmp_path, config_var):
    marker = "neurodesktop-curlrc-marker"
    received = []

    class RecordingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path, self.headers.get("User-Agent", "")))
            self.send_response(200)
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
