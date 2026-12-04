"""Restrict the Docker Stacks health check to Jupyter Server runtime records."""

import sys
from pathlib import Path


ORIGINAL = 'json_file = next(runtime_dir.glob("*server-*.json"))\n'
REPLACEMENT = """\
# MCP writes jpserver-mcp-<pid>.json in this same directory.
json_file = next(
    path for path in runtime_dir.glob("jpserver-*.json")
    if path.stem.removeprefix("jpserver-").isdecimal()
)
"""


def patch_healthcheck(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    if REPLACEMENT in source:
        return
    if source.count(ORIGINAL) != 1:
        raise ValueError("Docker Stacks runtime-file selector changed; reassess the health-check patch")
    path.write_text(source.replace(ORIGINAL, REPLACEMENT), encoding="utf-8")


if __name__ == "__main__":
    patch_healthcheck(Path(sys.argv[1]))
