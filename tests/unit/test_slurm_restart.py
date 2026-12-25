"""Local Slurm setup against what an unclean container stop leaves behind.

A stopped container keeps its files but none of its processes. These tests run
the real functions from ``setup_and_start_slurm.sh`` on a temporary tree, with
stand-ins for the daemons that keep the behavior the script depends on.
``scripts/verify_slurm_image.sh`` repeats the restart with the real daemons.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

from testlib import repo_path

STATE_FILES = (
    "assoc_usage", "fed_mgr_state", "job_state", "node_state", "resv_state", "trigger_state",
)

REGISTRATION = "neurodesktop|42"

# Like MariaDB, replaces a leftover socket file only once it is ready to listen.
MARIADBD = '''
import os, socket, sys, time
option = {key: value for key, _, value in (arg.partition("=") for arg in sys.argv[1:])}
with open("server-starts", "a") as stream:
    stream.write("start\\n")
if os.path.exists(option["--datadir"] + "/.neurodesktop-initializing"):
    sys.exit("started on an unfinished data directory")
if not os.path.exists(option["--datadir"] + "/mysql/complete"):
    sys.exit("Fatal error: Can't open and lock privilege tables")
if os.environ.get("SERVER") == "broken":
    sys.exit("InnoDB: Cannot allocate memory for the buffer pool")
if os.environ.get("SERVER") == "hangs":
    time.sleep(60)
time.sleep(1)
path = option["--socket"]
if os.path.exists(path):
    os.unlink(path)
server = socket.socket(socket.AF_UNIX)
server.bind(path)
server.listen()
if os.environ.get("SERVER") == "silent":
    open("silent", "w").close()
    time.sleep(60)
while True:
    server.accept()[0].sendall(b"greeting")
'''

# Like the real client, catches SIGTERM and keeps waiting for the greeting.
MARIADB_ADMIN = '''
import signal, socket, sys
signal.signal(signal.SIGTERM, lambda *_: None)
path = next(arg.partition("=")[2] for arg in sys.argv if arg.startswith("--socket="))
connection = socket.socket(socket.AF_UNIX)
try:
    connection.connect(path)
except OSError as error:
    sys.exit(f"Can't connect to local server through socket ({error.errno})")
connection.recv(1)
'''

INSTALL_DB = '''
import os, sys, time
data = next(arg.partition("=")[2] for arg in sys.argv if arg.startswith("--datadir="))
with open("initializations", "a") as stream:
    stream.write("init\\n")
if os.path.exists(data + "/mysql"):
    sys.exit("data directory is not empty")
os.makedirs(data + "/mysql")
if os.environ.get("INSTALL") == "interrupted":
    open("interrupt-now", "w").close()
    time.sleep(60)
if os.environ.get("INSTALL") == "fails":
    sys.exit("disk full")
open(data + "/mysql/complete", "w").close()
'''

# Follows Slurm 25.11 through its start and first checkpoint. STOP_AFTER ends it
# after that many changes to its files, as a stop of the container would.
SLURMCTLD = f'''
import os, sys
os.chdir("var/spool/slurmctld")
database = "../slurm_acct_db.cluster"
steps = int(os.environ.get("STOP_AFTER", "1000"))
accounting = os.environ["USE_SLURMDBD"] == "1"

def change(action, *args):
    global steps
    if not steps:
        sys.exit("stopped")
    steps -= 1
    try:
        action(*args)
    except FileNotFoundError:
        pass

def write(path, text):
    change(lambda: open(path, "w").close())
    change(lambda: open(path, "w").write(text))

def read(path):
    return open(path).read() if os.path.exists(path) else None

registration = read("clustername")
if registration == "":
    sys.exit("fatal: CLUSTER NAME MISMATCH")
confirmed = False
if accounting:
    if not read(database):
        # slurmdbd accepts the ID of a cluster that it does not know yet.
        change(lambda: open(database, "w").write(registration or "{REGISTRATION}"))
    if registration and registration != read(database):
        sys.exit("fatal: CLUSTER ID MISMATCH")
    confirmed = bool(registration)
if not registration:
    write("clustername", read(database) if accounting else "neurodesktop|1370")
missing = [name for name in {STATE_FILES!r} if not read(name)]
if missing and confirmed and "-i" not in sys.argv:
    sys.exit("fatal: No " + missing[0] + " file to recover")
if "-i" in sys.argv and not (missing and confirmed):
    # Slurm itself would start, and also accept a damaged file.
    sys.exit("-i was given although no required file is missing")
for name in {STATE_FILES!r}:
    text = read(name) or "nothing"
    write(name + ".new", text)
    change(os.unlink, name + ".old")
    change(os.link, name, name + ".old")
    change(os.unlink, name)
    change(os.link, name + ".new", name)
    change(os.unlink, name + ".new")
'''

# Appends each attempt's scripted output to -L just like real slurmd does.
SLURMD = '''
import json, os, pathlib, sys
args = sys.argv[1:]
conf_path = args[args.index("-f") + 1]
log_path = args[args.index("-L") + 1]
conf_dir = pathlib.Path(conf_path).parent
slurm_conf = pathlib.Path(conf_path).read_text() if os.path.exists(conf_path) else ""
cgroup_conf = (conf_dir / "cgroup.conf").read_text() if (conf_dir / "cgroup.conf").exists() else ""
proctrack = next(
    (line.split("=", 1)[1] for line in slurm_conf.splitlines() if line.startswith("ProctrackType=")),
    "",
)
plugin = next(
    (line.split("=", 1)[1] for line in cgroup_conf.splitlines() if line.startswith("CgroupPlugin=")),
    "",
)
counter = pathlib.Path("slurmd-count")
index = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(index + 1))
with open("slurmd-attempts", "a") as stream:
    stream.write(json.dumps({"attempt": index + 1, "proctrack": proctrack, "plugin": plugin}) + "\\n")
outcomes = json.loads(os.environ["SLURMD_OUTCOMES"])
outcome = outcomes[index] if index < len(outcomes) else {"exit": 0, "log": ""}
if outcome.get("log"):
    with open(log_path, "a") as stream:
        stream.write(outcome["log"])
sys.exit(outcome.get("exit", 0))
'''


class Container:
    """The files and commands of a stopped container that setup starts again."""

    def __init__(self, root):
        self.root = root
        self.data = root / "var/lib/mysql"
        self.state = root / "var/spool/slurmctld"
        for directory in ("bin", "etc/slurm", "run/mysqld", "var/lib", "var/log/slurm", "var/spool/slurmctld"):
            (root / directory).mkdir(parents=True)
        for name, body in {"mariadbd": MARIADBD, "mariadb-admin": MARIADB_ADMIN,
                           "mariadb-install-db": INSTALL_DB, "slurmctld": SLURMCTLD,
                           "slurmd": SLURMD}.items():
            self.command(name, f"#!{sys.executable}\n{body}")
        self.command("chown", "#!/bin/sh\nexit 0\n")
        self.command("pgrep", "#!/bin/sh\nexit 1\n")

    def command(self, name, text):
        path = self.root / "bin" / name
        path.write_text(text)
        path.chmod(0o755)

    def section(self, start, end):
        """Return part of the script with its system paths inside the tree.

        The paths are relative so that the socket fits the AF_UNIX length limit.
        """
        script = repo_path("config/slurm/setup_and_start_slurm.sh").read_text()
        first = script.index(start)
        text = script[first:script.index(end, first)].replace("/usr/sbin/", "bin/")
        for path in ("/var/lib/mysql", "/var/log/slurm", "/var/spool/slurmctld", "/run/mysqld"):
            text = text.replace(path, path[1:])
        return text

    @contextmanager
    def process(self, script, **env):
        """Run *script*, then kill all it started, as stopping a container does."""
        with open(self.root / "output", "w") as output:
            process = subprocess.Popen(
                ["bash", "-c", f"set -euo pipefail\n{script}"], cwd=self.root,
                env={**os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}", **env},
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )
            try:
                yield process
            finally:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()

    def mariadb_script(self, before=""):
        functions = self.section("initialize_mysql_data_dir() {", "setup_slurm_database() {")
        return (f"ensure_mysql_user() {{ :; }}\n{functions}\n{before}\n"
                "if start_mariadb; then\n"
                "    mariadb-admin --socket=run/mysqld/mysqld.sock ping\n"
                "else\n    exit 3\nfi\n")

    def start_mariadb(self, before="", **env):
        """Return 0 when the server answers, 3 when setup gave up on it."""
        return self.finish(self.mariadb_script(before), **env)

    def start_slurmctld(self, use_slurmdbd=1, **env):
        functions = self.section("node_has_bad_state() {", "start_slurmd() {")
        launch = self.section("if pgrep -x slurmctld >/dev/null 2>&1; then\n    scontrol",
                              "if pgrep -x slurmd ")
        return self.finish(f"SLURM_CONF_PATH=slurm.conf\n{functions}\n{launch}",
                           USE_SLURMDBD=str(use_slurmdbd), **env)

    def start_slurmd(
        self,
        outcomes,
        *,
        use_cgroup=1,
        cgroup_plugin="autodetect",
        legacy_plugin="cgroup/v1",
        before="",
    ):
        for name in ("slurmd-count", "slurmd-attempts"):
            (self.root / name).unlink(missing_ok=True)
        etc = self.root / "etc/slurm"
        proctrack = "proctrack/cgroup" if use_cgroup else "proctrack/linuxproc"
        task_plugin = "task/cgroup" if use_cgroup else "task/none"
        jobacct = "jobacct_gather/cgroup" if use_cgroup else "jobacct_gather/none"
        (etc / "slurm.conf").write_text(
            f"ProctrackType={proctrack}\n"
            f"TaskPlugin={task_plugin}\n"
            f"JobAcctGatherType={jobacct}\n"
        )
        (etc / "cgroup.conf").write_text(
            f"CgroupPlugin={cgroup_plugin}\n"
            "CgroupMountpoint=cgroup\n"
        )
        helpers = self.section(
            'export SLURM_CONF="${SLURM_CONF_PATH}"',
            "node_has_bad_state() {",
        )
        launch = self.section(
            "start_slurmd() {",
            "wait_for_healthy_node() {",
        ).replace("/opt/neurodesktop/slurm-env/slurmd", "bin/slurmd")
        setup = (
            "NODE_HOSTNAME=testnode\n"
            "NODE_HOSTNAME_FULL=testnode\n"
            "SLURM_CONF_PATH=etc/slurm/slurm.conf\n"
            "SLURM_CGROUP_CONF_PATH=etc/slurm/cgroup.conf\n"
            f"USE_CGROUP_MODE={use_cgroup}\n"
            "CGROUP_DISABLE_REASON=''\n"
            "AFFINITY_TASK_PLUGIN=task/none\n"
            "CGROUP_MOUNTPOINT=cgroup\n"
            "SLURMD_FALLBACK_ATTEMPTED=0\n"
            "SLURMD_FALLBACK_REASON=''\n"
            "SLURMD_LEGACY_CGROUP_COMPAT_ATTEMPTED=0\n"
            "SLURMD_LEGACY_CGROUP_COMPAT_REASON=''\n"
            f"LEGACY_CGROUP_COMPAT_PLUGIN={legacy_plugin}\n"
            "LEGACY_CGROUP_COMPAT_MOUNTPOINT=tmp-cgroup\n"
        )
        return self.finish(
            f"{setup}{helpers}\n{launch}\n{before}\nstart_slurmd\n",
            SLURMD_OUTCOMES=json.dumps(outcomes),
        )

    def slurmd_attempts(self):
        return [json.loads(line) for line in self.lines("slurmd-attempts")]

    def finish(self, script, **env):
        # The status file outlives the shell, which keeps running so that its
        # process group still exists when the daemons are killed.
        status = self.root / "status"
        status.unlink(missing_ok=True)
        with self.process(f"trap 'echo $? > status.new; mv status.new status; sleep 60' EXIT\n{script}",
                          **env):
            wait_for(status)
        return int(status.read_text()), (self.root / "output").read_text()

    def lines(self, name):
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []


def wait_for(path, seconds=30):
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} did not appear"
        time.sleep(0.05)


@pytest.fixture
def container(tmp_path):
    return Container(tmp_path)


@pytest.fixture
def recorded_jobs(container):
    """A database that finished its initialization and has job records."""
    (container.data / "mysql").mkdir(parents=True)
    (container.data / "mysql/complete").touch()
    jobs = container.data / "slurm_acct_db/job_table.ibd"
    jobs.parent.mkdir()
    jobs.write_text("recorded jobs")
    return jobs


@pytest.fixture
def stale_socket(container, monkeypatch):
    monkeypatch.chdir(container.root)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind("run/mysqld/mysqld.sock")
    assert (container.root / "run/mysqld/mysqld.sock").is_socket()


def test_leftover_socket_is_not_taken_for_a_running_database(container, recorded_jobs, stale_socket):
    status, output = container.start_mariadb()
    assert status == 0, output
    assert recorded_jobs.read_text() == "recorded jobs"


def test_running_database_that_is_still_starting_is_waited_for(container, recorded_jobs, stale_socket):
    status, output = container.start_mariadb(before=(
        "bin/mariadbd --datadir=var/lib/mysql --socket=run/mysqld/mysqld.sock &\n"
        "printf '#!/bin/sh\\necho %s\\n' $! > bin/pgrep\n"
    ))
    assert status == 0, output
    assert container.lines("server-starts") == ["start"], "setup must not start a second server"


def test_database_that_cannot_start_reports_its_log_and_keeps_its_data(
        container, recorded_jobs, stale_socket):
    status, output = container.start_mariadb(SERVER="broken")
    assert status == 3, output
    assert "MariaDB exited before accepting connections" in output
    assert "InnoDB: Cannot allocate memory for the buffer pool" in output
    # A failed start is no evidence that the data is bad.
    assert recorded_jobs.read_text() == "recorded jobs"
    status, output = container.start_mariadb()
    assert status == 0, output
    assert recorded_jobs.read_text() == "recorded jobs"
    assert container.lines("initializations") == []


def test_database_that_never_answers_ends_the_wait(container, recorded_jobs, stale_socket):
    # Each pause advances Bash's own clock, so the bound is reached at once.
    status, output = container.start_mariadb(
        before="sleep() { command sleep 0.05; SECONDS=$((SECONDS + 3)); }", SERVER="hangs")
    assert status == 3, output
    assert "MariaDB did not accept connections within 15 seconds" in output
    assert recorded_jobs.read_text() == "recorded jobs"


def test_database_that_accepts_connections_but_never_answers_ends_the_wait(
        container, recorded_jobs, stale_socket):
    # The first probe meets the leftover socket, the next one the silent server.
    status, output = container.start_mariadb(SERVER="silent", before=(
        "sleep() { until [ -e silent ]; do command sleep 0.05; done; SECONDS=$((SECONDS + 5)); }"))
    assert status == 3, output
    assert "MariaDB did not accept connections within 15 seconds" in output
    assert recorded_jobs.read_text() == "recorded jobs"


def test_interrupted_database_initialization_is_repeated(container):
    with container.process(container.mariadb_script(), INSTALL="interrupted"):
        wait_for(container.root / "interrupt-now")
    assert (container.data / "mysql").is_dir(), "the unfinished directory looks initialized"
    status, output = container.start_mariadb()
    assert status == 0, output
    assert container.lines("initializations") == ["init", "init"]
    # The finished directory is now kept, whatever the next stop leaves behind.
    status, output = container.start_mariadb()
    assert status == 0, output
    assert container.lines("initializations") == ["init", "init"]


def test_failed_database_initialization_is_not_started_and_is_retried(container):
    status, output = container.start_mariadb(INSTALL="fails")
    assert status == 3, output
    assert "MariaDB data directory initialization failed" in output
    assert container.lines("server-starts") == []
    status, output = container.start_mariadb()
    assert status == 0, output


def test_files_from_before_the_initialization_are_never_cleared(container):
    # Without system tables this is no finished database, but it is not ours.
    container.data.mkdir()
    (container.data / "backup.sql").write_text("not ours")
    with container.process(container.mariadb_script(), INSTALL="interrupted"):
        wait_for(container.root / "interrupt-now")
    container.start_mariadb()
    assert (container.data / "backup.sql").read_text() == "not ours"


def test_unreadable_directory_is_not_taken_for_an_empty_one(container, recorded_jobs):
    container.command("ls", "#!/bin/sh\necho 'Input/output error' >&2\nexit 2\n")
    for _ in range(2):
        container.start_mariadb()
        assert recorded_jobs.read_text() == "recorded jobs"
        assert not (container.data / ".neurodesktop-initializing").exists()
    # Without system tables the listing decides, and it must not claim the directory.
    (container.data / "mysql/complete").unlink()
    (container.data / "mysql").rmdir()
    status, output = container.start_mariadb()
    assert status == 3, output
    assert "Could not read the MariaDB data directory" in output
    assert not (container.data / ".neurodesktop-initializing").exists()
    assert recorded_jobs.read_text() == "recorded jobs"


def write_state(container, *names):
    """A controller that is registered with slurmdbd and has saved *names*."""
    for name in names:
        (container.state / name).write_text(f"saved {name}")
    (container.state / "clustername").write_text(REGISTRATION)
    (container.state.parent / "slurm_acct_db.cluster").write_text(REGISTRATION)


def saved_state(container, *names):
    return {name: (container.state / name).read_text() for name in names}


@pytest.mark.parametrize("saved, unfinished", [
    pytest.param((), (), id="first-start"),
    pytest.param(("job_state", "node_state"), (), id="before-the-first-checkpoint"),
    pytest.param(STATE_FILES, (), id="complete"),
    pytest.param(STATE_FILES, STATE_FILES, id="stopped-before-in-the-last-step-of-a-save"),
])
def test_controller_recovers_from_a_stop_after_any_step(tmp_path, saved, unfinished):
    for steps in range(100):
        container = Container(tmp_path / str(steps))
        if saved:
            write_state(container, *saved)
        for name in unfinished:
            os.link(container.state / name, container.state / f"{name}.new")
        stopped, output = container.start_slurmctld(STOP_AFTER=str(steps))
        assert not stopped or "stopped" in output, output
        status, output = container.start_slurmctld()
        assert status == 0, f"after {steps} steps: {output}"
        assert (container.state / "clustername").read_text() == REGISTRATION
        assert saved_state(container, *saved) == {name: f"saved {name}" for name in saved}
        if not stopped:
            break
    assert steps > len(STATE_FILES), "the controller was never stopped"


# Each start is given as accounting on or off, and the step at which it is stopped.
@pytest.mark.parametrize("registered, starts", [
    pytest.param(True, [(1, 0), (0, None)], id="then-no-accounting"),
    pytest.param(True, [(1, 0), (0, 0), (1, 0), (0, None)], id="stopped-repeatedly"),
    pytest.param(False, [(0, 2), (1, 1), (0, None)], id="first-started-without-accounting"),
])
def test_controller_keeps_the_cluster_id_that_the_database_knows(container, registered, starts):
    if registered:
        write_state(container, "job_state")
    for use_slurmdbd, step in [*starts, (1, None)]:
        env = {} if step is None else {"STOP_AFTER": str(step)}
        status, output = container.start_slurmctld(use_slurmdbd, **env)
        assert (status == 0) == (step is None), output


@pytest.mark.parametrize("use_slurmdbd", [1, 0])
@pytest.mark.parametrize("current", [
    pytest.param(None, id="missing"), pytest.param("", id="empty"),
])
def test_controller_gets_its_queue_back_from_the_previous_save(container, current, use_slurmdbd):
    write_state(container, "node_state")
    if current is not None:
        (container.state / "job_state").write_text(current)
    (container.state / "job_state.old").write_text("queued jobs")
    status, output = container.start_slurmctld(use_slurmdbd)
    assert status == 0, output
    assert saved_state(container, "job_state", "node_state") == {
        "job_state": "queued jobs", "node_state": "saved node_state"}


@pytest.mark.parametrize("use_slurmdbd", [1, 0])
@pytest.mark.parametrize("current, previous", [
    pytest.param("", None, id="empty"),
    pytest.param(None, "", id="missing-with-an-empty-previous-save"),
    pytest.param("", "queued jobs", id="failed-restore"),
])
def test_controller_does_not_start_without_a_queue_that_it_had(
        container, current, previous, use_slurmdbd):
    write_state(container, "node_state")
    for name, content in (("job_state", current), ("job_state.old", previous)):
        if content is not None:
            (container.state / name).write_text(content)
    container.command("ln", "#!/bin/sh\necho 'Read-only file system' >&2\nexit 1\n")
    status, output = container.start_slurmctld(use_slurmdbd)
    assert status != 0, output
    assert not (container.state / "assoc_usage").exists(), "slurmctld must not run"
    if previous:
        assert (container.state / "job_state.old").read_text() == previous


def test_controller_still_refuses_to_start_on_a_foreign_registration(container):
    write_state(container, "job_state")
    (container.state / "clustername").write_text("neurodesktop|7")
    status, output = container.start_slurmctld()
    assert status != 0
    assert "CLUSTER ID MISMATCH" in output
    assert saved_state(container, "job_state") == {"job_state": "saved job_state"}


def test_current_cgroup_failure_rewrites_slurm_conf_and_retries_slurmd(container):
    log_path = container.root / "var/log/slurm/slurmd.log"
    older_log = "[2026-01-01] slurmd version 25.11.2 started\n"
    log_path.write_text(older_log)
    status, output = container.start_slurmd(
        [
            {"exit": 1, "log": "[2026-01-02] error: failed to create cgroup\n"},
            {"exit": 0, "log": "[2026-01-02] slurmd started in non-cgroup mode\n"},
        ],
        use_cgroup=1,
    )
    assert status == 0, output
    assert "SLURM fallback activated" in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
        {"attempt": 2, "proctrack": "proctrack/linuxproc", "plugin": "cgroup/v1"},
    ]
    slurm_conf = (container.root / "etc/slurm/slurm.conf").read_text()
    assert "ProctrackType=proctrack/linuxproc\n" in slurm_conf
    assert "TaskPlugin=task/none\n" in slurm_conf
    assert "JobAcctGatherType=jobacct_gather/none\n" in slurm_conf
    log_text = log_path.read_text()
    assert log_text.startswith(older_log)
    assert "slurmd started in non-cgroup mode" in log_text


@pytest.mark.parametrize(
    "stale_log",
    [
        "[2026-01-01] error: Could not create scope directory /sys/fs/cgroup/system.slice/node_slurmstepd.scope\n",
        "[2026-01-01] error: failed to create cgroup",
    ],
    ids=["with-newline", "without-trailing-newline"],
)
def test_stale_cgroup_error_in_slurmd_log_does_not_disable_cgroup_mode(container, stale_log):
    log_path = container.root / "var/log/slurm/slurmd.log"
    log_path.write_text(stale_log)
    status, output = container.start_slurmd(
        [
            {"exit": 1, "log": "[2026-01-02] fatal: Unable to bind listen port (6818)\n"},
            {"exit": 0, "log": "[2026-01-02] slurmd started after wrong fallback\n"},
        ],
        use_cgroup=1,
    )
    assert status != 0, output
    assert "SLURM fallback activated" not in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/cgroup", "plugin": "autodetect"}
    ]
    assert "ProctrackType=proctrack/cgroup" in (container.root / "etc/slurm/slurm.conf").read_text()
    assert stale_log in log_path.read_text()


def test_stale_disabled_plugin_error_in_slurmd_log_does_not_trigger_legacy_compat(container):
    log_path = container.root / "var/log/slurm/slurmd.log"
    stale_log = "[2026-01-01] error: cannot find cgroup plugin for disabled\n"
    log_path.write_text(stale_log)
    status, output = container.start_slurmd(
        [
            {"exit": 1, "log": "[2026-01-02] fatal: munge credential decode failed\n"},
            {"exit": 0, "log": "[2026-01-02] slurmd started after wrong fallback\n"},
        ],
        use_cgroup=0,
        cgroup_plugin="disabled",
    )
    assert status != 0, output
    assert "Legacy cgroup compatibility fallback activated" not in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/linuxproc", "plugin": "disabled"}
    ]
    assert "CgroupPlugin=disabled" in (container.root / "etc/slurm/cgroup.conf").read_text()
    assert stale_log in log_path.read_text()


def test_current_disabled_plugin_error_triggers_legacy_compat_after_old_log(container):
    log_path = container.root / "var/log/slurm/slurmd.log"
    older_log = "[2026-01-01] slurmd version 25.11.2 started\n"
    log_path.write_text(older_log)
    status, output = container.start_slurmd(
        [
            {"exit": 1, "log": "[2026-01-02] error: cannot find cgroup plugin for disabled\n"},
            {"exit": 0, "log": "[2026-01-02] slurmd started in legacy compat mode\n"},
        ],
        use_cgroup=0,
        cgroup_plugin="disabled",
    )
    assert status == 0, output
    assert "Legacy cgroup compatibility fallback activated" in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/linuxproc", "plugin": "disabled"},
        {"attempt": 2, "proctrack": "proctrack/linuxproc", "plugin": "cgroup/v1"},
    ]
    assert "CgroupPlugin=cgroup/v1" in (container.root / "etc/slurm/cgroup.conf").read_text()
    assert log_path.read_text().startswith(older_log)


def test_second_slurmd_attempt_checks_only_its_own_log_output(container):
    log_path = container.root / "var/log/slurm/slurmd.log"
    stale_log = "[2026-01-01] error: cannot find cgroup plugin for disabled\n"
    log_path.write_text(stale_log)
    status, output = container.start_slurmd(
        [
            {"exit": 1, "log": "[2026-01-02] error: failed to create cgroup\n"},
            {"exit": 1, "log": "[2026-01-02] fatal: Address already in use\n"},
            {"exit": 0, "log": "[2026-01-02] wrong third attempt\n"},
        ],
        use_cgroup=1,
    )
    assert status != 0, output
    assert "Legacy cgroup compatibility fallback activated" not in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
        {"attempt": 2, "proctrack": "proctrack/linuxproc", "plugin": "cgroup/v1"},
    ]
    assert log_path.read_text().startswith(stale_log)

    status, output = container.start_slurmd(
        [
            {"exit": 1, "log": "[2026-01-03] error: failed to create cgroup\n"},
            {"exit": 1, "log": "[2026-01-03] error: cannot find cgroup plugin for disabled\n"},
            {"exit": 0, "log": "[2026-01-03] slurmd started on third attempt\n"},
        ],
        use_cgroup=1,
    )
    assert status == 0, output
    assert "Legacy cgroup compatibility fallback activated" in output
    assert len(container.slurmd_attempts()) == 3
    assert log_path.read_text().startswith(stale_log)
