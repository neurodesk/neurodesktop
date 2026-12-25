"""Keep the Kasm build on the same Ubuntu release as the root image.

Separate from test_kasm_workspace.py because the Kasm submission bundle ships
that file without the root Dockerfile.
"""

import re

from testlib import repo_path


CODENAMES = {"24.04": "noble", "26.04": "resolute"}


def find(pattern, path):
    match = re.search(pattern, repo_path(path).read_text(), re.M)
    assert match, (
        f"{path} no longer contains {pattern!r}. Update this test so that it still "
        "compares the Ubuntu releases of the root image and the Kasm build."
    )
    return match.group(1)


def test_kasm_build_matches_the_root_image_ubuntu_release():
    # The root build rejects a CVMFS package whose suffix differs from its base
    # image, so this suffix changes whenever the root image changes release.
    release = find(r'^ARG CVMFS_VERSION="?[^\s"]+\+ubuntu([\d.]+)"?$', "Dockerfile")
    assert release in CODENAMES, (
        f"The root image uses Ubuntu {release}. Add its codename here and update "
        "config/kasm/Dockerfile, or Kasm releases will fail."
    )
    accepted = find(r'test "\$VERSION_CODENAME" = (\w+)', "config/kasm/Dockerfile")
    package = find(r"/kasmvncserver_ubuntu_([a-z]+)_", "config/kasm/Dockerfile")
    assert (accepted, package) == (CODENAMES[release],) * 2, (
        f"The root image uses Ubuntu {release} ({CODENAMES[release]}), but "
        f"config/kasm/Dockerfile accepts {accepted} and installs KasmVNC for {package}."
    )
