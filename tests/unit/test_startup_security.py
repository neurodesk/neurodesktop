import base64
import errno
import json
import os
import pwd
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from traitlets.config import Config
import yaml

from testlib import load_source_module, repo_path, resolve_source

REAL_RUN = subprocess.run


@pytest.fixture
def startup_policy(tmp_path, monkeypatch):
    module = load_source_module("startup_security", "/opt/neurodesktop/startup_security.py",
                                "config/jupyter/startup_security.py")
    for name in ("SUDOERS", "STATE", "RUNTIME"):
        monkeypatch.setattr(module, name, tmp_path / name)
    monkeypatch.setattr(module, "XRDP_CONFIG", tmp_path / "xrdp.ini")
    module.XRDP_CONFIG.write_text("[Globals]\nport=3389\n[Xorg]\nport=-1\n")
    monkeypatch.setattr(module, "XRDP_RUNTIME", tmp_path / "run-xrdp")
    monkeypatch.setattr(module.os, "fchown", lambda *args: None)
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 1 if args[0] == "/usr/bin/pgrep" else 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    return module, calls


@pytest.fixture
def security(startup_policy, monkeypatch):
    module, _ = startup_policy
    monkeypatch.setattr(module, "ensure_rdp_keys", lambda: None)
    return startup_policy


def account():
    return SimpleNamespace(pw_name="jovyan", pw_uid=1000, pw_gid=100)


def init_secrets_script(tmp_path):
    script = resolve_source(
        "/opt/neurodesktop/init_secrets.sh", "config/guacamole/init_secrets.sh"
    ).read_text()
    templates = repo_path("config/guacamole")
    script = script.replace("/etc/guacamole/", str(templates) + "/")
    script = script.replace(
        "/run/neurodesktop/rdp/", str(tmp_path / "credentials") + "/"
    )
    path = tmp_path / "init_secrets.sh"
    path.write_text(script)
    return path


def write_rdp_key(path, modulus_size, private_size):
    fields = {"pub_exp": 4, "pub_mod": modulus_size, "pub_sig": 64, "pri_exp": private_size}
    path.write_text("[keys]\n" + "".join(
        name + "=" + ",".join(["0x00"] * size) + "\n" for name, size in fields.items()
    ))


@pytest.fixture
def rdp_keys(startup_policy, monkeypatch, tmp_path):
    module, calls = startup_policy
    # Keep the package links and use real OpenSSL for TLS generation and loading.
    for name in ("key.pem", "cert.pem"):
        (tmp_path / name).symlink_to(tmp_path / f"target-{name}")
    owners = {}
    monkeypatch.setattr(module.shutil, "chown", lambda path, user, group: owners.update({path.name: (user, group)}))
    fake_run = module.subprocess.run

    def run(args, **kwargs):
        if args[0] not in ("/usr/bin/xrdp-keygen", "/usr/bin/openssl"):
            return fake_run(args, **kwargs)
        calls.append((args, kwargs))
        assert kwargs["env"] == module.ROOT_ENV
        assert kwargs["umask"] == 0o077 and kwargs["timeout"] > 0
        if args[0] == "/usr/bin/openssl":
            return REAL_RUN(args, **kwargs)
        assert args[1] == "xrdp"
        write_rdp_key(Path(args[2]), 256, 256)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(module.subprocess, "run", run)
    return module, calls, owners


def test_rdp_start_creates_then_reuses_keys(rdp_keys, tmp_path):
    module, calls, owners = rdp_keys
    module.configure_rdp(account(), "3389")
    assert [args[0] for args, _ in calls] == [
        "/usr/sbin/chpasswd", "/usr/bin/xrdp-keygen", "/usr/bin/openssl", "/usr/sbin/service",
    ]
    assert owners == {"rsakeys.ini": ("xrdp", "root"), "key.pem": ("root", "ssl-cert"),
                      "cert.pem": ("root", "root")}
    paths = [tmp_path / name for name in owners]
    assert [stat.S_IMODE(p.stat().st_mode) for p in paths] == [0o600, 0o640, 0o644]
    assert paths[1].is_symlink() and paths[2].is_symlink()
    times = [p.stat().st_mtime_ns for p in paths]
    calls.clear()
    module.configure_rdp(account(), "3389")
    assert [args[0] for args, _ in calls] == ["/usr/sbin/chpasswd", "/usr/sbin/service"]
    assert [p.stat().st_mtime_ns for p in paths] == times


@pytest.mark.parametrize("modulus_size, private_size, replace", [
    (64, 64, False),
    (64, 63, True),
    (64, 256, True),
    (256, 64, True),
], ids=["complete-512", "truncated-512", "long-private", "short-private"])
def test_rdp_start_checks_matching_key_sizes(rdp_keys, tmp_path, modulus_size, private_size, replace):
    module, calls, _ = rdp_keys
    path = tmp_path / "rsakeys.ini"
    write_rdp_key(path, modulus_size, private_size)
    module.ensure_rdp_keys()
    assert any(args[0] == "/usr/bin/xrdp-keygen" for args, _ in calls) is replace
    assert module.complete_rdp_key(path)


@pytest.mark.parametrize("name", ["rsakeys.ini", "key.pem", "cert.pem"])
@pytest.mark.parametrize("damage", ["missing", "empty", "partial"])
def test_rdp_start_recovers_incomplete_keys(rdp_keys, tmp_path, name, damage):
    module, calls, _ = rdp_keys
    module.ensure_rdp_keys()
    path = (tmp_path / name).resolve()
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"" if damage == "empty" else path.read_bytes()[:-10])
    calls.clear()
    module.configure_rdp(account(), "3389")
    generator = "/usr/bin/xrdp-keygen" if name == "rsakeys.ini" else "/usr/bin/openssl"
    assert [args[0] for args, _ in calls] == ["/usr/sbin/chpasswd", generator, "/usr/sbin/service"]
    assert (module.RUNTIME / "1000/port").exists()


@pytest.mark.parametrize("generator", ["/usr/bin/xrdp-keygen", "/usr/bin/openssl"])
@pytest.mark.parametrize("failure", ["error", "no-output"])
def test_failed_key_generation_does_not_start_or_publish_rdp(
    rdp_keys, monkeypatch, capsys, tmp_path, generator, failure
):
    module, calls, _ = rdp_keys
    module.configure_rdp(account(), "3389")
    assert (module.RUNTIME / "1000/port").exists()
    (tmp_path / ("rsakeys.ini" if generator.endswith("keygen") else "key.pem")).write_bytes(b"")
    run = module.subprocess.run

    def fail(args, **kwargs):
        if args[0] == generator:
            if failure == "error":
                raise subprocess.CalledProcessError(1, args)
            return subprocess.CompletedProcess(args, 0)
        return run(args, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", fail)
    calls.clear()
    module.configure_rdp(account(), "3389")
    assert not (module.RUNTIME / "1000/port").exists()
    assert not any(args[0] == "/usr/sbin/service" for args, _ in calls)
    assert "VNC desktop remain available" in capsys.readouterr().err


def test_rdp_password_is_random_persistent_and_not_in_process_arguments(security):
    module, calls = security
    module.configure_rdp(account(), "3391")
    first = json.loads((module.STATE / "1000.json").read_text())["password"]
    module.configure_rdp(account(), "3391")
    assert len(first) == 48 and first != "password"
    assert json.loads((module.STATE / "1000.json").read_text())["password"] == first
    assert (module.RUNTIME / "1000/password").read_text() == first
    assert (module.RUNTIME / "1000/password").stat().st_mode & 0o777 == 0o600
    assert module.STATE.stat().st_mode & 0o777 == 0o700
    password_calls = [kwargs for args, kwargs in calls if args == ["/usr/sbin/chpasswd"]]
    assert [call["input"] for call in password_calls] == [f"jovyan:{first}\n"] * 2
    assert all(first not in " ".join(args) for args, _ in calls)
    assert "port=tcp://127.0.0.1:3391" in module.XRDP_CONFIG.read_text()
    assert "[Xorg]\nport=-1" in module.XRDP_CONFIG.read_text()


def test_rdp_replaces_runtime_symlink_without_overwriting_target(security, tmp_path):
    module, _ = security
    module.configure_rdp(account(), "3389")
    target = tmp_path / "unrelated"
    target.write_text("untouched")
    password = module.RUNTIME / "1000/password"
    password.unlink()
    password.symlink_to(target)
    module.configure_rdp(account(), "3389")
    assert target.read_text() == "untouched"
    assert not password.is_symlink()


def test_failed_password_update_does_not_start_rdp(security, monkeypatch):
    module, calls = security
    def fail(args, **kwargs):
        calls.append(args)
        raise OSError("chpasswd failed")
    monkeypatch.setattr(module.subprocess, "run", fail)
    with pytest.raises(OSError):
        module.configure_rdp(account(), "3389")
    assert calls == [["/usr/sbin/chpasswd"]]
    assert not (module.RUNTIME / "1000/password").exists()


def test_failed_optional_rdp_service_keeps_notebook_startup_available(security, monkeypatch, capsys):
    module, _ = security
    module.configure_rdp(account(), "3389")
    def fail_service(args, **kwargs):
        if args[:2] == ["/usr/sbin/service", "xrdp"]:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 1 if args[0] == "/usr/bin/pgrep" else 0)
    monkeypatch.setattr(module.subprocess, "run", fail_service)
    module.configure_rdp(account(), "3389")
    assert not (module.RUNTIME / "1000/port").exists()
    assert "VNC desktop remain available" in capsys.readouterr().err


