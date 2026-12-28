"""Execute agent launchers and tool shells with isolated image paths."""

import os
import shlex
import subprocess

import pytest

from testlib import repo_path


@pytest.fixture
def image(tmp_path):
    paths = {
        path: tmp_path / str(index)
        for index, path in enumerate([
            "/opt/neurodesktop/agent_shell_setup.sh",
            "/opt/neurodesktop/t3-agent-exec",
            "/opt/neurodesktop/agent_bash_env.sh",
            "/opt/neurodesktop/opencode_update_config.py",
            "/opt/neurodesktop/environment_variables.sh",
            "/etc/profile.d/lmod.sh",
            "/usr/share/module.sh",
            "/usr/share/lmod/lmod/init/bash",
            "/opt/AGENTS.md",
            "/usr/bin/codex",
            "/usr/bin/opencode",
            "/opt/jovyan_defaults/.local/bin/claude",
            "/opt/neurodesktop/agents_previous_seeds.sha256",
        ])
    }

    def install(source, target):
        text = repo_path(source).read_text()
        for original, replacement in paths.items():
            text = text.replace(original, str(replacement))
        target.write_text(text)
        target.chmod(0o755)
        return target

    for name in ("agent_shell_setup.sh", "agent_bash_env.sh"):
        install(f"config/agents/{name}", paths[f"/opt/neurodesktop/{name}"])
    install("config/agents/t3-agent-exec", paths["/opt/neurodesktop/t3-agent-exec"])
    install("config/agents/opencode_update_config.py", paths["/opt/neurodesktop/opencode_update_config.py"])
    paths["/opt/neurodesktop/environment_variables.sh"].write_text(
        'echo environment-banner\n: "$UNSET_ENVIRONMENT_VARIABLE"\n'
        'export MODULEPATH=/test/catalogue\n'
    )
    for path in ("/etc/profile.d/lmod.sh", "/usr/share/module.sh", "/usr/share/lmod/lmod/init/bash"):
        paths[path].write_text(
            f"export INIT_PATH={shlex.quote(path)}\n"
            'export BASH_ENV=/missing/raw-lmod-initializer\n'
            'module() { case "$*" in\n'
            '  "load test/1") export MODULE_LOADED=yes ;;\n'
            '  "--version") echo Lmod-test ;;\n'
            '  *) return 1 ;;\n'
            'esac; }\n'
        )
    paths["/opt/AGENTS.md"].write_text("Environment guidance revision: test-revision\n")
    return paths, install


def run(script, tmp_path, **extra_env):
    env = {k: v for k, v in os.environ.items()
           if k not in ("BASH_ENV", "NEURODESKTOP_PREVIOUS_BASH_ENV")
           and not k.startswith("BASH_FUNC_")}
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", script],
        env={**env, "HOME": str(tmp_path), **extra_env},
        cwd=tmp_path, text=True, capture_output=True, timeout=10,
    )


@pytest.mark.parametrize("layout", ["profile", "module", "legacy"])
@pytest.mark.parametrize("strict", [False, True])
def test_initializer_loads_modules_and_preserves_shell_options(image, tmp_path, layout, strict):
    paths, _ = image
    if layout != "profile":
        paths["/etc/profile.d/lmod.sh"].unlink()
    if layout == "legacy":
        paths["/usr/share/module.sh"].unlink()
    initializer = paths["/opt/neurodesktop/agent_bash_env.sh"]
    result = run(
        ("set -euo pipefail\n" if strict else "set -eo pipefail\n")
        + f'source {initializer}\n'
        + 'module load test/1\nprintf "%s %s %s\\n" "$MODULEPATH" "$MODULE_LOADED" "$INIT_PATH"\n'
        + ('[[ "$-" == *u* ]]' if strict else '[[ "$-" != *u* ]]'), tmp_path,
    )
    assert result.returncode == 0, result.stderr
    expected = {"profile": "/etc/profile.d/lmod.sh", "module": "/usr/share/module.sh",
                "legacy": "/usr/share/lmod/lmod/init/bash"}[layout]
    assert result.stdout == f"/test/catalogue yes {expected}\n"
    assert not result.stderr


