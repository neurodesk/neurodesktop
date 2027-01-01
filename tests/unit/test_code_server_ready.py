"""The VS Code launcher hides code-server's socket until its routes answer."""

from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from testlib import load_source_module, process_running, repo_path, resolve_source


LAUNCHER = resolve_source("/opt/neurodesktop/code_server_ready.py", "config/jupyter/code_server_ready.py")

FAKE_CODE_SERVER = """\
import os, signal, socket, sys, time
from pathlib import Path

state = Path(sys.argv[1])
endpoint = sys.argv[sys.argv.index("--socket") + 1]
(state / "pid").write_text(str(os.getpid()))
(state / "socket-arg").write_text(endpoint)
if (state / "exit-early").exists():
    sys.exit(3)
def shut_down(signum, _frame):
    # Like libuv, unlink the bound path when the server closes.
    time.sleep(float((state / "shutdown-delay").read_text()) if (state / "shutdown-delay").exists() else 0)
    try:
        os.unlink(endpoint)
    except FileNotFoundError:
        pass
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)

signal.signal(signal.SIGTERM, shut_down)
server = socket.socket(socket.AF_UNIX)
server.bind(endpoint)
os.chmod(endpoint, 0o600)
server.listen()
while True:
    connection, _ = server.accept()
    with connection:
        request = connection.recv(4096)
        if (state / "unlink-and-exit").exists():
            try:
                os.unlink(endpoint)
            except FileNotFoundError:
                pass
            connection.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n")
            if (state / "shutdown-delay").exists():
                time.sleep(float((state / "shutdown-delay").read_text()))
            sys.exit(7)
        status = "200 OK" if (state / "routes").exists() else "404 Not Found"
        with (state / "requests").open("a") as log:
            log.write(status + "\\n")
        connection.sendall(f"HTTP/1.1 {status}\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n".encode())
"""


def wait_until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.02)


@pytest.fixture
def launch(tmp_path):
    fake = tmp_path / "code-server"
    fake.write_text(f"#!{sys.executable}\n{FAKE_CODE_SERVER}")
    fake.chmod(0o755)
    # Mirror the proxy's short mkdtemp() path; AF_UNIX paths are limited to 107 bytes.
    socket_dir = Path(tempfile.mkdtemp(prefix="jupyter-server-proxy-", dir="/tmp"))
    endpoint = socket_dir / "socket"
    processes = []

    def start(state=tmp_path):
        process = subprocess.Popen(
            [str(LAUNCHER), str(fake), str(state), "--auth", "none",
             "--socket", str(endpoint), "--socket-mode", "0600", str(tmp_path)],
        )
        processes.append(process)
        return process

    yield start, endpoint, tmp_path
    for process in processes:
        if process.poll() is None:
            process.kill()
            process.wait()
    for pid_file in tmp_path.glob("**/pid"):
        # A killed launcher takes its code-server with it, possibly just now.
        with suppress(ProcessLookupError):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
    shutil.rmtree(socket_dir, ignore_errors=True)


def get_status(endpoint):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(endpoint))
        client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        return client.recv(4096).split(b"\r\n", 1)[0]


def test_socket_appears_only_after_code_server_routes_answer(launch):
    start, endpoint, state = launch
    process = start()

    wait_until(lambda: (state / "requests").exists() and "404" in (state / "requests").read_text())
    staging = state / "socket-arg"
    assert staging.read_text() == str(endpoint.parent / f".socket.{process.pid}.starting")
    assert os.path.dirname(staging.read_text()) == str(endpoint.parent)
    assert not endpoint.exists()

    (state / "routes").touch()
    wait_until(endpoint.exists)

    assert endpoint.stat().st_mode & 0o777 == 0o600
    assert not os.path.exists(staging.read_text())
    assert get_status(endpoint) == b"HTTP/1.1 200 OK"

    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=10) == 128 + signal.SIGTERM
    assert not process_running(int((state / "pid").read_text()))
    assert not endpoint.exists()


def test_launcher_leaves_a_socket_it_did_not_publish(launch):
    start, endpoint, state = launch
    process = start()
    (state / "routes").touch()
    wait_until(endpoint.exists)

    # A later launch for the same proxy path has replaced this one's socket.
    with socket.socket(socket.AF_UNIX) as successor:
        replacement = endpoint.with_name("successor")
        successor.bind(str(replacement))
        os.replace(replacement, endpoint)

        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 128 + signal.SIGTERM
        assert endpoint.is_socket()


