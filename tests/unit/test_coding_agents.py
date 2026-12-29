from dataclasses import dataclass
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
import pytest

from testlib import repo_path, resolve_source, run_cmd_streams

def run_cmd(cmd):
    """Utility to run a shell command and return its exit code and output."""
    process = subprocess.run(
        cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    return process.returncode, process.stdout.strip()

def opencode_wrapper_path():
    """Return the OpenCode wrapper under test, honouring an explicit override."""
    override = os.environ.get("NEURODESKTOP_TEST_OPENCODE_WRAPPER")
    if override:
        return Path(override)
    return resolve_source("/usr/local/sbin/opencode", "config/agents/opencode")


def opencode_update_config_path():
    return resolve_source(
        "/opt/neurodesktop/opencode_update_config.py",
        "config/agents/opencode_update_config.py",
    )


def codex_wrapper_path():
    return resolve_source("/usr/local/sbin/codex", "config/agents/codex")


def codex_exec_path():
    return resolve_source("/opt/neurodesktop/codex-exec", "config/agents/codex_exec")


def claude_wrapper_path():
    return resolve_source("/usr/local/sbin/claude", "config/agents/claude")


def claude_exec_path():
    return resolve_source(
        "/opt/neurodesktop/claude-exec", "config/agents/claude_exec"
    )


def test_dockerfile_pins_the_native_claude_install():
    dockerfile = resolve_source("/opt/Dockerfile", "Dockerfile").read_text(
        encoding="utf-8"
    )

    assert 'ARG CLAUDE_CODE_VERSION="2.1.316"' in dockerfile
    assert "bash -s -- ${CLAUDE_CODE_VERSION}" in dockerfile
    assert "bash -s -- stable" not in dockerfile


@pytest.mark.parametrize("dockerfile_path", ["Dockerfile"])
@pytest.mark.parametrize(
    ("reported_version", "exit_code", "accepted"),
    [(None, 0, True), ("0.0.0", 0, False), (None, 1, False)],
)
def test_dockerfiles_verify_the_installed_codex_version(
    tmp_path, dockerfile_path, reported_version, exit_code, accepted
):
    """Execute each build guard against matching, stale, and failing CLIs."""
    dockerfile = repo_path(dockerfile_path).read_text(encoding="utf-8")
    version = re.search(r'ARG CODEX_CLI_VERSION="([^"]+)"', dockerfile).group(1)
    check = " && ".join(
        line.strip().removeprefix("&& ").removesuffix(" \\")
        for line in dockerfile.splitlines()
        if "codex_installed_version=" in line or 'test "$codex_installed_version"' in line
    )
    binary = tmp_path / "codex"
    binary.write_text(
        "#!/bin/sh\n"
        'printf "%s" "${CODEX_HOME:-$HOME/.codex}" > "$PROBE_HOME"\n'
        f"printf '%s\\n' 'codex-cli {reported_version or version}'\n"
        f"exit {exit_code}\n"
    )
    binary.chmod(0o755)

    result = subprocess.run(
        ["/bin/sh", "-c", check],
        env={"PATH": str(tmp_path), "CODEX_CLI_VERSION": version,
             "HOME": "/home/jovyan", "PROBE_HOME": str(tmp_path / "probe-home")},
        capture_output=True,
        text=True,
    )

    assert (result.returncode == 0) is accepted, result.stderr
    assert (tmp_path / "probe-home").read_text() == "/root/.codex"


@pytest.mark.parametrize(
    ("reported_version", "exit_code", "accepted"),
    [(None, 0, True), ("0.0.0", 0, False), (None, 1, False)],
)
def test_agentic_dockerfile_verifies_the_installed_opencode_version(
    tmp_path, reported_version, exit_code, accepted
):
    """Execute the agentic Dockerfile OpenCode version guard against matching, stale, and failing CLIs."""
    dockerfile = repo_path("config/agentic/Dockerfile").read_text(encoding="utf-8")
    version = re.search(r'ARG OPENCODE_VERSION="([^"]+)"', dockerfile).group(1)
    check = " && ".join(
        line.strip().removeprefix("&& ").removesuffix(" \\")
        for line in dockerfile.splitlines()
        if "opencode_installed_version=" in line or 'test "$opencode_installed_version"' in line
    )
    binary = tmp_path / "opencode"
    binary.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' 'opencode v{reported_version or version}'\n"
        f"exit {exit_code}\n"
    )
    binary.chmod(0o755)

    result = subprocess.run(
        ["/bin/sh", "-c", check],
        env={"PATH": str(tmp_path), "OPENCODE_VERSION": version},
        capture_output=True,
        text=True,
    )

    assert (result.returncode == 0) is accepted, result.stderr


def test_codex_version_probe_keeps_stderr_diagnostics_separate(tmp_path):
    binary = tmp_path / "codex"
    binary.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' 'codex-cli 0.167.0'\n"
        "printf '%s\\n' 'WARNING: stale arg0 cleanup failed' >&2\n"
    )
    binary.chmod(0o755)

    code, version, diagnostics = run_cmd_streams(str(binary))

    assert code == 0
    assert version == "codex-cli 0.167.0"
    assert diagnostics == "WARNING: stale arg0 cleanup failed"