@pytest.mark.parametrize("launcher,args", [
    ("codex_exec", []), ("claude_exec", []), ("opencode", ["acp"]),
    ("t3-provider-bin/codex", ["app-server"]),
    ("t3-provider-bin/claude", []), ("t3-provider-bin/opencode", []),
])
def test_launchers_initialize_fresh_tool_shells_without_protocol_banners(image, tmp_path, launcher, args):
    paths, install = image
    for binary in ("/usr/bin/codex", "/usr/bin/opencode", "/opt/jovyan_defaults/.local/bin/claude"):
        paths[binary].write_text(
            '#!/bin/sh\nexec bash --noprofile --norc -c '
            "'module load test/1; test \"$MODULE_LOADED\" = yes && echo protocol-ok'\n"
        )
        paths[binary].chmod(0o755)
    wrapper = install(f"config/agents/{launcher}", tmp_path / "launcher")
    result = run(shlex.join([str(wrapper), *args]), tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "protocol-ok\n"
    assert not result.stderr


def test_setup_preserves_existing_initializer_and_survives_repeated_setup(image, tmp_path):
    paths, _ = image
    previous = tmp_path / "previous.sh"
    previous.write_text('export USER_INITIALIZED=yes\n')
    setup = paths["/opt/neurodesktop/agent_shell_setup.sh"]
    result = run(
        f'. {setup}\n. {setup}\n'
        "bash -c 'module load test/1; printf \"%s %s\\n\" \"$USER_INITIALIZED\" \"$MODULE_LOADED\"'",
        tmp_path, BASH_ENV=str(previous),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "yes yes\n"


def test_missing_host_initializer_does_not_block_tool_shells(image, tmp_path):
    # Apptainer passes a host BASH_ENV whose path is not mounted in the container.
    paths, _ = image
    setup = paths["/opt/neurodesktop/agent_shell_setup.sh"]
    result = run(
        f'. {setup}\n'
        "bash -c 'module load test/1; printf \"%s\\n\" \"$MODULE_LOADED\"'",
        tmp_path, BASH_ENV="/share/software/user/open/lmod/lmod/init/bash",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "yes\n"
    assert not result.stderr


def test_failing_existing_initializer_stops_the_tool_shell(image, tmp_path):
    paths, _ = image
    previous = tmp_path / "previous.sh"
    previous.write_text('return 5\n')
    setup = paths["/opt/neurodesktop/agent_shell_setup.sh"]
    result = run(f'. {setup}\nbash -c "echo unsafe"', tmp_path, BASH_ENV=str(previous))
    assert result.returncode == 5
    assert not result.stdout


def test_strict_script_stops_on_initialization_failure(image, tmp_path):
    paths, _ = image
    paths["/etc/profile.d/lmod.sh"].write_text('return 7\n')
    result = run(f'set -euo pipefail\nsource {paths["/opt/neurodesktop/agent_bash_env.sh"]}\necho unsafe', tmp_path)
    assert result.returncode == 7
    assert not result.stdout


def test_failed_automatic_initialization_prevents_tool_payload(image, tmp_path):
    paths, _ = image
    paths["/etc/profile.d/lmod.sh"].write_text('return 7\n')
    setup = paths["/opt/neurodesktop/agent_shell_setup.sh"]
    result = run(f'. {setup}\nbash -c "echo unsafe"', tmp_path)
    assert result.returncode == 7
    assert not result.stdout


def test_explicit_batch_initialization_does_not_repeat_user_setup(image, tmp_path):
    paths, _ = image
    previous = tmp_path / "previous.sh"
    previous.write_text('USER_SETUP_COUNT=$(( ${USER_SETUP_COUNT:-0} + 1 ))\n')
    setup = paths["/opt/neurodesktop/agent_shell_setup.sh"]
    initializer = paths["/opt/neurodesktop/agent_bash_env.sh"]
    result = run(
        f'BASH_ENV={previous}\n. {setup}\n'
        + shlex.join(["bash", "-c", f'source {initializer}\nprintf "%s\\n" "$USER_SETUP_COUNT"']),
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "1\n"


def test_failed_module_load_stops_a_strict_batch_script(image, tmp_path):
    paths, _ = image
    result = run(
        f'set -euo pipefail\nsource {paths["/opt/neurodesktop/agent_bash_env.sh"]}\n'
        'module load missing/1\necho unsafe', tmp_path,
    )
    assert result.returncode != 0
    assert not result.stdout


@pytest.mark.parametrize("agent_shell", [False, True])
def test_login_profile_restores_only_agent_shell_initialization(image, tmp_path, agent_shell):
    paths, install = image
    profile = install("config/agents/agent_profile.sh", tmp_path / "profile.sh")
    setup = paths["/opt/neurodesktop/agent_shell_setup.sh"]
    result = run(
        (f'. {setup}\n' if agent_shell else '')
        + f'BASH_ENV=/distribution/lmod\n. {profile}\nprintf "%s\\n" "$BASH_ENV"', tmp_path,
    )
    assert result.returncode == 0, result.stderr
    expected = str(paths["/opt/neurodesktop/agent_bash_env.sh"]) if agent_shell else "/distribution/lmod"
    assert result.stdout == expected + "\n"


@pytest.mark.parametrize("scheduler_status", [0, 1, 124])
def test_preflight_reports_live_capacity_and_preserves_project_guidance(image, tmp_path, scheduler_status):
    paths, install = image
    preflight = install("config/agents/neurodesk-agent-preflight", tmp_path / "preflight")
    # Exercise timeout invocation without making the regression wait 15 seconds.
    timeout = tmp_path / "timeout"
    timeout.write_text('#!/bin/sh\n[ "$1" = 15s ] || exit 9\nshift\nexec "$@"\n')
    timeout.chmod(0o755)
    sinfo = tmp_path / "sinfo"
    sinfo.write_text(
        '#!/bin/sh\n[ "$1" = -o ] && [ "$2" = "%P %c %m %l %t" ] || exit 8\n'
        'echo "local* 4 15002 1:00:00 idle"\n'
        f'exit {scheduler_status}\n'
    )
    sinfo.chmod(0o755)
    project = tmp_path / "AGENTS.md"
    project.write_text("Keep my analysis instructions.\n")
    result = run(str(preflight), tmp_path, PATH=f'{tmp_path}:{os.environ["PATH"]}')
    assert result.returncode == scheduler_status, result.stderr
    assert "test-revision" in result.stdout
    assert "AGENTS.md differs" in result.stdout
    assert "local* 4 15002" in result.stdout
    assert project.read_text() == "Keep my analysis instructions.\n"


def test_preflight_names_an_unedited_earlier_seed(image, tmp_path):
    """An outdated seed is not a project edit; say which guidance to follow."""
    import hashlib

    paths, install = image
    preflight = install("config/agents/neurodesk-agent-preflight", tmp_path / "preflight")
    for tool, script in [("timeout", 'shift\nexec "$@"'), ("sinfo", "echo local")]:
        (tmp_path / tool).write_text(f"#!/bin/sh\n{script}\n")
        (tmp_path / tool).chmod(0o755)
    stale = "Environment guidance revision: earlier\n"
    paths["/opt/neurodesktop/agents_previous_seeds.sha256"].write_text(
        hashlib.sha256(stale.encode()).hexdigest() + "\n"
    )
    (tmp_path / "AGENTS.md").write_text(stale)
    (tmp_path / "CLAUDE.md").write_text(stale + "Project rule.\n")

    result = run(str(preflight), tmp_path, PATH=f'{tmp_path}:{os.environ["PATH"]}')

    assert result.returncode == 0, result.stderr
    assert "AGENTS.md is an unedited copy of earlier installed guidance" in result.stdout
    assert "refresh it with: /opt/neurodesktop/seed_agents_guidance.sh AGENTS.md" in result.stdout
    assert "cp " not in result.stdout
    assert "CLAUDE.md differs from installed guidance; preserve project edits" in result.stdout
    assert (tmp_path / "AGENTS.md").read_text() == stale

    # A symlink to shared guidance is a deliberate choice, never a refresh target.
    shared = tmp_path / "shared.md"
    shared.write_text(stale)
    (tmp_path / "AGENTS.md").unlink()
    (tmp_path / "AGENTS.md").symlink_to(shared)

    result = run(str(preflight), tmp_path, PATH=f'{tmp_path}:{os.environ["PATH"]}')

    assert result.returncode == 0, result.stderr
    assert "unedited copy" not in result.stdout
    assert "AGENTS.md differs from installed guidance; preserve project edits" in result.stdout


def test_shared_shell_assets_ship_in_image():
    dockerfile = repo_path("Dockerfile").read_text()
    assets = {
        "agent_shell_setup.sh": "/opt/neurodesktop/agent_shell_setup.sh",
        "t3-agent-exec": "/opt/neurodesktop/t3-agent-exec",
        "agent_bash_env.sh": "/opt/neurodesktop/agent_bash_env.sh",
        "agent_profile.sh": "/etc/profile.d/zz-neurodesk-agent.sh",
        "neurodesk-agent-preflight": "/usr/local/bin/neurodesk-agent-preflight",
    }
    for name, target in assets.items():
        assert f"source=config/agents/{name}," in dockerfile
        assert f"/tmp/agents/{name} {target}" in dockerfile


@pytest.mark.parametrize("agent", ["codex", "claude"])
@pytest.mark.parametrize("version,expected", [
    ("2.10.0", "user"), ("2.9.0", "image"), ("2.8.9", "image"),
    ("broken", "image"), ("2.10.0-beta", "image"), (None, "image"),
])
def test_t3_uses_only_a_newer_working_user_cli(image, tmp_path, agent, version, expected):
    paths, install = image
    binary = paths["/usr/bin/codex" if agent == "codex" else "/opt/jovyan_defaults/.local/bin/claude"]
    home_bin = tmp_path / ".local/bin" / agent
    home_bin.parent.mkdir(parents=True)
    for path, label, release in [(binary, "image", "2.9.0"), (home_bin, "user", version)]:
        report = f"codex-cli {release}" if agent == "codex" else f"{release} (Claude Code)"
        probe = f"echo '{report}'" if release else "echo '9.9.9'; exit 1"
        path.write_text(
            f'#!/bin/sh\nif [ "$1" = --version ]; then {probe}; exit 0; fi\n'
            f'echo "{label}:$1:$2"\ncat\n'
        )
        path.chmod(0o755)
    wrapper = install(f"config/agents/t3-provider-bin/{agent}", tmp_path / agent)
    result = run(f"echo protocol-input | {wrapper} app-server 'two words'", tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{expected}:app-server:two words\nprotocol-input\n"
    assert not result.stderr
