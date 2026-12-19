"""Migrate existing user homes from the retired `reproduction` plugin to `lightcone`.

Older Neurodesktop images seeded `reproduction@lightcone-research` for Claude
Code and Codex, copied `assess-reproducibility`, `reproduce`, and
`figure-comparison` into `~/.config/opencode/skills/`, and installed an
OpenCode hook adapter pointing at `plugins/reproduction`. With ASTRA 0.1 and
Lightcone 0.6, the upstream marketplace ships `lightcone@lightcone-research`
(which bundles `astra`, `lightcone`, `upgrade`, and `feedback`) and no longer
contains `reproduction`.

Because `restore_home_defaults.sh` preserves user-modified configs and never
deletes retired files, this helper performs an idempotent, symlink-safe
in-place migration while preserving user-added skills, plugins, and
enabled/disabled choices.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import sys

OLD_PLUGIN = "reproduction@lightcone-research"
NEW_PLUGIN = "lightcone@lightcone-research"
RETIRED_OPENCODE_SKILLS = (
    "assess-reproducibility",
    "reproduce",
    "figure-comparison",
)
_CODEX_OLD_SECTION_RE = re.compile(
    r'(?m)^\[plugins\."reproduction@lightcone-research"\][ \t]*(?:\n(?:(?!\[)[^\n]*(?:\n|$))*)?'
)


def _has_symlink_component(candidate: Path, home: Path) -> bool:
    """Return True if any path component strictly below *home* is a symlink."""
    current = candidate
    while True:
        if current == home or current == current.parent:
            return False
        if current.is_symlink():
            return True
        current = current.parent


def _migrate_claude_settings(home: Path) -> None:
    path = home / ".claude" / "settings.json"
    if not path.is_file() or _has_symlink_component(path, home):
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    enabled = data.get("enabledPlugins")
    if not isinstance(enabled, dict) or OLD_PLUGIN not in enabled:
        return
    old_enabled = enabled.pop(OLD_PLUGIN)
    enabled.setdefault(NEW_PLUGIN, old_enabled)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _migrate_claude_installed_plugins(home: Path, defaults: Path) -> None:
    path = home / ".claude" / "plugins" / "installed_plugins.json"
    if not path.is_file() or _has_symlink_component(path, home):
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    plugins = data.get("plugins")
    if not isinstance(plugins, dict) or OLD_PLUGIN not in plugins:
        return
    plugins.pop(OLD_PLUGIN, None)
    default_file = defaults / ".claude" / "plugins" / "installed_plugins.json"
    if NEW_PLUGIN not in plugins and default_file.is_file():
        try:
            default_data = json.loads(default_file.read_text(encoding="utf-8"))
            default_entry = (default_data.get("plugins") or {}).get(NEW_PLUGIN)
            if default_entry is not None:
                plugins[NEW_PLUGIN] = default_entry
        except (OSError, ValueError):
            pass
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _migrate_codex_config(home: Path) -> None:
    path = home / ".codex" / "config.toml"
    if not path.is_file() or _has_symlink_component(path, home):
        return
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    old_header = f'[plugins."{OLD_PLUGIN}"]'
    new_header = f'[plugins."{NEW_PLUGIN}"]'
    if old_header not in text:
        return
    if new_header in text:
        # Remove only the retired table block, preserving all following tables.
        updated = _CODEX_OLD_SECTION_RE.sub("", text)
    else:
        updated = text.replace(old_header, new_header, 1)
    if updated != text:
        path.write_text(updated, encoding="utf-8")


def _migrate_opencode_hooks_adapter(home: Path, defaults: Path) -> None:
    path = home / ".config" / "opencode" / "plugins" / "lightcone-hooks.js"
    if not path.is_file() or _has_symlink_component(path, home):
        return
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    if "plugins/reproduction" not in text:
        return
    default_adapter = defaults / ".config" / "opencode" / "plugins" / "lightcone-hooks.js"
    if default_adapter.is_file():
        try:
            path.write_text(default_adapter.read_text(encoding="utf-8"), encoding="utf-8")
            return
        except OSError:
            pass
    path.write_text(
        text.replace("plugins/reproduction", "plugins/lightcone"),
        encoding="utf-8",
    )


def _remove_retired_directories(home: Path) -> None:
    candidates = [
        *(home / ".config" / "opencode" / "skills" / name for name in RETIRED_OPENCODE_SKILLS),
        home / ".claude" / "plugins" / "cache" / "lightcone-research" / "reproduction",
        home / ".codex" / "plugins" / "cache" / "lightcone-research" / "reproduction",
    ]
    for path in candidates:
        if path.exists() and not _has_symlink_component(path, home) and path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


def migrate(home: Path, defaults: Path) -> None:
    if not home.is_dir():
        return
    _migrate_claude_settings(home)
    _migrate_claude_installed_plugins(home, defaults)
    _migrate_codex_config(home)
    _migrate_opencode_hooks_adapter(home, defaults)
    _remove_retired_directories(home)


if __name__ == "__main__":
    home_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home()
    defaults_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/opt/jovyan_defaults")
    migrate(home_dir, defaults_dir)
