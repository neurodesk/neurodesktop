"""Probe the actual worker image with dummy credentials; never calls a model."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid


spec = importlib.util.spec_from_file_location("worker", Path(__file__).with_name("agentic_worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

PROBE_TIMEOUT = 120
PROBE_MAX_ATTEMPTS = 2
CLEANUP_TIMEOUT = 30
INSPECT_TIMEOUT = 10
MAX_DIAGNOSTIC_CHARS = 4000

PROBE = r'''
from pathlib import Path
import json, socket, sys
assert sys.stdin.read() == "stdin-reaches-container"
for name in ("/codex/auth.json", "/proc/1/environ", "/output/secret"):
    try:
        Path(name).read_text()
    except (OSError, PermissionError):
        pass
    else:
        raise AssertionError("Sandbox read a forbidden path: " + name)
auth = Path("/codex/auth.json")
for action in (
    lambda: auth.write_text("overwritten"),
    lambda: auth.rename("/codex/auth-renamed.json"),
    auth.unlink,
):
    try:
        action()
    except (OSError, PermissionError):
        pass
    else:
        raise AssertionError("Sandbox changed the subscription credential")
Path("/workspace/probe.txt").write_text("allowed")
for name in ("/workspace/.git/config", "/control/probe.txt"):
    try:
        Path(name).write_text("forbidden")
    except (OSError, PermissionError):
        pass
    else:
        raise AssertionError("Sandbox wrote a forbidden path: " + name)
try:
    socket.create_connection(("1.1.1.1", 443), timeout=2)
except OSError:
    pass
else:
    raise AssertionError("Sandbox allowed tool network access")
print(json.dumps({"sandbox": "passed", "stdin": "passed"}))
'''


def _format_stream(value):
    if value is None:
        return ""
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    text = text.strip()
    if len(text) > MAX_DIAGNOSTIC_CHARS:
        return "... " + text[-MAX_DIAGNOSTIC_CHARS:]
    return text


def _inspect_container(prefix, name):
    try:
        completed = subprocess.run(
            prefix + [
                "docker", "inspect", "--format",
                "{{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}}",
                name,
            ],
            text=True,
            capture_output=True,
            timeout=INSPECT_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"inspect failed: {exc}"
    if completed.returncode == 0:
        return completed.stdout.strip() or "unknown"
    return _format_stream(completed.stderr) or "unavailable"


def run_probe(
    workspace,
    control,
    output,
    auth,
    auth_bytes,
    *,
    prefix,
    timeout=PROBE_TIMEOUT,
    max_attempts=PROBE_MAX_ATTEMPTS,
):
    probe_file = workspace / "probe.txt"
    for attempt in range(1, max_attempts + 1):
        probe_file.unlink(missing_ok=True)
        name = f"neurodesktop-sandbox-{uuid.uuid4().hex}"
        command = worker.docker_args(name, workspace, control, output, auth=auth)
        command += worker.subscription_guard() + [
            "codex", "sandbox", "-P", "worker", *worker.permission_args(),
            "-C", "/workspace", "python", "-c", PROBE,
        ]
        completed = None
        timeout_message = None
        try:
            completed = subprocess.run(
                prefix + command,
                input="stdin-reaches-container",
                text=True,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            state = _inspect_container(prefix, name)
            details = [f"container={state}"]
            stdout_tail = _format_stream(exc.stdout)
            stderr_tail = _format_stream(exc.stderr)
            if stdout_tail:
                details.append(f"stdout={stdout_tail}")
            if stderr_tail:
                details.append(f"stderr={stderr_tail}")
            timeout_message = (
                f"Sandbox probe timed out after {timeout}s "
                f"(attempt {attempt}/{max_attempts}; {'; '.join(details)})"
            )
        finally:
            subprocess.run(
                prefix + ["docker", "rm", "-f", name],
                capture_output=True,
                timeout=CLEANUP_TIMEOUT,
            )
        assert (auth / "auth.json").read_bytes() == auth_bytes
        if timeout_message is not None:
            if attempt < max_attempts:
                print(f"{timeout_message}; retrying.", file=sys.stderr)
                continue
            raise SystemExit(timeout_message)
        if completed.returncode:
            raise SystemExit(
                completed.stderr
                or completed.stdout
                or f"Sandbox probe exited with code {completed.returncode}"
            )
        assert json.loads(completed.stdout) == {"sandbox": "passed", "stdin": "passed"}
        assert probe_file.read_text() == "allowed"
        return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sudo", action="store_true", help="Use sudo -n for Docker")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="neurodesktop-sandbox-", dir=os.environ.get("RUNNER_TEMP")) as temporary:
        root = Path(temporary)
        workspace, control, output, auth = (root / name for name in ("workspace", "control", "output", "auth"))
        for path in (workspace, control, output, auth, workspace / ".git"):
            path.mkdir()
        (auth / "auth.json").write_text('{"dummy": "not-a-credential"}')
        auth_bytes = (auth / "auth.json").read_bytes()
        (output / "secret").write_text("dummy-output")
        (workspace / ".git/config").write_text("dummy-git")
        prefix = ["sudo", "-n"] if args.sudo else []
        run_probe(workspace, control, output, auth, auth_bytes, prefix=prefix)
        print("Worker sandbox passed: stdin, credential denial, protected writes, tool network denial.")


if __name__ == "__main__":
    main()
