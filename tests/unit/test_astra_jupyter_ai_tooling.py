"""Build-order and exclusion contracts for the ASTRA and Jupyter AI layers.

This tier only asserts what a built image cannot answer for itself: layer
ordering, deliberate exclusions, and the absence of a duplicate install. Every
version pin is verified against the *installed* package in
``tests/container/test_astra_agent_skills_image.py`` and
``test_astra_jupyter_ai_image.py``, so it is not re-asserted as a Dockerfile
substring here -- that would only add a second place to edit on every bump.
"""

import json

from testlib import repo_path


DOCKERFILE = repo_path("Dockerfile").read_text(encoding="utf-8")
OPENCODE_HOOKS = repo_path(
    "config/agents/opencode_lightcone_hooks.js"
).read_text(encoding="utf-8")


def test_jq_is_installed_for_the_astra_agent_hooks():
    """Every ASTRA plugin hook parses its payload with jq."""
    assert "\n    jq \\\n" in DOCKERFILE


def test_astra_tools_is_installed_exactly_once():
    """A second isolated copy would shadow the one the viewer imports."""
    assert 'uv tool install "astra-tools' not in DOCKERFILE
    assert 'test "$(command -v astra)" = "/opt/conda/bin/astra"' in DOCKERFILE
    # The conda install plus the deliberate `--with` into the isolated
    # lightcone-cli tool environment; nothing else.
    assert DOCKERFILE.count("astra-tools==${ASTRA_TOOLS_VERSION}") == 2


def test_lightcone_uv_install_cannot_follow_the_default_python_release():
    """uv 0.13 defaults to Python 3.15, but Lightcone belongs to the image env."""
    install = DOCKERFILE.split("uv tool install /tmp/lightcone-cli-src", 1)[1]
    install = install.split("&& test \"$(lc --version)\"", 1)[0]

    assert "--python /opt/conda/bin/python --no-python-downloads" in install


def test_astra_version_arguments_are_declared_once_per_stage():
    """Two defaults for one pin is a second place to forget on a bump."""
    for argument in ("ASTRA_SPEC_VERSION", "ASTRA_TOOLS_VERSION"):
        assert DOCKERFILE.count(f"ARG {argument}=") == 1, argument


def test_the_lightcone_skills_reach_all_three_agents():
    assert "codex plugin add lightcone@lightcone-research" in DOCKERFILE
    assert "claude plugin install lightcone@lightcone-research" in DOCKERFILE
    # The lightcone plugin is self-contained and already bundles ASTRA.
    assert "plugin add astra@lightcone-research" not in DOCKERFILE
    assert "plugin install astra@lightcone-research" not in DOCKERFILE
    for skill in ("astra", "lightcone", "upgrade", "feedback"):
        assert skill in DOCKERFILE


def test_opencode_adapts_the_pinned_lightcone_hooks():
    assert (
        "/opt/jovyan_defaults/.config/opencode/plugins/lightcone-hooks.js"
        in DOCKERFILE
    )
    assert "plugins/lightcone" in OPENCODE_HOOKS


def test_codex_warmup_state_is_scrubbed_from_the_defaults_tree():
    """The plugin warm-up leaves root-only tmp dirs (a startup
    "Permission denied" from restore_home_defaults' find) and a 0600
    config.toml that only restores where the sudo fallback works."""
    assert (
        "rm -rf /opt/jovyan_defaults/.codex/tmp /opt/jovyan_defaults/.codex/.tmp"
    ) in DOCKERFILE
    assert "chmod 0644 /opt/jovyan_defaults/.codex/config.toml" in DOCKERFILE
    # The scrub belongs to the warm-up layer itself, before ownership is
    # normalised at the end of that layer.
    warmup = DOCKERFILE.index("codex plugin add lightcone@lightcone-research")
    scrub = DOCKERFILE.index("rm -rf /opt/jovyan_defaults/.codex/tmp", warmup)
    chown = DOCKERFILE.index(
        "chown -R root:users /opt/neurodesktop/agent-skills", warmup
    )
    assert warmup < scrub < chown


def test_jupyter_ai_optional_extras_stay_excluded():
    """Their LiteLLM/prerelease constraints conflict with the validated stack."""
    assert "jupyter_ai[magics]" not in DOCKERFILE
    assert "jupyter_ai[jupyternaut]" not in DOCKERFILE