def test_launcher_leaves_a_target_created_before_it_publishes(launch):
    start, endpoint, state = launch
    process = start()
    wait_until(lambda: (state / "requests").exists())
    staging = Path((state / "socket-arg").read_text())

    # Another launch may publish while this one is still waiting for its own
    # routes. With no publication identity, cleanup must not claim the target.
    with socket.socket(socket.AF_UNIX) as successor:
        successor.bind(str(endpoint))
        successor_stat = endpoint.lstat()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 128 + signal.SIGTERM
        assert endpoint.is_socket()
        current_stat = endpoint.lstat()
        assert (current_stat.st_dev, current_stat.st_ino) == (
            successor_stat.st_dev,
            successor_stat.st_ino,
        )
        assert not staging.exists()


def test_orphan_from_a_timed_out_launch_keeps_off_the_next_socket(launch):
    start, endpoint, state = launch
    first_state, second_state = state / "first", state / "second"
    first_state.mkdir()
    second_state.mkdir()
    (first_state / "shutdown-delay").write_text("0.5")
    first = start(first_state)
    wait_until(lambda: (first_state / "requests").exists())

    # Jupyter Server Proxy SIGKILLs a launch that misses its readiness timeout
    # and starts another while the orphaned code-server is still shutting down.
    first.kill()
    first.wait()
    second = start(second_state)
    wait_until(lambda: (second_state / "requests").exists())
    wait_until(lambda: not process_running(int((first_state / "pid").read_text())))
    (second_state / "routes").touch()
    wait_until(endpoint.exists)

    assert get_status(endpoint) == b"HTTP/1.1 200 OK"
    assert second.poll() is None


def test_code_server_exit_before_ready_is_reported(launch):
    start, endpoint, state = launch
    (state / "exit-early").touch()

    assert start().wait(timeout=10) == 3
    assert not endpoint.exists()


def test_code_server_exit_during_publish_reports_exit_code(launch):
    start, endpoint, state = launch
    (state / "unlink-and-exit").touch()
    # Even a shutdown slower than 1 s after unlinking the staging socket must
    # still return the child's exit code instead of failing in publish().
    (state / "shutdown-delay").write_text("1.2")

    assert start().wait(timeout=10) == 7
    assert not endpoint.exists()


def test_killed_launcher_takes_code_server_with_it(launch):
    start, _, state = launch
    process = start()
    wait_until((state / "pid").exists)
    wait_until(lambda: (state / "requests").exists())

    process.kill()
    process.wait()

    wait_until(lambda: not process_running(int((state / "pid").read_text())))


@pytest.fixture(scope="module")
def code_server_ready():
    return load_source_module(
        "code_server_ready",
        "/opt/neurodesktop/code_server_ready.py",
        "config/jupyter/code_server_ready.py",
    )


