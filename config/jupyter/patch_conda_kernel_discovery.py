#!/usr/bin/env python3
"""Warm nb_conda_kernels' initial conda scan off Jupyter's startup and event loop.

``nb_conda_kernels==2.5.1`` evaluates ``len(self._conda_kspecs)`` inside
``CondaKernelSpecManager.__init__()`` solely to log the discovered kernel count.
That spawns ``conda info --json`` synchronously (~1.2-4.3 s warm, ~5-10 s cold)
before Jupyter Server binds port 8888.

This build-time patch makes three coordinated exact-anchor changes:

1. In ``nb_conda_kernels/manager.py``, when ``kernelspec_path`` is ``None``
   (Jupyter Server's default dynamic mode), start a single daemon warm-up thread
   during ``__init__()`` so ``conda info --json`` overlaps with extension
   loading. Guard the full ``_conda_info`` state machine (initial collection,
   async refresh scheduling, and refresh collection) with a lock so concurrent
   readers never spawn duplicate ``conda`` subprocesses or see an uninitialized
   ``None`` cache. Rely on ``subprocess.check_output()`` to reap its own child
   rather than calling upstream's process-wide ``wait_for_child_processes_cleanup()``
   from a background thread. Eager initialization is preserved whenever
   ``kernelspec_path`` is set.

2. In ``jupyter_server/services/kernelspecs/handlers.py``, offload synchronous
   ``ksm.get_all_specs`` and ``ksm.get_kernel_spec`` calls to
   ``asyncio.to_thread`` (while awaiting coroutine functions directly), so
   early ``/api/kernelspecs`` requests cannot block Tornado's event loop.

3. In ``jupyter_server/kernelspecs/handlers.py``, apply the same
   ``asyncio.to_thread`` offloading in ``KernelSpecResourceHandler.get()``.

Exact anchors make a future package update fail loudly instead of silently
retaining or misapplying any workaround.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


MARKER = "neurodesktop-nb-conda-kernels-lazy-init"

INIT_FIELDS_BEFORE = """\
        self._conda_info_cache = None
        self._conda_info_cache_expiry = None
        self._conda_info_cache_thread = None
"""

INIT_FIELDS_AFTER = f"""\
        # {MARKER}
        self._conda_info_cache = None
        self._conda_info_cache_expiry = None
        self._conda_info_cache_thread = None
        self._conda_info_cache_lock = threading.Lock()
"""

INIT_LOG_BEFORE = """\
        self.log.info(
            "nb_conda_kernels | enabled, %s kernels found.", len(self._conda_kspecs)
        )
"""

INIT_LOG_AFTER = f"""\
        # {MARKER}
        if self.kernelspec_path is not None:
            self.log.info(
                "nb_conda_kernels | enabled, %s kernels found.",
                len(self._conda_kspecs),
            )
        else:
            self._start_initial_conda_info_warmup()
            self.log.info("nb_conda_kernels | enabled (background kernel discovery).")
"""

CONDA_INFO_BEFORE = """\
    @property
    def _conda_info(self):
        \"\"\" Get and parse the whole conda information output

            Caches the information for CACHE_TIMEOUT seconds, as this is
            relatively expensive.
        \"\"\"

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
"""

CONDA_INFO_AFTER = f"""\
    def _get_conda_info_data(self):
        # {MARKER}
        # subprocess.check_output() already reaps its own child; avoid calling
        # process-wide wait_for_child_processes_cleanup() from a worker thread
        # where it could reap unrelated children started concurrently.
        shell = CONDA_EXE == 'conda' and sys.platform.startswith('win')
        try:
            out = subprocess.check_output([CONDA_EXE, "info", "--json"], shell=shell)
            conda_info = json.loads(out)
            return conda_info, None
        except Exception as err:
            return None, err

    def _start_initial_conda_info_warmup(self):
        # {MARKER}
        class CondaInfoWarmupThread(threading.Thread):
            daemon = True

            def __init__(self, manager):
                super().__init__()
                self._manager = manager
                self.out = None
                self.err = None

            def run(self):
                self.out, self.err = self._manager._get_conda_info_data()

        t = CondaInfoWarmupThread(self)
        self._conda_info_cache_thread = t
        t.start()

    @property
    def _conda_info(self):
        \"\"\" Get and parse the whole conda information output

            Caches the information for CACHE_TIMEOUT seconds, as this is
            relatively expensive.
        \"\"\"

        get_conda_info_data = self._get_conda_info_data

        class CondaInfoThread(threading.Thread):
          daemon = True

          def run(self):
            self.out, self.err = get_conda_info_data()

        with self._conda_info_cache_lock:
          expiry = self._conda_info_cache_expiry
          t = self._conda_info_cache_thread

          # cache is empty
          if expiry is None:
            if t is not None:
              self.log.debug("nb_conda_kernels | collecting initial conda info (background warmup)")
              t.join()
              conda_info, err = t.out, t.err
              self._conda_info_cache_thread = None
            else:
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
            self._conda_info_cache_thread = t
            t.start()

          return self._conda_info_cache