def test_acp_adapters_are_installed_after_every_frontend_build():
    """Adapter bumps must not invalidate the expensive labextension rebuilds."""
    collaboration_rebuild = DOCKERFILE.index("jupyter labextension build")
    myst_rebuild = DOCKERFILE.index("MYST_LABEXT_DIR")
    acp_install = DOCKERFILE.index("@agentclientprotocol/codex-acp")

    assert collaboration_rebuild < acp_install
    assert myst_rebuild < acp_install


def test_acp_adapters_exclude_their_vendored_agent_binaries():
    """Each adapter's optionalDependency chain vendors a ~250 MB duplicate of
    an agent binary the image already installs; the adapters are pointed at
    home-first selectors via CODEX_PATH and CLAUDE_CODE_EXECUTABLE instead. npm
    ignores omit-optional for global installs, so the Dockerfile must delete
    the vendored platform packages explicitly and keep the size guard."""
    for removal in (
        "/@agentclientprotocol/*/node_modules/@openai/codex-*",
        "/@agentclientprotocol/*/node_modules/@anthropic-ai/claude-agent-sdk-*-*",
    ):
        assert removal in DOCKERFILE, removal
    assert '-lt 100' in DOCKERFILE

    environment = repo_path("config/jupyter/environment_variables.sh").read_text(
        encoding="utf-8"
    )
    assert (
        'CODEX_PATH="${CODEX_PATH:-/opt/neurodesktop/codex-exec}"' in environment
    )
    assert (
        'CLAUDE_CODE_EXECUTABLE="${CLAUDE_CODE_EXECUTABLE:-/opt/neurodesktop/claude-exec}"'
        in environment
    )
    assert "source=config/agents/codex_exec" in DOCKERFILE
    assert "source=config/agents/claude_exec" in DOCKERFILE
    assert "/opt/neurodesktop/codex-exec" in DOCKERFILE
    assert "/opt/neurodesktop/claude-exec" in DOCKERFILE


def test_codex_acp_persona_defaults_to_full_access_mode():
    """codex-acp hardcodes its sandboxed "Agent" preset as the initial session
    mode and ignores ~/.codex/config.toml, but this image already runs Codex
    without approval prompts inside the container boundary. INITIAL_AGENT_MODE
    aligns the Jupyter AI persona with that default while respecting an
    explicit override from the caller."""
    environment = repo_path("config/jupyter/environment_variables.sh").read_text(
        encoding="utf-8"
    )
    assert (
        'INITIAL_AGENT_MODE="${INITIAL_AGENT_MODE:-agent-full-access}"'
        in environment
    )


def test_codex_defaults_to_high_reasoning_effort():
    """The Codex app-server reports config.toml's model_reasoning_effort as
    the session default, so this one seed sets the CLI and the Jupyter AI
    persona's initial "Reasoning effort" together."""
    config = repo_path("config/agents/codex_config.toml").read_text(
        encoding="utf-8"
    )
    assert 'model_reasoning_effort = "high"' in config


def test_claude_defaults_to_auto_mode_with_high_effort():
    """claude-agent-acp resolves its initial permission mode and effort from
    Claude Code's settings files. Only the user-level ~/.claude/settings.json
    works for the mode: the personas never run the interactive wrapper that
    seeds per-project settings, and the adapter's trust filter drops
    escalating defaultMode values from project-level sources."""
    settings = json.loads(
        repo_path("config/agents/claude_settings.json").read_text(
            encoding="utf-8"
        )
    )
    assert settings["permissions"]["defaultMode"] == "auto"
    assert settings["effortLevel"] == "high"

    assert (
        "install -m 0644 /tmp/agents/claude_settings.json"
        " /opt/jovyan_defaults/.claude/settings.json" in DOCKERFILE
    )


def test_upstream_checkouts_are_pinned_to_an_exact_commit():
    """A moving branch would make the image unreproducible.

    Every checkout is required, not merely checked once its ARG happens to
    exist: a reference that disappears has to fail here rather than reduce
    this to a vacuous pass.
    """
    references = ["AGENT_SKILLS_REF", "JUPYTER_COLLABORATION_REF"]

    for reference in references:
        assert f"ARG {reference}=" in DOCKERFILE, reference
        assert f'rev-parse HEAD)" = "${{{reference}}}"' in DOCKERFILE, reference


