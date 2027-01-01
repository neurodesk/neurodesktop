"""Run the Lmod cache warm-up against stub Lmod and CVMFS trees.

``tests/container/test_lmod_cache_warmup.py`` checks the same contract
against the image's real Lmod.
"""

import os
import subprocess
import time

from testlib import resolve_source


def _source(name):
    return resolve_source(f"/opt/neurodesktop/{name}", f"config/jupyter/{name}")


def _write(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def _fixture(tmp_path, module_status=0):
    """Stub Lmod records each call; the stub environment script sets MODULEPATH."""
    modules = tmp_path / "cvmfs/neurodesk-modules"
    modules.mkdir(parents=True)
    calls = tmp_path / "calls"
    env_script = _write(tmp_path / "environment_variables.sh", (
        '[ -z "${NEURODESKTOP_ENV_SOURCED:-}" ] || return 0\n'
        "export NEURODESKTOP_ENV_SOURCED=1\n"
        f'export MODULEPATH="{modules}"\n'
    ))
    lmod_init = _write(tmp_path / "lmod/init/bash", (
        "module() {\n"
        '    local cache_dir="${LMOD_TEST_CACHE_DIR:-$HOME/.cache/lmod}"\n'
        '    if [ "$1" = "--config-json" ]; then\n'
        '        printf \'{"configT":{"usrCacheDir":"%s"}}\\n\' "$cache_dir" >&2\n'
        '        return 0\n'
        '    fi\n'
        '    marker=no; [ -f "$cache_dir/invalidated" ] && marker=yes\n'
        f'    printf "%s|%s|%s|%s|%s\\n" "$(id -un)" "$LMOD_SHORT_TIME" "$MODULEPATH" '
        f'"$marker" "$*" >> "{calls}"\n'
        f"    return {module_status}\n"
        "}\n"
    ))
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "NEURODESKTOP_WARM_MODULES_DIR": str(modules),
        "NEURODESKTOP_WARM_LMOD_INIT": str(lmod_init),
        "NEURODESKTOP_WARM_ENV_SCRIPT": str(env_script),
    }
    env.pop("NEURODESKTOP_LMOD_CACHE_WARMUP", None)
    return env, calls, modules, home


def _run(env):
    return subprocess.run(
        ["bash", str(_source("warm_module_cache.sh"))],
        env=env, capture_output=True, text=True, timeout=30,
    )


def test_builds_a_fresh_user_cache_for_the_cvmfs_modulepath(tmp_path):
    env, calls, modules, home = _fixture(tmp_path)
    # A stale guard from the caller must not stop MODULEPATH being derived.
    env["NEURODESKTOP_ENV_SOURCED"] = "1"
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert "cache built" in result.stdout
    user, short_time, modulepath, invalidated, args = calls.read_text().strip().split("|")
    assert user == subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    # Always written, and never reusing yesterday's list of published tools.
    assert short_time == "0"
    assert invalidated == "yes"
    assert modulepath == str(modules)
    assert args == "--quiet avail"
    assert (home / ".cache/lmod").is_dir()
    assert (home / ".cache/lmod").stat().st_mode & 0o777 == 0o700


def test_uses_the_cache_directory_reported_by_initialized_lmod(tmp_path):
    env, calls, _, home = _fixture(tmp_path)
    cache_dir = tmp_path / "custom cache/lmod"
    with open(env["NEURODESKTOP_WARM_ENV_SCRIPT"], "a") as script:
        script.write(f'export LMOD_TEST_CACHE_DIR="{cache_dir}"\n')
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert "cache built" in result.stdout
    assert calls.read_text().strip().split("|")[3] == "yes"
    assert (cache_dir / "invalidated").is_file()
    assert (cache_dir / "invalidated").stat().st_mode & 0o777 == 0o600
    assert not (home / ".cache/lmod").exists()
    assert not (home / ".lmod.d").exists()


def test_skips_without_mounted_cvmfs_modules(tmp_path):
    env, calls, modules, _ = _fixture(tmp_path)
    modules.rmdir()
    result = _run(env)
    assert result.returncode == 0
    assert "unavailable" in result.stdout
    assert not calls.exists()


def test_can_be_disabled(tmp_path):
    env, calls, _, _ = _fixture(tmp_path)
    env["NEURODESKTOP_LMOD_CACHE_WARMUP"] = "0"
    result = _run(env)
    assert result.returncode == 0
    assert "Disabled" in result.stdout
    assert not calls.exists()


def test_lmod_failure_never_fails_startup(tmp_path):
    env, calls, _, _ = _fixture(tmp_path, module_status=3)
    result = _run(env)
    assert result.returncode == 0
    assert calls.exists()
    assert "[WARN]" in result.stdout


