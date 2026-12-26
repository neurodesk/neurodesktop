"""Exercise startup work against temporary homes without the image."""

import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

from testlib import resolve_source


def source(name):
    return resolve_source(f"/opt/neurodesktop/{name}", f"config/jupyter/{name}").read_text()


def shell(script, home, **env):
    return subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "HOME": str(home), **env},
        capture_output=True, text=True, timeout=10, check=True,
    )


def sanitizer():
    script = source("jupyterlab_startup.sh")
    return script[script.index("sanitize_jupyterlab_workspaces() {"):script.index("ensure_jupyterlab_page_config() {")]


def kernel_spec_wrapper():
    script = source("jupyterlab_startup.sh")
    start = script.index('if [ -d "${HOME}/.local/share/jupyter/kernels" ]')
    end = script.index("\nPY\nfi\n\nsanitize_jupyterlab_workspaces()", start) + len(
        "\nPY\nfi"
    )
    return script[start:end]


def test_kernel_spec_wrapper_skips_python_when_no_user_kernels_exist(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "calls"
    python = bin_dir / "python3"
    python.write_text(
        f'#!/bin/bash\necho called >> {shlex.quote(str(counter))}\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n'
    )
    python.chmod(0o755)

    shell(
        kernel_spec_wrapper(),
        home,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        JUPYTER_DATA_DIR=str(tmp_path / "absent-data"),
    )

    assert not counter.exists()


def test_lightcone_migration_skips_python_on_clean_home_and_runs_when_needed(tmp_path):
    script = source("restore_home_defaults.sh").rsplit("\nrestore_defaults", 1)[0]
    helper = tmp_path / "migrate_lightcone_plugins.py"
    marker = tmp_path / "migrated"
    helper.write_text(
        f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text(' '.join(sys.argv[1:]))\n"
    )
    patched = script.replace(
        'local helper="/opt/neurodesktop/migrate_lightcone_plugins.py"',
        f"local helper={shlex.quote(str(helper))}",
    )

    clean_home = tmp_path / "clean-home"
    clean_home.mkdir()
    shell(patched + "\nmigrate_lightcone_plugins", clean_home)
    assert not marker.exists()

    legacy_home = tmp_path / "legacy-home"
    (legacy_home / ".claude").mkdir(parents=True)
    (legacy_home / ".claude/settings.json").write_text(
        '{"enabledPlugins": {"reproduction@lightcone-research": true}}\n'
    )
    shell(patched + "\nmigrate_lightcone_plugins", legacy_home)
    assert marker.exists()
    assert str(legacy_home) in marker.read_text()

    # JSON Unicode escapes (e.g. "\u0072eproduction@lightcone-research") must also trigger Python.
    marker.unlink()
    escaped_home = tmp_path / "escaped-home"
    (escaped_home / ".claude").mkdir(parents=True)
    (escaped_home / ".claude/settings.json").write_text(
        r'{"enabledPlugins": {"\u0072eproduction@lightcone-research": true}}' + "\n"
    )
    shell(patched + "\nmigrate_lightcone_plugins", escaped_home)
    assert marker.exists()
    assert str(escaped_home) in marker.read_text()


@pytest.mark.parametrize(
    "malformed",
    [b"\xff", b"[" * 2_000, b"null", b"[]", b"42", b'"kernel"', b"true"],
    ids=["undecodable", "excessively-nested", "null", "list", "number", "string", "boolean"],
)
def test_kernel_spec_batch_isolates_malformed_files_and_wraps_once(tmp_path, malformed):
    home = tmp_path / "home"
    broken = home / ".local/share/jupyter/kernels/broken/kernel.json"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(malformed)
    data_dir = tmp_path / "jupyter data"
    valid = data_dir / "kernels/custom/kernel.json"
    valid.parent.mkdir(parents=True)
    valid.write_text(
        '{"argv": ["python", "-m", "ipykernel_launcher", "-f", '
        '"{connection_file}"], "display_name": "Custom"}'
    )

    for _ in range(2):
        shell(
            kernel_spec_wrapper(),
            home,
            JUPYTER_DATA_DIR=str(data_dir),
        )

    assert broken.read_bytes() == malformed
    assert json.loads(valid.read_text()) == {
        "argv": [
            "/opt/neurodesktop/kernel_wrapper.sh",
            "python",
            "-m",
            "ipykernel_launcher",
            "-f",
            "{connection_file}",
        ],
        "display_name": "Custom",
    }


def test_workspace_batch_preserves_valid_files_and_quarantines_invalid(tmp_path):
    workspaces = tmp_path / ".jupyter/lab/workspaces"
    workspaces.mkdir(parents=True)
    for n in range(100):
        (workspaces / f"{n}.jupyterlab-workspace").write_text('{}')
    invalid = workspaces / "bad name\nwith newline.jupyterlab-workspace"
    invalid.write_bytes(b'\xff')
    malformed = workspaces / "malformed.jupyterlab-workspace"
    malformed.write_text('{')
    deep = workspaces / "deep.jupyterlab-workspace"
    # Unclosed nesting is invalid even on Python versions that can parse
    # 2,000 balanced levels without reaching their recursion limit.
    deep.write_text("[" * 2000)
    nested = workspaces / "nested"
    nested.mkdir()
    (nested / "untouched.jupyterlab-workspace").write_text('{')
    link = workspaces / "link.jupyterlab-workspace"
    link.symlink_to(nested / "untouched.jupyterlab-workspace")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "calls"
    python = bin_dir / "python3"
    python.write_text(f'#!/bin/bash\necho called >> {shlex.quote(str(counter))}\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)

    shell(sanitizer(), tmp_path, PATH=f"{bin_dir}:{os.environ['PATH']}")

    assert counter.read_text().splitlines() == ["called"]
    assert all((workspaces / f"{n}.jupyterlab-workspace").read_text() == '{}' for n in range(100))
    assert not invalid.exists()
    assert not malformed.exists()
    assert not deep.exists()
    assert next(workspaces.glob("deep*.invalid-*")).read_text() == "[" * 2000
    assert next(workspaces.glob("bad*.invalid-*")).read_bytes() == b'\xff'
    assert next(workspaces.glob("malformed*.invalid-*")).read_text() == '{'
    assert link.is_symlink()
    assert (nested / "untouched.jupyterlab-workspace").read_text() == '{'
    shell(sanitizer(), tmp_path)
    assert len(list(workspaces.glob("*.invalid-*"))) == 3


def test_defaults_restore_missing_migrate_newer_and_preserve_current(tmp_path):
    script = source("restore_home_defaults.sh").rsplit("\nrestore_defaults", 1)[0]
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    for name in ("missing", "newer", "custom"):
        (defaults / name).write_text(f"default {name}")
        os.utime(defaults / name, (200, 200))
    (home / "newer").write_text("old")
    os.utime(home / "newer", (100, 100))
    (home / "custom").write_text("user content")
    os.utime(home / "custom", (300, 300))
    shell(script + '\nfor name in missing newer custom; do sync_file_from_defaults "$DEFAULTS/$name" "$HOME/nested/$name"; done', home, DEFAULTS=str(defaults))
    assert (home / "nested/missing").read_text() == "default missing"
    shell(script + '\nfor name in newer custom; do sync_file_from_defaults "$DEFAULTS/$name" "$HOME/$name"; done', home, DEFAULTS=str(defaults))
    assert (home / "newer").read_text() == "default newer"
    assert (home / "custom").read_text() == "user content"


def test_defaults_restore_treats_directory_prefix_as_literal(tmp_path):
    defaults = tmp_path / "defaults [image]*"
    defaults.mkdir()
    (defaults / "welcome.txt").write_text("image welcome")
    nested = defaults / "nested"
    nested.mkdir()
    (nested / "settings.json").write_text('{"theme": "dark"}')
    home = tmp_path / "home with spaces"
    home.mkdir()
    script = source("restore_home_defaults.sh").replace(
        'DEFAULTS_DIR="/opt/jovyan_defaults"',
        f"DEFAULTS_DIR={shlex.quote(str(defaults))}",
    )

    shell(script, home)

    assert (home / "welcome.txt").read_text() == "image welcome"
    assert (home / "nested/settings.json").read_text() == '{"theme": "dark"}'


def test_defaults_restore_preserves_user_managed_symlink_paths(tmp_path):
    defaults = tmp_path / "defaults"
    default_tool = defaults / ".config/tool"
    default_tool.mkdir(parents=True)
    for name in ("existing.json", "dangling.json"):
        (default_tool / name).write_text(f"image {name}")
        os.utime(default_tool / name, (200, 200))

    home = tmp_path / "home"
    home_tool = home / ".config/tool"
    home_tool.mkdir(parents=True)
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    existing = dotfiles / "existing.json"
    existing.write_text("user setting")
    os.utime(existing, (100, 100))
    (home_tool / "existing.json").symlink_to(existing)
    dangling = dotfiles / "not-created.json"
    (home_tool / "dangling.json").symlink_to(dangling)
    linked_directory = dotfiles / "linked-tool"
    linked_directory.mkdir()
    (home / ".config/linked-tool").symlink_to(linked_directory, target_is_directory=True)
    (defaults / ".config/linked-tool").mkdir()
    (defaults / ".config/linked-tool/nested.json").write_text("image nested")

    script = source("restore_home_defaults.sh").rsplit("\nrestore_defaults", 1)[0]
    sync = """
for relative in .config/tool/existing.json .config/tool/dangling.json \
    .config/linked-tool/nested.json; do
    sync_file_from_defaults "$DEFAULTS/$relative" "$HOME/$relative"
done
"""
    shell(script + sync, home, DEFAULTS=str(defaults))

    assert (home_tool / "existing.json").is_symlink()
    assert existing.read_text() == "user setting"
    assert (home_tool / "dangling.json").is_symlink()
    assert not dangling.exists()
    assert (home / ".config/linked-tool").is_symlink()
    assert not (linked_directory / "nested.json").exists()


def append_bashrc(home, defaults, calls):
    script = source("restore_home_defaults.sh").rsplit("\nrestore_defaults", 1)[0]
    return shell(script + '''
DEFAULTS_DIR="$DEFAULTS"
touch() { printf 'touch %s\\n' "$*" >> "$CALLS"; command touch "$@"; }
tee() { printf 'tee %s\\n' "$*" >> "$CALLS"; command tee "$@"; }
sudo() {
    printf 'sudo %s\\n' "$*" >> "$CALLS"
    if [ "$1" = "-n" ]; then return 0; fi
    chmod u+w "$HOME/.bashrc"
    command "$@"
}
handle_bashrc_append
''', home, DEFAULTS=str(defaults), CALLS=str(calls), SHLVL='1')


@pytest.mark.parametrize("content,mode", [
    ("user setting\n", 0o640),
    ("user setting\n", 0o440),
    ("# Neurodesk bashrc additions\nuser setting\n", 0o640),
    (None, 0o640),
], ids=["existing", "read-only", "marked", "dangling"])
def test_bashrc_append_preserves_symlink_and_target(tmp_path, content, mode):
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / ".bashrc_append").write_text("export IMAGE_SETTING=enabled\n")
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "user bashrc"
    if content is not None:
        target.write_text(content)
        target.chmod(mode)
        os.utime(target, ns=(100_000_000_000, 200_000_000_000))
        before = target.stat()
    bashrc = home / ".bashrc"
    bashrc.symlink_to(target)
    link_before = bashrc.lstat()
    calls = tmp_path / "calls"

    append_bashrc(home, defaults, calls)

    assert bashrc.is_symlink()
    link_after = bashrc.lstat()
    assert bashrc.readlink() == target
    assert link_after == link_before
    if content is None:
        assert not target.exists()
    else:
        after = target.stat()
        assert target.read_text() == content
        assert after == before
        assert (after.st_atime_ns, after.st_mtime_ns, after.st_ctime_ns) == (
            before.st_atime_ns, before.st_mtime_ns, before.st_ctime_ns,
        )
    assert not calls.exists(), calls.read_text()


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_bashrc_append_skips_special_files(tmp_path, kind):
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / ".bashrc_append").write_text("export IMAGE_SETTING=enabled\n")
    home = tmp_path / "home"
    home.mkdir()
    bashrc = home / ".bashrc"
    if kind == "fifo":
        os.mkfifo(bashrc)
    else:
        bashrc.mkdir()
    calls = tmp_path / "calls"

    append_bashrc(home, defaults, calls)

    assert not calls.exists()
    assert not bashrc.is_file()


