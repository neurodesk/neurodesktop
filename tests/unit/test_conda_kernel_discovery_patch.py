"""Build-time workaround contract for lazy nb_conda_kernels initialization."""

import pytest

from testlib import load_source_module, repo_path


MANAGER_SOURCE = '''class FakeLog:
    def __init__(self):
        self.messages = []

    def info(self, msg, *args):
        self.messages.append(msg % args if args else msg)


class CondaKernelSpecManager:
    def __init__(self, kernelspec_path=None):
        self.kernelspec_path = kernelspec_path
        self.log = FakeLog()
        self.kspec_reads = 0

        self.log.info(
            "nb_conda_kernels | enabled, %s kernels found.", len(self._conda_kspecs)
        )

    @property
    def _conda_kspecs(self):
        self.kspec_reads += 1
        return {"conda-base-py": {}}

    def find_kernel_specs(self):
        return dict(self._conda_kspecs)
'''


def load_patcher_module():
    return load_source_module(
        "conda_kernel_discovery_patch",
        "/opt/neurodesktop/patch_conda_kernel_discovery.py",
        "config/jupyter/patch_conda_kernel_discovery.py",
    )


def test_patch_skips_eager_discovery_in_dynamic_mode_and_keeps_install_mode(tmp_path):
    patcher = load_patcher_module()
    manager_path = tmp_path / "manager.py"
    manager_path.write_text(MANAGER_SOURCE, encoding="utf-8")

    assert patcher.patch_package(tmp_path)
    patched = manager_path.read_text(encoding="utf-8")
    assert patcher.MARKER in patched
    compile(patched, "manager.py", "exec")
    assert not patcher.patch_package(tmp_path)

    namespace = {}
    exec(patched, namespace)
    cls = namespace["CondaKernelSpecManager"]

    # Default Jupyter Server mode (kernelspec_path=None): lazy until queried.
    dynamic_mgr = cls(kernelspec_path=None)
    assert dynamic_mgr.kspec_reads == 0
    assert dynamic_mgr.log.messages == [
        "nb_conda_kernels | enabled (lazy kernel discovery)."
    ]
    assert dynamic_mgr.find_kernel_specs() == {"conda-base-py": {}}
    assert dynamic_mgr.kspec_reads == 1

    # Explicit kernelspec_path install mode: preserves eager discovery side effect.
    install_mgr = cls(kernelspec_path="--user")
    assert install_mgr.kspec_reads == 1
    assert install_mgr.log.messages == [
        "nb_conda_kernels | enabled, 1 kernels found."
    ]


def test_patch_refuses_anchor_drift(tmp_path):
    patcher = load_patcher_module()
    (tmp_path / "manager.py").write_text("upstream changed\n", encoding="utf-8")

    with pytest.raises(ValueError, match="log anchor"):
        patcher.patch_package(tmp_path)


def test_dockerfile_runs_patch_after_conda_install():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")
    install_pkg = dockerfile.index("nb_conda_kernels")
    patch_install = dockerfile.index(
        "/opt/neurodesktop/patch_conda_kernel_discovery.py"
    )
    patch_run = dockerfile.index(
        "/opt/conda/bin/python /opt/neurodesktop/patch_conda_kernel_discovery.py"
    )
    assert install_pkg < patch_install < patch_run