@pytest.mark.parametrize("xrdp, sesman, kept", [
    (1, 1, []),
    (1, 0, ["xrdp-sesman.pid"]),
    (2, 3, ["xrdp-sesman.pid", "xrdp.pid"]),
], ids=["both-stopped", "sesman-running", "pgrep-fails"])
def test_rdp_start_removes_only_the_pid_files_of_stopped_daemons(
    security, monkeypatch, xrdp, sesman, kept
):
    module, _ = security
    module.XRDP_RUNTIME.mkdir()
    for name in ("xrdp", "xrdp-sesman"):
        (module.XRDP_RUNTIME / f"{name}.pid").write_text("65\n")
    at_start = []

    def fake_run(args, **kwargs):
        if args[:2] == ["/usr/bin/pgrep", "-x"]:
            return subprocess.CompletedProcess(args, {"xrdp": xrdp, "xrdp-sesman": sesman}[args[2]])
        if args[:2] == ["/usr/sbin/service", "xrdp"]:
            at_start.append(sorted(path.name for path in module.XRDP_RUNTIME.iterdir()))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.configure_rdp(account(), "3389")

    assert at_start == [kept]
    assert (module.RUNTIME / "1000/port").read_text() == "3389"


@pytest.mark.parametrize("restarted", [False, True])
def test_rdp_needs_pgrep_only_when_a_pid_file_exists(security, monkeypatch, capsys, restarted):
    module, _ = security
    module.XRDP_RUNTIME.mkdir()
    if restarted:
        (module.XRDP_RUNTIME / "xrdp.pid").write_text("65\n")

    def without_pgrep(args, **kwargs):
        if args[0] == "/usr/bin/pgrep":
            raise FileNotFoundError(args[0])
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(module.subprocess, "run", without_pgrep)
    module.configure_rdp(account(), "3389")

    assert (module.RUNTIME / "1000/port").exists() is not restarted
    assert ("VNC desktop remain available" in capsys.readouterr().err) is restarted


@pytest.mark.parametrize("stalled_command", ["pgrep", "service"])
def test_rdp_timeout_falls_back_without_publishing_port(
    security, monkeypatch, capsys, stalled_command
):
    module, _ = security
    module.XRDP_RUNTIME.mkdir(parents=True)
    xrdp_pid = module.XRDP_RUNTIME / "xrdp.pid"
    xrdp_pid.write_text("65\n")
    timeouts = {}

    def fake_run(args, **kwargs):
        if args[0] == "/usr/bin/pgrep":
            timeouts["pgrep"] = kwargs.get("timeout")
            if stalled_command == "pgrep":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return subprocess.CompletedProcess(args, 1)
        if args[:2] == ["/usr/sbin/service", "xrdp"]:
            timeouts["service"] = kwargs.get("timeout")
            if stalled_command == "service":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    module.configure_rdp(account(), "3389")

    assert timeouts["pgrep"] and timeouts["pgrep"] > 0
    if stalled_command == "pgrep":
        assert xrdp_pid.read_text() == "65\n"
    else:
        assert timeouts["service"] and timeouts["service"] > 0
    assert not (module.RUNTIME / "1000/port").exists()
    assert "VNC desktop remain available" in capsys.readouterr().err


RDP_DOCKER = '''
import json, os, sys
args = sys.argv[1:]
with open(os.environ["DOCKER_TRACE"], "a") as stream:
    stream.write(json.dumps(args) + "\\n")
stage = next((name for name in ("curl", "id", "cat", "check-rdp", "pytest") if name in args), args[0])
if stage == os.environ["FAIL_STAGE"]:
    sys.exit(125)
print({"create": "created-id", "inspect": "true", "curl": "403", "id": "1000", "cat": "3389"}.get(stage, ""))
'''


@pytest.fixture
def verify_rdp_restart(tmp_path):
    """Run the image check against a Docker stand-in that fails at one stage."""
    trace = tmp_path / "docker.jsonl"
    for name, body in {"docker": f"#!{sys.executable} -S\n{RDP_DOCKER}", "sleep": "#!/bin/sh\n"}.items():
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)

    def run(failure=""):
        result = subprocess.run(
            ["bash", str(repo_path("scripts/verify_rdp_restart_image.sh")), "candidate:rdp"],
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                 "DOCKER_TRACE": str(trace), "FAIL_STAGE": failure},
            capture_output=True, text=True, timeout=30,
        )
        return result, [json.loads(line) for line in trace.read_text().splitlines()]

    return run


def test_rdp_image_check_restarts_with_default_permissions(verify_rdp_restart):
    result, calls = verify_rdp_restart()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not {"--privileged", "--entrypoint", "--cap-add"} & set(calls[0])
    assert [call[0] for call in calls if call[0] not in ("exec", "inspect")] == [
        "create", "start", "kill", "cp", "cp", "start", "stop", "start", "restart", "rm",
    ]
    assert "test_guac_rdp_tunnel" in calls[-2]
    assert calls[-1] == ["rm", "-f", "created-id"]


@pytest.mark.parametrize("failure", ["cat", "cp", "check-rdp", "pytest"])
def test_rdp_image_check_reports_a_failure_and_cleans_up(verify_rdp_restart, failure):
    result, calls = verify_rdp_restart(failure)
    assert result.returncode != 0
    assert calls[-2:] == [["logs", "--tail", "120", "created-id"], ["rm", "-f", "created-id"]]


def test_rdp_image_check_leaves_other_containers_alone(verify_rdp_restart):
    result, calls = verify_rdp_restart("create")
    assert result.returncode == 125
    assert [call[0] for call in calls] == ["create"]


def test_pr_image_validation_checks_rdp_restarts_after_the_scan():
    workflow = yaml.safe_load(repo_path(".github/workflows/pr-image-validation.yml").read_text())
    steps = workflow["jobs"]["image"]["steps"]
    check = next(step for step in steps if "verify_rdp_restart_image.sh" in step.get("run", ""))
    assert check["run"] == 'exec bash scripts/verify_rdp_restart_image.sh "$IMAGE_REF"'
    assert check["if"] == "needs.detect.outputs.build == 'true'"
    assert steps.index(check) > [step.get("name") for step in steps].index("Scan local candidate")


def test_restrictive_umask_still_allows_runtime_directory_traversal(security):
    module, _ = security
    previous = os.umask(0o077)
    try:
        module.configure_rdp(account(), "3389")
    finally:
        os.umask(previous)
    for directory in (module.RUNTIME.parent, module.RUNTIME, module.RUNTIME / "1000"):
        assert directory.stat().st_mode & 0o777 == 0o711
    assert (module.RUNTIME / "1000/password").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("provisioned", [True, False])
