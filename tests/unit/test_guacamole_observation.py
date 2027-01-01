"""Exercise Guacamole clipboard gestures, desktop observation and cleanup."""
import importlib.util
from pathlib import Path
import shlex
import signal
import subprocess
from types import SimpleNamespace

import pytest

from testlib import repo_path


def test_macos_clipboard_gestures():
    subprocess.run(
        ["node", Path(__file__).with_name("guacamole_clipboard_cases.cjs"),
         repo_path("config/guacamole/mac-clipboard-shim.js")],
        check=True, timeout=30,
    )


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.syspath_prepend(str(repo_path("tests/container")))
    spec = importlib.util.spec_from_file_location(
        "desktop_observation_subject", repo_path("tests/container/test_desktops.py")
    )
    desktop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(desktop)
    return desktop


def test_cleanup_stops_only_the_session_tree_and_its_listeners(desktop, monkeypatch, tmp_path):
    home = tmp_path / "session home"
    home.mkdir()
    guac = tmp_path / "guacamole"
    guac.mkdir()
    other = tmp_path / "other-session"
    other.mkdir()
    (guac / "user-mapping.xml").write_text(
        '<protocol>vnc</protocol><param name="port">5927</param>'
    )

    # Serve the process and socket listings without ever running host cleanup
    # commands. A global kill or a query for an unrelated port must fail.
    displays = []

    def run(command):
        args = shlex.split(command)
        if args[:2] == ["pgrep", "-P"]:
            return 0, "102" if args[2] == "101" else ""
        if args[0] == "ss":
            listeners = {"sport = :8123": ("tomcat", 103), "sport = :5927": ("Xvnc", 104)}
            program, pid = listeners[args[2]]
            return 0, f"users:(({program},pid={pid},fd=4))"
        if args[:3] == [f"HOME={home}", "vncserver", "-kill"]:
            displays.append(args[3])
            return 0, ""
        pytest.fail(f"Unexpected cleanup command: {command}")

    stopped = set()
    monkeypatch.setattr(desktop, "run_cmd", run)
    monkeypatch.setattr(desktop, "_terminate_pids", stopped.update)
    process = SimpleNamespace(
        pid=101, tomcat_port=8123, poll=lambda: None, terminate=lambda: None,
        communicate=lambda timeout: ("", None), returncode=-signal.SIGTERM,
    )
    desktop._cleanup_guacamole_process(process, str(home), str(guac))
    assert stopped == {101, 102, 103, 104}
    assert displays == [":27"]
    assert other.is_dir() and not home.exists() and not guac.exists()


@pytest.mark.parametrize("late_error", [False, True])
def test_late_pixels_receive_full_observation(monkeypatch, desktop, late_error):
    now = [0]
    monkeypatch.setattr(desktop, "time", SimpleNamespace(
        time=lambda: now[0], monotonic=lambda: now[0],
    ))

    class Tunnel:
        def send(self, frame):
            pass

        def recv(self):
            if now[0] == 0:
                now[0] = 29
                return "3.img;"
            now[0] += 1
            if late_error and now[0] == 35:
                return "5.error,4.late;"
            raise desktop.websocket.WebSocketTimeoutException()

    if late_error:
        with pytest.raises(AssertionError, match="error frame"):
            desktop._collect_guacamole_desktop_frames(Tunnel(), 30, 20)
    else:
        desktop._collect_guacamole_desktop_frames(Tunnel(), 30, 20)
        assert now[0] == 49


@pytest.mark.parametrize("frame_count", [False, True])
def test_collector_sends_sync_replies_and_idle_keepalives(monkeypatch, desktop, frame_count):
    now = [0]
    monkeypatch.setattr(desktop, "time", SimpleNamespace(
        time=lambda: now[0], monotonic=lambda: now[0],
    ))
    syncs = [
        "4.sync,3.123" + (",1.0" if frame_count else "") + ";",
        "4.sync,3.124" + (",1.1" if frame_count else "") + ";",
    ]
    sent = []

    class Tunnel:
        def send(self, frame):
            sent.append((now[0], frame))

        def recv(self):
            now[0] += 1
            if now[0] == 1:
                return "".join(syncs)
            if now[0] == 2:
                return "3.img;"
            raise desktop.websocket.WebSocketTimeoutException()

    desktop._collect_guacamole_desktop_frames(Tunnel(), 30, 6)

    replies = [frame for _, frame in sent if frame != "3.nop;"]
    decoded = desktop.GuacamoleInstructions().feed("".join(replies))
    assert [instruction[:2] for instruction in decoded] == [
        ["sync", "123"], ["sync", "124"],
    ]
    assert [at for at, frame in sent if frame == "3.nop;"] == [0, 2, 4, 6]
    assert now[0] == 8
