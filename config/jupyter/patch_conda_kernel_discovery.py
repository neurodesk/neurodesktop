#!/usr/bin/env python3
"""Warm nb_conda_kernels' initial conda scan off Jupyter's startup thread.

``nb_conda_kernels==2.5.1`` evaluates ``len(self._conda_kspecs)`` inside
``CondaKernelSpecManager.__init__()`` solely to log the discovered kernel count.
That spawns ``conda info --json`` synchronously (~1.2-4.3 s warm, ~5-10 s cold)
before Jupyter Server binds port 8888.

When ``kernelspec_path`` is ``None`` (the default dynamic mode used by Jupyter
Server), this patch starts a single daemon warm-up thread during ``__init__()``
so ``conda info --json`` overlaps with extension loading and browser launch
instead of blocking port binding or freezing the first ``/api/kernelspecs``
request. Concurrent first readers coordinate through a lock and join that single
warm-up thread once, so no duplicate ``conda`` subprocess is spawned and no
reader sees an uninitialized ``None`` cache. When ``kernelspec_path`` is set
(e.g. ``python -m nb_conda_kernels install``), eager initialization is preserved.

Exact anchors make a future package update fail loudly instead of silently
retaining or misapplying this workaround.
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
"""

CONDA_INFO_AFTER = f"""\
    def _get_conda_info_data(self):
        # {MARKER}
        shell = CONDA_EXE == 'conda' and sys.platform.startswith('win')
        try:
            out = subprocess.check_output([CONDA_EXE, "info", "--json"], shell=shell)
            conda_info = json.loads(out)
            return conda_info, None
        except Exception as err:
            return None, err
        finally:
            self.wait_for_child_processes_cleanup()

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
          def run(self):
            self.out, self.err = get_conda_info_data()

        expiry = self._conda_info_cache_expiry
        t = self._conda_info_cache_thread

        # cache is empty
        if expiry is None:
          with self._conda_info_cache_lock:
            if self._conda_info_cache_expiry is None:
              warmup = self._conda_info_cache_thread
              if warmup is not None:
                self.log.debug("nb_conda_kernels | collecting initial conda info (background warmup)")
                warmup.join()
                conda_info, err = warmup.out, warmup.err
                self._conda_info_cache_thread = None
              else:
                self.log.debug("nb_conda_kernels | refreshing conda info (blocking call)")
                conda_info, err = get_conda_info_data()
              if conda_info is None:
                self.log.error("nb_conda_kernels | couldn't call conda:\\n%s", err)
              self._conda_info_cache = conda_info
              self._conda_info_cache_expiry = time.time() + CACHE_TIMEOUT
"""


def installed_package_dir() -> Path:
    """Locate nb_conda_kernels without importing its manager."""
    spec = importlib.util.find_spec("nb_conda_kernels")
    if spec is None or not spec.submodule_search_locations:
        raise ValueError("nb_conda_kernels is not installed")
    return Path(next(iter(spec.submodule_search_locations)))


def patch_package(package_dir: Path) -> bool:
    """Patch *package_dir* and return whether files changed."""
    manager_path = Path(package_dir) / "manager.py"
    text = manager_path.read_text(encoding="utf-8")

    if MARKER in text:
        return False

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

    manager_path.write_text(text, encoding="utf-8")
    return True


def main() -> int:
    package_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else installed_package_dir()
    try:
        changed = patch_package(package_dir)
    except (OSError, ValueError) as exc:
        print(f"ERROR: failed to patch nb_conda_kernels: {exc}", file=sys.stderr)
        return 1

    state = "applied" if changed else "already present"
    print(f"nb_conda_kernels background-discovery workaround {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
