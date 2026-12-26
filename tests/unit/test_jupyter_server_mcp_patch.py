"""Build-time workaround contracts for jupyter-server-mcp banner and lazy startup."""

import asyncio
import importlib
import sys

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

    def __init__(self, *, fail_start=False, start_gate=None):
        self.fail_start = fail_start
        self.start_gate = start_gate
        self.logs = []
        self.stopped = False
        self.cleared = False
        self.log = self

    def info(self, msg):
        self.logs.append(("info", msg))

    def error(self, msg):
        self.logs.append(("error", msg))

    def _clear_runtime_info(self):
        self.cleared = True

    async def _stop_mcp_server_task(self):
        self.stopped = True

    async def start_extension(self):
        try:
            if self.start_gate is not None:
                await self.start_gate.wait()
            if self.fail_start:
                raise RuntimeError("boom")
            self.mcp_server_instance = MCPServer(
                parent=self, name=self.mcp_name, port=self.mcp_port
            )
        except Exception as e:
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


def test_patch_gates_banner_and_defers_startup_idempotently(tmp_path):
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)

    assert patcher.patch_package(tmp_path)

    server_text = (tmp_path / "mcp_server.py").read_text(encoding="utf-8")
    assert patcher.MARKER in server_text
    assert (
        "        if fastmcp_settings.show_server_banner:\n"
        "            log_server_banner(server=self.mcp)\n"
    ) in server_text
    assert "\n        log_server_banner(server=self.mcp)\n" not in server_text
    compile(server_text, "mcp_server.py", "exec")

    ext_text = (tmp_path / "extension.py").read_text(encoding="utf-8")
    assert patcher.LAZY_START_MARKER in ext_text
    assert "\nfrom .mcp_server import MCPServer\n" not in ext_text
    assert 'importlib.import_module, "jupyter_server_mcp.mcp_server"' in ext_text
    compile(ext_text, "extension.py", "exec")

    assert not patcher.patch_package(tmp_path)


def test_patched_extension_starts_lazily_cancels_cleanly_and_handles_errors(
    tmp_path, monkeypatch
):
    patcher = load_patcher_module()
    pkg_dir = tmp_path / "jupyter_server_mcp"
    pkg_dir.mkdir()
    write_upstream_fixture(pkg_dir)
    assert patcher.patch_package(pkg_dir)

    # Replace mcp_server.py with a lightweight spy after patching so we can
    # verify that importing extension.py does not import mcp_server.py.
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "mcp_server.py").write_text(
        "class MCPServer:\n"
        "    def __init__(self, *, parent, name, port):\n"
        "        self.parent = parent\n"
        "        self.name = name\n"
        "        self.port = port\n",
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
            # 1. Deferred start returns immediately while start_gate blocks,
            #    then completes in background and imports MCPServer.
            gate = asyncio.Event()
            app = ext_mod.MCPExtensionApp(start_gate=gate)
            await app._start_jupyter_server_extension(None)
            assert app.mcp_server_instance is None
            assert not app._mcp_boot_task.done()
            gate.set()
            await app._mcp_boot_task
            assert app.mcp_server_instance is not None
            assert app.mcp_server_instance.port == 3001
            await app.stop_extension()
            assert app.stopped is True
            assert app.cleared is True

            # 2. Stopping while boot task is still pending cancels it cleanly.
            blocked_gate = asyncio.Event()
            stopping_app = ext_mod.MCPExtensionApp(start_gate=blocked_gate)
            await stopping_app._start_jupyter_server_extension(None)
            await stopping_app.stop_extension()
            assert stopping_app._mcp_boot_task is None
            assert stopping_app.stopped is True
            assert stopping_app.cleared is True

            # 3. Background startup failure is logged without unretrieved task
            #    exception, while direct start_extension() still raises.
            failing_app = ext_mod.MCPExtensionApp(fail_start=True)
            await failing_app._start_jupyter_server_extension(None)
            await failing_app._mcp_boot_task
            assert any(level == "error" and "boom" in msg for level, msg in failing_app.logs)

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