def _file_write_metadata(path):
    """Return stat fields affected by writes or metadata mutations, ignoring atime."""
    status = path.stat()
    return (
        status.st_mode,
        status.st_ino,
        status.st_dev,
        status.st_nlink,
        status.st_uid,
        status.st_gid,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    )


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("linked_home", [False, True])
def test_bashrc_append_adds_defaults_once(tmp_path, existing, linked_home):
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / ".bashrc_append").write_text("export IMAGE_SETTING=enabled\n")
    home = tmp_path / "home"
    home.mkdir()
    if linked_home:
        link = tmp_path / "linked home"
        link.symlink_to(home, target_is_directory=True)
        home = link
    bashrc = home / ".bashrc"
    content = "export USER_SETTING=keep_me\n" if existing else ""
    if existing:
        bashrc.write_text(content)
        bashrc.chmod(0o640)
    calls = tmp_path / "calls"

    append_bashrc(home, defaults, calls)

    expected = content + "\n# Neurodesk bashrc additions\nexport IMAGE_SETTING=enabled\n"
    assert bashrc.read_text() == expected
    if existing:
        assert bashrc.stat().st_mode & 0o777 == 0o640
    # Pin atime older than mtime so relatime updates atime when the idempotent
    # check reads .bashrc, while mtime/ctime still catch any unintended write.
    os.utime(bashrc, ns=(100_000_000_000, 200_000_000_000))
    before = _file_write_metadata(bashrc)
    append_bashrc(home, defaults, calls)
    assert _file_write_metadata(bashrc) == before
    assert bashrc.read_text() == expected
    if existing:
        assert not calls.exists()
    else:
        assert calls.read_text().splitlines() == [f"touch {bashrc}"]


