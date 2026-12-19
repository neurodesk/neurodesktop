#!/usr/bin/env python3
"""
Generic Webapp Wrapper Server for Neurodesk

This server provides instant startup for web applications by:
1. Immediately binding to the wrapper port and serving a splash page
2. Starting the actual container application in the background
3. Proxying requests to the application once it's ready

Usage: webapp_wrapper.py <app_name>

Reads configuration from /opt/neurodesktop/webapps.json
"""

import html
import http.server
import socket
import socketserver
import subprocess
import threading
import urllib.parse
import httpx
import os
import json
import re
import select
import shlex
import stat
import time
import signal
import sys
from pathlib import Path
from string import Template


# Streaming chunk size: 128KB reduces syscall count vs 8KB default
STREAM_CHUNK_SIZE = 131072

# Paths
CONFIG_PATH = Path("/opt/neurodesktop/webapps.json")
SCRIPT_DIR = Path(__file__).parent
SPLASH_TEMPLATE_PATH = SCRIPT_DIR / "splash_template.html"


class UnixSocketHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """HTTP server that listens on a Unix socket with threading for concurrency."""

    daemon_threads = True

    def get_request(self):
        request, client_address = super().get_request()
        # Wrap the socket to work with HTTP handler
        return request, ("", 0)


def create_http_server(socket_path):
    """Bind the wrapper socket for access by the notebook user only."""
    previous_umask = os.umask(0o177)
    try:
        server = UnixSocketHTTPServer(socket_path, WebappHandler)
    finally:
        os.umask(previous_umask)
    try:
        os.chmod(socket_path, 0o600)
    except OSError:
        server.server_close()
        Path(socket_path).unlink(missing_ok=True)
        raise
    return server


class WebappConfig:
    """Load and provide access to webapp configuration."""

    def __init__(self, app_name: str):
        self.app_name = app_name
        self._load_config()

    def _load_config(self):
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(f"Config not found: {CONFIG_PATH}")

        with open(CONFIG_PATH) as f:
            all_config = json.load(f)

        webapps = all_config.get("webapps", {})
        if self.app_name not in webapps:
            available = ", ".join(webapps.keys()) or "none"
            raise ValueError(f"Unknown webapp: {self.app_name}. Available: {available}")

        config = webapps[self.app_name]

        # Extract configuration
        self.title = config.get("title", self.app_name)
        self.module = config.get("module", self.app_name)
        self.version = config.get("version")  # Container version for module loading
        self.startup_command = config.get("startup_command", f"{self.app_name} start")
        self.description = config.get("description", "")

        # Unix socket path - deterministic from app name
        self.socket_path = f"/tmp/neurodesk_webapp_{self.app_name}.sock"

        # Target port (where the actual app listens)
        self.target_port = config.get("port", 3000)
        self.default_port = self.target_port  # preserved for fallback

        # Build routing table: list of (path_prefix, target_port) tuples
        # More specific routes (longer prefixes) should be checked first
        self.routes = []

        # Additional proxies (e.g., API endpoints)
        for proxy in config.get("additional_proxies", []):
            prefix = f"/{proxy['path']}"
            port = proxy['port']
            self.routes.append((prefix, port))

        # Main app route (least specific, checked last)
        self.routes.append((f"/{self.app_name}", self.target_port))

        # Sort by prefix length descending (most specific first)
        self.routes.sort(key=lambda x: len(x[0]), reverse=True)

        # Startup check
        self.start_page = config.get("start_page", "/")
        self.startup_timeout = config.get("startup_timeout", 120)
        self.idle_timeout = parse_int(config.get("idle_timeout"), get_default_idle_timeout(), minimum=0)
        self.idle_check_interval = parse_int(
            config.get("idle_check_interval"),
            get_default_idle_check_interval(),
            minimum=1
        )
        self.heartbeat_interval = parse_int(
            config.get("heartbeat_interval"),
            get_default_heartbeat_interval(),
            minimum=5
        )
        self.stop_timeout = parse_int(config.get("stop_timeout"), get_default_stop_timeout(), minimum=1)

        # Path rewrites for apps built with hard-coded absolute paths
        # This rewrites paths like /hub/ezbids/ to the correct base path
        # Always include the app's own path as a fallback rewrite
        self.path_rewrites = config.get("path_rewrites", [])
        # Add default rewrite for the app's own path (e.g., /ezbids/ -> base_path)
        if f"/{self.app_name}/" not in self.path_rewrites:
            self.path_rewrites.append(f"/{self.app_name}/")

        # Whether to inject <base href> and rewrite window.location via
        # History.replaceState on uncompressed main HTML. Base-path-aware apps
        # can set "rewrite_location": false in webapps.json so reloads keep
        # their /<app>/ URL instead of landing on JupyterLab.
        rewrite_location = config.get("rewrite_location", True)
        if not isinstance(rewrite_location, bool):
            raise ValueError(
                f"rewrite_location for {self.app_name} must be a boolean"
            )
        self.rewrite_location = rewrite_location

        # Paths
        self.logfile = f"/tmp/{self.app_name}_wrapper.log"
        self.status_endpoint = f"{self.app_name}-wrapper-status"


def _create_http_client():
    """Create an httpx client with connection pooling."""
    return httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(300.0, connect=10.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )

# Persistent HTTP client with connection pooling (no redirect following so we can rewrite Location headers)
_http_client = _create_http_client()

# Global state
config: WebappConfig = None
container_ready = False
container_error = None
container_process = None
container_pgid = None
container_output = []  # Collected output from container process
startup_start_time = None
container_start_thread = None
last_client_activity = 0.0
active_client_requests = 0
httpd_server = None
shutdown_event = threading.Event()
shutdown_lock = threading.Lock()


