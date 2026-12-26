"""Build-time workarounds for jupyter-ai-acp-client logging, OpenCode 2, and lazy import."""

import asyncio
import importlib
import re
import sys
from types import ModuleType, SimpleNamespace

import pytest

from testlib import load_source_module, repo_path


CLIENT_SOURCE = '''class DefaultAcpClient:
    async def _handle_agent_message_chunk(self, session_id, content):
        persona = self._personas_by_session.get(session_id)
        if persona is None:
            return
        message_id = self._tool_call_manager.get_or_create_text_message(session_id, persona)
        persona.log.info(f"agent_message_chunk: {len(text)} chars")

    async def session_update(self, session_id, update, **kwargs):
        persona = self._personas_by_session.get(session_id)
        if persona:
            persona.log.info(f"session_update: {type(update).__name__} for session {session_id}")
'''

MANAGER_SOURCE = '''class ToolCallManager:
    def handle_start(self, session_id, update, persona):
        persona.log.info(
            f"tool_call_start: id={update.tool_call_id} title={update.title!r}"
            f" kind={kind_str} locations={locations_paths}"
            f" diffs={len(diffs) if diffs else 0}"
        )

    def handle_progress(self, session_id, update, persona):
        persona.log.info(
            f"tool_call_progress: id={update.tool_call_id} title={update.title!r}"
            f" status={status_str} locations={locations_paths}"
            f" diffs={len(diffs) if diffs else 0}"
        )
'''

OPENCODE_SOURCE = '''def _check_opencode() -> None:
    version_str = version_match.group(1)
    current_version = tuple(int(x) for x in version_str.split("."))

    if current_version < (1, 0, 0) or current_version[0] >= 2:
        raise PersonaRequirementsUnmet(
            f"opencode version {version_str} is installed,"
            " but version >=1.0.0,<2 is required."
            " Please upgrade opencode. See https://opencode.ai for instructions."
        )
'''

ROUTES_SOURCE = '''from __future__ import annotations

from jupyter_server.base.handlers import APIHandler
import tornado

from .base_acp_persona import BaseAcpPersona


class PermissionHandler(APIHandler):
    async def _find_client_for_session(self, session_id: str):
        import logging
        logger = logging.getLogger(__name__)

        persona_managers = (
            self.serverapp.web_app.settings
            .get("jupyter-ai", {})
            .get("persona-managers", {})
        )
        for chat_id, pm in persona_managers.items():
            for persona_id, persona in pm.personas.items():
                if not isinstance(persona, BaseAcpPersona):
                    continue
                if not persona._client_started():
                    continue
                client = await persona.get_client()
                if client.includes_session(session_id):
                    return client
        return None
'''


def load_patcher_module():
    return load_source_module(
        "jupyter_ai_acp_client_patch",
        "/opt/neurodesktop/patch_jupyter_ai_acp_client.py",
        "config/jupyter/patch_jupyter_ai_acp_client.py",
    )


def write_upstream_fixture(package_dir):
    (package_dir / "default_acp_client.py").write_text(CLIENT_SOURCE, encoding="utf-8")
    (package_dir / "tool_call_manager.py").write_text(MANAGER_SOURCE, encoding="utf-8")
    (package_dir / "acp_personas").mkdir()
    (package_dir / "acp_personas/opencode.py").write_text(
        OPENCODE_SOURCE, encoding="utf-8"
    )
    (package_dir / "routes.py").write_text(ROUTES_SOURCE, encoding="utf-8")


def opencode_guard(package_dir):
    """Run the patched persona version guard against an ``opencode --version``."""

    class PersonaRequirementsUnmet(Exception):
        pass

    def check(version):
        namespace = {
            "PersonaRequirementsUnmet": PersonaRequirementsUnmet,
            "version_match": re.search(r"(\d+\.\d+\.\d+)", version),
        }
        exec((package_dir / "acp_personas/opencode.py").read_text(), namespace)
        try:
            namespace["_check_opencode"]()
        except PersonaRequirementsUnmet as error:
            return str(error)
        return None

    return check


def test_patch_demotes_all_per_event_logging_and_is_idempotent(tmp_path):
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)

    assert patcher.patch_package(tmp_path)

    client = (tmp_path / "default_acp_client.py").read_text(encoding="utf-8")
    manager = (tmp_path / "tool_call_manager.py").read_text(encoding="utf-8")
    for text in (client, manager):
        assert patcher.MARKER in text
        assert "log.info" not in text
    assert 'persona.log.debug(f"agent_message_chunk' in client
    assert 'persona.log.debug(f"session_update' in client
    assert 'f"tool_call_start' in manager
    assert 'f"tool_call_progress' in manager
    assert manager.count("persona.log.debug(") == 2

    assert not patcher.patch_package(tmp_path)