def test_invalid_socket_arguments_leave_user_files_and_server_untouched(
    code_server_ready, tmp_path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    target = tmp_path / "existing"
    target.write_text("another session")
    server = tmp_path / "server"
    server.write_text("#!/bin/sh\ntouch launched\n")
    server.chmod(0o755)
    for command in (
        [str(server)],
        [str(server), "--socket"],
        ["--socket", str(target)],
        ["", "--socket", str(target)],
        [str(server), "--socket", str(target), "--socket", "second"],
        *([str(server), "--socket", path] for path in ("", ".", "..", "entry/.", "entry/..", "entry/")),
    ):
        with pytest.raises(ValueError, match="--socket"):
            code_server_ready.main(command)
    assert target.read_text() == "another session"
    assert set(tmp_path.iterdir()) == {target, server}


def test_staging_command_preserves_tuple_contract(code_server_ready, tmp_path):
    target = tmp_path / "socket"
    staged_command, resolved_target, staging = code_server_ready.staging_command(
        ["code-server", "--socket", str(target), "--auth", "none"]
    )
    assert resolved_target == target
    assert staging == target.with_name(f".{target.name}.{os.getpid()}.starting")
    assert staged_command == ["code-server", "--socket", str(staging), "--auth", "none"]


def test_socket_publication_prepare_and_owned_cleanup(code_server_ready, tmp_path):
    target = tmp_path / "socket"
    command = ["code-server", "--socket", str(target)]
    publication = code_server_ready.SocketPublication.from_command(command)

    target.write_text("stale-target")
    publication.staging.write_text("stale-staging")
    publication.prepare()
    assert not target.exists()
    assert not publication.staging.exists()

    publication.staging.write_text("owned")
    publication.publish()
    assert target.read_text() == "owned"
    assert not publication.staging.exists()

    publication.cleanup()
    assert not target.exists()
    # A second cleanup is a safe no-op after ownership is released.
    publication.cleanup()


def test_socket_publication_cleanup_before_publish_removes_only_staging(code_server_ready, tmp_path):
    target = tmp_path / "socket"
    publication = code_server_ready.SocketPublication.from_command(
        ["code-server", "--socket", str(target)]
    )
    publication.prepare()

    target.write_text("successor")
    publication.staging.write_text("unready")
    publication.cleanup()

    assert target.read_text() == "successor"
    assert not publication.staging.exists()


def test_socket_publication_leaves_replaced_or_symlinked_target(code_server_ready, tmp_path):
    target = tmp_path / "socket"
    command = ["code-server", "--socket", str(target)]

    publication = code_server_ready.SocketPublication.from_command(command)
    publication.staging.write_text("owned")
    publication.publish()
    successor = tmp_path / "successor"
    successor.write_text("replacement")
    os.replace(successor, target)
    publication.cleanup()
    assert target.read_text() == "replacement"

    # Replacing the target with a symlink—even one pointing to the moved
    # original inode—must not be followed or unlinked by cleanup.
    publication = code_server_ready.SocketPublication.from_command(command)
    publication.prepare()
    publication.staging.write_text("owned-again")
    publication.publish()
    relocated = tmp_path / "relocated"
    os.replace(target, relocated)
    target.symlink_to(relocated)
    publication.cleanup()
    assert target.is_symlink()
    assert target.read_text() == "owned-again"


def test_socket_publication_records_identity_before_replacing_target(
    code_server_ready, tmp_path, monkeypatch
):
    target = tmp_path / "socket"
    command = ["code-server", "--socket", str(target)]
    real_replace = code_server_ready.os.replace

    # Case 1: an external process replaces target immediately after os.replace.
    publication = code_server_ready.SocketPublication.from_command(command)
    publication.prepare()
    publication.staging.write_text("owned")
    successor = tmp_path / "successor"
    successor.write_text("replacement")

    def replace_then_supersede(src, dst):
        real_replace(src, dst)
        real_replace(successor, dst)

    monkeypatch.setattr(code_server_ready.os, "replace", replace_then_supersede)
    publication.publish()
    monkeypatch.setattr(code_server_ready.os, "replace", real_replace)

    publication.cleanup()
    assert target.read_text() == "replacement"

    # Case 2: an external process unlinks target immediately after os.replace;
    # publish() must not fail with FileNotFoundError and cleanup() must tolerate
    # the already-missing target.
    publication = code_server_ready.SocketPublication.from_command(command)
    publication.prepare()
    publication.staging.write_text("owned")

    def replace_then_unlink(src, dst):
        real_replace(src, dst)
        Path(dst).unlink()

    monkeypatch.setattr(code_server_ready.os, "replace", replace_then_unlink)
    publication.publish()
    monkeypatch.setattr(code_server_ready.os, "replace", real_replace)

    real_release = publication._release_published
    released_under_lock = False

    def release_checking_lock():
        nonlocal released_under_lock
        probe_fd = os.open(publication._lock_path, os.O_RDWR | os.O_CLOEXEC)
        try:
            with pytest.raises(BlockingIOError):
                code_server_ready.fcntl.flock(
                    probe_fd,
                    code_server_ready.fcntl.LOCK_EX | code_server_ready.fcntl.LOCK_NB,
                )
        finally:
            os.close(probe_fd)
        released_under_lock = True
        real_release()

    publication._release_published = release_checking_lock
    publication.cleanup()
    assert released_under_lock
    assert not target.exists()


def test_socket_publication_cleanup_remains_retryable_after_unlink_error(
    code_server_ready, tmp_path, monkeypatch
):
    target = tmp_path / "socket"
    publication = code_server_ready.SocketPublication.from_command(
        ["code-server", "--socket", str(target)]
    )
    publication.prepare()
    publication.staging.write_text("owned")
    publication.publish()

    real_unlink = Path.unlink
    failed_once = False

    def fail_first_target_unlink(path, *args, **kwargs):
        nonlocal failed_once
        if path == target and not failed_once:
            failed_once = True
            raise PermissionError("simulated transient failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_first_target_unlink)
    with pytest.raises(PermissionError):
        publication.cleanup()
    assert target.read_text() == "owned"

    # Retrying cleanup after the error clears must still remove the owned target.
    publication.cleanup()
    assert not target.exists()

    # A failed re-prepare must also retain ownership so cleanup can still remove it.
    publication.staging.write_text("owned-again")
    publication.publish()
    failed_once = False
    with pytest.raises(PermissionError):
        publication.prepare()
    assert target.read_text() == "owned-again"
    publication.cleanup()
    assert not target.exists()


def test_socket_publication_pins_inode_until_cleanup_releases_ownership(code_server_ready):
    socket_dir = Path(tempfile.mkdtemp(prefix="jupyter-server-proxy-", dir="/tmp"))
    try:
        target = socket_dir / "socket"
        first = code_server_ready.SocketPublication(
            ["code-server"], target, socket_dir / ".socket.first.starting"
        )
        second = code_server_ready.SocketPublication(
            ["code-server"], target, socket_dir / ".socket.second.starting"
        )

        with socket.socket(socket.AF_UNIX) as first_sock:
            first_sock.bind(str(first.staging))
            first.publish()
            first_stat = target.lstat()
            pinned_fd = first._published_fd
            assert pinned_fd is not None

        # A successor prepares and removes the first socket before creating its
        # own. Because first still holds an O_PATH descriptor to its inode, the
        # filesystem cannot reuse that inode for any newly created socket.
        second.prepare()
        assert not target.exists()

        created = []
        try:
            for index in range(32):
                probe = socket_dir / f".probe.{index}"
                sock = socket.socket(socket.AF_UNIX)
                sock.bind(str(probe))
                created.append((sock, probe))
                probe_stat = probe.lstat()
                assert (probe_stat.st_dev, probe_stat.st_ino) != (
                    first_stat.st_dev,
                    first_stat.st_ino,
                )
        finally:
            for sock, probe in created:
                sock.close()
                probe.unlink(missing_ok=True)

        with socket.socket(socket.AF_UNIX) as second_sock:
            second_sock.bind(str(second.staging))
            second_stat = second.staging.lstat()
            assert (second_stat.st_dev, second_stat.st_ino) != (
                first_stat.st_dev,
                first_stat.st_ino,
            )
            second.publish()

            first.cleanup()
            assert first._published_fd is None
            with pytest.raises(OSError):
                os.fstat(pinned_fd)

            assert target.is_socket()
            current_stat = target.lstat()
            assert (current_stat.st_dev, current_stat.st_ino) == (
                second_stat.st_dev,
                second_stat.st_ino,
            )
            second.cleanup()
            assert not target.exists()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_socket_publication_serializes_cleanup_against_successor_publish(
    code_server_ready, monkeypatch
):
    socket_dir = Path(tempfile.mkdtemp(prefix="jupyter-server-proxy-", dir="/tmp"))
    try:
        target = socket_dir / "socket"
        first = code_server_ready.SocketPublication(
            ["code-server"], target, socket_dir / ".socket.first.starting"
        )
        second = code_server_ready.SocketPublication(
            ["code-server"], target, socket_dir / ".socket.second.starting"
        )

        with socket.socket(socket.AF_UNIX) as first_sock, socket.socket(socket.AF_UNIX) as second_sock:
            first_sock.bind(str(first.staging))
            second_sock.bind(str(second.staging))
            second_stat = second.staging.lstat()

            first.publish()

            checked_identity = threading.Event()
            allow_unlink = threading.Event()
            successor_attempting_lock = threading.Event()
            successor_finished = threading.Event()
            errors = []

            real_identity = first._identity
            real_flock = code_server_ready.fcntl.flock
            real_unlink = Path.unlink
            publish_thread_id: list[int | None] = [None]
            probed_lock_at_unlink = False

            def assert_lock_held():
                probe_fd = os.open(first._lock_path, os.O_RDWR | os.O_CLOEXEC)
                try:
                    with pytest.raises(BlockingIOError):
                        real_flock(
                            probe_fd,
                            code_server_ready.fcntl.LOCK_EX
                            | code_server_ready.fcntl.LOCK_NB,
                        )
                finally:
                    os.close(probe_fd)

            def pausing_identity(path):
                result = real_identity(path)
                if path == target:
                    checked_identity.set()
                    assert allow_unlink.wait(timeout=5)
                return result

            def instrumented_flock(fd, operation):
                if (
                    operation == code_server_ready.fcntl.LOCK_EX
                    and threading.get_ident() == publish_thread_id[0]
                ):
                    successor_attempting_lock.set()
                return real_flock(fd, operation)

            def instrumented_unlink(path, *args, **kwargs):
                nonlocal probed_lock_at_unlink
                if path == target:
                    assert_lock_held()
                    probed_lock_at_unlink = True
                return real_unlink(path, *args, **kwargs)

            first._identity = pausing_identity
            monkeypatch.setattr(code_server_ready.fcntl, "flock", instrumented_flock)
            monkeypatch.setattr(Path, "unlink", instrumented_unlink)

            def run_cleanup():
                try:
                    first.cleanup()
                except BaseException as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            def run_successor_publish():
                try:
                    publish_thread_id[0] = threading.get_ident()
                    second.publish()
                    successor_finished.set()
                except BaseException as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            cleanup_thread = threading.Thread(target=run_cleanup)
            publish_thread = threading.Thread(target=run_successor_publish)
            cleanup_thread.start()
            assert checked_identity.wait(timeout=5)

            # Confirm cleanup holds the exclusive kernel lock while paused
            # between checking identity and unlinking.
            assert_lock_held()

            # While the older launcher holds the target lock between checking
            # identity and unlinking, the successor must block inside flock()
            # rather than publish into the path that is about to be unlinked.
            publish_thread.start()
            assert successor_attempting_lock.wait(timeout=5)
            assert not successor_finished.wait(timeout=0.05)

            allow_unlink.set()
            cleanup_thread.join(timeout=5)
            publish_thread.join(timeout=5)
            assert not cleanup_thread.is_alive()
            assert not publish_thread.is_alive()
            assert not errors
            assert probed_lock_at_unlink
            assert successor_finished.is_set()
            assert target.is_socket()
            current_stat = target.lstat()
            assert (current_stat.st_dev, current_stat.st_ino) == (
                second_stat.st_dev,
                second_stat.st_ino,
            )
            second.cleanup()
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)


def test_launcher_is_installed_executable():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    assert "install -m 0755 /tmp/jupyter/code_server_ready.py /opt/neurodesktop/code_server_ready.py" in dockerfile


def test_ensure_extension_auto_update_disabled_merges_only_missing_keys(
    code_server_ready, tmp_path
):
    data_dir = tmp_path / "code-server"
    settings_path = data_dir / "User" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps({"update.mode": "none", "editor.tabSize": 2}) + "\n",
        encoding="utf-8",
    )

    assert code_server_ready.ensure_extension_auto_update_disabled(data_dir) is True
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    assert updated == {
        "update.mode": "none",
        "editor.tabSize": 2,
        "extensions.autoUpdate": False,
        "extensions.autoCheckUpdates": False,
    }
    # Second call is a no-op once both keys are present.
    assert code_server_ready.ensure_extension_auto_update_disabled(data_dir) is False


