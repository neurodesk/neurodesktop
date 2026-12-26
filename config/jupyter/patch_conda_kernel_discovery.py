#!/usr/bin/env python3
"""Avoid blocking Jupyter startup on nb_conda_kernels' initial conda scan.

``nb_conda_kernels==2.5.1`` evaluates ``len(self._conda_kspecs)`` inside
``CondaKernelSpecManager.__init__()`` solely to log the discovered kernel count.
That spawns ``conda info --json`` synchronously (~1.2-4.3 s warm, ~5-10 s cold)
before Jupyter Server binds port 8888.

When ``kernelspec_path`` is ``None`` (the default dynamic mode used by Jupyter
Server), kernel discovery has no initialization-time side effect and runs
automatically on the first kernelspec query (``find_kernel_specs``,
``get_all_specs``, ``get_kernel_spec``). When ``kernelspec_path`` is set (for
example ``python -m nb_conda_kernels install``), eager discovery is preserved so
on-disk kernelspec installation still runs during initialization.

Exact anchors make a future package update fail loudly instead of silently
retaining or misapplying this workaround.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


MARKER = "neurodesktop-nb-conda-kernels-lazy-init"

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
            self.log.info("nb_conda_kernels | enabled (lazy kernel discovery).")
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

    if text.count(INIT_LOG_BEFORE) != 1:
        raise ValueError(
            "CondaKernelSpecManager.__init__ log anchor did not match exactly once; "
            "reassess the lazy-discovery workaround"
        )

    manager_path.write_text(
        text.replace(INIT_LOG_BEFORE, INIT_LOG_AFTER), encoding="utf-8"
    )
    return True


def main() -> int:
    package_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else installed_package_dir()
    try:
        changed = patch_package(package_dir)
    except (OSError, ValueError) as exc:
        print(f"ERROR: failed to patch nb_conda_kernels: {exc}", file=sys.stderr)
        return 1

    state = "applied" if changed else "already present"
    print(f"nb_conda_kernels lazy-discovery workaround {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