def parse_int(value, default, minimum=0):
    """Parse an integer with fallback/default handling."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default

    if parsed < minimum:
        return default

    return parsed


def get_default_idle_timeout():
    return parse_int(os.environ.get("NEURODESK_WEBAPP_IDLE_TIMEOUT"), 90, minimum=0)


def get_default_idle_check_interval():
    return parse_int(os.environ.get("NEURODESK_WEBAPP_IDLE_CHECK_INTERVAL"), 5, minimum=1)


def get_default_heartbeat_interval():
    return parse_int(os.environ.get("NEURODESK_WEBAPP_HEARTBEAT_INTERVAL"), 60, minimum=5)


def get_default_stop_timeout():
    return parse_int(os.environ.get("NEURODESK_WEBAPP_STOP_TIMEOUT"), 10, minimum=1)


def drain_process_output(proc):
    """Read and store process output to prevent pipe buffer from blocking."""
    global container_output
    try:
        while True:
            line = proc.stdout.readline()
            if not line and proc.poll() is not None:
                break
            if line:
                text = line.rstrip()
                container_output.append(text)
                try:
                    log(f"Container output: {text}")
                except OSError:
                    # Keep draining stdout when the wrapper log path is refused
                    # or unavailable so a full pipe buffer cannot block the backend.
                    pass
    except Exception as e:
        try:
            log(f"Error draining output: {e}")
        except OSError:
            pass


def log(message):
    """Append to an owner-only regular log without following filesystem links."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
    # Avoid blocking on a pre-created FIFO. O_NONBLOCK has no effect on regular
    # files and remains set only for the short-lived descriptor below.
    descriptor = os.open(config.logfile, flags | os.O_NONBLOCK, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1
        ):
            raise PermissionError("Refusing unsafe webapp wrapper log")
        # Repair logs created by images that used the process umask (commonly
        # 0644) before writing any new backend output.
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            descriptor = -1
            stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}: {message}\n")
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def find_free_port():
    """Find a free TCP port on IPv4 loopback by briefly binding to port 0."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def check_port(port):
    """Check if something is listening on the given TCP port."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.2)
        result = sock.connect_ex(('127.0.0.1', port))
        sock.close()
        return result == 0
    except Exception:
        return False


def check_app_ready():
    """Check if the webapp is responding on its expected port.

    Checks the dynamic port first. If the container hasn't been updated to
    read NEURODESK_WEBAPP_PORT, it will still listen on its default port,
    so we fall back to checking that as well.
    """
    # Check dynamic port first (container supports NEURODESK_WEBAPP_PORT)
    if check_port(config.target_port):
        return True

    # Fallback: check the default port from the recipe config.
    # This handles containers that haven't been rebuilt yet and still
    # use a hardcoded port. Once all containers are updated, this
    # fallback is never triggered.
    if config.default_port != config.target_port and check_port(config.default_port):
        log(f"App listening on default port {config.default_port} instead of "
            f"dynamic port {config.target_port} — container likely needs rebuild "
            f"to support NEURODESK_WEBAPP_PORT")
        config.target_port = config.default_port
        for i, (prefix, _port) in enumerate(config.routes):
            if prefix == f"/{config.app_name}":
                config.routes[i] = (prefix, config.default_port)
                break
        return True

    return False


def build_path_rewrite_map(path_rewrites, base_path):
    """Build byte rewrite pairs for backend paths embedded in text responses."""
    rewrite_map = []
    base_bytes = base_path.encode('utf-8')

    for rewrite in path_rewrites or []:
        if isinstance(rewrite, str):
            if rewrite:
                rewrite_map.append((rewrite.encode('utf-8'), base_bytes))
            continue

        if not isinstance(rewrite, dict):
            continue

        source = rewrite.get("from")
        target = rewrite.get("to", "${base_path}")
        if not isinstance(source, str) or not source:
            continue
        if not isinstance(target, str):
            continue

        target = target.replace("${base_path}", base_path)
        target = target.replace("$base_path", base_path)
        rewrite_map.append((source.encode('utf-8'), target.encode('utf-8')))

    return rewrite_map


def apply_path_rewrites(data, rewrite_map):
    """Apply path rewrites without rewriting replacement text again."""
    if not rewrite_map:
        return data

    rewrite_map = sorted(rewrite_map, key=lambda item: len(item[0]), reverse=True)
    replacements = {old: new for old, new in rewrite_map}
    pattern = re.compile(b"|".join(re.escape(old) for old, _ in rewrite_map))
    return pattern.sub(lambda match: replacements[match.group(0)], data)


def mark_client_activity():
    """Update last-seen timestamp for browser activity."""
    global last_client_activity
    last_client_activity = time.time()


def begin_client_request():
    """Track in-flight client requests and activity."""
    global active_client_requests
    with shutdown_lock:
        active_client_requests += 1
    mark_client_activity()


def end_client_request():
    """Update request counters after handling a client request.

    Does NOT mark activity — only begin_client_request() does that.
    A response completing just means the proxy finished; the browser
    may already be gone (e.g. a long-poll returning after tab close).
    """
    global active_client_requests
    with shutdown_lock:
        active_client_requests = max(0, active_client_requests - 1)


def process_group_exists(pgid):
    """Check whether a process group still exists."""
    if pgid is None:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _find_session_pids(sid):
    """Find all PIDs belonging to the given session, excluding ourselves.

    When start_new_session=True is used, the child becomes the session
    leader (SID == PID).  All descendants inherit this SID even if they
    create their own process groups, so scanning by SID catches processes
    that escape the PGID-based kill.
    """
    pids = []
    my_pid = os.getpid()
    try:
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == my_pid:
                continue
            try:
                with open(f'/proc/{pid}/stat') as f:
                    stat_line = f.read()
                # Format: pid (comm) state ppid pgrp session ...
                # comm can contain spaces/parens, so find the LAST ')'.
                close_paren = stat_line.rindex(')')
                fields = stat_line[close_paren + 2:].split()
                # fields: 0=state, 1=ppid, 2=pgrp, 3=session
                proc_sid = int(fields[3])
                if proc_sid == sid:
                    pids.append(pid)
            except (FileNotFoundError, ValueError, PermissionError, IndexError):
                continue
    except FileNotFoundError:
        pass
    return pids


def _kill_orphan_processes(sid):
    """Kill any descendant processes that escaped the PGID-based kill.

    This handles the case where Apptainer/Singularity child processes
    (e.g. rserver forks, fuse handlers) create their own process groups
    and survive os.killpg().  We find them by session ID and SIGKILL them.
    """
    if sid is None:
        return

    remaining = _find_session_pids(sid)
    if not remaining:
        return

    log(f"Found {len(remaining)} orphan process(es) in session {sid}: {remaining}")
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
            log(f"Killed orphan PID {pid}")
        except (ProcessLookupError, PermissionError):
            pass

    # Give the kernel a moment to reap the killed processes
    time.sleep(0.5)

    # Check if any survived even SIGKILL (e.g. stuck in uninterruptible I/O)
    still_alive = _find_session_pids(sid)
    if still_alive:
        log(f"Warning: {len(still_alive)} process(es) survived SIGKILL: {still_alive}")


