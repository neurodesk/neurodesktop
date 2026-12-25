"""Packaging contract for image-scan exceptions."""

from copy import deepcopy
from datetime import date, timedelta

import pytest
import yaml

from testlib import repo_path

# Longest interval an exception may run before it must be reassessed.
MAX_EXCEPTION_DAYS = 90


def load_policy():
    return yaml.safe_load(repo_path(".trivyignore.yaml").read_text(encoding="utf-8"))


def test_policy_is_a_parseable_trivy_ignore_file():
    policy = load_policy()

    assert isinstance(policy["vulnerabilities"], list)
    assert not policy.get("secrets")
    assert not policy.get("misconfigurations")
    assert not policy.get("licenses")


def test_every_exception_is_scoped_to_packages_and_expires():
    findings = load_policy()["vulnerabilities"]

    assert len({finding["id"] for finding in findings}) == len(findings)
    today = date.today()
    latest_expiry = today + timedelta(days=MAX_EXCEPTION_DAYS)
    for finding in findings:
        assert finding["purls"], finding["id"]
        assert all("@" in purl for purl in finding["purls"]), finding["id"]
        assert isinstance(finding["expired_at"], date), finding["id"]
        assert today <= finding["expired_at"] <= latest_expiry, finding["id"]
        assert finding["statement"].strip(), finding["id"]


def test_resolved_kernel_header_exceptions_are_not_reintroduced():
    """Ubuntu fixed these in linux-libc-dev 7.0.0-43.43 or earlier."""
    excepted = {finding["id"] for finding in load_policy()["vulnerabilities"]}
    resolved = {
        f"CVE-2026-{number}"
        for number in (
            53215, 53398, 63940, 64535, 64564, 74394, 89530, 89652, 89659,
            89708, 90037, 90162, 93221, 98365, 98432, 98571, 98621, 98725,
            98805,
        )
    }

    assert not excepted & resolved


def _assert_kernel_header_scopes(findings):
    """Require every reviewed kernel exception to keep its exact package scope."""
    initial_two_version_cves = {
        "CVE-2026-99287",
        "CVE-2026-99306",
        "CVE-2026-99310",
    }
    resolute_44_cves = {
        "CVE-2026-99343",
        "CVE-2026-99344",
        "CVE-2026-99355",
        "CVE-2026-99362",
        "CVE-2026-99366",
        "CVE-2026-99441",
        "CVE-2026-99460",
        "CVE-2026-99540",
        "CVE-2026-99852",
        "CVE-2026-99890",
        "CVE-2026-99896",
        "CVE-2026-100026",
        "CVE-2026-100100",
        "CVE-2026-138814",
        "CVE-2026-138816",
    }
    resolute_48_cves = {
        "CVE-2026-99590",
        "CVE-2026-99676",
        "CVE-2026-139096",
        "CVE-2026-139103",
        "CVE-2026-139112",
        "CVE-2026-139113",
        "CVE-2026-139115",
        "CVE-2026-139150",
        "CVE-2026-139159",
        "CVE-2026-139281",
        "CVE-2026-139316",
        "CVE-2026-139565",
        "CVE-2026-139590",
        "CVE-2026-139801",
        "CVE-2026-143099",
        "CVE-2026-143136",
        "CVE-2026-143137",
        "CVE-2026-143201",
        "CVE-2026-143205",
        "CVE-2026-143234",
        "CVE-2026-143253",
        "CVE-2026-143290",
        "CVE-2026-143346",
        "CVE-2026-143490",
        "CVE-2026-145924",
        "CVE-2026-146177",
        "CVE-2026-146221",
    }
    versions_by_id = {
        **{cve: ("43.43", "44.44") for cve in initial_two_version_cves},
        **{cve: ("44.44",) for cve in resolute_44_cves},
        **{cve: ("44.44", "48.48") for cve in resolute_48_cves},
    }
    findings_by_id = {finding["id"]: finding for finding in findings}

    missing = versions_by_id.keys() - findings_by_id.keys()
    assert not missing, f"missing reviewed kernel exceptions: {sorted(missing)}"
    for cve, versions in versions_by_id.items():
        assert findings_by_id[cve]["purls"] == [
            f"pkg:deb/ubuntu/linux-libc-dev@7.0.0-{version}" for version in versions
        ], cve


def test_unfixed_kernel_header_findings_are_scoped_to_the_affected_headers():
    """Keep every remaining linux-libc-dev exception pinned to observed versions."""
    _assert_kernel_header_scopes(load_policy()["vulnerabilities"])


def test_kernel_header_scope_check_rejects_an_exception_moved_to_another_package():
    """Changing every PURL must not make a reviewed kernel exception invisible."""
    findings = deepcopy(load_policy()["vulnerabilities"])
    finding = next(item for item in findings if item["id"] == "CVE-2026-99287")
    finding["purls"] = ["pkg:deb/ubuntu/libc6-dev@2.42-0ubuntu3"]

    with pytest.raises(AssertionError, match="CVE-2026-99287"):
        _assert_kernel_header_scopes(findings)
