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
    end = script.index("\nensure_codeserver_extensions_after_jupyter &", start)
    func = script[start:end]

    order_log = tmp_path / "order.log"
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
        func.replace("/opt/neurodesktop/wait_for_jupyter.py", str(fake_wait))
        + f"\nensure_codeserver_extensions() {{ echo install >> '{order_log}'; }}\n"
        + "ensure_codeserver_extensions_after_jupyter\n",
        encoding="utf-8",
    )

    # Container mode: waits with 300s budget before installing.
    subprocess.run(["bash", str(driver)], check=True, timeout=15)
    assert order_log.read_text(encoding="utf-8").splitlines() == ["wait:--timeout 300", "install"]

    # Container mode timeout fallback: non-zero exit still proceeds to install.
    order_log.unlink()
    subprocess.run(
        ["bash", str(driver)],
        env={**os.environ, "FAKE_WAIT_RC": "1"},
        check=True,
        timeout=15,
    )
    assert order_log.read_text(encoding="utf-8").splitlines() == ["wait:--timeout 300", "install"]

    # Glass mode: Jupyter starts on demand, so skip waiting and install directly.
    order_log.unlink()
    subprocess.run(
        ["bash", str(driver)],
        env={**os.environ, "NEURODESKTOP_RUNTIME": "glass"},
        check=True,
        timeout=15,
    )
    assert order_log.read_text(encoding="utf-8").splitlines() == ["install"]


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
