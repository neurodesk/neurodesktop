"""Build-time workaround contracts for jupyter-server-mcp banner and lazy startup."""

import asyncio
import importlib
import runpy
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from testlib import load_source_module, repo_path


SERVER_SOURCE = '''import uvicorn
from fastmcp import settings as fastmcp_settings
from fastmcp.utilities.cli import log_server_banner


class MCPServer:
    async def _run_http_async_without_signals(self, host, port):
        """Run FastMCP over HTTP without taking over process signal handlers."""
        transport = "http"
        app = self.mcp.http_app(transport=transport)

        log_server_banner(server=self.mcp)

        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=fastmcp_settings.log_level.lower(),
        )
'''

EXTENSION_SOURCE = '''import asyncio
import contextlib
import importlib

from .mcp_server import MCPServer


class MCPExtensionApp:
    mcp_name = "Test MCP"
    mcp_port = 3001
    mcp_server_instance = None
    mcp_server_task = None

    def __init__(
        self,
        *,
        fail_start=False,
        bind_gate=None,
        bind_entered=None,
        stop_gate=None,
        stop_entered=None,
    ):
        self.fail_start = fail_start
        self.bind_gate = bind_gate
        self.bind_entered = bind_entered
        self.stop_gate = stop_gate
        self.stop_entered = stop_entered
        self.logs = []
        self.stopped = False
        self.cleared = False
        self.start_calls = 0
        self.log = self

    def info(self, msg):
        self.logs.append(("info", msg))

    def error(self, msg):
        self.logs.append(("error", msg))

    def _clear_runtime_info(self):
        self.cleared = True

    async def _stop_mcp_server_task(self):
        if self.stop_entered is not None:
            self.stop_entered.set()
        if self.stop_gate is not None:
            await self.stop_gate.wait()
        if self.mcp_server_task is not None and not self.mcp_server_task.done():
            self.mcp_server_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.mcp_server_task
        self.stopped = True

    async def start_extension(self):
        self.start_calls += 1
        try:
            if self.fail_start:
                raise RuntimeError("boom")
            self.mcp_server_instance = MCPServer(
                parent=self, name=self.mcp_name, port=self.mcp_port
            )
            self.mcp_server_task = asyncio.create_task(
                self.mcp_server_instance.start_server()
            )
            if self.bind_entered is not None:
                self.bind_entered.set()
            if self.bind_gate is not None:
                await self.bind_gate.wait()
        except Exception as e:
            if self.mcp_server_task and not self.mcp_server_task.done():
                self.mcp_server_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.mcp_server_task
            self._clear_runtime_info()
            self.mcp_server_task = None
            self.mcp_server_instance = None
            self.log.error(f"Failed to start MCP server: {e}")
            raise

    async def _start_jupyter_server_extension(self, serverapp):  # noqa: ARG002
        """Start the extension - called after Jupyter Server starts."""
        await self.start_extension()

    async def stop_extension(self):
        """Stop the extension - called when Jupyter Server shuts down."""
        try:
            await self._stop_mcp_server_task()
        finally:
            self._clear_runtime_info()
            self.mcp_server_task = None
            self.mcp_server_instance = None
        self.log.info("MCP server stopped")
'''


def load_patcher_module():
    return load_source_module(
        "jupyter_server_mcp_patch",
        "/opt/neurodesktop/patch_jupyter_server_mcp.py",
        "config/jupyter/patch_jupyter_server_mcp.py",
    )


def write_upstream_fixture(package_dir):
    (package_dir / "mcp_server.py").write_text(SERVER_SOURCE, encoding="utf-8")
    (package_dir / "extension.py").write_text(EXTENSION_SOURCE, encoding="utf-8")