def test_ensure_extension_auto_update_disabled_respects_user_override_and_jsonc(
    code_server_ready, tmp_path
):
    opt_in_dir = tmp_path / "opt-in"
    opt_in_settings = opt_in_dir / "User" / "settings.json"
    opt_in_settings.parent.mkdir(parents=True)
    opt_in_settings.write_text(
        json.dumps({"extensions.autoUpdate": True}),
        encoding="utf-8",
    )

    assert code_server_ready.ensure_extension_auto_update_disabled(opt_in_dir) is True
    assert json.loads(opt_in_settings.read_text(encoding="utf-8")) == {
        "extensions.autoUpdate": True,
        "extensions.autoCheckUpdates": False,
    }

    jsonc_dir = tmp_path / "jsonc"
    jsonc_settings = jsonc_dir / "User" / "settings.json"
    jsonc_settings.parent.mkdir(parents=True)
    raw_jsonc = '// user comment\n{"editor.fontSize": 14,}\n'
    jsonc_settings.write_text(raw_jsonc, encoding="utf-8")

    assert code_server_ready.ensure_extension_auto_update_disabled(jsonc_dir) is False
    assert jsonc_settings.read_text(encoding="utf-8") == raw_jsonc

    symlink_dir = tmp_path / "symlink"
    target = tmp_path / "external-settings.json"
    target.write_text('{"editor.fontSize": 12}\n', encoding="utf-8")
    (symlink_dir / "User").mkdir(parents=True)
    (symlink_dir / "User" / "settings.json").symlink_to(target)

    assert code_server_ready.ensure_extension_auto_update_disabled(symlink_dir) is False
    assert json.loads(target.read_text(encoding="utf-8")) == {"editor.fontSize": 12}


