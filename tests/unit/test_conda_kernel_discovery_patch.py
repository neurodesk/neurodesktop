"""Build-time workaround contract for background nb_conda_kernels initialization."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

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
        raise AssertionError("background warmup must not reap unrelated children")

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

        # subprocess just finished
        elif t and not t.is_alive():
          t.join()
          conda_info = t.out
          if conda_info is None:
            self.log.error("nb_conda_kernels | couldn't call conda:\\n%s", t.err)
          else:
            self.log.debug("nb_conda_kernels | collected conda info (async call)")
          self._conda_info_cache = conda_info
          self._conda_info_cache_expiry = time.time() + CACHE_TIMEOUT
          self._conda_info_cache_thread = None

        # cache expired
        elif not t and expiry < time.time():
          self.log.debug("nb_conda_kernels | refreshing conda info (async call)")
          t = CondaInfoThread()
          t.start()
          self._conda_info_cache_thread = t

        # else, just return cache

        return self._conda_info_cache

    @property
    def _conda_kspecs(self):
        info = self._conda_info
        if info is None:
            return {}
        return {"conda-base-py": info["conda_prefix"]}

    def find_kernel_specs(self):
        return dict(self._conda_kspecs)

    def get_all_specs(self):
        return {
            name: {"resource_dir": path, "spec": {"display_name": name}}
            for name, path in self.find_kernel_specs().items()
        }

    def get_kernel_spec(self, kernel_name):
        specs = self.find_kernel_specs()
        if kernel_name not in specs:
            raise KeyError(kernel_name)
        return SimpleNamespace(resource_dir=specs[kernel_name], name=kernel_name)
'''

HANDLERS_SOURCE = '''from __future__ import annotations

import asyncio
import glob


async def ensure_async(obj):
    if asyncio.iscoroutine(obj):
        return await obj
    return obj


class FakeHTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class web:
    HTTPError = FakeHTTPError


class MainKernelSpecHandler:
    def __init__(self, ksm):
        self.kernel_spec_manager = ksm

    async def get(self):
        ksm = self.kernel_spec_manager
        kspecs = await ensure_async(ksm.get_all_specs())
        return kspecs


class KernelSpecHandler:
    def __init__(self, ksm):
        self.kernel_spec_manager = ksm

    async def get(self, kernel_name):
        ksm = self.kernel_spec_manager
        try:
            spec = await ensure_async(ksm.get_kernel_spec(kernel_name))
        except KeyError as e:
            raise web.HTTPError(404, "Kernel spec %s not found" % kernel_name) from e
        return spec
'''

RESOURCE_HANDLERS_SOURCE = '''import mimetypes


async def ensure_async(obj):
    if asyncio.iscoroutine(obj):
        return await obj
    return obj


class FakeHTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class web:
    HTTPError = FakeHTTPError


class KernelSpecResourceHandler:
    def __init__(self, ksm):
        self.kernel_spec_manager = ksm
        self.root = None

    async def get(self, kernel_name: str, path: str):
        ksm = self.kernel_spec_manager
        try:
            kspec = await ensure_async(ksm.get_kernel_spec(kernel_name))
            self.root = kspec.resource_dir
        except KeyError as e:
            raise web.HTTPError(404, "Kernel spec %s not found" % kernel_name) from e
        return f"{self.root}/{path}"
'''


def load_patcher_module():
    return load_source_module(
        "conda_kernel_discovery_patch",
        "/opt/neurodesktop/patch_conda_kernel_discovery.py",
        "config/jupyter/patch_conda_kernel_discovery.py",
    )


def test_patch_warms_cache_in_background_coordinates_readers_and_refreshes(
    tmp_path, monkeypatch
):
    patcher = load_patcher_module()
    manager_path = tmp_path / "manager.py"
    handlers_path = tmp_path / "handlers.py"
    resource_path = tmp_path / "resource_handlers.py"
    manager_path.write_text(MANAGER_SOURCE, encoding="utf-8")
    handlers_path.write_text(HANDLERS_SOURCE, encoding="utf-8")
    resource_path.write_text(RESOURCE_HANDLERS_SOURCE, encoding="utf-8")

    assert patcher.patch_package(
        tmp_path,
        handlers_path=handlers_path,
        resource_handlers_path=resource_path,
    )
    for path in (manager_path, handlers_path, resource_path):
        text = path.read_text(encoding="utf-8")
        assert patcher.MARKER in text
        compile(text, path.name, "exec")
    assert not patcher.patch_package(
        tmp_path,
        handlers_path=handlers_path,
        resource_handlers_path=resource_path,
    )

    namespace = {"SimpleNamespace": SimpleNamespace}
    exec(manager_path.read_text(encoding="utf-8"), namespace)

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

    monkeypatch.setattr(namespace["subprocess"], "check_output", fake_check_output)
    cls = namespace["CondaKernelSpecManager"]

    # Spawn an unrelated child that exits with status 17 while warm-up runs;
    # the background worker must NOT reap it and corrupt its return code.
    unrelated = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(17)"])
    try:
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
        assert unrelated.wait(timeout=5) == 17
    finally:
        if unrelated.poll() is None:
            unrelated.kill()
            unrelated.wait(timeout=5)

    # Concurrent readers after cache expiry must schedule at most ONE refresh thread.
    started.clear()
    release.clear()
    dynamic_mgr._conda_info_cache_expiry = 0
    barrier = threading.Barrier(8)

    def read_after_expiry():
        barrier.wait(timeout=5)
        return dynamic_mgr._conda_info

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(read_after_expiry) for _ in range(8)]
        assert started.wait(timeout=2)
        results = [f.result(timeout=5) for f in futures]

    assert all(r == {"conda_prefix": "/opt/conda", "envs": ["/opt/conda"]} for r in results)
    assert call_count == 2
    refresh_thread = dynamic_mgr._conda_info_cache_thread
    assert refresh_thread is not None and refresh_thread.daemon is True
    release.set()
    refresh_thread.join(timeout=5)
    assert dynamic_mgr._conda_info == {"conda_prefix": "/opt/conda", "envs": ["/opt/conda"]}
    assert dynamic_mgr._conda_info_cache_thread is None

    # Explicit kernelspec_path install mode: preserves eager discovery side effect.
    install_mgr = cls(kernelspec_path="--user")
    assert call_count == 3
    assert ("info", "nb_conda_kernels | enabled, 1 kernels found.") in (
        install_mgr.log.messages
    )


def test_patched_handlers_do_not_block_event_loop_during_first_discovery(
    tmp_path, monkeypatch
):
    patcher = load_patcher_module()
    manager_path = tmp_path / "manager.py"
    handlers_path = tmp_path / "handlers.py"
    resource_path = tmp_path / "resource_handlers.py"
    manager_path.write_text(MANAGER_SOURCE, encoding="utf-8")
    handlers_path.write_text(HANDLERS_SOURCE, encoding="utf-8")
    resource_path.write_text(RESOURCE_HANDLERS_SOURCE, encoding="utf-8")
    assert patcher.patch_package(
        tmp_path,
        handlers_path=handlers_path,
        resource_handlers_path=resource_path,
    )

    mgr_ns = {"SimpleNamespace": SimpleNamespace}
    exec(manager_path.read_text(encoding="utf-8"), mgr_ns)
    handler_ns = {}
    exec(handlers_path.read_text(encoding="utf-8"), handler_ns)
    resource_ns = {}
    exec(resource_path.read_text(encoding="utf-8"), resource_ns)

    warmup_started = threading.Event()
    warmup_release = threading.Event()

    def slow_check_output(cmd, shell=False):  # noqa: ARG001
        warmup_started.set()
        warmup_release.wait(timeout=5)
        return b'{"conda_prefix": "/opt/conda", "envs": ["/opt/conda"]}'

    monkeypatch.setattr(mgr_ns["subprocess"], "check_output", slow_check_output)

    async def scenario():
        mgr = mgr_ns["CondaKernelSpecManager"](kernelspec_path=None)
        assert await asyncio.to_thread(warmup_started.wait, 2)

        main_handler = handler_ns["MainKernelSpecHandler"](mgr)
        single_handler = handler_ns["KernelSpecHandler"](mgr)
        resource_handler = resource_ns["KernelSpecResourceHandler"](mgr)

        # Start early requests on ALL three handlers BEFORE warm-up finishes.
        req_main = asyncio.create_task(main_handler.get())
        req_resource = asyncio.create_task(
            resource_handler.get("conda-base-py", "logo-64x64.png")
        )

        # Event loop must stay responsive while handlers await warm-up in worker
        # threads (a 10 ms timer finishes before we release warm-up).
        t0 = time.monotonic()
        await asyncio.sleep(0.01)
        loop_delay = time.monotonic() - t0
        assert loop_delay < 0.15
        assert not req_main.done()
        assert not req_resource.done()

        warmup_release.set()
        specs = await req_main
        assert "conda-base-py" in specs
        assert await req_resource == "/opt/conda/logo-64x64.png"

        # Single-spec and resource handlers preserve 404 on missing kernels.
        spec = await single_handler.get("conda-base-py")
        assert spec.resource_dir == "/opt/conda"
        with pytest.raises(handler_ns["FakeHTTPError"]) as exc_info:
            await single_handler.get("nonexistent")
        assert exc_info.value.status == 404
        with pytest.raises(resource_ns["FakeHTTPError"]) as res_exc:
            await resource_handler.get("nonexistent", "logo.png")
        assert res_exc.value.status == 404

        # Async gateway-style KSM methods are awaited directly on the loop.
        class AsyncGatewayKSM:
            async def get_all_specs(self):
                return {"gw-py": {"resource_dir": "/gw"}}

            async def get_kernel_spec(self, name):
                return SimpleNamespace(resource_dir="/gw", name=name)

        gw = AsyncGatewayKSM()
        assert await handler_ns["MainKernelSpecHandler"](gw).get() == {
            "gw-py": {"resource_dir": "/gw"}
        }
        assert (await handler_ns["KernelSpecHandler"](gw).get("gw-py")).name == "gw-py"
        assert (
            await resource_ns["KernelSpecResourceHandler"](gw).get("gw-py", "logo.png")
            == "/gw/logo.png"
        )

    asyncio.run(scenario())


def test_patch_refuses_anchor_drift_atomically(tmp_path):
    patcher = load_patcher_module()
    manager_path = tmp_path / "manager.py"
    handlers_path = tmp_path / "handlers.py"
    resource_path = tmp_path / "resource_handlers.py"
    manager_path.write_text("upstream changed\n", encoding="utf-8")
    handlers_path.write_text(HANDLERS_SOURCE, encoding="utf-8")
    resource_path.write_text(RESOURCE_HANDLERS_SOURCE, encoding="utf-8")

    with pytest.raises(ValueError, match="anchor"):
        patcher.patch_package(
            tmp_path, handlers_path=handlers_path, resource_handlers_path=resource_path
        )
    assert handlers_path.read_text(encoding="utf-8") == HANDLERS_SOURCE
    assert resource_path.read_text(encoding="utf-8") == RESOURCE_HANDLERS_SOURCE

    manager_path.write_text(MANAGER_SOURCE, encoding="utf-8")
    resource_path.write_text("upstream resource changed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="anchor"):
        patcher.patch_package(
            tmp_path, handlers_path=handlers_path, resource_handlers_path=resource_path
        )
    assert manager_path.read_text(encoding="utf-8") == MANAGER_SOURCE
    assert handlers_path.read_text(encoding="utf-8") == HANDLERS_SOURCE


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
