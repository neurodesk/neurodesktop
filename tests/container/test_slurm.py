import subprocess
import os
import pytest
import shlex
import json
import logging
import pwd
import time
import uuid
from pathlib import Path
from types import SimpleNamespace


def test_dashboard_user_matches_slurm_process_identity(monkeypatch):
    """The installed endpoint must not filter by a JupyterHub login name."""
    from jupyterlab_slurm.handlers import UserFetchHandler

    monkeypatch.setenv("USER", "unrelated-hub-login")
    responses = []
    handler = SimpleNamespace(
        current_user=SimpleNamespace(username="unrelated-hub-login"),
        _serverlog=logging.getLogger(__name__),
        finish=lambda value: responses.append(json.loads(value)),
        set_status=lambda status: pytest.fail(f"User endpoint returned {status}"),
    )
    UserFetchHandler.get(handler)
    assert responses[0]["success"] is True
    assert responses[0]["data"]["user"] == pwd.getpwuid(os.geteuid()).pw_name

def run_cmd(cmd):
    """Utility to run a shell command and return its exit code and output."""
    process = subprocess.run(
        cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    return process.returncode, process.stdout.strip()

def test_slurm_commands_available():
    """Verify essential SLURM commands are in the PATH."""
    expected_cmds = [
        "munge",
        "sbatch",
        "scancel",
        "scontrol",
        "sinfo",
        "squeue",
        "srun"
    ]
    for cmd in expected_cmds:
        code, _ = run_cmd(f"command -v {cmd}")
        assert code == 0, f"Command missing: {cmd}"

def _slurm_should_be_running():
    """Return True if Slurm is expected to be running in this environment."""
    enable = os.environ.get("NEURODESKTOP_SLURM_ENABLE", "1")
    mode = os.environ.get("NEURODESKTOP_SLURM_MODE", "local")
    return enable not in ("0", "false", "no") and mode == "local"


def _skip_if_slurm_not_expected():
    """Skip the test if Slurm is intentionally disabled."""
    if not _slurm_should_be_running():
        pytest.skip("Slurm is disabled via NEURODESKTOP_SLURM_ENABLE=0 or non-local mode")


def test_slurm_setup_when_enabled():
    """When Slurm is expected, verify config and services were set up."""
    if not _slurm_should_be_running():
        pytest.skip("Slurm is disabled — nothing to assert")

    assert os.path.exists("/etc/slurm/slurm.conf"), (
        "Slurm is enabled but /etc/slurm/slurm.conf is missing — "
        "startup scripts failed to configure Slurm"
    )
    assert os.path.exists("/run/munge/munge.socket.2"), (
        "Slurm is enabled but MUNGE socket missing at /run/munge/munge.socket.2 — "
        "munged failed to start"
    )
    code, output = run_cmd("scontrol ping")
    assert code == 0, (
        f"Slurm is enabled but slurmctld is not responding: {output}"
    )


def test_munge_round_trip():
    """A credential issued to the notebook user must decode to its original payload."""
    _skip_if_slurm_not_expected()
    payload = b"neurodesktop job submission\n"
    credential = subprocess.run(
        ["munge"], input=payload, capture_output=True, timeout=10, check=True,
    ).stdout
    decoded = subprocess.run(
        ["unmunge", "--metadata=/dev/null"], input=credential,
        capture_output=True, timeout=10, check=True,
    )
    assert decoded.stdout == payload


def test_node_state():
    """Verify the compute node is healthy."""
    _skip_if_slurm_not_expected()
    code, hostname = run_cmd("hostname -s")
    if code != 0:
        _, hostname = run_cmd("hostname")
    
    code, out = run_cmd(f"scontrol show node {hostname}")
    assert code == 0, f"Could not read node state for {hostname}"
    
    state = ""
    for line in out.splitlines():
        if "State=" in line:
            parts = line.split()
            for p in parts:
                if p.startswith("State="):
                    state = p.split("=")[1]
                    break
    
    assert state != "", f"Could not parse state for {hostname}"
    # Valid states are typically IDLE, ALLOCATED, MIXED, etc. 
    # Invalid states include UNKNOWN, DOWN, DRAIN, FAIL, NOT_RESPONDING
    invalid_states = ["UNKNOWN", "DOWN", "DRAIN", "FAIL", "NOT_RESPONDING"]
    assert not any(iv in state for iv in invalid_states), f"Node state is unhealthy: {state}"

def test_srun_launches_one_task_as_notebook_user():
    _skip_if_slurm_not_expected()
    partition = os.environ.get("NEURODESKTOP_SLURM_PARTITION", "neurodesktop")
    result = subprocess.run(
        ["srun", "-I20", "-N1", "-n1", "-p", partition, "/bin/bash", "-ec",
         'echo "$SLURM_JOB_ID"; echo "$SLURM_PROCID"; id -u; hostname -s'],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    job_id, rank, uid, node = result.stdout.splitlines()
    assert job_id.isdigit() and int(job_id) > 0
    assert (rank, uid, node) == ("0", str(os.geteuid()), os.uname().nodename.split(".")[0])


def test_sbatch_completes_and_writes_output(tmp_path):
    """Submission alone cannot detect a broken batch execution environment."""
    _skip_if_slurm_not_expected()
    partition = os.environ.get("NEURODESKTOP_SLURM_PARTITION", "neurodesktop")
    output_file = tmp_path / "batch-result.txt"
    script = tmp_path / "job.sh"
    script.write_text("#!/bin/bash\nset -euo pipefail\n"
                      "source /opt/neurodesktop/agent_bash_env.sh\n"
                      "module --version\n"
                      "printf 'neurodesktop-batch-ok\\n' > "
                      + shlex.quote(str(output_file)) + "\n")
    process = subprocess.Popen(
        ["sbatch", "--parsable", "--wait", "--job-name=neurodesktop-test",
         "--partition", partition, "--time=00:01:00", "--ntasks=1",
         "--cpus-per-task=1", "--mem=64M", "--output", str(tmp_path / "slurm-%j.out"),
         str(script)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    output = ""
    try:
        output, _ = process.communicate(timeout=180)
        assert process.returncode == 0, f"Batch job did not complete successfully: {output}"
        job_id = output.splitlines()[0].split(";")[0].strip()
        assert job_id.isdigit(), output
        assert output_file.read_text() == "neurodesktop-batch-ok\n"
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate(timeout=10)
        pytest.fail(f"Batch job did not complete within 180s: {output}")
    finally:
        # sbatch emits its job ID before waiting. Cancel that specific job even
        # if the wait timed out; never cancel another user's jobs by name.
        for line in output.splitlines():
            job_id = line.split(";")[0].strip()
            if job_id.isdigit():
                subprocess.run(["scancel", job_id], capture_output=True, timeout=10)
                break


@pytest.mark.parametrize("environment_options", [
    ["--export=ALL"],
    ["--export=NIL"],
    ["--export=NONE"],
    ["--export=ND_SLURM_TEST_VALUE=selected"],
    ["--export=ALL", "--get-user-env"],
], ids=["all", "nil", "none", "selected", "get-user-env"])
def test_sbatch_environment_retrieval_keeps_worker_alive(tmp_path, environment_options):
    """Login-environment requests must not kill a namespace-restricted worker."""
    _skip_if_slurm_not_expected()
    partition = os.environ.get("NEURODESKTOP_SLURM_PARTITION", "neurodesktop")
    node = subprocess.run(
        ["scontrol", "show", "node", "--oneliner"],
        capture_output=True, text=True, check=True, timeout=10,
    ).stdout.splitlines()[0]
    fields = dict(item.split("=", 1) for item in node.split() if "=" in item)
    cpus = min(4, int(fields["CPUTot"]))
    memory = min(12288, int(fields["RealMemory"]))
    worker_pid = Path("/run/slurm/slurmd.pid").read_text().strip()
    script = tmp_path / "minimal.sh"
    script.write_text(
        "#!/bin/bash\nset -eu\n"
        "printf 'job=%s\\n' \"$SLURM_JOB_ID\"\n"
        "/bin/hostname\n/usr/bin/id -u\n"
        "printf 'value=%s\\n' \"${ND_SLURM_TEST_VALUE:-unset}\"\n"
    )
    job_ids = []
    submit_env = os.environ.copy()
    for name in ("SBATCH_EXPORT", "SBATCH_GET_USER_ENV", "SLURM_GET_USER_ENV",
                 "ND_SLURM_TEST_VALUE"):
        submit_env.pop(name, None)

    def submit_and_wait(options, requested_cpus, requested_memory, dependency=None):
        args = [
            "sbatch", "--parsable", "--wait", "--partition", partition,
            "--time=00:01:00", "--ntasks=1",
            f"--cpus-per-task={requested_cpus}", f"--mem={requested_memory}M",
            "--output", str(tmp_path / "slurm-%j.out"),
            *options,
        ]
        if dependency:
            args.append(f"--dependency=afterok:{dependency}")
        process = subprocess.Popen(
            [*args, str(script)], env=submit_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        output = ""
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                try:
                    output, _ = process.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    status = Path(f"/proc/{worker_pid}/status")
                    assert status.exists() and "\nState:\tZ" not in status.read_text(), (
                        f"slurmd exited while launching {options}; "
                        + Path("/var/log/slurm/slurmd.log").read_text()[-2000:]
                    )
            else:
                pytest.fail(f"Batch job with {options} did not complete within 90s")
            assert process.returncode == 0, output
            job_id = output.splitlines()[0].split(";")[0].strip()
            assert job_id.isdigit(), output
            lines = (tmp_path / f"slurm-{job_id}.out").read_text().splitlines()
            expected_value = (
                "selected" if options == ["--export=ND_SLURM_TEST_VALUE=selected"]
                else "unset"
            )
            assert lines == [f"job={job_id}", fields["NodeName"], str(os.geteuid()),
                             f"value={expected_value}"]
            return job_id
        finally:
            if process.poll() is None:
                process.kill()
                output, _ = process.communicate(timeout=10)
            for line in output.splitlines():
                job_id = line.split(";")[0].strip()
                if job_id.isdigit():
                    job_ids.append(job_id)
                    break

    try:
        first = submit_and_wait(["--export=ALL"], 1, min(1024, memory))
        submit_and_wait(environment_options, cpus, memory, dependency=first)
        submit_and_wait(["--export=ALL"], 1, min(1024, memory))
    finally:
        for job_id in job_ids:
            subprocess.run(["scancel", job_id], capture_output=True, timeout=10)


@pytest.mark.parametrize("cancel", [False, True], ids=["completed", "cancelled"])
def test_sbatch_accounting_retains_submission_comment(tmp_path, cancel):
    """Lightcone must be able to verify its token after an allocation ends."""
    _skip_if_slurm_not_expected()
    token = f"lightcone:{uuid.uuid4().hex}"
    job_id = subprocess.run(
        ["sbatch", "--parsable", "--comment", token, "--time=00:01:00",
         "--ntasks=1", "--mem=64M", "--export=ALL",
         "--partition", os.environ.get("NEURODESKTOP_SLURM_PARTITION", "neurodesktop"),
         "--output", str(tmp_path / "comment-%j.out"),
         "--wrap", "sleep 50" if cancel else "true"],
        capture_output=True, text=True, check=True, timeout=10,
    ).stdout.strip().split(";")[0]
    assert job_id.isdigit(), job_id
    try:
        if cancel:
            subprocess.run(["scancel", job_id], check=True, timeout=10)
        deadline = time.monotonic() + 60
        rows = []
        while time.monotonic() < deadline:
            accounting = subprocess.run(
                ["sacct", "--allocations", "--noheader", "--parsable2",
                 "--jobs", job_id, "--format=JobIDRaw,User,State,Comment"],
                capture_output=True, text=True, check=True, timeout=10,
            )
            rows = [line.split("|") for line in accounting.stdout.splitlines()]
            if rows and rows[0][2].startswith("CANCELLED" if cancel else "COMPLETED"):
                break
            time.sleep(0.5)
        assert len(rows) == 1, rows
        assert rows[0][:2] == [job_id, pwd.getpwuid(os.geteuid()).pw_name], rows
        assert rows[0][2].startswith("CANCELLED" if cancel else "COMPLETED"), rows
        assert rows[0][3] == token, rows
    finally:
        subprocess.run(["scancel", job_id], capture_output=True, timeout=10)


def test_installed_shell_environment_configures_host_slurm(tmp_path):
    """Host mode loads the installed helper into every shell's environment."""
    helper = Path("/opt/neurodesktop/host_slurm_environment.sh")
    status = helper.stat()
    assert (status.st_uid, status.st_mode & 0o7777) == (0, 0o644)

    conf = tmp_path / "slurm.conf"
    conf.write_text("ClusterName=ndtesthost\nAuthType=auth/slurm\n")
    stale = tmp_path / "stale-sack.socket"
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"NEURODESKTOP_SLURM_MODE", "SLURM_CONF", "SLURM_SACK_SOCKET"}
    }
    env.update(
        NEURODESKTOP_SLURM_MODE="host",
        SLURM_CONF=str(conf),
        SLURM_SACK_SOCKET=str(stale),
    )
    report = 'printf "%s\\n%s\\n" "$SLURM_CONF" "${SLURM_SACK_SOCKET-unset}"'
    result = subprocess.run(
        [
            "bash",
            "-c",
            "source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1; "
            f"bash -c {shlex.quote(report)}",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    slurm_conf, sack_socket = result.stdout.splitlines()
    assert slurm_conf == str(conf)
    # auth/slurm without a reachable sack.socket must not keep the stale path.
    assert sack_socket != str(stale)
