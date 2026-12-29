"""Regression tests for CVMFS endpoints and health-check orchestration."""

import datetime
import os
import subprocess

import pytest
import yaml

from testlib import repo_path, resolve_source


IHEP_HOST = "cvmfs-stratum-one.ihep.ac.cn"
IHEP_ENDPOINT = f"{IHEP_HOST}:8000"
BNL_CDN_HOST = "s1bnl-cvmfs.openhtc.io"
BNL_CDN_ENDPOINT = f"{BNL_CDN_HOST}:8080"
ORIGIN = "stratum0.neurodesk.cloud.edu.au"
WORKFLOW_PATH = repo_path(".github/workflows/test-cvmfs.yml")


def test_health_workflow_uses_only_checkout_credentials():
    """Public mirror checks need no repository writes or injected secrets."""
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(source)

    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in source


def test_ihep_stratum_one_uses_its_published_service_port_everywhere():
    """Clients and monitoring must not silently probe IHEP on HTTP port 80."""
    selector = resolve_source(
        "/opt/neurodesktop/cvmfs_server_select.sh",
        "config/jupyter/cvmfs_server_select.sh",
    ).read_text(encoding="utf-8")
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert f"http://{IHEP_ENDPOINT}" in selector
    assert f'"{IHEP_ENDPOINT}"' in workflow

    assert f"http://{IHEP_HOST}\n" not in selector
    assert f'"{IHEP_HOST}"' not in workflow


def test_bnl_cdn_uses_its_published_service_port_everywhere():
    """Clients and monitoring must probe BNL openhtc.io on its published port 8080."""
    selector = resolve_source(
        "/opt/neurodesktop/cvmfs_server_select.sh",
        "config/jupyter/cvmfs_server_select.sh",
    ).read_text(encoding="utf-8")
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert f"http://{BNL_CDN_ENDPOINT}" in selector
    assert f'"{BNL_CDN_ENDPOINT}"' in workflow

    assert f"http://{BNL_CDN_HOST}\n" not in selector
    assert f'"{BNL_CDN_HOST}"' not in workflow


def test_replica_checks_wait_for_a_complete_authoritative_repository():
    """An unpublished desired artifact must produce one actionable failure."""
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    retry_setting = "CVMFS_INVENTORY_REPLICA_RETRY"
    assert retry_setting not in workflow.get("env", {})
    origin_job = jobs["test_cvmfs_origin"]
    origin_step = next(
        step
        for step in origin_job["steps"]
        if step.get("name")
        == "check if the authoritative CVMFS repository is online and complete"
    )

    assert origin_step["run"].split()[-1] == ORIGIN
    assert "strategy" not in origin_job
    assert retry_setting not in origin_job.get("env", {})
    assert retry_setting not in origin_step.get("env", {})
    assert not origin_job.get("continue-on-error", False)
    assert not origin_step.get("continue-on-error", False)
    for job_name in ("test_cvmfs", "test_cvmfs_1_2_3"):
        job = jobs[job_name]
        assert job["needs"] == "test_cvmfs_origin"
        assert job["env"][retry_setting] == "true"
        assert job.get("if", "success()") == "success()"

    replicas = jobs["test_cvmfs"]["strategy"]["matrix"]["cvmfs-servers"]
    assert ORIGIN not in replicas
    assert len(replicas) == len(set(replicas))


def _replica_job():
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]["test_cvmfs"]


@pytest.mark.parametrize("server,today,paused", [
    ("mirror.example.org", "2027-01-01", True),
    ("mirror.example.org:8000", "2026-12-31", True),
    ("mirror.example.org", "2027-01-02", False),
    ("other-mirror.example.org", "2026-12-31", False),
    ("example.org", "2026-12-31", False),
])
def test_planned_outage_pauses_only_the_named_mirror_until_its_last_day(tmp_path, server, today, paused):
    steps = _replica_job()["steps"]
    lookup = next(step for step in steps if step.get("id") == "outage")
    download = next(
        step for step in steps if step.get("uses", "").startswith("actions/download-artifact@")
    )
    check = next(step for step in steps if "test_cvmfs.sh" in step.get("run", ""))
    fake_date = tmp_path / "date"
    fake_date.write_text(f'#!/bin/sh\n[ "$*" = "-u +%F" ] && echo {today}\n')
    fake_date.chmod(0o755)
    output = tmp_path / "output"
    output.touch()
    result = subprocess.run(
        ["bash", "-e", "-c", lookup["run"]], capture_output=True, text=True, check=True, timeout=30,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output), "SERVER": server,
             "CVMFS_PLANNED_OUTAGES": "mirror.example.org 2027-01-01\nmirror.example.org:8000 2027-01-01\n"},
    )
    assert output.read_text() == ("active=true\n" if paused else "")
    assert ("::warning" in result.stdout and server in result.stdout) == paused
    # The check must be skipped, not passed, so that it cannot close an outage issue.
    assert download["if"] == f"steps.{lookup['id']}.outputs.active != 'true'"
    assert check["if"] == f"steps.{lookup['id']}.outputs.active != 'true'"
    assert "test_cvmfs.sh" in check["run"]


def test_origin_shares_validated_inventory_snapshot_with_downstream_jobs():
    """Downstream jobs reuse Stratum 0's validated inventory instead of re-fetching."""
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    origin_steps = jobs["test_cvmfs_origin"]["steps"]
    origin_check = next(
        step
        for step in origin_steps
        if step.get("name")
        == "check if the authoritative CVMFS repository is online and complete"
    )
    upload = next(
        step
        for step in origin_steps
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    saved_path = origin_check["env"]["CVMFS_INVENTORY_OUTPUT"]
    assert upload["with"]["path"] == saved_path
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] == 7
    artifact_name = upload["with"]["name"]
    filename = saved_path.rsplit("/", 1)[-1]

    for job_name, script in (
        ("test_cvmfs", "test_cvmfs.sh"),
        ("test_cvmfs_1_2_3", "test_cvmfs_1_2_3.sh"),
    ):
        steps = jobs[job_name]["steps"]
        download = next(
            step
            for step in steps
            if step.get("uses", "").startswith("actions/download-artifact@")
        )
        check = next(step for step in steps if script in step.get("run", ""))
        assert download["with"]["name"] == artifact_name
        download_dir = download["with"]["path"]
        assert check["env"]["CVMFS_INVENTORY_FILE"] == f"{download_dir}/{filename}"


def test_planned_outages_name_checked_mirrors_and_real_dates():
    job = _replica_job()
    for entry in job["env"].get("CVMFS_PLANNED_OUTAGES", "").splitlines():
        server, last_day = entry.split()
        assert server in job["strategy"]["matrix"]["cvmfs-servers"]
        assert datetime.date.fromisoformat(last_day).isoformat() == last_day


def test_selector_helper_is_installed_beside_shell_entry_point():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    assert "install -m 0644 /tmp/jupyter/cvmfs_server_select.py /opt/neurodesktop/cvmfs_server_select.py" in dockerfile


def test_fnal_is_in_the_default_candidate_pool():
    selector = resolve_source(
        "/opt/neurodesktop/cvmfs_server_select.sh",
        "config/jupyter/cvmfs_server_select.sh",
    ).read_text(encoding="utf-8")
    assert any(line == "http://s1fnal-cvmfs.openhtc.io:8080" for line in selector.splitlines())
