#!/usr/bin/env python3
"""Lazily compile per-rule Lark parsers in rfc3987-syntax 1.1.0.

``jsonschema[format-nongpl]`` (inherited from ``quay.io/jupyter/base-notebook``)
imports ``rfc3987_syntax`` whenever Jupyter Server validates schemas at startup.
``rfc3987_syntax/syntax_helpers.py`` eagerly calls ``make_syntax_validator`` 33
times at import time, compiling 33 separate Lark Earley parsers (~1.5-2.2 s warm
CPU, ~4-6 s cold) even though ``jsonschema`` only uses ``is_valid_syntax()`` and
the shared ``syntax_parser``.

This build-time patch defers each validator's ``Lark(...)`` construction until
its first invocation (with a per-validator lock for thread safety), preserving
every public function and exception behavior.

Exact anchors make a future base-image upgrade fail loudly instead of silently
retaining or misapplying this workaround.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


MARKER = "neurodesktop-rfc3987-lazy-validators"

VALIDATOR_BEFORE = """\
def make_syntax_validator(rule_name):
    parser = Lark(grammar, start=rule_name, parser=RFC3987_SYNTAX_PARSER_TYPE)

    def syntax_validator(text):
        try:
            parser.parse(text)
            return True
        except exceptions.LarkError:
            return False

    return syntax_validator
"""

VALIDATOR_AFTER = f"""\
def make_syntax_validator(rule_name):
    # {MARKER}
    import threading

    parser = None
    lock = threading.Lock()

    def syntax_validator(text):
        nonlocal parser
        current = parser
        if current is None:
            with lock:
                current = parser
                if current is None:
                    current = Lark(
                        grammar,
                        start=rule_name,
                        parser=RFC3987_SYNTAX_PARSER_TYPE,
                    )
                    parser = current
        try:
            current.parse(text)
            return True
        except exceptions.LarkError:
            return False

    return syntax_validator
"""


def installed_package_dir() -> Path:
    """Locate rfc3987_syntax without importing its eager Lark parsers."""
    spec = importlib.util.find_spec("rfc3987_syntax")
    if spec is None or not spec.submodule_search_locations:
        raise ValueError("rfc3987_syntax is not installed")
    return Path(next(iter(spec.submodule_search_locations)))


def patch_package(package_dir: Path) -> bool:
    """Patch *package_dir* and return whether files changed."""
    helpers_path = Path(package_dir) / "syntax_helpers.py"
    text = helpers_path.read_text(encoding="utf-8")

    if MARKER in text:
        return False

    if text.count(VALIDATOR_BEFORE) != 1:
        raise ValueError(
            "make_syntax_validator anchor did not match exactly once; "
            "reassess the rfc3987-syntax lazy-parser workaround"
        )

    helpers_path.write_text(
        text.replace(VALIDATOR_BEFORE, VALIDATOR_AFTER), encoding="utf-8"
    )
    return True


def main() -> int:
    package_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else installed_package_dir()
    try:
        changed = patch_package(package_dir)
    except (OSError, ValueError) as exc:
        print(f"ERROR: failed to patch rfc3987-syntax: {exc}", file=sys.stderr)
        return 1

    state = "applied" if changed else "already present"
    print(f"rfc3987-syntax lazy-validator workaround {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