@pytest.mark.skipif(os.geteuid() == 0, reason="Requires unprivileged file permission enforcement")
def test_bashrc_append_retains_permission_fallback(tmp_path):
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / ".bashrc_append").write_text("export IMAGE_SETTING=enabled\n")
    home = tmp_path / "home"
    home.mkdir()
    bashrc = home / ".bashrc"
    bashrc.write_text("user setting\n")
    bashrc.chmod(0o440)
    calls = tmp_path / "calls"

    append_bashrc(home, defaults, calls)

    assert bashrc.read_text() == "user setting\n\n# Neurodesk bashrc additions\nexport IMAGE_SETTING=enabled\n"
    assert calls.read_text().splitlines() == ["sudo -n true", f"sudo tee -a {bashrc}"]
    append_bashrc(home, defaults, calls)
    assert bashrc.read_text().count("# Neurodesk bashrc additions") == 1
    assert calls.read_text().splitlines() == ["sudo -n true", f"sudo tee -a {bashrc}"]


def test_deferred_components_run_independently_and_done_waits_for_both(tmp_path):
    script = source("deferred_startup.sh")
    run = script[script.index('echo "[deferred] Starting deferred initialization..."'):]
    # CVMFS cannot finish until Slurm starts. A serial runner times out.
    stubs = '''
start_cvmfs() {
    for attempt in {1..100}; do
        if [ -f "$HOME/slurm" ]; then
            sleep 0.05
            [ ! -e "$DEFERRED_DONE" ] || exit 1
            touch "$HOME/cvmfs"
            return
        fi
        sleep 0.01
    done
    return 1
}
start_slurm() { touch "$HOME/slurm"; }
DEFERRED_DONE="$HOME/done"
'''
    shell(stubs + run, tmp_path)
    assert (tmp_path / "slurm").exists()
    assert (tmp_path / "cvmfs").exists()
    assert (tmp_path / "done").exists()