def test_lightcone_plugin_patches_offline_anchors_before_registration():
    assert (
        'ARG AGENT_SKILLS_REF="f7fc9fa95d38014435073219d4bbc1bf88887d3e"'
        in DOCKERFILE
    )
    assert "source=config/agents/patch_agent_skills.py" in DOCKERFILE
    patch_call = DOCKERFILE.index("patch_agent_skills.py /opt/neurodesktop/agent-skills")
    codex_add = DOCKERFILE.index("codex plugin add lightcone@lightcone-research")
    claude_add = DOCKERFILE.index("claude plugin install lightcone@lightcone-research")
    assert patch_call < codex_add < claude_add
    assert "git config --system --add safe.directory /opt/neurodesktop/examples/astra-bet" in DOCKERFILE


def test_migrate_lightcone_plugins_migrates_existing_homes_safely(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "migrate_lightcone_plugins",
        repo_path("config/agents/migrate_lightcone_plugins.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    home = tmp_path / "home"
    defaults = tmp_path / "defaults"
    (home / ".claude/plugins/cache/lightcone-research/reproduction").mkdir(parents=True)
    (home / ".codex/plugins/cache/lightcone-research/reproduction").mkdir(parents=True)
    for skill in ("astra", "reproduce", "assess-reproducibility", "figure-comparison", "custom-user-skill"):
        d = home / ".config/opencode/skills" / skill
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"name: {skill}\n")

    (home / ".claude/settings.json").write_text(
        json.dumps(
            {
                "effortLevel": "high",
                "enabledPlugins": {
                    "reproduction@lightcone-research": True,
                    "custom@user": True,
                },
            }
        )
    )
    (home / ".claude/plugins/installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "reproduction@lightcone-research": [{"installPath": "/old"}],
                    "custom@user": [{"installPath": "/custom"}],
                },
            }
        )
    )
    (defaults / ".claude/plugins").mkdir(parents=True)
    (defaults / ".claude/plugins/installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "lightcone@lightcone-research": [{"installPath": "/new"}],
                },
            }
        )
    )
    (home / ".codex/config.toml").write_text(
        '[mcp_servers.demo]\n'
        'command = "demo"\n\n'
        '[plugins."reproduction@lightcone-research"]\n'
        "enabled = true\n\n"
        '[plugins."lightcone@lightcone-research"]\n'
        "enabled = true\n\n"
        "[features]\n"
        "shell_snapshot = true\n"
    )
    (home / ".config/opencode/plugins").mkdir(parents=True)
    (home / ".config/opencode/plugins/lightcone-hooks.js").write_text(
        'const dir = "/opt/neurodesktop/agent-skills/plugins/reproduction/hooks/scripts";\n'
    )
    (defaults / ".config/opencode/plugins").mkdir(parents=True)
    (defaults / ".config/opencode/plugins/lightcone-hooks.js").write_text(
        'const dir = "/opt/neurodesktop/agent-skills/plugins/lightcone/hooks/scripts";\n'
    )

    # First run migrates; second run is idempotent.
    mod.migrate(home, defaults)
    mod.migrate(home, defaults)

    settings = json.loads((home / ".claude/settings.json").read_text())
    assert settings["effortLevel"] == "high"
    assert settings["enabledPlugins"] == {
        "custom@user": True,
        "lightcone@lightcone-research": True,
    }
    installed = json.loads((home / ".claude/plugins/installed_plugins.json").read_text())
    assert "reproduction@lightcone-research" not in installed["plugins"]
    assert installed["plugins"]["lightcone@lightcone-research"] == [{"installPath": "/new"}]
    assert installed["plugins"]["custom@user"] == [{"installPath": "/custom"}]

    codex_cfg = (home / ".codex/config.toml").read_text()
    assert "[mcp_servers.demo]" in codex_cfg
    assert "reproduction@lightcone-research" not in codex_cfg
    assert '[plugins."lightcone@lightcone-research"]' in codex_cfg
    assert "[features]\nshell_snapshot = true" in codex_cfg

    adapter_js = (home / ".config/opencode/plugins/lightcone-hooks.js").read_text()
    assert "plugins/lightcone" in adapter_js
    assert "plugins/reproduction" not in adapter_js

    assert not (home / ".claude/plugins/cache/lightcone-research/reproduction").exists()
    assert not (home / ".codex/plugins/cache/lightcone-research/reproduction").exists()
    for retired in ("reproduce", "assess-reproducibility", "figure-comparison"):
        assert not (home / ".config/opencode/skills" / retired).exists()
    assert (home / ".config/opencode/skills/astra/SKILL.md").is_file()
    assert (home / ".config/opencode/skills/custom-user-skill/SKILL.md").is_file()

    # Disabled choice is preserved AND a symlinked HOME itself still migrates.
    real_home2 = tmp_path / "real-home2"
    (real_home2 / ".claude").mkdir(parents=True)
    (real_home2 / ".codex").mkdir(parents=True)
    (real_home2 / ".claude/settings.json").write_text(
        json.dumps({"enabledPlugins": {"reproduction@lightcone-research": False}})
    )
    (real_home2 / ".codex/config.toml").write_text(
        '[plugins."reproduction@lightcone-research"]\nenabled = false\n'
    )
    linked_home2 = tmp_path / "home2-link"
    linked_home2.symlink_to(real_home2)
    mod.migrate(linked_home2, defaults)
    assert json.loads((linked_home2 / ".claude/settings.json").read_text()) == {
        "enabledPlugins": {"lightcone@lightcone-research": False}
    }
    assert (linked_home2 / ".codex/config.toml").read_text() == (
        '[plugins."lightcone@lightcone-research"]\nenabled = false\n'
    )


