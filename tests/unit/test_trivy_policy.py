"""Packaging contract for image-scan exceptions."""

from datetime import date, timedelta

import yaml

from testlib import repo_path

# Longest interval an exception may run before it must be reassessed.
MAX_EXCEPTION_DAYS = 90

# The CVEs excepted for each set of linux-libc-dev 7.0.0 header versions.
KERNEL_HEADER_CVES = {
    ("43.43", "44.44"): (
        "2026-99287", "2026-99306", "2026-99310",
    ),
    ("44.44",): (
        "2026-99343", "2026-99344", "2026-99355", "2026-99362", "2026-99366",
        "2026-99441", "2026-99460", "2026-99540", "2026-99852", "2026-99890",
        "2026-99896", "2026-100026", "2026-100100", "2026-138814", "2026-138816",
    ),
    ("44.44", "48.48"): (
        "2026-99590", "2026-99676", "2026-139281",
    ),
    ("44.44", "48.48", "56.56"): (
        "2026-139096", "2026-139103", "2026-139112", "2026-139113", "2026-139115",
        "2026-139150", "2026-139159", "2026-139316", "2026-139565", "2026-139590",
        "2026-139801", "2026-143099", "2026-143136", "2026-143137", "2026-143201",
        "2026-143205", "2026-143234", "2026-143253", "2026-143290", "2026-143346",
        "2026-143490", "2026-145924", "2026-146177", "2026-146221",
    ),
    ("48.48", "56.56"): (
        "2026-146259", "2026-146271", "2026-146371", "2026-157425", "2026-157469",
    ),
}

# Everything the policy may except, with the exact packages for each finding. Add
# an entry only with evidence that the image does not ship the affected code.
REVIEWED_EXCEPTIONS = {
    f"CVE-{cve}": [f"pkg:deb/ubuntu/linux-libc-dev@7.0.0-{version}" for version in versions]
    for versions, cves in KERNEL_HEADER_CVES.items()
    for cve in cves
}


def load_policy():
    return yaml.safe_load(repo_path(".trivyignore.yaml").read_text(encoding="utf-8"))


def test_policy_is_a_parseable_trivy_ignore_file():
    policy = load_policy()

    assert isinstance(policy["vulnerabilities"], list)
    assert not policy.get("secrets")
    assert not policy.get("misconfigurations")
    assert not policy.get("licenses")


def test_every_exception_is_explained_and_expires():
    findings = load_policy()["vulnerabilities"]

    assert len({finding["id"] for finding in findings}) == len(findings)
    today = date.today()
    latest_expiry = today + timedelta(days=MAX_EXCEPTION_DAYS)
    for finding in findings:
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


def test_exceptions_cover_only_the_reviewed_packages_and_versions():
    """Trivy reads an empty or missing version as every version of a package."""
    policy = {finding["id"]: finding["purls"] for finding in load_policy()["vulnerabilities"]}

    assert policy == REVIEWED_EXCEPTIONS
