"""Installed-image checks for the T3 Code server."""

from __future__ import annotations

import base64
import os
import json
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from testlib import load_source_module


T3_HOME = Path("/opt/t3-code")


def test_t3_code_runtime_and_native_terminal_support_are_installed():
    assert subprocess.check_output(["t3", "--version"], text=True).strip() == "t3 v0.1.16"
    assert Path(shutil.which("t3")).resolve() == T3_HOME / "t3"
    major, minor, *_ = map(int, subprocess.check_output(["node", "--version"], text=True).strip()[1:].split("."))
    assert (major, minor) >= (24, 10)
    assert shutil.which("codex")
    assert shutil.which("claude")
    assert shutil.which("opencode")
    assert "2026.10.7" in subprocess.check_output(["cloudflared", "--version"], text=True)

    # The executable, its web client and its PTY binding ship together; the
    # server loads all three from this directory.
    assert os.access(T3_HOME / "t3", os.X_OK)
    assert (T3_HOME / "client/index.html").is_file()
    assert "not found" not in subprocess.check_output(["ldd", str(T3_HOME / "t3")], text=True)
    subprocess.run(
        [
            "node",
            "-e",
            f"const p=require('{T3_HOME}/node_modules/node-pty');"
            "const x=p.spawn('/bin/sh',['-c','exit 0']);"
            "x.onExit(({exitCode})=>process.exit(exitCode));",
        ],
        check=True,
        timeout=10,
    )


def test_t3_code_image_ships_the_release_build_without_per_user_downloads():
    # A prebuilt, bundled tree: nothing is compiled and no source maps ship.
    # The image ships pty.node prebuilt; a local node-gyp build leaves objects.
    assert not (T3_HOME / "node_modules/node-pty/build/Release/obj.target").exists()
    assert not list(T3_HOME.rglob("*.map"))
    machine = {"x86_64": "x64", "aarch64": "arm64"}[os.uname().machine]
    assert (T3_HOME / f"node_modules/node-pty/prebuilds/linux-{machine}/pty.node").is_file()
    # The npm launcher would download a second copy into ~/.t3/runtime.
    assert not (T3_HOME / "node_modules/t3").exists()
    assert not (T3_HOME / "node_modules/.bin/t3").exists()
    assert os.access("/opt/neurodesktop/t3-provider-bin/codex", os.X_OK)
    assert os.access("/opt/neurodesktop/t3-provider-bin/claude", os.X_OK)
    assert os.access("/opt/neurodesktop/t3-provider-bin/opencode", os.X_OK)


@pytest.mark.parametrize("bundle", ["main", "preload-helper", "diffRendering"])
def test_installed_t3_client_supports_the_jupyterhub_base_path(bundle):
    from neurodesk_t3_code.web import rewrite_client

    asset, = (T3_HOME / "client/assets").glob(f"{bundle}-*.js")
    body = asset.read_bytes()
    prefix = "/user/test/neurodesk-t3/"
    result = rewrite_client(body, "application/javascript", f"/assets/{asset.name}", prefix)
    expected = {
        "main": f'basepath:"{prefix[:-1]}"',
        "preload-helper": f'return"{prefix}"+e',
        "diffRendering": "window.__neurodeskT3Target(new URL(t,e).toString()).url",
    }
    assert expected[bundle].encode() in result


