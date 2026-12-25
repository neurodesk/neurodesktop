"""The shared process probe must tell a live process from one that has exited."""

import io
import os
import signal
import subprocess

import pytest

import testlib


@pytest.fixture
def child():
    with subprocess.Popen(["sleep", "60"]) as process:
        yield process
        process.kill()


def test_process_is_running_until_it_exits(child):
    assert testlib.process_running(child.pid)

    child.kill()
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    assert not testlib.process_running(child.pid), "an unreaped zombie has exited"

    child.wait()
    assert not testlib.process_running(child.pid)


def test_process_reaped_while_its_stat_file_is_open_has_exited(child, monkeypatch):
    def open_then_reap(*args, **kwargs):
        stat = open(*args, **kwargs)
        child.kill()
        child.wait()
        return stat

    monkeypatch.setattr(testlib, "open", open_then_reap, raising=False)

    assert not testlib.process_running(child.pid)
    assert child.returncode == -signal.SIGKILL


def test_process_in_the_middle_of_being_reaped_has_exited(monkeypatch):
    # A real process is in state X too briefly to observe on demand.
    stat = f"{os.getpid()} (sleep) X 1 7 7"
    monkeypatch.setattr(testlib, "open", lambda *args, **kwargs: io.StringIO(stat), raising=False)

    assert not testlib.process_running(os.getpid())
