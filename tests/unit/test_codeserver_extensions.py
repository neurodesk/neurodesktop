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
