"""The only viewer module coupled to the released ASTRA 0.1 schema and API."""

from __future__ import annotations

import importlib.metadata
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

import yaml


ASTRA_SPEC_VERSION = "0.1.0"
ASTRA_TOOLS_VERSION = "0.3.0"


class AdapterError(ValueError):
    """Raised when an ASTRA project cannot be adapted safely."""


def _astra_api():
    try:
        from astra import api
    except ImportError as error:  # pragma: no cover - packaging failure in the image
        raise AdapterError(
            f"astra-tools is unavailable; Neurodesktop requires astra-tools=={ASTRA_TOOLS_VERSION}"
        ) from error
    return api


def _installed_schema_version() -> str:
    try:
        installed = importlib.metadata.version("astra-spec")
    except importlib.metadata.PackageNotFoundError as error:
        raise AdapterError("astra-spec is unavailable") from error
    if installed != ASTRA_SPEC_VERSION:
        raise AdapterError(
            f"unsupported astra-spec package {installed}; expected {ASTRA_SPEC_VERSION}"
        )
    return installed


def _clean_git_env(*, isolate_config: bool = False) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
    }
    if isolate_config:
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _git_toplevel(directory: Path) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            env=_clean_git_env(),
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return Path(result.stdout.strip()).resolve(strict=True)
    except OSError:
        return None


def _is_git_tracked(repo_top: Path, target: Path) -> bool:
    try:
        rel = target.relative_to(repo_top).as_posix()
    except ValueError:
        return False
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_top), "ls-files", "--error-unmatch", "--", rel],
            capture_output=True,
            text=True,
            env=_clean_git_env(),
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _load_raw_yaml(path: Path, label: str) -> dict[str, Any]:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise AdapterError(f"cannot read {label} at {path}: {error}") from error
    if not isinstance(loaded, dict):
        raise AdapterError(f"{label} is not a YAML mapping: {path}")
    return loaded


def _check_declared_version(raw: dict[str, Any], label: str, warnings: list[str]) -> None:
    if "spec_version" not in raw and "version" in raw:
        old = raw.get("version")
        warnings.append(
            f"{label} uses pre-0.1 ASTRA syntax (version: {old!r}); "
            f"astra-spec {ASTRA_SPEC_VERSION} requires spec_version: \"{ASTRA_SPEC_VERSION}\""
        )
        raise AdapterError(
            f"{label} predates ASTRA 0.1 (it declares 'version:' instead of 'spec_version:'). "
            "Migrate to ASTRA 0.1.0 by changing 'version:' to 'spec_version: \"0.1.0\"', "
            "converting inputs/outputs to maps, and moving universes/*.yaml into 'universes:' "
            "(or use the Lightcone upgrade skill where installed)."
        )
    version = raw.get("spec_version")
    if version is None:
        warnings.append(
            f"{label} does not declare spec_version; astra-spec {ASTRA_SPEC_VERSION} is installed"
        )
        return
    if str(version) != ASTRA_SPEC_VERSION:
        warnings.append(
            f"{label} declares ASTRA spec_version {version!r}, but astra-spec "
            f"{ASTRA_SPEC_VERSION} is installed"
        )


def _format_diagnostics(
    diagnostics: tuple[Any, ...], *, root_filename: str | None = None
) -> str:
    parts = []
    for diag in diagnostics:
        if diag.level != "error":
            continue
        loc = diag.location
        filename = loc.file
        if root_filename and filename == "astra.yaml":
            filename = root_filename
        place = filename
        if loc.line is not None:
            place += f":{loc.line}"
            if loc.column is not None:
                place += f":{loc.column}"
        parts.append(f"{place} {diag.code}: {diag.message}")
    return "; ".join(parts)


