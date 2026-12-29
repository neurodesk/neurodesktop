"""Check ephemeral API-key readiness without calling a model."""

import hashlib
import json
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


@pytest.fixture
def auth(tmp_path):
    directory = tmp_path / "auth"
    directory.mkdir(mode=0o700)
    path = directory / "auth.json"
    path.write_text(json.dumps({
        "auth_mode": "apikey",
        "OPENAI_API_KEY": "sk-dummy-key-" + "x" * 30,
    }))
    path.chmod(0o600)
    return directory


def test_readiness_accepts_private_api_key_auth(readiness, auth):
    assert readiness.check_auth_directory(auth) == auth


def test_readiness_reports_missing_auth_directory(readiness, tmp_path):
    auth = tmp_path / "missing-auth-directory"

    with pytest.raises(ValueError) as raised:
        readiness.check_auth_directory(auth)

    message = str(raised.value)
    assert "directory does not exist" in message
    assert str(auth) in message


def test_readiness_reports_missing_auth_file(readiness, auth):
    (auth / "auth.json").unlink()

    with pytest.raises(ValueError, match="auth.json"):
        readiness.check_auth_directory(auth)


@pytest.mark.parametrize("target", ["directory", "file"])
def test_readiness_rejects_shared_credentials(readiness, auth, target):
    (auth if target == "directory" else auth / "auth.json").chmod(0o755)
    with pytest.raises(ValueError, match="private"):
        readiness.check_auth_directory(auth)


def test_readiness_rejects_symlink_auth(readiness, auth):
    path = auth / "auth.json"
    path.rename(auth / "original")
    path.symlink_to(auth / "original")
    with pytest.raises(ValueError):
        readiness.check_auth_directory(auth)


@pytest.mark.parametrize("payload", [
    {"auth_mode": "chatgpt", "tokens": {"access_token": "x" * 40}},
    {"auth_mode": "apikey", "OPENAI_API_KEY": "short"},
    {"auth_mode": "apikey", "OPENAI_API_KEY": None},
])
def test_readiness_rejects_unusable_api_key_payload(readiness, auth, payload):
    (auth / "auth.json").write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="OpenAI API key"):
        readiness.check_auth_directory(auth)


@pytest.mark.parametrize("bad_key", ["", "short", "sk-key with spaces-1234567890"])
def test_readiness_rejects_missing_or_malformed_env_secret(readiness, bad_key, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", bad_key)
    with pytest.raises(ValueError, match="OpenAI API key"):
        readiness.main()


def test_readiness_verifies_ephemeral_mount_and_cleans_up_without_leaking_key(
    readiness, tmp_path, monkeypatch, capsys
):
    secret = "sk-test-readiness-secret-" + "z" * 30
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    seen = {}

    def fake_run(cmd, **kwargs):
        assert "--network=none" in cmd
        assert secret not in " ".join(cmd)
        assert "OPENAI_API_KEY" not in " ".join(cmd)
        mount = next(arg for arg in cmd if arg.endswith(",dst=/codex,readonly"))
        auth_dir = Path(mount.split(",src=", 1)[1].split(",dst=", 1)[0])
        auth_file = auth_dir / "auth.json"
        seen["dir"] = auth_dir
        seen["mode"] = (auth_dir.stat().st_mode & 0o777, auth_file.stat().st_mode & 0o777)
        digest = hashlib.sha256(auth_file.read_bytes()).hexdigest()
        return SimpleNamespace(returncode=0, stdout=digest + "\n", stderr="")

    monkeypatch.setattr(readiness.subprocess, "run", fake_run)

    readiness.main()

    assert seen["mode"] == (0o700, 0o600)
    assert not seen["dir"].exists()
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err
    assert "OpenAI API key setup passed" in out.out


def test_readiness_refuses_mismatched_daemon_mount(readiness, tmp_path, monkeypatch, capsys):
    secret = "sk-test-readiness-secret-" + "q" * 30
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(
        readiness.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="a different mounted credential hash", stderr=""
        ),
    )
    with pytest.raises(ValueError, match="ephemeral OpenAI API key"):
        readiness.main()
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err
