"""Local Slurm setup against what an unclean container stop leaves behind.

A stopped container keeps its files but none of its processes. These tests run
the real functions from ``setup_and_start_slurm.sh`` on a temporary tree, with
stand-ins for the daemons that keep the behavior the script depends on.
``scripts/verify_slurm_image.sh`` repeats the restart with the real daemons.
"""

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

# Slurm 25.11 gets its cluster ID from slurmdbd, which rejects any other, or invents
# one without it. It calls fatal() for a missing state file only if slurmdbd confirmed
# the registration. Otherwise it starts without that state, and saves it as empty.
SLURMCTLD = f'''
import os, sys
if os.environ.get("CONTROLLER") == "stopped":
    sys.exit("stopped before it registered")
state = "var/spool/slurmctld"
accounting = os.environ["USE_SLURMDBD"] == "1"
try:
    registration = open(state + "/clustername").read()
except FileNotFoundError:
    registration = None
if accounting and registration not in (None, "{REGISTRATION}"):
    sys.exit("fatal: CLUSTER ID MISMATCH")
missing = [name for name in {STATE_FILES!r} if not os.path.exists(state + "/" + name)]
if accounting and registration and missing:
    sys.exit("fatal: No " + missing[0] + " file to recover")
for name in missing:
    open(state + "/" + name, "w").close()
if not registration:
    with open(state + "/clustername", "w") as stream:
        stream.write("{REGISTRATION}" if accounting else "neurodesktop|1370")
'''


class Container:
    """The files and commands of a stopped container that setup starts again."""

    def __init__(self, root):
        self.root = root
        self.data = root / "var/lib/mysql"
        self.state = root / "var/spool/slurmctld"
        for directory in ("bin", "run/mysqld", "var/lib", "var/log/slurm", "var/spool/slurmctld"):
            (root / directory).mkdir(parents=True)
        for name, body in {"mariadbd": MARIADBD, "mariadb-admin": MARIADB_ADMIN,
                           "mariadb-install-db": INSTALL_DB, "slurmctld": SLURMCTLD}.items():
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
    for name in names:
        (container.state / name).write_text(f"saved {name}")
    (container.state / "clustername").write_text(REGISTRATION)


@pytest.mark.parametrize("saved", [
    pytest.param(("node_state",), id="stopped-before-the-first-checkpoint"),
    pytest.param(tuple(name for name in STATE_FILES if name != "fed_mgr_state"),
                 id="stopped-during-the-first-checkpoint"),
])
def test_controller_starts_after_a_stop_before_its_first_checkpoint(container, saved):
    write_state(container, *saved)
    status, output = container.start_slurmctld()
    assert status == 0, output
    for name in saved:
        assert (container.state / name).read_text() == f"saved {name}"


def test_controller_keeps_a_complete_state_directory(container):
    write_state(container, *STATE_FILES)
    status, output = container.start_slurmctld()
    assert status == 0, output
    for name in STATE_FILES:
        assert (container.state / name).read_text() == f"saved {name}"
    assert (container.state / "clustername").read_text() == REGISTRATION


@pytest.mark.parametrize("use_slurmdbd", [1, 0])
@pytest.mark.parametrize("saved", [
    pytest.param(tuple(name for name in STATE_FILES if name != "job_state"),
                 id="after-the-first-checkpoint"),
    pytest.param(("node_state",), id="before-the-first-checkpoint"),
])
def test_controller_gets_back_state_whose_replacement_was_interrupted(
        container, saved, use_slurmdbd):
    # Slurm replaces a file in two steps. A stop between them leaves only ".old",
    # which it does not read, with or without accounting.
    write_state(container, *saved)
    (container.state / "job_state.old").write_text("queued jobs")
    status, output = container.start_slurmctld(use_slurmdbd)
    assert status == 0, output
    assert (container.state / "job_state").read_text() == "queued jobs"
    for name in saved:
        assert (container.state / name).read_text() == f"saved {name}"


@pytest.mark.parametrize("use_slurmdbd", [1, 0])
def test_controller_does_not_start_without_a_queue_it_could_not_restore(container, use_slurmdbd):
    write_state(container, "node_state")
    (container.state / "job_state.old").write_text("queued jobs")
    container.command("ln", "#!/bin/sh\necho 'Read-only file system' >&2\nexit 1\n")
    status, output = container.start_slurmctld(use_slurmdbd)
    assert status != 0, output
    assert not (container.state / "job_state").exists()
    assert (container.state / "job_state.old").read_text() == "queued jobs"
    assert (container.state / "clustername").read_text() == REGISTRATION


def test_controller_keeps_the_newer_of_two_saves(container):
    write_state(container, *STATE_FILES)
    (container.state / "job_state.old").write_text("earlier queue")
    status, output = container.start_slurmctld()
    assert status == 0, output
    assert (container.state / "job_state").read_text() == "saved job_state"


def test_controller_keeps_its_cluster_id_when_its_recovery_is_interrupted(container):
    # Stopped again before it registered, then up without accounting for long
    # enough to save its complete state, then with accounting again.
    write_state(container, "node_state")
    status, output = container.start_slurmctld(CONTROLLER="stopped")
    assert status != 0, output
    for use_slurmdbd in (0, 1):
        status, output = container.start_slurmctld(use_slurmdbd)
        assert status == 0, output
        assert (container.state / "clustername").read_text() == REGISTRATION


def test_controller_recovery_can_be_interrupted_repeatedly(container):
    write_state(container, "node_state")
    for use_slurmdbd in (1, 0, 1, 1, 0):
        status, output = container.start_slurmctld(use_slurmdbd, CONTROLLER="stopped")
        assert status != 0, output
    status, output = container.start_slurmctld()
    assert status == 0, output
    assert (container.state / "clustername").read_text() == REGISTRATION
    assert (container.state / "node_state").read_text() == "saved node_state"


def test_controller_keeps_its_cluster_id_without_accounting(container):
    # Without slurmdbd to supply it, Slurm would invent an ID that the database
    # rejects once accounting is back.
    write_state(container, "node_state")
    container.start_slurmctld(use_slurmdbd=0)
    assert (container.state / "clustername").read_text() == REGISTRATION
