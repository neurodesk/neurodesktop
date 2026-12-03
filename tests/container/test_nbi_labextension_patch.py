"""The shipped Notebook Intelligence must carry the build-time patches.

The patcher's own logic is unit-tested in
``tests/unit/test_nbi_settings_patch.py``; this asserts the build actually
applied it to the labextension bundle and the Ollama provider module that
ended up in the image.
"""

import glob
from pathlib import Path

from testlib import load_source_module


def load_patcher():
    return load_source_module(
        "nbi_patch",
        "/opt/neurodesktop/patch_nbi.py",
        "config/agents/patch_nbi.py",
    )


def test_installed_labextension_is_patched():
    patcher = load_patcher()

    bundles = glob.glob(patcher.DEFAULT_BUNDLE_GLOB)
    assert bundles, (
        f"no notebook_intelligence labextension bundle at {patcher.DEFAULT_BUNDLE_GLOB}"
    )

    assert any(
        patcher.SETTINGS_MARKER in Path(bundle).read_text(encoding="utf-8")
        for bundle in bundles
    ), "labextension bundle is missing the settings-refresh patch"


def test_installed_ollama_provider_is_patched():
    patcher = load_patcher()

    providers = glob.glob(patcher.DEFAULT_OLLAMA_PROVIDER_GLOB)
    assert providers, (
        f"no Ollama provider module at {patcher.DEFAULT_OLLAMA_PROVIDER_GLOB}"
    )

    for provider in providers:
        text = Path(provider).read_text(encoding="utf-8")
        assert patcher.OLLAMA_MARKER in text, (
            f"{provider} is missing the Ollama context-length fallback patch"
        )
        assert patcher.OLLAMA_ANCHOR not in text


def test_installed_claude_client_is_patched(monkeypatch):
    from types import SimpleNamespace
    from notebook_intelligence.claude import ClaudeCodeClient

    patcher = load_patcher()

    claude_modules = glob.glob(patcher.DEFAULT_CLAUDE_MODULE_GLOB)
    assert claude_modules, (
        f"no Claude client module at {patcher.DEFAULT_CLAUDE_MODULE_GLOB}"
    )

    for claude_module in claude_modules:
        text = Path(claude_module).read_text(encoding="utf-8")
        assert patcher.CLAUDE_MARKER in text, (
            f"{claude_module} is missing the Claude lazy-connect patch"
        )
        assert patcher.CLAUDE_ANCHOR not in text

    calls = []
    monkeypatch.setattr(ClaudeCodeClient, "connect_in_background", lambda self: calls.append(1))

    disabled_host = SimpleNamespace(
        websocket_connector=None,
        nbi_config=SimpleNamespace(claude_settings={"enabled": False}),
    )
    ClaudeCodeClient(disabled_host, None)
    assert calls == [], "disabled Claude mode must not spawn background connect"

    enabled_host = SimpleNamespace(
        websocket_connector=None,
        nbi_config=SimpleNamespace(claude_settings={"enabled": True}),
    )
    ClaudeCodeClient(enabled_host, None)
    assert calls == [1], "enabled Claude mode should still schedule background connect"
