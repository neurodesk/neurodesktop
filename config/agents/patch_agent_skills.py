"""Adapt the pinned Lightcone agent-skills plugin for offline Neurodesktop use.

Upstream hooks and skills invoke `uvx astra-tools@<version>`, `uv run --script
... upgrade.py`, and `uv tool install lightcone-cli==<version>`. Inside
Neurodesktop:
- `/opt/conda/bin/astra` is already installed at the exact pinned version;
- `/opt/conda/bin/python` already carries `astra-tools` and `PyYAML` for
  offline `upgrade.py` execution; and
- `/usr/local/bin/lc` is the image-owned, module-patched Lightcone CLI, which a
  user-local `uv tool install lightcone-cli` would silently shadow.

Every rewrite asserts its exact upstream anchor so a future plugin bump cannot
silently drift.
"""

from __future__ import annotations

from pathlib import Path
import sys


def _replace_exact(text: str, old: str, new: str, *, expected: int, label: str) -> str:
    count = text.count(old)
    if count != expected:
        raise ValueError(
            f"agent-skills anchor mismatch in {label}: expected {expected}, found {count}"
        )
    return text.replace(old, new)


def patch(checkout: Path, *, astra_tools_version: str, lightcone_version: str) -> None:
    plugin = checkout / "plugins" / "lightcone"
    scripts = plugin / "hooks" / "scripts"
    uvx_astra = f"uvx astra-tools@{astra_tools_version}"

    # 1. astra-session-start.sh: use image-owned /opt/conda/bin/astra offline.
    astra_start = scripts / "astra-session-start.sh"
    text = astra_start.read_text(encoding="utf-8")
    text = _replace_exact(
        text,
        "if ! command -v uvx &>/dev/null; then",
        "if [ ! -x /opt/conda/bin/astra ]; then",
        expected=1,
        label="astra-session-start.sh:uvx-check",
    )
    text = _replace_exact(
        text,
        "`uv` is not installed, so the astra CLI is unavailable. Ask the user if they would like to install it (https://docs.astral.sh/uv/getting-started/installation/).",
        "`/opt/conda/bin/astra` is unavailable in this environment; check the Neurodesktop installation.",
        expected=1,
        label="astra-session-start.sh:uv-message",
    )
    text = _replace_exact(
        text,
        f"summary=$(NO_COLOR=1 TERM=dumb {uvx_astra} info 2>/dev/null)",
        "summary=$(NO_COLOR=1 TERM=dumb /opt/conda/bin/astra info 2>/dev/null)",
        expected=1,
        label="astra-session-start.sh:astra-info",
    )
    astra_start.write_text(text, encoding="utf-8")

    # 2. validate-on-save.sh: use image-owned /opt/conda/bin/astra offline.
    validate_save = scripts / "validate-on-save.sh"
    text = validate_save.read_text(encoding="utf-8")
    text = _replace_exact(
        text,
        "if ! command -v uvx &>/dev/null; then",
        "if [ ! -x /opt/conda/bin/astra ]; then",
        expected=1,
        label="validate-on-save.sh:uvx-check",
    )
    text = _replace_exact(
        text,
        "ASTRA file saved but not validated: `uv` is not installed. Ask the user if they would like to install it (https://docs.astral.sh/uv/getting-started/installation/) to enable validation.",
        "ASTRA file saved but not validated: `/opt/conda/bin/astra` is unavailable in this environment.",
        expected=1,
        label="validate-on-save.sh:uv-message",
    )
    text = _replace_exact(
        text,
        f"report=$(NO_COLOR=1 TERM=dumb {uvx_astra} validate 2>/dev/null)",
        "report=$(NO_COLOR=1 TERM=dumb /opt/conda/bin/astra validate 2>/dev/null)",
        expected=1,
        label="validate-on-save.sh:astra-validate",
    )
    validate_save.write_text(text, encoding="utf-8")

    # 3. lightcone-session-start.sh: verify lc pin, run upgrade.py with conda
    #    python, and never auto-install an unpatched lc into ~/.local/bin.
    lc_start = scripts / "lightcone-session-start.sh"
    text = lc_start.read_text(encoding="utf-8")
    expected_spec = f'required_spec="lightcone-cli=={lightcone_version}"'
    if expected_spec not in text:
        raise ValueError(
            f"lightcone-session-start.sh does not declare {expected_spec}"
        )
    text = _replace_exact(
        text,
        "uv run --script $upgrade_script",
        "/opt/conda/bin/python $upgrade_script",
        expected=3,
        label="lightcone-session-start.sh:upgrade-script",
    )
    remedy_anchor = (
        'if [ "$autonomous" -eq 1 ]; then\n'
        '    install_remedy="No one can be asked in this session, so do it: run \\`uv tool install $required_spec\\`, then say in your final message that you installed it."\n'
        '    upgrade_remedy="No one can be asked in this session, so do it: run \\`uv tool install $required_spec\\` (which replaces the older install), then say in your final message that you upgraded it."\n'
        '    repair_remedy="No one can be asked in this session, so do it: run \\`uv tool install --force $required_spec\\`, then say in your final message that you repaired the install."\n'
        "else\n"
        '    install_remedy="Ask the user whether to install it with \\`uv tool install $required_spec\\`, and wait for an answer. Never install it unasked."\n'
        '    upgrade_remedy="Ask the user whether to run \\`uv tool install $required_spec\\`, which replaces the older install, and wait for an answer. Never upgrade it unasked."\n'
        '    repair_remedy="Ask the user whether to repair it with \\`uv tool install --force $required_spec\\`, and wait for an answer."\n'
        "fi"
    )
    safe_remedy = (
        'install_remedy="Neurodesktop ships the module-patched Lightcone CLI at /usr/local/bin/lc. Do not run \\`uv tool install lightcone-cli\\` into ~/.local/bin; check PATH or update the Neurodesktop image."\n'
        'upgrade_remedy="Neurodesktop ships the module-patched Lightcone CLI at /usr/local/bin/lc. Do not run \\`uv tool install lightcone-cli\\` into ~/.local/bin (it would shadow the image-patched lc); check PATH or update the Neurodesktop image."\n'
        'repair_remedy="Neurodesktop ships the module-patched Lightcone CLI at /usr/local/bin/lc. Check \\`type -a lc\\` and remove any shadowing ~/.local/bin/lc instead of running \\`uv tool install --force lightcone-cli\\`."'
    )
    text = _replace_exact(
        text,
        remedy_anchor,
        safe_remedy,
        expected=1,
        label="lightcone-session-start.sh:remedies",
    )
    lc_start.write_text(text, encoding="utf-8")

    # 4. Skills markdown: rewrite uvx astra-tools@<ver>, uv run --script, and
    #    uv tool install lightcone-cli remedies so agents stay offline and never
    #    shadow /usr/local/bin/lc.
    astra_skill = plugin / "skills" / "astra" / "SKILL.md"
    astra_skill_text = astra_skill.read_text(encoding="utf-8")
    astra_skill_text = _replace_exact(
        astra_skill_text,
        (
            "Always invoke the `astra` CLI through uv's pinned runner, exactly as written\n"
            "everywhere in this document:\n"
            "\n"
            "```bash\n"
            f"{uvx_astra} <command>\n"
            "```\n"
            "\n"
            "Never run a bare `astra` found on PATH — its version is unknown and may not\n"
            "match what this skill assumes. (`uvx` caches the environment, so repeated\n"
            "calls are fast. If `uvx` is missing, ask the user to install uv:\n"
            "https://docs.astral.sh/uv/getting-started/installation/ — never install it\n"
            "yourself.)"
        ),
        (
            "Invoke Neurodesktop's image-owned `astra` CLI at `/opt/conda/bin/astra`\n"
            "(pinned offline to `astra-tools=="
            f"{astra_tools_version}`):\n"
            "\n"
            "```bash\n"
            "/opt/conda/bin/astra <command>\n"
            "```\n"
            "\n"
            "Using the full `/opt/conda/bin/astra` path avoids picking up an incompatible\n"
            "`astra` from a project virtual environment and works completely offline."
        ),
        expected=1,
        label="skills/astra/SKILL.md:running-astra",
    )
    astra_skill.write_text(astra_skill_text, encoding="utf-8")

    uvx_rewrites = 0
    upgrade_rewrites = 0
    for md in sorted((plugin / "skills").rglob("*.md")):
        content = md.read_text(encoding="utf-8")
        new_content = content
        if uvx_astra in new_content:
            uvx_rewrites += new_content.count(uvx_astra)
            new_content = new_content.replace(uvx_astra, "/opt/conda/bin/astra")
        if "uv run --script " in new_content:
            upgrade_rewrites += new_content.count("uv run --script ")
            new_content = new_content.replace(
                "uv run --script ", "/opt/conda/bin/python "
            )
        for cmd in (
            f"uv tool install --force lightcone-cli=={lightcone_version}",
            f"uv tool install lightcone-cli=={lightcone_version}",
        ):
            if cmd in new_content:
                new_content = new_content.replace(
                    cmd,
                    "# Neurodesktop ships /usr/local/bin/lc; do not install a shadowing copy in ~/.local/bin",
                )
        if new_content != content:
            md.write_text(new_content, encoding="utf-8")
    if uvx_rewrites == 0:
        raise ValueError(
            f"expected at least one `{uvx_astra}` reference under {plugin / 'skills'}"
        )
    if upgrade_rewrites == 0:
        raise ValueError(
            f"expected at least one `uv run --script ` reference under {plugin / 'skills'}"
        )

    # 5. upgrade.py: switch shebang, docstring, & verify-evidence hint to conda python / astra.
    upgrade_py = plugin / "skills" / "upgrade" / "scripts" / "upgrade.py"
    text = upgrade_py.read_text(encoding="utf-8")
    text = _replace_exact(
        text,
        "#!/usr/bin/env -S uv run --script\n",
        "#!/opt/conda/bin/python\n",
        expected=1,
        label="upgrade.py:shebang",
    )
    text = _replace_exact(
        text,
        (
            "Run it with uv, from the project's root:\n"
            "\n"
            "    uv run --script <this file> begin      [--json]\n"
            "    uv run --script <this file> finalize   [--rebuild RESULT]... [--rebuild-unadopted] [--json]\n"
            "    uv run --script <this file> abort"
        ),
        (
            "Run it with Neurodesktop's conda Python, from the project's root:\n"
            "\n"
            "    /opt/conda/bin/python <this file> begin      [--json]\n"
            "    /opt/conda/bin/python <this file> finalize   [--rebuild RESULT]... [--rebuild-unadopted] [--json]\n"
            "    /opt/conda/bin/python <this file> abort"
        ),
        expected=1,
        label="upgrade.py:docstring",
    )
    text = _replace_exact(
        text,
        "`uvx astra-tools validate --verify-evidence`",
        "`/opt/conda/bin/astra validate --verify-evidence`",
        expected=1,
        label="upgrade.py:verify-evidence",
    )
    upgrade_py.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(
            "usage: patch_agent_skills.py <checkout> <astra_tools_version> <lightcone_version>"
        )
    patch(
        Path(sys.argv[1]),
        astra_tools_version=sys.argv[2],
        lightcone_version=sys.argv[3],
    )