def test_guacamole_uses_only_provisioned_os_credential(tmp_path, provisioned):
    credentials = tmp_path / "credentials" / str(os.getuid())
    credentials.mkdir(parents=True)
    username = pwd.getpwuid(os.getuid()).pw_name
    if provisioned:
        (credentials / "username").write_text(username)
        (credentials / "password").write_text("a" * 48)
    path = init_secrets_script(tmp_path)
    home = tmp_path / "home"
    env = {**os.environ, "HOME": str(home), "NB_USER": username,
           "GUACAMOLE_HOME": str(home / "guacamole"), "NEURODESKTOP_DESKTOP_BACKEND": "rdp"}
    for _ in range(2):
        subprocess.run(["bash", str(path)], env=env, capture_output=True, check=True)
        tree = ElementTree.parse(home / "guacamole/user-mapping.xml")
        vnc_connections = [node for node in tree.findall(".//connection") if node.findtext("protocol") == "vnc"]
        assert vnc_connections == []
        connections = [node for node in tree.findall(".//connection") if node.findtext("protocol") == "rdp"]
        if provisioned:
            params = {node.get("name"): node.text for node in connections[0].findall("param")}
            assert params["password"] == "a" * 48
            assert params["username"] == username
        else:
            assert connections == []


def test_guacamole_repairs_reused_credential_permissions(tmp_path):
    path = init_secrets_script(tmp_path)
    home = tmp_path / "home"
    secrets = home / ".neurodesk/secrets"
    guacamole = home / "guacamole"
    secrets.mkdir(parents=True)
    guacamole.mkdir(parents=True)
    secrets.chmod(0o755)
    guacamole.chmod(0o755)
    credentials = {
        "guacamole_web_user": pwd.getpwuid(os.getuid()).pw_name,
        "guacamole_web_password": "a" * 24,
        "vnc_password": "b" * 8,
    }
    for name, value in credentials.items():
        credential = secrets / name
        credential.write_text(value)
        credential.chmod(0o644)
    props = guacamole / "guacamole.properties"
    props.write_text(f"user-mapping: {guacamole / 'user-mapping.xml'}\n")
    props.chmod(0o644)

    env = {
        **os.environ,
        "HOME": str(home),
        "NB_USER": credentials["guacamole_web_user"],
        "GUACAMOLE_HOME": str(guacamole),
    }
    subprocess.run(["bash", str(path)], env=env, capture_output=True, check=True)

    assert secrets.stat().st_mode & 0o777 == 0o700
    assert guacamole.stat().st_mode & 0o777 == 0o700
    assert props.stat().st_mode & 0o777 == 0o600
    assert (guacamole / "user-mapping.xml").stat().st_mode & 0o777 == 0o600
    for name, value in credentials.items():
        credential = secrets / name
        assert credential.read_text() == value
        assert credential.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "relative_path",
    [
        ".neurodesk/secrets/guacamole_web_user",
        ".neurodesk/secrets/guacamole_web_password",
        ".neurodesk/secrets/vnc_password",
        "guacamole/user-mapping.xml",
        "guacamole/guacamole.properties",
    ],
)
@pytest.mark.parametrize("kind", ["symlink", "dangling", "directory", "hardlink"])
def test_guacamole_rejects_unsafe_credential_and_state_files(tmp_path, relative_path, kind):
    path = init_secrets_script(tmp_path)
    home = tmp_path / "home"
    candidate = home / relative_path
    candidate.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "shared-target"
    if kind == "symlink":
        target.write_text("a" * 24)
        target.chmod(0o644)
        candidate.symlink_to(target)
    elif kind == "dangling":
        candidate.symlink_to(target)
    elif kind == "hardlink":
        target.write_text("a" * 24)
        target.chmod(0o644)
        os.link(target, candidate)
    else:
        candidate.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "NB_USER": pwd.getpwuid(os.getuid()).pw_name,
        "GUACAMOLE_HOME": str(home / "guacamole"),
    }

    result = subprocess.run(
        ["bash", str(path)], env=env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "Refusing unsafe Guacamole credential file" in result.stderr
    if kind in {"symlink", "hardlink"}:
        assert target.read_text() == "a" * 24
        assert target.stat().st_mode & 0o777 == 0o644
    elif kind == "dangling":
        assert not target.exists()
    if relative_path.startswith(".neurodesk/secrets/"):
        assert not (home / "guacamole/user-mapping.xml").exists()


@pytest.mark.parametrize("state_dir", [".neurodesk", ".neurodesk/secrets", "guacamole", "guacamole/"])
def test_guacamole_rejects_linked_state_directories(tmp_path, state_dir):
    path = init_secrets_script(tmp_path)
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    clean_rel = state_dir.rstrip("/")
    link = home / clean_rel
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    guacamole_home = str(home / "guacamole") + ("/" if state_dir.endswith("/") else "")
    env = {
        **os.environ,
        "HOME": str(home),
        "NB_USER": pwd.getpwuid(os.getuid()).pw_name,
        "GUACAMOLE_HOME": guacamole_home,
    }

    result = subprocess.run(
        ["bash", str(path)], env=env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert outside.stat().st_mode & 0o777 == 0o755
    assert not (outside / "user-mapping.xml").exists()


def test_failed_mapping_render_preserves_existing_rotated_mapping(tmp_path):
    path = init_secrets_script(tmp_path)
    home = tmp_path / "home"
    env = {
        **os.environ,
        "HOME": str(home),
        "NB_USER": "alice&bob|carol\\d",
        "GUACAMOLE_HOME": str(home / "guacamole"),
    }
    subprocess.run(["bash", str(path)], env=env, capture_output=True, check=True)
    mapping = home / "guacamole/user-mapping.xml"
    initial_mapping = mapping.read_text()
    tree = ElementTree.fromstring(initial_mapping)
    assert tree.find("authorize").get("username") == "alice&bob|carol\\d"
    assert tree.find("authorize").get("password") != "password"

    failing_bin = tmp_path / "failing-bin"
    failing_bin.mkdir()
    fake_python = failing_bin / "python3"
    fake_python.write_text("#!/bin/sh\nexit 1\n")
    fake_python.chmod(0o755)
    failed = subprocess.run(
        ["bash", str(path)],
        env={**env, "PATH": f"{failing_bin}:{env['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert failed.returncode != 0
    assert mapping.read_text() == initial_mapping
    assert not list((home / "guacamole").glob(".user-mapping.*"))


def test_sourcing_init_secrets_preserves_caller_umask(tmp_path):
    path = init_secrets_script(tmp_path)
    home = tmp_path / "home"
    env = {
        **os.environ,
        "HOME": str(home),
        "NB_USER": pwd.getpwuid(os.getuid()).pw_name,
        "GUACAMOLE_HOME": str(home / "guacamole"),
    }
    result = subprocess.run(
        ["bash", "-c", f'umask 0022; source "{path}"; umask'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "0022"


def _load_jupyter_guac_basic_header(home, monkeypatch):
    monkeypatch.setenv("HOME", str(home))
    config = resolve_source(
        "/opt/neurodesktop/jupyter_notebook_config.py.template",
        "config/jupyter/jupyter_notebook_config.py.template",
    ).read_text(encoding="utf-8")
    c = Config()
    exec(compile(config, "jupyter_notebook_config.py.template", "exec"), {"c": c})
    return c.ServerProxy.servers["neurodesktop"]["request_headers_override"]["Authorization"]


def test_jupyter_proxy_reads_regular_guacamole_credentials_and_rejects_unsafe_paths(
    tmp_path, monkeypatch
):
    default_header = "Basic " + base64.b64encode(b"jovyan:password").decode()

    regular_home = tmp_path / "regular"
    secrets = regular_home / ".neurodesk/secrets"
    secrets.mkdir(parents=True)
    (secrets / "guacamole_web_user").write_text("alice")
    (secrets / "guacamole_web_password").write_text("secret-token-1234567890")
    assert _load_jupyter_guac_basic_header(regular_home, monkeypatch) == (
        "Basic " + base64.b64encode(b"alice:secret-token-1234567890").decode()
    )

    symlink_home = tmp_path / "symlink"
    symlink_secrets = symlink_home / ".neurodesk/secrets"
    symlink_secrets.mkdir(parents=True)
    outside = tmp_path / "outside-secret"
    outside.write_text("leaked-secret")
    (symlink_secrets / "guacamole_web_user").symlink_to(outside)
    (symlink_secrets / "guacamole_web_password").symlink_to(outside)
    assert _load_jupyter_guac_basic_header(symlink_home, monkeypatch) == default_header

    hardlink_home = tmp_path / "hardlink"
    hardlink_secrets = hardlink_home / ".neurodesk/secrets"
    hardlink_secrets.mkdir(parents=True)
    os.link(outside, hardlink_secrets / "guacamole_web_password")
    assert _load_jupyter_guac_basic_header(hardlink_home, monkeypatch) == default_header

    linked_dir_home = tmp_path / "linked-dir"
    (linked_dir_home / ".neurodesk").mkdir(parents=True)
    (linked_dir_home / ".neurodesk/secrets").symlink_to(secrets, target_is_directory=True)
    assert _load_jupyter_guac_basic_header(linked_dir_home, monkeypatch) == default_header

    linked_parent_home = tmp_path / "linked-parent"
    linked_parent_home.mkdir()
    (linked_parent_home / ".neurodesk").symlink_to(regular_home / ".neurodesk", target_is_directory=True)
    assert _load_jupyter_guac_basic_header(linked_parent_home, monkeypatch) == default_header

    fifo_home = tmp_path / "fifo"
    fifo_secrets = fifo_home / ".neurodesk/secrets"
    fifo_secrets.mkdir(parents=True)
    os.mkfifo(fifo_secrets / "guacamole_web_password")
    template_path = resolve_source(
        "/opt/neurodesktop/jupyter_notebook_config.py.template",
        "config/jupyter/jupyter_notebook_config.py.template",
    )
    fifo_result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from traitlets.config import Config; "
            "c = Config(); "
            f"exec(compile(Path({str(template_path)!r}).read_text(), 'cfg', 'exec'), {{'c': c}}); "
            "print(c.ServerProxy.servers['neurodesktop']['request_headers_override']['Authorization'])",
        ],
        env={**os.environ, "HOME": str(fifo_home)},
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    assert fifo_result.stdout.strip().splitlines()[-1] == default_header


def test_vnc_passwd_rotation_does_not_deposit_secret_into_directory(tmp_path):
    path = init_secrets_script(tmp_path)
    home = tmp_path / "home"
    vnc_passwd_dir = home / ".vnc/passwd"
    vnc_passwd_dir.mkdir(parents=True)
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    stub_vncpasswd = stub_bin / "vncpasswd"
    stub_vncpasswd.write_text("#!/bin/sh\ncat\n")
    stub_vncpasswd.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(home),
        "NB_USER": pwd.getpwuid(os.getuid()).pw_name,
        "GUACAMOLE_HOME": str(home / "guacamole"),
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
    }
    result = subprocess.run(
        ["bash", str(path)], env=env, capture_output=True, text=True, check=True
    )
    assert "vncpasswd -f failed" in result.stderr
    assert list(vnc_passwd_dir.iterdir()) == []
    assert not list((home / ".vnc").glob(".passwd.tmp.*"))


def test_guacamole_mapping_helpers_publish_atomically_and_preserve_on_error(tmp_path):
    guacamole_sh = resolve_source(
        "/opt/neurodesktop/guacamole.sh", "config/guacamole/guacamole.sh"
    ).read_text(encoding="utf-8")
    # Extract update_mapping_param and remove_mapping_connection definitions cleanly.
    update_fn = guacamole_sh.split("update_mapping_param() {", 1)[1].split("\n}\n", 1)[0]
    remove_fn = guacamole_sh.split("remove_mapping_connection() {", 1)[1].split("\n}\n", 1)[0]
    helper = tmp_path / "helpers.sh"
    helper.write_text(
        "#!/bin/bash\n"
        "update_mapping_param() {\n" + update_fn + "\n}\n"
        "remove_mapping_connection() {\n" + remove_fn + "\n}\n"
        '"$@"\n'
    )
    mapping = tmp_path / "user-mapping.xml"
    mapping.write_text(
        '<user-mapping><authorize username="alice" password="secret">'
        '<connection name="vnc"><protocol>vnc</protocol><param name="password">old</param></connection>'
        '<connection name="rdp"><protocol>rdp</protocol><param name="port">3389</param></connection>'
        "</authorize></user-mapping>"
    )
    env = {**os.environ, "GUACAMOLE_MAPPING_FILE": str(mapping)}

    subprocess.run(
        ["bash", str(helper), "update_mapping_param", "vnc", "password", "a&b<c\"d"],
        env=env,
        capture_output=True,
        check=True,
    )
    assert mapping.stat().st_mode & 0o777 == 0o600
    tree = ElementTree.parse(mapping)
    assert tree.find(".//connection[@name='vnc']/param[@name='password']").text == 'a&b<c"d'
    assert not list(tmp_path.glob(".user-mapping.*"))

    subprocess.run(
        ["bash", str(helper), "remove_mapping_connection", "rdp"],
        env=env,
        capture_output=True,
        check=True,
    )
    assert ElementTree.parse(mapping).find(".//connection[@name='rdp']") is None

    # Failing python3 must preserve the existing mapping rather than truncating it.
    preserved = mapping.read_text()
    failing_bin = tmp_path / "fail-bin"
    failing_bin.mkdir()
    fake_py = failing_bin / "python3"
    fake_py.write_text("#!/bin/sh\nexit 1\n")
    fake_py.chmod(0o755)
    failed = subprocess.run(
        ["bash", str(helper), "remove_mapping_connection", "vnc"],
        env={**env, "PATH": f"{failing_bin}:{env['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert failed.returncode != 0
    assert mapping.read_text() == preserved


def test_package_policy_removes_both_legacy_full_sudo_rules(security):
    module, _ = security
    module.SUDOERS.mkdir()
    for name in ("notebook", "added-by-start-script"):
        (module.SUDOERS / name).write_text("jovyan ALL=(ALL) NOPASSWD:ALL\n")
    module.configure_sudo(account(), "packages")
    assert not (module.SUDOERS / "added-by-start-script").exists()
    rule = (module.SUDOERS / "notebook").read_text()
    path_rule = (module.SUDOERS / "z-notebook-path").read_text()
    assert "NOPASSWD:ALL" not in rule
    assert (
        "NOSETENV: /usr/local/bin/apt, /usr/local/bin/apt-get, "
        "/usr/local/libexec/neurodesktop/sudo-bin/rm"
    ) in rule
    assert (
        'Defaults:jovyan secure_path="/usr/local/libexec/neurodesktop/sudo-bin:'
        '/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"'
    ) in path_rule
    assert "z-notebook-path" > "path"
    assert (module.SUDOERS / "notebook").stat().st_mode & 0o777 == 0o440
    assert (module.SUDOERS / "z-notebook-path").stat().st_mode & 0o777 == 0o440
    module.configure_sudo(account(), "no")
    assert not (module.SUDOERS / "notebook").exists()
    assert not (module.SUDOERS / "z-notebook-path").exists()


@pytest.mark.parametrize("existing", ["missing", "empty", "legacy", "data", "mounted"])
def test_root_storage_setup_preserves_data_and_home_persistence(security, tmp_path, monkeypatch, existing):
    module, _ = security
    root = tmp_path / "root-storage"
    home = tmp_path / "home"
    target = home / "neurodesktop-storage"
    monkeypatch.setattr(module, "ROOT_STORAGE", root)
    if existing != "missing":
        root.mkdir()
    if existing == "legacy":
        (root / "neurodesktop-storage").symlink_to(target)
    elif existing == "data":
        (root / "data").write_text("preserve")
    elif existing == "mounted":
        monkeypatch.setattr(Path, "is_mount", lambda path: path == root)
    module.prepare_storage(home)
    module.prepare_storage(home)
    if existing in {"missing", "empty", "legacy"}:
        assert root.is_symlink() and root.readlink() == target
    else:
        assert root.is_dir() and not root.is_symlink()
        if existing == "data":
            assert (root / "data").read_text() == "preserve"


def test_image_does_not_seed_or_restore_fixed_os_password():
    dockerfile = repo_path("Dockerfile").read_text()
    startup = repo_path("config/jupyter/before_notebook.sh").read_text()
    assert "'password' 'password' | passwd" not in dockerfile
    assert '${NB_USER}:password' not in startup
    assert "startup_security.py || exit 1" in startup


@pytest.fixture
def apt():
    return load_source_module("neurodesktop_apt", "/usr/local/bin/apt",
                              "config/jupyter/neurodesktop_apt.py")


@pytest.mark.parametrize("arguments", [
    ["install", "./package.deb"], ["install", "/tmp/package.deb"],
    ["install", "-o", "APT::Update::Pre-Invoke::=/bin/sh"],
    ["install", "--allow-unauthenticated", "curl"],
    ["install", "curl-"], ["install", "?installed"],
    ["install", "curl/stable"], ["install", "curl=1.0"],
    ["install", "--"], ["install"], ["remove", "curl"],
    ["update", "-c", "/tmp/apt.conf"],
])
def test_apt_rejects_arbitrary_options_files_and_removals(apt, arguments):
    with pytest.raises(ValueError):
        apt.apt_arguments(arguments)


def test_apt_supports_repository_install_and_update(apt):
    assert apt.apt_arguments(["update"]) == ["update"]
    arguments = apt.apt_arguments(["install", "-y", "--no-install-recommends", "g++", "curl:amd64"])
    assert arguments[-2:] == ["g++", "curl:amd64"]
    assert "--no-remove" in arguments
    assert "Dpkg::Options::=--force-confold" in arguments


def test_apt_exec_discards_untrusted_environment(apt, monkeypatch):
    monkeypatch.setenv("APT_CONFIG", "/tmp/evil.conf")
    monkeypatch.setenv("DPKG_ROOT", "/tmp/evil")
    monkeypatch.setattr(apt.sys, "argv", ["apt", "install", "curl"])
    monkeypatch.setattr(apt.os, "geteuid", lambda: 0)
    monkeypatch.setattr(apt.os, "chdir", lambda path: None)
    calls = []
    monkeypatch.setattr(apt.os, "execve", lambda *args: calls.append(args))
    apt.main()
    executable, arguments, environment = calls[0]
    assert executable == "/usr/bin/apt-get"
    assert environment == {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root",
                           "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"}


def test_neurocommand_ownership_migration_does_not_follow_links(security, tmp_path, monkeypatch):
    module, calls = security
    checkout = tmp_path / "neurocommand"
    generated = checkout / "local/bin"
    generated.mkdir(parents=True)
    build = checkout / "build.sh"
    build.write_text("exit 99\n")
    launcher = generated / "update.sh"
    launcher.write_text("untouched\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("private\n")
    (checkout / "local/containers").symlink_to(outside, target_is_directory=True)
    (checkout / "file-link").symlink_to(sentinel)
    os.link(sentinel, checkout / "hard-link")
    monkeypatch.setattr(module, "NEUROCOMMAND", checkout)
    target = SimpleNamespace(pw_uid=os.getuid() + 1, pw_gid=os.getgid() + 1)
    changed = set()

    def record_chown(descriptor, uid, gid):
        assert (uid, gid) == (target.pw_uid, target.pw_gid)
        metadata = os.fstat(descriptor)
        changed.add(metadata.st_ino)

    monkeypatch.setattr(module.os, "fchown", record_chown)
    module.prepare_neurocommand(target)
    assert changed == {
        path.stat().st_ino for path in (checkout, checkout / "local", generated, build, launcher)
    }
    assert sentinel.read_text() == "private\n"
    assert launcher.read_text() == "untouched\n"
    assert calls == []


def test_neurocommand_matching_owner_needs_no_repair(security, tmp_path, monkeypatch):
    module, calls = security
    checkout = tmp_path / "neurocommand"
    checkout.mkdir()
    monkeypatch.setattr(module, "NEUROCOMMAND", checkout)

    def unexpected_chown(*args, **kwargs):
        pytest.fail("An already migrated checkout must not be chowned again")

    monkeypatch.setattr(module.os, "fchown", unexpected_chown)
    module.prepare_neurocommand(SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
    assert calls == []


def test_neurocommand_root_symlink_is_not_traversed(security, tmp_path, monkeypatch):
    module, calls = security
    outside = tmp_path / "outside"
    outside.mkdir()
    checkout = tmp_path / "neurocommand"
    checkout.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(module, "NEUROCOMMAND", checkout)

    def unexpected_chown(*args, **kwargs):
        pytest.fail("Checkout root symlink must not change outside ownership")

    monkeypatch.setattr(module.os, "fchown", unexpected_chown)
    module.prepare_neurocommand(SimpleNamespace(pw_uid=os.getuid() + 1, pw_gid=os.getgid() + 1))
    assert calls == []


@pytest.mark.parametrize("replacement", ["symlink", "hardlink"])
def test_neurocommand_ownership_rechecks_opened_file(security, tmp_path, monkeypatch, replacement):
    module, calls = security
    checkout = tmp_path / "neurocommand"
    checkout.mkdir()
    candidate = checkout / "candidate"
    candidate.write_text("menu\n")
    outside = tmp_path / "outside"
    outside.write_text("private\n")
    monkeypatch.setattr(module, "NEUROCOMMAND", checkout)
    original_open = os.open
    changed = set()

    def replace_before_open(path, flags, *args, **kwargs):
        if path == "candidate":
            candidate.unlink()
            if replacement == "symlink":
                candidate.symlink_to(outside)
            else:
                os.link(outside, candidate)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(module.os, "open", replace_before_open)
    monkeypatch.setattr(module.os, "fchown", lambda descriptor, *_: changed.add(os.fstat(descriptor).st_ino))
    module.prepare_neurocommand(SimpleNamespace(pw_uid=os.getuid() + 1, pw_gid=os.getgid() + 1))
    assert changed == {checkout.stat().st_ino}
    assert outside.read_text() == "private\n"
    assert calls == []


def record_owner_changes(module, monkeypatch, refuse=()):
    """Record (inode, uid, gid) for each change, and refuse it for the given paths."""
    changes = []
    refused = {path.stat().st_ino for path in refuse}
    real_stat = os.stat

    def change_owner(target, uid, gid):
        inode = real_stat(target).st_ino
        if inode in refused:
            raise PermissionError(errno.EPERM, "Operation not permitted", target)
        changes.append((inode, uid, gid))

    monkeypatch.setattr(module.os, "chown", change_owner)
    return changes


def inodes(*paths):
    return {path.lstat().st_ino for path in paths}


@pytest.mark.parametrize("linked_home", [False, True], ids=["direct-home", "symlinked-home"])
def test_cvmfs_cache_creates_directory_sets_home_mode_and_chowns_descriptors(
    security, tmp_path, monkeypatch, linked_home
):
    module, _ = security
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    real_home.chmod(0o700)
    if linked_home:
        home = tmp_path / "linked-home"
        home.symlink_to(real_home, target_is_directory=True)
    else:
        home = real_home
    cvmfs_uid = os.getuid() + 42
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=cvmfs_uid, pw_gid=cvmfs_uid)
    )
    changes = record_owner_changes(module, monkeypatch)
    module.prepare_cvmfs_cache(home)

    cache = real_home / "cvmfs_cache"
    assert cache.is_dir() and not cache.is_symlink()
    assert stat.S_IMODE(real_home.stat().st_mode) == 0o755
    assert changes == [(cache.stat().st_ino, cvmfs_uid, 0)]


def test_cvmfs_cache_existing_tree_chowns_bottom_up_and_skips_links(
    security, tmp_path, monkeypatch
):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    nested = cache / "00"
    nested.mkdir(parents=True)
    nested_file = nested / "entry"
    nested_file.write_text("cached\n")
    top_file = cache / "top.dat"
    top_file.write_text("meta\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("private\n")
    (cache / "dir-link").symlink_to(outside, target_is_directory=True)
    (cache / "file-link").symlink_to(sentinel)
    os.link(sentinel, cache / "hard-link")

    cvmfs_uid = os.getuid() + 42
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=cvmfs_uid, pw_gid=cvmfs_uid)
    )
    changes = record_owner_changes(module, monkeypatch)
    module.prepare_cvmfs_cache(home)

    order = [inode for inode, *_ in changes]
    assert {(uid, gid) for _, uid, gid in changes} == {(cvmfs_uid, 0)}
    assert set(order) == inodes(cache, nested, nested_file, top_file)
    assert order[-1] == cache.stat().st_ino
    assert order.index(nested_file.stat().st_ino) < order.index(nested.stat().st_ino)
    assert outside.stat().st_ino not in order
    assert sentinel.stat().st_ino not in order


def test_cvmfs_cache_repairs_wrong_owners_below_a_matching_directory(security, tmp_path, monkeypatch):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    nested = cache / "00"
    nested.mkdir(parents=True)
    wrong = nested / "wrong"
    wrong.write_text("cached\n")
    right = nested / "right"
    right.write_text("cached\n")
    cache_uid = os.getuid() + 42
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=cache_uid, pw_gid=cache_uid)
    )
    matching = inodes(cache, right)
    real_fstat = os.fstat

    def fstat_with_cache_owner(descriptor):
        info = real_fstat(descriptor)
        if info.st_ino not in matching:
            return info
        return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink, st_uid=cache_uid, st_gid=0)

    monkeypatch.setattr(module.os, "fstat", fstat_with_cache_owner)
    changes = record_owner_changes(module, monkeypatch)

    module.prepare_cvmfs_cache(home)

    assert {inode for inode, *_ in changes} - inodes(cache) == inodes(nested, wrong)


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can read every file")
def test_cvmfs_cache_repairs_entries_it_cannot_read(security, tmp_path, monkeypatch, capsys):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    closed = cache / "closed"
    nested = cache / "nested"
    closed.mkdir(parents=True)
    nested.mkdir()
    (closed / "entry").write_text("cached\n")
    files = [cache / "a-secret", nested / "secret", cache / "z-readable"]
    for path in files:
        path.write_text("cached\n")
    for path in files[:2]:
        path.chmod(0o000)
    closed.chmod(0o000)
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)
    )
    changes = record_owner_changes(module, monkeypatch)
    try:
        assert module.cvmfs_cache_command(home) == 0
    finally:
        closed.chmod(0o700)

    assert {inode for inode, *_ in changes} == inodes(cache, closed, nested, *files)
    assert "[WARN] Could not fully prepare CVMFS cache" in capsys.readouterr().err


