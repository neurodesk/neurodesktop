import json
import subprocess
import sys

import pytest
from pathlib import Path

from testlib import repo_path


SCRIPT = repo_path("scripts/audit_image_versions.py")


def run_audit(dockerfile: Path, fixtures: Path):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--dockerfile",
            str(dockerfile),
            "--offline-fixtures",
            str(fixtures),
            "--format",
            "json",
        ],
        text=True,
        capture_output=True,
        check=False,
    )


def test_offline_audit_reports_latest_upstream_and_latest_compatible(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        """\
ARG BASE_IMAGE_TAG=2026-09-07
FROM quay.io/jupyter/base-notebook:${BASE_IMAGE_TAG}
ARG JUPYTER_AI_VERSION=3.1.2
RUN pip install jupyter_ai==${JUPYTER_AI_VERSION} "mcp>=1.28.1,<2"
""",
        encoding="utf-8",
    )
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(
        json.dumps(
            {
                "oci:quay.io/jupyter/base-notebook": ["2026-09-07"],
                "pypi:jupyter-ai": ["3.1.2", "3.2.0"],
                "pypi:mcp": ["1.28.1", "1.30.0", "2.2.0"],
            }
        ),
        encoding="utf-8",
    )

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    by_key = {row["key"]: row for row in report["dependencies"]}
    assert by_key["pypi:jupyter-ai"]["status"] == "update-available"
    assert by_key["pypi:mcp"] == {
        "current": ">=1.28.1,<2",
        "key": "pypi:mcp",
        "latest_compatible": "1.30.0",
        "latest_upstream": "2.2.0",
        "source": f"{dockerfile}:4",
        "status": "compatible-update-available",
        "why": "Notebook Intelligence still imports MCP's v1 FastMCP API.",
    }