def test_patch_admits_opencode_2_and_still_rejects_other_majors(tmp_path):
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)
    check = opencode_guard(tmp_path)
    assert "<2 is required" in check("opencode v2.2.5")

    assert patcher.patch_package(tmp_path)

    assert check("opencode v2.2.5") is None
    assert check("1.19.5") is None
    assert "<3 is required" in check("opencode v3.0.0")
    assert "<3 is required" in check("0.9.0")


def test_patch_defers_base_acp_persona_import_until_permission_lookup(
    tmp_path, monkeypatch
):
    patcher = load_patcher_module()
    pkg_dir = tmp_path / "fake_acp_pkg"
    pkg_dir.mkdir()
    write_upstream_fixture(pkg_dir)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "base_acp_persona.py").write_text(
        "IMPORT_COUNT = 1\n"
        "class BaseAcpPersona:\n"
        "    pass\n",
        encoding="utf-8",
    )

    assert patcher.patch_package(pkg_dir)
    routes_text = (pkg_dir / "routes.py").read_text(encoding="utf-8")
    assert patcher.LAZY_IMPORT_MARKER in routes_text
    assert "\nfrom .base_acp_persona import BaseAcpPersona\n" not in routes_text
    compile(routes_text, "routes.py", "exec")

    # Provide lightweight stubs for jupyter_server and tornado so we can execute
    # the patched routes module without needing the full server stack.
    fake_handlers = ModuleType("jupyter_server.base.handlers")
    fake_handlers.APIHandler = type("APIHandler", (), {})
    fake_base = ModuleType("jupyter_server.base")
    fake_base.handlers = fake_handlers
    fake_js = ModuleType("jupyter_server")
    fake_js.base = fake_base
    fake_tornado = ModuleType("tornado")

    for mod_name, mod in (
        ("jupyter_server", fake_js),
        ("jupyter_server.base", fake_base),
        ("jupyter_server.base.handlers", fake_handlers),
        ("tornado", fake_tornado),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)
    monkeypatch.syspath_prepend(str(tmp_path))

    try:
        routes_mod = importlib.import_module("fake_acp_pkg.routes")
        assert "fake_acp_pkg.base_acp_persona" not in sys.modules

        # First permission lookup imports BaseAcpPersona lazily and matches.
        fake_persona_mod = importlib.import_module("fake_acp_pkg.base_acp_persona")
        assert fake_persona_mod.IMPORT_COUNT == 1

        class StubClient:
            def includes_session(self, session_id: str) -> bool:
                return session_id == "sess-1"

        class StubPersona(fake_persona_mod.BaseAcpPersona):
            def _client_started(self) -> bool:
                return True

            async def get_client(self):
                return StubClient()

        handler = routes_mod.PermissionHandler()
        handler.serverapp = SimpleNamespace(
            web_app=SimpleNamespace(
                settings={
                    "jupyter-ai": {
                        "persona-managers": {
                            "chat-1": SimpleNamespace(
                                personas={"other": object(), "acp": StubPersona()}
                            )
                        }
                    }
                }
            )
        )
        found = asyncio.run(handler._find_client_for_session("sess-1"))
        assert isinstance(found, StubClient)
        assert asyncio.run(handler._find_client_for_session("missing")) is None
    finally:
        for name in list(sys.modules):
            if name == "fake_acp_pkg" or name.startswith("fake_acp_pkg."):
                sys.modules.pop(name, None)


def test_patch_refuses_anchor_drift_without_partial_changes(tmp_path):
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)
    client_path = tmp_path / "default_acp_client.py"
    client_path.write_text("upstream changed\n", encoding="utf-8")

    with pytest.raises(ValueError, match="agent message chunk anchor"):
        patcher.patch_package(tmp_path)

    assert client_path.read_text(encoding="utf-8") == "upstream changed\n"
    assert (
        tmp_path / "tool_call_manager.py"
    ).read_text(encoding="utf-8") == MANAGER_SOURCE
    assert (tmp_path / "routes.py").read_text(encoding="utf-8") == ROUTES_SOURCE


def test_patch_refuses_partial_prior_application(tmp_path):
    patcher = load_patcher_module()
    write_upstream_fixture(tmp_path)
    manager_path = tmp_path / "tool_call_manager.py"
    manager_path.write_text(
        f"# {patcher.MARKER}\n" + MANAGER_SOURCE, encoding="utf-8"
    )

    with pytest.raises(ValueError, match="partial per-event log-level workaround"):
        patcher.patch_package(tmp_path)


def test_dockerfile_applies_workaround_after_pinned_package_install():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")

    package_pin = dockerfile.index("jupyter-ai-acp-client==0.3.4")
    patch_install = dockerfile.index(
        "/opt/neurodesktop/patch_jupyter_ai_acp_client.py"
    )
    patch_run = dockerfile.index(
        "/opt/conda/bin/python /opt/neurodesktop/patch_jupyter_ai_acp_client.py"
    )
    assert package_pin < patch_install < patch_run
