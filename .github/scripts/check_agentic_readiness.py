"""Check ephemeral API-key Codex auth on the runner and daemon without model requests."""

import hashlib
import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import tempfile


spec = importlib.util.spec_from_file_location("worker", Path(__file__).with_name("agentic_worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def check_auth_directory(auth):
    configured_auth = auth
    try:
        auth = auth.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(
            f"Ephemeral Codex auth directory does not exist: {configured_auth}"
        ) from None
    for path in (auth, auth / "auth.json"):
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            raise ValueError(f"Codex auth path is missing: {path}") from None
        if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
            raise ValueError("Codex directory and auth.json must be private to the runner user")
        if path != auth and not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Codex auth.json must be a regular file")
    if not worker.token_values(auth):
        raise ValueError("Codex auth.json must contain a usable OpenAI API key")
    return auth


def check_api_key_ready(api_key, *, temp_root=None):
    key = worker.validate_api_key(api_key)
    with tempfile.TemporaryDirectory(prefix="neurodesktop-readiness-", dir=temp_root) as temporary:
        auth = Path(temporary)
        worker.write_api_key_auth(auth, key)
        auth = check_auth_directory(auth)
        # Compare hashes and verify Codex accepts the file in API-key mode
        # without printing credentials or accessing the network.
        expected = hashlib.sha256((auth / "auth.json").read_bytes()).hexdigest()
        probe = (
            "import hashlib, subprocess, sys; "
            "digest = hashlib.sha256(open('/codex/auth.json', 'rb').read()).hexdigest(); "
            "status = subprocess.run("
            "['codex', '-c', 'cli_auth_credentials_store=\"file\"', "
            "'-c', 'forced_login_method=\"api\"', 'login', 'status'], "
            "capture_output=True, text=True); "
            "ok = status.returncode == 0 and 'API key configured' in (status.stdout + status.stderr); "
            "print(digest if ok else f'codex-status-failed:{status.returncode}'); "
            "sys.exit(0 if ok else 1)"
        )
        result = subprocess.run([
            "docker", "run", "--rm", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
            "--tmpfs", "/tmp:rw,nosuid,size=64m,mode=1777",
            "--env", "HOME=/tmp/home",
            "--env", "CODEX_HOME=/codex",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--mount", f"type=bind,src={auth},dst=/codex,readonly",
            worker.IMAGE, "sh", "-c", 'mkdir -p "$HOME"; exec python -c "$1"', "sh", probe,
        ], capture_output=True, text=True, timeout=30)
        if result.returncode or result.stdout.strip() != expected:
            raise ValueError(
                "Runner and Docker daemon could not verify the ephemeral OpenAI API key setup"
            )


def main():
    api_key = os.environ.pop("OPENAI_API_KEY", "")
    check_api_key_ready(api_key, temp_root=os.environ.get("RUNNER_TEMP"))
    print("OpenAI API key setup passed. Live model access still requires a model run.")


if __name__ == "__main__":
    main()
