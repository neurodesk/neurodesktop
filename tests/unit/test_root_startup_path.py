"""Checkout unit tests for keeping root startup on system programs only.

These tests execute the real startup scripts (``entrypoint.sh``,
``10activate-conda-env.sh``, ``before_notebook.sh``, ``deferred_startup.sh``,
``user_entrypoint.sh``, and ``scripts/verify_root_startup_path_image.sh``) with
a directory of marker programs placed first in ``PATH``.

Because checkout unit tests do not run as UID 0, tests for the root branch
substitute ``EUID`` in temporary copies of the scripts and use stand-ins for
``start.sh``/``sudo``/Docker. They therefore do not prove real kernel UID
transitions, container runtime ``ENTRYPOINT`` resolution of ``/usr/bin/tini``,
or real conda activation inside the built image. Those end-to-end properties
are verified by ``scripts/verify_root_startup_path_image.sh`` on both amd64 and
arm64 in CI.
"""

import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from testlib import repo_path


SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
DEFAULT_INCOMING_PATH = (
    "/opt/conda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_marker_dir(tmp_path: Path, names: tuple[str, ...]) -> tuple[Path, Path]:
    """Create executable markers first on PATH that log calls before delegating."""
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(exist_ok=True)
    marker_log = tmp_path / "markers.log"
    marker_log.write_text("", encoding="utf-8")
    for name in names:
        real = shutil.which(name, path=SYSTEM_PATH)
        if real:
            body = (
                "#!/bin/sh\n"
                f'printf "%s\\n" {shlex.quote(name)} >> "$MARKER_LOG"\n'
                f'exec {shlex.quote(real)} "$@"\n'
            )
        else:
            body = (
                "#!/bin/sh\n"
                f'printf "%s\\n" {shlex.quote(name)} >> "$MARKER_LOG"\n'
                "exit 0\n"
            )
        _write_exec(marker_dir / name, body)
    return marker_dir, marker_log


def _read_markers(marker_log: Path) -> list[str]:
    return [line for line in marker_log.read_text(encoding="utf-8").splitlines() if line]


def test_marker_directory_records_unprotected_bare_lookup(tmp_path):
    """Control: a bare command with markers first in PATH is recorded."""
    marker_dir, marker_log = _make_marker_dir(tmp_path, ("stat", "date"))
    result = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-c", "stat . >/dev/null; date +%s >/dev/null"],
        env={"PATH": f"{marker_dir}:{SYSTEM_PATH}", "MARKER_LOG": str(marker_log)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.returncode == 0
    assert _read_markers(marker_log) == ["stat", "date"]


def test_dockerfile_configures_absolute_entrypoint_and_installs_wrappers():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    assert (
        'ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/opt/neurodesktop/entrypoint.sh"]'
        in dockerfile
    )
    assert 'CMD ["start-notebook.py"]' in dockerfile
    assert (
        "install -m 0755 /tmp/jupyter/10activate-conda-env.sh "
        "/usr/local/bin/before-notebook.d/10activate-conda-env.sh"
    ) in dockerfile
    assert (
        "install -m 0644 /tmp/jupyter/activate_conda_base.sh "
        "/opt/neurodesktop/activate_conda_base.sh"
    ) in dockerfile
    assert (
        "install -m 0644 -o root -g root /opt/conda/.condarc "
        "/opt/neurodesktop/default-condarc"
    ) in dockerfile
    assert (
        "install -m 0755 /tmp/jupyter/entrypoint.sh /opt/neurodesktop/entrypoint.sh"
    ) in dockerfile
    assert (
        "install -m 0755 /tmp/jupyter/user_entrypoint.sh "
        "/opt/neurodesktop/user_entrypoint.sh"
    ) in dockerfile
    assert (
        "install -m 0755 /tmp/jupyter/prepare_home.sh "
        "/opt/neurodesktop/prepare_home.sh"
    ) in dockerfile


def _prepare_entrypoint(tmp_path: Path, *, simulate_euid: bool) -> tuple[Path, Path, Path]:
    record_file = tmp_path / "start-sh-record.json"
    fake_start = _write_exec(
        tmp_path / "start.sh",
        "#!/bin/bash\n"
        "set -e\n"
        # As upstream: a nested start.sh runs its command without the user switch.
        'if [ "${_START_SH_EXECUTED}" = 1 ]; then exec "$@"; fi\n'
        "id -u >/dev/null\n"
        "stat . >/dev/null\n"
        "date +%s >/dev/null\n"
        'grep -q "" /dev/null || true\n'
        "printf 'ABC' | tr 'A-Z' 'a-z' >/dev/null\n"
        f'{shlex.quote(sys.executable)} -c '
        "'import json, os, sys; "
        "open(os.environ[\"START_RECORD\"], \"w\").write(json.dumps({"
        "\"argv\": sys.argv[1:], "
        "\"PATH\": os.environ.get(\"PATH\"), "
        "\"NB_UID\": os.environ.get(\"NB_UID\"), "
        "\"NB_GID\": os.environ.get(\"NB_GID\"), "
        "\"NEURODESKTOP_USER_PATH\": os.environ.get(\"NEURODESKTOP_USER_PATH\"), "
        "\"_NEURODESKTOP_ENV_VARS_TO_UNSET\": os.environ.get(\"_NEURODESKTOP_ENV_VARS_TO_UNSET\")"
        "}))' \"$@\"\n",
    )
    user_ep = tmp_path / "user_entrypoint.sh"
    source = repo_path("config/jupyter/entrypoint.sh").read_text(encoding="utf-8")
    source = source.replace("/usr/local/bin/start.sh", str(fake_start))
    source = source.replace("/opt/neurodesktop/user_entrypoint.sh", str(user_ep))
    if simulate_euid:
        source = source.replace('"${EUID}"', '"${TEST_EUID}"')
    entry = _write_exec(tmp_path / "entrypoint.sh", source)
    return entry, user_ep, record_file


def test_entrypoint_root_confines_path_normalizes_ids_and_wraps_command(tmp_path):
    marker_dir, marker_log = _make_marker_dir(
        tmp_path, ("start.sh", "id", "stat", "date", "grep", "tr", "sudo", "conda")
    )
    entry, user_ep, record_file = _prepare_entrypoint(tmp_path, simulate_euid=True)
    incoming = f"{marker_dir}:/custom/tools:{DEFAULT_INCOMING_PATH}"

    result = subprocess.run(
        [
            str(entry),
            "jupyter",
            "lab",
            "--ServerApp.note=hello world",
            "",
            "--help",
        ],
        env={
            "PATH": incoming,
            "MARKER_LOG": str(marker_log),
            "START_RECORD": str(record_file),
            "TEST_EUID": "0",
            "NB_UID": "01000",
            "NB_GID": "00100",
            "JUPYTER_ENV_VARS_TO_UNSET": "SECRET_A,CONDA_DEFAULT_ENV",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _read_markers(marker_log) == []
    recorded = json.loads(record_file.read_text(encoding="utf-8"))
    assert recorded["PATH"] == SYSTEM_PATH
    assert recorded["NB_UID"] == "1000"
    assert recorded["NB_GID"] == "100"
    assert recorded["NEURODESKTOP_USER_PATH"] == incoming
    assert recorded["_NEURODESKTOP_ENV_VARS_TO_UNSET"] == "SECRET_A,CONDA_DEFAULT_ENV"
    assert recorded["argv"] == [
        str(user_ep),
        "jupyter",
        "lab",
        "--ServerApp.note=hello world",
        "",
        "--help",
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("01000", "1000"),
        ("000", "0"),
        ("0", "0"),
        ("1000", "1000"),
        ("0000000000000000000000001", "1"),
        ("abc", "abc"),
        ("", ""),
    ],
)
def test_entrypoint_normalizes_zero_padded_decimal_ids(tmp_path, raw, expected):
    entry, _, record_file = _prepare_entrypoint(tmp_path, simulate_euid=True)
    result = subprocess.run(
        [str(entry), "env"],
        env={
            "PATH": DEFAULT_INCOMING_PATH,
            "START_RECORD": str(record_file),
            "TEST_EUID": "0",
            "NB_UID": raw,
            "NB_GID": raw,
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = json.loads(record_file.read_text(encoding="utf-8"))
    assert recorded["NB_UID"] == expected
    assert recorded["NB_GID"] == expected


def test_entrypoint_root_ignores_inherited_start_sh_marker(tmp_path):
    """Otherwise start.sh skips the switch to NB_USER and the command runs as root."""
    entry, user_ep, record_file = _prepare_entrypoint(tmp_path, simulate_euid=True)
    _write_exec(user_ep, "#!/bin/sh\necho 'command ran before the user switch'\n")
    result = subprocess.run(
        [str(entry), "start-notebook.py"],
        env={
            "PATH": DEFAULT_INCOMING_PATH,
            "START_RECORD": str(record_file),
            "TEST_EUID": "0",
            "_START_SH_EXECUTED": "1",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "before the user switch" not in result.stdout
    assert json.loads(record_file.read_text(encoding="utf-8"))["argv"] == [
        str(user_ep),
        "start-notebook.py",
    ]


def test_entrypoint_nonroot_execs_start_sh_directly_without_modifying_path(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("Non-root entrypoint branch requires an unprivileged test runner")
    entry, _, record_file = _prepare_entrypoint(tmp_path, simulate_euid=False)
    incoming = f"/custom/bin:{DEFAULT_INCOMING_PATH}"

    result = subprocess.run(
        [str(entry), "start-notebook.py", "--port=8889"],
        env={
            "PATH": incoming,
            "START_RECORD": str(record_file),
            "NB_UID": "05000",
            "NB_GID": "05000",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    recorded = json.loads(record_file.read_text(encoding="utf-8"))
    assert recorded["PATH"] == incoming
    assert recorded["argv"] == ["start-notebook.py", "--port=8889"]
    assert recorded["NEURODESKTOP_USER_PATH"] is None
    assert recorded["_NEURODESKTOP_ENV_VARS_TO_UNSET"] is None


def test_conda_hook_skips_only_entrypoint_root_and_activates_otherwise(tmp_path):
    marker_dir = tmp_path / "conda-bin"
    marker_dir.mkdir()
    marker_log = tmp_path / "conda.log"
    marker_log.write_text("", encoding="utf-8")
    _write_exec(
        marker_dir / "conda",
        "#!/bin/sh\n"
        'printf "conda %s\\n" "$*" >> "$MARKER_LOG"\n'
        "printf 'export CONDA_HOOK_TEST=activated\\n'\n",
    )

    hook_src = repo_path("config/jupyter/10activate-conda-env.sh").read_text(encoding="utf-8")
    root_hook = tmp_path / "root-hook.sh"
    root_hook.write_text(hook_src.replace('"${EUID}"', '"${TEST_EUID}"'), encoding="utf-8")

    # Root start via entrypoint.sh (NEURODESKTOP_USER_PATH set): returns early.
    via_entrypoint = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            f'source {shlex.quote(str(root_hook))}; printf "%s" "${{CONDA_HOOK_TEST:-unset}}"',
        ],
        env={
            "PATH": f"{marker_dir}:{SYSTEM_PATH}",
            "MARKER_LOG": str(marker_log),
            "TEST_EUID": "0",
            "NEURODESKTOP_USER_PATH": DEFAULT_INCOMING_PATH,
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert via_entrypoint.stdout == "unset"
    assert _read_markers(marker_log) == []

    # Direct start.sh root start (NEURODESKTOP_USER_PATH unset): keeps conda activation.
    direct_root = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            f'source {shlex.quote(str(root_hook))}; printf "%s" "${{CONDA_HOOK_TEST:-unset}}"',
        ],
        env={
            "PATH": f"{marker_dir}:{SYSTEM_PATH}",
            "MARKER_LOG": str(marker_log),
            "TEST_EUID": "0",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert direct_root.stdout == "activated"
    assert _read_markers(marker_log) == ["conda shell.bash hook"]

    # Non-root start: activates conda even if NEURODESKTOP_USER_PATH is unset.
    marker_log.write_text("", encoding="utf-8")
    if os.geteuid() != 0:
        user_run = subprocess.run(
            [
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                f'source {shlex.quote(str(repo_path("config/jupyter/10activate-conda-env.sh")))}; '
                'printf "%s" "${CONDA_HOOK_TEST:-unset}"',
            ],
            env={
                "PATH": f"{marker_dir}:{SYSTEM_PATH}",
                "MARKER_LOG": str(marker_log),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        assert user_run.stdout == "activated"
        assert _read_markers(marker_log) == ["conda shell.bash hook"]


def _run_before_notebook(
    tmp_path: Path,
    *,
    with_user_path: bool,
    eager_cvmfs: bool = False,
    prepare_home_status: int = 0,
    cvmfs_cache_status: int = 0,
    apptainer: bool = False,
    euid: str = "0",
):
    marker_dir, marker_log = _make_marker_dir(
        tmp_path,
        (
            "date",
            "stat",
            "touch",
            "chown",
            "rm",
            "readlink",
            "ln",
            "mountpoint",
            "grep",
            "tr",
            "cat",
            "awk",
            "curl",
            "sudo",
            "ls",
            "uname",
            "chmod",
            "runuser",
        ),
    )
    home = tmp_path / "home"
    home.mkdir()
    opt_dir = tmp_path / "opt"
    opt_dir.mkdir()
    for name in (
        "environment_variables.sh",
        "detect_resource_limits.sh",
        "guard_ollama_host.sh",
        "host_slurm_environment.sh",
    ):
        (opt_dir / name).write_text(
            repo_path(f"config/jupyter/{name}").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (opt_dir / name).chmod(0o755)

    security_record = tmp_path / "security-calls.jsonl"
    _write_exec(
        opt_dir / "startup_security.py",
        "#!/usr/bin/python3\n"
        "import json, os, sys\n"
        'with open(os.environ["SECURITY_RECORD"], "a") as stream:\n'
        '    stream.write(json.dumps({"argv": sys.argv[1:], "PATH": os.environ.get("PATH")}) + "\\n")\n'
        'if sys.argv[1:2] == ["cvmfs-cache"]:\n'
        '    raise SystemExit(int(os.environ.get("CVMFS_CACHE_STATUS", "0")))\n',
    )
    prepare_home_record = tmp_path / "prepare-home-calls.jsonl"
    _write_exec(
        opt_dir / "prepare_home.sh",
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        'with open(os.environ["PREPARE_HOME_RECORD"], "a") as stream:\n'
        '    stream.write(json.dumps({'
        '"argv": sys.argv[1:], '
        '"HOME": os.environ.get("HOME"), '
        '"NB_USER": os.environ.get("NB_USER"), '
        '"PATH": os.environ.get("PATH")'
        '}) + "\\n")\n'
        'raise SystemExit(int(os.environ.get("PREPARE_HOME_STATUS", "0")))\n',
    )
    runuser_record = tmp_path / "runuser-calls.jsonl"
    fake_runuser = _write_exec(
        tmp_path / "runuser",
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        'with open(os.environ["RUNUSER_RECORD"], "a") as stream:\n'
        '    stream.write(json.dumps({"caller_path": os.environ.get("PATH"), "args": sys.argv[1:]}) + "\\n")\n'
        'sep = sys.argv.index("--")\n'
        "raise SystemExit(subprocess.run(sys.argv[sep + 1:]).returncode)\n",
    )
    _write_exec(opt_dir / "prepare_cpuinfo.sh", "#!/bin/bash\nexit 0\n")
    deferred_record = tmp_path / "deferred.json"
    _write_exec(
        opt_dir / "deferred_startup.sh",
        "#!/bin/bash\n"
        f'{shlex.quote(sys.executable)} -c '
        "'import json, os; open(os.environ[\"DEFERRED_RECORD\"], \"w\").write(json.dumps({"
        "\"PATH\": os.environ.get(\"PATH\"), "
        "\"NEURODESKTOP_USER_PATH\": os.environ.get(\"NEURODESKTOP_USER_PATH\"), "
        "\"CVMFS_DISABLE\": os.environ.get(\"CVMFS_DISABLE\")"
        "}))'\n",
    )
    jupyterlab_record = tmp_path / "jupyterlab-ran"
    _write_exec(
        opt_dir / "jupyterlab_startup.sh",
        f'#!/bin/bash\nprintf "ran\\n" > {shlex.quote(str(jupyterlab_record))}\nexit 0\n',
    )

    source = repo_path("config/jupyter/before_notebook.sh").read_text(encoding="utf-8")
    source = source.replace("/opt/neurodesktop/", f"{opt_dir}/")
    source = source.replace("/usr/sbin/runuser", str(fake_runuser))
    source = source.replace('"$EUID"', '"$TEST_EUID"')
    # Avoid touching real host paths outside tmp_path during the unit test.
    source = source.replace("/usr/bin/getent passwd", "true")
    source = source.replace("/usr/sbin/usermod --shell /bin/bash", "true")
    source = source.replace('if [ -d "/proc/sys/fs/binfmt_misc" ]; then', "if false; then")
    source = source.replace('apply_chown_if_needed "/etc/guacamole"', ":")
    source = source.replace('apply_chown_if_needed "/usr/local/tomcat"', ":")
    system_path = SYSTEM_PATH
    if eager_cvmfs:
        system_dir, _, cvmfs = _make_cvmfs_stand_ins(tmp_path)
        system_path = f"{system_dir}:{SYSTEM_PATH}"
        source = source.replace("/cvmfs/", f"{cvmfs}/")
        source = source.replace("/etc/init.d/autofs", str(tmp_path / "no-autofs"))
    hook = tmp_path / "before_notebook.sh"
    hook.write_text(source, encoding="utf-8")

    sudo_record = tmp_path / "sudo-calls.jsonl"
    driver = tmp_path / "driver.sh"
    driver.write_text(
        "sudo() {\n"
        f'  {shlex.quote(sys.executable)} -c '
        "'import json, os, sys; print(json.dumps({"
        "\"caller_path\": os.environ.get(\"PATH\"), \"args\": sys.argv[1:]"
        "}), file=open(os.environ[\"SUDO_RECORD\"], \"a\"))' \"$@\"\n"
        "}\n"
        f'source {shlex.quote(str(hook))}\n'
        "wait\n"
        'printf "FINAL_PATH=%s\\n" "$PATH"\n',
        encoding="utf-8",
    )

    user_incoming_path = f"{marker_dir}:/custom/tools:{DEFAULT_INCOMING_PATH}"
    env = {
        "HOME": str(home),
        "USER": "jovyan",
        "NB_USER": "jovyan",
        "NB_UID": str(os.getuid()),
        "NB_GID": str(os.getgid()),
        "HOSTNAME": "test-host",
        "JUPYTER_RUNTIME_DIR": str(tmp_path / "custom-jupyter-runtime"),
        "TEST_EUID": euid,
        "CVMFS_DISABLE": "false" if eager_cvmfs else "true",
        "NEURODESKTOP_CVMFS_STARTUP_MODE": "eager" if eager_cvmfs else "lazy",
        "NEURODESKTOP_SLURM_STARTUP_MODE": "lazy",
        "NEURODESKTOP_SLURM_MODE": "local",
        "NEURODESKTOP_PRINT_ACCESS_URL": "0",
        "OLLAMA_HOST": "http://127.0.0.1:9",
        "MARKER_LOG": str(marker_log),
        "DEFERRED_RECORD": str(deferred_record),
        "SUDO_RECORD": str(sudo_record),
        "SECURITY_RECORD": str(security_record),
        "PREPARE_HOME_RECORD": str(prepare_home_record),
        "RUNUSER_RECORD": str(runuser_record),
        "PREPARE_HOME_STATUS": str(prepare_home_status),
        "CVMFS_CACHE_STATUS": str(cvmfs_cache_status),
    }
    if apptainer:
        env["APPTAINER_CONTAINER"] = "/tmp/container.sif"
    if with_user_path:
        env["PATH"] = system_path
        env["NEURODESKTOP_USER_PATH"] = user_incoming_path
    else:
        env["PATH"] = f"/custom/tools:{DEFAULT_INCOMING_PATH}"

    result = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", str(driver)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    final_path = next(
        line.removeprefix("FINAL_PATH=")
        for line in result.stdout.splitlines()
        if line.startswith("FINAL_PATH=")
    )

    def _read_jsonl(path: Path) -> list[dict]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    return SimpleNamespace(
        home=home,
        opt_dir=opt_dir,
        user_incoming_path=user_incoming_path,
        markers=_read_markers(marker_log),
        final_path=final_path,
        deferred=json.loads(deferred_record.read_text(encoding="utf-8")),
        sudo_calls=_read_jsonl(sudo_record),
        security_calls=_read_jsonl(security_record),
        prepare_home_calls=_read_jsonl(prepare_home_record),
        runuser_calls=_read_jsonl(runuser_record),
        jupyterlab_ran=jupyterlab_record.exists(),
        stdout=result.stdout,
        stderr=result.stderr,
    )


def test_before_notebook_root_via_entrypoint_avoids_markers_and_preserves_user_path(tmp_path):
    run = _run_before_notebook(tmp_path, with_user_path=True)
    assert run.markers == []
    assert run.final_path == SYSTEM_PATH
    assert run.deferred["PATH"] == SYSTEM_PATH
    assert run.deferred["NEURODESKTOP_USER_PATH"] == run.user_incoming_path
    assert run.deferred["CVMFS_DISABLE"] == "true"
    assert len(run.sudo_calls) == 1
    sudo_call = run.sudo_calls[0]
    assert sudo_call["caller_path"] == SYSTEM_PATH
    # sudo sets PATH for the notebook user from its own secure_path.
    assert not any(arg.startswith("PATH=") for arg in sudo_call["args"])
    assert f"JUPYTER_RUNTIME_DIR={tmp_path / 'custom-jupyter-runtime'}" in sudo_call["args"]
    assert sudo_call["args"][-1] == str(run.opt_dir / "jupyterlab_startup.sh")
    assert run.runuser_calls == [
        {
            "caller_path": SYSTEM_PATH,
            "args": [
                "-u",
                "jovyan",
                "--",
                "/usr/bin/env",
                f"HOME={run.home}",
                "NB_USER=jovyan",
                f"PATH={SYSTEM_PATH}",
                str(run.opt_dir / "prepare_home.sh"),
                "--no-follow-bashrc-symlink",
            ],
        }
    ]
    assert run.prepare_home_calls == [
        {
            "argv": ["--no-follow-bashrc-symlink"],
            "HOME": str(run.home),
            "NB_USER": "jovyan",
            "PATH": SYSTEM_PATH,
        }
    ]


def test_before_notebook_root_without_entrypoint_keeps_existing_path_behavior(tmp_path):
    """A direct root start (--entrypoint start.sh) keeps the full user PATH."""
    run = _run_before_notebook(tmp_path, with_user_path=False)
    entries = run.final_path.split(":")
    assert entries[0] == "/usr/local/sbin"
    assert "/custom/tools" in entries
    assert "/opt/conda/bin" in entries
    assert f"{run.home}/.local/bin" in entries
    assert run.deferred["PATH"] == SYSTEM_PATH
    assert run.deferred["NEURODESKTOP_USER_PATH"] == run.final_path
    assert len(run.sudo_calls) == 1
    sudo_call = run.sudo_calls[0]
    assert not any(arg.startswith("PATH=") for arg in sudo_call["args"])
    assert sudo_call["args"][-1] == str(run.opt_dir / "jupyterlab_startup.sh")
    assert run.prepare_home_calls == [
        {
            "argv": ["--no-follow-bashrc-symlink"],
            "HOME": str(run.home),
            "NB_USER": "jovyan",
            "PATH": SYSTEM_PATH,
        }
    ]


def test_before_notebook_prepare_home_failure_warns_and_continues_startup(tmp_path):
    run = _run_before_notebook(tmp_path, with_user_path=True, prepare_home_status=1)
    assert "[WARN]" in run.stdout
    assert len(run.prepare_home_calls) == 1
    assert len(run.sudo_calls) == 1
    assert run.sudo_calls[0]["args"][-1] == str(run.opt_dir / "jupyterlab_startup.sh")


@pytest.mark.parametrize("apptainer", [False, True], ids=["container", "apptainer"])
@pytest.mark.parametrize("euid", ["0", "1000"], ids=["root", "nonroot"])
def test_before_notebook_never_runs_prepare_home_as_root(tmp_path, euid, apptainer):
    run = _run_before_notebook(tmp_path, with_user_path=True, euid=euid, apptainer=apptainer)

    (call,) = run.prepare_home_calls
    assert call["HOME"] == str(run.home)
    if euid == "0":
        assert [entry["args"][:2] for entry in run.runuser_calls] == [["-u", "jovyan"]]
        assert call["argv"] == ["--no-follow-bashrc-symlink"]
    else:
        assert run.runuser_calls == []
        assert call["argv"] == []
        assert run.jupyterlab_ran


def _make_cvmfs_stand_ins(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Stand in for the system programs that prepare and mount CVMFS."""
    system_dir = tmp_path / "system"
    calls = tmp_path / "cvmfs-calls.log"
    calls.write_text("", encoding="utf-8")
    cvmfs = tmp_path / "cvmfs"
    record = f'printf "%s\\n" "${{0##*/}} $*" >> {shlex.quote(str(calls))}\n'
    for name, action in {
        "nslookup": "exit 0\n",
        "chown": record,
        "sudo": record,
        "mount": f"/usr/bin/mkdir -p {shlex.quote(str(cvmfs))}/neurodesk.ardc.edu.au/neurodesk-modules\n",
        "umount": "exit 0\n",
        "cvmfs_talk": "exit 0\n",
    }.items():
        _write_exec(system_dir / name, "#!/bin/sh\n" + action)
    return system_dir, calls, cvmfs


def _run_deferred_cvmfs(tmp_path: Path, *, euid: str, linked_cache: bool = False):
    system_dir, calls, cvmfs = _make_cvmfs_stand_ins(tmp_path)
    security_record = tmp_path / "security-calls.jsonl"
    fake_security = _write_exec(
        tmp_path / "startup_security.py",
        "#!/usr/bin/python3\n"
        "import json, os, sys\n"
        'with open(os.environ["SECURITY_RECORD"], "a") as stream:\n'
        "    stream.write(json.dumps(sys.argv[1:]))\n"
        'raise SystemExit(os.path.islink(sys.argv[2] + "/cvmfs_cache"))\n',
    )
    env_copy = tmp_path / "environment_variables.sh"
    shutil.copy(repo_path("config/jupyter/environment_variables.sh"), env_copy)
    source = repo_path("config/jupyter/deferred_startup.sh").read_text(encoding="utf-8")
    start_cvmfs = source[source.index("# ── CVMFS ──") : source.index("# ── Slurm ──")]
    start_cvmfs = start_cvmfs.replace('"$EUID"', '"$TEST_EUID"')
    for real, stand_in in (
        ("/cvmfs/", f"{cvmfs}/"),
        ("/etc/init.d/autofs", str(tmp_path / "no-autofs")),
        ("/opt/neurodesktop/startup_security.py", str(fake_security)),
        ("/opt/neurodesktop/environment_variables.sh", str(env_copy)),
        ("/opt/neurodesktop/", f"{tmp_path}/no-opt/"),
    ):
        start_cvmfs = start_cvmfs.replace(real, stand_in)
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o700)
    if linked_cache:
        (tmp_path / "outside").mkdir()
        (home / "cvmfs_cache").symlink_to(tmp_path / "outside", target_is_directory=True)
    incoming = f"{system_dir}:{SYSTEM_PATH}"
    result = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            "_phase_start() { :; }\n_phase_end() { :; }\n"
            + start_cvmfs
            + '\nstart_cvmfs\nprintf "FINAL_PATH=%s\\n" "$PATH"\n',
        ],
        env={
            "PATH": incoming,
            "HOME": str(home),
            "USER": "jovyan",
            "NB_USER": "jovyan",
            "TEST_EUID": euid,
            "SECURITY_RECORD": str(security_record),
            "NEURODESKTOP_SLURM_MODE": "local",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # Neither start type runs chown or sudo itself.
    assert calls.read_text(encoding="utf-8") == ""
    return SimpleNamespace(
        home=home,
        incoming=incoming,
        security_call=json.loads(security_record.read_text()) if security_record.exists() else None,
        mounted=(cvmfs / "neurodesk.ardc.edu.au/neurodesk-modules").exists(),
        final_path=result.stdout.rsplit("FINAL_PATH=", 1)[1].strip(),
        stdout=result.stdout,
    )


@pytest.mark.parametrize("euid", ["0", "1000"], ids=["root", "nonroot"])
def test_deferred_cvmfs_prepares_cache_and_keeps_root_path(tmp_path, euid):
    run = _run_deferred_cvmfs(tmp_path, euid=euid)

    assert run.mounted
    assert "CVMFS is ready." in run.stdout
    if euid == "0":
        assert run.security_call == ["cvmfs-cache", str(run.home)]
    else:
        assert run.security_call is None
        assert (run.home / "cvmfs_cache").is_dir()
        # A home on shared storage must stay closed to other users.
        assert stat.S_IMODE(run.home.stat().st_mode) == 0o700
    # Only root keeps its path; others take the one from environment_variables.sh.
    assert (run.final_path == run.incoming) == (euid == "0")


@pytest.mark.parametrize("euid", ["0", "1000"], ids=["root", "nonroot"])
def test_deferred_cvmfs_does_not_mount_with_a_linked_cache(tmp_path, euid):
    run = _run_deferred_cvmfs(tmp_path, euid=euid, linked_cache=True)

    assert not run.mounted
    assert "[WARN]" in run.stdout
    assert stat.S_IMODE(run.home.stat().st_mode) == 0o700


def test_before_notebook_root_sets_cvmfs_cache_owner_without_sudo(tmp_path):
    run = _run_before_notebook(tmp_path, with_user_path=True, eager_cvmfs=True)
    calls = (tmp_path / "cvmfs-calls.log").read_text(encoding="utf-8").splitlines()
    assert calls == []
    assert [call["argv"] for call in run.security_calls] == [[], ["cvmfs-cache", str(run.home)]]
    assert (tmp_path / "cvmfs/neurodesk.ardc.edu.au/neurodesk-modules").is_dir()
    assert ["-n", "true"] not in [call["args"] for call in run.sudo_calls]
    assert run.markers == []
    assert run.final_path == f"{tmp_path}/system:{SYSTEM_PATH}"


def test_before_notebook_eager_cvmfs_warns_and_continues_on_cache_failure(tmp_path):
    run = _run_before_notebook(
        tmp_path, with_user_path=True, eager_cvmfs=True, cvmfs_cache_status=1
    )
    assert "[WARN]" in run.stdout
    assert (tmp_path / "cvmfs/neurodesk.ardc.edu.au/neurodesk-modules").is_dir()
    assert run.markers == []


def _make_fake_conda(tmp_path: Path) -> Path:
    conda_dir = tmp_path / "conda"
    conda_bin = conda_dir / "bin"
    conda_bin.mkdir(parents=True)
    conda_exe = conda_bin / "conda"
    _write_exec(
        conda_exe,
        "#!/bin/bash\n"
        'if [ "$1" = "shell.bash" ] && [ "$2" = "hook" ]; then\n'
        f"    cat <<'HOOK'\n"
        f"export CONDA_EXE='{conda_exe}'\n"
        f"export CONDA_PYTHON_EXE='{conda_bin}/python'\n"
        f"export CONDA_PREFIX='{conda_dir}'\n"
        "export CONDA_DEFAULT_ENV='base'\n"
        "export CONDA_SHLVL='1'\n"
        "export CONDA_PROMPT_MODIFIER='(base) '\n"
        "export XML_CATALOG_FILES='file:///opt/conda/etc/xml/catalog file:///etc/xml/catalog'\n"
        f'PATH="{conda_bin}:{conda_dir}/condabin${{PATH:+:${{PATH}}}}"\n'
        "export PATH\n"
        'PS1="(base) ${PS1:-}"\n'
        "HOOK\n"
        "    exit 0\n"
        "fi\n"
        "exit 1\n",
    )
    return conda_dir


def _write_fake_profile_conda_sh(conda_dir: Path) -> None:
    profile_d = conda_dir / "etc/profile.d"
    profile_d.mkdir(parents=True, exist_ok=True)
    (profile_d / "conda.sh").write_text(
        f"export CONDA_EXE='{conda_dir}/bin/conda'\n"
        f"export _CONDA_EXE='{conda_dir}/bin/conda'\n"
        "export _CE_M=''\n"
        "export _CE_CONDA=''\n"
        f"export CONDA_PYTHON_EXE='{conda_dir}/bin/python'\n"
        f"export _CONDA_ROOT='{conda_dir}'\n"
        "__conda_exe() (\n"
        '    "$CONDA_EXE" "$@"\n'
        ")\n"
        "__conda_activate() {\n"
        '    local ask_conda\n'
        '    ask_conda="$(PS1="${PS1:-}" __conda_exe shell.posix "$@")" || return\n'
        '    eval "$ask_conda"\n'
        "}\n"
        "conda() {\n"
        '    local cmd="${1-__missing__}"\n'
        '    case "$cmd" in\n'
        '        activate|deactivate) __conda_activate "$@" ;;\n'
        '        *) __conda_exe "$@" ;;\n'
        "    esac\n"
        "}\n"
        'if [ -z "${CONDA_SHLVL+x}" ]; then\n'
        "    export CONDA_SHLVL=0\n"
        f'    PATH="{conda_dir}/condabin${{PATH:+:${{PATH}}}}"\n'
        "    export PATH\n"
        "fi\n",
        encoding="utf-8",
    )


def _run_user_entrypoint(
    tmp_path: Path,
    env: dict[str, str],
    args: list[str],
    *,
    fast_conda_root: Path | None = None,
    default_condarc: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    wrapper = tmp_path / "user_entrypoint.sh"
    source = repo_path("config/jupyter/user_entrypoint.sh").read_text(encoding="utf-8")
    source = source.replace(
        "/opt/neurodesktop/environment_variables.sh",
        str(repo_path("config/jupyter/environment_variables.sh")),
    )
    activate_copy = tmp_path / "activate_conda_base.sh"
    activate_src = repo_path("config/jupyter/activate_conda_base.sh").read_text(
        encoding="utf-8"
    )
    if fast_conda_root is not None:
        activate_src = activate_src.replace(
            'conda_root="/opt/conda"', f'conda_root="{fast_conda_root}"'
        )
    if default_condarc is not None:
        activate_src = activate_src.replace(
            'default_condarc="/opt/neurodesktop/default-condarc"',
            f'default_condarc="{default_condarc}"',
        )
    activate_copy.write_text(activate_src, encoding="utf-8")
    source = source.replace(
        "/opt/neurodesktop/activate_conda_base.sh",
        str(activate_copy),
    )
    _write_exec(wrapper, source)
    return subprocess.run(
        ["/bin/bash", str(wrapper), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_user_entrypoint_restores_path_activates_conda_sets_ps1_and_cleans_helpers(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    conda_dir = _make_fake_conda(tmp_path)
    saved_path = (
        f"{conda_dir}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    )
    probe = [
        sys.executable,
        "-c",
        "import json, os, sys; print(json.dumps({'env': dict(os.environ), 'argv': sys.argv[1:]}))",
        "arg with spaces",
        "",
        "--flag",
    ]
    result = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(home),
            "USER": "jovyan",
            "NB_USER": "jovyan",
            "CONDA_DIR": str(conda_dir),
            "CVMFS_DISABLE": "true",
            "NEURODESKTOP_SLURM_MODE": "local",
            "OLLAMA_HOST": "http://127.0.0.1:11434",
            "PS1": r"\u@neurodesktop-$NEURODESKTOP_VERSION:\w$ ",
            "NEURODESKTOP_USER_PATH": saved_path,
        },
        probe,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    env = payload["env"]
    assert payload["argv"] == ["arg with spaces", "", "--flag"]
    assert env["PATH"] == (
        f"/usr/local/sbin:{conda_dir}/bin:{conda_dir}/condabin:"
        f"/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:{home}/.local/bin:"
        "/opt/conda/bin:/opt/conda/condabin"
    )
    assert env["CONDA_DEFAULT_ENV"] == "base"
    assert env["CONDA_SHLVL"] == "1"
    assert env["CONDA_PROMPT_MODIFIER"] == "(base) "
    assert env["XML_CATALOG_FILES"] == "file:///opt/conda/etc/xml/catalog file:///etc/xml/catalog"
    assert env["PS1"] == r"\u@neurodesktop-$NEURODESKTOP_VERSION:\w$ "
    assert env["OLLAMA_HOST"] == "http://127.0.0.1:11434"
    assert "NEURODESKTOP_USER_PATH" not in env
    assert "_NEURODESKTOP_ENV_VARS_TO_UNSET" not in env


@pytest.mark.parametrize(
    ("hook_path", "expected"),
    [
        (f"/hook/bin:{SYSTEM_PATH}", "/hook/bin:{user_path}"),
        (f"{SYSTEM_PATH}:/hook/bin", "{user_path}:/hook/bin"),
        (f"/usr/local/bin:{SYSTEM_PATH}", "/usr/local/bin:{user_path_without_local_bin}"),
        ("/hook/bin:/usr/bin:/bin", "/hook/bin:/usr/bin:/bin"),
        (f"/hook{SYSTEM_PATH}-tools", f"/hook{SYSTEM_PATH}-tools"),
    ],
    ids=["prepended", "appended", "already-in-user-path", "replaced", "similar"],
)
def test_user_entrypoint_keeps_environment_changes_of_root_hooks(tmp_path, hook_path, expected):
    if os.geteuid() == 0:
        pytest.skip("Command lookup as after sudo requires an unprivileged test runner")
    home = tmp_path / "home"
    home.mkdir()
    conda_dir = _make_fake_conda(tmp_path)
    hook_env = {
        "MODULEPATH": "/hook/modules",
        "CVMFS_DISABLE": "false",
        "APPTAINER_BINDPATH": "/hook/data",
        "PS1": "(base) hook & prompt\n> ",
    }

    def run(path, extra):
        result = _run_user_entrypoint(
            tmp_path,
            {
                "PATH": path,
                "HOME": str(home),
                "USER": "jovyan",
                "NB_USER": "jovyan",
                "CONDA_DIR": str(conda_dir),
                "NEURODESKTOP_SLURM_MODE": "local",
                "NEURODESKTOP_USER_PATH": f"{conda_dir}/bin:/usr/local/bin:{SYSTEM_PATH}",
                **extra,
            },
            ["dump-environment"],
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    # sudo finds the command in conda's directory whatever PATH a hook sets.
    _write_exec(
        conda_dir / "bin/dump-environment",
        f"#!{sys.executable}\nimport json, os\nprint(json.dumps(dict(os.environ)))\n",
    )
    without_hook = run(SYSTEM_PATH, {})
    # Nothing that root startup left unset, or a hook removed, comes back.
    assert not {"PS1", "MODULEPATH", "APPTAINER_BINDPATH", "SLURM_CONF"} & set(without_hook)

    env = run(hook_path, hook_env)
    user_path = without_hook["PATH"]
    assert env["PATH"] == expected.format(
        user_path=user_path,
        user_path_without_local_bin=user_path.replace(":/usr/local/bin:", ":"),
    )
    assert {name: env[name] for name in hook_env} == hook_env
    assert env["CONDA_DEFAULT_ENV"] == "base"


@pytest.mark.parametrize("separator", [",", ", ", " ", "\t", "\n", " ,\n"])
def test_user_entrypoint_honors_custom_path_and_vars_to_unset(tmp_path, separator):
    home = tmp_path / "home"
    home.mkdir()
    conda_dir = _make_fake_conda(tmp_path)
    saved_path = f"/custom/tools:{conda_dir}/bin:/usr/bin:/bin"
    result = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(home),
            "USER": "jovyan",
            "NB_USER": "jovyan",
            "CONDA_DIR": str(conda_dir),
            "CVMFS_DISABLE": "true",
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_USER_PATH": saved_path,
            "_NEURODESKTOP_ENV_VARS_TO_UNSET": separator.join(
                ("PS1", "CONDA_DEFAULT_ENV", "XML_CATALOG_FILES", "SITE_OPTION", "PATH")
            ),
            # A hook took this name off the list, so start.sh kept the variable.
            "SITE_OPTION": "kept by hook",
        },
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
    )
    assert result.returncode == 0, result.stderr
    env = json.loads(result.stdout)
    entries = env["PATH"].split(":")
    assert entries[0] == "/usr/local/sbin"
    assert "/custom/tools" in entries
    assert "PS1" not in env
    assert "CONDA_DEFAULT_ENV" not in env
    assert "XML_CATALOG_FILES" not in env
    assert env["SITE_OPTION"] == "kept by hook"
    assert env["CONDA_PREFIX"] == str(conda_dir)
    assert "NEURODESKTOP_USER_PATH" not in env
    assert "_NEURODESKTOP_ENV_VARS_TO_UNSET" not in env


def test_user_entrypoint_does_not_activate_conda_missing_from_path(tmp_path):
    """As in the base image: a deployment's PATH decides whether conda is active."""
    home = tmp_path / "home"
    home.mkdir()
    result = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(home),
            "USER": "jovyan",
            "NB_USER": "jovyan",
            "CONDA_DIR": str(_make_fake_conda(tmp_path)),
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_USER_PATH": f"/custom/tools:/usr/local/bin:{SYSTEM_PATH}",
        },
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
    )
    assert result.returncode == 0, result.stderr
    env = json.loads(result.stdout)
    assert env["PATH"] == (
        f"/usr/local/sbin:/custom/tools:/usr/local/bin:{SYSTEM_PATH}:{home}/.local/bin:"
        "/opt/conda/bin:/opt/conda/condabin"
    )
    assert "CONDA_PREFIX" not in env


def test_user_entrypoint_defaults_empty_command_to_bash_and_supports_start_sh_compat(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    stub_bin = tmp_path / "no-conda/bin"
    _write_exec(stub_bin / "bash", '#!/bin/sh\necho "DEFAULT_BASH_RAN"\n')
    _write_exec(
        stub_bin / "start.sh",
        '#!/bin/sh\nif [ "$_START_SH_EXECUTED" = "1" ]; then exec "$@"; fi\nexit 9\n',
    )

    default_res = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(home),
            "USER": "jovyan",
            "NB_USER": "jovyan",
            "CONDA_DIR": str(tmp_path / "no-conda"),
            "CVMFS_DISABLE": "true",
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_USER_PATH": f"{stub_bin}:{SYSTEM_PATH}",
        },
        [],
    )
    assert default_res.returncode == 0, default_res.stderr
    assert "DEFAULT_BASH_RAN" in default_res.stdout

    compat_res = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(home),
            "USER": "jovyan",
            "NB_USER": "jovyan",
            "CONDA_DIR": str(tmp_path / "no-conda"),
            "CVMFS_DISABLE": "true",
            "NEURODESKTOP_SLURM_MODE": "local",
            "_START_SH_EXECUTED": "1",
            "NEURODESKTOP_USER_PATH": f"{stub_bin}:{SYSTEM_PATH}",
        },
        ["start.sh", "/bin/echo", "compat ok"],
    )
    assert compat_res.returncode == 0, compat_res.stderr
    assert compat_res.stdout.strip() == "compat ok"


def test_user_entrypoint_passes_variables_before_the_command_on_like_sudo(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("Command lookup as after sudo requires an unprivileged test runner")
    for name in ("conda", "other"):
        _write_exec(
            tmp_path / name / "bin/show",
            f"#!{sys.executable}\nimport json, os, sys\n"
            f"print(json.dumps([{name!r}, sys.argv[1:], dict(os.environ)]))\n",
        )
    # Bash gives UID, RANDOM and SHLVL a meaning of their own, and "site.option" is
    # no Bash name. CONDA_DIR and PATH must not change which command runs.
    assignments = {
        "UID": "1234",
        "RANDOM": "5",
        "SHLVL": "7",
        "SITE_OPTION": "a b=c",
        "EMPTY": "",
        "site.option": "dotted",
        "CONDA_DIR": str(tmp_path / "other"),
        "PATH": str(tmp_path / "other/bin"),
    }
    result = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(tmp_path),
            "CONDA_DIR": str(tmp_path / "conda"),
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_USER_PATH": SYSTEM_PATH,
            "SITE_OPTION": "old",
        },
        [*(f"{name}={value}" for name, value in assignments.items()), "show", "--x=1", "A=2"],
    )
    assert result.returncode == 0, result.stderr
    program, arguments, env = json.loads(result.stdout)
    assert program == "conda"
    assert arguments == ["--x=1", "A=2"]
    assert {name: env.get(name) for name in assignments} == assignments


@pytest.mark.parametrize("assignments", [[], ["PATH={hidden}"]], ids=["plain", "assigned-path"])
def test_user_entrypoint_reports_a_command_that_is_not_in_its_path(tmp_path, assignments):
    hidden = _write_exec(tmp_path / "hidden/only-here", "#!/bin/sh\necho ran\n").parent
    result = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(tmp_path),
            "CONDA_DIR": str(tmp_path / "no-conda"),
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_USER_PATH": SYSTEM_PATH,
        },
        [*(value.format(hidden=hidden) for value in assignments), "only-here"],
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "only-here: command not found\n"


def test_user_entrypoint_accepts_an_equals_sign_in_the_command_path(tmp_path):
    program = _write_exec(tmp_path / "run=1/show", '#!/bin/sh\necho "$SITE_OPTION" "$@"\n')
    result = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(tmp_path),
            "CONDA_DIR": str(tmp_path / "no-conda"),
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_USER_PATH": SYSTEM_PATH,
        },
        ["SITE_OPTION=on", "--", str(program), "/bin/echo", "A=1"],
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "on /bin/echo A=1\n"


def test_user_entrypoint_fast_activates_default_conda_without_spawning_conda(tmp_path):
    """Default base conda activation avoids spawning conda twice while matching
    its exports, PATH update, C-locale hidden+regular activate.d execution,
    and clean shell options during script sourcing."""
    home = tmp_path / "home"
    home.mkdir()
    conda_dir = tmp_path / "fast-conda"
    (conda_dir / "bin").mkdir(parents=True)
    conda_calls = tmp_path / "conda-calls.log"
    conda_calls.write_text("", encoding="utf-8")
    _write_exec(
        conda_dir / "bin/conda",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(conda_calls))}\n'
        'echo "conda-stub $*"\n',
    )
    _write_exec(conda_dir / "bin/python", "#!/bin/sh\nexit 0\n")
    _write_fake_profile_conda_sh(conda_dir)

    condarc_body = "auto_update_conda: false\nsolver: libmamba\n"
    (conda_dir / ".condarc").write_text(condarc_body, encoding="utf-8")
    default_condarc = tmp_path / "default-condarc"
    default_condarc.write_text(condarc_body, encoding="utf-8")

    activate_d = conda_dir / "etc/conda/activate.d"
    activate_d.mkdir(parents=True)
    # Dotfile sorts before ASCII digits/letters in C locale (same as Python's sorted()).
    (activate_d / ".00-hidden.sh").write_text(
        'export FAST_ORDER="hidden"\n'
        'shopt -q nullglob && export FAST_NULLGLOB="on" || export FAST_NULLGLOB="off"\n'
        'shopt -q dotglob && export FAST_DOTGLOB="on" || export FAST_DOTGLOB="off"\n',
        encoding="utf-8",
    )
    (activate_d / "10-first.sh").write_text(
        'export FAST_ORDER="${FAST_ORDER},first"\n'
        'export FAST_PREFIX_SEEN="${CONDA_PREFIX}"\n',
        encoding="utf-8",
    )
    (activate_d / "20-second.sh").write_text(
        'export FAST_ORDER="${FAST_ORDER},second"\n', encoding="utf-8"
    )

    result = _run_user_entrypoint(
        tmp_path,
        {
            "PATH": SYSTEM_PATH,
            "HOME": str(home),
            "USER": "jovyan",
            "NB_USER": "jovyan",
            "LC_ALL": "C.UTF-8",
            "CONDA_DIR": str(conda_dir),
            "CVMFS_DISABLE": "true",
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_USER_PATH": f"{conda_dir}/bin:/usr/local/bin:{SYSTEM_PATH}",
        },
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        fast_conda_root=conda_dir,
        default_condarc=default_condarc,
    )
    assert result.returncode == 0, result.stderr
    # Fast path must NOT spawn conda during startup.
    assert conda_calls.read_text(encoding="utf-8") == ""

    env = json.loads(result.stdout)
    assert env["CONDA_EXE"] == f"{conda_dir}/bin/conda"
    assert env["_CONDA_EXE"] == f"{conda_dir}/bin/conda"
    assert env["CONDA_PYTHON_EXE"] == f"{conda_dir}/bin/python"
    assert env["_CONDA_ROOT"] == str(conda_dir)
    assert env["CONDA_PREFIX"] == str(conda_dir)
    assert env["CONDA_SHLVL"] == "1"
    assert env["CONDA_DEFAULT_ENV"] == "base"
    assert env["CONDA_PROMPT_MODIFIER"] == "(base) "
    assert env["_CE_M"] == ""
    assert env["_CE_CONDA"] == ""
    assert env["FAST_ORDER"] == "hidden,first,second"
    assert env["FAST_NULLGLOB"] == "off"
    assert env["FAST_DOTGLOB"] == "off"
    assert env["FAST_PREFIX_SEEN"] == str(conda_dir)
    assert env["LC_ALL"] == "C.UTF-8"
    assert f"{conda_dir}/bin:{conda_dir}/condabin" in env["PATH"]


@pytest.mark.parametrize(
    ("trigger", "extra_env"),
    [
        ("home-condarc", {}),
        ("home-conda-condarc-d", {}),
        ("home-dot-config-with-xdg-elsewhere", {}),
        ("xdg-condarc-d", {}),
        ("root-condarc-modified", {}),
        ("missing-default-snapshot", {}),
        ("conda-meta-state", {}),
        ("env-vars-d", {}),
        ("env-condarc", {"CONDARC": "/tmp/custom.condarc"}),
        ("env-auto-activate", {"CONDA_AUTO_ACTIVATE_BASE": "false"}),
        ("env-default-activation-env", {"CONDA_DEFAULT_ACTIVATION_ENV": "research"}),
        ("env-shlvl", {"CONDA_SHLVL": "0"}),
        ("custom-conda-dir", {"CONDA_DIR": "/custom/other-conda"}),
    ],
)
def test_activate_conda_base_falls_back_to_conda_hook_when_customized(
    tmp_path, trigger, extra_env
):
    home = tmp_path / "home"
    home.mkdir()
    conda_dir = _make_fake_conda(tmp_path)
    _write_exec(conda_dir / "bin/python", "#!/bin/sh\nexit 0\n")
    _write_fake_profile_conda_sh(conda_dir)

    condarc_body = "auto_update_conda: false\nsolver: libmamba\n"
    (conda_dir / ".condarc").write_text(condarc_body, encoding="utf-8")
    default_condarc = tmp_path / "default-condarc"
    default_condarc.write_text(condarc_body, encoding="utf-8")

    run_extra_env = dict(extra_env)
    if trigger == "home-condarc":
        (home / ".condarc").write_text("auto_activate_base: false\n", encoding="utf-8")
    elif trigger == "home-conda-condarc-d":
        d = home / ".conda/condarc.d"
        d.mkdir(parents=True)
        (d / "10-custom.yml").write_text("changeps1: false\n", encoding="utf-8")
    elif trigger == "home-dot-config-with-xdg-elsewhere":
        alt_xdg = tmp_path / "alt-xdg"
        alt_xdg.mkdir()
        run_extra_env["XDG_CONFIG_HOME"] = str(alt_xdg)
        d = home / ".config/conda"
        d.mkdir(parents=True)
        (d / ".condarc").write_text("default_activation_env: research\n", encoding="utf-8")
    elif trigger == "xdg-condarc-d":
        xdg = tmp_path / "xdg"
        d = xdg / "conda/condarc.d"
        d.mkdir(parents=True)
        (d / ".hidden.yml").write_text("changeps1: false\n", encoding="utf-8")
        run_extra_env["XDG_CONFIG_HOME"] = str(xdg)
    elif trigger == "root-condarc-modified":
        (conda_dir / ".condarc").write_text(
            condarc_body + "default_activation_env: research\n", encoding="utf-8"
        )
    elif trigger == "missing-default-snapshot":
        default_condarc.unlink()
    elif trigger == "conda-meta-state":
        (conda_dir / "conda-meta").mkdir(parents=True)
        (conda_dir / "conda-meta/state").write_text('{"env_vars": {}}', encoding="utf-8")
    elif trigger == "env-vars-d":
        d = conda_dir / "etc/conda/env_vars.d"
        d.mkdir(parents=True)
        (d / "pkg.json").write_text('{"PKG_VAR": "1"}', encoding="utf-8")

    # Mark fake conda so we can tell it was actually invoked (fallback ran).
    conda_exe = conda_dir / "bin/conda"
    conda_exe.write_text(
        conda_exe.read_text(encoding="utf-8").replace(
            "export CONDA_DEFAULT_ENV='base'",
            "export CONDA_DEFAULT_ENV='base'\nexport FALLBACK_HOOK_RAN='yes'",
        ),
        encoding="utf-8",
    )
    conda_exe.chmod(0o755)

    env = {
        "PATH": SYSTEM_PATH,
        "HOME": str(home),
        "USER": "jovyan",
        "NB_USER": "jovyan",
        "CONDA_DIR": str(conda_dir),
        "CVMFS_DISABLE": "true",
        "NEURODESKTOP_SLURM_MODE": "local",
        "NEURODESKTOP_USER_PATH": f"{conda_dir}/bin:/usr/local/bin:{SYSTEM_PATH}",
        **run_extra_env,
    }
    result = _run_user_entrypoint(
        tmp_path,
        env,
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        fast_conda_root=conda_dir,
        default_condarc=default_condarc,
    )
    assert result.returncode == 0, result.stderr
    out_env = json.loads(result.stdout)
    assert out_env.get("FALLBACK_HOOK_RAN") == "yes"


def test_activate_conda_base_defines_working_conda_shell_function(tmp_path):
    """Sourced hooks after 10activate-conda-env.sh can still invoke `conda`."""
    home = tmp_path / "home"
    home.mkdir()
    conda_dir = tmp_path / "fast-conda"
    (conda_dir / "bin").mkdir(parents=True)
    _write_exec(conda_dir / "bin/python", "#!/bin/sh\nexit 0\n")
    _write_fake_profile_conda_sh(conda_dir)
    _write_exec(
        conda_dir / "bin/conda",
        "#!/bin/sh\n"
        'if [ "$1" = "shell.posix" ] && [ "$2" = "activate" ]; then\n'
        '    printf "export CONDA_DEFAULT_ENV=%s\\n" "$3"\n'
        "    exit 0\n"
        "fi\n"
        'printf "conda-cli:%s\\n" "$*"\n',
    )
    activate_copy = tmp_path / "activate_conda_base.sh"
    activate_src = repo_path("config/jupyter/activate_conda_base.sh").read_text(
        encoding="utf-8"
    )
    activate_copy.write_text(
        activate_src.replace('conda_root="/opt/conda"', f'conda_root="{conda_dir}"'),
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            f'source {shlex.quote(str(activate_copy))}; '
            "neurodesktop_activate_conda_base; "
            'type -t conda; conda --version; conda activate custom-env; printf "env=%s\\n" "$CONDA_DEFAULT_ENV"',
        ],
        env={
            "PATH": f"{conda_dir}/bin:{SYSTEM_PATH}",
            "HOME": str(home),
            "CONDA_DIR": str(conda_dir),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    lines = result.stdout.splitlines()
    assert lines == ["function", "conda-cli:--version", "env=custom-env"]


@pytest.mark.parametrize("mode", ["noglob", "globignore", "conda-function"])
def test_activate_conda_base_falls_back_on_noglob_or_conda_shell_function(
    tmp_path, mode
):
    """Inherited `set -f`, non-empty `GLOBIGNORE`, or a caller-defined `conda()`
    function must bypass fast activation and use `eval "$(conda shell.bash hook)"`."""
    home = tmp_path / "home"
    home.mkdir()
    conda_dir = _make_fake_conda(tmp_path)
    _write_exec(conda_dir / "bin/python", "#!/bin/sh\nexit 0\n")
    _write_fake_profile_conda_sh(conda_dir)
    conda_exe = conda_dir / "bin/conda"
    conda_exe.write_text(
        conda_exe.read_text(encoding="utf-8").replace(
            "export CONDA_DEFAULT_ENV='base'",
            "export CONDA_DEFAULT_ENV='base'\nexport FALLBACK_HOOK_RAN='file-conda'",
        ),
        encoding="utf-8",
    )
    conda_exe.chmod(0o755)

    activate_copy = tmp_path / "activate_conda_base.sh"
    activate_src = repo_path("config/jupyter/activate_conda_base.sh").read_text(
        encoding="utf-8"
    )
    activate_copy.write_text(
        activate_src.replace('conda_root="/opt/conda"', f'conda_root="{conda_dir}"'),
        encoding="utf-8",
    )

    extra_env = {}
    if mode == "noglob":
        prelude = "set -f;"
        expected = "file-conda"
    elif mode == "globignore":
        prelude = ""
        extra_env["GLOBIGNORE"] = "*.sh"
        expected = "file-conda"
    else:
        prelude = (
            'conda() { printf "export FALLBACK_HOOK_RAN=custom-fn\\n"; };'
        )
        expected = "custom-fn"

    result = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            f"{prelude} source {shlex.quote(str(activate_copy))}; "
            'neurodesktop_activate_conda_base; printf "%s" "${FALLBACK_HOOK_RAN:-none}"',
        ],
        env={
            "PATH": f"{conda_dir}/bin:{SYSTEM_PATH}",
            "HOME": str(home),
            "CONDA_DIR": str(conda_dir),
            **extra_env,
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert result.stdout == expected


ROOT_PATH_DOCKER = r'''
import json, os, sys
args = sys.argv[1:]
trace = os.environ["DOCKER_TRACE"]
with open(trace, "a") as stream:
    stream.write(json.dumps(args) + "\n")
calls = [json.loads(line) for line in open(trace)]
failure = os.environ["FAIL_STAGE"]
restarted = any(call[0] == "restart" for call in calls)
deferred_done = False
for call in calls:
    if call[0] == "start":
        deferred_done = failure != "deferred-never-finishes"
    elif "/usr/bin/rm" in call and "/tmp/neurodesktop-deferred-startup.done" in call:
        deferred_done = False
    elif call[0] == "restart" and failure != "deferred-stops-after-restart":
        deferred_done = True

if args[0] == "create":
    if failure == "create":
        sys.exit(125)
    print("root-path-cid")
elif args[0] == "inspect":
    print("false" if failure == "exited" else "true")
elif args[0] == "exec":
    if "/usr/bin/curl" in args:
        print("000" if failure == "jupyter-unready" and restarted else "403")
    elif "/usr/bin/test" in args:
        sys.exit(0 if deferred_done else 1)
    elif "capture-env" in args:
        if failure == "env-changed" and restarted:
            print("PATH=/usr/bin:/bin")
        else:
            print("CONDA_DEFAULT_ENV=base\nPATH=/usr/local/sbin:/opt/conda/bin\nPS1=\\u@neurodesktop")
    elif "/usr/bin/cat" in args and "/opt/conda/nd-marker/log" in args:
        if not restarted:
            print("" if failure == "control-missing" else "uid=0 id")
        elif failure == "uid0-hit":
            print("uid=0 tini\nuid=1000 python3\nuid=1000 activate.d")
        elif failure == "large-uid0-hit":
            # >64 KiB log to catch SIGPIPE under pipefail when grep -q exits early.
            print("uid=0 tini\n" + ("uid=1000 python3\n" * 6000) + "uid=1000 activate.d")
        elif failure == "missing-python3-hit":
            print("uid=1000 activate.d")
        elif failure == "missing-activate-hit":
            print("uid=1000 python3")
        else:
            print("uid=1000 python3\nuid=1000 activate.d")
    elif "install-markers" in args and failure == "install-markers":
        sys.exit(125)
    elif "check-home-files" in args and failure == "check-home-files":
        sys.exit(1)
elif args[0] == "rm" and failure == "cleanup":
    sys.exit(1)
'''


@pytest.fixture
def verify_root_startup_path(tmp_path):
    """Run the installed-image root-startup check against a Docker stand-in."""
    trace = tmp_path / "docker.jsonl"
    for name, body in {
        "docker": f"#!{sys.executable} -S\n{ROOT_PATH_DOCKER}",
        "sleep": "#!/bin/sh\n",
    }.items():
        _write_exec(tmp_path / name, body)

    def run(failure: str = ""):
        result = subprocess.run(
            ["bash", str(repo_path("scripts/verify_root_startup_path_image.sh")), "candidate:root"],
            env={
                **os.environ,
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "DOCKER_TRACE": str(trace),
                "FAIL_STAGE": failure,
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result, [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]

    return run


def test_root_startup_path_image_check_runs_control_restart_and_env_comparison(
    verify_root_startup_path,
):
    result, calls = verify_root_startup_path()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not {"--privileged", "--entrypoint", "--cap-add"} & set(calls[0])
    assert [call[0] for call in calls if call[0] not in ("exec", "inspect")] == [
        "create",
        "start",
        "restart",
        "rm",
    ]
    capture_calls = [call for call in calls if "capture-env" in call]
    assert len(capture_calls) == 2
    assert all(call[call.index("-u") + 1] == "jovyan" for call in capture_calls)
    assert any("install-markers" in call for call in calls)
    assert any("setup-vnc-target" in call for call in calls)
    assert any("install-home-links" in call for call in calls)
    assert any("check-home-files" in call for call in calls)
    assert any("/opt/conda/bin/id" in call for call in calls)
    assert calls[-1] == ["rm", "-f", "root-path-cid"]


@pytest.mark.parametrize(
    "failure",
    [
        "control-missing",
        "uid0-hit",
        "large-uid0-hit",
        "missing-python3-hit",
        "missing-activate-hit",
        "check-home-files",
        "env-changed",
        "install-markers",
        "jupyter-unready",
        "deferred-never-finishes",
        "deferred-stops-after-restart",
    ],
)
def test_root_startup_path_image_check_fails_and_cleans_up(verify_root_startup_path, failure):
    result, calls = verify_root_startup_path(failure)
    assert result.returncode != 0
    assert calls[-2:] == [["logs", "--tail", "120", "root-path-cid"], ["rm", "-f", "root-path-cid"]]


def test_root_startup_path_image_check_leaves_other_containers_alone(verify_root_startup_path):
    result, calls = verify_root_startup_path("create")
    assert result.returncode == 125
    assert [call[0] for call in calls] == ["create"]


def test_pr_image_validation_checks_root_startup_path_after_the_scan():
    workflow = yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())
    steps = workflow["jobs"]["image"]["steps"]
    check = next(
        step for step in steps if "verify_root_startup_path_image.sh" in step.get("run", "")
    )
    assert check["run"] == 'exec bash scripts/verify_root_startup_path_image.sh "$IMAGE_REF"'
    assert check["if"] == "needs.detect.outputs.build == 'true'"
    assert steps.index(check) > [step.get("name") for step in steps].index("Scan local candidate")
