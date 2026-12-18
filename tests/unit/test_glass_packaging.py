from testlib import repo_path


def test_glass_install_preserves_directory_traversal_and_file_modes():
    dockerfile = repo_path("Dockerfile").read_text()
    assert "COPY --chmod=0755 config/glass/ /opt/neurodesktop/glass/" in dockerfile
    assert "find /opt/neurodesktop/glass -type f -exec chmod 0644 {} +" in dockerfile
    assert "virgl-server" in dockerfile
    assert "install -D -m 0644 /dev/null /etc/neurodesktop/gpu-containers.tsv" in dockerfile
    assert (
        "install -D -m 0755 /opt/neurodesktop/glass/virgl.py "
        "/usr/local/libexec/neurodesktop-container-runtime"
    ) in dockerfile
    assert (
        "ln -sfn /usr/local/libexec/neurodesktop-container-runtime "
        "/opt/neurodesktop/glass/bin/apptainer"
    ) in dockerfile
    assert (
        "ln -sfn /usr/local/libexec/neurodesktop-container-runtime "
        "/opt/neurodesktop/glass/bin/singularity"
    ) in dockerfile
    assert "/usr/local/libexec/neurodesktop-container-runtime /usr/local/bin/apptainer" not in dockerfile
    assert "/usr/local/libexec/neurodesktop-container-runtime /usr/local/bin/singularity" not in dockerfile