def test_cvmfs_cache_continues_after_a_refused_change(security, tmp_path, monkeypatch, capsys):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    nested = cache / "nested"
    nested.mkdir(parents=True)
    paths = [nested / "a", nested / "refused", nested / "z", cache / "top"]
    for path in paths:
        path.write_text("cached\n")
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)
    )
    changes = record_owner_changes(module, monkeypatch, refuse=[nested / "refused"])

    assert module.cvmfs_cache_command(home) == 0

    assert {inode for inode, *_ in changes} == inodes(cache, nested, paths[0], paths[2], paths[3])
    assert "Operation not permitted: 'refused'" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("before", "after"),
    [(0o700, 0o755), (0o2770, 0o2755), (0o1777, 0o755), (0o000, 0o755), (0o2000, 0o2755)],
)
def test_cvmfs_cache_opens_home_and_keeps_group_inheritance(
    security, tmp_path, monkeypatch, before, after
):
    module, _ = security
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(before)
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid(), pw_gid=0)
    )
    changes = record_owner_changes(module, monkeypatch)

    module.prepare_cvmfs_cache(home)

    assert stat.S_IMODE(home.stat().st_mode) == after
    assert {inode for inode, *_ in changes} == inodes(home / "cvmfs_cache")


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can enter every directory")
def test_cvmfs_cache_refuses_a_link_in_a_home_it_cannot_enter(security, tmp_path, monkeypatch):
    module, _ = security
    outside = tmp_path / "outside"
    outside.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "cvmfs_cache").symlink_to(outside, target_is_directory=True)
    home.chmod(0o000)
    changes = record_owner_changes(module, monkeypatch)

    assert module.cvmfs_cache_command(home) == 1

    assert changes == []


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can list every directory")
@pytest.mark.parametrize("opens", [False, True], ids=["stays-closed", "opens-with-new-owner"])
def test_cvmfs_cache_repairs_directories_it_cannot_list_at_first(
    security, tmp_path, monkeypatch, capsys, opens
):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    nested = cache / "closed/nested"
    nested.mkdir(parents=True)
    entry = nested / "entry"
    entry.write_text("cached\n")
    everything = inodes(cache, cache / "closed", nested, entry)
    closed = [nested, cache / "closed", cache]
    for path in closed:
        path.chmod(0o000)
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)
    )
    top = cache.stat().st_ino
    changed = set()

    def change_owner(target, *_):
        info = os.stat(target)
        changed.add(info.st_ino)
        if opens and stat.S_ISDIR(info.st_mode):
            os.chmod(target, 0o700)

    monkeypatch.setattr(module.os, "chown", change_owner)
    try:
        assert module.cvmfs_cache_command(home) == 0
    finally:
        for path in reversed(closed):
            path.chmod(0o700)

    assert changed == (everything if opens else {top})
    assert ("[WARN]" in capsys.readouterr().err) is not opens


