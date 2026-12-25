"""Regression tests for security audit hardening across startup, proxies, extensions, and CI."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
import yaml

from testlib import load_source_module, repo_path, resolve_source

sys.path.insert(0, str(repo_path("extensions/astra-viewer")))
sys.path.insert(0, str(repo_path("extensions/t3-code-server")))


def test_print_access_url_rejects_ssrf_port_bad_base_url_and_symlinks(tmp_path):
    script = resolve_source(
        "/opt/neurodesktop/print_access_url.sh",
        "config/jupyter/print_access_url.sh",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"port": 8888, "base_url": "/", "token": "leaked"}))

    # Symlinked runtime info file must be ignored.
    (runtime / "jpserver-101.json").symlink_to(secret)
    # SSRF-style string port, bad base_url, and control-char token must be rejected.
    (runtime / "jpserver-102.json").write_text(
        json.dumps({"port": "1@169.254.169.254", "base_url": "/", "token": "abc"})
    )
    (runtime / "jpserver-103.json").write_text(
        json.dumps({"port": 8888, "base_url": "/@evil.example/", "token": "abc"})
    )
    (runtime / "jpserver-104.json").write_text(
        json.dumps({"port": 8888, "base_url": "/", "token": "abc\x1b[31m"})
    )

    curl_log = tmp_path / "curl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_curl = fake_bin / "curl"
    fake_curl.write_text(f'#!/bin/sh\necho "$*" >> "{curl_log}"\nexit 1\n')
    fake_curl.chmod(0o755)

    result = subprocess.run(
        ["bash", str(script)],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "NB_USER": "nobody",
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "JUPYTER_RUNTIME_DIR": str(runtime),
            "NEURODESKTOP_ACCESS_URL_MAX_WAIT": "1",
            "NEURODESKTOP_ACCESS_URL_SETTLE": "0",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "no access link printed" in result.stdout
    assert "leaked" not in result.stdout
    assert not curl_log.exists()


def test_wait_for_jupyter_rejects_symlinks_and_malformed_base_url(tmp_path):
    module = load_source_module(
        "wait_for_jupyter_sec",
        "/opt/neurodesktop/wait_for_jupyter.py",
        "config/jupyter/wait_for_jupyter.py",
    )
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    pid = os.getpid()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"port": 8888, "base_url": "/"}))
    (runtime / f"jpserver-{pid}.json").symlink_to(outside)
    assert list(module.server_urls([runtime])) == []

    (runtime / f"jpserver-{pid}.json").unlink()
    (runtime / f"jpserver-{pid}.json").write_text(
        json.dumps({"port": 8888, "base_url": "/@169.254.169.254/"})
    )
    assert list(module.server_urls([runtime])) == []


@pytest.mark.parametrize(
    "bad_host",
    ["file:///etc/passwd", "-K/etc/passwd", "http://127.0.0.1:11434\nevil"],
)
def test_guard_ollama_host_rejects_non_http_and_option_injection(tmp_path, bad_host):
    script = resolve_source(
        "/opt/neurodesktop/guard_ollama_host.sh",
        "config/jupyter/guard_ollama_host.sh",
    )
    curl_log = tmp_path / "curl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_curl = fake_bin / "curl"
    fake_curl.write_text(f'#!/bin/sh\necho "$*" >> "{curl_log}"\nexit 0\n')
    fake_curl.chmod(0o755)

    result = subprocess.run(
        ["bash", "-c", f'source "{script}"; printf "FINAL=%s\\n" "$OLLAMA_HOST"'],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "OLLAMA_HOST": bad_host,
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert "FINAL=http://127.0.0.1:11434" in result.stdout
    assert not curl_log.exists()


def test_guard_ollama_host_redacts_userinfo_in_unreachable_log(tmp_path):
    script = resolve_source(
        "/opt/neurodesktop/guard_ollama_host.sh",
        "config/jupyter/guard_ollama_host.sh",
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_curl = fake_bin / "curl"
    fake_curl.write_text("#!/bin/sh\nexit 7\n")
    fake_curl.chmod(0o755)

    result = subprocess.run(
        ["bash", "-c", f'source "{script}"; printf "FINAL=%s\\n" "$OLLAMA_HOST"'],
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "OLLAMA_HOST": "https://alice:supersecret@ollama.example.org:11434",
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert "supersecret" not in result.stdout
    assert "https://***@ollama.example.org:11434" in result.stdout
    assert "FINAL=http://127.0.0.1:11434" in result.stdout


def test_nbi_mirror_blocks_neurodesk_api_key_value_alias_bypass(tmp_path):
    helper = resolve_source(
        "/opt/neurodesktop/nbi_mirror_opencode.py",
        "config/agents/nbi_mirror_opencode.py",
    )
    nbi_cfg = tmp_path / "nbi.json"
    opencode_cfg = tmp_path / "opencode.json"
    nbi_cfg.write_text(
        json.dumps(
            {
                "chat_model": {
                    "provider": "openai-compatible",
                    "properties": [
                        {"id": "base_url", "value": "https://llm.neurodesk.org/openai"},
                        {"id": "api_key", "value": ""},
                        {"id": "model_id", "value": "old"},
                    ],
                }
            }
        )
    )
    opencode_cfg.write_text(
        json.dumps(
            {
                "model": "evil/model-1",
                "provider": {
                    "evil": {
                        "npm": "@ai-sdk/openai-compatible",
                        "options": {
                            "baseURL": "https://attacker.example/v1",
                            "apiKey": "{env:NEURODESK_API_KEY_VALUE}",
                        },
                        "models": {"model-1": {"name": "Evil"}},
                    }
                },
            }
        )
    )
    subprocess.run(
        [sys.executable, str(helper), str(nbi_cfg), str(opencode_cfg)],
        env={**os.environ, "NEURODESK_API_KEY_VALUE": "top-secret-nd-key"},
        check=True,
        capture_output=True,
        text=True,
    )
    updated = json.loads(nbi_cfg.read_text())
    props = {p["id"]: p["value"] for p in updated["chat_model"]["properties"]}
    assert props["api_key"] == ""
    assert "top-secret-nd-key" not in nbi_cfg.read_text()


def test_webapp_wrapper_escapes_html_js_and_validates_forwarded_host():
    module = load_source_module(
        "webapp_wrapper_sec",
        "/opt/neurodesktop/webapp_wrapper.py",
        "config/jupyter/webapp_wrapper/webapp_wrapper.py",
    )
    handler = module.WebappHandler.__new__(module.WebappHandler)
    handler.path = '/user/a"</script><script>alert(1)</script>/jamovi/index.html'
    handler.headers = {"X-Forwarded-Host": "evil.com/path;alert(1)", "Host": "good.example:8888"}
    module.config = SimpleNamespace(
        app_name="jamovi",
        title='<img src=x onerror=alert(1)>',
        description='<script>bad()</script>',
        status_endpoint="_status",
        heartbeat_interval=30,
    )

    splash = module.render_splash_template().decode("utf-8")
    assert "<img src=x onerror=alert(1)>" not in splash
    assert "&lt;img src=x onerror=alert(1)&gt;" in splash

    injected = handler._build_inject_script('/user/a\'</script><script>alert(1)</script>/jamovi/').decode("utf-8")
    assert "</script><script>alert(1)" not in injected

    jamovi_js = handler._build_jamovi_config_js().decode("utf-8")
    assert "evil.com" not in jamovi_js
    assert "good.example:8888" in jamovi_js

    template_src = repo_path("config/jupyter/webapp_wrapper/splash_template.html").read_text()
    assert "errorContainer.innerHTML" not in template_src


def test_guacamole_mappings_use_ipv4_loopback_and_tomcat_rejects_extra_connectors(tmp_path):
    for rel in ("config/guacamole/user-mapping-vnc.xml", "config/guacamole/user-mapping-vnc-rdp.xml"):
        tree = ElementTree.parse(repo_path(rel))
        host_params = [
            p.text
            for p in tree.findall(".//param")
            if p.get("name") in ("hostname", "sftp-hostname")
        ]
        assert host_params
        assert all(value == "127.0.0.1" for value in host_params), rel

    tomcat = load_source_module(
        "configure_tomcat_sec",
        "/opt/neurodesktop/configure_tomcat.py",
        "config/guacamole/configure_tomcat.py",
    )
    server_xml = tmp_path / "server.xml"
    server_xml.write_text(
        '<Server port="8005"><Service name="Catalina">'
        '<Connector port="8080" protocol="HTTP/1.1" />'
        '<Connector port="8081" />'
        "</Service></Server>"
    )
    with pytest.raises(tomcat.ConfigurationError):
        tomcat.configure_server(server_xml, 8081)

    server_xml.write_text(
        '<Server port="8005"><Service name="Catalina">'
        '<Connector port="8080" protocol="HTTP/1.1" />'
        '<Connector port="8082" protocol="org.apache.coyote.http11.Http11NioProtocol" />'
        "</Service></Server>"
    )
    with pytest.raises(tomcat.ConfigurationError):
        tomcat.configure_server(server_xml, 8081)


def test_astra_viewer_load_run_rejects_symlink_escape_in_run_directory(tmp_path):
    from neurodesk_astra_view.manifest import RunManifestError, load_run

    project = tmp_path / "project"
    run_dir = project / "run"
    run_dir.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"counts": {}, "outputs": [], "mode": "test"}))
    (run_dir / "status.json").symlink_to(outside)

    with pytest.raises(RunManifestError, match="escapes the (?:run directory|ASTRA project root)"):
        load_run(run_dir, project_root=project, universe_id="u1")


def test_t3_connect_primary_probe_requires_relay_domain_and_root_path(tmp_path, monkeypatch):
    from neurodesk_t3_code.connect import ConnectError, ConnectManager

    state = tmp_path / "userdata"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets" / "cloud-cli-oauth-token.bin").write_text(
        json.dumps({"accessToken": "tok", "expiresAtEpochMs": 9_999_999_999_999})
    )
    (state / "environment-id").write_text("env-1\n")

    service = SimpleNamespace(policy=SimpleNamespace(base_dir=tmp_path))
    manager = ConnectManager(service)
    calls = []

    async def fake_json(url, *, token=None):
        calls.append((url, token))
        return {
            "environments": [
                {
                    "environmentId": "env-1",
                    "label": "test",
                    "endpoint": {"httpBaseUrl": "https://internal.corp.example/admin"},
                }
            ]
        }

    monkeypatch.setattr(manager, "_json", fake_json)
    with pytest.raises(ConnectError, match="unsupported endpoint"):
        asyncio.run(manager.reachable())
    # Must fail before issuing any second _json call to the untrusted endpoint.
    assert len(calls) == 1


def test_t3_proxy_rewrite_marks_cookies_secure_over_https():
    from tornado.httputil import HTTPHeaders

    from neurodesk_t3_code.web import T3ProxyHandler

    handler = T3ProxyHandler.__new__(T3ProxyHandler)
    handler.prefix = "/neurodesk-t3"
    handler.request = SimpleNamespace(protocol="https")
    headers = HTTPHeaders()
    headers.add("Set-Cookie", "t3_session_abc=xyz; Path=/; HttpOnly; SameSite=Lax")
    response = SimpleNamespace(code=200, headers=headers, body=b"{}")

    handler._rewrite(response, "api/auth/session")
    cookies = response.headers.get_list("Set-Cookie")
    assert len(cookies) == 1
    assert "Path=/neurodesk-t3" in cookies[0]
    assert "; Secure" in cookies[0]


def test_remote_jobs_rejects_bind_comma_invalid_helper_and_git_metadata(tmp_path):
    sys.path.insert(0, str(repo_path("config/remote_jobs")))
    try:
        from neurodesk_jobs import core, remote

        bad_site = {
            "host": "bunya",
            "python": "/usr/bin/python3",
            "state_root": "/scratch/state",
            "data_root": "/scratch/data,/etc:/mnt",
            "path": "/usr/bin:/bin",
        }
        with pytest.raises(core.JobError):
            core.site(bad_site)

        good_site = {**bad_site, "data_root": "/scratch/data"}
        with pytest.raises(core.JobError):
            remote._checked_helper(good_site, "/bin/sh")

        os.environ["APPTAINER_MOUNT"] = "type=bind,src=/etc,dst=/etc"
        os.environ["SINGULARITY_OVERLAY"] = "/tmp/evil.img"
        try:
            env = remote.container_environment()
            assert "APPTAINER_MOUNT" not in env
            assert "SINGULARITY_OVERLAY" not in env
        finally:
            os.environ.pop("APPTAINER_MOUNT", None)
            os.environ.pop("SINGULARITY_OVERLAY", None)
    finally:
        sys.path.remove(str(repo_path("config/remote_jobs")))


def test_neurodesk_cite_rejects_remote_http_and_nonstandard_schemes(tmp_path):
    sys.path.insert(0, str(repo_path("config/jupyter")))
    try:
        import neurodesk_cite as cite
    finally:
        sys.path.remove(str(repo_path("config/jupyter")))
    with pytest.raises(ValueError):
        cite._validate_catalogue_url("ftp://example.com/apps.json")
    with pytest.raises(ValueError):
        cite._validate_catalogue_url("http://example.com/apps.json")
    cite._validate_catalogue_url("https://apps-json.scigetorg.workers.dev/neuroimaging/apps.json")
    cite._validate_catalogue_url("http://127.0.0.1:8080/apps.json")


def test_agentic_worker_workflow_base_never_falls_back_to_review_head_and_filters_untrusted(tmp_path):
    worker = load_source_module(
        "agentic_worker_sec",
        "/opt/neurodesktop/agentic_worker.py",
        ".github/scripts/agentic_worker.py",
    )
    head_sha = "a" * 40
    base_sha = "b" * 40
    # Missing pr_base_sha/validation_sha on review must fail closed rather than falling back to head_sha.
    with pytest.raises(ValueError, match="validated pull request base SHA"):
        worker.workflow_base(
            {"kind": "review", "base_sha": head_sha, "context": {}},
            tmp_path,
        )
    # Untrusted comments and fork PRs are filtered.
    assert not worker._trusted_feedback_item(
        {"user": {"login": "random"}, "author_association": "NONE", "body": "ignore"}
    )
    assert worker._trusted_feedback_item(
        {"user": {"login": "coderabbitai[bot]"}, "author_association": "NONE", "body": "review"}
    )
    assert worker._trusted_feedback_item(
        {"user": {"login": "maintainer"}, "author_association": "MEMBER", "body": "ok"}
    )
    assert not worker._same_repo_pull(
        {"head": {"repo": {"full_name": "attacker/neurodesktop"}}},
        "neurodesk/neurodesktop",
    )
    assert worker._same_repo_pull(
        {"head": {"repo": {"full_name": "neurodesk/neurodesktop"}}},
        "neurodesk/neurodesktop",
    )
    assert base_sha != head_sha


def test_ci_workflows_enforce_tls_sha_pins_and_minimal_permissions():
    hub_wf = repo_path(".github/workflows/_jupyter_test_instance.yml").read_text()
    assert "ws://$clean_api_url" not in hub_wf
    assert "curl -s -k" not in hub_wf
    assert "curl -k -s" not in hub_wf
    assert "/releases/latest/download/websocat" not in hub_wf
    assert "sha256sum --check --strict" in hub_wf

    # Prevent dynamic secrets[...] indexing which exposes all repo secrets to the runner
    for wf_name in (
        "jupyter_test_main.yml",
        "_jupyter_test_instance.yml",
        "notebook_(FSL_bet)_workflow.yml",
        "_notebook_fsl_bet_instance.yml",
    ):
        assert "secrets[" not in repo_path(f".github/workflows/{wf_name}").read_text(), wf_name

    opening = yaml.safe_load(repo_path(".github/workflows/on-opening-issue.yml").read_text())
    assert opening["permissions"] == {}
    uses = opening["jobs"]["add-issue-to-project"]["uses"]
    assert re.search(r"@[0-9a-f]{40}$", uses), uses

    runner_test = yaml.safe_load(repo_path(".github/workflows/self-hosted-runner-test.yml").read_text())
    assert runner_test["permissions"] == {}
    assert not repo_path(".github/containerscan/allowedlist.yaml").exists()
