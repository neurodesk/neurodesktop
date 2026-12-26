#!/usr/bin/env python3
"""Patch two jupyter-server-mcp 0.3.0 startup behaviors at image build time.

1. ``jupyter-server-mcp==0.3.0`` starts FastMCP through its own embedded HTTP
   runner and calls ``log_server_banner()`` unconditionally, bypassing
   FastMCP's ``show_server_banner`` setting. The banner is a multi-line ASCII
   box (including a hosting ad) printed into the Jupyter server log on every
   boot; the image sets ``FASTMCP_SHOW_SERVER_BANNER=0`` and the first
   workaround makes the extension respect it.

2. ``extension.py`` imports ``MCPServer`` (pulling ``fastmcp``, ``mcp``,
   ``griffe``, ``pydantic_settings``, and ``uvicorn``) at module top level
   during extension linking and awaits ``start_extension()`` inside Jupyter
   Server's startup hook (~1.2 s warm, ~5.7 s cold before HTTP answers).
   ``MCPServer`` is only used inside ``start_extension()``. The second
   workaround defers the import via ``asyncio.to_thread`` inside a background
   startup task and cancels it cleanly on ``stop_extension()``.

Exact anchors make a future package update fail loudly instead of silently
retaining or misapplying either workaround.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


MARKER = "neurodesktop-mcp-honor-banner-setting"

BANNER_BEFORE = """\
        log_server_banner(server=self.mcp)
"""

BANNER_AFTER = f"""\
        # {MARKER}
        if fastmcp_settings.show_server_banner:
            log_server_banner(server=self.mcp)
"""

# The replacement relies on this existing import in mcp_server.py.
SETTINGS_IMPORT = "from fastmcp import settings as fastmcp_settings\n"

LAZY_START_MARKER = "neurodesktop-mcp-lazy-start"

EXTENSION_REQUIRED_IMPORTS = (
    "import asyncio\n",
    "import contextlib\n",
    "import importlib\n",
)

EXTENSION_IMPORT_BEFORE = """\
from .mcp_server import MCPServer
"""

EXTENSION_IMPORT_AFTER = f"""\
# {LAZY_START_MARKER}
"""

EXTENSION_CONSTRUCT_BEFORE = """\
            self.mcp_server_instance = MCPServer(
                parent=self, name=self.mcp_name, port=self.mcp_port
            )
"""

EXTENSION_CONSTRUCT_AFTER = f"""\
            # {LAZY_START_MARKER}
            mcp_mod = await asyncio.to_thread(
                importlib.import_module, "jupyter_server_mcp.mcp_server"
            )
            self.mcp_server_instance = mcp_mod.MCPServer(
                parent=self, name=self.mcp_name, port=self.mcp_port
            )
"""

EXTENSION_START_STOP_BEFORE = """\
    async def _start_jupyter_server_extension(self, serverapp):  # noqa: ARG002
        \"\"\"Start the extension - called after Jupyter Server starts.\"\"\"
        await self.start_extension()

    async def stop_extension(self):
        \"\"\"Stop the extension - called when Jupyter Server shuts down.\"\"\"
        try:
            await self._stop_mcp_server_task()
        finally:
            self._clear_runtime_info()
            self.mcp_server_task = None
            self.mcp_server_instance = None
        self.log.info("MCP server stopped")
