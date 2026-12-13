"""Exercise a complete SciGent turn without provider credentials or internet access."""

import http.server
import json
import os
from pathlib import Path
import threading

from test_t3_ollama import run_turn, running_t3_rpc


class ResponsesEndpoint(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        message = {
            "type": "message",
            "id": "msg_local",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "CODEX_OK", "annotations": []}],
        }
        events = [
            {
                "type": "response.created",
                "response": {"id": "resp_local", "status": "in_progress", "output": []},
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**message, "status": "in_progress", "content": []},
            },
            {
                "type": "response.output_text.delta",
                "item_id": message["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": "CODEX_OK",
            },
            {"type": "response.output_item.done", "output_index": 0, "item": message},
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_local",
                    "status": "completed",
                    "output": [message],
                    "usage": {
                        "input_tokens": 42,
                        "output_tokens": 4,
                        "total_tokens": 46,
                    },
                },
            },
        ]
        data = "".join(
            f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_t3_codex_completes_a_turn_with_the_installed_launcher(tmp_path):
    from neurodesk_t3_code import supervisor

    codex = tmp_path / ".codex"
    codex.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (codex / "auth.json").write_text(
        json.dumps({"OPENAI_API_KEY": "sk-local-fixture-only"})
    )
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "CODEX_HOME": str(codex),
        "TMPDIR": str(scratch),
        "SHELL": "/bin/bash",
    }
    policy = supervisor.policy_from_environment(env)
    settings = policy.base_dir / "userdata/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"enableProviderUpdateChecks": False}))
    supervisor.prepare_startup_settings(policy)

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesEndpoint) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        env["OPENAI_BASE_URL"] = url
        defaults = Path("/opt/jovyan_defaults/.codex/config.toml").read_text()
        (codex / "config.toml").write_text(
            'model_provider = "local_test"\n'
            + defaults
            + '\n[model_providers.local_test]\nname = "Test"\nwire_api = "responses"\n'
            f'requires_openai_auth = true\nbase_url = "{url}"\n'
        )
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with running_t3_rpc(
                tmp_path, supervisor.server_environment(policy, env)
            ) as rpc:
                catalog = rpc.call(
                    "server.refreshProviders",
                    {"instanceId": "codex", "refreshModels": True},
                )
                codex_provider = next(
                    p for p in catalog["providers"] if p["instanceId"] == "codex"
                )
                assert codex_provider["status"] == "ready", codex_provider.get(
                    "message"
                )
                model = codex_provider["models"][0]["slug"]
                config = rpc.call("server.getConfig", {})
                mode = config["settings"]["defaultRuntimeMode"]
                assert mode == "auto-accept-edits"
                run_turn(rpc, tmp_path, "codex", model, "CODEX_OK", runtime_mode=mode)
        finally:
            server.shutdown()
            worker.join()
