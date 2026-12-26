"""Checkout tests for user-level home file preparation (config/jupyter/prepare_home.sh)."""

import os
from pathlib import Path
import stat
import subprocess
import tempfile

import pytest

from testlib import repo_path


PREPARE_HOME = repo_path("config/jupyter/prepare_home.sh")
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


def _run_prepare_home(home, *, args=(), script=PREPARE_HOME, check=True, **env):
    run_env = {
        "PATH": SYSTEM_PATH,
        "NB_USER": "jovyan",
        **env,
    }
    if home is not None:
        run_env["HOME"] = str(home)
    return subprocess.run(
        ["/bin/bash", str(script), *args],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=5,
        check=check,
    )


@pytest.mark.parametrize("linked_home", [False, True], ids=["direct-home", "symlinked-home"])
def test_prepare_home_creates_and_updates_bashrc_idempotently(tmp_path, linked_home):
    real_home = tmp_path / "home with spaces"
    real_home.mkdir()
    if linked_home:
        home = tmp_path / "linked-home"
        home.symlink_to(real_home, target_is_directory=True)
    else:
        home = real_home

    first = _run_prepare_home(home)
    bashrc = real_home / ".bashrc"
    content = bashrc.read_text(encoding="utf-8")
    assert not first.stderr
    assert "if [ -f '/usr/share/module.sh' ]; then source /usr/share/module.sh; fi" in content
    assert "# Neurodesk persistent bash history" in content

    os.utime(bashrc, ns=(100_000_000_000, 200_000_000_000))
    before = bashrc.stat()
    second = _run_prepare_home(home)
    after = bashrc.stat()
    assert not second.stderr
    assert bashrc.read_text(encoding="utf-8") == content
    assert (after.st_mtime_ns, after.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns)


def test_prepare_home_preserves_existing_bashrc_content_and_mode(tmp_path):
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
    bashrc.chmod(0o640)

    _run_prepare_home(tmp_path)
    content = bashrc.read_text(encoding="utf-8")
    _run_prepare_home(tmp_path)

    assert content.startswith("export USER_SETTING=keep_me\n")
    assert content.count("if [ -f '/usr/share/module.sh' ]; then source /usr/share/module.sh; fi") == 1
    assert content.count("# Neurodesk persistent bash history") == 1
    assert bashrc.read_text(encoding="utf-8") == content
    assert stat.S_IMODE(bashrc.stat().st_mode) == 0o640


