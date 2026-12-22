"""Packaging contracts for the frontend-only Neurodesk launcher."""

import json
import subprocess
import sys
import tomllib

from packaging.version import Version
import pytest

from testlib import repo_path


LAUNCHER = repo_path("extensions/neurodesk-launcher")


def _locked_package_entries(lockfile_relative: str, package_name: str) -> list[tuple[str, dict]]:
    lockfile = json.loads(repo_path(lockfile_relative).read_text(encoding="utf-8"))
    packages = lockfile.get("packages", {})
    suffix = f"node_modules/{package_name}"
    return [
        (path, entry)
        for path, entry in packages.items()
        if path == suffix or path.endswith(f"/{suffix}")
    ]


def test_launcher_package_does_not_expose_unused_version_module():
    """Static build metadata must not leave a discoverable version module."""
    pyproject = tomllib.loads(
        (LAUNCHER / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert pyproject["project"]["version"]

    probe = """
import json
import pkgutil
import sys

sys.path.insert(0, sys.argv[1])
import neurodesk_launcher

print(json.dumps(sorted(
    module.name for module in pkgutil.iter_modules(neurodesk_launcher.__path__)
)))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(LAUNCHER)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "_version" not in json.loads(result.stdout)


def test_launcher_source_has_one_package_manager_contract():
    """The image and checkout builds must share npm's locked dependency tree."""
    pyproject = tomllib.loads(
        (LAUNCHER / "pyproject.toml").read_text(encoding="utf-8")
    )
    build = pyproject["tool"]["hatch"]["build"]["hooks"]["jupyter-builder"]

    assert build["build-kwargs"]["npm"] == ["npm"]
    assert build["editable-build-kwargs"]["npm"] == ["npm"]
    assert (LAUNCHER / "package-lock.json").is_file()
    assert not (LAUNCHER / "yarn.lock").exists()
    assert not (LAUNCHER / ".yarnrc.yml").exists()


@pytest.mark.parametrize(
    ("lockfile_relative", "package_name", "minimum_version"),
    [
        ("extensions/neurodesk-launcher/package-lock.json", "cross-spawn", "7.1.2"),
        ("extensions/neurodesk-launcher/package-lock.json", "ws", "8.23.0"),
        ("tools/javascript-lint/package-lock.json", "cross-spawn", "7.1.2"),
    ],
)
def test_npm_lockfiles_pin_patched_transitive_dependencies(
    lockfile_relative: str,
    package_name: str,
    minimum_version: str,
):
    """Repository npm lockfiles must not revert to vulnerable cross-spawn or ws releases."""
    entries = _locked_package_entries(lockfile_relative, package_name)
    assert entries, f"Expected {package_name} in {lockfile_relative}"
    floor = Version(minimum_version)
    for path, entry in entries:
        version = entry["version"]
        assert Version(version) >= floor, (
            f"{lockfile_relative} ({path}) pins {package_name}@{version}, expected >= {minimum_version}"
        )
        assert entry["resolved"].endswith(f"/{package_name}-{version}.tgz"), (
            f"{lockfile_relative} ({path}) resolved URL does not match version {version}"
        )
        assert entry.get("integrity", "").startswith("sha512-"), (
            f"{lockfile_relative} ({path}) missing sha512 integrity"
        )