@pytest.mark.parametrize("previous_default", ["fresh", "legacy", "instance"])
def test_real_t3_server_starts_on_loopback_with_private_state(tmp_path, previous_default):
    """Exercise the installed server and provider with fresh and upgraded settings."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    # An obsolete home install must not win after T3 hydrates the login PATH.
    old_bin = tmp_path / ".local/bin"
    old_bin.mkdir(parents=True)
    old_codex = old_bin / "codex"
    old_codex.write_text("#!/bin/sh\necho obsolete-home-codex >&2\nexit 1\n")
    old_codex.chmod(0o755)
    (tmp_path / ".bash_profile").write_text(f'export PATH="{old_bin}:$PATH"\n')
    environment = os.environ.copy()
    environment.update(
        {
            "HOME": str(tmp_path),
            "T3CODE_HOME": str(tmp_path / ".t3"),
            "PATH": f"/opt/neurodesktop/t3-provider-bin:{environment['PATH']}",
            "T3CODE_LOG_LEVEL": "Warn",
            "T3CODE_TRACE_MIN_LEVEL": "Warn",
            "T3CODE_TRACE_FILE": "/dev/null",
            "NEURODESKTOP_T3_CODE_LABEL": "testuser@edu.neurodesk.org",
        }
    )
    from neurodesk_t3_code import supervisor
    from types import SimpleNamespace
    settings_path = tmp_path / ".t3/userdata/settings.json"
    codex_binary = {"binaryPath": "/opt/neurodesktop/t3-provider-bin/codex"}
    if previous_default != "fresh":
        settings_path.parent.mkdir(parents=True)
        if previous_default == "legacy":
            settings_path.write_text(json.dumps({"providers": {"codex": codex_binary}}))
        else:
            settings_path.write_text(json.dumps({"providerInstances": {"codex": {
                "driver": "codex", "config": codex_binary}}}))
    supervisor.prepare_startup_settings(SimpleNamespace(
        base_dir=tmp_path / ".t3", provider_bin=Path("/opt/neurodesktop/t3-provider-bin")
    ))
    settings = json.loads(settings_path.read_text())
    assert "enableProviderUpdateChecks" not in settings
    seeded = settings["providerInstances"]
    assert seeded["codex"] == {
        "driver": "codex", "config": {**codex_binary, "setupMode": "existing"}}
    assert seeded["antigravity"] == {"driver": "antigravity", "enabled": True, "config": {}}
    assert seeded["claudeAgent"] == {
        "driver": "claudeAgent", "config": {"binaryPath": "/opt/neurodesktop/t3-provider-bin/claude"}}
    assert seeded["opencode"] == {
        "driver": "opencode", "enabled": True,
        "config": {"binaryPath": "/opt/neurodesktop/t3-provider-bin/opencode"}}
    process = subprocess.Popen(
        [
            "t3",
            "serve",
            "--mode",
            "web",
            "--no-browser",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--base-dir",
            str(tmp_path / ".t3"),
            str(tmp_path),
        ],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        # T3 binds before its HTTP handler is ready. An early accepted request
        # can stall, so retry with a short request timeout within one deadline.
        deadline = time.monotonic() + 20
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.monotonic() < deadline:
            assert process.poll() is None, "T3 exited during HTTP startup"
            try:
                with client.open(
                    f"http://127.0.0.1:{port}/.well-known/t3/environment", timeout=0.5
                ) as response:
                    info = json.load(response)
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(0.1)
                continue
            assert info["label"] == "testuser@edu.neurodesk.org"
            break
        else:
            raise AssertionError("T3 did not answer HTTP within 20 seconds")

        # T3 Connect checks the live V2 SQLite projection before restarting T3.
        # Verify the pinned database path, WAL read-only access, and V2 tables
        # match the running server so future T3 upgrades cannot break linking.
        from neurodesk_t3_code.connect import ConnectManager

        assert (tmp_path / ".t3/userdata/statev2.sqlite").is_file()
        connect_manager = ConnectManager(
            SimpleNamespace(policy=SimpleNamespace(base_dir=tmp_path / ".t3"))
        )
        assert not connect_manager.active_chats()

        # Server startup reloads the login-shell PATH, which can put the
        # interactive Codex wrapper ahead of the quiet provider directory.
        # A listening port alone misses protocol-breaking wrapper banners.
        cache = tmp_path / ".t3/caches/codex.json"
        image_codex_version = subprocess.check_output(
            ["/usr/bin/codex", "--version"], env=environment, text=True, timeout=20,
        ).strip().removeprefix("codex-cli ")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert process.poll() is None, "T3 exited before its provider probe completed"
            if cache.exists():
                snapshot = json.loads(cache.read_text())
                if snapshot.get("version") or snapshot.get("status") == "error":
                    assert snapshot["installed"] is True, snapshot.get("message")
                    assert snapshot["version"] == image_codex_version, snapshot.get("message")
                    # The temporary home has no saved login. T3 marks that as
                    # an error after a successful app-server initialization.
                    if snapshot["status"] == "error":
                        assert snapshot["message"] == (
                            "Codex CLI is not signed in. Sign in from Codex's provider settings, "
                            "or run `codex login`."
                        ), snapshot
                    assert "decode-wire-message" not in (snapshot.get("message") or "")
                    assert "decode-payload" not in (snapshot.get("message") or ""), snapshot
                    break
            time.sleep(0.1)
        else:
            raise AssertionError("T3 did not finish its Codex provider probe within 30 seconds")

        claude = tmp_path / ".t3/caches/claudeAgent.json"
        image_claude_version = subprocess.check_output(
            ["/opt/jovyan_defaults/.local/bin/claude", "--version"],
            env=environment, text=True, timeout=20,
        ).split()[0]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert process.poll() is None, "T3 exited before its Claude provider probe completed"
            if claude.exists():
                snapshot = json.loads(claude.read_text())
                status = snapshot.get("status")
                if status in {"ready", "error"} or (
                    status == "warning" and snapshot.get("installed") is True
                ):
                    assert snapshot["installed"] is True
                    assert snapshot["version"] == image_claude_version, snapshot
                    assert snapshot["status"] == "ready" or snapshot["message"] == (
                        "Claude Code is not signed in. Sign in to Claude Code in this provider's "
                        "settings, or run `claude auth login`, then try again."
                    ), snapshot
                    break
            time.sleep(0.1)
        else:
            raise AssertionError("T3 did not finish its Claude provider probe within 30 seconds")

        # T3 ships the OpenCode driver disabled. Without the seeded instance
        # this snapshot reads `"enabled": false` with the message below, and no
        # OpenCode reaches the chat model picker. T3 probes this driver lazily,
        # so the record can still be the unchecked placeholder here; assert what
        # the seed decides and let the launcher test cover initialization.
        opencode = tmp_path / ".t3/caches/opencode.json"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert process.poll() is None, "T3 exited before its OpenCode status check"
            if opencode.exists():
                snapshot = json.loads(opencode.read_text())
                assert snapshot["driver"] == "opencode"
                assert snapshot["enabled"] is True, snapshot
                assert snapshot["status"] != "error", snapshot
                assert "disabled in T3 Code settings" not in snapshot["message"], snapshot
                break
            time.sleep(0.1)
        else:
            raise AssertionError("T3 did not report OpenCode provider status within 30 seconds")

        antigravity = tmp_path / ".t3/caches/antigravity.json"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if antigravity.exists():
                snapshot = json.loads(antigravity.read_text())
                if snapshot.get("setup", {}).get("canInstall"):
                    assert snapshot["enabled"] is True
                    assert snapshot["setup"]["canAuthenticate"] is True
                    break
            time.sleep(0.1)
        else:
            raise AssertionError("T3 did not offer Antigravity installation in a fresh home")
    finally:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)

    assert (tmp_path / ".t3/userdata").is_dir()


def test_t3_opencode_provider_initializes_through_the_image_launcher(tmp_path):
    """Cover the OpenCode 2 contract T3's own driver depends on.

    T3 does not reach OpenCode over ACP. It reads a semantic version from
    `--version` and picks its OpenCode 2 client for any 2.x release. It then
    starts `serve` with a generated `OPENCODE_PASSWORD`, waits for the
    `server listening on URL` line, and proves readiness with an authenticated
    `/api/info`. An OpenCode upgrade that renames that line, ignores the
    password, or moves the info route breaks every OpenCode thread while the
    CLI itself still looks healthy.
    """
    launcher = "/opt/neurodesktop/t3-provider-bin/opencode"
    password = secrets.token_urlsafe(32)
    environment = {**os.environ, "HOME": str(tmp_path), "OPENCODE_PASSWORD": password}
    # Startup restores this config into the home before any agent runs, so lay
    # the home out that way before the CLI can create its own directory here.
    destination = tmp_path / ".config/opencode"
    destination.mkdir(parents=True)
    shutil.copy(
        "/opt/jovyan_defaults/.config/opencode/opencode.json",
        destination / "opencode.json",
    )

    reported = subprocess.run(
        [launcher, "--version"], env=environment,
        capture_output=True, text=True, timeout=120, check=True,
    ).stdout
    found = re.search(r"\bv?(\d+\.\d+\.\d+)\b", reported)
    assert found, reported
    assert int(found[1].split(".")[0]) == 2, reported

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    log = tmp_path / "opencode-serve.log"
    with log.open("wb") as stream:
        server = subprocess.Popen(
            [launcher, "serve", "--hostname=127.0.0.1", f"--port={port}"],
            env=environment, stdout=stream, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            output = log.read_text(errors="replace")
            assert server.poll() is None, f"OpenCode server exited:\n{output}"
            announced = re.search(r"server listening on\s+(https?://\S+)", output, re.I)
            if announced:
                break
            time.sleep(0.2)
        else:
            raise AssertionError(
                f"OpenCode server never announced its URL:\n{log.read_text()}"
            )
        assert password not in output, "the supplied password is never echoed"
        info_url = announced[1].rstrip("/") + "/api/info"
        token = base64.b64encode(f"opencode:{password}".encode()).decode()
        request = urllib.request.Request(info_url, headers={"Authorization": f"Basic {token}"})
        with urllib.request.urlopen(request, timeout=15) as response:
            assert response.headers.get_content_type() == "application/json"
            info = json.load(response)
        assert info["version"] == found[1], info
        assert isinstance(info["pid"], int), info
        with pytest.raises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(info_url, timeout=15)
        assert rejected.value.code == 401
    finally:
        os.killpg(server.pid, signal.SIGTERM)
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
            server.wait(timeout=5)

def test_guided_setup_mints_a_pairing_link_from_the_installed_cli(tmp_path):
    """Guard the CLI contract the wizard prints its pairing link from.

    The wizard has T3 build the link against the tailnet address, because
    `t3 pair` builds one for the container's own address, which no desktop can
    reach. A pinned-version bump that renames these flags or changes the JSON
    would otherwise surface only during a manual desktop pairing.
    """
    wizard = load_source_module(
        "t3_setup", "/opt/neurodesktop/t3_neurodesk_setup.py",
        "scripts/t3_neurodesk_setup.py",
    )
    base_dir = tmp_path / ".t3"
    endpoint = "https://neurodesktop.example-tail.ts.net"
    link = wizard.pairing_url(shutil.which("t3"), base_dir, endpoint)
    code = re.fullmatch(rf"{endpoint}/pair#token=([A-Z0-9]{{8,32}})", link)
    assert code, link
    listed = subprocess.run(
        ["t3", "--log-level=warn", "auth", "pairing", "list",
         "--base-dir", str(base_dir), "--json"],
        capture_output=True, text=True, timeout=60, check=True,
    )
    assert any(entry["label"] == "Desktop app" for entry in json.loads(listed.stdout))


def test_t3_connect_uses_image_relay_instead_of_cached_download(tmp_path):
    from neurodesk_t3_code import supervisor
    from types import SimpleNamespace

    base = tmp_path / ".t3"
    machine = {"x86_64": "x64", "aarch64": "arm64"}[os.uname().machine]
    cached = base / "tools/cloudflared/2026.5.2" / f"linux-{machine}" / "cloudflared"
    cached.parent.mkdir(parents=True)
    cached.write_text("#!/bin/sh\nexit 99\n")
    cached.chmod(0o755)
    policy = SimpleNamespace(home=tmp_path, base_dir=base, host="127.0.0.1", port=3773,
                             provider_bin=Path("/opt/neurodesktop/t3-provider-bin"))
    environment = supervisor.server_environment(policy, os.environ)
    result = subprocess.run(["t3", "connect", "status", "--json", "--base-dir", str(base)],
                            env=environment, capture_output=True, text=True, check=True, timeout=30)
    relay = json.loads(result.stdout)["relayClient"]
    assert relay["source"] == "override"
    assert relay["executablePath"] == "/usr/local/bin/cloudflared"
    assert relay["status"] == "available"


def test_t3_connect_desired_link_marker_matches_installed_cli(tmp_path):
    """Pin supervisor.has_saved_connect_link() to the installed T3 CLI's `desired` flag."""
    from neurodesk_t3_code import supervisor
    from types import SimpleNamespace

    base = tmp_path / ".t3"
    policy = SimpleNamespace(home=tmp_path, base_dir=base, host="127.0.0.1", port=3773,
                             provider_bin=Path("/opt/neurodesktop/t3-provider-bin"))
    environment = supervisor.server_environment(policy, os.environ)

    def cli_desired():
        result = subprocess.run(
            ["t3", "connect", "status", "--json", "--base-dir", str(base)],
            env=environment, capture_output=True, text=True, check=True, timeout=30,
        )
        return json.loads(result.stdout)["desired"]

    assert cli_desired() is False
    assert supervisor.has_saved_connect_link(base) is False

    secrets_dir = base / "userdata/secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    # Retained OAuth token after Disconnect must not trigger desired or autostart.
    (secrets_dir / "cloud-cli-oauth-token.bin").write_text(json.dumps({
        "accessToken": "unused",
        "refreshToken": "unused",
        "expiresAtEpochMs": 0,
    }))
    assert cli_desired() is False
    assert supervisor.has_saved_connect_link(base) is False

    desired_file = secrets_dir / supervisor.CLOUD_CLI_DESIRED_LINK_FILE
    desired_file.write_bytes(b"managed")
    assert cli_desired() is True
    assert supervisor.has_saved_connect_link(base) is True
