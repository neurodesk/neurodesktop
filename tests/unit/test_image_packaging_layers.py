"""Deleted payloads must never be committed to a runtime image layer."""

import re

from testlib import repo_path


DOCKERFILE = repo_path("Dockerfile").read_text(encoding="utf-8")
INSTRUCTIONS = re.findall(
    r"^[A-Z]+ .*?(?=^[A-Z]+ |\Z)", DOCKERFILE, re.MULTILINE | re.DOTALL
)


def test_build_arguments_are_consumed():
    """Reject inert cache knobs and version pins that cannot affect the image."""
    arguments = re.findall(
        r"^ARG\s+([A-Za-z_][A-Za-z0-9_]*)", DOCKERFILE, re.MULTILINE
    )
    unused = {
        argument
        for argument in arguments
        if not re.search(
            rf"\$(?:{re.escape(argument)}\b|\{{{re.escape(argument)}(?:\}}|[:?+\-]))",
            DOCKERFILE,
        )
    }

    assert unused == set()


def instruction_containing(text):
    """Locate one Dockerfile layer without silently accepting duplicate matches."""
    matches = [instruction for instruction in INSTRUCTIONS if text in instruction]
    assert len(matches) == 1, text
    return matches[0]


def test_guacamole_archive_is_extracted_and_removed_in_its_download_layer():
    """Prevent the WAR archive from surviving in a lower image layer."""
    layer = instruction_containing("-o /tmp/guacamole-${GUACAMOLE_VERSION}.war")
    assert "&& unzip -q /usr/local/tomcat/webapps/ROOT.war" in layer
    assert "&& rm /usr/local/tomcat/webapps/ROOT.war" in layer
    assert "<max-age>86400</max-age>" in layer
    assert "chmod -R a+rX /usr/local/tomcat/webapps/ROOT" in layer


def test_development_headers_are_installed_and_purged_in_one_layer():
    """Keep compilation headers out of every committed runtime layer."""
    for package in ("libgpgme-dev", "libossp-uuid-dev"):
        install = instruction_containing(
            "apt-install-retry build-essential libgpgme-dev libossp-uuid-dev"
        )
        purge = re.search(r"apt-get purge[^\n]+", install).group()
        assert package in purge
        assert not any(
            package in instruction
            for instruction in INSTRUCTIONS
            if instruction != install
        )


def test_apptainer_cni_is_stripped_before_runtime_copy():
    """Exclude unused CNI binaries before copying Apptainer into the runtime stage."""
    cleanup = instruction_containing("rm -rf /opt/apptainer/libexec/apptainer/cni")
    assert "./scripts/install-dependencies" in cleanup
    assert DOCKERFILE.index(cleanup) < DOCKERFILE.index("AS builder")


def test_wheel_frontends_are_removed_in_the_pip_install_layer():
    """Remove superseded wheel bundles before their replacement source builds."""
    layer = instruction_containing("apt-install-retry build-essential libgpgme-dev")
    assert "pip install --build-constraint" in layer
    assert "source=scripts/sanitize_ghapi_examples.py,target=/tmp/sanitize_ghapi_examples.py,ro" in layer
    assert "/opt/conda/bin/python /tmp/sanitize_ghapi_examples.py" in layer
    assert "source=scripts/sanitize_anthropic_examples.py,target=/tmp/sanitize_anthropic_examples.py,ro" in layer
    assert "/opt/conda/bin/python /tmp/sanitize_anthropic_examples.py" in layer
    assert 'rm -rf "${SITE_PACKAGES}/${package}/labextension"' in layer
    for package in (
        "jupyterlab_myst",
        "jupyter_collaboration_ui", "jupyter_docprovider",
    ):
        assert package in layer.split("for package in ", 1)[1].split(";", 1)[0]
    assert "notebook_intelligence" not in layer.split("for package in ", 1)[1].split(";", 1)[0]
    for extension in (
        "@plmbr/notebook-intelligence", "jupyterlab-myst",
        "@jupyter/collaboration-extension", "@jupyter/docprovider-extension",
    ):
        assert f"/opt/conda/share/jupyter/labextensions/{extension}" in layer


def test_myst_has_one_rebuilt_copy():
    """Expose the rebuilt MyST bundle through a symlink instead of a second copy."""
    layer = instruction_containing("cp -a /tmp/myst/jupyterlab_myst/labextension")
    assert 'ln -s "${MYST_LABEXT_DIR}" "${APP_MYST_DIR}"' in layer
    assert 'cp -a "${MYST_LABEXT_DIR}" "${APP_MYST_DIR}"' not in layer


def test_xrdp_keys_are_removed_in_their_install_layer():
    layer = instruction_containing("xorgxrdp")
    removal = "&& rm -f /etc/xrdp/rsakeys.ini /etc/ssl/private/ssl-cert-snakeoil.key /etc/ssl/certs/ssl-cert-snakeoil.pem"
    assert removal in layer
    assert re.search(r"(?:^|\s)xrdp\s", layer.split(removal, 1)[0])


def test_munge_key_is_removed_in_its_install_layer():
    """Remove the package-generated MUNGE key before its install layer commits."""
    layer = instruction_containing("slurm-client")
    removal = "&& rm -f /etc/munge/munge.key"
    assert removal in layer
    before_removal = layer.split(removal, 1)[0]
    assert re.search(r"(?:^|\s)munge(?:\s|\\|$)", before_removal)


def test_ssh_host_keys_are_removed_in_their_install_layer():
    """Remove package-generated SSH host keys before the install layer commits."""
    layer = instruction_containing("openssh-server")
    removal = "&& rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub"
    assert removal in layer
    before_removal = layer.split(removal, 1)[0]
    assert re.search(r"(?:^|\s)openssh-server(?:\s|\\|$)", before_removal)
