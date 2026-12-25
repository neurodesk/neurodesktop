"""Keep the Kasm build on the same Ubuntu release as the root image.

Separate from test_kasm_workspace.py because the Kasm submission bundle ships
that file without the root Dockerfile.
"""

import re

from testlib import repo_path


CODENAMES = {"24.04": "noble", "26.04": "resolute"}


def test_kasm_build_matches_the_root_image_ubuntu_release():
    # The root build rejects a CVMFS package whose suffix differs from its base
    # image, so this suffix changes whenever the root image changes release.
    release = re.search(
        r"^ARG CVMFS_VERSION=\S+\+ubuntu([\d.]+)$", repo_path("Dockerfile").read_text(), re.M,
    ).group(1)
    assert release in CODENAMES, (
        f"The root image uses Ubuntu {release}. Add its codename here and update "
        "config/kasm/Dockerfile, or Kasm releases will fail."
    )
    kasm = repo_path("config/kasm/Dockerfile").read_text()
    accepted = re.search(r'test "\$VERSION_CODENAME" = (\w+)', kasm).group(1)
    package = re.search(r"/kasmvncserver_ubuntu_([a-z]+)_", kasm).group(1)
    assert (accepted, package) == (CODENAMES[release],) * 2, (
        f"The root image uses Ubuntu {release} ({CODENAMES[release]}), but "
        f"config/kasm/Dockerfile accepts {accepted} and installs KasmVNC for {package}."
    )