def test_offline_mode_never_falls_back_to_network(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("ARG UV_VERSION=0.12.3\n", encoding="utf-8")
    fixtures = tmp_path / "releases.json"
    fixtures.write_text("{}\n", encoding="utf-8")

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 2
    report = json.loads(completed.stdout)
    assert report["errors"] == ["missing offline releases for pypi:uv"]


def test_user_facing_package_wins_over_infrastructure_dependency(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        """\
ARG SNAKEMAKE_VERSION=9.26.1
RUN pip install snakemake==${SNAKEMAKE_VERSION} "packaging==25.0"
""",
        encoding="utf-8",
    )
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(
        json.dumps(
            {
                "pypi:snakemake": ["9.15.0", "9.26.1"],
                "pypi:packaging": ["25.0", "26.3"],
            }
        ),
        encoding="utf-8",
    )

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    by_key = {row["key"]: row for row in report["dependencies"]}
    assert by_key["pypi:snakemake"]["status"] == "current"
    assert by_key["pypi:packaging"]["status"] == "held"
    assert by_key["pypi:packaging"]["latest_compatible"] == "25.0"


def test_new_version_argument_fails_closed(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("ARG SURPRISE_VERSION=1.2.3\n", encoding="utf-8")
    fixtures = tmp_path / "releases.json"
    fixtures.write_text("{}\n", encoding="utf-8")

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 2
    report = json.loads(completed.stdout)
    assert report["errors"] == [
        f"untracked direct version declaration ARG SURPRISE_VERSION at {dockerfile}:1"
    ]


def test_root_dockerfile_has_no_untracked_supported_declarations(tmp_path):
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(
        json.dumps({key: ["0"] for key in _catalog_keys()}), encoding="utf-8"
    )

    completed = run_audit(repo_path("Dockerfile"), fixtures)

    report = json.loads(completed.stdout)
    assert not [error for error in report["errors"] if error.startswith("untracked")]


def _catalog_entries():
    namespace = {}
    exec(SCRIPT.read_text(encoding="utf-8"), namespace)
    return namespace["CATALOG"]


def _catalog_keys() -> list[str]:
    return sorted({entry.key for entry in _catalog_entries()})


def test_jupyter_ai_dependencies_keep_compatible_minor_lines(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "RUN pip install jupyter-ai-acp-client==0.3.4 "
        "jupyter-ai-chat-commands==0.0.4 "
        "jupyter-ai-persona-manager==0.2.3 "
        "jupyter-ai-router==0.1.2 "
        "jupyter-ai-tools==0.7.0 "
        "jupyter-server-mcp==0.3.0 "
        "jupyterlab-chat==0.25.3 "
        "jupyterlab-commands-toolkit==0.2.0\n"
    )
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(json.dumps({
        "pypi:jupyter-ai-acp-client": ["0.3.4", "0.4.0"],
        "pypi:jupyter-ai-chat-commands": ["0.0.4", "0.1.0"],
        "pypi:jupyter-ai-persona-manager": ["0.2.3", "0.4.0"],
        "pypi:jupyter-ai-router": ["0.1.1", "0.1.2", "0.2.0"],
        "pypi:jupyter-ai-tools": ["0.7.0", "0.8.0"],
        "pypi:jupyter-server-mcp": ["0.3.0", "0.4.1"],
        "pypi:jupyterlab-chat": ["0.25.3", "0.26.2"],
        "pypi:jupyterlab-commands-toolkit": ["0.2.0", "0.3.1"],
    }))

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 0, completed.stderr
    rows = {row["key"]: row for row in json.loads(completed.stdout)["dependencies"]}
    expected_compatible = {
        "pypi:jupyter-ai-acp-client": "0.3.4",
        "pypi:jupyter-ai-chat-commands": "0.0.4",
        "pypi:jupyter-ai-persona-manager": "0.2.3",
        "pypi:jupyter-ai-router": "0.1.2",
        "pypi:jupyter-ai-tools": "0.7.0",
        "pypi:jupyter-server-mcp": "0.3.0",
        "pypi:jupyterlab-chat": "0.25.3",
        "pypi:jupyterlab-commands-toolkit": "0.2.0",
    }
    for key, version in expected_compatible.items():
        assert rows[key]["status"] == "held"
        assert rows[key]["latest_compatible"] == version


@pytest.mark.parametrize("name,current,releases", [
    ("jupyter-ai-acp-client", "0.4.0", ["0.3.4", "0.4.0"]),
    ("jupyter-ai-chat-commands", "0.1.0", ["0.0.4", "0.1.0"]),
    ("jupyter-ai-persona-manager", "0.4.0", ["0.2.3", "0.4.0"]),
    ("jupyter-ai-router", "0.2.0", ["0.1.2", "0.2.0"]),
    ("jupyter-ai-tools", "0.6.0", ["0.6.0", "0.7.0", "0.8.0"]),
    ("jupyter-ai-tools", "0.8.0", ["0.7.0", "0.8.0"]),
    ("jupyter-server-mcp", "0.2.1", ["0.2.1", "0.3.0", "0.4.0"]),
    ("jupyter-server-mcp", "0.4.0", ["0.3.0", "0.4.0"]),
    ("jupyterlab-chat", "0.24.0", ["0.24.0", "0.25.3", "0.26.2"]),
    ("jupyterlab-chat", "0.26.2", ["0.25.3", "0.26.2"]),
    ("jupyterlab-commands-toolkit", "0.1.0", ["0.1.0", "0.2.0", "0.3.0"]),
    ("jupyterlab-commands-toolkit", "0.3.0", ["0.2.0", "0.3.0"]),
])
def test_audit_rejects_pins_outside_jupyter_ai_dependency_ranges(
    tmp_path, name, current, releases
):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(f"RUN pip install {name}=={current}\n")
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(json.dumps({f"pypi:{name}": releases}))

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 2, completed.stdout
    report = json.loads(completed.stdout)
    assert report["dependencies"] == []
    assert len(report["errors"]) == 1
    assert f"declared version =={current} violates compatibility constraint" in report["errors"][0]


def test_bundled_code_server_security_pins_use_npm_authority(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("ARG SHELL_QUOTE_VERSION=1.10.0\nARG PROXY_ADDR_VERSION=2.0.7\n")
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(json.dumps({
        "npm:shell-quote": ["1.10.0", "1.12.0"],
        "npm:proxy-addr": ["2.0.7", "2.0.8"],
    }))

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 0, completed.stdout
    rows = {row["key"]: row for row in json.loads(completed.stdout)["dependencies"]}
    for name, current, latest in (
        ("shell-quote", "1.10.0", "1.12.0"),
        ("proxy-addr", "2.0.7", "2.0.8"),
    ):
        assert rows[f"npm:{name}"]["current"] == current
        assert rows[f"npm:{name}"]["latest_upstream"] == latest
        assert rows[f"npm:{name}"]["status"] == "update-available"


def test_bundled_code_server_cross_spawn_pin_stays_on_compatible_npm_line(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text('ARG CROSS_SPAWN_VERSION="7.1.2"\n')
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(json.dumps({"npm:cross-spawn": ["7.0.6", "7.1.2", "8.0.0"]}))

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 0, completed.stdout
    row = json.loads(completed.stdout)["dependencies"][0]
    assert row["key"] == "npm:cross-spawn"
    assert row["current"] == "7.1.2"
    assert row["latest_compatible"] == "7.1.2"
    assert row["latest_upstream"] == "8.0.0"
    assert row["status"] == "held"


def test_mdhtml_constraint_holds_below_incompatible_0_3_line(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text('RUN pip install nbdev "mdhtml<0.3"\n', encoding="utf-8")
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(
        json.dumps({"pypi:mdhtml": ["0.2.5", "0.3.0", "0.3.2"]}),
        encoding="utf-8",
    )

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 0, completed.stdout
    row = json.loads(completed.stdout)["dependencies"][0]
    assert row["key"] == "pypi:mdhtml"
    assert row["current"] == "<0.3"
    assert row["latest_compatible"] == "0.2.5"
    assert row["latest_upstream"] == "0.3.2"
    assert row["status"] == "held"


def test_fastcore_constraint_holds_below_incompatible_2_3_48_release(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text('RUN pip install nbdev "fastcore<2.3.48"\n', encoding="utf-8")
    fixtures = tmp_path / "releases.json"
    fixtures.write_text(
        json.dumps({"pypi:fastcore": ["2.3.47", "2.3.48", "2.3.49"]}),
        encoding="utf-8",
    )

    completed = run_audit(dockerfile, fixtures)

    assert completed.returncode == 0, completed.stdout
    row = json.loads(completed.stdout)["dependencies"][0]
    assert row["key"] == "pypi:fastcore"
    assert row["current"] == "<2.3.48"
    assert row["latest_compatible"] == "2.3.47"
    assert row["latest_upstream"] == "2.3.49"
    assert row["status"] == "held"
