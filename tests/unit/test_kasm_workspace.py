"""Checkout tests for the Kasm image's local Jupyter launcher."""

import os
import stat
import subprocess
from urllib.parse import parse_qs, urlparse

from testlib import load_source_module, repo_path


launcher = load_source_module(
    "kasm_open_jupyter", "/opt/neurodesktop/kasm-open-jupyter",
    "config/kasm/open_jupyter.py",
)
STARTUP = repo_path("config/kasm/custom_startup.sh")


def test_jupyter_link_preserves_base_path_and_encodes_token():
    url = launcher.lab_url({
        "url": "http://localhost:8888/user/researcher/",
        "token": "a+b&c=d",
    })
    parsed = urlparse(url)
    assert parsed.path == "/user/researcher/lab"
    assert parse_qs(parsed.query) == {"token": ["a+b&c=d"]}


def test_jupyter_launcher_selects_its_local_server(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=(
            '{"url":"http://localhost:9999/","port":9999,"token":"wrong"}\n'
            '{"url":"http://localhost:8888/","port":8888,"token":"session"}\n'
        ))

    monkeypatch.setattr(launcher.subprocess, "run", run)
    launcher.main()
    assert calls[-1] == [
        "neurodesktop-firefox", "http://localhost:8888/lab?token=session",
    ]


def test_jupyter_launcher_reports_when_its_local_server_is_not_ready(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(
            args,
            0,
            stdout='{"url":"http://localhost:9999/","port":9999,"token":"other"}\n',
        )

    monkeypatch.setattr(launcher.subprocess, "run", run)
    launcher.main()
    assert calls == [
        ["jupyter", "server", "list", "--json"],
        [
            "notify-send",
            "JupyterLab",
            "JupyterLab is still starting. Try again shortly.",
        ],
    ]


def test_image_refuses_an_unset_session_password():
    env = {key: value for key, value in os.environ.items() if key != "VNC_PW"}
    result = subprocess.run(
        ["bash", str(repo_path("config/kasm/entrypoint.sh"))],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "Set VNC_PW" in result.stderr


def run_custom_startup(tmp_path, home):
    """Run the hook with stand-ins for Jupyter and LXDE; return the Jupyter log."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    started = tmp_path / "started"
    started.mkdir()
    # The hook exits when either program does, so each stand-in stays up until
    # the other has started. The limit stops them if the hook never starts both.
    for name, other in (("jupyter", "startlxde"), ("startlxde", "jupyter")):
        command = bindir / name
        command.write_text(
            "#!/bin/bash\n"
            f"echo '{name} started'\n"
            f"umask > '{started / name}'\n"
            f"for ((i = 0; i < 400; i++)); do [ -s '{started / other}' ] && exit; sleep 0.05; done\n"
            "exit 1\n"
        )
        command.chmod(0o755)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source() { :; }; export -f source; umask 022; exec bash "$1"',
            "kasm-startup-test",
            str(STARTUP),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"HOME": str(home), "PATH": f"{bindir}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0, result.stderr
    # Both ran, and making the log private did not change their umask.
    assert {path.name: path.read_text() for path in started.iterdir()} == {
        "jupyter": "0022\n", "startlxde": "0022\n",
    }
    log = home / ".jupyter/kasm-jupyter.log"
    assert log.read_text() == "jupyter started\n"
    return log


def test_custom_startup_launches_both_programs_from_an_empty_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    log = run_custom_startup(tmp_path, home)
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_custom_startup_hides_the_new_log_from_readers_of_an_earlier_one(tmp_path):
    log = tmp_path / "home/.jupyter/kasm-jupyter.log"
    log.parent.mkdir(parents=True)
    log.write_text("earlier session\n")
    log.chmod(0o644)
    with log.open() as earlier_reader:
        assert run_custom_startup(tmp_path, tmp_path / "home") == log
        assert earlier_reader.read() == "earlier session\n"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert [path.name for path in log.parent.iterdir()] == [log.name]
