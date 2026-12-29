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

from testlib import CGROUP_V2_CASES, GIB, repo_path, write_cgroup_v2_tree

STATE_FILES = (
    "assoc_usage", "fed_mgr_state", "job_state", "node_state", "resv_state", "trigger_state",
)

REGISTRATION = "neurodesktop|42"

# Models MariaDB's option-file rules: --no-defaults and --defaults-file=...
# apply only as the first argument; otherwise MariaDB reads /etc/mysql/my.cnf,
# $MARIADB_HOME/my.cnf (or $MYSQL_HOME/my.cnf), and $HOME/.my.cnf.
MARIADB_OPTIONS = '''
import configparser, os, sys

KNOWN_OPTIONS = {"expire_logs_days", "bind-address", "socket", "pid-file", "basedir"}

def load_options(program, groups):
    args = sys.argv[1:]
    read_files = []
    loaded = []
    if args and args[0] == "--no-defaults":
        files = []
    elif args and args[0].startswith("--defaults-file="):
        path = args[0].partition("=")[2]
        if not os.path.isfile(path):
            sys.exit(f"Could not open required defaults file: {path}")
        files = [path]
    else:
        files = ["etc/mysql/my.cnf"]
        env_home = os.environ.get("MARIADB_HOME") or os.environ.get("MYSQL_HOME")
        if env_home:
            files.append(os.path.join(env_home, "my.cnf"))
        if os.environ.get("HOME"):
            files.append(os.path.join(os.environ["HOME"], ".my.cnf"))

    for path in files:
        if not os.path.isfile(path):
            continue
        read_files.append(path)
        parser = configparser.ConfigParser(interpolation=None, allow_no_value=True)
        parser.read(path)
        for group in groups:
            if not parser.has_section(group):
                continue
            for key, value in parser.items(group):
                if key not in KNOWN_OPTIONS:
                    sys.exit(f"{program}: unknown variable '{key}={value}'")
                loaded.append(f"{key}={value}")

    with open("option-loads", "a") as stream:
        stream.write(
            f"{program}|first={args[0] if args else ''}|files={','.join(read_files)}|opts={','.join(loaded)}\\n"
        )
    return loaded
'''

# Like MariaDB, replaces a leftover socket file only once it is ready to listen.
MARIADBD = '''
import os, socket, sys, time
import mariadb_options
mariadb_options.load_options("mariadbd", ("mysqld", "mariadbd", "server", "client-server"))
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
import mariadb_options
mariadb_options.load_options("mariadb-admin", ("client", "mariadb-admin", "client-server"))
signal.signal(signal.SIGTERM, lambda *_: None)
path = next(arg.partition("=")[2] for arg in sys.argv if arg.startswith("--socket="))
connection = socket.socket(socket.AF_UNIX)
try:
    connection.connect(path)
except OSError as error:
    sys.exit(f"Can't connect to local server through socket ({error.errno})")
connection.recv(1)
'''

MYSQL = '''
import socket, sys
import mariadb_options
mariadb_options.load_options("mysql", ("client", "mysql", "mariadb", "client-server"))
path = next(arg.partition("=")[2] for arg in sys.argv if arg.startswith("--socket="))
connection = socket.socket(socket.AF_UNIX)
try:
    connection.connect(path)
except OSError as error:
    sys.exit(f"Can't connect to local server through socket ({error.errno})")
connection.recv(1)
sql = sys.stdin.read()
if "slurm_acct_db" not in sql:
    sys.exit("expected slurm_acct_db setup SQL")
with open("db-setups", "a") as stream:
    stream.write("setup\\n")
'''