def test_cvmfs_cache_changes_owner_when_home_mode_cannot_change(
    security, tmp_path, monkeypatch, capsys
):
    module, _ = security
    home = tmp_path / "home"
    home.mkdir()

    def refuse_chmod(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)
    )
    monkeypatch.setattr(module.os, "chmod", refuse_chmod)
    changes = record_owner_changes(module, monkeypatch)

    assert module.cvmfs_cache_command(home) == 0

    assert {inode for inode, *_ in changes} == inodes(home / "cvmfs_cache")
    assert "[WARN] Could not make" in capsys.readouterr().err


@pytest.mark.parametrize(
    "kind",
    ["symlink-dir", "symlink-dangling", "file", "fifo"],
)
def test_cvmfs_cache_refuses_symlink_and_non_directory_without_traceback(
    security, tmp_path, monkeypatch, capsys, kind
):
    module, _ = security
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o700)
    cache = home / "cvmfs_cache"
    outside = tmp_path / "outside"
    if kind == "symlink-dir":
        outside.mkdir()
        (outside / "sentinel").write_text("keep\n")
        cache.symlink_to(outside, target_is_directory=True)
    elif kind == "symlink-dangling":
        cache.symlink_to(outside)
    elif kind == "file":
        cache.write_text("not a dir\n")
    else:
        os.mkfifo(cache)

    cvmfs_uid = os.getuid() + 42
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=cvmfs_uid, pw_gid=cvmfs_uid)
    )
    changes = record_owner_changes(module, monkeypatch)
    rc = module.cvmfs_cache_command(home)

    captured = capsys.readouterr()
    assert rc == 1
    assert changes == []
    assert "[WARN]" in captured.err
    assert "Traceback" not in captured.err
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    if kind == "symlink-dangling":
        assert not outside.exists()


