"""Check OpenCode provider API-key and host proxy readiness without calling external APIs."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from testlib import load_source_module


@pytest.fixture
def readiness():
    return load_source_module(
        "agentic_readiness_test",
        "/opt/check_agentic_readiness.py",
        ".github/scripts/check_agentic_readiness.py",
    )


@pytest.mark.parametrize(("model_spec", "env_var"), [
    ("openai/gpt-5.6-sol", "OPENAI_API_KEY"),
    ("anthropic/claude-sonnet-4-6", "ANTHROPIC_API_KEY"),
])
@pytest.mark.parametrize("bad_key", ["", "short", "sk-key with spaces-1234567890"])
def test_readiness_rejects_missing_or_malformed_env_secret(
    readiness, model_spec, env_var, bad_key, monkeypatch
):
    monkeypatch.setenv("AGENTIC_MODEL", model_spec)
    monkeypatch.setenv(env_var, bad_key)
    with pytest.raises(ValueError, match="API key"):
        readiness.main()


@pytest.mark.parametrize("bad_model", ["gpt-5.6-sol", "other/model", "openai/"])
def test_readiness_rejects_invalid_model_spec(readiness, bad_model, monkeypatch):
    monkeypatch.setenv("AGENTIC_MODEL", bad_model)
    with pytest.raises(ValueError):
        readiness.main()


@pytest.mark.parametrize(("model_spec", "env_var", "expected_provider"), [
    ("openai/gpt-5.6-sol", "OPENAI_API_KEY", "openai"),
    ("anthropic/claude-sonnet-4-6", "ANTHROPIC_API_KEY", "anthropic"),
])
def test_readiness_verifies_host_proxy_and_cleans_up_without_leaking_key(
    readiness, tmp_path, monkeypatch, capsys, model_spec, env_var, expected_provider
):
    secret = "sk-test-readiness-secret-" + "z" * 30
    monkeypatch.setenv("AGENTIC_MODEL", model_spec)
    monkeypatch.setenv(env_var, secret)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    expected_version = f"opencode v{readiness.worker.IMAGE.split('opencode-', 1)[1]}"
    seen = {}

    def fake_run(cmd, **kwargs):
        docker_flags = " ".join(cmd[:cmd.index(readiness.worker.IMAGE)])
        assert "--network=none" in cmd
        assert secret not in " ".join(cmd)
        assert "OPENAI_API_KEY" not in docker_flags
        assert "ANTHROPIC_API_KEY" not in docker_flags
        assert "unconfined" not in docker_flags
        mount = next(arg for arg in cmd if arg.endswith(",dst=/proxy"))
        proxy_dir = Path(mount.split(",src=", 1)[1].split(",dst=", 1)[0])
        sock_file = proxy_dir / "llm.sock"
        seen["dir"] = proxy_dir
        seen["mode"] = (proxy_dir.stat().st_mode & 0o777, sock_file.stat().st_mode & 0o777)
        seen["is_socket"] = sock_file.is_socket()
        return SimpleNamespace(returncode=0, stdout=expected_version + "\n", stderr="")

    monkeypatch.setattr(readiness.subprocess, "run", fake_run)

    readiness.main()

    assert seen["mode"] == (0o700, 0o600)
    assert seen["is_socket"] is True
    assert not seen["dir"].exists()
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err
    assert f"OpenCode {expected_provider} API key and host proxy setup passed" in out.out


def test_readiness_refuses_mismatched_opencode_version(readiness, tmp_path, monkeypatch, capsys):
    secret = "sk-test-readiness-secret-" + "q" * 30
    monkeypatch.setenv("AGENTIC_MODEL", "openai/gpt-5.6-sol")
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(
        readiness.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="opencode v0.0.0\n", stderr=""),
    )
    with pytest.raises(ValueError, match="OpenCode and host proxy readiness"):
        readiness.main()
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err
