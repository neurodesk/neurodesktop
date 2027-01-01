import json
import os
import shlex
import subprocess
import sys

from testlib import resolve_source


def _startup_script_path():
    return resolve_source(
        "/opt/neurodesktop/jupyterlab_startup.sh",
        "config/jupyter/jupyterlab_startup.sh",
    )


def test_startup_prunes_obsolete_extensions_and_installs_only_missing_tools(tmp_path):
    script = _startup_script_path().read_text()
    functions = script[script.index("ensure_codeserver_extension() {"):
                       script.index("ensure_codeserver_extensions_after_jupyter() {")]
    cleaner = resolve_source("/opt/neurodesktop/code_server_ready.py", "config/jupyter/code_server_ready.py")
    functions = functions.replace("/opt/neurodesktop/code_server_ready.py", shlex.quote(str(cleaner)))
    functions = functions.replace("/usr/bin/python3", shlex.quote(sys.executable))
    data = tmp_path / ".local/share/code-server"
    extensions = data / "extensions"
    obsolete = extensions / "ms-python.python-0.1.0"
    obsolete.mkdir(parents=True)
    (extensions / ".obsolete").write_text(json.dumps({obsolete.name: True}))
    existing = extensions / "openai.chatgpt-1.0.0"
    existing.mkdir()
    trash = data / "CachedExtensionVSIXs/.trash"
    trash.mkdir(parents=True)
    # Model a successful install including the discarded VSIX that code-server leaves.
    installer = tmp_path / "code-server"
    installer.write_text("""#!/bin/bash
set -eu
test "$1" = --install-extension
echo "$2" >> "$HOME/installs"
touch "$HOME/.local/share/code-server/CachedExtensionVSIXs/.trash/$2.vsix"
mkdir "$HOME/.local/share/code-server/extensions/$2-1.0.0"
""")
    installer.chmod(0o755)
    env = dict(os.environ, HOME=str(tmp_path), STARTUP_STATE_DIR=str(tmp_path),
               PATH=f"{tmp_path}:{os.environ['PATH']}", XDG_DATA_HOME="")
    subprocess.run(["bash", "-c", functions + "\nensure_codeserver_extensions"],
                   env=env, check=True, timeout=30)
    installed = (tmp_path / "installs").read_text().splitlines()
    assert {"ms-python.python", "ms-toolsai.jupyter", "ReprEng.csv"} <= set(installed)
    assert existing.is_dir() and "openai.chatgpt" not in installed
    assert not obsolete.exists()
    assert not list(trash.glob("*.vsix"))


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
    home_dir.mkdir()
    user_settings = home_dir / ".local" / "share" / "code-server" / "User" / "settings.json"
    patched = restore_script.read_text(encoding="utf-8").replace(
        'DEFAULTS_DIR="/opt/jovyan_defaults"', f'DEFAULTS_DIR="{defaults_dir}"'
    )
    runner = tmp_path / "restore.sh"
    runner.write_text(patched, encoding="utf-8")
    env = dict(os.environ, HOME=str(home_dir), NB_USER="jovyan")
    subprocess.run(["bash", str(runner)], env=env, check=True)

    seeded = json.loads(user_settings.read_text())
    assert seeded["extensions.autoUpdate"] is False
    assert seeded["extensions.autoCheckUpdates"] is False

    user_settings.write_text(json.dumps({"editor.fontSize": 18, "extensions.autoUpdate": True}))
    os.utime(user_settings, (1_700_000_000, 1_700_000_000))
    os.utime(seed_dest, (1_800_000_000, 1_800_000_000))
    subprocess.run(["bash", str(runner)], env=env, check=True)
    final = json.loads(user_settings.read_text(encoding="utf-8"))
    assert final == {"editor.fontSize": 18, "extensions.autoUpdate": True}