def _kill_processes_on_port(port):
    """Kill any process still listening on the target port.

    Safety net for processes that escaped both the PGID and SID kills
    (e.g. Apptainer child that called setsid()).  Parses /proc/net/tcp
    to find socket inodes bound to the port, then matches them against
    /proc/*/fd to identify owning PIDs.
    """
    if port is None:
        return

    hex_port = f'{port:04X}'
    target_inodes = set()
    try:
        with open('/proc/net/tcp') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 10:
                    continue
                # local_address format: hex_ip:hex_port
                local_addr = parts[1]
                if local_addr.endswith(f':{hex_port}'):
                    inode = parts[9]
                    if inode != '0':
                        target_inodes.add(inode)
    except (FileNotFoundError, PermissionError):
        return

    if not target_inodes:
        return

    my_pid = os.getpid()
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        try:
            fd_dir = f'/proc/{pid}/fd'
            for fd in os.listdir(fd_dir):
                try:
                    link = os.readlink(f'{fd_dir}/{fd}')
                    if link.startswith('socket:['):
                        inode = link[8:-1]
                        if inode in target_inodes:
                            log(f"Killing PID {pid} still bound to port {port}")
                            os.kill(pid, signal.SIGKILL)
                            break
                except (FileNotFoundError, PermissionError):
                    continue
        except (FileNotFoundError, PermissionError):
            continue


def stop_container_processes():
    """Stop the started container/app process group and all descendants."""
    global container_process, container_pgid

    pgid = container_pgid
    if pgid is None and container_process is not None:
        try:
            pgid = os.getpgid(container_process.pid)
        except (ProcessLookupError, PermissionError):
            pgid = None

    if pgid is None or not process_group_exists(pgid):
        container_pgid = None
        # Process group gone, but children may have escaped to their own group
        _kill_processes_on_port(config.target_port)
        return

    # SID == PGID for the session leader (start_new_session=True)
    sid = pgid

    log(f"Stopping process group {pgid} for {config.app_name}")

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        container_pgid = None
        _kill_orphan_processes(sid)
        _kill_processes_on_port(config.target_port)
        return

    deadline = time.time() + config.stop_timeout
    while time.time() < deadline:
        if not process_group_exists(pgid):
            container_pgid = None
            _kill_orphan_processes(sid)
            _kill_processes_on_port(config.target_port)
            return
        time.sleep(0.2)

    log(f"Process group {pgid} did not exit after {config.stop_timeout}s; sending SIGKILL")
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    container_pgid = None

    # Wait briefly for SIGKILL to take effect before scanning for orphans
    time.sleep(0.5)
    _kill_orphan_processes(sid)
    _kill_processes_on_port(config.target_port)


def reset_container_runtime_state(clear_error=True):
    """Reset runtime state after stopping or before restarting the backend."""
    global container_ready, container_error, container_process, container_output, startup_start_time
    container_ready = False
    container_process = None
    container_output = []
    startup_start_time = None
    if clear_error:
        container_error = None


def ensure_container_starting(reason="request"):
    """Start the backend container if it is not already ready/starting."""
    global container_start_thread

    with shutdown_lock:
        if shutdown_event.is_set():
            return
        if container_ready:
            return
        if container_start_thread is not None and container_start_thread.is_alive():
            return

        # Clear previous errors for fresh restart attempts.
        reset_container_runtime_state(clear_error=True)
        container_start_thread = threading.Thread(target=start_container, daemon=True)
        container_start_thread.start()
        log(f"Starting backend launch thread ({reason})")


def _close_backend_connections():
    """Close all pooled TCP connections to the backend.

    httpx's pool only reaps expired connections when a new request arrives.
    When the user closes all tabs and no requests follow, idle connections
    linger until the OS times them out.  Swapping the client forces an
    immediate close so that TCP sessions don't outlive the backend process.
    """
    global _http_client
    old_client = _http_client
    _http_client = _create_http_client()
    old_client.close()


def stop_backend_for_idle(idle_for):
    """Stop only the backend app after inactivity, keeping wrapper alive."""
    with shutdown_lock:
        backend_running = process_group_exists(container_pgid)
        was_ready = container_ready

    if not backend_running and not was_ready:
        return

    log(f"Idle timeout reached after {idle_for:.1f}s; stopping backend and waiting for next launch")
    stop_container_processes()
    with shutdown_lock:
        reset_container_runtime_state(clear_error=True)
        mark_client_activity()
    _close_backend_connections()


def initiate_shutdown(reason):
    """Stop container processes and exit the wrapper server."""
    global httpd_server

    if shutdown_event.is_set():
        return

    with shutdown_lock:
        if shutdown_event.is_set():
            return
        shutdown_event.set()

    log(f"Initiating wrapper shutdown: {reason}")
    stop_container_processes()

    if httpd_server is not None:
        threading.Thread(target=httpd_server.shutdown, daemon=True).start()


def monitor_idle_timeout():
    """Stop backend processes when the browser is gone and requests stop."""
    if config.idle_timeout <= 0:
        log("Idle timeout disabled (idle_timeout <= 0)")
        return

    log(
        f"Idle timeout enabled: {config.idle_timeout}s "
        f"(check interval: {config.idle_check_interval}s, heartbeat: {config.heartbeat_interval}s)"
    )

    while not shutdown_event.is_set():
        time.sleep(config.idle_check_interval)
        if shutdown_event.is_set():
            return

        with shutdown_lock:
            inflight = active_client_requests

        if inflight > 0:
            continue

        idle_for = time.time() - last_client_activity
        if idle_for >= config.idle_timeout:
            stop_backend_for_idle(idle_for)


def build_local_sif_command(local_sif, startup_command):
    """Build the apptainer exec argv for a local test SIF image."""
    startup_args = shlex.split(startup_command or "")
    if not startup_args:
        raise ValueError("startup_command must not be empty")
    return [
        "apptainer", "exec", "--writable-tmpfs",
        "-B", "/neurodesktop-storage:/neurodesktop-storage",
        "-B", "/home/jovyan:/home/jovyan",
        local_sif,
        *startup_args,
    ]