def test_prune_obsolete_extensions_removes_only_safe_obsolete_entries(
    code_server_ready, tmp_path
):
    ext_dir = tmp_path / "extensions"
    ext_dir.mkdir()
    obsolete_pkg = ext_dir / "openai.chatgpt-1.0.0-linux-x64"
    obsolete_pkg.mkdir()
    (obsolete_pkg / "payload.bin").write_text("stale", encoding="utf-8")

    active_pkg = ext_dir / "openai.chatgpt-2.0.0-linux-x64"
    active_pkg.mkdir()
    (active_pkg / "payload.bin").write_text("active", encoding="utf-8")

    outside = tmp_path / "outside-keep"
    outside.mkdir()
    (outside / "important.txt").write_text("keep", encoding="utf-8")
    symlink_entry = ext_dir / "symlinked.ext-1.0.0"
    symlink_entry.symlink_to(outside)

    (ext_dir / ".obsolete").write_text(
        json.dumps(
            {
                "openai.chatgpt-1.0.0-linux-x64": True,
                "already.gone-0.1.0": True,
                "../outside-keep": True,
                "symlinked.ext-1.0.0": True,
                "openai.chatgpt-2.0.0-linux-x64": False,
            }
        ),
        encoding="utf-8",
    )

    removed = code_server_ready.prune_obsolete_extensions(ext_dir)
    assert removed == 1
    assert not obsolete_pkg.exists()
    assert active_pkg.exists()
    assert outside.exists() and (outside / "important.txt").read_text(encoding="utf-8") == "keep"
    assert symlink_entry.is_symlink()
    remaining = json.loads((ext_dir / ".obsolete").read_text(encoding="utf-8"))
    assert "openai.chatgpt-1.0.0-linux-x64" not in remaining
    assert "already.gone-0.1.0" not in remaining
    assert remaining["../outside-keep"] is True
    assert remaining["symlinked.ext-1.0.0"] is True
    assert remaining["openai.chatgpt-2.0.0-linux-x64"] is False


