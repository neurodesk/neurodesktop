"""Packaging contract for image-scan exceptions."""

from datetime import date, timedelta
import re

import yaml

from testlib import repo_path

# Longest interval an exception may run before it must be reassessed.
MAX_EXCEPTION_DAYS = 90

# Packages that a reviewed exception may name. Add one only with evidence that
# the image does not ship or run the affected code.
REVIEWED_PACKAGES = {"linux-libc-dev"}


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
        for purl in finding["purls"]:
            package, version = _purl_package(purl)
            assert package in REVIEWED_PACKAGES, (finding["id"], purl)
            # Trivy treats an empty version as every version of the package.
            assert re.fullmatch(r"[0-9A-Za-z.+~:-]+", version), (finding["id"], purl)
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


def _purl_package(purl: str) -> tuple[str, str]:
    """Return the package name and version, which is empty when it is missing."""
    body = purl.split("?", maxsplit=1)[0].split("#", maxsplit=1)[0]
    package, _, version = body.rsplit("/", maxsplit=1)[-1].partition("@")
    return package, version


def test_unfixed_kernel_header_findings_are_scoped_to_the_affected_headers():
    """Keep every remaining linux-libc-dev exception pinned to observed versions."""
    initial_two_version_cves = {
        "CVE-2026-99287",
        "CVE-2026-99306",
        "CVE-2026-99310",
    }
    fixed_in_56_cves = {
        "CVE-2026-99590",
        "CVE-2026-99676",
        "CVE-2026-139281",
    }
    still_in_56_cves = {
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
    first_seen_in_48_cves = {
        "CVE-2026-146259",
        "CVE-2026-146271",
        "CVE-2026-146371",
        "CVE-2026-157425",
        "CVE-2026-157469",
    }
    for finding in load_policy()["vulnerabilities"]:
        purls = finding["purls"]
        if finding["id"] in initial_two_version_cves:
            assert purls == [
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-43.43",
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44",
            ], finding["id"]
        elif finding["id"] in fixed_in_56_cves:
            assert purls == [
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44",
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-48.48",
            ], finding["id"]
        elif finding["id"] in still_in_56_cves:
            assert purls == [
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44",
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-48.48",
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-56.56",
            ], finding["id"]
        elif finding["id"] in first_seen_in_48_cves:
            assert purls == [
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-48.48",
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-56.56",
            ], finding["id"]
        else:
            assert purls == [
                "pkg:deb/ubuntu/linux-libc-dev@7.0.0-44.44"
            ], finding["id"]