@pytest.mark.parametrize("root_start", [True, False], ids=["root-start", "nonroot-start"])
@pytest.mark.parametrize("dangling", [False, True], ids=["existing-target", "dangling-target"])
def test_prepare_home_bashrc_symlink_behavior(tmp_path, root_start, dangling):
    if not root_start and os.geteuid() == 0:
        pytest.skip("Non-root symlink-following test requires an unprivileged runner")

    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "shell-settings"
    if not dangling:
        target.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
        target.chmod(0o640)
        os.utime(target, ns=(100_000_000_000, 200_000_000_000))
        before = target.stat()
    bashrc = home / ".bashrc"
    bashrc.symlink_to(target)

    args = ("--no-follow-bashrc-symlink",) if root_start else ()
    result = _run_prepare_home(home, args=args)

    assert bashrc.is_symlink()
    assert bashrc.readlink() == target
    if root_start:
        assert "[WARN]" in result.stdout
        if dangling:
            assert not target.exists()
        else:
            after = target.stat()
            assert target.read_text(encoding="utf-8") == "export USER_SETTING=keep_me\n"
            assert (after.st_mtime_ns, after.st_ctime_ns) == (
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
    else:
        assert target.is_file()
        updated = target.read_text(encoding="utf-8")
        assert "# Neurodesk persistent bash history" in updated
        if not dangling:
            assert updated.startswith("export USER_SETTING=keep_me\n")
        _run_prepare_home(home)
        assert target.read_text(encoding="utf-8") == updated


@pytest.mark.parametrize(
    "kind",
    ["fifo", "directory", "symlink-to-fifo", "symlink-to-directory"],
)
@pytest.mark.parametrize("root_start", [True, False], ids=["root-start", "nonroot-start"])
def test_prepare_home_skips_non_regular_bashrc_quickly(tmp_path, kind, root_start):
    home = tmp_path / "home"
    home.mkdir()
    bashrc = home / ".bashrc"
    if kind == "fifo":
        os.mkfifo(bashrc)
    elif kind == "directory":
        bashrc.mkdir()
    elif kind == "symlink-to-fifo":
        fifo = tmp_path / "outside.fifo"
        os.mkfifo(fifo)
        bashrc.symlink_to(fifo)
    else:
        outside_dir = tmp_path / "outside-dir"
        outside_dir.mkdir()
        bashrc.symlink_to(outside_dir, target_is_directory=True)

    args = ("--no-follow-bashrc-symlink",) if root_start else ()
    result = _run_prepare_home(home, args=args)

    assert "[WARN]" in result.stdout
    if kind == "fifo":
        assert stat.S_ISFIFO(bashrc.lstat().st_mode)
    elif kind == "directory":
        assert bashrc.is_dir() and not bashrc.is_symlink()
    else:
        assert bashrc.is_symlink()


def _make_foreign_owner_script(tmp_path):
    """Copy the script so that it treats every .bashrc as owned by another user."""
    condition = '[ ! -O "$bashrc_file" ]'
    source = PREPARE_HOME.read_text(encoding="utf-8")
    assert source.count(condition) == 1
    script = tmp_path / "prepare_home.sh"
    script.write_text(source.replace(condition, "true"), encoding="utf-8")
    return script


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can write to every file")
@pytest.mark.parametrize("mode", [0o444, 0o644, 0o664])
def test_prepare_home_replaces_readable_bashrc_of_another_user(tmp_path, mode):
    script = _make_foreign_owner_script(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    bashrc = home / ".bashrc"
    bashrc.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
    bashrc.chmod(mode)
    old_inode = bashrc.stat().st_ino

    _run_prepare_home(home, script=script)

    assert bashrc.stat().st_ino != old_inode
    assert stat.S_IMODE(bashrc.stat().st_mode) == mode | stat.S_IWUSR
    content = bashrc.read_text(encoding="utf-8")
    assert content.startswith("export USER_SETTING=keep_me\n")
    assert "# Neurodesk persistent bash history" in content
    assert [path.name for path in home.glob(".bashrc*")] == [".bashrc"]


def test_prepare_home_keeps_own_bashrc_in_place(tmp_path):
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
    inode = bashrc.stat().st_ino

    _run_prepare_home(tmp_path)

    assert bashrc.stat().st_ino == inode


def test_prepare_home_updates_bashrc_where_every_file_has_a_fixed_owner(tmp_path):
    source = PREPARE_HOME.read_text(encoding="utf-8")
    script = tmp_path / "prepare_home.sh"
    script.write_text(
        source.replace('[ ! -O "$bashrc_file" ]', "true").replace('[ -O "$copy" ]', "false"),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    home.mkdir()
    bashrc = home / ".bashrc"
    bashrc.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
    inode = bashrc.stat().st_ino

    result = _run_prepare_home(home, script=script)

    assert "[WARN] Failed to fix ownership" in result.stderr
    assert bashrc.stat().st_ino == inode
    assert "# Neurodesk persistent bash history" in bashrc.read_text(encoding="utf-8")
    assert [path.name for path in home.glob(".bashrc*")] == [".bashrc"]


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can read every file")
def test_prepare_home_keeps_unreadable_bashrc_of_another_user(tmp_path):
    script = _make_foreign_owner_script(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    bashrc = home / ".bashrc"
    bashrc.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
    bashrc.chmod(0o000)

    result = _run_prepare_home(home, script=script, check=False)

    assert result.returncode == 1
    assert "[WARN] Failed to fix ownership" in result.stderr
    assert [path.name for path in home.glob(".bashrc*")] == [".bashrc"]
    bashrc.chmod(0o600)
    assert bashrc.read_text(encoding="utf-8") == "export USER_SETTING=keep_me\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can read and write every file")
@pytest.mark.parametrize("mode", [0o000, 0o200, 0o400])
def test_prepare_home_leaves_own_bashrc_without_read_and_write_permission(tmp_path, mode):
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
    bashrc.chmod(mode)

    for _ in range(2):
        result = _run_prepare_home(tmp_path, check=False)
        assert result.returncode == 1
        assert "[WARN] Skipping" in result.stderr

    assert stat.S_IMODE(bashrc.stat().st_mode) == mode
    bashrc.chmod(0o600)
    assert bashrc.read_text(encoding="utf-8") == "export USER_SETTING=keep_me\n"


@pytest.mark.skipif(os.geteuid() != 0, reason="Requires root to change file owners")
@pytest.mark.parametrize(("group", "mode"), [(0, 0o644), (5678, 0o060)], ids=["world-readable", "group-only"])
def test_prepare_home_as_notebook_user_repairs_root_owned_bashrc(group, mode):
    # The notebook user cannot enter the private directories of tmp_path.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        home = Path(directory)
        home.chmod(0o755)
        os.chown(home, 1234, 5678)
        bashrc = home / ".bashrc"
        bashrc.write_text("export USER_SETTING=keep_me\n", encoding="utf-8")
        os.chown(bashrc, 0, group)
        bashrc.chmod(mode)

        subprocess.run(
            ["/usr/bin/setpriv", "--reuid=1234", "--regid=5678", "--clear-groups",
             "/bin/bash", "-s", "--", "--no-follow-bashrc-symlink"],
            input=PREPARE_HOME.read_text(encoding="utf-8"),
            env={"PATH": SYSTEM_PATH, "HOME": str(home), "NB_USER": "jovyan"},
            text=True, timeout=5, check=True,
        )

        metadata = bashrc.stat()
        content = bashrc.read_text(encoding="utf-8")
    assert (metadata.st_uid, metadata.st_gid) == (1234, 5678)
    assert stat.S_IMODE(metadata.st_mode) == mode | stat.S_IRUSR | stat.S_IWUSR
    assert content.startswith("export USER_SETTING=keep_me\n")
    assert "# Neurodesk persistent bash history" in content


@pytest.mark.parametrize("linked_directory", [False, True], ids=["directory", "linked-directory"])
def test_prepare_home_restricts_vnc_passwd(tmp_path, linked_directory):
    home = tmp_path / "home"
    home.mkdir()
    vnc = home / ".vnc"
    if linked_directory:
        target = tmp_path / "vnc-files"
        target.mkdir()
        vnc.symlink_to(target, target_is_directory=True)
    else:
        vnc.mkdir()
    passwd = vnc / "passwd"
    passwd.write_text("secret\n", encoding="utf-8")
    passwd.chmod(0o644)

    _run_prepare_home(home)

    assert stat.S_IMODE(passwd.stat().st_mode) == 0o600


def test_prepare_home_leaves_linked_vnc_passwd_unchanged(tmp_path):
    home = tmp_path / "home"
    (home / ".vnc").mkdir(parents=True)
    target = tmp_path / "outside"
    target.write_text("keep\n", encoding="utf-8")
    target.chmod(0o644)
    (home / ".vnc/passwd").symlink_to(target)

    _run_prepare_home(home)

    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_prepare_home_reports_vnc_passwd_it_cannot_change(tmp_path):
    home = tmp_path / "home"
    (home / ".vnc").mkdir(parents=True)
    (home / ".vnc/passwd").write_text("keep\n", encoding="utf-8")
    (home / ".vnc/passwd").chmod(0o644)
    commands = tmp_path / "commands"
    commands.mkdir()
    (commands / "chmod").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (commands / "chmod").chmod(0o755)

    result = _run_prepare_home(home, check=False, PATH=f"{commands}:{SYSTEM_PATH}")

    assert result.returncode == 1
    assert "[WARN] Failed to update permissions" in result.stderr
    assert "# Neurodesk persistent bash history" in (home / ".bashrc").read_text(encoding="utf-8")


def test_prepare_home_links_data_dir_and_preserves_conflicts(tmp_path):
    data_src = tmp_path / "data-src"
    data_src.mkdir()
    script_copy = tmp_path / "prepare_home.sh"
    script_copy.write_text(
        PREPARE_HOME.read_text(encoding="utf-8").replace(
            'local source_dir="/data"',
            f'local source_dir="{data_src}"',
        ),
        encoding="utf-8",
    )
    script_copy.chmod(0o755)

    # Fresh home links ~/data -> data_src and stays idempotent.
    home = tmp_path / "home"
    home.mkdir()
    _run_prepare_home(home, script=script_copy)
    assert (home / "data").is_symlink()
    assert (home / "data").readlink() == data_src
    _run_prepare_home(home, script=script_copy)
    assert (home / "data").readlink() == data_src

    # Existing symlink to a different location is left intact with a warning.
    other = tmp_path / "other"
    other.mkdir()
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    (other_home / "data").symlink_to(other)
    warn_link = _run_prepare_home(other_home, script=script_copy)
    assert "[WARN]" in warn_link.stdout
    assert (other_home / "data").readlink() == other

    # Existing non-symlink entry is left intact with a warning.
    file_home = tmp_path / "file-home"
    file_home.mkdir()
    (file_home / "data").mkdir()
    warn_dir = _run_prepare_home(file_home, script=script_copy)
    assert "[WARN]" in warn_dir.stdout
    assert (file_home / "data").is_dir() and not (file_home / "data").is_symlink()


@pytest.mark.parametrize("home_value", [None, ""])
def test_prepare_home_fallback_path_uses_nb_user(home_value):
    missing_user = "neurodesktop-nonexistent-home-user"
    result = _run_prepare_home(home_value, check=False, NB_USER=missing_user)
    assert result.returncode != 0
    assert f"/home/{missing_user}/.bashrc" in result.stderr


@pytest.mark.skipif(os.geteuid() != 0, reason="Requires root to create a fallback home under /home")
@pytest.mark.parametrize("home_value", [None, ""])
def test_prepare_home_creates_bashrc_in_home_fallback(home_value):
    with tempfile.TemporaryDirectory(prefix="bashrc-test-", dir="/home") as directory:
        home = Path(directory)
        _run_prepare_home(home_value, NB_USER=home.name)
        assert "# Neurodesk persistent bash history" in (home / ".bashrc").read_text(encoding="utf-8")
