"""Packaging contract for image-scan exceptions."""

from datetime import date, timedelta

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
    latest_expiry = date.today() + timedelta(days=MAX_EXCEPTION_DAYS)
    for finding in findings:
        assert finding["purls"], finding["id"]
        assert all("@" in purl for purl in finding["purls"]), finding["id"]
        assert isinstance(finding["expired_at"], date), finding["id"]
        assert finding["expired_at"] <= latest_expiry, finding["id"]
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


def test_unfixed_kernel_header_findings_are_scoped_to_the_affected_headers():
    """Keep the current scan findings limited to the observed header packages."""
    findings = {finding["id"]: finding for finding in load_policy()["vulnerabilities"]}
    version_43_and_44 = {
        "CVE-2026-99287",
        "CVE-2026-99306",
        "CVE-2026-99310",
    }
    version_44 = {
        "CVE-2026-99343",
        "CVE-2026-99344",
        "CVE-2026-99355",
        "CVE-2026-99362",
        "CVE-2026-99366",
        "CVE-2026-99441",
        "CVE-2026-99460",
        "CVE-2026-99540",
        "CVE-2026-99590",
        "CVE-2026-99676",
        "CVE-2026-100026",
        "CVE-2026-100100",
        "CVE-2026-138814",
        "CVE-2026-138816",
        "CVE-2026-139096",
        "CVE-2026-139103",
        "CVE-2026-139112",
        "CVE-2026-139113",
        "CVE-2026-139115",
        "CVE-2026-139150",
        "CVE-2026-139159",
        "CVE-2026-139316",
        "CVE-2026-139565",
        "CVE-2026-139590",
    }

    assert version_43_and_44 | version_44 <= findings.keys()
    for cve in sorted(version_43_and_44):
        assert findings[cve]["purls"] == [
            "pkg:deb/ubuntu/linux-libc-dev@7.0.0-43.43",
            "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44",
        ], cve
    for cve in sorted(version_44):
        assert findings[cve]["purls"] == [
            "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44"
        ], cve
