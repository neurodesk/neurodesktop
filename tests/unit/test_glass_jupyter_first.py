"""Jupyter and desktop share preparation, not a display dependency."""
import configparser
import socket
import stat

import pytest

from testlib import load_source_module, repo_path


def test_preparation_runs_existing_hooks_without_launching_display(monkeypatch):
    runtime = load_source_module("glass_prepare", "/opt/neurodesktop/glass/runtime.py",
                                 "config/glass/runtime.py")
    env = {"HOME": "/home/jovyan", "NEURODESKTOP_RUNTIME": "glass"}
    monkeypatch.setattr(runtime, "environment", lambda: env)
    calls = []
    monkeypatch.setattr(runtime.subprocess, "run", lambda args, **kw: calls.append((args, kw)))
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(
        AssertionError("preparation must not start Xorg")))
    runtime.prepare()
    assert len(calls) == 2
    assert calls[0][0] == ["/bin/bash", "/usr/local/bin/before-notebook.d/before_notebook.sh"]
    assert calls[1][0][-1] == "prepare"
    assert "--reuid=1000" in calls[1][0]
    assert all(kw["env"] == env and kw["check"] for _, kw in calls)


def test_systemd_dependencies_do_not_start_desktop_with_jupyter():
    def unit(name):
        parser = configparser.ConfigParser(strict=False)
        parser.read(repo_path(f"config/glass/{name}.service"))
        return parser
    jupyter = unit("neurodesktop-jupyter")
    desktop = unit("neurodesktop-glass")
    prepare = unit("neurodesktop-prepare")
    virgl_unit = unit("neurodesktop-virgl")
    for service in (jupyter, desktop):
        assert service["Unit"]["Requires"].split() == ["neurodesktop-prepare.service"]
        assert "neurodesktop-glass.service" not in service["Unit"]["After"].split()
    assert "neurodesktop-virgl.service" not in jupyter["Unit"].get("Wants", "").split()
    assert "neurodesktop-virgl.service" not in jupyter["Unit"].get("After", "").split()
    assert "neurodesktop-virgl.service" in desktop["Unit"]["Wants"].split()
    assert "neurodesktop-virgl.service" in desktop["Unit"]["After"].split()
    assert "neurodesktop-virgl.service" not in desktop["Unit"]["Requires"].split()
    assert virgl_unit["Unit"]["PartOf"].split() == ["neurodesktop-glass.service"]
    assert virgl_unit["Unit"]["StartLimitIntervalSec"] == "120s"
    assert virgl_unit["Unit"]["StartLimitBurst"] == "3"
    assert virgl_unit["Service"]["User"] == "jovyan"
    assert virgl_unit["Service"]["SupplementaryGroups"] == "render"
    assert virgl_unit["Service"]["NoNewPrivileges"] == "yes"
    assert virgl_unit["Service"]["RuntimeDirectoryMode"] == "0700"
    assert virgl_unit["Service"]["UMask"] == "0077"
    assert "virgl.py check" in virgl_unit["Service"]["ExecCondition"]
    assert "virgl.py serve" in virgl_unit["Service"]["ExecStart"]
    assert "virgl.py wait-ready" in virgl_unit["Service"]["ExecStartPost"]
    assert virgl_unit["Service"]["TimeoutStartSec"] == "15s"
    for name in ("neurodesktop-glass", "neurodesktop-jupyter"):
        text = repo_path(f"config/glass/{name}.service").read_text()
        assert "Environment=PATH=/opt/neurodesktop/glass/bin:" in text
    assert prepare["Service"]["Type"] == "oneshot"
    assert prepare["Service"]["RemainAfterExit"] == "yes"