def _stage_shadow_repo(
    spec: Path,
    source_root: Path,
    enclosing_repo: Path | None,
    shadow_root: Path,
) -> None:
    """Create an isolated temporary git repository for a standalone draft.

    Copies only YAML specs (never following symlinks, never copying
    ``.gitattributes``) and stages tiny placeholders for existing confined
    inputs so ``astra.api.validate`` and ``resolve`` run without mutating
    the user's directory or copying large data files.
    """
    git_env = _clean_git_env(isolate_config=True)
    try:
        subprocess.run(
            ["git", "init", "-q", "--template="],
            cwd=shadow_root,
            env=git_env,
            check=True,
            capture_output=True,
            timeout=15,
        )
        subprocess.run(
            ["git", "config", "core.hooksPath", "/dev/null"],
            cwd=shadow_root,
            env=git_env,
            check=True,
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise AdapterError(f"cannot initialize temporary ASTRA shadow repository: {error}") from error

    visited: set[Path] = set()
    to_add: list[str] = []

    def copy_analysis(src_file: Path, rel_dir: Path) -> None:
        real_src = src_file.resolve(strict=True)
        if real_src in visited:
            return
        visited.add(real_src)
        dest_dir = shadow_root / rel_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / "astra.yaml"
        shutil.copyfile(real_src, dest_file)
        to_add.append(dest_file.relative_to(shadow_root).as_posix())

        try:
            raw = yaml.safe_load(real_src.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return
        if not isinstance(raw, dict):
            return

        inputs = raw.get("inputs")
        if isinstance(inputs, dict):
            for entry in inputs.values():
                if not isinstance(entry, dict):
                    continue
                raw_path = entry.get("path")
                if not isinstance(raw_path, str) or not raw_path or raw_path.startswith("/"):
                    continue
                candidate_rel = Path(raw_path)
                if ".." in candidate_rel.parts:
                    continue
                src_input = src_file.parent / candidate_rel
                dest_input = dest_dir / candidate_rel
                if not dest_input.resolve().is_relative_to(shadow_root.resolve()):
                    continue
                if src_input.is_symlink():
                    # Recreate confined symlink without following it (preserves stand-in shape).
                    link_target = os.readlink(src_input)
                    is_annex_standin = ".git/annex/objects/" in link_target
                    resolved_target = (src_input.parent / link_target).resolve()
                    if not is_annex_standin and not resolved_target.is_relative_to(
                        source_root
                    ):
                        continue
                    if enclosing_repo is not None and spec.name == "astra.yaml":
                        if not _is_git_tracked(enclosing_repo, src_input):
                            continue
                    dest_input.parent.mkdir(parents=True, exist_ok=True)
                    if not dest_input.exists() and not dest_input.is_symlink():
                        os.symlink(link_target, dest_input)
                        to_add.append(dest_input.relative_to(shadow_root).as_posix())
                elif src_input.is_file():
                    resolved_input = src_input.resolve()
                    if not resolved_input.is_relative_to(source_root):
                        continue
                    if enclosing_repo is not None and spec.name == "astra.yaml":
                        if not _is_git_tracked(enclosing_repo, src_input):
                            continue
                    dest_input.parent.mkdir(parents=True, exist_ok=True)
                    if not dest_input.exists():
                        dest_input.write_bytes(b"")
                        to_add.append(dest_input.relative_to(shadow_root).as_posix())

        analyses = raw.get("analyses")
        if isinstance(analyses, dict):
            for decl in analyses.values():
                if not isinstance(decl, dict) or decl.get("url") or decl.get("commit"):
                    continue
                sub_path = decl.get("path")
                if not isinstance(sub_path, str) or not sub_path or sub_path.startswith("/"):
                    continue
                if ".." in Path(sub_path).parts:
                    continue
                child_file = src_file.parent / sub_path / "astra.yaml"
                if child_file.is_file():
                    resolved_child = child_file.resolve()
                    if resolved_child.is_relative_to(source_root):
                        copy_analysis(child_file, rel_dir / sub_path)

    copy_analysis(spec, Path("."))
    if to_add:
        try:
            subprocess.run(
                ["git", "add", "--", *sorted(set(to_add))],
                cwd=shadow_root,
                env=git_env,
                check=True,
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise AdapterError(
                f"cannot stage temporary ASTRA shadow repository: {error}"
            ) from error


def _scope_for_key(key: str) -> tuple[str, ...]:
    if not key:
        return ("root",)
    return ("root", *key.split("."))


def _scope_name(scope: tuple[str, ...]) -> str:
    return "/".join(scope)


def _entity_id(kind: str, scope: tuple[str, ...], local_id: str) -> str:
    return f"{kind}:{_scope_name(scope)}/{local_id}"


def _ref_to_entity_id(ref: str) -> str:
    """Convert an astra-tools ref (`[key.]collection.id`) into a viewer entity id."""
    parts = ref.split(".")
    if len(parts) < 2:
        return ref
    collection = parts[-2]
    local_id = parts[-1]
    key_parts = parts[:-2]
    scope = ("root", *key_parts)
    kind_map = {
        "inputs": "input",
        "outputs": "output",
        "decisions": "decision",
        "prior_insights": "insight",
        "findings": "finding",
        "switches": "switch",
    }
    kind = kind_map.get(collection, collection)
    return _entity_id(kind, scope, local_id)


def _universe_local_id(ref: str) -> str:
    return ref.removeprefix("universes.")


def _serialize_resources(resources: Any) -> dict[str, Any] | None:
    if resources is None:
        return None
    data = {
        key: getattr(resources, key)
        for key in ("cpus", "memory", "time_limit", "disk", "gpus")
        if getattr(resources, key) is not None
    }
    return data or None


def _serialize_status(
    resolved: Any,
    status_report: Any,
    selected_universe_ref: str | None,
) -> dict[str, Any]:
    """Extract plain JSON-safe status data so no `astra` objects leave adapter.py."""
    by_output_entity: dict[str, dict[str, Any]] = {}
    for res in resolved.results:
        if res.universe is not None and res.universe != selected_universe_ref:
            continue
        if res.universe is not None and selected_universe_ref is None:
            continue
        st = status_report.statuses.get(res.id)
        if st is None:
            continue
        output_entity_id = _ref_to_entity_id(res.output)
        place = res.places[0] if res.places else None
        record_data = None
        if st.record is not None:
            gen = st.record.generated_by
            record_data = {
                "address": st.record.address,
                "content_hash": st.record.content_hash,
                "size": st.record.size,
                "commit": gen.commit,
                "environment_iri": gen.environment.iri,
                "runner_id": gen.runner.id,
                "runner_version": gen.runner.version,
                "started": gen.started,
                "finished": gen.finished,
            }
        by_output_entity[output_entity_id] = {
            "result_id": res.id,
            "state": st.state,
            "bytes_state": st.bytes.state if st.bytes is not None else None,
            "kept_by": st.bytes.kept_by if st.bytes is not None else None,
            "file_path": place.file_path if place is not None else None,
            "record_path": place.record_path if place is not None else None,
            "command": res.command,
            "record": record_data,
            "why": [diag.message for diag in st.why],
            "stale_inputs": list(st.stale_inputs),
        }
    return {
        "head": status_report.head,
        "results": by_output_entity,
    }


def _collect_from_resolved(
    resolved: Any,
    selected_universe: Any | None,
) -> dict[str, Any]:
    """Normalize an ``astra.model.ResolvedAnalysis`` into viewer entities."""
    entities: dict[str, Any] = {
        "analyses": [],
        "inputs": [],
        "outputs": [],
        "decisions": [],
        "insights": [],
        "evidence": [],
    }
    selected_universe_ref = selected_universe.ref if selected_universe is not None else None
    selections: dict[str, str] = (
        dict(selected_universe.selection) if selected_universe is not None else {}
    )

    # Index results by (output.ref, universe.ref) and by output.ref for fallbacks.
    result_by_key: dict[tuple[str, str | None], Any] = {}
    results_by_output: dict[str, list[Any]] = {}
    result_output_ref: dict[str, str] = {}
    for res in resolved.results:
        result_by_key[(res.output, res.universe)] = res
        results_by_output.setdefault(res.output, []).append(res)
        result_output_ref[res.id] = res.output

    # Build switch lookup so spec-only mode (no universe selected) can expand switch targets.
    switches_by_ref: dict[str, Any] = {}
    for analysis in resolved.analyses:
        for switch in analysis.switches or ():
            switches_by_ref[switch.ref] = switch

    analysis_by_key = {a.key: a for a in resolved.analyses}
    root_analysis = analysis_by_key.get("", resolved.analyses[0])

    def parent_analysis_id(key: str) -> str | None:
        if not key:
            return None
        parts = key.split(".")
        while len(parts) > 1:
            parts.pop()
            candidate = ".".join(parts)
            if candidate in analysis_by_key:
                return f"analysis:{_scope_name(_scope_for_key(candidate))}"
        return "analysis:root"

    def expand_authored_target(target_ref: str, seen: set[str] | None = None) -> list[str]:
        seen = seen or set()
        if target_ref in seen:
            return []
        seen.add(target_ref)
        if target_ref in switches_by_ref:
            found: list[str] = []
            for authored in switches_by_ref[target_ref].cases.values():
                for resolved_id in expand_authored_target(authored.target, seen):
                    if resolved_id not in found:
                        found.append(resolved_id)
            return found
        return [_ref_to_entity_id(target_ref)]

    for analysis in resolved.analyses:
        scope = _scope_for_key(analysis.key)
        scope_id = _scope_name(scope)
        analysis_id = f"analysis:{scope_id}"
        entities["analyses"].append(
            {
                "id": analysis_id,
                "local_id": scope[-1],
                "scope": scope_id,
                "parent": parent_analysis_id(analysis.key),
                "label": analysis.label or scope[-1],
                "description": analysis.description,
                "has_inputs": bool(analysis.inputs),
                "has_decisions": bool(analysis.decisions),
                "has_outputs": bool(analysis.outputs),
            }
        )

        for item in analysis.inputs:
            local_id = item.ref.rsplit(".", 1)[-1]
            entities["inputs"].append(
                {
                    "id": _ref_to_entity_id(item.ref),
                    "local_id": local_id,
                    "scope": scope,
                    "parent": analysis_id,
                    "label": item.label or local_id,
                    "description": item.description,
                    "sub_kind": "data",
                    "source": item.path,
                    "from": None,
                }
            )

        for decision in analysis.decisions:
            local_id = decision.ref.rsplit(".", 1)[-1]
            selected = selections.get(decision.ref)
            entities["decisions"].append(
                {
                    "id": _ref_to_entity_id(decision.ref),
                    "local_id": local_id,
                    "scope": scope,
                    "parent": analysis_id,
                    "label": decision.label or local_id,
                    "description": decision.rationale,
                    "when": None,
                    "when_satisfied": True,
                    "selected": selected,
                    "options": [
                        {
                            "id": option.id,
                            "label": option.label or option.id,
                            "description": option.description,
                            "selected": option.id == selected,
                            "excluded": option.excluded,
                            "insights": [_ref_to_entity_id(ref) for ref in option.insights],
                        }
                        for option in decision.options
                    ],
                    "from": None,
                }
            )

        for output in analysis.outputs:
            local_id = output.ref.rsplit(".", 1)[-1]
            matching_result = (
                result_by_key.get((output.ref, selected_universe_ref))
                if selected_universe_ref is not None
                else None
            ) or result_by_key.get((output.ref, None))

            input_refs: list[str] = []
            if matching_result is not None:
                for src in matching_result.inputs:
                    if src.input is not None:
                        target_id = _ref_to_entity_id(src.input)
                    elif src.result is not None:
                        upstream_out = result_output_ref.get(src.result)
                        target_id = _ref_to_entity_id(upstream_out) if upstream_out else None
                    else:
                        target_id = None
                    if target_id and target_id not in input_refs:
                        input_refs.append(target_id)
            else:
                for authored in output.inputs or ():
                    for target_id in expand_authored_target(authored.target):
                        if target_id not in input_refs:
                            input_refs.append(target_id)

            output_results = results_by_output.get(output.ref) or []
            fallback_result = output_results[0] if output_results else None
            switch_inputs = [
                authored.target
                for authored in (output.inputs or ())
                if authored.target in switches_by_ref
            ]
            # In ASTRA 0.1, an output reading a switch has no result in a universe
            # whose selected option has no case in that switch.
            if switch_inputs and root_analysis.universes:
                when_expr: list[str] | None = switch_inputs
                when_satisfied = matching_result is not None if selected_universe_ref else True
                when_all = [
                    (output.ref, u.ref) in result_by_key or (output.ref, None) in result_by_key
                    for u in root_analysis.universes
                ]
            else:
                when_expr = None
                when_satisfied = True
                when_all = [True]
            recipe_command = (
                matching_result.command
                if matching_result is not None and matching_result.command
                else (fallback_result.command if fallback_result is not None else None)
            )
            entities["outputs"].append(
                {
                    "id": _ref_to_entity_id(output.ref),
                    "local_id": local_id,
                    "scope": scope,
                    "parent": analysis_id,
                    "label": output.label or local_id,
                    "description": output.description,
                    "sub_kind": "dataset" if output.type == "data" else output.type,
                    "format": output.format,
                    "input_refs": input_refs,
                    "decision_refs": [_ref_to_entity_id(ref) for ref in output.decisions],
                    "from": None,
                    "recipe": recipe_command,
                    "container": None,
                    "resources": _serialize_resources(output.resources),
                    "when": when_expr,
                    "when_satisfied": when_satisfied,
                    "when_all_universes": when_all,
                    "effective_selections": selections,
                    "result_id": matching_result.id if matching_result is not None else None,
                }
            )

        for insight_kind, collection_name, items in (
            ("insight", "prior_insights", analysis.prior_insights),
            ("finding", "findings", analysis.findings),
        ):
            for insight in items:
                local_id = insight.ref.rsplit(".", 1)[-1]
                internal_id = _ref_to_entity_id(insight.ref)
                entities["insights"].append(
                    {
                        "id": internal_id,
                        "local_id": local_id,
                        "scope": scope,
                        "parent": analysis_id,
                        "kind": insight_kind,
                        "label": insight.label or local_id,
                        "description": insight.claim,
                        "created_at": None,
                    }
                )
                for index, evidence in enumerate(insight.evidence):
                    sources = int(bool(evidence.doi)) + int(bool(evidence.artifact))
                    warnings = [] if sources == 1 else ["evidence-source-cardinality"]
                    artifact_ref = None
                    if evidence.bindings:
                        chosen = next(
                            (
                                b
                                for b in evidence.bindings
                                if b.universe == selected_universe_ref or b.universe is None
                            ),
                            evidence.bindings[0],
                        )
                        if chosen.output:
                            artifact_ref = _ref_to_entity_id(chosen.output)
                    elif evidence.artifact:
                        artifact_ref = evidence.artifact.split("#", 1)[0]
                    entities["evidence"].append(
                        {
                            "id": _entity_id(
                                "evidence", scope, f"{collection_name}/{local_id}/{index}"
                            ),
                            "local_id": f"{local_id}_{index}",
                            "scope": scope,
                            "parent": analysis_id,
                            "owner": internal_id,
                            "owner_kind": insight_kind,
                            "label": evidence.doi or evidence.artifact or f"evidence_{index}",
                            "description": evidence.quote.exact if evidence.quote else None,
                            "doi": evidence.doi,
                            "artifact_ref": artifact_ref,
                            "warnings": warnings,
                        }
                    )

    return entities


def adapt_project(
    spec_path: str | Path, universe_id: str | Path | None = None
) -> dict[str, Any]:
    """Validate, confine, resolve, and normalize an ASTRA 0.1.0 project."""
    warnings: list[str] = []
    try:
        return _adapt_project(spec_path, universe_id, warnings)
    except AdapterError as error:
        error.version_warnings = list(warnings)
        raise


def _adapt_project(
    spec_path: str | Path,
    universe_id: str | Path | None,
    warnings: list[str],
) -> dict[str, Any]:
    api = _astra_api()
    _installed_schema_version()

    try:
        spec = Path(spec_path).expanduser().resolve(strict=True)
    except OSError as error:
        raise AdapterError(f"ASTRA spec is unavailable: {spec_path}: {error}") from error
    if not spec.is_file():
        raise AdapterError(f"ASTRA spec is not a regular file: {spec}")

    raw = _load_raw_yaml(spec, spec.name)
    _check_declared_version(raw, spec.name, warnings)

    enclosing_repo = _git_toplevel(spec.parent)
    shadowed = False
    analysis_key = ""
    project_root = spec.parent
    astra_status = None

    # Case A: top of its own git repo (`astra.yaml`).
    # Case B: declared sub-analysis inside a git repo whose top has `astra.yaml`.
    # Case C: standalone draft (`*.astra.yaml` or outside an ASTRA git repo).
    use_real_repo = False
    if spec.name == "astra.yaml" and enclosing_repo is not None:
        if enclosing_repo == spec.parent:
            use_real_repo = True
            project_root = enclosing_repo
        elif (enclosing_repo / "astra.yaml").is_file():
            use_real_repo = True
            project_root = enclosing_repo

    if use_real_repo:
        try:
            report = api.validate(project_root, offline=True)
        except Exception as error:
            raise AdapterError(f"ASTRA validation failed: {error}") from error
        for diag in report.diagnostics:
            if diag.level == "warning":
                warnings.append(f"{diag.location.file}: {diag.message}")
        if not report.valid:
            raise AdapterError(
                f"invalid ASTRA project: {_format_diagnostics(report.diagnostics)}"
            )
        try:
            resolved = api.resolve(project_root, offline=True)
        except Exception as error:
            raise AdapterError(f"ASTRA resolution failed: {error}") from error
        if spec.parent != project_root:
            matched = next(
                (
                    a
                    for a in resolved.analyses
                    if (project_root / a.folder).resolve() == spec.parent
                ),
                None,
            )
            if matched is None:
                raise AdapterError(
                    f"{spec} is inside an ASTRA repository ({project_root}) but is not declared in its root astra.yaml"
                )
            analysis_key = matched.key
        try:
            status_report = api.status(project_root, offline=True)
        except Exception as error:
            raise AdapterError(f"ASTRA status check failed: {error}") from error
    else:
        shadowed = True
        warnings.append("standalone draft; not at the top of an ASTRA repository")
        with tempfile.TemporaryDirectory(prefix="neurodesk-astra-shadow-") as tmpdir:
            shadow_root = Path(tmpdir)
            _stage_shadow_repo(spec, spec.parent, enclosing_repo, shadow_root)
            try:
                report = api.validate(shadow_root, offline=True)
            except Exception as error:
                raise AdapterError(f"ASTRA validation failed: {error}") from error
            for diag in report.diagnostics:
                if diag.level == "warning":
                    fname = spec.name if diag.location.file == "astra.yaml" else diag.location.file
                    warnings.append(f"{fname}: {diag.message}")
            if not report.valid:
                raise AdapterError(
                    f"invalid ASTRA project: {_format_diagnostics(report.diagnostics, root_filename=spec.name)}"
                )
            try:
                resolved = api.resolve(shadow_root, offline=True)
            except Exception as error:
                raise AdapterError(f"ASTRA resolution failed: {error}") from error
        status_report = None

    root_analysis = next((a for a in resolved.analyses if a.key == ""), resolved.analyses[0])
    available_universes = [
        {"id": _universe_local_id(u.ref), "label": u.label or _universe_local_id(u.ref)}
        for u in root_analysis.universes
    ]
    universe_by_id = {_universe_local_id(u.ref): u for u in root_analysis.universes}

    selected_universe = None
    selected_universe_id: str | None = None
    baseline = True

    if universe_id is None:
        if root_analysis.universes:
            selected_universe = root_analysis.universes[0]
            selected_universe_id = _universe_local_id(selected_universe.ref)
            baseline = True
    elif str(universe_id) == "":
        selected_universe = None
        selected_universe_id = None
        baseline = True
    else:
        requested = str(universe_id)
        if requested not in universe_by_id:
            names = ", ".join(u["id"] for u in available_universes) or "none"
            if "/" in requested or requested.endswith((".yaml", ".yml")):
                raise AdapterError(
                    f"unknown ASTRA universe {requested!r}; ASTRA 0.1.0 retired separate "
                    f"universes/*.yaml files — pass an in-file universe id instead (available: {names})"
                )
            raise AdapterError(
                f"unknown ASTRA universe {requested!r}; available: {names}"
            )
        selected_universe = universe_by_id[requested]
        selected_universe_id = requested
        baseline = False

    if status_report is not None:
        astra_status = _serialize_status(
            resolved,
            status_report,
            selected_universe.ref if selected_universe is not None else None,
        )

    entities = _collect_from_resolved(resolved, selected_universe)
    entities.update(
        {
            "project_root": str(project_root),
            "spec_path": str(spec),
            "universe_id": selected_universe_id,
            "universes": available_universes,
            "universe_path": None,
            "analysis_key": analysis_key,
            "baseline": baseline,
            "shadowed": shadowed,
            "astra_status": astra_status,
            "schema_version": ASTRA_SPEC_VERSION,
            "version_warnings": list(warnings),
        }
    )
    return entities