INSTALL_DB = '''
import os, sys, time
import mariadb_options
mariadb_options.load_options(
    os.path.basename(sys.argv[0]),
    ("mysqld", "mariadbd", "server", "client-server", "mariadb-install-db", "mysql_install_db"),
)
if len(sys.argv) < 3 or sys.argv[2] != "--basedir=/usr":
    sys.exit(
        f"{os.path.basename(sys.argv[0])}: expected --basedir=/usr immediately after defaults option"
    )
with open("install-args", "a") as stream:
    stream.write(" ".join(sys.argv[1:]) + "\\n")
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
# When an outcome sets "daemon": true, mimics real slurmd returning 0 after
# forking while the child initializes, logs, writes SlurmdPidFile, or exits.
SLURMD = '''
import json, os, pathlib, signal, sys, time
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
pid_file = next(
    (line.split("=", 1)[1] for line in slurm_conf.splitlines() if line.startswith("SlurmdPidFile=")),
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

if outcome.get("daemon"):
    delay = outcome.get("delay", 0.05)
    listen = outcome.get("listen", False)
    write_pid = outcome.get("write_pid", listen)
    stay_alive = outcome.get("stay_alive", listen)
    zombie = outcome.get("zombie", False)
    wait_for_probe = outcome.get("wait_for_probe", False)
    term_mode = outcome.get("term_mode")

    class SlowTerm(BaseException):
        pass

    def detach_stdio():
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        if devnull > 2:
            os.close(devnull)

    def clear_listening():
        marker = pathlib.Path("slurmd-listening")
        try:
            if marker.read_text().strip() == str(os.getpid()):
                marker.unlink()
        except OSError:
            pass

    def run_daemon():
        detach_stdio()
        if delay:
            time.sleep(delay)
        if write_pid and pid_file:
            pathlib.Path(pid_file).write_text(f"{os.getpid()}\\n")
        if wait_for_probe:
            needed = int(wait_for_probe)
            deadline = time.monotonic() + 5
            calls = pathlib.Path("slurmd-show-calls")
            while time.monotonic() < deadline:
                if calls.exists() and len(calls.read_text().splitlines()) >= needed:
                    break
                time.sleep(0.01)
        if outcome.get("log"):
            with open(log_path, "a") as stream:
                stream.write(outcome["log"])
        if listen:
            pathlib.Path("slurmd-listening").write_text(f"{os.getpid()}\\n")
        if stay_alive:
            try:
                time.sleep(60)
            except SlowTerm:
                time.sleep(0.05)
        if listen:
            clear_listening()
        os._exit(outcome.get("exit", 0))

    if term_mode == "ignore":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    elif term_mode == "slow":
        def on_term(*_):
            raise SlowTerm()
        signal.signal(signal.SIGTERM, on_term)
    else:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    sys.stdout.flush()
    sys.stderr.flush()
    if zombie:
        read_fd, write_fd = os.pipe()
        holder = os.fork()
        if holder == 0:
            os.close(read_fd)
            detach_stdio()
            child = os.fork()
            if child == 0:
                os.close(write_fd)
                run_daemon()
            os.write(write_fd, f"{child}\\n".encode())
            os.close(write_fd)
            time.sleep(60)
            os._exit(0)
        os.close(write_fd)
        child_pid = os.read(read_fd, 64).decode().strip()
        os.close(read_fd)
        with open("slurmd-pids", "a") as stream:
            stream.write(f"{child_pid}\\n")
        os._exit(0)

    child = os.fork()
    if child == 0:
        run_daemon()
    with open("slurmd-pids", "a") as stream:
        stream.write(f"{child}\\n")
    os._exit(0)

if outcome.get("log"):
    with open(log_path, "a") as stream:
        stream.write(outcome["log"])
sys.exit(outcome.get("exit", 0))
'''

# Stand-in pgrep that matches recorded PIDs whose /proc/<pid> still exists,
# including unreaped zombies (matching real pgrep -x behavior).
PGREP_SLURM = '''
import os, pathlib, sys
name = sys.argv[-1]
pid_file = pathlib.Path(f"{name}-pids")
found = []
if pid_file.exists():
    for line in pid_file.read_text().splitlines():
        pid = line.strip()
        if pid.isdigit() and os.path.exists(f"/proc/{pid}"):
            found.append(pid)
if found:
    print("\\n".join(found))
    sys.exit(0)
sys.exit(1)
'''

PKILL_SLURM = '''
import os, pathlib, signal, sys
args = sys.argv[1:]
if "-HUP" in args:
    sig = signal.SIGHUP
elif "-KILL" in args:
    sig = signal.SIGKILL
else:
    sig = signal.SIGTERM
name = args[-1]
with open("pkill-calls", "a") as stream:
    stream.write(" ".join(args) + "\\n")
if os.environ.get("PKILL_DENIED") == "1":
    sys.exit(1)
pid_file = pathlib.Path(f"{name}-pids")
signalled = False
if pid_file.exists():
    for line in pid_file.read_text().splitlines():
        pid = line.strip()
        if pid.isdigit():
            try:
                os.kill(int(pid), sig)
                signalled = True
            except ProcessLookupError:
                pass
sys.exit(0 if signalled else 1)
'''

# Models a slurmctld that keeps reporting the node IDLE even if slurmd exits
# (as real slurmctld does until SlurmdTimeout=300 expires), and answers
# `show slurmd` only while a stand-in slurmd is actively listening.
SCONTROL_SLURM = '''
import os, pathlib, sys
args = sys.argv[1:]
if args[:1] == ["ping"]:
    print("Slurmctld(primary) at testnode is UP")
elif args[:2] == ["show", "node"]:
    state = os.environ.get("NODE_STATE", "IDLE")
    if state != "IDLE" and pathlib.Path("slurmd-attempts").exists():
        state = "IDLE"
    print(f"NodeName=testnode State={state}")
elif args[:2] == ["show", "slurmd"]:
    with open("slurmd-show-calls", "a") as stream:
        stream.write("show\\n")
    try:
        pid = pathlib.Path("slurmd-listening").read_text().strip()
        if pid.isdigit():
            state = pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[-1][:1]
            if state not in ("", "Z", "X"):
                print("Active Features = (null)")
                sys.exit(0)
    except OSError:
        pass
    sys.exit(1)
elif args[:1] == ["reconfigure"]:
    conf = pathlib.Path("etc/slurm/slurm.conf").read_text()
    proctrack = next(
        (line.split("=", 1)[1] for line in conf.splitlines() if line.startswith("ProctrackType=")),
        "",
    )
    with open("slurmctld-reconfigures", "a") as stream:
        stream.write(proctrack + "\\n")
sys.exit(0)
'''


# Like mungekey 0.5.16, refuses to overwrite a file and creates it with mode 0600.
MUNGEKEY = '''
import os, sys, time
with open("mungekey-calls", "a") as stream:
    stream.write(" ".join(sys.argv[1:]) + "\\n")
keyfile = next((arg.partition("=")[2] for arg in sys.argv if arg.startswith("--keyfile=")),
               "etc/munge/munge.key")
mode = os.environ.get("MUNGEKEY")
with os.fdopen(os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
    if mode == "empty":
        sys.exit(0)
    stream.write(os.urandom(8))
    stream.flush()
    if mode == "fails":
        sys.exit("mungekey: Failed to create key")
    if mode == "interrupted":
        open("interrupt-now", "w").close()
        time.sleep(60)
    stream.write(os.urandom(120))
'''


class Container:
    """The files and commands of a stopped container that setup starts again."""

    def __init__(self, root):
        self.root = root
        self.data = root / "var/lib/mysql"
        self.state = root / "var/spool/slurmctld"
        self.munge = root / "etc/munge"
        self.home = root / "home"
        self.system_cnf = root / "etc/mysql/my.cnf"
        for directory in (
            "bin", "etc/munge", "etc/mysql", "etc/slurm", "home", "run/mysqld", "run/slurm",
            "var/lib", "var/log/slurm", "var/spool/slurmctld",
        ):
            (root / directory).mkdir(parents=True)
        self.system_cnf.write_text("[mysqld]\nexpire_logs_days=10\n")
        (root / "bin/mariadb_options.py").write_text(MARIADB_OPTIONS)
        for name, body in {"mariadbd": MARIADBD, "mariadb-admin": MARIADB_ADMIN,
                           "mariadb-install-db": INSTALL_DB, "mysql": MYSQL,
                           "slurmctld": SLURMCTLD, "slurmd": SLURMD,
                           "mungekey": MUNGEKEY}.items():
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
        for path in (
            "/etc/munge", "/etc/mysql", "/var/lib/mysql", "/var/log/slurm", "/var/spool/slurmctld",
            "/run/mysqld",
        ):
            text = text.replace(path, path[1:])
        return text

    @contextmanager
    def process(self, script, **env):
        """Run *script*, then kill all it started, as stopping a container does."""
        process_env = {
            key: value for key, value in os.environ.items()
            if key not in {"MYSQL_HOME", "MARIADB_HOME"}
            and not key.startswith(("SLURM_", "NEURODESKTOP_SLURM_", "APPTAINER", "SINGULARITY"))
        }
        process_env["HOME"] = str(self.home)
        process_env["PATH"] = f"{self.root}/bin:{os.environ['PATH']}"
        process_env.update(env)
        with open(self.root / "output", "w") as output:
            process = subprocess.Popen(
                ["bash", "-c", f"set -euo pipefail\n{script}"], cwd=self.root,
                env=process_env,
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )
            try:
                yield process
            finally:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()

    def munge_key_script(self):
        return self.section("if [ ! -s /etc/munge/munge.key ]; then", "MUNGE_NUM_THREADS=")

    def ensure_munge_key(self, **env):
        return self.finish(self.munge_key_script(), **env)

    def mariadb_script(self, before="", setup_db=False):
        end = "generate_slurmdbd_conf() {" if setup_db else "setup_slurm_database() {"
        functions = self.section("initialize_mysql_data_dir() {", end)
        tail = "    setup_slurm_database\n" if setup_db else ""
        return (f"ensure_mysql_user() {{ :; }}\n{functions}\n{before}\n"
                "if start_mariadb; then\n"
                "    mariadb-admin --no-defaults --socket=run/mysqld/mysqld.sock ping\n"
                f"{tail}"
                "else\n    exit 3\nfi\n")

    def start_mariadb(self, before="", setup_db=False, **env):
        """Return 0 when the server answers, 3 when setup gave up on it."""
        return self.finish(self.mariadb_script(before, setup_db=setup_db), **env)

    def start_slurmctld(self, use_slurmdbd=1, **env):
        functions = self.section("node_has_bad_state() {", "start_slurmd() {")
        launch = self.section("if pgrep -x slurmctld >/dev/null 2>&1; then\n    scontrol",
                              "if slurmd_is_running; then")
        return self.finish(f"SLURM_CONF_PATH=slurm.conf\n{functions}\n{launch}",
                           USE_SLURMDBD=str(use_slurmdbd), **env)

    def _slurmd_setup_preamble(self, *, use_cgroup, cgroup_plugin):
        etc = self.root / "etc/slurm"
        proctrack = "proctrack/cgroup" if use_cgroup else "proctrack/linuxproc"
        task_plugin = "task/cgroup" if use_cgroup else "task/none"
        jobacct = "jobacct_gather/cgroup" if use_cgroup else "jobacct_gather/none"
        (etc / "slurm.conf").write_text(
            f"ProctrackType={proctrack}\n"
            f"TaskPlugin={task_plugin}\n"
            f"JobAcctGatherType={jobacct}\n"
            "SlurmdPidFile=run/slurm/slurmd.pid\n"
        )
        (etc / "cgroup.conf").write_text(
            f"CgroupPlugin={cgroup_plugin}\n"
            "CgroupMountpoint=cgroup\n"
        )
        return (
            "NODE_HOSTNAME=testnode\n"
            "NODE_HOSTNAME_FULL=testnode\n"
            "SLURM_CONF_PATH=etc/slurm/slurm.conf\n"
            "SLURM_CGROUP_CONF_PATH=etc/slurm/cgroup.conf\n"
            "SLURMCTLD_PID_FILE=run/slurm/slurmctld.pid\n"
            "SLURMD_PID_FILE=run/slurm/slurmd.pid\n"
            f"USE_CGROUP_MODE={use_cgroup}\n"
            "CGROUP_DISABLE_REASON=''\n"
            "AFFINITY_TASK_PLUGIN=task/none\n"
            "CGROUP_MOUNTPOINT=cgroup\n"
            "SLURMD_FALLBACK_ATTEMPTED=0\n"
            "SLURMD_FALLBACK_REASON=''\n"
            "SLURMD_LEGACY_CGROUP_COMPAT_ATTEMPTED=0\n"
            "SLURMD_LEGACY_CGROUP_COMPAT_REASON=''\n"
            "LEGACY_CGROUP_COMPAT_PLUGIN=cgroup/v1\n"
            "LEGACY_CGROUP_COMPAT_MOUNTPOINT=tmp-cgroup\n"
        )

    def start_slurmd(
        self, outcomes, *, use_cgroup=1, cgroup_plugin="autodetect", before="", after="",
    ):
        for name in (
            "slurmd-count", "slurmd-attempts", "slurmd-pids", "slurmd-listening",
            "slurmd-show-calls", "sleep-calls",
        ):
            (self.root / name).unlink(missing_ok=True)
        self.command("pgrep", f"#!{sys.executable}\n{PGREP_SLURM}")
        self.command("scontrol", f"#!{sys.executable}\n{SCONTROL_SLURM}")
        setup = self._slurmd_setup_preamble(
            use_cgroup=use_cgroup, cgroup_plugin=cgroup_plugin,
        )
        helpers = self.section(
            'export SLURM_CONF="${SLURM_CONF_PATH}"',
            "node_has_bad_state() {",
        )
        launch = self.section(
            "start_slurmd() {",
            "wait_for_healthy_node() {",
        ).replace("/opt/neurodesktop/slurm-env/slurmd", "bin/slurmd")
        return self.finish(
            f"{setup}{helpers}\n{launch}\n{before}\nstart_slurmd\n{after}\n",
            SLURMD_OUTCOMES=json.dumps(outcomes),
        )

    def run_slurm_daemon_startup(
        self, outcomes, *, use_cgroup=1, cgroup_plugin="autodetect", before="", after="", **env,
    ):
        for name in (
            "slurmd-count", "slurmd-attempts", "slurmd-pids", "slurmd-listening",
            "slurmd-show-calls", "slurmctld-pids", "pkill-calls", "slurmctld-reconfigures",
            "sleep-calls",
        ):
            (self.root / name).unlink(missing_ok=True)
        self.command("pgrep", f"#!{sys.executable}\n{PGREP_SLURM}")
        self.command("pkill", f"#!{sys.executable}\n{PKILL_SLURM}")
        self.command("scontrol", f"#!{sys.executable}\n{SCONTROL_SLURM}")
        setup = self._slurmd_setup_preamble(
            use_cgroup=use_cgroup, cgroup_plugin=cgroup_plugin,
        )
        body = self.section(
            'export SLURM_CONF="${SLURM_CONF_PATH}"',
            "# Set up accounting associations",
        ).replace("/opt/neurodesktop/slurm-env/slurmd", "bin/slurmd")
        return self.finish(
            f"{setup}{before}\n{body}\n{after}\n",
            SLURMD_OUTCOMES=json.dumps(outcomes),
            **env,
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


@pytest.fixture
def cgroup(container):
    root = container.root / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("cpuset cpu io memory pids\n")
    (root / "cgroup.subtree_control").write_text("\n")
    (root / "cgroup.type").write_text("domain\n")
    (root / "cgroup.procs").write_text("1\n12\n0\n42\n")
    (root / "cpu.max").write_text("200000 100000\n")
    (root / "memory.max").write_text("3221225472\n")
    (container.root / ".dockerenv").touch()
    (container.root / "mountinfo").write_text(f"32 31 0:30 / {root} rw,nosuid - cgroup2 cgroup rw\n")
    for name in ("init-group", "self-group"):
        (container.root / name).write_text("0::/\n")
    return root


def configure_cgroup(container, *, before="", **env):
    script = (
        container.section("is_false() {", 'if is_false "${NEURODESKTOP_SLURM_ENABLE')
        + container.section("extract_first_uint() {", "detect_node_addr() {")
        + 'nproc() { echo 8; }\nNODE_HOSTNAME=node\nNODE_HOSTNAME_FULL=node\n'
        + before + "\n"
        + container.section('NODE_CPUS="$(detect_cpu_limit)"', "SLURMD_FALLBACK_ATTEMPTED=0")
        + 'echo "$PROCTRACK_TYPE $NODE_CPUS $NODE_MEMORY_MB"\n'
    )
    for path, local in {
        "/sys/fs/cgroup": str(container.root / "cgroup"), "/proc/self/mountinfo": "mountinfo",
        "/proc/1/cgroup": "init-group", "/proc/self/cgroup": "self-group", "/.dockerenv": ".dockerenv",
        "/.singularity.d": ".singularity.d", "/.apptainer.d": ".apptainer.d",
    }.items():
        script = script.replace(path, local)
    if (container.root / "meminfo").exists():
        script = script.replace("/proc/meminfo", "meminfo")
    env.setdefault("NEURODESKTOP_SLURM_USE_CGROUP", "1")
    env.setdefault("NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT", str(container.root / "cgroup"))
    status, output = container.finish(script, **env)
    assert status == 0, output
    return output


def test_cgroup_setup_ignores_the_callers_environment(container, cgroup, monkeypatch):
    other = container.root / "other-cgroup"
    other.mkdir()
    (other / "cgroup.controllers").touch()
    monkeypatch.setenv("NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT", str(other))
    monkeypatch.setenv("NEURODESKTOP_SLURM_CGROUP_PLUGIN", "disabled")
    monkeypatch.setenv("SLURM_JOB_ID", "1234")
    monkeypatch.setenv("SLURM_CPUS_ON_NODE", "1")
    monkeypatch.setenv("APPTAINER_CONTAINER", "image.sif")
    monkeypatch.setenv("SINGULARITY_NAME", "image.sif")

    output = configure_cgroup(container)
    assert list(other.iterdir()) == [other / "cgroup.controllers"]
    assert "proctrack/cgroup 2 2816" in output
    assert (cgroup / "cgroup.subtree_control").read_text() == "+cpuset +cpu +memory\n"


def test_prepare_private_cgroup_and_repeat_setup(container, cgroup):
    # PID 12 disappears, PID 43 arrives before the first controller write.
    output = configure_cgroup(container, before=r"""
printf() {
    if [[ "$1" == '%s\n' ]]; then
        echo "$2" >> moves
        [[ "$2" != 12 ]] || return 1
    fi
    builtin printf "$@"
}
echo() {
    if [[ "$1" == '+cpuset +cpu +memory' && ! -e forked ]]; then
        touch forked
        builtin echo 43 > cgroup/cgroup.procs
        return 1
    fi
    builtin echo "$@"
}
""")
    assert "proctrack/cgroup 2 2816" in output
    assert container.lines("moves") == ["1", "12", "42", "43"]
    assert (cgroup / "neurodesktop/cgroup.procs").read_text() == "43\n"
    for group in (cgroup, cgroup / "system.slice"):
        control = group / "cgroup.subtree_control"
        assert control.read_text() == "+cpuset +cpu +memory\n"
        control.write_text("cpuset cpu io memory\n")  # Kernel readback has no '+'.
    (cgroup / "cgroup.procs").write_text("")
    (container.root / "init-group").write_text("0::/neurodesktop\n")
    (container.root / "self-group").write_text("0::/neurodesktop\n")
    job = cgroup / "system.slice/job/cgroup.procs"
    job.parent.mkdir()
    job.write_text("123\n")
    assert "proctrack/cgroup 2 2816" in configure_cgroup(container)
    assert job.read_text() == "123\n"
    assert (cgroup / "cgroup.subtree_control").read_text() == "cpuset cpu io memory\n"
    assert (cgroup / "system.slice/cgroup.subtree_control").read_text() == "cpuset cpu io memory\n"


@pytest.mark.parametrize("value", ["auto", "0", "false"])
def test_cgroup_opt_out(container, cgroup, value):
    assert "proctrack/linuxproc" in configure_cgroup(container, NEURODESKTOP_SLURM_USE_CGROUP=value)
    assert not any(path.is_dir() for path in cgroup.iterdir())
    assert (cgroup / "cgroup.subtree_control").read_text() == "\n"


@pytest.mark.parametrize("docker, value", [(False, "1"), (True, "true"), (True, "yes")])
def test_prepared_cgroups_still_select_cgroup_mode(container, cgroup, docker, value):
    if not docker:
        (container.root / ".dockerenv").unlink()
    (cgroup / "system.slice").mkdir()
    for group in (cgroup, cgroup / "system.slice"):
        (group / "cgroup.subtree_control").write_text("cpuset cpu io memory\n")
    assert "proctrack/cgroup" in configure_cgroup(container, NEURODESKTOP_SLURM_USE_CGROUP=value)
    assert (cgroup / "system.slice/node_slurmstepd.scope").is_dir()
    assert not (cgroup / "neurodesktop").exists()
    for group in (cgroup, cgroup / "system.slice"):
        assert (group / "cgroup.subtree_control").read_text() == "cpuset cpu io memory\n"


@pytest.mark.parametrize("blocked", [".nd-write-test-", "node_slurmstepd.scope"])
def test_failed_scope_checks_prevent_preparation(container, cgroup, blocked):
    output = configure_cgroup(container, BLOCKED=blocked, before="""
mkdir() {
    [[ "$*" != *"$BLOCKED"* ]] && command mkdir "$@"
}
""")
    assert "proctrack/linuxproc" in output
    assert not (cgroup / "neurodesktop").exists()
    assert (cgroup / "cgroup.subtree_control").read_text() == "\n"


def test_writable_v1_mount_keeps_cgroup_mode(container, cgroup):
    (cgroup / "cgroup.controllers").unlink()
    assert "proctrack/cgroup" in configure_cgroup(container)
    assert not any(path.is_dir() for path in cgroup.iterdir())


@pytest.mark.parametrize("env", [
    {"NEURODESKTOP_SLURM_CGROUP_PLUGIN": "disabled"}, {"NEURODESKTOP_SLURM_CGROUP_PLUGIN": "cgroup/v1"},
    {"SLURM_JOB_ID": "10"}, {"SLURM_JOBID": "10"}, {"APPTAINER_CONTAINER": "image.sif"},
    {"SINGULARITY_NAME": "image.sif"},
])
def test_skip_preparation_without_bypassing_slurmd(container, cgroup, env):
    assert "proctrack/cgroup" in configure_cgroup(container, **env)
    assert not (cgroup / "neurodesktop").exists()
    assert not (cgroup / "system.slice/cgroup.subtree_control").exists()
    assert (cgroup / "cgroup.subtree_control").read_text() == "\n"


@pytest.mark.parametrize("case", [
    "global-root", "host-namespace", "outside", "bind", "overmount", "read-only",
    "fake", "custom", "missing-cpu", "missing-memory", "no-container",
])
def test_unverified_tree_gets_scope_checks_but_no_controller_changes(container, cgroup, case):
    mount = container.root / "mountinfo"
    env = {}
    if case == "global-root":
        (cgroup / "cgroup.type").unlink()
    elif case == "host-namespace":
        (container.root / "init-group").write_text("0::/system.slice/docker-abc.scope\n")
    elif case == "outside":
        (container.root / "self-group").write_text("0::/../other\n")
    elif case == "bind":
        mount.write_text(mount.read_text().replace(" / ", " /system.slice/other "))
    elif case == "overmount":
        mount.write_text(mount.read_text() + f"33 32 0:30 /.. {cgroup}/system.slice rw - cgroup2 cgroup rw\n")
    elif case == "read-only":
        mount.write_text(mount.read_text().replace("rw,", "ro,"))
    elif case == "fake":
        mount.write_text(mount.read_text().replace("cgroup2", "tmpfs"))
    elif case == "custom":
        alias = container.root / "custom"
        alias.symlink_to(cgroup)
        env["NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT"] = str(alias)
    elif case == "no-container":
        (container.root / ".dockerenv").unlink()
    else:
        (cgroup / "cgroup.controllers").write_text("cpuset memory\n" if case == "missing-cpu" else "cpuset cpu\n")
    # The fake mount is writable even when its mountinfo entry says read-only.
    assert "proctrack/cgroup" in configure_cgroup(container, **env)
    assert (cgroup / "system.slice/node_slurmstepd.scope").is_dir()
    assert not (cgroup / "neurodesktop").exists()
    assert not (cgroup / "system.slice/cgroup.subtree_control").exists()
    assert (cgroup / "cgroup.subtree_control").read_text() == "\n"


@pytest.mark.parametrize("fail_at", ["root", "slice"])
def test_controller_failure_is_bounded_and_keeps_processes_in_leaf(container, cgroup, fail_at):
    output = configure_cgroup(container, FAIL_AT=fail_at, before="""
echo() {
    if [[ "$1" == '+cpuset +cpu +memory' ]]; then
        builtin echo attempt >> attempts
        [[ "$FAIL_AT" == slice && $(wc -l < attempts) == 1 ]] || return 1
    fi
    builtin echo "$@"
}
""")
    assert "proctrack/cgroup 2 2816" in output
    assert "cannot enable cgroup v2 controllers" in output
    assert len(container.lines("attempts")) == (3 if fail_at == "root" else 2)
    assert (cgroup / "neurodesktop/cgroup.procs").read_text() == "42\n"
    if fail_at == "slice":
        assert (cgroup / "cgroup.subtree_control").read_text() == "+cpuset +cpu +memory\n"


@pytest.mark.parametrize("init", ["/", "/neurodesktop"])
@pytest.mark.parametrize("setup", ["/", "/neurodesktop"])
def test_retry_after_failed_root_controller_write(container, cgroup, init, setup):
    output = configure_cgroup(container, before="""
echo() {
    [[ "$1" != '+cpuset +cpu +memory' ]] || return 1
    builtin echo "$@"
}
""")
    assert "cannot enable cgroup v2 controllers" in output
    assert (cgroup / "neurodesktop/cgroup.procs").read_text() == "42\n"
    (container.root / "init-group").write_text(f"0::{init}\n")
    (container.root / "self-group").write_text(f"0::{setup}\n")
    (cgroup / "cgroup.procs").write_text("57\n")
    assert "proctrack/cgroup 2 2816" in configure_cgroup(container)
    assert (cgroup / "neurodesktop/cgroup.procs").read_text() == "57\n"
    for group in (cgroup, cgroup / "system.slice"):
        assert (group / "cgroup.subtree_control").read_text() == "+cpuset +cpu +memory\n"


@pytest.mark.parametrize("case", CGROUP_V2_CASES)
def test_node_size_follows_limits_of_the_own_group_and_its_parents(container, case):
    group, limits, (memory, cpus) = CGROUP_V2_CASES[case]
    write_cgroup_v2_tree(container.root / "cgroup", limits)
    (container.root / "self-group").write_text(f"0::{group}\n")
    (container.root / "meminfo").write_text(f"MemTotal: {16 * 1024**2} kB\n")
    output = configure_cgroup(container, NEURODESKTOP_SLURM_USE_CGROUP="0")
    megabytes = (memory or 16 * GIB) // 1024**2 - 256
    assert output.splitlines()[-1] == f"proctrack/linuxproc {int(cpus or 8)} {megabytes}"


def test_node_size_follows_v1_limits_on_a_hybrid_host(container):
    root = container.root / "cgroup"
    for directory in ("memory", "cpu", "system.slice/docker-abc.scope"):
        (root / directory).mkdir(parents=True)
    (root / "memory/memory.limit_in_bytes").write_text(f"{2 * GIB}\n")
    (root / "cpu/cpu.cfs_quota_us").write_text("300000\n")
    (root / "cpu/cpu.cfs_period_us").write_text("100000\n")
    (container.root / "self-group").write_text("0::/system.slice/docker-abc.scope\n")
    output = configure_cgroup(container, NEURODESKTOP_SLURM_USE_CGROUP="0")
    assert output.splitlines()[-1] == "proctrack/linuxproc 3 1792"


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
    older_log = "[2026-01-01] slurmd version 25.11.2 started\n"
    log_path.write_text(older_log)
    status, output = container.start_slurmd(
        [
            {"exit": 1, "log": "[2026-01-02] error: failed to create cgroup\n"
                               "[2026-01-02] error: cannot find cgroup plugin for disabled\n"},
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
    assert log_path.read_text().startswith(older_log)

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
    assert log_path.read_text().startswith(older_log)


CGROUP_FAILURE_LOG_A = (
    "[2026-12-26] error: The cgroup mountpoint /tmp/fake-cg is not mounted\n"
    "[2026-12-26] fatal: /tmp/fake-cg is not a valid cgroup2 mountpoint\n"
)
CGROUP_FAILURE_LOG_B = (
    "[2026-12-26] error: Cannot enable cpuset in /sys/fs/cgroup/cgroup.subtree_control: Device or resource busy\n"
    "[2026-12-26] error: Controller cpuset is not enabled!\n"
    "[2026-12-26] error: ConstrainSwapSpace is enabled but there is no support for swap in the memory cgroup controller.\n"
    "[2026-12-26] error: Couldn't load specified plugin name for task/cgroup: Plugin init() callback failed\n"
    "[2026-12-26] error: cannot create task context for task/cgroup\n"
    "[2026-12-26] error: slurmd initialization failed\n"
)
CGROUP_FAILURE_LOG_C = (
    "[2026-12-26] error: Unable to move process 323 from /sys/fs/cgroup to /sys/fs/cgroup/system cgroup.\n"
    "[2026-12-26] error: cannot setup the scope for cgroup\n"
    "[2026-12-26] error: Unable to initialize cgroup plugin\n"
    "[2026-12-26] error: slurmd initialization failed\n"
)
CGROUP_FAILURE_LOG_D = (
    "[2026-12-26] fatal: cgroup_g_initialize: Trying to initialize cgroups but "
    "CgroupPlugin=disabled is set in cgroup.conf. Please, unset any configuration "
    "that is using cgroups.\n"
)


@pytest.mark.parametrize(
    "failure_log, zombie",
    [
        pytest.param(CGROUP_FAILURE_LOG_A, False, id="unmounted-mountpoint"),
        pytest.param(CGROUP_FAILURE_LOG_B, False, id="controllers-not-enabled"),
        pytest.param(CGROUP_FAILURE_LOG_C, False, id="cannot-setup-scope"),
        pytest.param(CGROUP_FAILURE_LOG_C, True, id="unreaped-zombie"),
        pytest.param(CGROUP_FAILURE_LOG_D, False, id="plugin-disabled"),
    ],
)
def test_daemon_slurmd_cgroup_failure_after_zero_return_falls_back(
    container, failure_log, zombie,
):
    log_path = container.root / "var/log/slurm/slurmd.log"
    older_log = "[2026-01-01] slurmd version 25.11.2 started\n"
    log_path.write_text(older_log)
    status, output = container.start_slurmd(
        [
            {"daemon": True, "delay": 0.05, "exit": 1, "zombie": zombie, "log": failure_log},
            {"daemon": True, "delay": 0.01, "listen": True, "log": "[2026-12-26] slurmd non-cgroup started\n"},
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
    assert log_path.read_text().startswith(older_log)


def test_daemon_slurmd_working_cgroup_mode_stays_enabled(container):
    status, output = container.start_slurmd(
        [{"daemon": True, "delay": 0.06, "listen": True}],
        use_cgroup=1,
    )
    assert status == 0, output
    assert "SLURM fallback activated" not in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
    ]
    assert "ProctrackType=proctrack/cgroup\n" in (container.root / "etc/slurm/slurm.conf").read_text()
    assert (container.root / "slurmd-listening").read_text().strip().isdigit()


@pytest.mark.parametrize(
    "first_outcome",
    [
        pytest.param(
            {
                "daemon": True, "delay": 0.04, "exit": 1,
                "log": (
                    "[2026-12-26] fatal: munge credential decode failed\n"
                    "[2026-12-26] error: slurmd initialization failed\n"
                ),
            },
            id="munge-before-listen",
        ),
        pytest.param(
            {
                "daemon": True, "delay": 0, "write_pid": True, "wait_for_probe": True,
                "exit": 1, "log": "[2026-12-26] fatal: Unable to bind listen port (6818)\n",
            },
            id="port-in-use-after-pid",
        ),
    ],
)
def test_daemon_slurmd_non_cgroup_failure_retries_in_cgroup_mode(container, first_outcome):
    log_path = container.root / "var/log/slurm/slurmd.log"
    log_path.write_text(CGROUP_FAILURE_LOG_A)
    status, output = container.run_slurm_daemon_startup(
        [
            first_outcome,
            {"daemon": True, "delay": 0.02, "listen": True},
        ],
        use_cgroup=1,
        before=(
            "sleep 60 &\n"
            "echo $! > slurmctld-pids\n"
            'sleep() { [ "${1:-}" = "1" ] && command sleep 0.01 || command sleep "$@"; }\n'
        ),
        after="unset -f sleep",
    )
    assert status == 0, output
    assert "SLURM fallback activated" not in output
    assert "Forcing slurmd restart" in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
        {"attempt": 2, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
    ]
    assert "ProctrackType=proctrack/cgroup\n" in (container.root / "etc/slurm/slurm.conf").read_text()
    assert log_path.read_text().startswith(CGROUP_FAILURE_LOG_A)


def test_daemon_slurmd_timeout_then_port_error_retries_in_cgroup_mode(container):
    status, output = container.run_slurm_daemon_startup(
        [
            {
                "daemon": True, "delay": 0, "write_pid": True, "wait_for_probe": 4,
                "exit": 1, "log": "[2026-12-26] fatal: Unable to bind listen port (6818)\n",
            },
            {"daemon": True, "delay": 0.02, "listen": True},
        ],
        use_cgroup=1,
        before=(
            "sleep 60 &\n"
            "echo $! > slurmctld-pids\n"
            'sleep() {\n'
            '    if [ "${1:-}" = "0.05" ]; then\n'
            '        command sleep 0.01\n'
            '        SECONDS=$((SECONDS + 4))\n'
            '    elif [ "${1:-}" = "1" ]; then\n'
            '        command sleep 0.01\n'
            '    else\n'
            '        command sleep "$@"\n'
            '    fi\n'
            '}\n'
        ),
        after="unset -f sleep",
    )
    assert status == 0, output
    assert "SLURM fallback activated" not in output
    assert "Forcing slurmd restart" in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
        {"attempt": 2, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
    ]
    assert "ProctrackType=proctrack/cgroup\n" in (container.root / "etc/slurm/slurm.conf").read_text()
    assert "Unable to bind listen port" in (container.root / "var/log/slurm/slurmd.log").read_text()


def test_unsignallable_slurmd_stops_cgroup_setup_but_continues_default_mode(container):
    seed_unsignallable = (
        "sleep 60 &\n"
        "echo $! > slurmctld-pids\n"
        "sleep 60 &\n"
        "echo $! > slurmd-pids\n"
        "echo $! > run/slurm/slurmd.pid\n"
        'sleep() { [ "${1:-}" = "60" ] || echo "$*" >> sleep-calls; command sleep "$@"; }\n'
    )
    status, output = container.run_slurm_daemon_startup(
        [{"exit": 0}],
        use_cgroup=1,
        before=seed_unsignallable,
        after="unset -f sleep",
        PKILL_DENIED="1",
    )
    assert status != 0, output
    assert "[ERROR]" in output
    assert container.slurmd_attempts() == []
    assert (container.root / "run/slurm/slurmd.pid").read_text().strip().isdigit()
    assert container.lines("sleep-calls") == []

    status, output = container.run_slurm_daemon_startup(
        [{"exit": 0}],
        use_cgroup=0,
        cgroup_plugin="cgroup/v1",
        before=seed_unsignallable,
        after="unset -f sleep",
        PKILL_DENIED="1",
        NODE_STATE="DOWN",
    )
    assert status == 0, output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/linuxproc", "plugin": "cgroup/v1"},
    ]
    assert not (container.root / "run/slurm/slurmd.pid").exists()
    assert container.lines("sleep-calls") == []


def test_default_non_cgroup_mode_does_not_wait_for_slurmd(container):
    status, output = container.start_slurmd(
        [{"daemon": True, "delay": 60, "listen": False, "stay_alive": True}],
        use_cgroup=0,
        before='sleep() { echo "$*" >> sleep-calls; command sleep "$@"; }',
        after="unset -f sleep",
    )
    assert status == 0, output
    assert container.lines("sleep-calls") == []
    assert container.lines("slurmd-show-calls") == []


def seed_prior_daemons(prior_state):
    """Bash snippet starting a running slurmctld and an earlier stand-in slurmd."""
    if prior_state == "zombie":
        outcome = {"daemon": True, "delay": 0, "exit": 1, "zombie": True}
        wait = (
            'old_pid="$(cat slurmd-pids)"\n'
            'echo "${old_pid}" > run/slurm/slurmd.pid\n'
            'until grep -q ") Z " "/proc/${old_pid}/stat" 2>/dev/null; do command sleep 0.01; done\n'
        )
    else:
        outcome = {"daemon": True, "delay": 0, "listen": True}
        if prior_state in ("slow-term", "ignore-term"):
            outcome["term_mode"] = prior_state.split("-", 1)[0]
        wait = (
            'until [ -s slurmd-listening ]; do command sleep 0.01; done\n'
            'old_pid="$(cat slurmd-listening)"\n'
        )
    return (
        "sleep 60 &\n"
        "echo $! > slurmctld-pids\n"
        f"SLURMD_OUTCOMES='{json.dumps([outcome])}' "
        "bin/slurmd -N testnode -f etc/slurm/slurm.conf -L var/log/slurm/slurmd.log\n"
        f"{wait}"
        "rm -f slurmd-count slurmd-attempts\n"
    )


@pytest.mark.parametrize(
    "prior_state, expected_pkill",
    [
        pytest.param("running", ["-TERM -x slurmd"], id="exits-on-term"),
        pytest.param("slow-term", ["-TERM -x slurmd"], id="slow-term"),
        pytest.param("ignore-term", ["-TERM -x slurmd", "-KILL -x slurmd"], id="needs-kill"),
        pytest.param("zombie", [], id="zombie"),
    ],
)
def test_second_setup_run_after_fallback_survives_with_healthy_controller_state(
    container, prior_state, expected_pkill,
):
    first_outcome = (
        {"daemon": True, "delay": 0.05, "exit": 1, "zombie": True, "log": CGROUP_FAILURE_LOG_C}
        if prior_state == "zombie"
        else {"daemon": True, "delay": 0.05, "exit": 1, "log": CGROUP_FAILURE_LOG_B}
    )
    fast_stop_sleep = (
        'sleep() {\n'
        '    if [ "${1:-}" = "0.1" ]; then\n'
        '        command sleep 0.01\n'
        '        SECONDS=$((SECONDS + 1))\n'
        '    else\n'
        '        command sleep "$@"\n'
        '    fi\n'
        '}\n'
    )
    status, output = container.run_slurm_daemon_startup(
        [
            first_outcome,
            {"daemon": True, "delay": 0, "listen": True},
        ],
        use_cgroup=1,
        before=seed_prior_daemons(prior_state) + (fast_stop_sleep if prior_state == "ignore-term" else ""),
        after=(
            "unset -f sleep\n"
            'if ! slurmd_is_running; then echo "slurmd not running after setup" >&2; exit 1; fi\n'
            '_old_stat=""\n'
            'if { IFS= read -r _old_stat < "/proc/${old_pid}/stat"; } 2>/dev/null; then\n'
            '    case "${_old_stat##*) }" in\n'
            '        Z\\ *|X\\ *) ;;\n'
            '        *) echo "old slurmd still running" >&2; exit 1 ;;\n'
            '    esac\n'
            'fi\n'
        ),
    )
    assert status == 0, output
    assert "SLURM fallback activated" in output
    assert container.slurmd_attempts() == [
        {"attempt": 1, "proctrack": "proctrack/cgroup", "plugin": "autodetect"},
        {"attempt": 2, "proctrack": "proctrack/linuxproc", "plugin": "cgroup/v1"},
    ]
    assert "ProctrackType=proctrack/linuxproc\n" in (container.root / "etc/slurm/slurm.conf").read_text()
    assert container.lines("slurmctld-reconfigures") == ["proctrack/cgroup", "proctrack/linuxproc"]
    assert container.lines("pkill-calls") == expected_pkill


def test_second_setup_stops_slurmd_replacement_during_reconfigure(container):
    status, output = container.run_slurm_daemon_startup(
        [{"daemon": True, "delay": 0, "listen": True}],
        before=seed_prior_daemons("running") + """
            # Publish the replacement just after pkill signals the old worker.
            sleep 60 &
            replacement_pid=$!
            pkill() {
                command pkill "$@" || return 1
                echo "$replacement_pid" > slurmd-pids
                unset -f pkill
            }
            sleep() {
                if [ "$1" = 0.1 ]; then
                    SECONDS=$((SECONDS + 1))
                else
                    command sleep "$@"
                fi
            }
        """,
        after="unset -f sleep",
    )
    assert status == 0, output
    assert container.lines("pkill-calls") == ["-TERM -x slurmd", "-TERM -x slurmd"]


def test_second_setup_run_in_non_cgroup_mode_reloads_with_hup(container):
    status, output = container.run_slurm_daemon_startup(
        [],
        use_cgroup=0,
        before=seed_prior_daemons("running"),
    )
    assert status == 0, output
    assert container.lines("pkill-calls") == ["-HUP -x slurmd"]
    assert container.slurmd_attempts() == []


def test_munge_key_is_created_per_container_with_private_permissions(tmp_path):
    first = Container(tmp_path / "first")
    second = Container(tmp_path / "second")

    for instance in (first, second):
        status, output = instance.ensure_munge_key()
        assert status == 0, output
        key = instance.munge / "munge.key"
        assert key.is_file()
        assert len(key.read_bytes()) == 128
        assert key.stat().st_mode & 0o777 == 0o400
        assert not (instance.munge / ".munge.key.new").exists()

    assert (first.munge / "munge.key").read_bytes() != (second.munge / "munge.key").read_bytes()


def test_empty_munge_key_is_replaced_cleanly(container):
    key = container.munge / "munge.key"
    key.write_bytes(b"")
    status, output = container.ensure_munge_key()
    assert status == 0, output
    assert len(key.read_bytes()) == 128
    assert key.stat().st_mode & 0o777 == 0o400
    assert not (container.munge / ".munge.key.new").exists()


def test_interrupted_munge_key_creation_leaves_no_partial_key_and_recovers(container):
    with container.process(container.munge_key_script(), MUNGEKEY="interrupted"):
        wait_for(container.root / "interrupt-now")
    key = container.munge / "munge.key"
    temp = container.munge / ".munge.key.new"
    assert not key.exists(), "interrupted creation must not leave a partial key at the final path"
    assert temp.exists(), "expected a leftover temporary key file"

    status, output = container.ensure_munge_key()
    assert status == 0, output
    assert len(key.read_bytes()) == 128
    assert key.stat().st_mode & 0o777 == 0o400
    assert not temp.exists()


def test_existing_munge_key_is_kept(container):
    key = container.munge / "munge.key"
    key.write_bytes(b"existing-container-key")
    key.chmod(0o644)

    for _ in range(2):
        status, output = container.ensure_munge_key()
        assert status == 0, output
        assert key.read_bytes() == b"existing-container-key"
        assert key.stat().st_mode & 0o777 == 0o400
        assert container.lines("mungekey-calls") == []


@pytest.mark.parametrize("mode", ["fails", "empty"])
def test_failed_munge_key_creation_stops_with_error_and_leaves_no_key(container, mode):
    status, output = container.ensure_munge_key(MUNGEKEY=mode)
    assert status != 0, output
    assert "[ERROR] Failed to create " in output
    assert not (container.munge / "munge.key").exists()
    assert not (container.munge / ".munge.key.new").exists()


USER_OPTION_FILE = (
    "[client]\nnd-probe-client=1\n"
    "[mysql]\nnd-probe-mysql=1\n"
    "[mariadb]\nnd-probe-mariadb=1\n"
    "[client-server]\nnd-probe-client-server=1\n"
    "[mysqld]\nnd-probe-mysqld=1\n"
    "[mariadbd]\nnd-probe-mariadbd=1\n"
    "[server]\nnd-probe-server=1\n"
    "[mariadb-admin]\nnd-probe-admin=1\n"
    "[mariadb-install-db]\nnd-probe-install=1\n"
    "[mysql_install_db]\nnd-probe-mysql-install=1\n"
)


def parse_option_loads(container):
    records = {}
    for line in container.lines("option-loads"):
        program, *fields = line.split("|")
        entry = dict(field.split("=", 1) for field in fields)
        records.setdefault(program, []).append(entry)
    return records


def write_user_option_files(container, content=USER_OPTION_FILE):
    (container.home / ".my.cnf").write_text(content)
    mariadb_home = container.root / "user-mariadb-home"
    mysql_home = container.root / "user-mysql-home"
    mariadb_home.mkdir(exist_ok=True)
    mysql_home.mkdir(exist_ok=True)
    (mariadb_home / "my.cnf").write_text(content)
    (mysql_home / "my.cnf").write_text(content)
    return {"MARIADB_HOME": str(mariadb_home), "MYSQL_HOME": str(mysql_home)}


@pytest.mark.parametrize("env_mode", ["both", "mysql_home_only"])
def test_mariadb_setup_ignores_user_option_files_and_keeps_system_config(container, env_mode):
    env_dirs = write_user_option_files(container)
    env = env_dirs if env_mode == "both" else {"MYSQL_HOME": env_dirs["MYSQL_HOME"]}

    status, output = container.start_mariadb(setup_db=True, **env)
    assert status == 0, output
    assert container.lines("db-setups") == ["setup"]

    loads = parse_option_loads(container)
    assert container.lines("install-args") == [
        "--defaults-file=etc/mysql/my.cnf --basedir=/usr --user=mysql --datadir=var/lib/mysql"
    ]
    for program in ("mariadb-install-db", "mariadbd"):
        assert loads[program] == [{
            "first": "--defaults-file=etc/mysql/my.cnf",
            "files": "etc/mysql/my.cnf",
            "opts": "expire_logs_days=10",
        }]
    for program in ("mariadb-admin", "mysql"):
        assert loads[program]
        assert all(
            entry == {"first": "--no-defaults", "files": "", "opts": ""}
            for entry in loads[program]
        )


def test_mariadb_setup_falls_back_to_no_defaults_when_system_config_is_missing(container):
    container.system_cnf.unlink()
    env_dirs = write_user_option_files(container)

    status, output = container.start_mariadb(setup_db=True, **env_dirs)
    assert status == 0, output
    assert container.lines("db-setups") == ["setup"]

    loads = parse_option_loads(container)
    assert container.lines("install-args") == [
        "--no-defaults --basedir=/usr --user=mysql --datadir=var/lib/mysql"
    ]
    for program in ("mariadb-install-db", "mariadbd", "mariadb-admin", "mysql"):
        assert loads[program]
        assert all(
            entry == {"first": "--no-defaults", "files": "", "opts": ""}
            for entry in loads[program]
        )


def test_mysql_install_db_fallback_also_ignores_user_option_files(container):
    container.command("mysql_install_db", f"#!{sys.executable}\n{INSTALL_DB}")
    env_dirs = write_user_option_files(container)

    status, output = container.start_mariadb(
        before='command() { [ "${2:-}" = mariadb-install-db ] && return 1; builtin command "$@"; }',
        setup_db=True,
        **env_dirs,
    )
    assert status == 0, output

    loads = parse_option_loads(container)
    assert "mariadb-install-db" not in loads
    assert container.lines("install-args") == [
        "--defaults-file=etc/mysql/my.cnf --basedir=/usr --user=mysql --datadir=var/lib/mysql"
    ]
    assert loads["mysql_install_db"] == [{
        "first": "--defaults-file=etc/mysql/my.cnf",
        "files": "etc/mysql/my.cnf",
        "opts": "expire_logs_days=10",
    }]


@pytest.mark.parametrize("user_cnf", [
    pytest.param(USER_OPTION_FILE, id="all-sections"),
    pytest.param("[client]\nnd-probe-client=1\n[mysql]\nnd-probe-mysql=1\n", id="client-only"),
])
def test_mariadb_restart_ignores_user_option_files_and_keeps_accounting_data(
        container, recorded_jobs, stale_socket, user_cnf):
    env_dirs = write_user_option_files(container, content=user_cnf)

    status, output = container.start_mariadb(setup_db=True, **env_dirs)
    assert status == 0, output
    assert recorded_jobs.read_text() == "recorded jobs"
    assert container.lines("initializations") == []
    assert container.lines("db-setups") == ["setup"]

    loads = parse_option_loads(container)
    assert loads["mariadbd"] == [{
        "first": "--defaults-file=etc/mysql/my.cnf",
        "files": "etc/mysql/my.cnf",
        "opts": "expire_logs_days=10",
    }]
    assert loads["mysql"] == [{"first": "--no-defaults", "files": "", "opts": ""}]