@contextmanager
def deferred_worker(home, slurm, ready=""):
    """Run the worker with *slurm* as its service and *ready* as its Jupyter probe."""
    # Move the script's own files before adding paths of the test, which may be in /tmp too.
    script = source("deferred_startup.sh").replace("/tmp/", f"{home}/")
    lock = script[script.index("DEFERRED_LOG="):script.index("# ── CVMFS ──")]
    probe = home / "ready.py"
    probe.write_text(ready)
    lock = lock.replace("/opt/neurodesktop/wait_for_jupyter.py", str(probe))
    run = script[script.index('echo "[deferred] Starting deferred initialization..."'):]
    stubs = f"start_cvmfs() {{ :; }}\nstart_slurm() {{\n{slurm}\n}}\n"
    process = subprocess.Popen(
        ["bash", "-c", lock + stubs + run],
        env={**os.environ, "HOME": str(home)}, start_new_session=True,
    )
    try:
        yield process
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # The worker and everything it started have ended.
        process.wait()


def wait_for(path):
    deadline = time.monotonic() + 10
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} did not appear"
        time.sleep(0.02)


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGKILL])
def test_deferred_startup_runs_again_after_a_stop_during_startup(tmp_path, stop):
    with deferred_worker(tmp_path, 'touch "$HOME/first"; sleep 60') as worker:
        wait_for(tmp_path / "first")
        os.killpg(worker.pid, stop)
        worker.wait(timeout=10)
    with deferred_worker(tmp_path, 'touch "$HOME/second"') as worker:
        assert worker.wait(timeout=10) == 0
    assert (tmp_path / "second").exists()


