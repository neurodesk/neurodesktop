"""Execute the workflow's input handling with a fake registry response."""

import json
import os
import subprocess
import sys

import pytest
import yaml

from testlib import repo_path


BASE = "ghcr.io/neurodesk/neurodesktop@sha256:" + "a" * 64


def run_inputs(tmp_path, base="", tag="", registry_ok=True):
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\nprintf \'{"digest":"sha256:' + 'a' * 64 + '"}\\n\'\n'
        if registry_ok else '#!/bin/sh\nexit 1\n'
    )
    docker.chmod(0o755)
    workflow = yaml.safe_load(repo_path(".github/workflows/release-kasm.yml").read_text())
    step = next(s for s in workflow["jobs"]["release"]["steps"] if s.get("id") == "inputs")
    env = {
        **os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "IMAGE_OWNER": "NeuroDesk", "RUN_NUMBER": "42",
        "BASE_IMAGE": base, "RELEASE_TAG": tag,
        "GITHUB_OUTPUT": str(tmp_path / "output"), "GITHUB_ENV": str(tmp_path / "env"),
    }
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=repo_path("."), env=env, capture_output=True, text=True)


def test_defaults_resolve_digest_and_generate_owner_normalized_tag(tmp_path):
    result = run_inputs(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "env").read_text() == f"BASE_IMAGE={BASE}\n"
    output = (tmp_path / "output").read_text()
    assert "image=ghcr.io/neurodesk/neurodesktop-kasm:1.19.0-" in output
    assert output.count(".42\n") == 2


def test_explicit_digest_does_not_require_tag_lookup(tmp_path):
    result = run_inputs(tmp_path, BASE, "1.19.0-20260921.1", registry_ok=False)
    assert result.returncode == 0, result.stderr
    assert "tag=1.19.0-20260921.1\n" in (tmp_path / "output").read_text()


@pytest.mark.parametrize("base,tag", [("neurodesktop:local", ""), (BASE, "latest"), (BASE, "bad\ninjected=value")])
def test_invalid_inputs_do_not_write_github_environment(tmp_path, base, tag):
    assert run_inputs(tmp_path, base, tag).returncode != 0
    assert not (tmp_path / "env").exists()


def test_registry_failure_prevents_build_configuration(tmp_path):
    assert run_inputs(tmp_path, registry_ok=False).returncode != 0
    assert not (tmp_path / "output").exists()


def test_release_git_tag_becomes_container_tag(tmp_path):
    result = run_inputs(tmp_path, BASE, "kasm-1.19.0-20260921.1", registry_ok=False)
    assert result.returncode == 0, result.stderr
    assert "tag=1.19.0-20260921.1\n" in (tmp_path / "output").read_text()


def test_submission_upload_preserves_hidden_source_without_uploading_checkout():
    workflow = yaml.safe_load(repo_path(".github/workflows/release-kasm.yml").read_text())
    upload = next(s for s in workflow["jobs"]["release"]["steps"] if s.get("name") == "Upload submission and evidence")
    assert upload["with"]["include-hidden-files"] is True
    assert upload["with"]["path"].split() == ["submission/", "evidence/"]


# Like `trivy convert`: prints the findings and fails only if an exit code is set.
FAKE_TRIVY = """#!{python}
import argparse, json
parser = argparse.ArgumentParser()
parser.add_argument("command", choices=["convert"])
for option in ("--format", "--scanners", "--severity"):
    parser.add_argument(option, required=True)
parser.add_argument("--exit-code", type=int, default=0)
parser.add_argument("report")
args = parser.parse_args()
found = [item for result in json.load(open(args.report))["Results"]
         for kind in ("Vulnerabilities", "Secrets") for item in result.get(kind, [])
         if item["Severity"] in args.severity.split(",")]
print(args.format, args.scanners, found)
raise SystemExit(args.exit_code if found else 0)
"""


@pytest.mark.parametrize("result,code", [
    ({"Vulnerabilities": [{"VulnerabilityID": "CVE-2026-146259", "Severity": "CRITICAL"}]}, 1),
    ({"Secrets": [{"RuleID": "private-key", "Severity": "CRITICAL"}]}, 1),
    ({}, 0),
])
def test_critical_findings_stop_the_release_and_appear_in_the_log(tmp_path, result, code):
    steps = yaml.safe_load(repo_path(".github/workflows/release-kasm.yml").read_text())["jobs"]["release"]["steps"]
    order = [step.get("name") for step in steps]
    scan = order.index("Scan release candidate")
    gate = steps[scan + 1]
    assert gate["name"] == "Reject critical findings"
    assert scan + 1 < order.index("Assemble submission materials") < order.index("Publish tested image")
    assert not {"if", "continue-on-error"} & (gate.keys() | steps[scan].keys())

    trivy = tmp_path / "trivy"
    trivy.write_text(FAKE_TRIVY.replace("{python}", sys.executable))
    trivy.chmod(0o755)
    report = tmp_path / steps[scan]["with"]["output"]
    report.parent.mkdir()
    report.write_text(json.dumps({"Results": [result]}))
    run = subprocess.run(["bash", "-e", "-c", gate["run"]], cwd=tmp_path, capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert run.returncode == code, run.stderr
    assert run.stdout.startswith("table vuln,secret ")
    assert ("CRITICAL" in run.stdout) == bool(code)