def start_container():
    """Start the webapp container in background."""
    global container_ready, container_error, container_process, container_pgid, startup_start_time

    startup_start_time = time.time()
    log(f"Starting {config.app_name} container...")

    try:
        # Dynamically allocate a free port so multiple webapps never conflict
        dynamic_port = find_free_port()
        log(f"Allocated dynamic port {dynamic_port} (default was {config.target_port})")

        # Update config to use the dynamic port
        config.target_port = dynamic_port
        for i, (prefix, _port) in enumerate(config.routes):
            if prefix == f"/{config.app_name}":
                config.routes[i] = (prefix, dynamic_port)
                break

        # Build environment with the dynamic port for the container
        env = os.environ.copy()
        env['NEURODESK_WEBAPP_PORT'] = str(dynamic_port)
        # APPTAINERENV_ prefix ensures the var passes through --cleanenv
        # (used by transparent-singularity when loading modules)
        env['APPTAINERENV_NEURODESK_WEBAPP_PORT'] = str(dynamic_port)

        # Check for local test image first (mounted via build_and_run.sh)
        local_sif = f"/opt/neurodesktop-test-webapps/{config.app_name}/{config.app_name}.sif"

        if os.path.exists(local_sif):
            log(f"Using local test image: {local_sif}")
            log(f"Startup command: {config.startup_command}")
            # Bind mount storage and home directories so apps can access user files
            cmd = build_local_sif_command(local_sif, config.startup_command)
            log(f"Full command: {cmd}")
        else:
            log("Using CVMFS module system")
            # Build module spec with version if available
            module_spec = f"{config.module}/{config.version}" if config.version else config.module
            log(f"Loading module: {module_spec}")
            # Create a shell script to handle module loading
            cmd = [
                "bash", "-c",
                f"""
                source /usr/share/module.sh 2>/dev/null
                source /opt/neurodesktop/environment_variables.sh 2>/dev/null
                export neurodesk_singularity_opts=" --writable-tmpfs "
                ml {module_spec} 2>/dev/null
                {config.startup_command}
                """
            ]

        container_process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            start_new_session=True,
        )
        container_pgid = os.getpgid(container_process.pid)
        log(f"Started process PID {container_process.pid} (PGID {container_pgid})")

        # Start a thread to drain output and prevent pipe buffer from blocking
        output_thread = threading.Thread(
            target=drain_process_output,
            args=(container_process,),
            daemon=True
        )
        output_thread.start()

        # Wait for container to be ready (with timeout)
        start_time = time.time()

        while time.time() - start_time < config.startup_timeout:
            # Check if app is ready FIRST (rserver may fork and parent exits)
            if check_app_ready():
                container_ready = True
                elapsed = time.time() - startup_start_time
                log(f"{config.app_name} is ready! Startup took {elapsed:.1f}s")
                return

            poll_result = container_process.poll()
            if poll_result is not None:
                # Process exited - but check multiple times if app is ready
                # (some apps like rserver fork and the parent exits immediately)
                log(f"Process exited with code: {poll_result}, checking if app started anyway...")
                retry_delays = [0.2, 0.2, 0.5, 0.5, 1, 1, 1, 2, 2, 2]
                for retry, delay in enumerate(retry_delays):
                    time.sleep(delay)
                    if check_app_ready():
                        container_ready = True
                        elapsed = time.time() - startup_start_time
                        log(f"{config.app_name} is ready! (process exited but app responding) Startup took {elapsed:.1f}s")
                        return
                    log(f"Retry {retry + 1}/{len(retry_delays)}: app not ready yet")
                # Process exited and app not ready after retries - get collected output
                output = "\n".join(container_output) if container_output else "(no output)"
                container_error = f"Container exited unexpectedly: {output}"
                log(container_error)
                return

            time.sleep(0.3)

        container_error = f"Timeout waiting for {config.app_name} to start"
        log(container_error)

    except Exception as e:
        container_error = str(e)
        log(f"Error starting container: {e}")


def render_splash_template():
    """Render the splash page template with app-specific values."""
    safe_name = html.escape(str(config.app_name), quote=True)
    safe_title = html.escape(str(config.title), quote=True)
    safe_description = html.escape(str(config.description or f"Loading {config.title}..."), quote=True)
    safe_status_endpoint = html.escape(str(config.status_endpoint), quote=True)
    try:
        with open(SPLASH_TEMPLATE_PATH) as f:
            template = Template(f.read())

        return template.safe_substitute(
            app_name=safe_name,
            app_title=safe_title,
            app_description=safe_description,
            status_endpoint=safe_status_endpoint,
        ).encode('utf-8')
    except FileNotFoundError:
        # Fallback if template is missing
        return f"""<!DOCTYPE html>
<html><head><title>Loading {safe_title}...</title></head>
<body style="font-family: sans-serif; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; background: #1a1a2e; color: white;">
<div style="text-align: center;">
<h1>{safe_title}</h1>
<p>Loading...</p>
<script>setTimeout(() => location.reload(), 3000)</script>
</div></body></html>""".encode()


def _js_single_quoted(value):
    """Encode a string as a safe JS single-quoted literal immune to </script> breakout."""
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return f"'{escaped}'"