def test_deferred_startup_leaves_a_running_worker_alone(tmp_path):
    waiting = 'touch "$HOME/first"; until [ -e "$HOME/release" ]; do sleep 0.02; done'
    with deferred_worker(tmp_path, waiting) as first:
        wait_for(tmp_path / "first")
        for _ in range(2):
            with deferred_worker(tmp_path, 'touch "$HOME/second"') as second:
                assert second.wait(timeout=10) == 0
        assert not (tmp_path / "second").exists()
        assert not (tmp_path / "neurodesktop-deferred-startup.done").exists()
        (tmp_path / "release").touch()
        assert first.wait(timeout=10) == 0
    log = (tmp_path / "neurodesktop-deferred-startup.log").read_text()
    assert log.count("Already running") == 2


def test_services_do_not_hold_the_deferred_startup_lock(tmp_path):
    with deferred_worker(tmp_path, 'sleep 60 &\ntouch "$HOME/first"') as first:
        assert first.wait(timeout=10) == 0
        with deferred_worker(tmp_path, 'touch "$HOME/second"') as second:
            assert second.wait(timeout=10) == 0
    assert (tmp_path / "second").exists()


def test_jupyter_probe_does_not_hold_the_deferred_startup_lock(tmp_path):
    waiting = f'import time\nopen("{tmp_path}/probing", "w").close()\ntime.sleep(60)\n'
    with deferred_worker(tmp_path, ":", ready=waiting) as first:
        wait_for(tmp_path / "probing")
        first.kill()  # Only the worker, not its probe.
        first.wait(timeout=10)
        with deferred_worker(tmp_path, 'touch "$HOME/second"') as second:
            assert second.wait(timeout=10) == 0
    assert (tmp_path / "second").exists()


def test_unusable_deferred_startup_lock_does_not_pass_for_a_running_worker(tmp_path):
    (tmp_path / f"neurodesktop-deferred-startup.{os.geteuid()}.lock").touch()
    with deferred_worker(tmp_path, 'touch "$HOME/first"') as worker:
        assert worker.wait(timeout=10) == 0
    assert (tmp_path / "first").exists()
    assert "Could not lock" in (tmp_path / "neurodesktop-deferred-startup.log").read_text()


def test_failing_deferred_startup_lock_does_not_pass_for_a_running_worker(tmp_path, monkeypatch):
    # Some shared file systems reject the lock itself.
    commands = tmp_path / "bin"
    commands.mkdir()
    (commands / "flock").write_text("#!/bin/sh\necho 'flock: No locks available' >&2\nexit 71\n")
    (commands / "flock").chmod(0o755)
    monkeypatch.setenv("PATH", f"{commands}:{os.environ['PATH']}")
    with deferred_worker(tmp_path, 'touch "$HOME/first"') as worker:
        assert worker.wait(timeout=10) == 0
    assert (tmp_path / "first").exists()