def test_patch_honors_banner_setting_without_skipping_http_setup(tmp_path, monkeypatch):
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)
    assert patcher.patch_package(tmp_path)
    patched = {path: path.read_bytes() for path in tmp_path.glob("*.py")}
    assert not patcher.patch_package(tmp_path)
    assert {path: path.read_bytes() for path in patched} == patched

    settings = SimpleNamespace(log_level="INFO", show_server_banner=False)
    banner, config = Mock(), Mock()
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(Config=config))
    monkeypatch.setitem(sys.modules, "fastmcp", SimpleNamespace(settings=settings))
    monkeypatch.setitem(
        sys.modules, "fastmcp.utilities.cli", SimpleNamespace(log_server_banner=banner)
    )
    server = runpy.run_path(str(tmp_path / "mcp_server.py"))["MCPServer"]()
    server.mcp = Mock()
    for enabled in (False, True):
        settings.show_server_banner = enabled
        config.reset_mock()
        asyncio.run(server._run_http_async_without_signals("127.0.0.1", 3001))
        config.assert_called_once_with(
            server.mcp.http_app.return_value, host="127.0.0.1", port=3001, log_level="info"
        )
        if enabled:
            banner.assert_called_once_with(server=server.mcp)
        else:
            banner.assert_not_called()


def test_patched_extension_lifecycle_idempotency_cancellation_and_errors(
    tmp_path, monkeypatch
):
    patcher = load_patcher_module()
    pkg_dir = tmp_path / "jupyter_server_mcp"
    pkg_dir.mkdir()
    write_upstream_fixture(pkg_dir)
    assert patcher.patch_package(pkg_dir)

    # Replace mcp_server.py with a lightweight spy after patching so we can
    # verify that importing extension.py does not import mcp_server.py and
    # simulate an active server task.
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "mcp_server.py").write_text(
        "import asyncio\n"
        "class MCPServer:\n"
        "    def __init__(self, *, parent, name, port):\n"
        "        self.parent = parent\n"
        "        self.name = name\n"
        "        self.port = port\n"
        "        self.cancelled = False\n"
        "    async def start_server(self):\n"
        "        try:\n"
        "            await asyncio.Future()\n"
        "        except asyncio.CancelledError:\n"
        "            self.cancelled = True\n"
        "            raise\n",
        encoding="utf-8",
    )

    saved = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name == "jupyter_server_mcp" or name.startswith("jupyter_server_mcp.")
    }
    monkeypatch.syspath_prepend(str(tmp_path))

    try:
        ext_mod = importlib.import_module("jupyter_server_mcp.extension")
        assert "jupyter_server_mcp.mcp_server" not in sys.modules

        async def scenario():
            # 1. Deferred start returns immediately before bind finishes;
            #    repeated start while booting or running is idempotent.
            bind_entered = asyncio.Event()
            bind_gate = asyncio.Event()
            app = ext_mod.MCPExtensionApp(
                bind_entered=bind_entered, bind_gate=bind_gate
            )
            await app._start_jupyter_server_extension(None)
            await bind_entered.wait()
            first_boot_task = app._mcp_boot_task
            assert first_boot_task is not None and not first_boot_task.done()

            # Repeated start while booting must NOT replace or duplicate the task.
            await app._start_jupyter_server_extension(None)
            assert app._mcp_boot_task is first_boot_task
            assert app.start_calls == 1

            bind_gate.set()
            await first_boot_task
            assert app._mcp_boot_task is None
            assert app.mcp_server_instance is not None
            assert app.mcp_server_task is not None and not app.mcp_server_task.done()

            # Repeated start while already running is a no-op.
            await app._start_jupyter_server_extension(None)
            assert app._mcp_boot_task is None
            assert app.start_calls == 1

            server_inst = app.mcp_server_instance
            await app.stop_extension()
            assert server_inst.cancelled is True
            assert app.stopped is True
            assert app.cleared is True
            assert app.mcp_server_instance is None

            # 2. Overlapping starts followed by stop while in-flight at bind gate
            #    must cancel both boot and server tasks and never resurrect later.
            in_flight_entered = asyncio.Event()
            in_flight_gate = asyncio.Event()
            overlap_app = ext_mod.MCPExtensionApp(
                bind_entered=in_flight_entered, bind_gate=in_flight_gate
            )
            await overlap_app._start_jupyter_server_extension(None)
            await in_flight_entered.wait()
            await overlap_app._start_jupyter_server_extension(None)
            assert overlap_app.start_calls == 1
            in_flight_server = overlap_app.mcp_server_instance
            await overlap_app.stop_extension()
            in_flight_gate.set()
            await asyncio.sleep(0)
            assert in_flight_server.cancelled is True
            assert overlap_app.mcp_server_instance is None
            assert overlap_app.mcp_server_task is None
            assert overlap_app._mcp_boot_task is None

            # 3. Cancellation while the real asyncio.to_thread worker is blocked
            #    mid-import inside importlib.import_module.
            worker_entered = threading.Event()
            worker_release = threading.Event()
            orig_import_module = ext_mod.importlib.import_module

            def blocking_import_module(name, package=None):
                if name == "jupyter_server_mcp.mcp_server":
                    worker_entered.set()
                    worker_release.wait(timeout=5)
                return orig_import_module(name, package)

            monkeypatch.setattr(
                ext_mod.importlib, "import_module", blocking_import_module
            )
            try:
                imp_app = ext_mod.MCPExtensionApp()
                await imp_app._start_jupyter_server_extension(None)
                assert await asyncio.to_thread(worker_entered.wait, 2)
                await imp_app.stop_extension()
                worker_release.set()
                await asyncio.sleep(0)
                assert imp_app.mcp_server_instance is None
                assert imp_app._mcp_boot_task is None
            finally:
                worker_release.set()
                monkeypatch.setattr(
                    ext_mod.importlib, "import_module", orig_import_module
                )

            # 4. New starts requested while stop_extension() is in progress are ignored.
            stop_entered = asyncio.Event()
            stop_gate = asyncio.Event()
            stopping_app = ext_mod.MCPExtensionApp(
                stop_entered=stop_entered, stop_gate=stop_gate
            )
            stop_coro = asyncio.create_task(stopping_app.stop_extension())
            await stop_entered.wait()
            await stopping_app._start_jupyter_server_extension(None)
            assert stopping_app._mcp_boot_task is None
            stop_gate.set()
            await stop_coro
            assert stopping_app.start_calls == 0

            # 5. Background startup failure is logged without unretrieved task
            #    exception, while direct start_extension() still raises.
            failing_app = ext_mod.MCPExtensionApp(fail_start=True)
            await failing_app._start_jupyter_server_extension(None)
            assert failing_app._mcp_boot_task is not None
            await failing_app._mcp_boot_task
            assert failing_app._mcp_boot_task is None
            assert any(
                level == "error" and "boom" in msg for level, msg in failing_app.logs
            )

            direct_fail = ext_mod.MCPExtensionApp(fail_start=True)
            with pytest.raises(RuntimeError, match="boom"):
                await direct_fail.start_extension()

        asyncio.run(scenario())
    finally:
        for name in list(sys.modules):
            if name == "jupyter_server_mcp" or name.startswith("jupyter_server_mcp."):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