def test_cvmfs_cache_replaced_by_symlink_after_open_leaves_target_unchanged(
    security, tmp_path, monkeypatch
):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    cache.mkdir(parents=True)
    entry = cache / "entry"
    entry.write_text("cached\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("private\n")
    moved = home / "moved_cache"

    cvmfs_uid = os.getuid() + 42
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=cvmfs_uid, pw_gid=cvmfs_uid)
    )
    orig_open = os.open
    replaced = False

    def swap_after_cache_open(path, flags, *args, **kwargs):
        nonlocal replaced
        descriptor = orig_open(path, flags, *args, **kwargs)
        if not replaced and path == "cvmfs_cache":
            replaced = True
            cache.rename(moved)
            cache.symlink_to(outside, target_is_directory=True)
        return descriptor

    monkeypatch.setattr(module.os, "open", swap_after_cache_open)
    changes = record_owner_changes(module, monkeypatch)

    module.prepare_cvmfs_cache(home)

    assert replaced
    assert cache.is_symlink()
    assert {inode for inode, *_ in changes} == inodes(moved, moved / "entry")


@pytest.mark.parametrize("kind", ["file", "directory"])
@pytest.mark.parametrize("race", ["vanish", "symlink", "hardlink", "fifo"])
def test_cvmfs_cache_skips_entries_that_vanish_or_change_during_walk(
    security, tmp_path, monkeypatch, capsys, race, kind
):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    cache.mkdir(parents=True)
    racing = cache / "racing"
    if kind == "file":
        racing.write_text("transient\n")
    else:
        racing.mkdir()
    stable = cache / "stable"
    stable.write_text("keep\n")
    outside = tmp_path / "outside"
    outside.write_text("private\n")
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)
    )
    original = racing.lstat().st_ino
    real_open = os.open

    def replace_before_open(path, flags, *args, **kwargs):
        if path == "racing" and racing.is_dir() and not racing.is_symlink():
            racing.rmdir()
        elif path == "racing" and racing.exists() and racing.lstat().st_ino == original:
            racing.unlink()
        if path == "racing" and not os.path.lexists(racing):
            if race == "symlink":
                racing.symlink_to(outside)
            elif race == "hardlink":
                os.link(outside, racing)
            elif race == "fifo":
                os.mkfifo(racing)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(module.os, "open", replace_before_open)
    changes = record_owner_changes(module, monkeypatch)

    assert module.cvmfs_cache_command(home) == 0

    assert {inode for inode, *_ in changes} == inodes(cache, stable)
    assert not capsys.readouterr().err