def test_deferred_startup_ignores_the_lock_of_another_user(tmp_path):
    # Apptainer users may share the host's /tmp.
    other = tmp_path / f"neurodesktop-deferred-startup.{os.geteuid() + 1}.lock"
    other.mkdir()
    held = os.open(other, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        with deferred_worker(tmp_path, 'touch "$HOME/first"') as worker:
            assert worker.wait(timeout=10) == 0
    finally:
        os.close(held)
    assert (tmp_path / "first").exists()


def test_deferred_startup_clears_stale_done_file_before_waiting_for_jupyter(tmp_path):
    done = tmp_path / "neurodesktop-deferred-startup.done"
    done.write_text("from previous run")
    probing = repr(str(tmp_path / "probing"))
    release_probe = repr(str(tmp_path / "release-probe"))
    probe = (
        "import os, time\n"
        f"open({probing}, 'w').close()\n"
        f"while not os.path.exists({release_probe}):\n"
        "    time.sleep(0.02)\n"
    )
    waiting = (
        '[ ! -e "$DEFERRED_DONE" ] || exit 1\n'
        'touch "$HOME/started"\n'
        'until [ -e "$HOME/release" ]; do sleep 0.02; done'
    )
    with deferred_worker(tmp_path, waiting, ready=probe) as worker:
        wait_for(tmp_path / "probing")
        assert not done.exists()
        (tmp_path / "release-probe").touch()
        wait_for(tmp_path / "started")
        assert not done.exists()
        (tmp_path / "release").touch()
        assert worker.wait(timeout=10) == 0
    assert done.exists()


def test_blocked_deferred_worker_preserves_existing_done_file(tmp_path):
    waiting = 'touch "$HOME/first"; until [ -e "$HOME/release" ]; do sleep 0.02; done'
    done = tmp_path / "neurodesktop-deferred-startup.done"
    with deferred_worker(tmp_path, waiting) as first:
        wait_for(tmp_path / "first")
        done.write_text("keep")
        os.utime(done, ns=(100_000_000_000, 200_000_000_000))
        before = _file_write_metadata(done)
        with deferred_worker(tmp_path, 'touch "$HOME/second"') as second:
            assert second.wait(timeout=10) == 0
        assert done.read_text() == "keep"
        assert _file_write_metadata(done) == before
        assert not (tmp_path / "second").exists()
        (tmp_path / "release").touch()
        assert first.wait(timeout=10) == 0


def test_deferred_startup_survives_unwritable_done_file(tmp_path, monkeypatch):
    # On a shared /tmp (Apptainer), another user's marker cannot be removed or touched.
    done = tmp_path / "neurodesktop-deferred-startup.done"
    done.write_text("stale")
    commands = tmp_path / "bin"
    commands.mkdir()
    real_rm = shutil.which("rm")
    real_touch = shutil.which("touch")
    assert real_rm and real_touch
    for name, real in (("rm", real_rm), ("touch", real_touch)):
        (commands / name).write_text(
            "#!/bin/sh\n"
            'for arg in "$@"; do\n'
            f'    if [ "$arg" = {shlex.quote(str(done))} ]; then\n'
            f"        echo '{name}: Operation not permitted' >&2\n"
            "        exit 1\n"
            "    fi\n"
            "done\n"
            f'exec {shlex.quote(real)} "$@"\n'
        )
        (commands / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{commands}:{os.environ['PATH']}")

    with deferred_worker(tmp_path, 'touch "$HOME/ran"') as worker:
        assert worker.wait(timeout=10) == 0

    assert (tmp_path / "ran").exists()
    log = (tmp_path / "neurodesktop-deferred-startup.log").read_text()
    assert f"Could not remove {done}" in log
    assert f"Could not write {done}" in log


def test_home_permissions_protect_cache_and_new_ssh_files(tmp_path):
    script = source("restore_home_defaults.sh").rsplit("\nrestore_defaults", 1)[0]
    cache = tmp_path / ".config/matplotlib-mpldir"
    cache.mkdir(parents=True)
    cache.chmod(0o777)
    shell(script + '\ncreate_directories\nsetup_ssh_directory\numask 000\nmkdir "$HOME/.ssh/new"\ntouch "$HOME/.ssh/new/key"', tmp_path)
    assert cache.stat().st_mode & 0o777 == 0o700
    assert (tmp_path / ".ssh").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / ".ssh/new").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / ".ssh/new/key").stat().st_mode & 0o777 == 0o600


def test_defaults_copy_retains_privileged_ownership_repair(tmp_path):
    script = source("restore_home_defaults.sh").rsplit("\nrestore_defaults", 1)[0]
    (tmp_path / "source").write_text("default")
    stubs = '''
cp() { return 1; }
sudo() {
    if [ "$1" = "-n" ]; then return 0; fi
    if [ "$1" = "cp" ]; then command "$@"; return; fi
    printf '%s\\n' "$*" > "$HOME/repair"
}
NB_UID=1234
NB_GID=5678
sync_file_from_defaults "$HOME/source" "$HOME/destination"
'''
    shell(script + stubs, tmp_path)
    assert (tmp_path / "destination").read_text() == "default"
    assert (tmp_path / "repair").read_text().strip() == f"chown 1234:5678 {tmp_path}/destination"
