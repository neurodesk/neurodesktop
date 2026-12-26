import json
import os
import subprocess

from testlib import resolve_source


def _startup_script_path():
    return resolve_source(
        "/opt/neurodesktop/jupyterlab_startup.sh",
        "config/jupyter/jupyterlab_startup.sh",
    )


def test_default_codeserver_extensions_include_expected_tools():
    """Verify the startup script installs the expected default code-server tools."""
    script = _startup_script_path().read_text(encoding="utf-8")

    expected_extensions = [
        "ms-python.python",
        "ms-toolsai.jupyter",
        "ReprEng.csv",
    ]

    for extension_id in expected_extensions:
        assert f'ensure_codeserver_extension "{extension_id}"' in script


def test_startup_script_prunes_extension_bloat_and_vsix_trash():
    """Verify startup runs obsolete extension pruning and clears VSIX install trash."""
    script = _startup_script_path().read_text(encoding="utf-8")
    assert "code_server_ready.py --prune-extensions" in script
    assert "code_server_ready.py --prune-vsix-trash" in script


def test_codeserver_extension_install_waits_for_jupyter(tmp_path):
    """Background extension installs wait up to 300s in container mode, fall back on timeout, and run directly in Glass mode."""
    script = _startup_script_path().read_text(encoding="utf-8")
    start = script.index("ensure_codeserver_extensions_after_jupyter() {")
    end = script.index('\nif [ -f "$STARTUP_DONE_FILE" ]; then', start)
    func = script[start:end]

    order_log = tmp_path / "order.log"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    fake_wait = tmp_path / "wait_for_jupyter.py"
    fake_wait.write_text(
        "import os, sys\n"
        f"with open({str(order_log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write('wait:' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "raise SystemExit(int(os.environ.get('FAKE_WAIT_RC', '0')))\n",
        encoding="utf-8",
    )
    driver = tmp_path / "driver.sh"
    driver.write_text(
        f'CODESERVER_LOCK_DIR="{state_dir}/codeserver-extensions.lock"\n'
        f'CODESERVER_DONE_FILE="{state_dir}/codeserver-extensions.done"\n'
        + func.replace("/opt/neurodesktop/wait_for_jupyter.py", str(fake_wait))
        + f"\nensure_codeserver_extensions() {{ echo install >> '{order_log}'; }}\n"
        + "ensure_codeserver_extensions_after_jupyter\n",
        encoding="utf-8",
    )

    # Container mode: waits with 300s budget before installing and records done marker.
    subprocess.run(["bash", str(driver)], check=True, timeout=15)
    assert order_log.read_text(encoding="utf-8").splitlines() == ["wait:--timeout 300", "install"]
    assert (state_dir / "codeserver-extensions.done").is_file()

    # Completed marker prevents duplicate installation on a subsequent call.
    order_log.unlink()
    subprocess.run(["bash", str(driver)], check=True, timeout=15)
    assert not order_log.exists()

    # Container mode timeout fallback: non-zero exit still proceeds to install.
    (state_dir / "codeserver-extensions.done").unlink()
    subprocess.run(
        ["bash", str(driver)],
        env={**os.environ, "FAKE_WAIT_RC": "1"},
        check=True,
        timeout=15,
    )
    assert order_log.read_text(encoding="utf-8").splitlines() == ["wait:--timeout 300", "install"]

    # Glass mode: Jupyter starts on demand, so skip waiting and install directly.
    order_log.unlink()
    (state_dir / "codeserver-extensions.done").unlink()
    subprocess.run(
        ["bash", str(driver)],
        env={**os.environ, "NEURODESKTOP_RUNTIME": "glass"},
        check=True,
        timeout=15,
    )
    assert order_log.read_text(encoding="utf-8").splitlines() == ["install"]


