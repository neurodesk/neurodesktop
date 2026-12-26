"""Build-time workaround contract for background nb_conda_kernels initialization."""

from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from testlib import load_source_module, repo_path


MANAGER_SOURCE = '''import json
import subprocess
import sys
import threading
import time

CACHE_TIMEOUT = 60
CONDA_EXE = "conda"


class FakeLog:
    def __init__(self):
        self.messages = []

    def info(self, msg, *args):
        self.messages.append(("info", msg % args if args else msg))

    def debug(self, msg, *args):
        self.messages.append(("debug", msg % args if args else msg))

    def error(self, msg, *args):
        self.messages.append(("error", msg % args if args else msg))


class CondaKernelSpecManager:
    def __init__(self, kernelspec_path=None):
        self.kernelspec_path = kernelspec_path
        self.log = FakeLog()

        self._conda_info_cache = None
        self._conda_info_cache_expiry = None
        self._conda_info_cache_thread = None

        self.log.info(
            "nb_conda_kernels | enabled, %s kernels found.", len(self._conda_kspecs)
        )

    def wait_for_child_processes_cleanup(self):
        pass

    @property
    def _conda_info(self):
        """ Get and parse the whole conda information output

            Caches the information for CACHE_TIMEOUT seconds, as this is
            relatively expensive.
        """

        def get_conda_info_data():
          # This is to make sure that subprocess can find 'conda' even if
          # it is a Windows batch file---which is the case in non-root
          # conda environments.
          shell = CONDA_EXE == 'conda' and sys.platform.startswith('win')
          try:
            # Let json do the decoding for non-ASCII characters
            out = subprocess.check_output([CONDA_EXE, "info", "--json"], shell=shell)
            conda_info = json.loads(out)
            return conda_info, None
          except Exception as err:
            return None, err
          finally:
             self.wait_for_child_processes_cleanup()

        class CondaInfoThread(threading.Thread):
          def run(self):
            self.out, self.err = get_conda_info_data()

        expiry = self._conda_info_cache_expiry
        t = self._conda_info_cache_thread

        # cache is empty
        if expiry is None:
          self.log.debug("nb_conda_kernels | refreshing conda info (blocking call)")
          conda_info, err = get_conda_info_data()
          if conda_info is None:
            self.log.error("nb_conda_kernels | couldn't call conda:\\n%s", err)
          self._conda_info_cache = conda_info
          self._conda_info_cache_expiry = time.time() + CACHE_TIMEOUT

        return self._conda_info_cache

    @property
    def _conda_kspecs(self):
        info = self._conda_info
        if info is None:
            return {}
        return {"conda-base-py": info["conda_prefix"]}

    def find_kernel_specs(self):
        return dict(self._conda_kspecs)
'''


def load_patcher_module():
    return load_source_module(
        "conda_kernel_discovery_patch",
        "/opt/neurodesktop/patch_conda_kernel_discovery.py",
        "config/jupyter/patch_conda_kernel_discovery.py",
    )


def test_patch_warms_cache_in_background_coordinates_readers_and_keeps_install_mode(
    tmp_path,
):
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

    started = threading.Event()
    release = threading.Event()
    call_count = 0
    count_lock = threading.Lock()

    def fake_check_output(cmd, shell=False):  # noqa: ARG001
        nonlocal call_count
        with count_lock:
            call_count += 1
        started.set()
        release.wait(timeout=5)
        return b'{"conda_prefix": "/opt/conda", "envs": ["/opt/conda"]}'

    namespace["subprocess"].check_output = fake_check_output
    cls = namespace["CondaKernelSpecManager"]

    # Default Jupyter Server mode (kernelspec_path=None): __init__ returns
    # immediately while a single daemon warm-up thread runs conda info.
    dynamic_mgr = cls(kernelspec_path=None)
    assert started.wait(timeout=2)
    assert dynamic_mgr._conda_info_cache_expiry is None
    assert dynamic_mgr._conda_info_cache_thread is not None
    assert dynamic_mgr._conda_info_cache_thread.daemon is True
    assert ("info", "nb_conda_kernels | enabled (background kernel discovery).") in (
        dynamic_mgr.log.messages
    )

    # Concurrent first readers block together on the single warm-up thread and
    # never spawn a duplicate conda subprocess or see None.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(dynamic_mgr.find_kernel_specs) for _ in range(4)]
        release.set()
        results = [f.result(timeout=5) for f in futures]

    assert results == [{"conda-base-py": "/opt/conda"}] * 4
    assert call_count == 1
    assert dynamic_mgr._conda_info_cache_thread is None
    assert dynamic_mgr._conda_info_cache_expiry is not None

    # Explicit kernelspec_path install mode: preserves eager discovery side effect.
    install_mgr = cls(kernelspec_path="--user")
    assert call_count == 2
    assert ("info", "nb_conda_kernels | enabled, 1 kernels found.") in (
        install_mgr.log.messages
    )


def test_patch_refuses_anchor_drift(tmp_path):
    patcher = load_patcher_module()
    (tmp_path / "manager.py").write_text("upstream changed\n", encoding="utf-8")

    with pytest.raises(ValueError, match="anchor"):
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
