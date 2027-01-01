"""Tests for patch_nbi.py.

Settings panel: the Notebook Intelligence settings panel auto-saves its
client-side cache on open, which reverts the OpenCode -> NBI model sync (see
nbi_setup.sh). The patcher rewrites the "open settings" command in the bundled
labextension so the panel is rebuilt from freshly fetched capabilities
instead.

Ollama provider: `ollama list` reports an empty details.family for
safetensors/mlx imports, so upstream's f"{family}.context_length" lookup
raises and the model is dropped from the chat model list. The patcher adds a
fallback to the modelinfo's *.context_length key.
"""

import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from testlib import load_source_module, repo_path


def load_patcher_module():
    return load_source_module(
        "nbi_patch",
        "/opt/neurodesktop/patch_nbi.py",
        "config/agents/patch_nbi.py",
    )


# Verbatim excerpts matching the notebook_intelligence 6.3.0 published
# labextension bundle:
# the NBI API class holding fetchCapabilities, and the settings command whose
# execute callback shows a panel built from the stale client-side cache.
BUNDLE_FIXTURE = (
    'class T{static async initialize(){await this.fetchCapabilities(),'
    "this.updateGitHubLoginStatus()}}"
    "const O=()=>{const t=new Qo({onSave:()=>{T.fetchCapabilities()}}),"
    'n=new a.MainAreaWidget({content:t});return n.id="nbi-settings",n};'
    "let U=O();"
    "e.commands.addCommand(pe.openConfigurationDialog,"
    '{label:x.__("Notebook Intelligence Settings"),'
    'execute:t=>{const n="string"==typeof(null==t?void 0:t.tab)?t.tab:void 0;'
    "U.isDisposed&&(U=O()),n&&U.content.selectTab(n),"
    'U.isAttached||e.shell.add(U,"main"),'
    "e.shell.activateById(U.id)}})"
)

OLLAMA_FIXTURE = (
    "class OllamaLLMProvider:\n"
    "    def update_chat_model_list(self):\n"
    "        try:\n"
    "            import ollama\n"
    "            with ollama.Client() as client:\n"
    "                response = client.list()\n"
    "                self._chat_models = []\n"
    "                for model in response.models:\n"
    "                    try:\n"
    "                        model_family = model.details.family\n"
    "                        if model_family in OLLAMA_EMBEDDING_FAMILIES:\n"
    "                            continue\n"
    "                        model_show = client.show(model.model)\n"
    "                        model_info = model_show.modelinfo\n"
    '                        context_window = model_info[f"{model_family}.context_length"]\n'
    "                        self._chat_models.append(\n"
    "                            OllamaChatModel(self, model.model, model.model, context_window)\n"
    "                        )\n"
    "                    except Exception as e:\n"
    '                        log.error(f"Error getting Ollama model info {model}: {e}")\n'
    "        except Exception as e:\n"
    '            log.warning(f"Failed to update supported Ollama models: {e}")\n'
)

CLAUDE_FIXTURE = (
    "class ClaudeCodeClient:\n"
    "    def __init__(self, host, client_options):\n"
    "        self._host = host\n"
    "        self._client_options = client_options\n"
    "        self._resume_session_id = None\n"
    "        # Connect on a background thread so JupyterLab's startup path isn't\n"
    "        # blocked by the synchronous SDK handshake (#163). Callers that need\n"
    "        # to wait for readiness (e.g. _ensure_connected from a chat request)\n"
    "        # still call connect() directly and get the blocking behavior.\n"
    "        self.connect_in_background()\n"
    "\n"
    "    def connect_in_background(self):\n"
    "        self.connected_count = getattr(self, 'connected_count', 0) + 1\n"
)


def _patch_file(tmp_path, target, name, source):
    """Exercise each explicit CLI selector and return the shipped transformation."""
    path = tmp_path / name
    path.write_text(source)
    subprocess.run(
        [sys.executable, repo_path("config/agents/patch_nbi.py"), target, path],
        check=True, capture_output=True, text=True, timeout=15,
    )
    return path.read_text()