def test_cvmfs_cache_leaves_mounts_below_it_alone(security, tmp_path, monkeypatch):
    module, _ = security
    home = tmp_path / "home"
    cache = home / "cvmfs_cache"
    mounted = cache / "work/mounted"
    mounted.mkdir(parents=True)
    (mounted / "data").write_text("keep\n")
    mounted_file = cache / "mounted-file"
    mounted_file.write_text("keep\n")
    own_file = cache / "entry"
    own_file.write_text("cached\n")
    other_mount = {path.stat().st_ino for path in (mounted, mounted / "data", mounted_file)}
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)
    )
    monkeypatch.setattr(
        module, "mount_id", lambda descriptor: os.fstat(descriptor).st_ino in other_mount
    )
    changes = record_owner_changes(module, monkeypatch)

    assert module.cvmfs_cache_command(home) == 0

    assert {inode for inode, *_ in changes} == inodes(cache, cache / "work", own_file)


def test_mount_id_tells_mounts_apart(security, tmp_path):
    module, _ = security
    descriptors = [os.open(path, os.O_RDONLY) for path in (tmp_path, tmp_path.parent, "/proc")]
    try:
        same, parent, proc = map(module.mount_id, descriptors)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    assert same == parent != proc


@pytest.mark.skipif(os.geteuid() == 0, reason="Root can list every directory")
def test_cvmfs_cache_refuses_a_link_in_a_home_it_cannot_list(security, tmp_path, capsys):
    module, _ = security
    outside = tmp_path / "outside"
    outside.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "cvmfs_cache").symlink_to(outside, target_is_directory=True)
    home.chmod(0o111)
    try:
        assert module.cvmfs_cache_command(home) == 1
    finally:
        home.chmod(0o700)
    assert "[WARN] Refusing CVMFS cache" in capsys.readouterr().err


@pytest.mark.parametrize("problem", ["home-missing", "chown-unsupported", "no-cvmfs-user"])
def test_cvmfs_cache_lets_the_mount_try_when_preparation_is_incomplete(
    security, tmp_path, monkeypatch, capsys, problem
):
    module, _ = security
    home = tmp_path / "home"
    if problem != "home-missing":
        home.mkdir()

    def getpwnam(name):
        if problem == "no-cvmfs-user":
            raise KeyError(name)
        return SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)

    def unsupported_chown(*_args):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(module.pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(module.os, "chown", unsupported_chown)

    assert module.cvmfs_cache_command(home) == 0
    assert "[WARN] Could not fully prepare CVMFS cache" in capsys.readouterr().err


def test_cvmfs_cache_without_mount_ids_changes_only_the_cache_directory(
    security, tmp_path, monkeypatch, capsys
):
    module, _ = security
    home = tmp_path / "home"
    (home / "cvmfs_cache/nested").mkdir(parents=True)
    monkeypatch.setattr(
        module.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid() + 42, pw_gid=0)
    )
    monkeypatch.setattr(module.Path, "read_text", lambda _path: "pos:\t0\nflags:\t0\n")
    changes = record_owner_changes(module, monkeypatch)

    assert module.cvmfs_cache_command(home) == 0

    assert {inode for inode, *_ in changes} == inodes(home / "cvmfs_cache")
    assert "[WARN] Could not fully prepare CVMFS cache" in capsys.readouterr().err


def test_cvmfs_cache_command_line_refuses_a_linked_directory(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "cvmfs_cache").symlink_to(outside, target_is_directory=True)

    result = subprocess.run(
        ["/usr/bin/python3", "-I", str(repo_path("config/jupyter/startup_security.py")),
         "cvmfs-cache", str(home)],
        capture_output=True, text=True, timeout=10,
    )

    assert result.returncode == 1
    assert result.stderr.startswith("[WARN] Refusing CVMFS cache")
    assert "Traceback" not in result.stderr


@pytest.fixture
def rm_helper(tmp_path, monkeypatch):
    module = load_source_module(
        "neurodesktop_rm",
        "/usr/local/libexec/neurodesktop/sudo-bin/rm",
        "config/jupyter/neurodesktop_rm.py",
    )
    home = tmp_path / "home" / "jovyan"
    home.mkdir(parents=True)
    storage = tmp_path / "neurodesktop-storage"
    monkeypatch.setattr(module, "STORAGE_LINK", str(storage))
    acct = SimpleNamespace(pw_name="jovyan", pw_uid=1000, pw_gid=100, pw_dir=str(home))
    return module, acct, home, storage


def test_dockerfile_installs_scoped_rm_helper_outside_default_path():
    dockerfile = repo_path("Dockerfile").read_text()
    assert (
        "install -d -m 0755 -o root -g root /usr/local/libexec/neurodesktop/sudo-bin"
        in dockerfile
    )
    assert (
        "install -m 0755 -o root -g root /tmp/jupyter/neurodesktop_rm.py "
        "/usr/local/libexec/neurodesktop/sudo-bin/rm"
    ) in dockerfile
    assert "/usr/local/bin/rm" not in dockerfile


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--no-preserve-root", "/home/jovyan/foo"],
        ["-i", "/home/jovyan/foo"],
        ["-I", "/home/jovyan/foo"],
        ["--interactive=always", "/home/jovyan/foo"],
        ["-x", "/home/jovyan/foo"],
        ["--unknown-flag", "/home/jovyan/foo"],
    ],
)
def test_rm_parse_arguments_rejects_unsupported_options_and_missing_operand(rm_helper, arguments):
    module, _, _, _ = rm_helper
    with pytest.raises(ValueError):
        module.parse_arguments(arguments)


def test_rm_parse_arguments_accepts_standard_flags_and_double_dash(rm_helper):
    module, _, _, _ = rm_helper
    opts = module.parse_arguments(
        ["-rfv", "--one-file-system", "--preserve-root", "--", "-leading-dash"]
    )
    assert opts.force is True
    assert opts.recursive is True
    assert opts.verbose is True
    assert opts.paths == ("-leading-dash",)
    force_empty = module.parse_arguments(["-f"])
    assert force_empty.force is True
    assert force_empty.paths == ()


def test_rm_resolve_invoking_account_rejects_missing_root_or_mismatched_sudo_env(
    rm_helper, monkeypatch
):
    module, _, _, _ = rm_helper
    current = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(module.os, "geteuid", lambda: 1000)
    assert module.main() == 1

    for bad_env in (
        {},
        {"SUDO_UID": ""},
        {"SUDO_UID": "abc"},
        {"SUDO_UID": "0", "SUDO_USER": "root"},
        {"SUDO_UID": str(current.pw_uid), "SUDO_USER": "nonexistent-user-xyz"},
    ):
        with pytest.raises(PermissionError):
            module.resolve_invoking_account(bad_env)

    if current.pw_uid > 0:
        resolved = module.resolve_invoking_account(
            {"SUDO_UID": str(current.pw_uid), "SUDO_USER": current.pw_name}
        )
        assert resolved.pw_uid == current.pw_uid


