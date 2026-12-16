"""Packaging contract keeping Renovate's Jupyter AI holds aligned with the audit catalog."""

import json

from testlib import repo_path


def _catalog_entries():
    namespace = {}
    exec(repo_path("scripts/audit_image_versions.py").read_text(encoding="utf-8"), namespace)
    return namespace["CATALOG"]


def test_renovate_holds_match_audit_catalog_jupyter_ai_upper_bounds():
    config = json.loads(repo_path("renovate.json").read_text(encoding="utf-8"))
    stack_rule = next(
        rule for rule in config["packageRules"] if rule.get("groupName") == "jupyter ai stack"
    )
    stack_deps = set(stack_rule["matchDepNames"])
    renovate_holds = {
        dep: rule["allowedVersions"]
        for rule in config["packageRules"]
        if "allowedVersions" in rule
        for dep in rule.get("matchDepNames", [])
    }

    checked = set()
    for entry in _catalog_entries():
        if not entry.constraint or not entry.why.startswith("Jupyter AI "):
            continue
        dep_name = entry.key.split(":", 1)[1]
        renovate_dep = (
            "jupyterlab/jupyter-collaboration"
            if dep_name == "jupyter-collaboration"
            else dep_name
        )
        assert renovate_dep in stack_deps, f"{renovate_dep} missing from jupyter ai stack group"
        upper_bounds = [
            part.strip()
            for part in entry.constraint.split(",")
            if part.strip().startswith("<")
        ]
        assert len(upper_bounds) == 1
        assert renovate_holds.get(renovate_dep) == upper_bounds[0], (
            f"renovate.json hold for {renovate_dep} ({renovate_holds.get(renovate_dep)!r}) "
            f"does not match audit catalog upper bound {upper_bounds[0]!r}"
        )
        checked.add(dep_name)

    assert {
        "jupyter-ai-acp-client",
        "jupyter-ai-chat-commands",
        "jupyter-ai-persona-manager",
        "jupyter-ai-router",
        "jupyter-ai-tools",
        "jupyter-collaboration",
        "jupyter-server-mcp",
        "jupyterlab-chat",
        "jupyterlab-commands-toolkit",
    } <= checked