@pytest.fixture(scope="module")
def npm_semver_path() -> str:
    npm_executable = shutil.which("npm")
    assert npm_executable, "npm is required to resolve semver for compatibility guard tests"
    completed = subprocess.run(
        [
            "node",
            "-e",
            (
                "const fs = require('node:fs');"
                "const { createRequire } = require('node:module');"
                "const req = createRequire(fs.realpathSync(process.argv[1]));"
                "process.stdout.write(req.resolve('semver'));"
            ),
            npm_executable,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


@pytest.mark.parametrize(
    ("supported_range", "codex_version", "range_exception", "expected_code", "expected_output"),
    [
        ("^0.172.0", "0.172.0", "", 0, "satisfies codex-acp ^0.172.0"),
        ("^0.172.0", "0.172.3", "", 0, "satisfies codex-acp ^0.172.0"),
        ("^0.172.0", "0.173.0", "", 1, "outside codex-acp's supported range ^0.172.0"),
        ("^0.172.0", "0.171.0", "", 1, "outside codex-acp's supported range ^0.172.0"),
        ("^0.172.0", "0.172.1-alpha.1", "", 1, "outside codex-acp's supported range ^0.172.0"),
        ("^0.172.1-alpha.0", "0.172.1-alpha.1", "", 0, "satisfies codex-acp ^0.172.1-alpha.0"),
        ("^0.172.0", "0.173.0", "0.173.0", 0, "WARNING: Allowing Codex CLI 0.173.0"),
        ("^0.172.0", "0.173.0", "0.172.9", 1, "does not match 0.173.0"),
        ("^0.172.0", "0.172.0", "0.172.0", 0, "NOTE: CODEX_ACP_RANGE_EXCEPTION=0.172.0 is unnecessary"),
        (None, "0.172.0", "", 1, "does not declare an @openai/codex dependency"),
        (None, "0.172.0", "0.172.0", 1, "does not declare an @openai/codex dependency"),
        ("", "0.172.0", "", 1, "invalid or unbounded @openai/codex range"),
        ("", "0.172.0", "0.172.0", 1, "invalid or unbounded @openai/codex range"),
        ("*", "0.172.0", "", 1, "invalid or unbounded @openai/codex range"),
        ("*", "0.172.0", "0.172.0", 1, "invalid or unbounded @openai/codex range"),
        ("latest", "0.172.0", "", 1, "invalid or unbounded @openai/codex range"),
        ("latest", "0.172.0", "0.172.0", 1, "invalid or unbounded @openai/codex range"),
        ("^0.172.0", "not-a-version", "", 2, "Invalid Codex CLI version"),
    ],
)
def test_codex_acp_compatibility_guard(
    tmp_path,
    npm_semver_path,
    supported_range,
    codex_version,
    range_exception,
    expected_code,
    expected_output,
):
    """Enforce codex-acp's declared @openai/codex semver range and explicit exceptions."""
    package = tmp_path / "package.json"
    metadata: dict[str, dict[str, str]] = {"dependencies": {}}
    if supported_range is not None:
        metadata["dependencies"]["@openai/codex"] = supported_range
    package.write_text(json.dumps(metadata), encoding="utf-8")

    cmd = [
        "node",
        str(repo_path("scripts/verify_codex_acp_compatibility.cjs")),
        str(package),
        codex_version,
        npm_semver_path,
        range_exception,
    ]

    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = result.stdout + result.stderr

    assert result.returncode == expected_code, combined
    assert expected_output in combined


def test_codex_acp_compatibility_guard_handles_relative_and_invalid_metadata(
    tmp_path, npm_semver_path
):
    """Accept relative package.json paths and exit 2 on unreadable or invalid inputs."""
    script = str(repo_path("scripts/verify_codex_acp_compatibility.cjs"))

    valid = tmp_path / "package.json"
    valid.write_text(
        json.dumps({"dependencies": {"@openai/codex": "^0.172.0"}}),
        encoding="utf-8",
    )
    rel_result = subprocess.run(
        ["node", script, "package.json", "0.172.0", npm_semver_path],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rel_result.returncode == 0, rel_result.stdout + rel_result.stderr

    null_pkg = tmp_path / "null.json"
    null_pkg.write_text("null\n", encoding="utf-8")
    null_result = subprocess.run(
        ["node", script, str(null_pkg), "0.172.0", npm_semver_path],
        capture_output=True,
        text=True,
        check=False,
    )
    assert null_result.returncode == 2
    assert "is not a JSON object" in null_result.stderr

    malformed_pkg = tmp_path / "malformed.json"
    malformed_pkg.write_text("{not-json\n", encoding="utf-8")
    malformed_result = subprocess.run(
        ["node", script, str(malformed_pkg), "0.172.0", npm_semver_path],
        capture_output=True,
        text=True,
        check=False,
    )
    assert malformed_result.returncode == 2
    assert "Unable to read Codex compatibility metadata" in malformed_result.stderr

    bad_semver = tmp_path / "bad_semver.json"
    bad_semver.write_text("{}\n", encoding="utf-8")
    bad_semver_result = subprocess.run(
        ["node", script, str(valid), "0.172.0", str(bad_semver)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_semver_result.returncode == 2
    assert "does not export valid, validRange, and satisfies" in bad_semver_result.stderr

    missing_result = subprocess.run(
        ["node", script, str(tmp_path / "missing.json"), "0.172.0", npm_semver_path],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_result.returncode == 2
    assert "Unable to read Codex compatibility metadata" in missing_result.stderr


def test_dockerfile_runs_codex_acp_compatibility_guard():
    """The tested guard must run before removing the adapter's vendored binary."""
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")

    assert (
        "source=scripts/verify_codex_acp_compatibility.cjs," in dockerfile
    )
    assert 'ARG CODEX_ACP_RANGE_EXCEPTION=""' in dockerfile
    assert '"${CODEX_ACP_RANGE_EXCEPTION}"' in dockerfile
    guard_pos = dockerfile.index("node /tmp/verify_codex_acp_compatibility.cjs")
    cleanup_pos = dockerfile.index("node_modules/@openai/codex-*")
    assert guard_pos < cleanup_pos


def test_agent_slurm_template_uses_the_submission_directory():
    guidance = resolve_source("/opt/AGENTS.md", "config/agents/AGENTS.md").read_text(
        encoding="utf-8"
    )

    assert 'PROJECT_DIR="${SLURM_SUBMIT_DIR:-$PWD}"' in guidance
    assert "Slurm executes a spool copy" in guidance


def agent_guidance():
    """The workspace contract installed as /opt/AGENTS.md."""
    return resolve_source("/opt/AGENTS.md", "config/agents/AGENTS.md").read_text(
        encoding="utf-8"
    )


def test_agent_guidance_has_a_non_blocking_discovery_and_decision_fast_path():
    guidance = agent_guidance()
    compact = " ".join(guidance.split())

    assert "blocking question" in compact
    assert "A universe is not a job" in compact
    assert "metadata-only DataLad clones" in compact
    assert "analysis_00_download_data.sh" in guidance
    assert "alternative spellings and acronyms" in compact
    assert "git rev-parse --is-inside-work-tree" in guidance
    assert "Always ask the user which tool" not in guidance


def test_agent_guidance_prevents_stale_outputs_and_false_job_success():
    guidance = agent_guidance()
    compact = " ".join(guidance.split())

    assert "atomically rename" in compact
    assert "`test -s`" in compact
    assert "Queue disappearance is not success" in compact
    assert "`sacct`" in compact
    assert "`ExitCode` `0:0`" in compact
    assert "Submit without `--wait`" in compact
    assert "Bound the monitoring period" in compact
    assert "retain the IDs of outstanding jobs for recovery" in compact
    assert "--kill-on-invalid-dep=yes" in guidance
    assert "DependencyNeverSatisfied" in guidance
    assert "wait for every terminal job" in compact
    assert "Cancel superseded jobs before retrying" in compact


def test_agent_guidance_separates_astra_validation_execution_and_provenance():
    guidance = agent_guidance()
    compact = " ".join(guidance.split())

    assert "does not execute or verify its recipe commands" in compact
    assert "save hook" in compact
    assert "**Specification:**" in guidance
    assert "**Execution:**" in guidance
    assert "**Provenance:**" in guidance
    assert "`spec-only`" in compact
    assert "remove illustrative findings before execution" in compact
    assert "preserve the original command and script version" in compact


def test_agent_guidance_keeps_the_environment_and_schema_lookup_facts():
    """Facts an agent cannot rediscover from the worked example alone."""
    guidance = agent_guidance()
    compact = " ".join(guidance.split())

    # `findings:` entries are Insight objects; `astra spec finding` returns
    # nothing, and this is the only place the repo records that.
    assert "astra spec insight" in guidance
    assert "no `Finding` class" in compact

    assert "await module.load(" in guidance
    assert "module help <name>" in guidance
    assert "mamba" in guidance and "uv" in guidance

    # A download step that is only a script leaves the input unexplained.
    assert "invisible in the graph" in compact
    assert "declare it as an output with its own recipe" in compact


@pytest.mark.parametrize("args", [["--version"], ["acp"]])
def test_opencode_machine_commands_bypass_interactive_setup(tmp_path, args):
    """ACP discovery and stdio transport must reach the real binary directly."""
    fake_opencode = tmp_path / "fake-opencode"
    fake_opencode.write_text(
        "#!/bin/sh\nprintf 'REAL_ARG:%s\\n' \"$@\"\n",
        encoding="utf-8",
    )
    fake_opencode.chmod(0o755)

    test_wrapper = tmp_path / "opencode-wrapper-test"
    wrapper_contents = opencode_wrapper_path().read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace("/usr/bin/opencode", str(fake_opencode))
    wrapper_contents = wrapper_contents.replace("/opt/neurodesktop/opencode_update_config.py", str(repo_path("config/agents/opencode_update_config.py")))
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    result = subprocess.run(
        [str(test_wrapper), *args],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(home_dir)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=5,
    )

    assert result.returncode == 0, result.stdout
    assert result.stdout.strip() == f"REAL_ARG:{args[0]}"
    assert not (tmp_path / "AGENTS.md").exists()
    assert not (home_dir / ".config/opencode/opencode.json").exists()



def run_pty_command(args, input_text, cwd, env, timeout=15, umask=-1):
    """Run an interactive wrapper under a PTY and collect combined output."""
    import pty
    import select

    master_fd, slave_fd = pty.openpty()
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
        umask=umask,
    )
    os.close(slave_fd)

    output = bytearray()
    deadline = time.monotonic() + timeout

    try:
        if input_text:
            os.write(master_fd, input_text.encode("utf-8"))

        while True:
            if time.monotonic() > deadline:
                process.kill()
                raise subprocess.TimeoutExpired(
                    args, timeout, output=output.decode("utf-8", errors="replace")
                )

            readable, _, _ = select.select([master_fd], [], [], 0.1)
            if readable:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                output.extend(chunk)

            if process.poll() is not None:
                while True:
                    readable, _, _ = select.select([master_fd], [], [], 0)
                    if not readable:
                        break
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError as exc:
                        if exc.errno == errno.EIO:
                            break
                        raise
                    if not chunk:
                        break
                    output.extend(chunk)
                break

        return process.wait(timeout=1), output.decode("utf-8", errors="replace")
    finally:
        os.close(master_fd)
        if process.poll() is None:
            process.kill()

def make_opencode_litellm_wrapper(tmp_path):
    """Create a testable OpenCode wrapper with fake LiteLLM responses."""
    wrapper_path = opencode_wrapper_path()

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    fake_bin_dir = tmp_path / "bin"
    fake_bin_dir.mkdir()

    default_config = tmp_path / "opencode-default.json"
    default_config.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "neurodesk/gpt-oss",
                "providers": {
                    "neurodesk": {
                        "package": "@ai-sdk/openai-compatible",
                        "name": "Neurodesk vLLM",
                        "settings": {
                            "baseURL": "https://llm.neurodesk.org/openai",
                            "apiKey": "{env:NEURODESK_API_KEY}",
                        },
                        "models": {
                            "gpt-oss": {
                                "name": "gpt-oss",
                                "limit": {"context": 131000, "output": 8192},
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    fake_curl = fake_bin_dir / "curl"
    fake_curl.write_text(
        """#!/bin/sh
case "$*" in
    *127.0.0.1:9/api/show*) exit 7 ;;
    */api/show*) exec /usr/bin/curl "$@" ;;
esac
outfile=""
auth=""
url=""

while [ "$#" -gt 0 ]; do
    case "$1" in
        -o)
            outfile="$2"
            shift 2
            ;;
        --config|-K)
            if [ "$2" = "-" ]; then
                while IFS= read -r cfg_line; do
                    case "$cfg_line" in
                        'header = "Authorization:'*'"')
                            auth=$(printf '%s' "$cfg_line" | sed 's/^header = "//; s/"$//')
                            ;;
                    esac
                done
            fi
            shift 2
            ;;
        -H)
            case "$2" in
                Authorization:*) auth="$2" ;;
            esac
            shift 2
            ;;
        http://*|https://*)
            url="$1"
            shift
            ;;
        *)
            shift
            ;;
    esac
done

if [ -z "$outfile" ]; then
    outfile="/dev/stdout"
    status_output="/dev/null"
else
    status_output="/dev/stdout"
fi
exec 3>"$status_output"


case "$url" in
    https://llm.neurodesk.org/openai/models)
        if [ "${FAKE_NEURODESK_MODELS_HTTP:-}" = "404" ] && [ -z "$auth" ]; then
            printf '%s' '{"detail":"Not Found"}' > "$outfile"
            printf '404' >&3
            exit 0
        fi
        case "$auth" in
            "Authorization: Bearer neurodesk-test-key"|"Authorization: Bearer new-neurodesk-key")
                if [ -n "${FAKE_NEURODESK_MODELS_JSON:-}" ]; then
                    printf '%s' "$FAKE_NEURODESK_MODELS_JSON" > "$outfile"
                else
                    printf '%s' '{"data":[{"id":"model-alpha"},{"id":"openai/gpt-4.1-mini"}]}' > "$outfile"
                fi
                printf '200' >&3
                ;;
            *)
                printf '%s' '{"error":{"message":"Authentication Error, No api key passed in."}}' > "$outfile"
                printf '401' >&3
                ;;
        esac
        ;;
    *llm.neurodesk.org*)
        printf '%s' '{"error":{"message":"unexpected Neurodesk URL"}}' > "$outfile"
        printf '302' >&3
        ;;
    *llm.jetstream-cloud.org*)
        printf '%s' '{"error":"unavailable"}' > "$outfile"
        printf '503' >&3
        ;;
    *127.0.0.1:11434/api/tags*)
        if [ "${FAKE_OLLAMA_MODELS:-}" = "1" ]; then
            printf '%s' '{"models":[{"name":"local-model:latest"}]}' > "$outfile"
            printf '200' >&3
        else
            printf '%s' '{}' > "$outfile"
            printf '000' >&3
        fi
        ;;
    *127.0.0.1:9/api/tags*)
        if [ "${FAKE_OLLAMA_MODELS:-}" = "1" ]; then
            printf '%s' '{"models":[{"name":"local-model:latest"}]}' > "$outfile"
            printf '200' >&3
        else
            printf '%s' '{}' > "$outfile"
            printf '000' >&3
        fi
        ;;
    *host.docker.internal:11434/api/tags*)
        if [ "${FAKE_OLLAMA_MODELS:-}" = "1" ]; then
            printf '%s' '{"models":[{"name":"local-model:latest"}]}' > "$outfile"
            printf '200' >&3
        else
            printf '%s' '{}' > "$outfile"
            printf '000' >&3
        fi
        ;;
    *127.0.0.1:"${FAKE_OLLAMA_SHOW_PORT:-none}"/api/tags*)
        printf '%s' '{"models":[{"name":"local-model:latest"}]}' > "$outfile"
        printf '200' >&3
        ;;
    *api/tags*)
        printf '%s' '{}' > "$outfile"
        printf '000' >&3
        ;;
    *)
        printf '%s' '{}' > "$outfile"
        printf '000' >&3
        ;;
esac
""",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    fake_opencode = tmp_path / "fake-opencode"
    fake_opencode.write_text("#!/bin/sh\necho \"FAKE_OPENCODE:$*\"\n", encoding="utf-8")
    fake_opencode.chmod(0o755)

    test_wrapper = tmp_path / "opencode-wrapper-test"
    wrapper_contents = wrapper_path.read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        'OPENCODE_DEFAULT_CONFIG_FILE="/opt/jovyan_defaults/.config/opencode/opencode.json"',
        f'OPENCODE_DEFAULT_CONFIG_FILE="{default_config}"',
    )
    helper_assignment = (
        'OPENCODE_UPDATE_CONFIG_HELPER="/opt/neurodesktop/opencode_update_config.py"'
    )
    assert helper_assignment in wrapper_contents
    wrapper_contents = wrapper_contents.replace(
        helper_assignment,
        f'OPENCODE_UPDATE_CONFIG_HELPER="{opencode_update_config_path()}"',
    )
    wrapper_contents = wrapper_contents.replace("/usr/bin/opencode", str(fake_opencode))
    wrapper_contents = wrapper_contents.replace("/opt/neurodesktop/opencode_update_config.py", str(repo_path("config/agents/opencode_update_config.py")))
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    (tmp_path / "AGENTS.md").write_text("test", encoding="utf-8")

    env = {
        **os.environ,
        "HOME": str(home_dir),
        "PATH": f"{fake_bin_dir}:{os.environ['PATH']}",
        "NO_COLOR": "1",
        "TERM": "xterm",
    }
    env.pop("NEURODESK_API_KEY", None)
    env.pop("OPENCODE_MODEL_PROFILE", None)
    env.pop("OPENCODE_STARTUP_VERBOSE", None)
    env.pop("XDG_STATE_HOME", None)
    env.pop("NBI_SETUP_SCRIPT", None)
    env.pop("BR_MCP_TOKEN", None)

    return test_wrapper, home_dir, env

def test_opencode_shows_litellm_models_after_api_key_creation(tmp_path):
    """Verify first-time Neurodesk key setup shows LiteLLM models and updates OpenCode."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n2\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "OpenCode model setup" in output
    assert "Provider status" in output
    assert "llm.neurodesk.org  needs API key" in output
    assert "Checking llm.neurodesk.org API" not in output
    assert (
        "Set OPENCODE_STARTUP_VERBOSE=1 to show endpoint probe details."
        in output
    )
    assert "Open https://llm.neurodesk.org and create an account" in output
    assert "Click your user avatar -> Settings -> Account." in output
    assert (
        'Scroll to the "API Keys" section, then click "Create new secret key" / "Show"'
        in output
    )
    assert "Paste Neurodesk API key (input hidden, press Enter when done):" in output
    assert "API key verified with llm.neurodesk.org." in output
    assert "Available llm.neurodesk.org models:" in output
    assert "1) model-alpha" in output
    assert "2) openai/gpt-4.1-mini" in output
    assert "Enter model number [1-2]:" in output
    assert "Choose the default model [" not in output
    assert "OpenCode default model set to neurodesk/openai/gpt-4.1-mini." in output
    assert "Brain Researcher MCP server setup" in output

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    neurodesk_provider = user_config["providers"]["neurodesk"]
    assert user_config["model"] == "neurodesk/openai/gpt-4.1-mini"
    assert neurodesk_provider["name"] == "Neurodesk LLMs"
    assert (
        neurodesk_provider["settings"]["baseURL"]
        == "https://llm.neurodesk.org/openai"
    )
    assert list(neurodesk_provider["models"]) == ["model-alpha", "openai/gpt-4.1-mini"]

def test_opencode_drops_the_legacy_global_agents_md_instruction(tmp_path):
    """An existing config keeps only the editable per-project AGENTS.md.

    Earlier releases wrote "instructions": ["/opt/AGENTS.md"] into
    ~/.config/opencode/opencode.json. That read-only copy shadowed the
    AGENTS.md the wrapper seeds into the working directory, so a user editing
    it saw no effect. The wrapper must strip that entry from configs already
    on disk while preserving instructions the user added themselves.
    """
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    config_path = home_dir / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({
            "model": "neurodesk/gpt-oss",
            "instructions": ["/opt/AGENTS.md", "./docs/my-rules.md"],
            "provider": {},
        }),
        encoding="utf-8",
    )
    env["NEURODESK_API_KEY"] = "neurodesk-test-key"
    env["OPENCODE_MODEL_PROFILE"] = "neurodesk"

    returncode, output = run_pty_command(
        [str(test_wrapper)], "n\n", cwd=tmp_path, env=env
    )

    assert returncode == 0, output
    user_config = json.loads(config_path.read_text(encoding="utf-8"))
    assert user_config["instructions"] == ["./docs/my-rules.md"]

def test_opencode_removes_an_instructions_key_left_empty(tmp_path):
    """Stripping the only entry drops the key instead of leaving an empty list."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    config_path = home_dir / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({
            "model": "neurodesk/gpt-oss",
            "instructions": ["/opt/AGENTS.md"],
            "provider": {},
        }),
        encoding="utf-8",
    )
    env["NEURODESK_API_KEY"] = "neurodesk-test-key"
    env["OPENCODE_MODEL_PROFILE"] = "neurodesk"

    returncode, output = run_pty_command(
        [str(test_wrapper)], "n\n", cwd=tmp_path, env=env
    )

    assert returncode == 0, output
    user_config = json.loads(config_path.read_text(encoding="utf-8"))
    assert "instructions" not in user_config


def _run_opencode_with_model_profile(test_wrapper, env, cwd, profile="neurodesk"):
    """Run the wrapper non-interactively against the fake LiteLLM server."""
    env = {
        **env,
        "NEURODESK_API_KEY": "neurodesk-test-key",
        "OPENCODE_MODEL_PROFILE": profile,
    }
    return run_pty_command([str(test_wrapper)], "n\n", cwd=cwd, env=env)


def test_opencode_model_refresh_preserves_user_settings_across_runs(tmp_path):
    """Refreshing detected models keeps user-owned configuration intact.

    The refresh owns only the model lists and endpoints of the three managed
    providers. Other providers, MCP servers, user instructions, per-model
    customisations and extra provider options must survive, models the
    server no longer lists must disappear, and a second run must not change
    the file again.
    """
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["FAKE_OLLAMA_MODELS"] = "1"
    env["OLLAMA_HOST"] = "http://127.0.0.1:9"
    config_path = home_dir / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps({
            "theme": "tokyonight",
            "model": "neurodesk/retired-model",
            "instructions": ["./docs/my-rules.md"],
            "mcp": {"custom": {"type": "local", "command": ["my-mcp"]}},
            "provider": {
                "anthropic": {"options": {"apiKey": "{env:ANTHROPIC_API_KEY}"}},
                "neurodesk": {
                    "name": "Old name",
                    "options": {
                        "baseURL": "https://stale.example/openai",
                        "apiKey": "{env:MY_NEURODESK_KEY}",
                        "timeout": 5,
                    },
                    "models": {
                        "model-alpha": {
                            "name": "Alpha (custom)",
                            "limit": {"context": 1000, "output": 10},
                        },
                        "retired-model": {"name": "retired-model"},
                    },
                },
                "ollama": {
                    "models": {
                        "local-model:latest": {
                            "limit": {"context": 4096, "output": 99999}
                        }
                    }
                },
            },
        }),
        encoding="utf-8",
    )

    returncode, output = _run_opencode_with_model_profile(
        test_wrapper, env, tmp_path
    )
    assert returncode == 0, output
    first = config_path.read_text(encoding="utf-8")
    cfg = json.loads(first)

    assert cfg["theme"] == "tokyonight"
    assert cfg["instructions"] == ["./docs/my-rules.md"]
    assert cfg["mcp"]["custom"] == {"type": "local", "command": ["my-mcp"]}
    assert cfg["provider"]["anthropic"] == {
        "options": {"apiKey": "{env:ANTHROPIC_API_KEY}"}
    }
    assert cfg["model"] == "neurodesk/model-alpha"

    # A timeout option has another OpenCode 2 spelling, so this entry is
    # refreshed in the 1.x layout; the plain Ollama entry moves.
    neurodesk = cfg["provider"]["neurodesk"]
    assert neurodesk["name"] == "Neurodesk LLMs"
    assert neurodesk["options"] == {
        "baseURL": "https://llm.neurodesk.org/openai",
        "apiKey": "{env:MY_NEURODESK_KEY}",
        "timeout": 5,
    }
    assert neurodesk["models"] == {
        "model-alpha": {
            "name": "Alpha (custom)",
            "limit": {"context": 1000, "output": 10},
        },
        "openai/gpt-4.1-mini": {"name": "openai/gpt-4.1-mini"},
    }

    assert set(cfg["provider"]) == {"anthropic", "neurodesk"}
    ollama = cfg["providers"]["ollama"]
    assert ollama["settings"]["baseURL"] == "http://127.0.0.1:9/v1"
    # The output budget may never exceed the model's context window.
    assert ollama["models"] == {
        "local-model:latest": {
            "limit": {"context": 4096, "output": 4096},
            "name": "local-model:latest",
        }
    }
    # Jetstream is unreachable in the fixture, so it keeps no models.
    assert "jetstream" not in cfg["providers"]

    returncode, output = _run_opencode_with_model_profile(
        test_wrapper, env, tmp_path
    )
    assert returncode == 0, output
    assert config_path.read_text(encoding="utf-8") == first


def test_opencode_model_refresh_seeds_providers_and_ollama_limits(tmp_path):
    """A fresh config gains every managed provider with usable defaults.

    The Neurodesk provider is seeded from the image default config, the
    providers missing there use built-in definitions, and an Ollama model
    whose context cannot be probed receives the wrapper's fallback limits.
    """
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["FAKE_OLLAMA_MODELS"] = "1"
    env["OLLAMA_HOST"] = "http://127.0.0.1:9"

    returncode, output = _run_opencode_with_model_profile(
        test_wrapper, env, tmp_path, profile="ollama"
    )

    assert returncode == 0, output
    assert "OpenCode default model set to ollama/local-model:latest." in output
    cfg = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert cfg["$schema"] == "https://opencode.ai/config.json"
    assert cfg["model"] == "ollama/local-model:latest"
    assert "provider" not in cfg
    assert cfg["providers"]["ollama"] == {
        "package": "@ai-sdk/openai-compatible",
        "name": "Local Ollama",
        "settings": {"baseURL": "http://127.0.0.1:9/v1"},
        "models": {
            "local-model:latest": {
                "name": "local-model:latest",
                "limit": {"context": 32768, "output": 8192},
            }
        },
    }
    assert "jetstream" not in cfg["providers"]
    neurodesk = cfg["providers"]["neurodesk"]
    assert neurodesk["package"] == "@ai-sdk/openai-compatible"
    assert neurodesk["settings"]["apiKey"] == "{env:NEURODESK_API_KEY}"
    assert list(neurodesk["models"]) == ["model-alpha", "openai/gpt-4.1-mini"]


def test_opencode_model_refresh_records_probed_ollama_context(tmp_path):
    """The context window Ollama reports for a model becomes its limit."""
    import http.server
    import threading

    class ShowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length) or b"{}")
            body = json.dumps(
                {"model_info": {"llama.context_length": 65536}}
                if request.get("name") == "local-model:latest"
                else {}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ShowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
        port = server.server_address[1]
        env["OLLAMA_HOST"] = f"http://127.0.0.1:{port}"
        env["FAKE_OLLAMA_SHOW_PORT"] = str(port)

        returncode, output = _run_opencode_with_model_profile(
            test_wrapper, env, tmp_path, profile="ollama"
        )
    finally:
        server.shutdown()
        server.server_close()

    assert returncode == 0, output
    cfg = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert cfg["model"] == "ollama/local-model:latest"
    assert cfg["providers"]["ollama"]["settings"]["baseURL"] == (
        f"http://127.0.0.1:{port}/v1"
    )
    assert cfg["providers"]["ollama"]["models"]["local-model:latest"]["limit"] == {
        "context": 65536,
        "output": 8192,
    }


def test_opencode_corrupt_config_is_left_untouched_and_opencode_starts(tmp_path):
    """A config the refresh cannot parse is never overwritten or truncated."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    config_path = home_dir / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    corrupt = '{"model": "neurodesk/model-alpha", "provider": {'
    config_path.write_text(corrupt, encoding="utf-8")

    returncode, output = _run_opencode_with_model_profile(
        test_wrapper, env, tmp_path
    )

    assert returncode == 0, output
    assert "FAKE_OPENCODE:" in output
    assert config_path.read_text(encoding="utf-8") == corrupt
    assert not config_path.with_name("opencode.json.tmp").exists()


def test_opencode_neurodesk_profile_prefers_the_curated_alias_model(tmp_path):
    """OPENCODE_MODEL_PROFILE=neurodesk must pick the "neurodesk" alias model.

    llm.neurodesk.org publishes a curated default model literally named
    "neurodesk", but its /models listing returns it last; the profile must
    not settle for whichever model the server happens to list first.
    """
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["NEURODESK_API_KEY"] = "neurodesk-test-key"
    env["OPENCODE_MODEL_PROFILE"] = "neurodesk"
    env["FAKE_NEURODESK_MODELS_JSON"] = (
        '{"data":[{"id":"qwen3"},{"id":"neurodesk"}]}'
    )

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "n\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert (
        "OPENCODE_MODEL_PROFILE=neurodesk requested; "
        "using neurodesk/neurodesk." in output
    )
    assert "OpenCode default model set to neurodesk/neurodesk." in output

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert user_config["model"] == "neurodesk/neurodesk"

def test_opencode_neurodesk_profile_falls_back_to_first_listed_model(tmp_path):
    """Without the curated alias, the profile keeps the first listed model."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["NEURODESK_API_KEY"] = "neurodesk-test-key"
    env["OPENCODE_MODEL_PROFILE"] = "neurodesk"

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "n\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert (
        "OPENCODE_MODEL_PROFILE=neurodesk requested; "
        "using neurodesk/model-alpha." in output
    )

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert user_config["model"] == "neurodesk/model-alpha"

def test_opencode_neurodesk_setup_choice_does_not_claim_known_model(tmp_path):
    """Verify unauthenticated Neurodesk is shown as key setup, not a known model."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["FAKE_OLLAMA_MODELS"] = "1"
    env["OLLAMA_HOST"] = "http://127.0.0.1:9"

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "2\nneurodesk-test-key\n2\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "Provider status" in output
    assert "Local Ollama       available: 1 model" in output
    assert "llm.neurodesk.org  needs API key" in output
    assert "Choose a default OpenCode model." in output
    assert "Local Ollama" in output
    assert "1) local-model:latest" in output
    assert "llm.neurodesk.org" in output
    assert "2) Set up API key to list models" in output
    assert "2) gpt-oss (requires API key setup)" not in output
    assert "API key verified with llm.neurodesk.org." in output
    assert "Available llm.neurodesk.org models:" in output
    assert "OpenCode default model set to neurodesk/openai/gpt-4.1-mini." in output

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert user_config["model"] == "neurodesk/openai/gpt-4.1-mini"

def test_opencode_neurodesk_404_models_response_still_prompts_for_key(tmp_path):
    """Verify unauthenticated Neurodesk API 404 still allows key setup."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["FAKE_NEURODESK_MODELS_HTTP"] = "404"

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n1\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "OpenCode model setup" in output
    assert "Provider status" in output
    assert "llm.neurodesk.org  needs API key" in output
    assert "Checking llm.neurodesk.org API" not in output
    assert "OpenAI-compatible API unavailable" not in output
    assert "Paste Neurodesk API key (input hidden, press Enter when done):" in output
    assert "API key verified with llm.neurodesk.org." in output
    assert "Available llm.neurodesk.org models:" in output
    assert "Enter model number [1-2]:" in output
    assert "OpenCode default model set to neurodesk/model-alpha." in output

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert user_config["model"] == "neurodesk/model-alpha"

def test_opencode_startup_verbose_shows_probe_details(tmp_path):
    """Verify verbose startup keeps detailed provider probe output available."""
    test_wrapper, _home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["OPENCODE_STARTUP_VERBOSE"] = "1"

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n1\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "Checking Jetstream model API (gpt-oss-120b)..." in output
    assert (
        "Checking llm.neurodesk.org API at https://llm.neurodesk.org/openai/models..."
        in output
    )
    assert "Provider probe details" in output
    assert "llm.neurodesk.org  running, API key required (HTTP 401)" in output
    assert "Set OPENCODE_STARTUP_VERBOSE=1" not in output

def test_opencode_rejected_neurodesk_key_points_to_litellm_site(tmp_path):
    """Verify rejected Neurodesk keys ask users to generate a replacement via LiteLLM."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["NEURODESK_API_KEY"] = "expired-neurodesk-key"

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "new-neurodesk-key\n1\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "llm.neurodesk.org  needs API key: current key rejected" in output
    assert (
        "Please generate a new API key at https://llm.neurodesk.org and paste it below."
        in output
    )
    assert "Click your user avatar -> Settings -> Account." in output
    assert "Paste Neurodesk API key (input hidden, press Enter when done):" in output
    assert "API key verified with llm.neurodesk.org." in output
    assert "Rechecking llm.neurodesk.org with the new API key..." in output
    assert "llm.neurodesk.org  available: 2 models" in output
    assert "Choose a default OpenCode model." in output
    assert "Working models detected:" not in output
    assert "llm.neurodesk.org" in output
    assert "1) model-alpha" in output
    assert "2) openai/gpt-4.1-mini" in output
    assert "Enter model number [1-2]:" in output
    assert "llm.neurodesk.org / gpt-oss (requires a valid API key)" not in output
    assert "OpenCode default model set to neurodesk/model-alpha." in output

    bashrc = (home_dir / ".bashrc").read_text(encoding="utf-8")
    assert "new-neurodesk-key" in bashrc
    assert "expired-neurodesk-key" not in bashrc

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert user_config["model"] == "neurodesk/model-alpha"
    assert (
        user_config["providers"]["neurodesk"]["settings"]["baseURL"]
        == "https://llm.neurodesk.org/openai"
    )

def test_opencode_rejected_neurodesk_key_refreshes_before_mixed_model_picker(tmp_path):
    """Verify a rejected Neurodesk key is refreshed before showing mixed providers."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["NEURODESK_API_KEY"] = "expired-neurodesk-key"
    env["FAKE_OLLAMA_MODELS"] = "1"
    env["OLLAMA_HOST"] = "http://127.0.0.1:9"

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "new-neurodesk-key\n3\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert (
        output.index(
            "Please generate a new API key at https://llm.neurodesk.org and paste it below."
        )
        < output.index("Choose a default OpenCode model.")
    )
    assert "API key verified with llm.neurodesk.org." in output
    assert "Local Ollama" in output
    assert "llm.neurodesk.org" in output
    assert "1) local-model:latest" in output
    assert "2) model-alpha" in output
    assert "3) openai/gpt-4.1-mini" in output
    assert "Local Ollama / local-model:latest" not in output
    assert (
        "Tip: set OPENCODE_MODEL_PROFILE=ollama, neurodesk, jetstream, or provider/model"
        in output
    )
    assert "Enter model number [1-3]:" in output
    assert "Choose the default model [" not in output
    assert "llm.neurodesk.org / gpt-oss (requires a valid API key)" not in output
    assert "OpenCode default model set to neurodesk/openai/gpt-4.1-mini." in output

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    neurodesk_provider = user_config["providers"]["neurodesk"]
    assert user_config["model"] == "neurodesk/openai/gpt-4.1-mini"
    assert (
        neurodesk_provider["settings"]["baseURL"]
        == "https://llm.neurodesk.org/openai"
    )
    assert list(neurodesk_provider["models"]) == ["model-alpha", "openai/gpt-4.1-mini"]

def test_opencode_reprompts_when_pasted_neurodesk_key_is_rejected(tmp_path):
    """Verify first-time Neurodesk setup retries until a pasted key is accepted."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "wrong-neurodesk-key\nneurodesk-test-key\n2\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert (
        "That API key was rejected by llm.neurodesk.org. Please paste a correct key."
        in output
    )
    assert output.count(
        "Paste Neurodesk API key (input hidden, press Enter when done):"
    ) == 2
    assert "API key verified with llm.neurodesk.org." in output
    assert "Available llm.neurodesk.org models:" in output
    assert "OpenCode default model set to neurodesk/openai/gpt-4.1-mini." in output

    bashrc = (home_dir / ".bashrc").read_text(encoding="utf-8")
    assert "neurodesk-test-key" in bashrc
    assert "wrong-neurodesk-key" not in bashrc

def test_opencode_wrapper_syncs_notebook_intelligence(tmp_path):
    """Verify the wrapper pushes the model/key selection to Notebook Intelligence."""
    test_wrapper, _home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    marker = tmp_path / "nbi-sync-marker"
    fake_nbi_setup = tmp_path / "fake-nbi-setup"
    fake_nbi_setup.write_text(
        "#!/bin/sh\n" f"printf '%s' \"${{NEURODESK_API_KEY:-}}\" > '{marker}'\n",
        encoding="utf-8",
    )
    fake_nbi_setup.chmod(0o755)
    env["NBI_SETUP_SCRIPT"] = str(fake_nbi_setup)

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n1\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "OpenCode default model set to neurodesk/model-alpha." in output
    assert "Notebook Intelligence follows the OpenCode model selection" in output
    # nbi_setup.sh ran after key entry and saw the freshly exported key.
    assert marker.read_text(encoding="utf-8") == "neurodesk-test-key"

def test_opencode_wrapper_hides_tui_sidebar_by_default(tmp_path):
    """Verify the wrapper seeds kv.json so the TUI sidebar starts hidden."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n1\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    kv_file = home_dir / ".local" / "state" / "opencode" / "kv.json"
    assert kv_file.exists(), "wrapper did not seed the OpenCode TUI kv store"
    kv = json.loads(kv_file.read_text(encoding="utf-8"))
    assert kv["sidebar"] == "hide"

def test_opencode_wrapper_keeps_user_sidebar_choice(tmp_path):
    """Verify an existing sidebar preference in kv.json is never overwritten."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    kv_file = home_dir / ".local" / "state" / "opencode" / "kv.json"
    kv_file.parent.mkdir(parents=True)
    kv_file.write_text(
        json.dumps({"sidebar": "auto", "theme": "tokyonight"}), encoding="utf-8"
    )

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n1\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    kv = json.loads(kv_file.read_text(encoding="utf-8"))
    assert kv["sidebar"] == "auto"
    assert kv["theme"] == "tokyonight"

def test_opencode_wrapper_seeds_the_sidebar_in_opencode_2_cli_config(tmp_path):
    """Once OpenCode 2 has migrated kv.json, cli.json holds the sidebar choice."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    cli_file = home_dir / ".config" / "opencode" / "cli.json"
    cli_file.parent.mkdir(parents=True)
    cli_file.write_text(
        json.dumps({"$schema": "https://opencode.ai/v2/cli.json", "session": {"tabs": 1}}),
        encoding="utf-8",
    )

    returncode, output = run_pty_command(
        [str(test_wrapper)], "neurodesk-test-key\n1\nn\n", cwd=tmp_path, env=env
    )

    assert returncode == 0, output
    assert json.loads(cli_file.read_text(encoding="utf-8")) == {
        "$schema": "https://opencode.ai/v2/cli.json",
        "session": {"tabs": 1, "sidebar": "hide"},
    }
    kv_file = home_dir / ".local" / "state" / "opencode" / "kv.json"
    assert not kv_file.exists(), "the migrated OpenCode 1 store is not recreated"

@pytest.mark.parametrize(
    "content",
    ['{"session": {"sidebar": "auto"}}', '{"session": {}, // JSONC\n}'],
    ids=["user-choice", "unparsed"],
)
def test_opencode_wrapper_keeps_opencode_2_cli_config(tmp_path, content):
    """A sidebar choice, or a file the wrapper cannot parse, stays as written."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    cli_file = home_dir / ".config" / "opencode" / "cli.json"
    cli_file.parent.mkdir(parents=True)
    cli_file.write_text(content, encoding="utf-8")

    returncode, output = run_pty_command(
        [str(test_wrapper)], "neurodesk-test-key\n1\nn\n", cwd=tmp_path, env=env
    )

    assert returncode == 0, output
    assert cli_file.read_text(encoding="utf-8") == content

@pytest.mark.parametrize(
    "args,expected",
    [
        ([], "FAKE_OPENCODE:--standalone"),
        (["/tmp/project"], "FAKE_OPENCODE:/tmp/project --standalone"),
        (["run", "hello"], "FAKE_OPENCODE:run hello --standalone"),
        (["session", "list"], "FAKE_OPENCODE:session list --standalone"),
        (["--server", "http://127.0.0.1:1"], "FAKE_OPENCODE:--server http://127.0.0.1:1"),
        (["--standalone"], "FAKE_OPENCODE:--standalone"),
        (["mcp", "list"], "FAKE_OPENCODE:mcp list"),
    ],
)
def test_opencode_wrapper_uses_a_private_server_for_each_command(tmp_path, args, expected):
    """OpenCode 2's shared background server would keep a stale key and token."""
    test_wrapper, _home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    returncode, output = run_pty_command(
        [str(test_wrapper), *args], "neurodesk-test-key\n1\nn\n", cwd=tmp_path, env=env
    )

    assert returncode == 0, output
    assert output.splitlines()[-1].strip() == expected

def test_opencode_wrapper_skips_nbi_sync_when_script_missing(tmp_path):
    """Verify a missing nbi_setup.sh is not an error (non-container installs)."""
    test_wrapper, _home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["NBI_SETUP_SCRIPT"] = str(tmp_path / "does-not-exist")

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n1\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "Notebook Intelligence" not in output


def _codex_wrapper_env(home):
    env = {**os.environ, "HOME": str(home)}
    env.pop("CODEX_HOME", None)
    env.pop("BR_MCP_TOKEN", None)
    return env


def test_codex_yolo_no_full_auto(tmp_path):
    """Verify Codex wrapper does not combine --yolo with --full-auto."""
    wrapper_path = codex_wrapper_path()

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        "for arg in \"$@\"; do\n"
        "  echo \"ARG:${arg}\"\n"
        "done\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    test_wrapper = tmp_path / "codex-wrapper-test"
    wrapper_contents = wrapper_path.read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        "/opt/neurodesktop/codex-exec", str(fake_codex)
    )
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    (tmp_path / "AGENTS.md").write_text("test", encoding="utf-8")
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    env = _codex_wrapper_env(home_dir)

    result = subprocess.run(
        [str(test_wrapper), "--yolo"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert "ARG:--yolo" in result.stdout
    assert "ARG:--full-auto" not in result.stdout


def test_codex_default_no_approval_prompts_without_managed_sandbox(tmp_path):
    """Verify Codex wrapper defaults to no approval prompts and no managed sandbox."""
    wrapper_path = codex_wrapper_path()

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        "for arg in \"$@\"; do\n"
        "  echo \"ARG:${arg}\"\n"
        "done\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    test_wrapper = tmp_path / "codex-wrapper-test"
    wrapper_contents = wrapper_path.read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        "/opt/neurodesktop/codex-exec", str(fake_codex)
    )
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    (tmp_path / "AGENTS.md").write_text("test", encoding="utf-8")
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    env = _codex_wrapper_env(home_dir)

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert "ARG:--ask-for-approval" in result.stdout
    assert "ARG:never" in result.stdout
    assert "ARG:--sandbox" in result.stdout
    assert "ARG:danger-full-access" in result.stdout
    assert "ARG:--full-auto" not in result.stdout
    assert "ARG:--version" in result.stdout


def test_codex_respects_explicit_approval_and_sandbox_flags(tmp_path):
    """Verify Codex wrapper does not override explicit approval/sandbox flags."""
    wrapper_path = codex_wrapper_path()

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        "for arg in \"$@\"; do\n"
        "  echo \"ARG:${arg}\"\n"
        "done\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    test_wrapper = tmp_path / "codex-wrapper-test"
    wrapper_contents = wrapper_path.read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        "/opt/neurodesktop/codex-exec", str(fake_codex)
    )
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    (tmp_path / "AGENTS.md").write_text("test", encoding="utf-8")
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    env = _codex_wrapper_env(home_dir)

    result = subprocess.run(
        [str(test_wrapper), "--ask-for-approval", "on-request", "--sandbox=read-only"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert result.stdout.count("ARG:--ask-for-approval") == 1
    assert "ARG:on-request" in result.stdout
    assert "ARG:--sandbox=read-only" in result.stdout
    assert "ARG:never" not in result.stdout
    assert "ARG:danger-full-access" not in result.stdout


def test_claude_wrapper_preserves_home_managed_binary(tmp_path):
    """The wrapper leaves the native installer's launcher under user control."""
    wrapper_path = claude_wrapper_path()

    home_dir = tmp_path / "home"
    bin_dir = home_dir / ".local" / "bin"
    bin_dir.mkdir(parents=True)

    home_claude = bin_dir / "claude"
    home_claude.write_text("home-managed\n", encoding="utf-8")

    fake_selector = tmp_path / "claude-exec"
    fake_selector.write_text(
        "#!/bin/sh\nfor arg in \"$@\"; do echo \"ARG:$arg\"; done\n",
        encoding="utf-8",
    )
    fake_selector.chmod(0o755)

    test_wrapper = tmp_path / "claude-wrapper-test"
    wrapper_contents = wrapper_path.read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        "/opt/neurodesktop/claude-exec", str(fake_selector)
    )
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    env = {**os.environ, "HOME": str(home_dir)}
    env.pop("BR_MCP_TOKEN", None)

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert home_claude.read_text(encoding="utf-8") == "home-managed\n"
    assert "ARG:--allow-dangerously-skip-permissions" in result.stdout
    assert "ARG:--version" in result.stdout


def _test_agent_exec(selector_path, tmp_path, image_binary_path, image_binary):
    test_selector = tmp_path / selector_path.name
    selector_contents = selector_path.read_text(encoding="utf-8").replace(
        image_binary_path, str(image_binary)
    )
    test_selector.write_text(selector_contents, encoding="utf-8")
    test_selector.chmod(0o755)
    return test_selector


def _fake_agent(path, message):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "{message}:$*"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def test_claude_exec_prefers_home_managed_install(tmp_path):
    home = tmp_path / "home"
    home_claude = _fake_agent(home / ".local/bin/claude", "HOME_CLAUDE")
    image_claude = _fake_agent(tmp_path / "image-claude", "IMAGE_CLAUDE")
    selector = _test_agent_exec(
        claude_exec_path(),
        tmp_path,
        "/opt/jovyan_defaults/.local/bin/claude",
        image_claude,
    )

    result = subprocess.run(
        [str(selector), "--version"],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "HOME_CLAUDE:--version"
    assert home_claude.exists()


def test_claude_exec_removes_legacy_image_link_and_falls_back(tmp_path):
    home = tmp_path / "home"
    image_claude = _fake_agent(tmp_path / "image-claude", "IMAGE_CLAUDE")
    home_link = home / ".local/bin/claude"
    home_link.parent.mkdir(parents=True)
    home_link.symlink_to(image_claude)
    selector = _test_agent_exec(
        claude_exec_path(),
        tmp_path,
        "/opt/jovyan_defaults/.local/bin/claude",
        image_claude,
    )

    result = subprocess.run(
        [str(selector), "update"],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "IMAGE_CLAUDE:update"
    assert not home_link.exists() and not home_link.is_symlink()


def test_codex_exec_prefers_home_install_with_image_fallback(tmp_path):
    image_codex = _fake_agent(tmp_path / "image-codex", "IMAGE_CODEX")
    selector = _test_agent_exec(
        codex_exec_path(), tmp_path, "/usr/bin/codex", image_codex
    )
    home = tmp_path / "home"
    home.mkdir()

    fallback = subprocess.run(
        [str(selector), "--version"],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert fallback.returncode == 0, fallback.stderr
    assert fallback.stdout.strip() == "IMAGE_CODEX:--version"

    _fake_agent(home / ".local/bin/codex", "HOME_CODEX")
    preferred = subprocess.run(
        [str(selector), "--version"],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert preferred.returncode == 0, preferred.stderr
    assert preferred.stdout.strip() == "HOME_CODEX:--version"


def test_codex_update_installs_into_home_prefix(tmp_path):
    fake_codex = _fake_agent(
        tmp_path / "codex-exec",
        "PREFIX:${NPM_CONFIG_PREFIX:-unset}:CACHE:${npm_config_cache:-unset}",
    )
    test_wrapper = tmp_path / "codex-wrapper-test"
    wrapper_contents = codex_wrapper_path().read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        "/opt/neurodesktop/codex-exec", str(fake_codex)
    ).replace(
        'CODEX_DEFAULT_CONFIG_TOML="/opt/jovyan_defaults/.codex/config.toml"',
        f'CODEX_DEFAULT_CONFIG_TOML="{tmp_path / "missing-default.toml"}"',
    )
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)
    (tmp_path / "AGENTS.md").write_text("test", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()

    env = _codex_wrapper_env(home)
    for key in ("NPM_CONFIG_PREFIX", "npm_config_cache", "NPM_CONFIG_CACHE"):
        env.pop(key, None)

    result = subprocess.run(
        [str(test_wrapper), "update"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert f"PREFIX:{home / '.local'}" in result.stdout
    assert f"CACHE:{home / '.cache/npm'}" in result.stdout
    assert result.stdout.rstrip().endswith(":update")


def test_opencode_brain_researcher_mcp_setup_accept(tmp_path):
    """Verify the OpenCode wrapper prompts for and persists a Brain Researcher MCP token."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n2\ny\nbr-mcp-test-token\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "Brain Researcher MCP server setup" in output
    assert (
        "Enable the Brain Researcher MCP server for Claude Code, Codex, and OpenCode?"
        in output
    )
    assert "https://brain-researcher.com/settings" in output
    assert (
        "Paste Brain Researcher MCP token (input hidden, press Enter when done):"
        in output
    )
    assert "Brain Researcher MCP token received (input hidden)." in output
    assert "Saved BR_MCP_TOKEN" in output

    bashrc = (home_dir / ".bashrc").read_text(encoding="utf-8")
    assert "BR_MCP_TOKEN='br-mcp-test-token'" in bashrc
    assert "BR_MCP_DECLINED" not in bashrc

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert user_config["mcp"] == {
        "servers": {
            "brain-researcher": {
                "type": "remote",
                "url": "https://brain-researcher.com/mcp",
                "oauth": False,
                "headers": {"Authorization": "Bearer {env:BR_MCP_TOKEN}"},
            }
        }
    }


def test_opencode_brain_researcher_mcp_setup_decline(tmp_path):
    """Verify declining the Brain Researcher prompt records a decline marker."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n2\nn\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "Brain Researcher MCP server setup" in output
    assert "Skipping Brain Researcher MCP setup" in output

    bashrc = (home_dir / ".bashrc").read_text(encoding="utf-8")
    assert "BR_MCP_DECLINED" in bashrc
    assert "BR_MCP_TOKEN" not in bashrc

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    assert "brain-researcher" not in user_config.get("mcp", {}).get("servers", {})


def test_opencode_brain_researcher_prompt_skipped_when_token_exists(tmp_path):
    """Verify the prompt is skipped when BR_MCP_TOKEN is already exported."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    env["BR_MCP_TOKEN"] = "preexisting-token"

    returncode, output = run_pty_command(
        [str(test_wrapper)],
        "neurodesk-test-key\n2\n",
        cwd=tmp_path,
        env=env,
    )

    assert returncode == 0, output
    assert "Brain Researcher MCP server setup" not in output

    user_config = json.loads(
        (home_dir / ".config" / "opencode" / "opencode.json").read_text(
            encoding="utf-8"
        )
    )
    brain_cfg = user_config["mcp"]["servers"]["brain-researcher"]
    assert "disabled" not in brain_cfg


@dataclass(frozen=True)
class _IsolatedCredentialFlow:
    wrapper: Path
    home_dir: Path
    env: dict[str, str]
    pty_input: str
    env_var: str
    expected_value: str
    saved_marker: str
    warning_marker: str
    other_var: str


def _seed_permissive_bashrc(home_dir, extra_lines=""):
    """Create a permissive ~/.bashrc containing unrelated user settings."""
    bashrc_path = home_dir / ".bashrc"
    bashrc_path.write_text(
        f"export USER_SETTING=keep-me\n{extra_lines}",
        encoding="utf-8",
    )
    bashrc_path.chmod(0o644)
    return bashrc_path


def _write_credential_check_fake_opencode(tmp_path, env_var, expected_value):
    """Replace fake-opencode with a script that checks one env var without printing it."""
    fake_opencode = tmp_path / "fake-opencode"
    fake_opencode.write_text(
        "#!/bin/sh\n"
        f'if [ "${{{env_var}:-}}" = "{expected_value}" ]; then\n'
        '    echo "CREDENTIAL_EXPORTED=1"\n'
        "else\n"
        '    echo "CREDENTIAL_EXPORTED=0"\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_opencode.chmod(0o755)


def _prepare_isolated_opencode_credential_flow(tmp_path, credential):
    """Prepare an OpenCode wrapper run that persists exactly one managed credential."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    if credential == "neurodesk_api_key":
        env["BR_MCP_TOKEN"] = "preexisting-token"
        return _IsolatedCredentialFlow(
            wrapper=test_wrapper,
            home_dir=home_dir,
            env=env,
            pty_input="neurodesk-test-key\n2\n",
            env_var="NEURODESK_API_KEY",
            expected_value="neurodesk-test-key",
            saved_marker="Saved NEURODESK_API_KEY",
            warning_marker="Warning: failed to save key to",
            other_var="BR_MCP_TOKEN",
        )
    if credential == "br_mcp_token":
        env["NEURODESK_API_KEY"] = "neurodesk-test-key"
        env["OPENCODE_MODEL_PROFILE"] = "neurodesk"
        return _IsolatedCredentialFlow(
            wrapper=test_wrapper,
            home_dir=home_dir,
            env=env,
            pty_input="y\nbr-mcp-test-token\n",
            env_var="BR_MCP_TOKEN",
            expected_value="br-mcp-test-token",
            saved_marker="Saved BR_MCP_TOKEN",
            warning_marker="Warning: failed to save token to",
            other_var="NEURODESK_API_KEY",
        )
    raise ValueError(f"Unknown credential flow: {credential}")


@pytest.mark.parametrize("credential", ["neurodesk_api_key", "br_mcp_token"])
@pytest.mark.parametrize(
    "existing_bashrc",
    [False, True],
    ids=["new-file", "permissive-existing-file"],
)
def test_opencode_credential_bashrc_permissions(tmp_path, credential, existing_bashrc):
    """Verify saving either managed credential independently restricts ~/.bashrc to 0600."""
    flow = _prepare_isolated_opencode_credential_flow(tmp_path, credential)
    bashrc_path = flow.home_dir / ".bashrc"
    if existing_bashrc:
        _seed_permissive_bashrc(flow.home_dir)

    returncode, output = run_pty_command(
        [str(flow.wrapper)],
        flow.pty_input,
        cwd=tmp_path,
        env=flow.env,
        umask=0o022,
    )

    assert returncode == 0, output
    assert flow.saved_marker in output
    assert stat.S_IMODE(bashrc_path.stat().st_mode) == 0o600

    bashrc = bashrc_path.read_text(encoding="utf-8")
    assert f"export {flow.env_var}='{flow.expected_value}'" in bashrc
    assert flow.other_var not in bashrc
    if existing_bashrc:
        assert "export USER_SETTING=keep-me" in bashrc


@pytest.mark.parametrize(
    ("extra_lines", "expected_mode"),
    [
        ("", 0o644),
        ("export NEURODESK_API_KEY='existing-key'\n", 0o600),
        ("NEURODESK_API_KEY='existing-key'\n", 0o600),
    ],
    ids=["without-credentials", "with-exported-api-key", "with-bare-api-key"],
)
def test_opencode_decline_bashrc_permissions(tmp_path, extra_lines, expected_mode):
    """Verify declining Brain Researcher MCP preserves mode unless a credential is present."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    bashrc_path = _seed_permissive_bashrc(home_dir, extra_lines=extra_lines)

    returncode, output = _run_opencode_with_model_profile(
        test_wrapper, env, tmp_path
    )

    assert returncode == 0, output
    assert "Skipping Brain Researcher MCP setup" in output
    assert stat.S_IMODE(bashrc_path.stat().st_mode) == expected_mode

    bashrc = bashrc_path.read_text(encoding="utf-8")
    assert "# BR_MCP_DECLINED" in bashrc
    assert "export USER_SETTING=keep-me" in bashrc


@pytest.mark.parametrize("credential", ["neurodesk_api_key", "br_mcp_token"])
def test_opencode_credential_chmod_failure(tmp_path, credential):
    """Verify chmod failure aborts credential persistence without leaking temp files."""
    flow = _prepare_isolated_opencode_credential_flow(tmp_path, credential)
    bashrc_path = _seed_permissive_bashrc(flow.home_dir)
    original_contents = bashrc_path.read_text(encoding="utf-8")

    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    flow.env["TMPDIR"] = str(tmpdir)
    _write_credential_check_fake_opencode(tmp_path, flow.env_var, flow.expected_value)

    real_chmod = shutil.which("chmod")
    assert real_chmod is not None
    fake_chmod = tmp_path / "bin" / "chmod"
    fake_chmod.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        f'    if [ "$arg" = "{bashrc_path}" ]; then\n'
        '        echo "chmod: simulated failure" >&2\n'
        "        exit 1\n"
        "    fi\n"
        "done\n"
        f'exec "{real_chmod}" "$@"\n',
        encoding="utf-8",
    )
    fake_chmod.chmod(0o755)

    returncode, output = run_pty_command(
        [str(flow.wrapper)],
        flow.pty_input,
        cwd=tmp_path,
        env=flow.env,
        umask=0o022,
    )

    assert returncode == 0, output
    assert flow.warning_marker in output
    assert flow.saved_marker not in output
    assert "CREDENTIAL_EXPORTED=1" in output
    assert bashrc_path.read_text(encoding="utf-8") == original_contents
    assert stat.S_IMODE(bashrc_path.stat().st_mode) == 0o644
    assert list(tmpdir.iterdir()) == []


def test_opencode_bashrc_preserves_non_utf8_bytes_and_hardens_symlink_target(tmp_path):
    """Verify non-UTF-8 bytes survive filtering and symlinked ~/.bashrc targets are tightened."""
    flow = _prepare_isolated_opencode_credential_flow(tmp_path, "neurodesk_api_key")
    target_path = tmp_path / "real-bashrc"
    target_path.write_bytes(b"# latin1 \xe9 comment\nexport USER_SETTING=keep-me\n")
    target_path.chmod(0o644)
    bashrc_path = flow.home_dir / ".bashrc"
    bashrc_path.symlink_to(target_path)

    returncode, output = run_pty_command(
        [str(flow.wrapper)],
        flow.pty_input,
        cwd=tmp_path,
        env=flow.env,
        umask=0o022,
    )

    assert returncode == 0, output
    assert flow.saved_marker in output
    assert bashrc_path.is_symlink()
    assert stat.S_IMODE(target_path.stat().st_mode) == 0o600
    raw_bytes = target_path.read_bytes()
    assert b"# latin1 \xe9 comment\n" in raw_bytes
    assert b"export USER_SETTING=keep-me\n" in raw_bytes
    assert b"export NEURODESK_API_KEY='neurodesk-test-key'\n" in raw_bytes


def test_opencode_bashrc_rejects_non_regular_destination(tmp_path):
    """Verify credential persistence refuses non-regular ~/.bashrc targets safely."""
    flow = _prepare_isolated_opencode_credential_flow(tmp_path, "neurodesk_api_key")
    bashrc_dir = flow.home_dir / ".bashrc"
    bashrc_dir.mkdir()

    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    flow.env["TMPDIR"] = str(tmpdir)
    _write_credential_check_fake_opencode(tmp_path, flow.env_var, flow.expected_value)

    returncode, output = run_pty_command(
        [str(flow.wrapper)],
        flow.pty_input,
        cwd=tmp_path,
        env=flow.env,
        umask=0o022,
    )

    assert returncode == 0, output
    assert flow.warning_marker in output
    assert flow.saved_marker not in output
    assert "CREDENTIAL_EXPORTED=1" in output
    assert bashrc_dir.is_dir()
    assert list(tmpdir.iterdir()) == []


@pytest.mark.skipif(
    os.geteuid() == 0,
    reason="root can read mode 0000 files",
)
def test_opencode_bashrc_preserves_unreadable_file_on_grep_error(tmp_path):
    """Verify read errors during filtering abort instead of wiping ~/.bashrc."""
    flow = _prepare_isolated_opencode_credential_flow(tmp_path, "neurodesk_api_key")
    bashrc_path = _seed_permissive_bashrc(flow.home_dir)
    bashrc_path.chmod(0o000)

    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    flow.env["TMPDIR"] = str(tmpdir)
    _write_credential_check_fake_opencode(tmp_path, flow.env_var, flow.expected_value)

    try:
        returncode, output = run_pty_command(
            [str(flow.wrapper)],
            flow.pty_input,
            cwd=tmp_path,
            env=flow.env,
            umask=0o022,
        )

        assert returncode == 0, output
        assert flow.warning_marker in output
        assert flow.saved_marker not in output
        assert "CREDENTIAL_EXPORTED=1" in output
        assert stat.S_IMODE(bashrc_path.stat().st_mode) == 0o000
        assert list(tmpdir.iterdir()) == []
        bashrc_path.chmod(0o600)
        assert bashrc_path.read_text(encoding="utf-8") == "export USER_SETTING=keep-me\n"
    finally:
        bashrc_path.chmod(0o600)


@pytest.mark.parametrize(
    ("token", "answers"),
    [("preexisting-token", "neurodesk-test-key\n2\n"), (None, "neurodesk-test-key\n2\nn\n")],
)
def test_opencode_moves_the_legacy_brain_researcher_entry(tmp_path, token, answers):
    """An OpenCode 1.x MCP entry moves into OpenCode 2's servers block."""
    test_wrapper, home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    if token:
        env["BR_MCP_TOKEN"] = token
    config_path = home_dir / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    legacy = {
        "type": "remote",
        "url": "https://brain-researcher.com/mcp",
        "enabled": True,
        "oauth": False,
        "headers": {"Authorization": "Bearer {env:BR_MCP_TOKEN}"},
    }
    config_path.write_text(
        json.dumps({"mcp": {"brain-researcher": legacy, "custom": {"enabled": False}}}),
        encoding="utf-8",
    )

    returncode, output = run_pty_command(
        [str(test_wrapper)], answers, cwd=tmp_path, env=env
    )

    assert returncode == 0, output
    mcp_cfg = json.loads(config_path.read_text(encoding="utf-8"))["mcp"]
    assert set(mcp_cfg) == {"custom", "servers"}
    expected = {key: value for key, value in legacy.items() if key != "enabled"}
    if not token:
        expected["disabled"] = True
    assert mcp_cfg["servers"] == {"brain-researcher": expected}


def _make_claude_wrapper_with_token(tmp_path, bashrc_contents, env_token=None):
    wrapper_path = claude_wrapper_path()

    home_dir = tmp_path / "home"
    bin_dir = home_dir / ".local" / "bin"
    bin_dir.mkdir(parents=True)

    fake_default_claude = tmp_path / "default-claude"
    fake_default_claude.write_text(
        "#!/bin/sh\n"
        "for arg in \"$@\"; do echo \"ARG:${arg}\"; done\n",
        encoding="utf-8",
    )
    fake_default_claude.chmod(0o755)

    mcp_config_file = tmp_path / "claude-mcp-config.json"
    mcp_config_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "brain-researcher": {
                        "type": "http",
                        "url": "https://brain-researcher.com/mcp",
                        "headers": {
                            "Authorization": "Bearer ${BR_MCP_TOKEN}"
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    test_wrapper = tmp_path / "claude-wrapper-test"
    wrapper_contents = wrapper_path.read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        "/opt/neurodesktop/claude-exec", str(fake_default_claude)
    )
    wrapper_contents = wrapper_contents.replace(
        'CLAUDE_DEFAULT_MCP_CONFIG="/opt/jovyan_defaults/.claude/mcp_config.json"',
        f'CLAUDE_DEFAULT_MCP_CONFIG="{mcp_config_file}"',
    )
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    if bashrc_contents is not None:
        (home_dir / ".bashrc").write_text(bashrc_contents, encoding="utf-8")

    env = {**os.environ, "HOME": str(home_dir)}
    env.pop("BR_MCP_TOKEN", None)
    if env_token is not None:
        env["BR_MCP_TOKEN"] = env_token

    return test_wrapper, env, mcp_config_file


def test_claude_adds_mcp_config_when_br_token_in_bashrc(tmp_path):
    """Verify Claude wrapper passes --mcp-config when BR_MCP_TOKEN is set in .bashrc."""
    test_wrapper, env, mcp_config_file = _make_claude_wrapper_with_token(
        tmp_path,
        bashrc_contents="export BR_MCP_TOKEN='from-bashrc-token'\n",
    )

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert "ARG:--mcp-config" in result.stdout
    assert f"ARG:{mcp_config_file}" in result.stdout


def test_claude_omits_mcp_config_when_no_br_token(tmp_path):
    """Verify Claude wrapper does not pass --mcp-config without a BR_MCP_TOKEN."""
    test_wrapper, env, mcp_config_file = _make_claude_wrapper_with_token(
        tmp_path,
        bashrc_contents="",
    )

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert f"ARG:{mcp_config_file}" not in result.stdout


def _make_codex_wrapper(tmp_path, bashrc_contents="", preexisting_toml=None):
    wrapper_path = codex_wrapper_path()

    fake_codex = tmp_path / "fake-codex"
    fake_codex.write_text(
        "#!/bin/sh\necho \"FAKE_CODEX:$*\"\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    test_wrapper = tmp_path / "codex-wrapper-test"
    wrapper_contents = wrapper_path.read_text(encoding="utf-8")
    wrapper_contents = wrapper_contents.replace(
        "/opt/neurodesktop/codex-exec", str(fake_codex)
    )
    # Neutralize the default-config copy since /opt/jovyan_defaults may or may
    # not exist in the test environment.
    wrapper_contents = wrapper_contents.replace(
        'CODEX_DEFAULT_CONFIG_TOML="/opt/jovyan_defaults/.codex/config.toml"',
        f'CODEX_DEFAULT_CONFIG_TOML="{tmp_path / "missing-default.toml"}"',
    )
    test_wrapper.write_text(wrapper_contents, encoding="utf-8")
    test_wrapper.chmod(0o755)

    (tmp_path / "AGENTS.md").write_text("test", encoding="utf-8")

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    if bashrc_contents:
        (home_dir / ".bashrc").write_text(bashrc_contents, encoding="utf-8")

    if preexisting_toml is not None:
        (home_dir / ".codex").mkdir(parents=True, exist_ok=True)
        (home_dir / ".codex" / "config.toml").write_text(
            preexisting_toml, encoding="utf-8"
        )

    env = _codex_wrapper_env(home_dir)

    return test_wrapper, home_dir, env


def test_codex_adds_brain_researcher_mcp_with_token(tmp_path):
    """Verify Codex wrapper writes a [mcp_servers.brain-researcher] block into ~/.codex/config.toml when BR_MCP_TOKEN is set."""
    test_wrapper, home_dir, env = _make_codex_wrapper(
        tmp_path,
        bashrc_contents="export BR_MCP_TOKEN='codex-token-from-bashrc'\n",
        preexisting_toml='model = "preexisting"\n',
    )

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert "Brain Researcher MCP server: ACTIVE" in result.stdout

    toml_text = (home_dir / ".codex" / "config.toml").read_text(encoding="utf-8")
    # Existing config is preserved.
    assert 'model = "preexisting"' in toml_text
    # Brain researcher block present with the correct Codex schema.
    assert "[mcp_servers.brain-researcher]" in toml_text
    assert 'url = "https://brain-researcher.com/mcp"' in toml_text
    assert 'bearer_token_env_var = "BR_MCP_TOKEN"' in toml_text
    assert "enabled = true" in toml_text
    # Block is enclosed in BEGIN/END markers so it can be safely removed later.
    assert "# BEGIN brain-researcher MCP" in toml_text
    assert "# END brain-researcher MCP" in toml_text


def test_codex_removes_brain_researcher_mcp_without_token(tmp_path):
    """Verify Codex wrapper strips a stale [mcp_servers.brain-researcher] block when BR_MCP_TOKEN is unset."""
    preexisting_toml = (
        'model = "preexisting"\n'
        "\n"
        "# BEGIN brain-researcher MCP\n"
        "[mcp_servers.brain-researcher]\n"
        'url = "https://brain-researcher.com/mcp"\n'
        'bearer_token_env_var = "BR_MCP_TOKEN"\n'
        "enabled = true\n"
        "# END brain-researcher MCP\n"
    )
    test_wrapper, home_dir, env = _make_codex_wrapper(
        tmp_path, preexisting_toml=preexisting_toml
    )

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert "Brain Researcher MCP server: inactive" in result.stdout

    toml_text = (home_dir / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert 'model = "preexisting"' in toml_text
    assert "[mcp_servers.brain-researcher]" not in toml_text
    assert "brain-researcher" not in toml_text


@pytest.mark.parametrize(
    ("bashrc_contents", "expected_brain_tables"),
    [
        ("", 0),
        ("export BR_MCP_TOKEN='codex-token-from-bashrc'\n", 1),
    ],
)
def test_codex_preserves_plugin_sections_inserted_inside_managed_mcp_markers(
    tmp_path, bashrc_contents, expected_brain_tables
):
    """Codex-managed plugin tables must survive the wrapper's MCP refresh."""
    preexisting_toml = (
        'model = "preexisting"\n'
        "\n"
        "# BEGIN brain-researcher MCP\n"
        "[mcp_servers.brain-researcher]\n"
        'url = "https://brain-researcher.com/mcp"\n'
        'bearer_token_env_var = "BR_MCP_TOKEN"\n'
        "enabled = true\n"
        "\n"
        "[marketplaces.lightcone-research]\n"
        'source_type = "git"\n'
        'source = "https://github.com/LightconeResearch/agent-skills.git"\n'
        "\n"
        '[plugins."astra@lightcone-research"]\n'
        "enabled = true\n"
        "# END brain-researcher MCP\n"
    )
    test_wrapper, home_dir, env = _make_codex_wrapper(
        tmp_path,
        bashrc_contents=bashrc_contents,
        preexisting_toml=preexisting_toml,
    )

    for _ in range(2):
        result = subprocess.run(
            [str(test_wrapper), "--version"],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"

    toml_text = (home_dir / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert toml_text.count("[marketplaces.lightcone-research]") == 1
    assert (
        'source = "https://github.com/LightconeResearch/agent-skills.git"'
        in toml_text
    )
    assert toml_text.count('[plugins."astra@lightcone-research"]') == 1
    assert (
        toml_text.count("[mcp_servers.brain-researcher]")
        == expected_brain_tables
    )


def test_claude_prints_brain_researcher_banner(tmp_path):
    """Verify the claude wrapper prints a banner when BR_MCP_TOKEN is active."""
    test_wrapper, env, mcp_config_file = _make_claude_wrapper_with_token(
        tmp_path,
        bashrc_contents="export BR_MCP_TOKEN='claude-banner-token'\n",
    )

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert "Brain Researcher MCP server: ACTIVE" in result.stdout


def test_claude_prints_brain_researcher_inactive_banner(tmp_path):
    """Verify the claude wrapper prints an inactive banner when no token is set."""
    test_wrapper, env, mcp_config_file = _make_claude_wrapper_with_token(
        tmp_path,
        bashrc_contents="",
    )

    result = subprocess.run(
        [str(test_wrapper), "--version"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, f"Wrapper execution failed: {result.stdout}"
    assert "Brain Researcher MCP server: inactive" in result.stdout


def test_opencode_wrapper_refreshes_an_outdated_guidance_seed(tmp_path, monkeypatch):
    """An unedited earlier AGENTS.md seed picks up the image's current guidance."""
    import hashlib

    monkeypatch.setenv(
        "NEURODESKTOP_TEST_OPENCODE_WRAPPER", str(repo_path("config/agents/opencode"))
    )
    test_wrapper, _home_dir, env = make_opencode_litellm_wrapper(tmp_path)
    old, current = "guidance revision: old\n", "guidance revision: current\n"
    image = tmp_path / "image"
    image.mkdir()
    (image / "AGENTS.md").write_text(current, encoding="utf-8")
    previous = image / "previous.sha256"
    previous.write_text(hashlib.sha256(old.encode()).hexdigest() + "\n", encoding="utf-8")
    helper = image / "seed_agents_guidance.sh"
    helper.write_text(
        repo_path("config/agents/seed_agents_guidance.sh").read_text(encoding="utf-8")
        .replace("/opt/neurodesktop/agents_previous_seeds.sha256", str(previous))
        .replace("/opt/AGENTS.md", str(image / "AGENTS.md")),
        encoding="utf-8",
    )
    helper.chmod(0o755)
    contents = test_wrapper.read_text(encoding="utf-8")
    assert "/opt/neurodesktop/seed_agents_guidance.sh ./AGENTS.md" in contents
    test_wrapper.write_text(
        contents.replace("/opt/neurodesktop/seed_agents_guidance.sh", str(helper)),
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text(old, encoding="utf-8")

    returncode, output = run_pty_command(
        [str(test_wrapper)], "neurodesk-test-key\n1\nn\n", cwd=tmp_path, env=env
    )

    assert returncode == 0, output
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == current
