"""Check OpenCode worker image and configured provider API key without calling an external API."""

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


spec = importlib.util.spec_from_file_location("worker", Path(__file__).with_name("agentic_worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

llm_proxy = worker.llm_proxy


def check_provider_ready(model_spec, api_key, *, temp_root=None, control_dir=None):
    provider, model = llm_proxy.parse_model_spec(model_spec)
    key = llm_proxy.validate_api_key(provider, api_key)
    expected_version = f"opencode v{worker.IMAGE.split('opencode-', 1)[1]}"
    source_control = control_dir or (Path(__file__).resolve().parents[2] / "config" / "agentic")
    with tempfile.TemporaryDirectory(prefix="neurodesktop-readiness-", dir=temp_root) as temporary:
        root = Path(temporary)
        proxy_dir = root / "proxy"
        control = root / "control"
        proxy_dir.mkdir(mode=0o700)
        control.mkdir()
        shutil.copyfile(source_control / "llm_bridge.py", control / "llm_bridge.py")
        probe = (
            "import http.client, os, subprocess, sys; "
            "from urllib.parse import urlparse; "
            "ver = subprocess.check_output(['opencode', '--version'], text=True).strip(); "
            "assert ver == sys.argv[1], ver; "
            "assert not any(k in os.environ for k in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY')); "
            "u = urlparse(os.environ['AGENTIC_PROXY_URL']); "
            "conn = http.client.HTTPConnection(u.hostname, u.port, timeout=5); "
            "conn.request('GET', '/v1/models'); "
            "resp = conn.getresponse(); resp.read(); conn.close(); "
            "assert resp.status == 403, resp.status; "
            "print(ver)"
        )
        with llm_proxy.HostLLMProxy(proxy_dir / "llm.sock", provider, key):
            result = subprocess.run([
                "docker", "run", "--rm", "--network=none", "--read-only",
                "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                "--tmpfs", "/tmp:rw,nosuid,size=64m,mode=1777",
                "--env", "HOME=/tmp/home",
                "--user", f"{os.getuid()}:{os.getgid()}",
                "--mount", f"type=bind,src={control},dst=/control,readonly",
                "--mount", f"type=bind,src={proxy_dir},dst=/proxy",
                worker.IMAGE, "sh", "-c", 'mkdir -p "$HOME"; exec "$@"', "sh",
                "python", "/control/llm_bridge.py",
                "--socket", "/proxy/llm.sock",
                "--provider", provider,
                "--model", model,
                "--command", "--",
                "python", "-c", probe, expected_version,
            ], capture_output=True, text=True, timeout=30)
            if result.returncode or result.stdout.strip() != expected_version:
                raise ValueError(
                    f"Runner and Docker daemon could not verify OpenCode and host proxy readiness for {provider}"
                )
    return provider, model


def main():
    model_spec = os.environ.get("AGENTIC_MODEL") or worker.DEFAULT_MODEL
    provider, _ = llm_proxy.parse_model_spec(model_spec)
    env_var = llm_proxy.PROVIDERS[provider]["env_var"]
    secrets = {
        cfg["env_var"]: os.environ.pop(cfg["env_var"], "")
        for cfg in llm_proxy.PROVIDERS.values()
    }
    check_provider_ready(model_spec, secrets[env_var], temp_root=os.environ.get("RUNNER_TEMP"))
    print(f"OpenCode {provider} API key and host proxy setup passed. Live model access still requires a model run.")


if __name__ == "__main__":
    main()