"""

HANDLERS_IMPORT_BEFORE = """\
import asyncio
import glob
"""

HANDLERS_IMPORT_AFTER = f"""\
import asyncio
import glob
import inspect  # {MARKER}
"""

HANDLERS_ALL_SPECS_BEFORE = """\
        kspecs = await ensure_async(ksm.get_all_specs())
"""

HANDLERS_ALL_SPECS_AFTER = f"""\
        # {MARKER}
        if inspect.iscoroutinefunction(ksm.get_all_specs):
            kspecs = await ksm.get_all_specs()
        else:
            kspecs = await ensure_async(await asyncio.to_thread(ksm.get_all_specs))
"""

HANDLERS_SINGLE_SPEC_BEFORE = """\
        try:
            spec = await ensure_async(ksm.get_kernel_spec(kernel_name))
        except KeyError as e:
"""

HANDLERS_SINGLE_SPEC_AFTER = f"""\
        try:
            # {MARKER}
            if inspect.iscoroutinefunction(ksm.get_kernel_spec):
                spec = await ksm.get_kernel_spec(kernel_name)
            else:
                spec = await ensure_async(
                    await asyncio.to_thread(ksm.get_kernel_spec, kernel_name)
                )
        except KeyError as e:
"""

RESOURCE_IMPORT_BEFORE = """\
import mimetypes
"""

RESOURCE_IMPORT_AFTER = f"""\
import asyncio  # {MARKER}
import inspect
import mimetypes
"""

RESOURCE_SPEC_BEFORE = """\
        try:
            kspec = await ensure_async(ksm.get_kernel_spec(kernel_name))
            self.root = kspec.resource_dir
"""

RESOURCE_SPEC_AFTER = f"""\
        try:
            # {MARKER}
            if inspect.iscoroutinefunction(ksm.get_kernel_spec):
                kspec = await ksm.get_kernel_spec(kernel_name)
            else:
                kspec = await ensure_async(
                    await asyncio.to_thread(ksm.get_kernel_spec, kernel_name)
                )
            self.root = kspec.resource_dir
"""


def installed_package_dir() -> Path:
    """Locate nb_conda_kernels without importing its manager."""
    spec = importlib.util.find_spec("nb_conda_kernels")
    if spec is None or not spec.submodule_search_locations:
        raise ValueError("nb_conda_kernels is not installed")
    return Path(next(iter(spec.submodule_search_locations)))


def _installed_jupyter_server_dir() -> Path:
    spec = importlib.util.find_spec("jupyter_server")
    if spec is None or not spec.submodule_search_locations:
        raise ValueError("jupyter_server is not installed")
    return Path(next(iter(spec.submodule_search_locations)))


def installed_kernelspec_handlers_path() -> Path:
    """Locate jupyter_server's services kernelspecs handlers without importing."""
    return _installed_jupyter_server_dir() / "services" / "kernelspecs" / "handlers.py"


def installed_resource_handlers_path() -> Path:
    """Locate jupyter_server's kernelspecs resource handler without importing."""
    return _installed_jupyter_server_dir() / "kernelspecs" / "handlers.py"


