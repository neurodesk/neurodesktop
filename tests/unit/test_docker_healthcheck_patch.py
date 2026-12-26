import json
import subprocess
import sys

import pytest

from testlib import repo_path


@pytest.fixture
def healthcheck(tmp_path):
    script = tmp_path / "docker_healthcheck.py"
    script.write_text(
        """\
import json
import sys
from pathlib import Path

class RuntimeDirectory:
    def glob(self, pattern):
        # Match the enumeration order that triggered the false failure.
        return iter(sorted(Path(sys.argv[1]).glob(pattern), reverse=True))

runtime_dir = RuntimeDirectory()
json_file = next(runtime_dir.glob("*server-*.json"))
print(json.loads(json_file.read_text())["url"] + "api")
""",
        encoding="utf-8",
    )
    return script


def run_patch(script):
    patch = repo_path("config/jupyter/patch_docker_healthcheck.py")
    return subprocess.run([sys.executable, str(patch), str(script)], capture_output=True, text=True)


def test_patched_healthcheck_selects_jupyter_when_mcp_record_comes_first(healthcheck, tmp_path):
    mcp = tmp_path / "jpserver-mcp-42.json"
    notebook = tmp_path / "jpserver-42.json"
    mcp.write_text(json.dumps({"url": "http://localhost:3001/mcp"}), encoding="utf-8")
    notebook.write_text(json.dumps({"url": "http://localhost:9000/user/alice/"}), encoding="utf-8")
    command = [sys.executable, str(healthcheck), str(tmp_path)]

    before = subprocess.run(command, check=True, capture_output=True, text=True)
    assert before.stdout.strip() == "http://localhost:3001/mcpapi"

    assert run_patch(healthcheck).returncode == 0
    patched = healthcheck.read_bytes()
    assert run_patch(healthcheck).returncode == 0
    assert healthcheck.read_bytes() == patched
    after = subprocess.run(command, check=True, capture_output=True, text=True)
    assert after.stdout.strip() == "http://localhost:9000/user/alice/api"

    notebook.unlink()
    missing = subprocess.run(command, capture_output=True, text=True)
    assert missing.returncode != 0
    assert "StopIteration" in missing.stderr
    assert not missing.stdout


def test_patch_reports_upstream_selector_changes(healthcheck):
    healthcheck.write_text("# Different upstream implementation\n", encoding="utf-8")
    original = healthcheck.read_bytes()
    result = run_patch(healthcheck)
    assert result.returncode != 0
    assert "runtime-file selector changed" in result.stderr
    assert healthcheck.read_bytes() == original


def _parse_duration_seconds(raw: str) -> int:
    total = 0
    num = ""
    units = {"s": 1, "m": 60, "h": 3600}
    for ch in raw:
        if ch.isdigit():
            num += ch
        elif ch in units and num:
            total += int(num) * units[ch]
            num = ""
        else:
            raise ValueError(f"Unsupported duration format: {raw!r}")
    if num or total <= 0:
        raise ValueError(f"Unsupported duration format: {raw!r}")
    return total


def test_dockerfile_healthcheck_fits_slow_first_start_and_reports_failures():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    healthchecks = [
        line.strip()
        for line in dockerfile.splitlines()
        if line.strip().startswith("HEALTHCHECK ")
    ]
    assert len(healthchecks) == 1, healthchecks
    line = healthchecks[0]
    assert "CMD /usr/bin/python3 -I /opt/neurodesktop/glass/healthcheck.py || exit 1" in line

    options = {}
    for token in line.split("CMD", 1)[0].split()[1:]:
        key, value = token.split("=", 1)
        options[key] = value

    # Slow first starts (e.g. cold WSL disk cache) must stay "starting" rather
    # than tripping "unhealthy". Docker 25+ polls every 5s during start-period
    # without needing --start-interval, which older OCI builders reject.
    assert _parse_duration_seconds(options["--start-period"]) >= 300
    assert "--start-interval" not in options
    assert _parse_duration_seconds(options["--timeout"]) >= 10
    assert _parse_duration_seconds(options["--interval"]) <= 60
    assert int(options["--retries"]) >= 3
