"""Packaging contracts for the pinned CVMFS repository bootstrap."""

import json
import os
import re
import subprocess
from urllib.parse import parse_qs, urlparse

import pytest

from testlib import repo_path

UBUNTU_VERSION_TO_SUITE = {
    "24.04": "noble-prod",
    "26.04": "resolute-prod",
}


def _cvmfs_install_layer() -> str:
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    layers = re.findall(
        r"^[A-Z]+ .*?(?=^[A-Z]+ |\Z)", dockerfile, re.MULTILINE | re.DOTALL
    )
    matches = [
        layer
        for layer in layers
        if "cvmfs-release_${CVMFS_RELEASE_VERSION}" in layer
    ]
    assert len(matches) == 1, "expected one versioned CVMFS bootstrap download"
    return matches[0]


def test_cvmfs_bootstrap_download_uses_the_pinned_release(tmp_path):
    """A mutable latest alias must not select a package before validation."""
    layer = _cvmfs_install_layer()
    command = re.search(r"retry wget .*?(?= \\\n)", layer).group()
    output = tmp_path / "wget-arguments"
    driver = r'''
retry() { "$@"; }
wget() { printf '%s\n' "$@" > "$OUTPUT"; }
'''

    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", driver + command],
        env={**os.environ, "CVMFS_RELEASE_VERSION": "9.8", "OUTPUT": str(output)},
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert completed.returncode == 0, completed.stderr
    assert output.read_text(encoding="utf-8").splitlines() == [
        "-q",
        "https://cvmrepo.s3.cern.ch/cvmrepo/apt/pool/common/main/"
        "cvmfs-release_9.8_all.deb",
        "-O",
        "/tmp/cvmfs-release.deb",
    ]
    assert "cvmfs-release-latest" not in layer
    assert '${CVMFS_RELEASE_SHA256}  /tmp/cvmfs-release.deb' in layer
    assert 'dpkg-query -W -f=\'${Version}\' cvmfs-release' in layer


@pytest.mark.parametrize(
    ("cvmfs_version", "ubuntu_version", "accepted"),
    [
        ("2.14.2+ubuntu26.04", "26.04", True),
        ("2.14.2+ubuntu24.04", "26.04", False),
        ("2.14.2", "26.04", False),
    ],
)
def test_cvmfs_install_layer_rejects_mismatched_ubuntu_suffix(
    tmp_path, cvmfs_version, ubuntu_version, accepted
):
    """Fail fast in the build layer before touching systemctl if the Ubuntu suffix mismatches."""
    layer = _cvmfs_install_layer()
    prefix_match = re.search(
        r"RUN (.*?&& mv /usr/bin/systemctl /usr/bin/systemctl\.build-original)",
        layer,
        re.DOTALL,
    )
    assert prefix_match is not None, "expected Ubuntu-release suffix guard before systemctl swap"
    os_release = tmp_path / "os-release"
    os_release.write_text(f'VERSION_ID="{ubuntu_version}"\n', encoding="utf-8")
    mv_marker = tmp_path / "mv-called"
    snippet = re.sub(r"\\\n", " ", prefix_match.group(1)).replace(
        "/etc/os-release", str(os_release)
    )
    driver = f'mv() {{ printf "%s\\n" "$*" > "{mv_marker}"; }}\n'

    completed = subprocess.run(
        ["sh", "-c", driver + snippet],
        env={**os.environ, "CVMFS_VERSION": cvmfs_version},
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert (completed.returncode == 0) is accepted, completed.stderr
    assert mv_marker.exists() is accepted
    if not accepted:
        assert f"does not match Ubuntu {ubuntu_version}" in completed.stderr


def test_cvmfs_renovate_suite_matches_dockerfile_ubuntu_pin():
    """Both CERN deb managers and allowedVersions must match the pinned Ubuntu release."""
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    pin_match = re.search(
        r"^ARG CVMFS_VERSION=([^\s#]+)", dockerfile, re.MULTILINE
    )
    assert pin_match is not None
    cvmfs_version = pin_match.group(1)
    ubuntu_match = re.search(r"\+ubuntu(\d+\.\d+)$", cvmfs_version)
    assert ubuntu_match is not None, f"unexpected CVMFS_VERSION: {cvmfs_version}"
    ubuntu_version = ubuntu_match.group(1)
    assert ubuntu_version in UBUNTU_VERSION_TO_SUITE, (
        f"add the CERN suite for Ubuntu {ubuntu_version}"
    )
    expected_suite = UBUNTU_VERSION_TO_SUITE[ubuntu_version]

    config = json.loads(repo_path("renovate.json").read_text(encoding="utf-8"))
    deb_managers = {
        manager["depNameTemplate"]: manager
        for manager in config["customManagers"]
        if manager.get("datasourceTemplate") == "deb"
        and manager.get("depNameTemplate") in {"cvmfs", "cvmfs-release"}
    }
    assert set(deb_managers) == {"cvmfs", "cvmfs-release"}
    for dep_name, manager in deb_managers.items():
        suite = parse_qs(urlparse(manager["registryUrlTemplate"]).query).get(
            "suite"
        )
        assert suite == [expected_suite], (
            f"Renovate {dep_name} manager targets {suite}, expected {[expected_suite]}"
        )

    cvmfs_rules = [
        rule
        for rule in config["packageRules"]
        if "cvmfs" in rule.get("matchDepNames", [])
        and "deb" in rule.get("matchDatasources", [])
        and "allowedVersions" in rule
    ]
    assert len(cvmfs_rules) == 1
    pattern = cvmfs_rules[0]["allowedVersions"]
    assert pattern.startswith("/") and pattern.endswith("/")
    regex = re.compile(pattern[1:-1])
    assert regex.search(cvmfs_version)
    other_ubuntu = "24.04" if ubuntu_version != "24.04" else "26.04"
    assert not regex.search(f"2.14.2+ubuntu{other_ubuntu}")