def test_prune_obsolete_extensions_unlinks_empty_obsolete_file(
    code_server_ready, tmp_path
):
    ext_dir = tmp_path / "extensions"
    ext_dir.mkdir()
    old = ext_dir / "anthropic.claude-code-1.0.0"
    old.mkdir()
    (ext_dir / ".obsolete").write_text(
        json.dumps({"anthropic.claude-code-1.0.0": True}),
        encoding="utf-8",
    )

    assert code_server_ready.prune_obsolete_extensions(ext_dir) == 1
    assert not old.exists()
    assert not (ext_dir / ".obsolete").exists()


def test_prune_cached_vsix_trash_clears_entries_without_following_symlinks(
    code_server_ready, tmp_path
):
    data_dir = tmp_path / "code-server"
    trash_dir = data_dir / "CachedExtensionVSIXs" / ".trash"
    trash_dir.mkdir(parents=True)
    vsix_file = trash_dir / "openai.chatgpt-1.0.0"
    vsix_file.write_bytes(b"vsix")
    nested_dir = trash_dir / "partial-extract"
    nested_dir.mkdir()
    (nested_dir / "file.txt").write_text("tmp", encoding="utf-8")

    outside = tmp_path / "outside-target"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    (trash_dir / "link-to-outside").symlink_to(outside)

    removed = code_server_ready.prune_cached_vsix_trash(data_dir)
    assert removed == 3
    assert list(trash_dir.iterdir()) == []
    assert outside.exists() and (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_cli_prune_modes_and_launcher_cleanup_before_exec(tmp_path):
    data_dir = tmp_path / "data"
    ext_dir = data_dir / "extensions"
    trash_dir = data_dir / "CachedExtensionVSIXs" / ".trash"
    settings_path = data_dir / "User" / "settings.json"
    ext_dir.mkdir(parents=True)
    trash_dir.mkdir(parents=True)
    settings_path.parent.mkdir(parents=True)

    settings_path.write_text('{"update.mode": "none"}\n', encoding="utf-8")
    stale_ext = ext_dir / "openai.chatgpt-0.9.0"
    stale_ext.mkdir()
    (ext_dir / ".obsolete").write_text('{"openai.chatgpt-0.9.0": true}', encoding="utf-8")
    (trash_dir / "openai.chatgpt-0.9.0").write_bytes(b"stale")

    # --prune-vsix-trash touches only .trash, leaving settings and .obsolete intact.
    subprocess.run(
        [str(LAUNCHER), "--prune-vsix-trash", "--user-data-dir", str(data_dir)],
        check=True,
    )
    assert list(trash_dir.iterdir()) == []
    assert stale_ext.exists()
    assert "extensions.autoUpdate" not in json.loads(settings_path.read_text(encoding="utf-8"))

    # --prune-extensions cleans .obsolete, .trash, and disables auto-updates.
    (trash_dir / "anthropic.claude-code-0.9.0").write_bytes(b"stale")
    subprocess.run(
        [str(LAUNCHER), "--prune-extensions", "--user-data-dir", str(data_dir)],
        check=True,
    )
    assert not stale_ext.exists()
    assert not (ext_dir / ".obsolete").exists()
    assert list(trash_dir.iterdir()) == []
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    assert updated["extensions.autoUpdate"] is False
    assert updated["extensions.autoCheckUpdates"] is False


def test_launcher_cleans_extension_storage_before_starting_code_server(tmp_path):
    data_dir = tmp_path / "user-data"
    ext_dir = data_dir / "extensions"
    trash_dir = data_dir / "CachedExtensionVSIXs" / ".trash"
    settings_path = data_dir / "User" / "settings.json"
    ext_dir.mkdir(parents=True)
    trash_dir.mkdir(parents=True)
    settings_path.parent.mkdir(parents=True)

    settings_path.write_text('{"update.mode": "none"}\n', encoding="utf-8")
    stale_ext = ext_dir / "openai.chatgpt-1.0.0"
    stale_ext.mkdir()
    (ext_dir / ".obsolete").write_text('{"openai.chatgpt-1.0.0": true}', encoding="utf-8")
    (trash_dir / "stale.vsix").write_bytes(b"stale")

    # Fake code-server verifies cleanup already completed before it starts.
    fake = tmp_path / "fake-code-server"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"data = Path({str(data_dir)!r})\n"
        "assert not (data / 'extensions' / 'openai.chatgpt-1.0.0').exists()\n"
        "assert not (data / 'extensions' / '.obsolete').exists()\n"
        "assert list((data / 'CachedExtensionVSIXs' / '.trash').iterdir()) == []\n"
        "cfg = json.loads((data / 'User' / 'settings.json').read_text())\n"
        "assert cfg['extensions.autoUpdate'] is False\n"
        "assert cfg['extensions.autoCheckUpdates'] is False\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    socket_dir = Path(tempfile.mkdtemp(prefix="jupyter-server-proxy-", dir="/tmp"))
    try:
        endpoint = socket_dir / "socket"
        result = subprocess.run(
            [
                str(LAUNCHER),
                str(fake),
                "--user-data-dir",
                str(data_dir),
                "--socket",
                str(endpoint),
            ],
            check=False,
        )
        assert result.returncode == 0
    finally:
        shutil.rmtree(socket_dir, ignore_errors=True)