def test_rm_removes_nested_trees_relative_paths_and_storage_entries(rm_helper, capsys):
    module, acct, home, storage = rm_helper
    nested = home / "benchmark_v0.4" / ".dicom2nifti_original" / "dicom_trials"
    (nested / "sub").mkdir(parents=True)
    (nested / "sub" / "scan.dcm").write_text("data")
    (nested / "top.txt").write_text("top")

    assert module.run_rm(["-rf", "-v", "--", str(nested)], account=acct) == 0
    assert not nested.exists()
    assert (home / "benchmark_v0.4" / ".dicom2nifti_original").is_dir()
    out = capsys.readouterr().out
    assert "removed directory" in out

    # Relative path with leading '..' staying inside home
    work = home / "work" / "sub"
    sibling = home / "work" / "old.txt"
    work.mkdir(parents=True)
    sibling.write_text("old")
    assert module.run_rm(["../old.txt"], account=acct, cwd=str(work)) == 0
    assert not sibling.exists()

    # Empty directory requires -d or -r
    empty_dir = home / "empty"
    empty_dir.mkdir()
    assert module.run_rm([str(empty_dir)], account=acct) == 1
    assert empty_dir.is_dir()
    assert module.run_rm(["-d", str(empty_dir)], account=acct) == 0
    assert not empty_dir.exists()

    # Nonexistent target inside home: succeeds with -f, fails without -f
    missing = home / "does-not-exist"
    assert module.run_rm(["-f", str(missing)], account=acct) == 0
    assert module.run_rm([str(missing)], account=acct) == 1

    # Separate /neurodesktop-storage directory
    storage.mkdir()
    storage_dir = storage / "run1"
    storage_dir.mkdir()
    (storage_dir / "output.nii").write_text("nii")
    assert module.run_rm(["-rf", str(storage_dir)], account=acct) == 0
    assert not storage_dir.exists()
    assert storage.is_dir()


def test_rm_supports_trusted_storage_symlink_and_blocks_user_symlink_chain(
    rm_helper, tmp_path, monkeypatch
):
    module, acct, home, storage = rm_helper
    home_storage = home / "neurodesktop-storage"
    home_storage.mkdir()
    target_file = home_storage / "artifact.bin"
    target_file.write_text("x")
    storage.symlink_to(home_storage, target_is_directory=True)

    # Trusted root-owned storage symlink pointing to real home/neurodesktop-storage works
    monkeypatch.setattr(module, "TRUSTED_LINK_UIDS", frozenset({0, os.getuid()}))
    assert module.run_rm(["-f", str(storage / "artifact.bin")], account=acct) == 0
    assert not target_file.exists()
    # Deleting the storage root itself is refused via either path
    assert module.run_rm(["-rf", str(storage)], account=acct) == 1
    assert module.run_rm(["-rf", str(home_storage)], account=acct) == 1
    assert home_storage.is_dir()

    # Attack: user replaces home/neurodesktop-storage with a symlink to an outside directory.
    outside = tmp_path / "outside-etc"
    outside.mkdir()
    secret = outside / "passwd"
    secret.write_text("root:x:0:0")
    home_storage.rmdir()
    home_storage.symlink_to(outside, target_is_directory=True)

    # Only UID 0 is trusted for symlink traversal; simulate user-owned home/neurodesktop-storage
    # while /neurodesktop-storage itself is owned by root (0).
    orig_lstat = module.os.lstat
    storage_lstat = orig_lstat(storage)

    def fake_lstat(path, *args, **kwargs):
        result = orig_lstat(path, *args, **kwargs)
        is_root_storage_link = (result.st_dev, result.st_ino) == (
            storage_lstat.st_dev,
            storage_lstat.st_ino,
        )
        return SimpleNamespace(
            st_mode=result.st_mode,
            st_uid=0 if is_root_storage_link else 1000,
            st_dev=result.st_dev,
            st_ino=result.st_ino,
        )

    monkeypatch.setattr(module, "TRUSTED_LINK_UIDS", frozenset({0}))
    monkeypatch.setattr(module.os, "lstat", fake_lstat)
    assert module.run_rm(["-rf", str(storage / "passwd")], account=acct) == 1
    assert secret.read_text() == "root:x:0:0"


def test_rm_never_follows_symlinks_or_escapes_allowed_roots(rm_helper, tmp_path):
    module, acct, home, storage = rm_helper
    storage.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("keep")

    sibling_home = tmp_path / "home" / "jovyan2"
    sibling_home.mkdir(parents=True)
    sibling_file = sibling_home / "victim.txt"
    sibling_file.write_text("keep")

    escape = home / "escape"
    escape.symlink_to(outside, target_is_directory=True)

    # Traversing through a symlink, trailing slash on symlink, sibling prefix, '..' escape,
    # '.', '..', root itself, and outside paths must all be rejected (even with -rf).
    for bad_path in (
        str(escape / "secret.txt"),
        str(escape) + "/",
        str(escape / ".." / "secret.txt"),
        str(secret),
        str(tmp_path / "outside" / "nonexistent"),
        str(sibling_file),
        str(home),
        str(home) + "/",
        str(home / "."),
        str(home / "sub" / ".."),
        str(home / ".." / "outside" / "secret.txt"),
        str(storage),
        "/",
    ):
        assert module.run_rm(["-rf", bad_path], account=acct) == 1, bad_path

    # Relative escapes from home or from outside cwd
    assert module.run_rm(["-rf", "../jovyan2/victim.txt"], account=acct, cwd=str(home)) == 1
    assert module.run_rm(["-rf", "secret.txt"], account=acct, cwd=str(outside)) == 1
    assert module.run_rm(["-rf", "."], account=acct, cwd=str(home)) == 1
    assert module.run_rm(["-rf", ".."], account=acct, cwd=str(home)) == 1

    # Unlinking the symlink itself (no trailing slash) removes only the symlink, not outside
    assert module.run_rm(["-f", str(escape)], account=acct) == 0
    assert not escape.is_symlink()
    assert secret.read_text() == "keep"
    assert sibling_file.read_text() == "keep"

    # Recursive removal of a directory containing a symlink to outside leaves outside untouched
    wrapper_dir = home / "with_link"
    wrapper_dir.mkdir()
    (wrapper_dir / "link").symlink_to(outside, target_is_directory=True)
    assert module.run_rm(["-rf", str(wrapper_dir)], account=acct) == 0
    assert not wrapper_dir.exists()
    assert secret.read_text() == "keep"

    # Mixed valid + invalid paths must fail before deleting the valid path
    keep_me = home / "keep_me.txt"
    keep_me.write_text("intact")
    assert module.run_rm(["-rf", str(keep_me), str(secret)], account=acct) == 1
    assert keep_me.read_text() == "intact"


def test_rm_refuses_mount_points_and_nested_mount_crossings(rm_helper, monkeypatch):
    module, acct, home, _ = rm_helper
    mount_dir = home / "mounted_vol"
    mount_dir.mkdir()
    parent_tree = home / "container_dir"
    nested_mount = parent_tree / "sub_mount"
    nested_mount.mkdir(parents=True)
    nested_file = nested_mount / "keep.txt"
    nested_file.write_text("keep")

    mount_ino = mount_dir.stat().st_ino
    nested_ino = nested_mount.stat().st_ino
    orig_lstat = module.os.lstat
    orig_fstat = module.os.fstat

    def patched_stat(result):
        if result.st_ino in (mount_ino, nested_ino):
            return SimpleNamespace(
                st_mode=result.st_mode,
                st_dev=result.st_dev + 999,
                st_ino=result.st_ino,
                st_uid=result.st_uid,
            )
        return result

    monkeypatch.setattr(module.os, "lstat", lambda *a, **kw: patched_stat(orig_lstat(*a, **kw)))
    monkeypatch.setattr(module.os, "fstat", lambda fd: patched_stat(orig_fstat(fd)))

    assert module.run_rm(["-rf", str(mount_dir)], account=acct) == 1
    assert mount_dir.is_dir()

    assert module.run_rm(["-rf", str(parent_tree)], account=acct) == 1
    assert nested_file.read_text() == "keep"
