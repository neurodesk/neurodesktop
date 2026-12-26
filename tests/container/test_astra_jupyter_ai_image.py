"""Runtime contracts for Jupyter AI and its ACP personas.

The `astra` CLI and the ASTRA agent skill are covered by
``test_astra_agent_skills_image.py``.
"""

import asyncio
import importlib.metadata
import logging
import os
import subprocess
from pathlib import Path

from testlib import load_source_module, run_cmd


def test_jupyter_ai_acp_stack_registers_neurodesktop_agent_personas():
    assert importlib.metadata.version("jupyter_ai") == "3.2.0"
    assert importlib.metadata.version("jupyter-ai-acp-client") == "0.3.4"

    from jupyter_ai_acp_client.acp_personas.claude import ClaudeAcpPersona
    from jupyter_ai_acp_client.acp_personas.codex import CodexAcpPersona
    from jupyter_ai_acp_client.acp_personas.opencode import OpenCodeAcpPersona

    assert ClaudeAcpPersona.__name__ == "ClaudeAcpPersona"
    assert CodexAcpPersona.__name__ == "CodexAcpPersona"
    assert OpenCodeAcpPersona.__name__ == "OpenCodeAcpPersona"
    persona_names = {
        entry.name
        for entry in importlib.metadata.entry_points(group="jupyter_ai.personas")
    }
    assert {"claude-acp", "codex-acp", "opencode-acp"} <= persona_names

    for command in ("claude-agent-acp", "codex-acp"):
        code, output = run_cmd(f"command -v {command}")
        assert code == 0, output