@pytest.mark.parametrize("arguments,selected_tab", [({}, None), ({"tab": "mcp"}, "mcp")])
def test_settings_open_uses_fresh_capabilities_and_preserves_requested_tab(
    tmp_path, arguments, selected_tab,
):
    patched = _patch_file(tmp_path, "--bundles", "chunk.js", BUNDLE_FIXTURE)
    command = patched[patched.index("e.commands.addCommand("):]
    program = r'''
let execute, label, capabilities = "old", disposed = false, shown;
const T = {async fetchCapabilities() {
    await Promise.resolve();
    capabilities = "fresh";
}};
const O = () => ({
    content: {model: capabilities, selectTab(tab) {this.tab = tab;}},
    id: "nbi-settings"
});
let U = {isDisposed: false, dispose() {disposed = true;}};
const pe = {openConfigurationDialog: "settings"};
const x = {__: (text) => "localized " + text};
const e = {
    commands: {addCommand(id, options) {({execute, label} = options);}},
    shell: {add(panel) {shown = panel;}, activateById() {}}
};
'''
    program += command + ";\n"
    program += "execute(" + json.dumps(arguments) + ").then(() => console.log(JSON.stringify({"
    program += "label, disposed, model: shown.content.model, tab: shown.content.tab ?? null})));"
    result = subprocess.run(["node", "-e", program], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {
        "label": "localized Notebook Intelligence Settings",
        "disposed": True, "model": "fresh", "tab": selected_tab,
    }


def test_settings_patch_refuses_partial_match():
    """A settings command without a locatable API class must not be patched."""
    patcher = load_patcher_module()

    command_only = BUNDLE_FIXTURE.replace(
        "class T{static async initialize(){await this.fetchCapabilities(),"
        "this.updateGitHubLoginStatus()}}",
        "",
    )
    with pytest.raises(ValueError):
        patcher.patch_settings_bundle_text(command_only)


@pytest.mark.parametrize("replacement", ["", "    "])
def test_ollama_patch_rejects_changed_nesting(replacement):
    patcher = load_patcher_module()
    changed = OLLAMA_FIXTURE.replace(
        '\n                        context_window =',
        '\n' + replacement + '                    context_window =',
    )
    if replacement:
        changed += patcher.OLLAMA_ANCHOR
    with pytest.raises(ValueError, match="anchor no longer matches"):
        patcher.patch_ollama_provider_text(changed)


def test_patched_ollama_provider_lists_supported_models_after_a_bad_entry(tmp_path, monkeypatch):
    """Run the patched provider's loop with an offline Ollama client."""
    client = MagicMock()
    client.list.return_value.models = [
        SimpleNamespace(model=name, details=SimpleNamespace(family=family))
        for name, family in [("incomplete", ""), ("imported", ""), ("native", "llama")]
    ]
    metadata = {
        "incomplete": {"general.architecture": "mystery"},
        "imported": {"general.architecture": "gemma4", "gemma4.context_length": 262144},
        # Put the unrelated key first so taking the first match is wrong.
        "native": {"other.context_length": 1, "llama.context_length": 4096},
    }
    client.show.side_effect = lambda name: SimpleNamespace(modelinfo=metadata[name])
    ollama = MagicMock()
    ollama.Client.return_value.__enter__.return_value = client
    monkeypatch.setitem(sys.modules, "ollama", ollama)
    namespace = {
        "OLLAMA_EMBEDDING_FAMILIES": set(),
        "OllamaChatModel": lambda provider, name, label, context: (name, context),
        "log": MagicMock(),
    }
    patched = _patch_file(tmp_path, "--ollama", "ollama.py", OLLAMA_FIXTURE)
    exec(patched, namespace)
    provider = namespace["OllamaLLMProvider"]()
    provider.update_chat_model_list()
    assert provider._chat_models == [("imported", 262144), ("native", 4096)]
    assert "incomplete" in str(namespace["log"].error.call_args)


@pytest.mark.parametrize("target,source", [
    ("--bundles", "var unrelated=1;"),
    ("--ollama", "def update_chat_model_list(): pass"),
    ("--claude", "class ClaudeCodeClient:\n    pass\n"),
    ("--ollama", None),
    ("--claude", None),
])
def test_cli_rejects_incompatible_or_missing_targets_without_writing(tmp_path, target, source):
    path = tmp_path / ("chunk.js" if target == "--bundles" else "provider.py")
    if source is not None:
        path.write_text(source)
    result = subprocess.run(
        [sys.executable, repo_path("config/agents/patch_nbi.py"), target, path],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 1
    assert "ERROR:" in result.stderr
    if source is None:
        assert not path.exists()
    else:
        assert path.read_text() == source


@pytest.mark.parametrize("claude_settings,expected_connects", [
    ({}, 0),
    ({"enabled": False}, 0),
    ({"enabled": True}, 1),
])
def test_claude_patch_skips_startup_connect_when_disabled(tmp_path, claude_settings, expected_connects):
    patched = _patch_file(tmp_path, "--claude", "claude.py", CLAUDE_FIXTURE)
    namespace = {}
    exec(patched, namespace)
    host = SimpleNamespace(nbi_config=SimpleNamespace(claude_settings=claude_settings))
    client = namespace["ClaudeCodeClient"](host, None)
    assert getattr(client, "connected_count", 0) == expected_connects


def test_main_without_args_patches_all_targets(tmp_path, monkeypatch):
    """The Dockerfile invokes patch_nbi.py with no arguments; that run must
    cover the labextension bundle, the Ollama provider, and the Claude client."""
    patcher = load_patcher_module()

    bundle = tmp_path / "chunk.js"
    bundle.write_text(BUNDLE_FIXTURE, encoding="utf-8")
    provider = tmp_path / "ollama_llm_provider.py"
    provider.write_text(OLLAMA_FIXTURE, encoding="utf-8")
    claude_mod = tmp_path / "claude.py"
    claude_mod.write_text(CLAUDE_FIXTURE, encoding="utf-8")
    monkeypatch.setattr(patcher, "DEFAULT_BUNDLE_GLOB", str(tmp_path / "*.js"))
    monkeypatch.setattr(patcher, "DEFAULT_OLLAMA_PROVIDER_GLOB", str(provider))
    monkeypatch.setattr(patcher, "DEFAULT_CLAUDE_MODULE_GLOB", str(claude_mod))

    unrelated = tmp_path / "unrelated.js"
    unrelated.write_text("console.log('other extension')\n")
    targets = [bundle, provider, claude_mod]
    originals = [path.read_bytes() for path in targets]
    assert patcher.main([]) == 0
    patched = [path.read_bytes() for path in targets]
    for path, before, after in zip(targets, originals, patched, strict=True):
        assert before != after, path
    assert patcher.main([]) == 0
    assert [path.read_bytes() for path in targets] == patched
    assert unrelated.read_text() == "console.log('other extension')\n"


def test_dockerfile_patches_the_compatible_published_nbi_frontend():
    dockerfile = repo_path("Dockerfile").read_text(encoding="utf-8")

    assert "notebook_intelligence==6.3.0" in dockerfile
    assert '"mcp>=1.30.0,<2"' in dockerfile
    assert 'ARG NBI_JUPYTERLAB_BUILDER_VERSION="4.5.11"' in dockerfile
    assert "/tmp/nbi-yarn.lock" not in dockerfile
    assert 'ln -s "${NBI_LABEXT_DIR}" "${APP_NBI_DIR}"' in dockerfile
    assert dockerfile.index("NBI_PACKAGE_DIR=") < dockerfile.index(
        "/opt/conda/bin/python3 /tmp/patch_nbi.py"
    )