def test_codeserver_extension_install_recovers_after_interrupted_startup(tmp_path):
    """A container restart after STARTUP_DONE_FILE was written still schedules unfinished extension installs."""
    script = _startup_script_path().read_text(encoding="utf-8")
    start = script.index("ensure_codeserver_extensions_after_jupyter() {")
    end = script.index("\nif ! mkdir \"$STARTUP_LOCK_DIR\"", start)
    snippet = script[start:end]

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    done_file = state_dir / "done"
    done_file.touch()
    order_log = tmp_path / "order.log"
    fake_wait = tmp_path / "wait_for_jupyter.py"
    fake_wait.write_text(
        f"with open({str(order_log)!r}, 'a', encoding='utf-8') as f: f.write('wait\\n')\n",
        encoding="utf-8",
    )
    driver = tmp_path / "restart.sh"
    driver.write_text(
        f'STARTUP_DONE_FILE="{done_file}"\n'
        f'CODESERVER_LOCK_DIR="{state_dir}/codeserver-extensions.lock"\n'
        f'CODESERVER_DONE_FILE="{state_dir}/codeserver-extensions.done"\n'
        f"ensure_codeserver_extensions() {{ echo install >> '{order_log}'; }}\n"
        + snippet.replace("/opt/neurodesktop/wait_for_jupyter.py", str(fake_wait))
        + "\n",
        encoding="utf-8",
    )

    # First restart after an interrupted wait: STARTUP_DONE_FILE exists,
    # CODESERVER_DONE_FILE does not -> re-schedules and completes extension install.
    subprocess.run(["bash", "-c", f'bash "{driver}"; wait'], check=True, timeout=15)
    # Background child inside restart.sh may finish slightly after restart.sh exits.
    import time

    deadline = time.monotonic() + 5
    while not (state_dir / "codeserver-extensions.done").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (state_dir / "codeserver-extensions.done").is_file()
    assert order_log.read_text(encoding="utf-8").splitlines() == ["wait", "install"]

    # Next restart after completion: does not re-run.
    order_log.unlink()
    subprocess.run(["bash", str(driver)], check=True, timeout=15)
    time.sleep(0.1)
    assert not order_log.exists()


def test_default_vscode_settings_disable_extension_auto_updates():
    """Verify default code-server settings disable background extension auto-updates."""
    settings_path = resolve_source(
        "/opt/jovyan_defaults/.local/share/code-server/User/settings.json",
        "config/vscode/settings.json",
    )
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["extensions.autoUpdate"] is False
    assert settings["extensions.autoCheckUpdates"] is False


def test_restore_defaults_preserves_existing_codeserver_settings(tmp_path):
    """Verify restore_home_defaults.sh seeds code-server settings only when missing."""
    restore_script = resolve_source(
        "/opt/neurodesktop/restore_home_defaults.sh",
        "config/jupyter/restore_home_defaults.sh",
    )
    seed_src = resolve_source(
        "/opt/jovyan_defaults/.local/share/code-server/User/settings.json",
        "config/vscode/settings.json",
    )

    defaults_dir = tmp_path / "defaults"
    seed_dest = defaults_dir / ".local" / "share" / "code-server" / "User" / "settings.json"
    seed_dest.parent.mkdir(parents=True)
    seed_dest.write_text(seed_src.read_text(encoding="utf-8"), encoding="utf-8")

    home_dir = tmp_path / "home"
    user_settings = home_dir / ".local" / "share" / "code-server" / "User" / "settings.json"
    user_settings.parent.mkdir(parents=True)
    user_settings.write_text(
        json.dumps({"editor.fontSize": 18, "extensions.autoUpdate": True}),
        encoding="utf-8",
    )
    os.utime(user_settings, (1_700_000_000, 1_700_000_000))
    os.utime(seed_dest, (1_800_000_000, 1_800_000_000))

    patched = restore_script.read_text(encoding="utf-8").replace(
        'DEFAULTS_DIR="/opt/jovyan_defaults"', f'DEFAULTS_DIR="{defaults_dir}"'
    )
    runner = tmp_path / "restore.sh"
    runner.write_text(patched, encoding="utf-8")
    env = dict(os.environ, HOME=str(home_dir), NB_USER="jovyan")
    subprocess.run(["bash", str(runner)], env=env, check=True)

    final = json.loads(user_settings.read_text(encoding="utf-8"))
    assert final == {"editor.fontSize": 18, "extensions.autoUpdate": True}