def test_patch_agent_skills_rewrites_anchors_and_fails_on_drift(tmp_path):
    """patch_agent_skills adapts upstream anchors offline and fails on anchor drift."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "patch_agent_skills",
        repo_path("config/agents/patch_agent_skills.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def make_tree(root):
        plugin = root / "plugins/lightcone"
        scripts = plugin / "hooks/scripts"
        scripts.mkdir(parents=True)
        (scripts / "astra-session-start.sh").write_text(
            "#!/bin/bash\n"
            "if ! command -v uvx &>/dev/null; then\n"
            '  echo "`uv` is not installed, so the astra CLI is unavailable. Ask the user if they would like to install it (https://docs.astral.sh/uv/getting-started/installation/)."\n'
            "fi\n"
            "summary=$(NO_COLOR=1 TERM=dumb uvx astra-tools@0.3.0 info 2>/dev/null)\n"
        )
        (scripts / "validate-on-save.sh").write_text(
            "#!/bin/bash\n"
            "if ! command -v uvx &>/dev/null; then\n"
            '  echo "ASTRA file saved but not validated: `uv` is not installed. Ask the user if they would like to install it (https://docs.astral.sh/uv/getting-started/installation/) to enable validation."\n'
            "fi\n"
            "report=$(NO_COLOR=1 TERM=dumb uvx astra-tools@0.3.0 validate 2>/dev/null)\n"
        )
        (scripts / "lightcone-session-start.sh").write_text(
            '#!/bin/bash\nrequired_spec="lightcone-cli==0.6.0"\n'
            "echo uv run --script $upgrade_script\n"
            "echo uv run --script $upgrade_script\n"
            "echo uv run --script $upgrade_script\n"
            'if [ "$autonomous" -eq 1 ]; then\n'
            '    install_remedy="No one can be asked in this session, so do it: run \\`uv tool install $required_spec\\`, then say in your final message that you installed it."\n'
            '    upgrade_remedy="No one can be asked in this session, so do it: run \\`uv tool install $required_spec\\` (which replaces the older install), then say in your final message that you upgraded it."\n'
            '    repair_remedy="No one can be asked in this session, so do it: run \\`uv tool install --force $required_spec\\`, then say in your final message that you repaired the install."\n'
            "else\n"
            '    install_remedy="Ask the user whether to install it with \\`uv tool install $required_spec\\`, and wait for an answer. Never install it unasked."\n'
            '    upgrade_remedy="Ask the user whether to run \\`uv tool install $required_spec\\`, which replaces the older install, and wait for an answer. Never upgrade it unasked."\n'
            '    repair_remedy="Ask the user whether to repair it with \\`uv tool install --force $required_spec\\`, and wait for an answer."\n'
            "fi\n"
        )
        (plugin / "skills/astra").mkdir(parents=True)
        (plugin / "skills/astra/SKILL.md").write_text(
            "Always invoke the `astra` CLI through uv's pinned runner, exactly as written\n"
            "everywhere in this document:\n\n"
            "```bash\n"
            "uvx astra-tools@0.3.0 <command>\n"
            "```\n\n"
            "Never run a bare `astra` found on PATH — its version is unknown and may not\n"
            "match what this skill assumes. (`uvx` caches the environment, so repeated\n"
            "calls are fast. If `uvx` is missing, ask the user to install uv:\n"
            "https://docs.astral.sh/uv/getting-started/installation/ — never install it\n"
            "yourself.)\n\n"
            "Run `uvx astra-tools@0.3.0 validate`.\n"
        )
        (plugin / "skills/lightcone").mkdir(parents=True)
        (plugin / "skills/lightcone/SKILL.md").write_text(
            "Install with `uv tool install lightcone-cli==0.6.0`.\n"
        )
        (plugin / "skills/upgrade/scripts").mkdir(parents=True)
        (plugin / "skills/upgrade/SKILL.md").write_text(
            "Run `uv run --script upgrade.py begin`.\n"
        )
        (plugin / "skills/upgrade/scripts/upgrade.py").write_text(
            "#!/usr/bin/env -S uv run --script\n"
            '"""\n'
            "Run it with uv, from the project's root:\n\n"
            "    uv run --script <this file> begin      [--json]\n"
            "    uv run --script <this file> finalize   [--rebuild RESULT]... [--rebuild-unadopted] [--json]\n"
            "    uv run --script <this file> abort\n\n"
            "Then run `uvx astra-tools validate --verify-evidence`.\n"
            '"""\n'
        )
        return plugin

    good = tmp_path / "good"
    plugin = make_tree(good)
    mod.patch(good, astra_tools_version="0.3.0", lightcone_version="0.6.0")

    for path in plugin.rglob("*"):
        if path.is_file():
            body = path.read_text()
            assert "uvx astra-tools" not in body, path
            assert "uv run --script" not in body, path
            assert "uv tool install lightcone-cli==0.6.0" not in body, path
            assert "docs.astral.sh/uv" not in body, path
    assert "/opt/conda/bin/astra info" in (plugin / "hooks/scripts/astra-session-start.sh").read_text()
    assert (plugin / "skills/upgrade/scripts/upgrade.py").read_text().startswith("#!/opt/conda/bin/python\n")

    drifted = tmp_path / "drifted"
    make_tree(drifted)
    (drifted / "plugins/lightcone/hooks/scripts/validate-on-save.sh").write_text("#!/bin/bash\n")
    try:
        mod.patch(drifted, astra_tools_version="0.3.0", lightcone_version="0.6.0")
    except ValueError as err:
        assert "anchor mismatch" in str(err)
    else:
        raise AssertionError("expected ValueError on anchor drift")


def test_collaboration_frontends_are_rebuilt_for_jupyterlab_46_ydoc():
    """The 4.x wheels exclude YDoc 4 even though they target JupyterLab 4."""
    assert 'ARG JUPYTER_COLLABORATION_VERSION="4.4.2"' in DOCKERFILE
    assert (
        "jupyter-collaboration==${JUPYTER_COLLABORATION_VERSION}" in DOCKERFILE
    )
    assert (
        'npm pkg set "resolutions.@jupyter/ydoc=${MYST_YDOC_VERSION}"'
        in DOCKERFILE
    )
    assert "packages/collaboration-extension" in DOCKERFILE
    assert "packages/docprovider-extension" in DOCKERFILE
    assert (
        "COLLAB_DEST=/opt/conda/share/jupyter/labextensions/"
        "@jupyter/collaboration-extension" in DOCKERFILE
    )
    assert (
        "DOCPROVIDER_DEST=/opt/conda/share/jupyter/labextensions/"
        "@jupyter/docprovider-extension" in DOCKERFILE
    )