def _plan_manager_patch(manager_path: Path) -> str | None:
    text = manager_path.read_text(encoding="utf-8")
    if MARKER in text:
        return None
    seams = (
        ("CondaKernelSpecManager.__init__ fields", INIT_FIELDS_BEFORE, INIT_FIELDS_AFTER),
        ("CondaKernelSpecManager.__init__ log", INIT_LOG_BEFORE, INIT_LOG_AFTER),
        ("CondaKernelSpecManager._conda_info", CONDA_INFO_BEFORE, CONDA_INFO_AFTER),
    )
    for name, before, after in seams:
        if text.count(before) != 1:
            raise ValueError(
                f"{name} anchor did not match exactly once; "
                "reassess the background-discovery workaround"
            )
        text = text.replace(before, after)
    return text


def _plan_handlers_patch(handlers_path: Path) -> str | None:
    text = handlers_path.read_text(encoding="utf-8")
    if MARKER in text:
        return None
    seams = (
        ("kernelspecs handlers import", HANDLERS_IMPORT_BEFORE, HANDLERS_IMPORT_AFTER),
        (
            "MainKernelSpecHandler.get_all_specs",
            HANDLERS_ALL_SPECS_BEFORE,
            HANDLERS_ALL_SPECS_AFTER,
        ),
        (
            "KernelSpecHandler.get_kernel_spec",
            HANDLERS_SINGLE_SPEC_BEFORE,
            HANDLERS_SINGLE_SPEC_AFTER,
        ),
    )
    for name, before, after in seams:
        if text.count(before) != 1:
            raise ValueError(
                f"{name} anchor did not match exactly once; "
                "reassess the async kernelspec handler workaround"
            )
        text = text.replace(before, after)
    return text


def _plan_resource_handlers_patch(resource_path: Path) -> str | None:
    text = resource_path.read_text(encoding="utf-8")
    if MARKER in text:
        return None
    seams = (
        ("kernelspec resource handler import", RESOURCE_IMPORT_BEFORE, RESOURCE_IMPORT_AFTER),
        (
            "KernelSpecResourceHandler.get_kernel_spec",
            RESOURCE_SPEC_BEFORE,
            RESOURCE_SPEC_AFTER,
        ),
    )
    for name, before, after in seams:
        if text.count(before) != 1:
            raise ValueError(
                f"{name} anchor did not match exactly once; "
                "reassess the async kernelspec resource handler workaround"
            )
        text = text.replace(before, after)
    return text


def patch_package(
    package_dir: Path,
    handlers_path: Path | None = None,
    resource_handlers_path: Path | None = None,
) -> bool:
    """Patch *package_dir* (and optionally handler files) atomically."""
    writes: dict[Path, str] = {}

    manager_path = Path(package_dir) / "manager.py"
    new_manager = _plan_manager_patch(manager_path)
    if new_manager is not None:
        writes[manager_path] = new_manager

    if handlers_path is not None:
        resolved_handlers = Path(handlers_path)
        new_handlers = _plan_handlers_patch(resolved_handlers)
        if new_handlers is not None:
            writes[resolved_handlers] = new_handlers

    if resource_handlers_path is not None:
        resolved_resource = Path(resource_handlers_path)
        new_resource = _plan_resource_handlers_patch(resolved_resource)
        if new_resource is not None:
            writes[resolved_resource] = new_resource

    for path, content in writes.items():
        path.write_text(content, encoding="utf-8")
    return bool(writes)


def main() -> int:
    package_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else installed_package_dir()
    handlers_path = (
        Path(sys.argv[2])
        if len(sys.argv) > 2
        else (installed_kernelspec_handlers_path() if len(sys.argv) <= 1 else None)
    )
    resource_handlers_path = (
        Path(sys.argv[3])
        if len(sys.argv) > 3
        else (installed_resource_handlers_path() if len(sys.argv) <= 1 else None)
    )
    try:
        changed = patch_package(
            package_dir,
            handlers_path=handlers_path,
            resource_handlers_path=resource_handlers_path,
        )
    except (OSError, ValueError) as exc:
        print(f"ERROR: failed to patch nb_conda_kernels: {exc}", file=sys.stderr)
        return 1

    state = "applied" if changed else "already present"
    print(f"nb_conda_kernels background-discovery workaround {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