def test_root_builds_as_the_notebook_user_with_a_clean_environment(tmp_path):
    env, calls, _, home = _fixture(tmp_path)
    shims = tmp_path / "shims"
    log = tmp_path / "runuser.log"
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    # Pretend to be root for the launcher only; the stub runuser then runs the
    # build as this test's user, as the real one would as the notebook user.
    _write(shims / "id", (
        "#!/bin/bash\n"
        f'if [ "$1" = "-u" ] && [ -z "${{AS_USER:-}}" ]; then echo 0; else echo "{me}"; fi\n'
    ), 0o755)
    _write(shims / "getent", f'#!/bin/bash\n[ "$2" = "alice" ] && echo "alice:x:1000:100::{home}:/bin/bash"\n', 0o755)
    _write(shims / "runuser", (
        "#!/bin/bash\n"
        f'printf "%s\\n" "$*" > "{log}"\n'
        '[ "$1" = "-u" ] && [ "$3" = "--" ] || exit 99\n'
        "shift 3\n"
        'exec env AS_USER=1 "$@"\n'
    ), 0o755)
    env.update(PATH=f"{shims}:{env['PATH']}", NB_USER="alice", HOME="/root-home",
               STARTUP_SECRET="root-only", NEURODESK_LMOD_SYSTEM_CACHE="0")
    result = _run(env)
    assert result.returncode == 0, result.stdout + result.stderr
    invocation = log.read_text()
    assert invocation.startswith("-u alice -- env -i ")
    assert f"HOME={home}" in invocation
    assert "NEURODESK_LMOD_SYSTEM_CACHE=0" in invocation
    assert "STARTUP_SECRET" not in invocation
    assert calls.read_text().count("--quiet avail") == 1
    assert (home / ".cache/lmod").is_dir()