def test_opencode_acp_exports_real_lmod_to_child_bash_shells(tmp_path):
    """The image's Lmod init reaches tool shells without protocol output."""
    wrapper = Path("/usr/local/sbin/opencode")
    # A missing-module lookup across the live CVMFS catalogue is network- and
    # cache-sensitive. Isolate the negative assertion after BASH_ENV has loaded
    # the real Lmod function so this remains a fast, deterministic smoke test.
    isolated_modulepath = tmp_path / "modules"
    isolated_modulepath.mkdir()
    fake_opencode = tmp_path / "fake-opencode"
    fake_opencode.write_text(
        "#!/bin/bash\n"
        "output_file=\"${TMPDIR:-/tmp}/funny-name-tool.out\"\n"
        "/bin/bash -c '\n"
        "type module >/dev/null || exit 1\n"
        "export MODULEPATH=\"$1\"\n"
        "if module load funny-name-tool >\"$2\" 2>/dev/null; then exit 1; fi\n"
        "test ! -s \"$2\"\n"
        "printf MODULE_OK\n"
        "' _ \"$2\" \"$output_file\"\n",
        encoding="utf-8",
    )
    fake_opencode.chmod(0o755)

    test_wrapper = tmp_path / "opencode-wrapper-test"
    test_wrapper.write_text(
        wrapper.read_text(encoding="utf-8").replace(
            "/usr/bin/opencode", str(fake_opencode)
        ),
        encoding="utf-8",
    )
    test_wrapper.chmod(0o755)

    result = subprocess.run(
        [str(test_wrapper), "acp", str(isolated_modulepath)],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "MODULE_OK"
    assert result.stderr == ""


def test_new_jupyter_ai_chat_seeds_editable_agents_file(tmp_path):
    from jupyter_server.services.contents.filemanager import FileContentsManager

    workspace_module = load_source_module(
        "jupyter_ai_workspace_image",
        "/opt/neurodesktop/jupyter_ai_workspace.py",
        "config/jupyter/jupyter_ai_workspace.py",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = FileContentsManager(root_dir=str(workspace))
    manager.register_post_save_hook(workspace_module.seed_agents_on_chat_save)

    first_chat = manager.new_untitled(path="", type="file", ext=".chat")
    assert first_chat["path"].endswith(".chat")

    agents_file = workspace / "AGENTS.md"
    assert agents_file.read_bytes() == Path("/opt/AGENTS.md").read_bytes()

    agents_file.write_text("Project-specific guidance\n", encoding="utf-8")
    second_chat = manager.new_untitled(path="", type="file", ext=".chat")
    assert second_chat["path"].endswith(".chat")
    assert agents_file.read_text(encoding="utf-8") == "Project-specific guidance\n"


def test_jupyter_server_documents_stale_message_does_not_kill_room_queue():
    from jupyter_server_documents.rooms.yroom import YRoom
    from jupyter_server_documents.websockets.clients import YjsClientGroup

    group = YjsClientGroup(room_id="test-room", log=logging.getLogger("test"))
    try:
        group.get("removed-client")
    except Exception as exc:
        assert not isinstance(exc, UnboundLocalError)
    else:
        raise AssertionError("a removed client lookup must fail")

    class QueueHarness:
        file_api = None
        room_id = "test-room"
        log = logging.getLogger("test")

        def __init__(self):
            self._message_queue = asyncio.Queue()
            self.handled = []

        async def handle_message(self, client_id, message):
            self.handled.append((client_id, message))
            if client_id == "removed-client":
                raise Exception("stale queued frame")

    async def exercise_queue():
        room = QueueHarness()
        room._message_queue.put_nowait(("removed-client", b"stale"))
        room._message_queue.put_nowait(("live-client", b"valid"))
        room._message_queue.put_nowait(None)
        await YRoom._process_message_queue(room)
        assert room.handled == [
            ("removed-client", b"stale"),
            ("live-client", b"valid"),
        ]
        assert room._message_queue._unfinished_tasks == 1  # stop sentinel only

    asyncio.run(exercise_queue())


def test_jupyter_ai_acp_client_per_event_logging_is_demoted_to_debug():
    """The anchored build-time patch keeps chunk and tool-call tick logging
    out of the server log's INFO level; see patch_jupyter_ai_acp_client.py."""
    import jupyter_ai_acp_client

    package_dir = Path(jupyter_ai_acp_client.__file__).parent
    client = (package_dir / "default_acp_client.py").read_text(encoding="utf-8")
    manager = (package_dir / "tool_call_manager.py").read_text(encoding="utf-8")

    for text in (client, manager):
        assert "neurodesktop-acp-per-event-debug-log" in text
    assert 'persona.log.debug(f"agent_message_chunk' in client
    assert 'persona.log.debug(f"session_update' in client
    assert 'log.info(f"agent_message_chunk' not in client
    assert 'log.info(f"session_update' not in client
    assert 'log.info(\n            f"tool_call_start' not in manager
    assert 'log.info(\n            f"tool_call_progress' not in manager


def test_jupyter_server_mcp_banner_respects_fastmcp_setting():
    """The anchored build-time patch gates jupyter_server_mcp's unconditional
    FastMCP banner on FASTMCP_SHOW_SERVER_BANNER (0) and defers MCPServer
    import/startup off Jupyter's pre-HTTP critical path; see
    patch_jupyter_server_mcp.py."""
    import jupyter_server_mcp

    assert os.environ.get("FASTMCP_SHOW_SERVER_BANNER") == "0"

    package_dir = Path(jupyter_server_mcp.__file__).parent
    server_text = (package_dir / "mcp_server.py").read_text(encoding="utf-8")
    assert "neurodesktop-mcp-honor-banner-setting" in server_text
    assert "if fastmcp_settings.show_server_banner:" in server_text
    assert "\n        log_server_banner(server=self.mcp)\n" not in server_text

    ext_text = (package_dir / "extension.py").read_text(encoding="utf-8")
    assert "neurodesktop-mcp-lazy-start" in ext_text
    assert "\nfrom .mcp_server import MCPServer\n" not in ext_text

    # Fresh interpreter probe: importing the extension must not import fastmcp,
    # importing jupyter_ai_acp_client must not import acp.schema, rfc3987_syntax
    # validates lazily while preserving make_syntax_validator error semantics,
    # and CondaKernelSpecManager warms conda info in a background daemon thread.
    probe = "\n".join(
        [
            "import importlib, sys",
            "from lark.exceptions import GrammarError",
            "importlib.import_module('jupyter_server_mcp.extension')",
            "assert 'fastmcp' not in sys.modules",
            "importlib.import_module('jupyter_ai_acp_client')",
            "assert 'acp.schema' not in sys.modules",
            "import rfc3987_syntax, rfc3987_syntax.syntax_helpers as sh",
            "assert sh.is_valid_syntax_iri('https://example.org/foo') is True",
            "assert sh.is_valid_syntax_iri('not an iri') is False",
            "assert rfc3987_syntax.parse('iri', 'https://example.org/foo') is not None",
            "try:",
            "    sh.make_syntax_validator('missing_rule')",
            "    raise AssertionError('expected GrammarError')",
            "except GrammarError:",
            "    pass",
            "from nb_conda_kernels import CondaKernelSpecManager",
            "import inspect, jupyter_server.services.kernelspecs.handlers as ksh, jupyter_server.kernelspecs.handlers as krh",
            "assert 'neurodesktop-nb-conda-kernels-lazy-init' in inspect.getsource(ksh)",
            "assert 'neurodesktop-nb-conda-kernels-lazy-init' in inspect.getsource(krh)",
            "mgr = CondaKernelSpecManager()",
            "assert mgr._conda_info_cache_expiry is None",
            "assert mgr._conda_info_cache_thread is not None and mgr._conda_info_cache_thread.daemon",
            "specs = mgr.find_kernel_specs()",
            "assert specs",
            "print('ok')",
        ]
    )
    result = subprocess.run(
        ["/opt/conda/bin/python", "-c", probe],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "ok"


def test_jupyter_ai_server_and_frontend_extensions_are_compatible():
    from packaging.version import Version

    assert Version(importlib.metadata.version("mcp")) < Version("2")
    assert importlib.metadata.version("notebook-intelligence") == "6.3.0"
    from mcp.server.fastmcp import FastMCP

    import notebook_intelligence

    assert FastMCP is not None
    assert notebook_intelligence is not None

    code, server_output = run_cmd("jupyter server extension list", timeout=60)
    assert code == 0, server_output
    for extension in (
        "notebook_intelligence",
        "jupyter_ai_acp_client",
        "jupyter_ai_persona_manager",
        "jupyter_ai_router",
        "jupyter_server_documents",
        "jupyter_server_mcp",
        "jupyterlab_chat",
    ):
        assert extension in server_output
    assert "No module named 'mcp.server.fastmcp'" not in server_output

    code, lab_output = run_cmd("jupyter labextension list --verbose", timeout=60)
    assert code == 0, lab_output
    assert "@jupyter/collaboration-extension v4.4.2" in lab_output
    assert "@jupyter/docprovider-extension v4.4.2" in lab_output
    assert "not compatible with the current JupyterLab" not in lab_output


def test_acp_adapters_use_home_first_selectors_not_vendored_copies():
    """npm ignores --omit=optional for global installs, so the Dockerfile
    deletes the adapters' vendored ~250 MB agent binaries explicitly;
    environment_variables.sh points them at selectors with image fallbacks."""
    code, npm_root = run_cmd("npm root -g")
    assert code == 0, npm_root
    scope = Path(npm_root.strip()) / "@agentclientprotocol"
    assert scope.is_dir(), f"ACP adapter scope missing: {scope}"
    vendored = [
        path
        for pattern in ("**/@openai/codex-*", "**/@anthropic-ai/claude-agent-sdk-*-*")
        for path in scope.glob(pattern)
    ]
    assert not vendored, vendored

    code, output = run_cmd(
        "bash -c 'source /opt/neurodesktop/environment_variables.sh"
        " && test \"${CODEX_PATH}\" = /opt/neurodesktop/codex-exec"
        " && test \"${CLAUDE_CODE_EXECUTABLE}\" = /opt/neurodesktop/claude-exec"
        " && test -x \"${CODEX_PATH}\" && test -x \"${CLAUDE_CODE_EXECUTABLE}\"'"
    )
    assert code == 0, output


def test_nbi_refresh_open_files_policy_defaults_to_force_off():
    """Jupyter Collaboration performs server-side saves that advance disk mtime
    without updating each tab's contentsModel.last_modified; NBI's polling
    watcher must default to force-off in the image environment."""
    from notebook_intelligence.extension import _resolve_policy_with_env
    from notebook_intelligence.feature_flags import (
        POLICY_FORCE_OFF,
        POLICY_USER_CHOICE,
        resolve_feature_flag,
    )

    assert os.environ.get("NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY") == POLICY_FORCE_OFF
    resolved = _resolve_policy_with_env(
        "NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY", POLICY_USER_CHOICE
    )
    assert resolved == POLICY_FORCE_OFF
    assert resolve_feature_flag(resolved, True) == (False, True)

    code, output = run_cmd(
        "bash -c 'unset NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY"
        " && source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1"
        " && test \"${NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY}\" = force-off"
        " && NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY=user-choice"
        " && source /opt/neurodesktop/environment_variables.sh >/dev/null 2>&1"
        " && test \"${NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY}\" = user-choice'"
    )
    assert code == 0, output