"""

EXTENSION_START_STOP_AFTER = f"""\
    async def _run_deferred_start(self):
        # {LAZY_START_MARKER}
        try:
            await self.start_extension()
        except asyncio.CancelledError:
            raise
        except Exception:
            # start_extension() already logged and cleaned up the failure.
            pass
        finally:
            if getattr(self, "_mcp_boot_task", None) is asyncio.current_task():
                self._mcp_boot_task = None

    async def _start_jupyter_server_extension(self, serverapp):  # noqa: ARG002
        \"\"\"Start the extension - called after Jupyter Server starts.\"\"\"
        # {LAZY_START_MARKER}
        if getattr(self, "_mcp_stopping", False):
            return
        boot_task = getattr(self, "_mcp_boot_task", None)
        if boot_task is not None and not boot_task.done():
            return
        if self.mcp_server_task is not None and not self.mcp_server_task.done():
            return
        self._mcp_boot_task = asyncio.create_task(self._run_deferred_start())

    async def stop_extension(self):
        \"\"\"Stop the extension - called when Jupyter Server shuts down.\"\"\"
        # {LAZY_START_MARKER}
        self._mcp_stopping = True
        try:
            boot_task = getattr(self, "_mcp_boot_task", None)
            if boot_task is not None and not boot_task.done():
                boot_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await boot_task
            self._mcp_boot_task = None
            try:
                await self._stop_mcp_server_task()
            finally:
                self._clear_runtime_info()
                self.mcp_server_task = None
                self.mcp_server_instance = None
            self.log.info("MCP server stopped")
        finally:
            self._mcp_stopping = False
"""


def installed_package_dir() -> Path:
    """Locate the installed package without importing its server extension."""
    spec = importlib.util.find_spec("jupyter_server_mcp")
    if spec is None or not spec.submodule_search_locations:
        raise ValueError("jupyter_server_mcp is not installed")
    return Path(next(iter(spec.submodule_search_locations)))


def _plan_banner_patch(server_path: Path) -> str | None:
    text = server_path.read_text(encoding="utf-8")
    if MARKER in text:
        return None
    if SETTINGS_IMPORT not in text:
        raise ValueError(
            "mcp_server.py no longer imports fastmcp settings; "
            "reassess the banner workaround"
        )
    if text.count(BANNER_BEFORE) != 1:
        raise ValueError(
            "banner anchor did not match exactly once; "
            "reassess the banner workaround"
        )
    return text.replace(BANNER_BEFORE, BANNER_AFTER)


def _plan_lazy_start_patch(extension_path: Path) -> str | None:
    text = extension_path.read_text(encoding="utf-8")
    if LAZY_START_MARKER in text:
        return None
    for required in EXTENSION_REQUIRED_IMPORTS:
        if required not in text:
            raise ValueError(
                f"extension.py no longer has {required.strip()!r}; "
                "reassess the lazy-start workaround"
            )
    seams = (
        ("MCPServer import", EXTENSION_IMPORT_BEFORE, EXTENSION_IMPORT_AFTER),
        (
            "MCPServer construction",
            EXTENSION_CONSTRUCT_BEFORE,
            EXTENSION_CONSTRUCT_AFTER,
        ),
        (
            "extension start/stop lifecycle",
            EXTENSION_START_STOP_BEFORE,
            EXTENSION_START_STOP_AFTER,
        ),
    )
    for name, before, after in seams:
        if text.count(before) != 1:
            raise ValueError(
                f"{name} anchor did not match exactly once; "
                "reassess the lazy-start workaround"
            )
        text = text.replace(before, after)
    return text


def patch_package(package_dir: Path) -> bool:
    """Patch *package_dir* and return whether any files changed.

    All anchors are validated before any file is written so a mismatch leaves
    the package untouched.
    """
    package_dir = Path(package_dir)
    writes: dict[Path, str] = {}

    server_path = package_dir / "mcp_server.py"
    new_server = _plan_banner_patch(server_path)
    if new_server is not None:
        writes[server_path] = new_server

    extension_path = package_dir / "extension.py"
    new_extension = _plan_lazy_start_patch(extension_path)
    if new_extension is not None:
        writes[extension_path] = new_extension

    for path, content in writes.items():
        path.write_text(content, encoding="utf-8")
    return bool(writes)


def main() -> int:
    package_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else installed_package_dir()
    try:
        changed = patch_package(package_dir)
    except (OSError, ValueError) as exc:
        print(f"ERROR: failed to patch jupyter-server-mcp: {exc}", file=sys.stderr)
        return 1

    state = "applied" if changed else "already present"
    print(f"jupyter-server-mcp startup workarounds {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