def test_xorg_environment_isolates_root_cache_from_user_home(tmp_path):
    runtime = load_source_module("glass_xorg_env", "/opt/neurodesktop/glass/runtime.py",
                                 "config/glass/runtime.py")
    user_env = {
        "HOME": "/home/jovyan",
        "USER": "jovyan",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "XAUTHORITY": "/run/user/1000/neurodesktop/Xauthority",
        "DISPLAY": ":0",
        "NEURODESKTOP_RUNTIME": "glass",
        "MESA_SHADER_CACHE_DIR": "/home/jovyan/.cache/mesa_shader_cache",
        "MESA_GLSL_CACHE_DIR": "/home/jovyan/.cache/mesa_glsl_cache",
    }
    cache_root = tmp_path / "neurodesktop-xorg"
    xorg_env = runtime.xorg_environment(user_env, cache_root=cache_root)

    assert xorg_env["HOME"] == "/root"
    assert xorg_env["USER"] == "root"
    assert xorg_env["XDG_CACHE_HOME"] == str(cache_root / "cache")
    assert xorg_env["XAUTHORITY"] == "/run/user/1000/neurodesktop/Xauthority"
    assert xorg_env["DISPLAY"] == ":0"
    assert "XDG_RUNTIME_DIR" not in xorg_env
    assert "MESA_SHADER_CACHE_DIR" not in xorg_env
    assert "MESA_GLSL_CACHE_DIR" not in xorg_env
    assert stat.S_IMODE(cache_root.stat().st_mode) == 0o700
    assert stat.S_IMODE((cache_root / "cache").stat().st_mode) == 0o700
    # Caller's user session environment must remain untouched.
    assert user_env["HOME"] == "/home/jovyan"
    assert user_env["XDG_RUNTIME_DIR"] == "/run/user/1000"


def test_xorg_environment_rejects_symlink_or_non_directory_cache_root(monkeypatch, tmp_path):
    runtime = load_source_module("glass_xorg_env_err", "/opt/neurodesktop/glass/runtime.py",
                                 "config/glass/runtime.py")
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    symlink_root = tmp_path / "link-root"
    symlink_root.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        runtime.xorg_environment({"HOME": "/home/jovyan"}, cache_root=symlink_root)

    file_root = tmp_path / "file-root"
    file_root.write_text("not a dir", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsafe"):
        runtime.xorg_environment({"HOME": "/home/jovyan"}, cache_root=file_root)

    dir_root = tmp_path / "dir-root"
    dir_root.mkdir(mode=0o700)
    (dir_root / "cache").symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        runtime.xorg_environment({"HOME": "/home/jovyan"}, cache_root=dir_root)

    wrong_owner_root = tmp_path / "wrong-owner"
    wrong_owner_root.mkdir(mode=0o700)
    monkeypatch.setattr(runtime.os, "geteuid", lambda: wrong_owner_root.stat().st_uid + 1)
    with pytest.raises(ValueError, match="Unsafe"):
        runtime.xorg_environment({"HOME": "/home/jovyan"}, cache_root=wrong_owner_root)


def test_session_passes_isolated_env_to_xorg_and_user_env_to_desktop(monkeypatch, tmp_path):
    runtime = load_source_module("glass_session_env", "/opt/neurodesktop/glass/runtime.py",
                                 "config/glass/runtime.py")
    user_env = {
        "HOME": "/home/jovyan",
        "USER": "jovyan",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "XAUTHORITY": "/run/user/1000/neurodesktop/Xauthority",
        "DISPLAY": ":0",
        "NEURODESKTOP_RUNTIME": "glass",
    }
    xorg_root = tmp_path / "xorg-rt"
    sock_path = tmp_path / "X0"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    try:
        monkeypatch.setattr(runtime, "environment", lambda: user_env)
        monkeypatch.setattr(runtime, "XORG_RUNTIME_DIR", xorg_root)
        real_path = runtime.Path
        monkeypatch.setattr(
            runtime,
            "Path",
            lambda p: sock_path if str(p) == "/tmp/.X11-unix/X0" else real_path(p),
        )
        popen_calls = []

        class _FakeProc:
            def poll(self):
                return None

        def fake_popen(args, **kw):
            popen_calls.append((args, kw))
            return _FakeProc()

        exec_calls = []
        monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(runtime.os, "execvpe", lambda prog, argv, env: exec_calls.append((prog, argv, env)))

        runtime.session()
    finally:
        srv.close()

    assert len(popen_calls) == 1
    xorg_argv, xorg_kw = popen_calls[0]
    assert xorg_argv[0] == "/usr/lib/xorg/Xorg"
    assert xorg_kw["env"]["HOME"] == "/root"
    assert xorg_kw["env"]["USER"] == "root"
    assert xorg_kw["env"]["XDG_CACHE_HOME"] == str(xorg_root / "cache")
    assert "XDG_RUNTIME_DIR" not in xorg_kw["env"]

    assert len(exec_calls) == 1
    prog, argv, desktop_env = exec_calls[0]
    assert prog == "/usr/bin/setpriv"
    assert "--reuid=1000" in argv
    assert desktop_env["HOME"] == "/home/jovyan"
    assert desktop_env["USER"] == "jovyan"
    assert desktop_env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert "XDG_CACHE_HOME" not in desktop_env