def test_patch_refuses_anchor_drift_atomically(tmp_path):
    """A jupyter-server-mcp upgrade that reshapes either file must fail the
    image build without leaving the other file partially patched."""
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)
    (tmp_path / "mcp_server.py").write_text(
        "from fastmcp import settings as fastmcp_settings\nupstream changed\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="banner anchor"):
        patcher.patch_package(tmp_path)
    assert (tmp_path / "extension.py").read_text(encoding="utf-8") == EXTENSION_SOURCE

    write_upstream_fixture(tmp_path)
    (tmp_path / "extension.py").write_text(
        "import asyncio\nimport contextlib\nimport importlib\nupstream changed\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="MCPServer import anchor"):
        patcher.patch_package(tmp_path)
    assert (tmp_path / "mcp_server.py").read_text(encoding="utf-8") == SERVER_SOURCE


def test_patch_refuses_when_settings_import_is_gone(tmp_path):
    """The replacement references fastmcp_settings; without the import the
    patched module would crash at banner time."""
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)
    (tmp_path / "mcp_server.py").write_text(
        "        log_server_banner(server=self.mcp)\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="settings"):
        patcher.patch_package(tmp_path)


def test_image_disables_the_banner_and_applies_workaround_after_pin():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")

    # The setting the patched call honors must be exported image-wide.
    assert "ENV FASTMCP_SHOW_SERVER_BANNER=0" in dockerfile

    package_pin = dockerfile.index("jupyter-server-mcp==0.3.0")
    patch_install = dockerfile.index("/opt/neurodesktop/patch_jupyter_server_mcp.py")
    patch_run = dockerfile.index(
        "/opt/conda/bin/python /opt/neurodesktop/patch_jupyter_server_mcp.py"
    )
    assert package_pin < patch_install < patch_run