class WebappHandler(http.server.BaseHTTPRequestHandler):
    """HTTP handler that serves splash page or proxies to webapp."""

    # Use buffered writes (default 8 KB) so small chunk-framing writes are
    # coalesced before hitting the Unix socket.  This reduces syscalls and
    # Tornado event-loop wakeups.  handle_one_request() calls wfile.flush()
    # after every response, so no data is left stuck in the buffer.
    wbufsize = -1

    def log_message(self, format, *args):
        """Override to log to file instead of stderr."""
        log(f"HTTP: {format % args}")

    def do_GET(self):
        self._handle_request("GET")

    def do_POST(self):
        self._handle_request("POST")

    def do_PUT(self):
        self._handle_request("PUT")

    def do_PATCH(self):
        self._handle_request("PATCH")

    def do_DELETE(self):
        self._handle_request("DELETE")

    def do_HEAD(self):
        self._handle_request("HEAD")

    def do_OPTIONS(self):
        self._handle_request("OPTIONS")

    def _is_status_endpoint(self):
        """Check if request targets the wrapper status/heartbeat endpoint."""
        parsed_path = urllib.parse.urlparse(self.path).path
        return parsed_path.endswith(f"/{config.status_endpoint}")

    def _is_close_beacon(self):
        """Check if this is a tab-close beacon (?closing=1 on status endpoint)."""
        query = urllib.parse.urlparse(self.path).query
        return "closing=1" in query

    def _handle_request(self, method):
        # Close beacons must NOT reset the idle timer — otherwise every tab
        # close extends the backend lifetime by a full idle_timeout period.
        # They also cannot safely trigger immediate shutdown: browsers fire
        # pagehide/beforeunload during reloads and some app-driven navigation.
        if self._is_status_endpoint() and method == "POST" and self._is_close_beacon():
            self._send_status(method, is_close=True)
            return

        begin_client_request()

        try:
            # Status endpoint for splash page polling / browser heartbeat
            if self._is_status_endpoint():
                self._send_status(method)
                return

            # Ensure backend is running when a user is actively opening the app.
            if not container_ready:
                ensure_container_starting("incoming web request")

            # If container is ready, proxy all requests
            if container_ready:
                self._proxy_request(method)
                return

            # Otherwise serve splash page for GET requests to root-ish paths
            if method == "GET" and self._is_root_path():
                self._serve_splash()
                return

            # For other requests while loading, return 503
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "5")
            self.end_headers()
            self.wfile.write(json.dumps({
                "error": f"{config.title} is still starting up",
                "status": "loading"
            }).encode())
        finally:
            end_client_request()

    def _get_normalized_path(self):
        """
        Normalize the request path by stripping JupyterHub prefix if present.

        On JupyterHub, paths come through as /user/<username>/<app>/...
        We need to strip the /user/<username>/ prefix to get /<app>/...

        On localhost, paths are already /<app>/... so no change needed.
        """
        # Parse to handle any query strings
        parsed_path = urllib.parse.urlparse(self.path).path

        # Look for the app name in the path and extract from there
        app_marker = f"/{config.app_name}"
        idx = parsed_path.find(app_marker)
        if idx != -1:
            # Found app name - return path starting from there
            return parsed_path[idx:]

        # No app name found - return path as-is (handles / and empty paths)
        return parsed_path

    def _is_root_path(self):
        """Check if path is a root-like path for the app."""
        path = self._get_normalized_path().rstrip("/")
        return path == "" or path == "/" or path == f"/{config.app_name}"

    def _is_main_app_html(self):
        """Check if this is a request for the main app HTML page."""
        path = self._get_normalized_path().rstrip("/")
        return path == f"/{config.app_name}" or path == f"/{config.app_name}/index.html"

    def _get_base_path(self):
        """
        Get the full base path for the app, including any JupyterHub prefix.

        On JupyterHub: /user/<username>/<app_name>/
        On localhost: /<app_name>/

        Returns the path ending with a trailing slash.
        """
        parsed_path = urllib.parse.urlparse(self.path).path
        app_marker = f"/{config.app_name}"
        idx = parsed_path.find(app_marker)
        if idx != -1:
            # Return everything up to and including the app name, plus trailing slash
            return parsed_path[:idx + len(app_marker)] + "/"
        # Fallback to just the app name
        return f"/{config.app_name}/"

    def _rewrite_location(self, location, target_port):
        """Rewrite Location header to go through proxy instead of direct port access."""
        if not location:
            return location

        base_path = self._get_base_path()
        base_path_no_slash = base_path.rstrip("/")

        # Rewrite http://localhost:PORT/path to base_path + path
        pattern = rf"^https?://(?:localhost|127\.0\.0\.1):{target_port}(/.*)?$"
        match = re.match(pattern, location)
        if match:
            path = match.group(1) or "/"
            return f"{base_path_no_slash}{path}"

        parsed_location = urllib.parse.urlparse(location)
        if parsed_location.scheme or parsed_location.netloc:
            return location

        if location.startswith("/"):
            return f"{base_path_no_slash}{location}"

        if location.startswith("?") or location.startswith("#"):
            return location

        return urllib.parse.urljoin(base_path, location)

    def _send_status(self, method, is_close=False):
        """Send current status as JSON (GET) or heartbeat ack (POST)."""
        if method == "POST":
            self.send_response(204)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if is_close:
                log("Close beacon received; backend will stop after normal idle timeout")
            return

        elapsed = time.time() - startup_start_time if startup_start_time else 0

        status = {
            "ready": container_ready,
            "error": container_error,
            "elapsed_seconds": round(elapsed, 1)
        }

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(json.dumps(status).encode())

    def _serve_splash(self):
        """Serve the splash page."""
        content = render_splash_template()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", len(content))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _write_chunk(self, data):
        """Write one HTTP chunked-encoding frame."""
        if data:
            self.wfile.write(f"{len(data):x}\r\n".encode())
            self.wfile.write(data)
            self.wfile.write(b"\r\n")

    def _end_chunked(self):
        """Terminate chunked transfer encoding."""
        self.wfile.write(b"0\r\n\r\n")

    def _build_inject_script(self, base_path):
        """Build the <base href> + heartbeat JS to inject after <head>."""
        # The base href fixes relative URL resolution (assets, etc.)
        # Since we can't patch location.pathname, we strip the base path from
        # the URL entirely. The app works during the session, but refresh on
        # sub-pages will redirect to JupyterLab (the server doesn't know the context).
        # This is a limitation of apps not built with proper base path support.
        safe_base_href = html.escape(base_path, quote=True)
        js_base_path = _js_single_quoted(base_path.rstrip("/"))
        js_status_suffix = _js_single_quoted(f"/{config.status_endpoint}")
        inject_script = f'''<base href="{safe_base_href}">
<script>
(function() {{
  var basePath = {js_base_path};
  var statusUrl = basePath + {js_status_suffix};
  var heartbeatIntervalMs = {config.heartbeat_interval * 1000};
  var origReplace = History.prototype.replaceState;

  // Strip base path from current URL so router sees correct path
  // This must happen BEFORE React/Vue/etc initializes
  var currentPath = window.location.pathname;
  var newPath = currentPath;
  if (currentPath === basePath || currentPath === basePath + '/') {{
    newPath = '/';
  }} else if (currentPath.startsWith(basePath + '/')) {{
    newPath = currentPath.substring(basePath.length);
  }}
  if (newPath !== currentPath) {{
    origReplace.call(history, history.state, '', newPath + window.location.search + window.location.hash);
  }}

  // Keep wrapper/container alive while tab is open.
  function sendHeartbeat() {{
    fetch(statusUrl, {{
      method: 'POST',
      keepalive: true,
      credentials: 'same-origin'
    }}).catch(function() {{}});
  }}

  var heartbeatTimer = setInterval(sendHeartbeat, heartbeatIntervalMs);
  sendHeartbeat();

  // Pause heartbeats when tab is hidden to reduce traffic
  document.addEventListener('visibilitychange', function() {{
    if (document.hidden) {{
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }} else {{
      if (!heartbeatTimer) {{
        sendHeartbeat();
        heartbeatTimer = setInterval(sendHeartbeat, heartbeatIntervalMs);
      }}
    }}
  }});

  function notifyClose() {{
    if (heartbeatTimer) {{
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }}
    if (navigator.sendBeacon) {{
      navigator.sendBeacon(statusUrl + '?closing=1', '');
    }} else {{
      fetch(statusUrl + '?closing=1', {{
        method: 'POST',
        keepalive: true,
        credentials: 'same-origin'
      }}).catch(function() {{}});
    }}
  }}

  window.addEventListener('pagehide', notifyClose);
  window.addEventListener('beforeunload', notifyClose);
}})();
</script>'''
        return inject_script.encode('utf-8')

    def _build_heartbeat_only_script(self, base_path):
        """Build a heartbeat + close-beacon script WITHOUT base href or replaceState.

        This is safe to inject into ALL apps (including RStudio) because it
        only adds fetch()-based heartbeats — it never touches the DOM, URLs,
        or History API.  Used for compressed HTML responses where the full
        injection (base href + replaceState) would break apps.
        """
        js_status_url = _js_single_quoted(f"{base_path.rstrip('/')}/{config.status_endpoint}")
        inject_script = f'''<script>
(function() {{
  var statusUrl = {js_status_url};
  var heartbeatIntervalMs = {config.heartbeat_interval * 1000};

  function sendHeartbeat() {{
    fetch(statusUrl, {{
      method: 'POST',
      keepalive: true,
      credentials: 'same-origin'
    }}).catch(function() {{}});
  }}

  var heartbeatTimer = setInterval(sendHeartbeat, heartbeatIntervalMs);
  sendHeartbeat();

  document.addEventListener('visibilitychange', function() {{
    if (document.hidden) {{
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }} else {{
      if (!heartbeatTimer) {{
        sendHeartbeat();
        heartbeatTimer = setInterval(sendHeartbeat, heartbeatIntervalMs);
      }}
    }}
  }});

  function notifyClose() {{
    if (heartbeatTimer) {{
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }}
    if (navigator.sendBeacon) {{
      navigator.sendBeacon(statusUrl + '?closing=1', '');
    }} else {{
      fetch(statusUrl + '?closing=1', {{
        method: 'POST',
        keepalive: true,
        credentials: 'same-origin'
      }}).catch(function() {{}});
    }}
  }}

  window.addEventListener('pagehide', notifyClose);
  window.addEventListener('beforeunload', notifyClose);
}})();
</script>'''
        return inject_script.encode('utf-8')

    def _send_response_headers(self, response, target_port, omit_content_length=False,
                               omit_content_encoding=False):
        """Send HTTP status and headers from upstream httpx response."""
        self.send_response(response.status_code)
        skip = {"transfer-encoding", "connection"}
        if omit_content_length:
            skip.add("content-length")
        if omit_content_encoding:
            skip.add("content-encoding")
        for header, value in response.headers.multi_items():
            if header.lower() not in skip:
                if header.lower() == "location":
                    value = self._rewrite_location(value, target_port)
                self.send_header(header, value)

    def _send_streamed_response(self, response, target_port):
        """Stream binary/non-rewritable response with large chunks.

        Uses iter_raw() to preserve the original bytes (including any
        Content-Encoding like gzip) so the forwarded Content-Encoding
        header stays correct for the browser.
        """
        self._send_response_headers(response, target_port)
        self.end_headers()
        for chunk in response.iter_raw(STREAM_CHUNK_SIZE):
            self.wfile.write(chunk)

    def _send_streamed_text_response(self, response, target_port, is_main_html):
        """Stream text response with path rewriting and optional script injection.

        Uses a sliding-window overlap buffer so that rewrite patterns spanning
        chunk boundaries are still matched correctly.

        For main HTML pages from compressed backends (gzip/br), or when an app
        sets ``"rewrite_location": false`` in ``webapps.json``, we inject a
        heartbeat-only script (no base-href or replaceState — those break apps
        like RStudio that read window.location, and cause reloads of
        base-path-aware apps to navigate to JupyterLab). Compressed responses
        are decompressed via iter_bytes() first. For uncompressed main HTML
        with ``rewrite_location`` enabled (the default), we inject the full
        script (base-href + replaceState + heartbeat) using iter_raw(),
        preserving the behavior that apps like dicompare depend on.
        """
        base_path = self._get_base_path()
        is_compressed = bool(response.headers.get("content-encoding"))

        # Build rewrite map: list of (old_bytes, new_bytes) tuples
        rewrite_map = build_path_rewrite_map(config.path_rewrites, base_path)

        # Overlap buffer size: max pattern length - 1 to catch boundary crossings
        max_pattern_len = max((len(old) for old, _ in rewrite_map), default=0)
        overlap_size = max(max_pattern_len - 1, 0)

        # For compressed main HTML: decompress (iter_bytes) so we can find
        # <head> and inject the heartbeat script.  Strip Content-Encoding
        # since we're sending decompressed bytes.
        # For everything else: iter_raw preserves original encoding.
        if is_main_html and is_compressed:
            omit_ce = True
            chunk_iter = response.iter_bytes(STREAM_CHUNK_SIZE)
        else:
            omit_ce = False
            chunk_iter = response.iter_raw(STREAM_CHUNK_SIZE)

        self._send_response_headers(response, target_port,
                                    omit_content_length=True,
                                    omit_content_encoding=omit_ce)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def rewrite(data):
            return apply_path_rewrites(data, rewrite_map)

        def stream_with_overlap(iterator):
            """Stream chunks with overlap rewriting."""
            overlap = b""
            for chunk in iterator:
                data = overlap + chunk
                if overlap_size > 0 and len(data) > overlap_size:
                    to_send = data[:-overlap_size]
                    overlap = data[-overlap_size:]
                elif overlap_size > 0:
                    overlap = data
                    continue
                else:
                    to_send = data
                    overlap = b""
                self._write_chunk(rewrite(to_send))
            if overlap:
                self._write_chunk(rewrite(overlap))

        if is_main_html:
            # Buffer initial data to find <head> and inject script
            head_buffer = b""
            HEAD_BUFFER_LIMIT = 4096
            for chunk in chunk_iter:
                head_buffer += chunk
                if b'<head>' in head_buffer or b'<HEAD>' in head_buffer:
                    break
                if len(head_buffer) >= HEAD_BUFFER_LIMIT:
                    break

            # Choose injection: full script (base-href + replaceState + heartbeat)
            # for uncompressed content unless the app opts out via
            # rewrite_location=False; heartbeat-only for compressed content or
            # base-path-aware apps (replaceState breaks apps like RStudio and
            # redirects reloads to JupyterLab).
            head_buffer = rewrite(head_buffer)
            rewrite_location = getattr(config, "rewrite_location", True)
            if is_compressed or not rewrite_location:
                inject_bytes = self._build_heartbeat_only_script(base_path)
            else:
                inject_bytes = self._build_inject_script(base_path)
            if b'<head>' in head_buffer:
                head_buffer = head_buffer.replace(b'<head>', b'<head>' + inject_bytes, 1)
            elif b'<HEAD>' in head_buffer:
                head_buffer = head_buffer.replace(b'<HEAD>', b'<HEAD>' + inject_bytes, 1)

            self._write_chunk(head_buffer)

            # Stream remainder with overlap rewriting
            stream_with_overlap(chunk_iter)
        else:
            # Non-HTML text (JS/CSS): stream with overlap rewriting
            stream_with_overlap(chunk_iter)

        self._end_chunked()

    def _resolve_proxy_target(self):
        """Resolve the current wrapper request to a backend path and port."""
        normalized_path = self._get_normalized_path()

        parsed_url = urllib.parse.urlparse(self.path)
        query_string = f"?{parsed_url.query}" if parsed_url.query else ""

        path = normalized_path
        target_port = config.target_port
        for prefix, port in config.routes:
            if normalized_path.startswith(prefix):
                path = normalized_path[len(prefix):] or "/"
                target_port = port
                break

        return path, query_string, target_port

    def _is_upgrade_request(self):
        """Return True for HTTP Upgrade requests such as WebSocket handshakes."""
        if self.command != "GET":
            return False
        upgrade = self.headers.get("Upgrade", "").strip().lower()
        connection_tokens = {
            token.strip().lower()
            for token in self.headers.get("Connection", "").split(",")
        }
        return upgrade == "websocket" and "upgrade" in connection_tokens

    def _proxy_upgrade_request(self, path, query_string, target_port):
        """Tunnel an HTTP Upgrade request to the backend.

        httpx intentionally handles request/response HTTP, not raw upgraded
        byte streams.  WebSocket apps such as jamovi need the wrapper to pass
        the initial 101 response and all following bytes through unchanged.
        """
        target_path = f"{path}{query_string}"
        if "\r" in target_path or "\n" in target_path:
            self.send_error(400, "Invalid request target")
            return
        try:
            with socket.create_connection(("127.0.0.1", target_port), timeout=10) as upstream:
                upstream.settimeout(None)
                self.close_connection = True

                request_lines = [
                    f"{self.command} {target_path} {self.request_version}",
                    f"Host: localhost:{target_port}",
                ]
                for header, value in self.headers.items():
                    if header.lower() in ("host", "content-length", "transfer-encoding"):
                        continue
                    if any(ch in header or ch in value for ch in ("\r", "\n")):
                        self.send_error(400, "Invalid header")
                        return
                    request_lines.append(f"{header}: {value}")
                request_lines.append("")
                request_lines.append("")
                upstream.sendall("\r\n".join(request_lines).encode("iso-8859-1"))
                self._tunnel_sockets(upstream)
        except OSError as e:
            log(f"Upgrade proxy error on port {target_port}: {e}")
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Backend upgrade unavailable")
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _tunnel_sockets(self, upstream):
        """Copy raw bytes between the client connection and backend socket."""
        sockets = [self.connection, upstream]

        while True:
            try:
                readable, _, _ = select.select(sockets, [], [], 60)
            except OSError:
                return

            if not readable:
                continue

            for source in readable:
                destination = upstream if source is self.connection else self.connection
                try:
                    data = source.recv(STREAM_CHUNK_SIZE)
                except (ConnectionResetError, OSError):
                    return

                if not data:
                    return

                try:
                    destination.sendall(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

    def _is_jamovi_config_request(self):
        return (
            config.app_name == "jamovi"
            and self._get_normalized_path() == f"/{config.app_name}/config.js"
        )

    def _build_jamovi_config_js(self):
        forwarded_host = self.headers.get("X-Forwarded-Host", "")
        candidate = (forwarded_host or self.headers.get("Host", "")).split(",")[0].strip()
        if not re.fullmatch(r"(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::[0-9]{1,5})?", candidate):
            candidate = self.headers.get("Host", "").split(",")[0].strip()
            if not re.fullmatch(r"(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::[0-9]{1,5})?", candidate):
                candidate = ""
        browser_host = candidate
        base = f"{browser_host}{self._get_base_path().rstrip('/')}"
        roots = [base, f"{base}/analyses", f"{base}/results"]
        payload = json.dumps(
            {"client": {"roots": roots}},
            separators=(",", ":"),
        )
        return f"window.config = {payload}".encode()

    def _send_jamovi_config_response(self, response, target_port):
        content = self._build_jamovi_config_js()
        self._send_response_headers(
            response,
            target_port,
            omit_content_length=True,
            omit_content_encoding=True,
        )
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _iter_request_body(self, content_length):
        """Yield exactly ``content_length`` request bytes in bounded chunks."""
        remaining = content_length
        while remaining:
            chunk = self.rfile.read(min(STREAM_CHUNK_SIZE, remaining))
            if not chunk:
                raise ConnectionError(
                    f"Client request body ended with {remaining} bytes remaining"
                )
            remaining -= len(chunk)
            yield chunk

    def _proxy_request(self, method):
        """Proxy request to the actual webapp server."""
        target_port = config.target_port
        try:
            path, query_string, target_port = self._resolve_proxy_target()
            is_main_html = self._is_main_app_html()

            if self._is_upgrade_request():
                self._proxy_upgrade_request(path, query_string, target_port)
                return

            # Connect explicitly to IPv4 127.0.0.1 (preventing IPv6 [::1] hijacking)
            # while keeping Host: localhost:<port> for backends that check Host.
            target_url = f"http://127.0.0.1:{target_port}{path}{query_string}"

            # Stream request bodies to the backend instead of buffering the
            # complete upload in the wrapper process.
            if hasattr(self.headers, "get_all"):
                content_length_headers = self.headers.get_all("Content-Length") or []
            else:
                single_cl = self.headers.get("Content-Length")
                content_length_headers = [single_cl] if single_cl is not None else []
            if len(set(str(v).strip() for v in content_length_headers)) > 1:
                raise ValueError("Conflicting Content-Length headers")
            content_length_header = content_length_headers[0] if content_length_headers else None
            content_length = None
            body = None
            if content_length_header is not None:
                content_length = int(content_length_header)
                if content_length < 0:
                    raise ValueError("Content-Length must not be negative")
                body = self._iter_request_body(content_length)

            # Copy relevant headers (preserve duplicates like Cookie) and strip hop-by-hop headers.
            hop_by_hop = (
                "host",
                "content-length",
                "transfer-encoding",
                "proxy-connection",
                "t" + "e",
                "trailer",
            )
            proxy_headers = [
                (h, v) for h, v in self.headers.items()
                if h.lower() not in hop_by_hop
            ]
            proxy_headers.append(("Host", f"localhost:{target_port}"))
            if content_length is not None:
                # An iterable request body would otherwise make httpx use
                # chunked transfer encoding. Preserve the browser's validated
                # length so backends that require fixed-length uploads work.
                proxy_headers.append(("Content-Length", str(content_length)))

            # As a transparent proxy we must only forward the browser's cookies
            # (already in proxy_headers), not cookies httpx accumulated from
            # previous backend responses.  Clear the jar before each request.
            _http_client.cookies.clear()

            # httpx returns 3xx directly (no exception), simplifying redirect handling
            with _http_client.stream(method, target_url, headers=proxy_headers, content=body) as response:
                content_type = response.headers.get("content-type", "")

                # Determine what processing is needed:
                # - Path rewriting: for text responses that may contain hard-coded paths
                # - Base href injection: for main HTML page
                needs_path_rewrite = (
                    config.path_rewrites and
                    any(ct in content_type for ct in ["text/html", "text/javascript", "application/javascript", "text/css"])
                )
                needs_base_href = is_main_html and "text/html" in content_type

                if self._is_jamovi_config_request() and response.status_code == 200:
                    self._send_jamovi_config_response(response, target_port)
                elif needs_path_rewrite or needs_base_href:
                    self._send_streamed_text_response(response, target_port, needs_base_href)
                else:
                    self._send_streamed_response(response, target_port)

        except httpx.ConnectError:
            log(f"Cannot connect to backend on port {target_port}")
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Backend unavailable")
            except (BrokenPipeError, ConnectionResetError):
                pass
        except (BrokenPipeError, ConnectionResetError):
            log("Client disconnected during proxying")
        except Exception as e:
            log(f"Proxy error: {e}")
            try:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(f"Proxy error: {e}".encode())
            except (BrokenPipeError, ConnectionResetError):
                log("Client disconnected before error response could be sent")


def signal_handler(_sig, _frame):
    """Handle shutdown signals."""
    initiate_shutdown("received shutdown signal")


def main():
    global config, httpd_server, last_client_activity

    if len(sys.argv) != 2:
        print("Usage: webapp_wrapper.py <app_name>")
        print()
        print("Starts a wrapper server for the specified webapp.")
        print("Configuration is read from /opt/neurodesktop/webapps.json")
        sys.exit(1)

    app_name = sys.argv[1]

    try:
        config = WebappConfig(app_name)
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}")
        sys.exit(1)

    log("=" * 50)
    log(f"{config.title} Wrapper Server starting")
    log(f"  Socket: {config.socket_path}")
    log(f"  Target port: {config.target_port}")
    log(f"  Start page: {config.start_page}")
    log(f"  Idle timeout: {config.idle_timeout}s")
    log(f"  Heartbeat interval: {config.heartbeat_interval}s")
    if config.idle_timeout > 0 and config.idle_timeout < config.heartbeat_interval:
        log(f"  WARNING: idle_timeout ({config.idle_timeout}s) < heartbeat_interval "
            f"({config.heartbeat_interval}s); backend may stop between heartbeats")

    # Set up signal handlers early
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Remove existing socket file if present (needed to bind)
    socket_path = config.socket_path
    if os.path.exists(socket_path):
        os.unlink(socket_path)

    # Create and bind to socket
    httpd = create_http_server(socket_path)
    httpd_server = httpd
    log(f"Bound to Unix socket: {socket_path}")
    last_client_activity = time.time()

    # Start backend immediately for first launch experience.
    ensure_container_starting("initial startup")

    idle_monitor_thread = threading.Thread(target=monitor_idle_timeout, daemon=True)
    idle_monitor_thread.start()

    # Serve requests
    log(f"Serving on Unix socket: {socket_path}")
    try:
        httpd.serve_forever()
    finally:
        shutdown_event.set()
        stop_container_processes()
        _http_client.close()
        httpd.server_close()
        try:
            if os.path.exists(socket_path):
                os.unlink(socket_path)
        except OSError as e:
            log(f"Failed to remove socket file {socket_path}: {e}")
        log("Wrapper server exited")


if __name__ == "__main__":
    main()
