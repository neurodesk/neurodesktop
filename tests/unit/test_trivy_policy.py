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


def _purl_package_name(purl: str) -> str:
    body = purl.split(":", maxsplit=1)[1] if ":" in purl else purl
    body = body.lstrip("/").split("?", maxsplit=1)[0].split("#", maxsplit=1)[0]
    name_part = body.rsplit("@", maxsplit=1)[0]
    return name_part.rsplit("/", maxsplit=1)[-1]


def test_unfixed_kernel_header_findings_are_scoped_to_the_affected_headers():
    """Keep every remaining linux-libc-dev exception pinned to observed versions."""
    initial_two_version_cves = {
        "CVE-2026-99287",
        "CVE-2026-99306",
        "CVE-2026-99310",
    }
    for finding in load_policy()["vulnerabilities"]:
        purls = finding["purls"]
        if not any(_purl_package_name(purl) == "linux-libc-dev" for purl in purls):
            continue
        if finding["id"] in initial_two_version_cves:
            assert purls == [
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-43.43",
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44",
            ], finding["id"]
        else:
            assert purls == [
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44"
            ], finding["id"]


def test_xen_pciback_finding_is_limited_to_the_header_package():
    """The image does not ship the kernel driver affected by CVE-2026-145924."""
    finding = next(
        (
            finding
            for finding in load_policy()["vulnerabilities"]
            if finding["id"] == "CVE-2026-145924"
        ),
        None,
    )

    assert finding is not None
    assert finding["purls"] == [
        "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44"
    ]
    statement = finding["statement"].lower()
    assert "xen pciback" in statement
    assert "kernel headers" in statement
