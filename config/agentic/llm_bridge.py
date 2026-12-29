"""In-container loopback TCP-to-Unix-socket bridge and OpenCode runner."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading


def _pump(source, destination):
    try:
        while chunk := source.recv(65536):
            destination.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class UnixSocketBridge:
    """Forward local container loopback TCP connections to the mounted host proxy socket."""

    def __init__(self, unix_socket_path):
        self.unix_socket_path = str(unix_socket_path)
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(64)
        self.port = self._server.getsockname()[1]
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _accept_loop(self):
        while not self._closed.is_set():
            try:
                client, _ = self._server.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client):
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        target = self.unix_socket_path
        dir_fd = None
        try:
            if len(target.encode("utf-8")) >= 100 and Path("/proc/self/fd").is_dir():
                sock_path = Path(target)
                dir_fd = os.open(sock_path.parent, os.O_RDONLY | os.O_DIRECTORY)
                target = f"/proc/self/fd/{dir_fd}/{sock_path.name}"
            upstream.connect(target)
        except OSError:
            client.close()
            upstream.close()
            return
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        t1 = threading.Thread(target=_pump, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=_pump, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        client.close()
        upstream.close()

    def close(self):
        self._closed.set()
        try:
            self._server.close()
        except OSError:
            pass


def build_opencode_config(provider, model_id, port):
    return {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "share": "disabled",
        "small_model": f"{provider}/{model_id}",
        "providers": {
            provider: {
                "settings": {
                    "baseURL": f"http://127.0.0.1:{port}/v1",
                    "apiKey": "proxy-managed-key",
                },
                "models": {
                    model_id: {
                        "name": model_id,
                    }
                },
            }
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, help="Mounted Unix domain socket path")
    parser.add_argument("--provider", required=True, choices=("openai", "anthropic"))
    parser.add_argument("--model", required=True, help="Model ID with optional #variant suffix")
    parser.add_argument("--workspace", default="/workspace")
    parser.add_argument("--prepare-workspace", action="store_true")
    parser.add_argument("--command", nargs=argparse.REMAINDER, help="Optional probe command instead of opencode")
    args = parser.parse_args(argv)

    if args.prepare_workspace:
        subprocess.run(
            [sys.executable, "/control/validate.py", "--prepare-workspace", args.workspace],
            check=True,
        )

    model_id = args.model.split("#", 1)[0]
    bridge = UnixSocketBridge(args.socket).start()
    try:
        if args.command:
            cmd = args.command[1:] if args.command[0] == "--" else args.command
            env = {**os.environ, "AGENTIC_PROXY_URL": f"http://127.0.0.1:{bridge.port}"}
            completed = subprocess.run(cmd, env=env)
            return completed.returncode

        root = Path("/tmp/opencode")
        for sub in ("config", "data", "cache"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        config_path = root / "opencode.json"
        config_path.write_text(
            json.dumps(build_opencode_config(args.provider, model_id, bridge.port), indent=2) + "\n",
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "OPENCODE_CONFIG": str(config_path),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_CACHE_HOME": str(root / "cache"),
        }
        completed = subprocess.run(
            [
                "opencode", "run",
                "--standalone",
                "--auto",
                "--format", "json",
                "--title", "agentic",
                "--model", f"{args.provider}/{args.model}",
            ],
            cwd=args.workspace,
            env=env,
        )
        return completed.returncode
    finally:
        bridge.close()


if __name__ == "__main__":
    raise SystemExit(main())