def test_deferred_startup_launches_warmup_without_delaying_done(tmp_path):
    script = _source("deferred_startup.sh").read_text()
    run = script[script.index('echo "[deferred] Starting deferred initialization..."'):]
    warm = _write(tmp_path / "warm.sh", f'#!/bin/bash\nsleep 2\ntouch "{tmp_path}/warmed"\n', 0o755)
    assert run.count("/opt/neurodesktop/warm_module_cache.sh") == 2
    run = run.replace("/opt/neurodesktop/warm_module_cache.sh", str(warm))
    stubs = (
        f'start_cvmfs() {{ touch "{tmp_path}/cvmfs"; }}\n'
        "start_slurm() { :; }\n"
        f'DEFERRED_DONE="{tmp_path}/done"\n'
    )
    started = time.monotonic()
    subprocess.run(["bash", "-c", stubs + run], check=True, timeout=10,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert time.monotonic() - started < 1.5
    assert (tmp_path / "done").exists()
    assert not (tmp_path / "warmed").exists()
    deadline = time.monotonic() + 10
    while not (tmp_path / "warmed").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert (tmp_path / "warmed").exists(), "the warm-up must still run after startup is done"


def test_warms_system_cache_invalidates_existing_user_cache_and_warms_terse(tmp_path):
    env, calls, _, home = _fixture(tmp_path)
    sys_cache_dir = tmp_path / "sys-cache"
    sys_cache_dir.mkdir()
    (sys_cache_dir / "spiderT.lua").write_text("spiderT = {}\n")
    existing_user_cache = home / ".cache/lmod"
    existing_user_cache.mkdir(parents=True)
    (existing_user_cache / "spiderT.x86_64_Linux.lua").write_text("spiderT = {}\n")
    _write(
        tmp_path / "lmod/init/bash",
        (
            "module() {\n"
            '    local cache_dir="${LMOD_TEST_CACHE_DIR:-$HOME/.cache/lmod}"\n'
            '    if [ "$1" = "--config-json" ]; then\n'
            f'        printf \'{{"configT":{{"usrCacheDir":"%s"}},"cache":[["{sys_cache_dir}","{sys_cache_dir}/system.txt"]]}}\\n\' "$cache_dir" >&2\n'
            "        return 0\n"
            "    fi\n"
            '    marker=no; [ -f "$cache_dir/invalidated" ] && marker=yes\n'
            f'    printf "%s|%s|%s|%s|%s\\n" "$(id -un)" "${{LMOD_SHORT_TIME:-unset}}" "$MODULEPATH" '
            f'"$marker" "$*" >> "{calls}"\n'
            "    return 0\n"
            "}\n"
        ),
    )
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert "cache built" in result.stdout
    lines = [line.split("|") for line in calls.read_text().strip().splitlines()]
    assert len(lines) == 2
    assert lines[0][1] == "unset"
    assert lines[0][3] == "yes"
    assert lines[0][4] == "--quiet avail"
    assert lines[1][1] == "unset"
    assert lines[1][4] == "--quiet --terse avail"
    assert (existing_user_cache / "invalidated").is_file()


def test_shell_switches_between_offline_and_mounted_modules(tmp_path):
    """A fresh source must replace stale paths, even in an initialized shell."""
    local = tmp_path / "local store"
    offline = local / "modules"
    offline.mkdir(parents=True)
    root = tmp_path / "repo"
    modules = root / "neurodesk-modules"
    script = tmp_path / "environment_variables.sh"
    script.write_text(
        _source("environment_variables.sh").read_text()
        .replace("/cvmfs/neurodesk.ardc.edu.au/", f"{root}/")
    )

    # Only the mount location is redirected. Each child sees the exported
    # environment a newly launched tool would inherit.
    result = subprocess.run(
        ["bash", "-ec", """
        report() {
            source "$1" >/dev/null
            bash -c 'printf "%s|%s\\n" "$CVMFS_DISABLE" "$MODULEPATH"'
        }
        report "$1"
        mkdir -p "$2/mri" "$2/atlas"
        report "$1"
        rmdir "$2/mri" "$2/atlas"
        report "$1"
        """, "bash", str(script), str(modules)],
        env={
            "PATH": os.environ["PATH"], "HOME": str(tmp_path), "USER": "jovyan",
            "NEURODESKTOP_LOCAL_CONTAINERS": str(local), "MODULEPATH": "/stale",
            "CVMFS_DISABLE": "false", "LC_ALL": "C",
        },
        capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"true|{offline}/",
        f"false|{offline}/:{modules}/atlas:{modules}/mri",
        f"true|{offline}/",
    ]


def test_environment_variables_wires_and_cleans_lmod_rc(tmp_path):
    cvmfs_root = tmp_path / "cvmfs" / "neurodesk.ardc.edu.au"
    cvmfs_modules = cvmfs_root / "neurodesk-modules"
    (cvmfs_modules / "mri").mkdir(parents=True)
    (cvmfs_modules / "README.txt").write_text("not a category\n")
    lmod_rc = cvmfs_root / "lmod-cache" / "lmodrc.lua"
    lmod_rc.parent.mkdir(parents=True)
    lmod_rc.write_text("scDescriptT = {}\n")

    script = tmp_path / "environment_variables.sh"
    script.write_text(
        _source("environment_variables.sh")
        .read_text()
        .replace("/cvmfs/neurodesk.ardc.edu.au/", f"{cvmfs_root}/")
    )

    def run_env(**overrides):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "USER": "jovyan",
            "NEURODESKTOP_LOCAL_CONTAINERS": str(tmp_path / "local"),
            "NEURODESKTOP_SLURM_MODE": "local",
            "NEURODESKTOP_MSG_SHOWN": "1",
        }
        env.update(overrides)
        res = subprocess.run(
            [
                "bash",
                "-c",
                f'source "{script}" && printf "%s|%s|%s|%s" '
                '"${LMOD_RC:-<unset>}" "$MODULEPATH" "$CVMFS_DISABLE" '
                '"$(type -t _neurodesk_configure_lmod_rc || echo unset)"',
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        return res.stdout.split("|")

    # Sets LMOD_RC, filters non-directory entries, and unsets helper functions.
    rc, mp, disabled, helper_type = run_env()
    assert rc == str(lmod_rc)
    assert mp == str(cvmfs_modules / "mri")
    assert disabled == "false"
    assert helper_type == "unset"

    # Appends on Lmod 8+, preserves single-file LMOD_RC on Lmod 6.
    rc, _, _, _ = run_env(LMOD_RC="/etc/site-lmodrc.lua", LMOD_VERSION="8.7.60")
    assert rc == f"/etc/site-lmodrc.lua:{lmod_rc}"
    rc, _, _, _ = run_env(LMOD_RC="/etc/site-lmodrc.lua", LMOD_VERSION="6.6")
    assert rc == "/etc/site-lmodrc.lua"

    # Opt-out removes only Neurodesk's entry.
    rc, _, _, _ = run_env(
        LMOD_RC=f"/etc/site-lmodrc.lua:{lmod_rc}",
        NEURODESK_LMOD_SYSTEM_CACHE="0",
    )
    assert rc == "/etc/site-lmodrc.lua"

    # Missing lmodrc.lua removes Neurodesk's entry cleanly.
    lmod_rc.unlink()
    rc, _, _, _ = run_env(LMOD_RC=str(lmod_rc))
    assert rc == "<unset>"
