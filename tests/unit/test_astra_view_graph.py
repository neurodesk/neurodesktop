"""Released-schema and graph contracts for the Neurodesktop ASTRA 0.1 viewer.

These tests run the *released* ASTRA 0.1 validators and resolver (`astra.api`),
so they need `astra-tools==0.3.0` and `astra-spec==0.1.0` installed. CI installs
them from `extensions/astra-viewer/pyproject.toml` and the image always has them.
"""

import hashlib
import json
import shutil
import subprocess
import sys

import pytest

from testlib import repo_path


pytest.importorskip(
    "astra.api",
    reason="astra-tools/astra-spec 0.1 are not installed; see docs/testing.md",
)

sys.path.insert(0, str(repo_path("extensions/astra-viewer")))

from neurodesk_astra_view.adapter import AdapterError, adapt_project  # noqa: E402
from neurodesk_astra_view.graph import build_graph  # noqa: E402
from neurodesk_astra_view.layout import assign_layout  # noqa: E402
from neurodesk_astra_view.manifest import _trust_label, spec_only_trust  # noqa: E402
from neurodesk_astra_view.preview import PreviewError, preview_artifact  # noqa: E402
from neurodesk_astra_view.projection import project_graph  # noqa: E402


FIXTURES = repo_path("tests/fixtures/astra-viewer")
BET = repo_path("tests/fixtures/astra-bet")


def _git_copy(src, dst):
    shutil.copytree(src, dst)
    subprocess.run(["git", "init", "-q"], cwd=dst, check=True)
    subprocess.run(["git", "add", "-A"], cwd=dst, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=dst,
        check=True,
    )
    return dst


@pytest.fixture(scope="module")
def bet_repo(tmp_path_factory):
    return _git_copy(BET, tmp_path_factory.mktemp("bet") / "project")


def _node(graph, identifier):
    return next(node for node in graph["nodes"] if node["id"] == identifier)


def test_bet_graph_selects_exactly_one_universe_and_keeps_evidence_distinct(bet_repo):
    baseline = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")
    alternative = build_graph(bet_repo / "astra.yaml", "bet_f_0_3")

    assert baseline["errors"] == []
    assert baseline["warnings"] == []
    assert baseline["trust"]["level"] == "spec-only"
    assert baseline["trust"]["label"] == "Not executed"
    assert baseline["meta"]["universe_id"] == "bet_f_0_5"
    assert [u["id"] for u in baseline["meta"]["universes"]] == ["bet_f_0_5", "bet_f_0_3"]
    assert {
        edge["label"]
        for edge in baseline["edges"]
        if edge["kind"] == "parameterizes"
    } == {"f_0_5"}
    assert {
        edge["label"]
        for edge in alternative["edges"]
        if edge["kind"] == "parameterizes"
    } == {"f_0_3"}

    kinds = {node["kind"] for node in baseline["nodes"]}
    assert {"insight", "finding", "evidence"} <= kinds
    edge_kinds = {edge["kind"] for edge in baseline["edges"]}
    assert {"supports", "justifies", "claims"} <= edge_kinds
    finding = _node(baseline, "finding:root/boundary_is_inspectable")
    assert finding["description"].startswith("Each universe materializes")


def test_default_call_selects_first_universe_and_empty_string_gives_spec_only(bet_repo):
    default_graph = build_graph(bet_repo / "astra.yaml")
    assert default_graph["errors"] == []
    assert default_graph["meta"]["universe_id"] == "bet_f_0_5"

    spec_only = build_graph(bet_repo / "astra.yaml", "")
    assert spec_only["errors"] == []
    assert spec_only["meta"]["universe_id"] is None
    decision = _node(spec_only, "decision:root/bet_fractional_threshold")
    assert decision["selected"] is None


def test_legacy_pre_01_spec_surfaces_clear_upgrade_guidance(tmp_path):
    project = tmp_path / "legacy"
    project.mkdir()
    (project / "astra.yaml").write_text('version: "0.0.14"\nname: old\ninputs: []\noutputs: []\n')

    graph = build_graph(project / "astra.yaml")

    assert graph["meta"] == {"valid": False}
    assert "upgrade skill" in graph["errors"][0]
    assert any("0.0.14" in w for w in graph["warnings"])


def test_version_drift_survives_into_an_invalid_graph(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "astra.yaml").write_text(
        'spec_version: "9.9.9"\nlabel: broken\n'
    )

    graph = build_graph(project / "astra.yaml")

    assert graph["meta"] == {"valid": False}
    assert graph["errors"]
    assert any("'9.9.9'" in warning for warning in graph["warnings"])


def test_standalone_draft_outside_git_renders_with_draft_badge_and_warning(tmp_path):
    draft_dir = tmp_path / "draft"
    shutil.copytree(BET, draft_dir)
    # Not a git repo: must use isolated shadow and label as standalone draft.
    graph = build_graph(draft_dir / "astra.yaml", "bet_f_0_5")

    assert graph["errors"] == []
    assert graph["meta"]["shadowed"] is True
    assert graph["trust"]["level"] == "spec-only"
    assert "Standalone draft" in graph["trust"]["label"]
    assert any("standalone draft" in w.lower() for w in graph["warnings"])


def test_draft_filename_maps_diagnostics_back_to_real_filename(tmp_path):
    draft = tmp_path / "experiment.astra.yaml"
    draft.write_text('spec_version: "0.1.0"\nlabel: bad\nnonsense: true\n')

    graph = build_graph(draft)

    assert graph["meta"] == {"valid": False}
    assert "experiment.astra.yaml" in graph["errors"][0]
    assert "nonsense" in graph["errors"][0]


def test_unknown_trust_level_has_a_safe_label():
    assert _trust_label("future-level") == "Unknown trust level: future-level"


def test_trust_labels_name_the_run_state_not_a_selection():
    assert _trust_label("spec-only") == "Not executed"
    assert spec_only_trust()["label"] == "Not executed"
    for level in ("executed-unverified", "executed-verified", "provenance-mismatch"):
        assert "analysis" not in _trust_label(level).lower()


def test_the_header_can_name_the_analysis_rather_than_only_its_universe(bet_repo):
    graph = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")

    assert graph["meta"]["analysis_name"] == "BET threshold sensitivity"
    assert graph["meta"]["universe_id"] == "bet_f_0_5"


# ---------------------------------------------------------------------------
# Layered layout


def test_every_edge_points_strictly_down_a_rank(bet_repo):
    graph = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")
    rank = {node["id"]: node["rank"] for node in graph["nodes"]}

    for node in graph["nodes"]:
        if node["kind"] == "analysis":
            assert node["rank"] is None and node["order"] is None
        else:
            assert isinstance(node["rank"], int)
            assert isinstance(node["order"], int)

    for edge in graph["edges"]:
        source, target = rank[edge["source"]], rank[edge["target"]]
        assert source is not None and target is not None
        assert source < target, f"{edge['kind']} {edge['source']} -> {edge['target']}"


def test_a_source_sits_directly_above_what_it_feeds(bet_repo):
    graph = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")
    rank = {node["id"]: node["rank"] for node in graph["nodes"]}

    spans = [
        rank[edge["target"]] - rank[edge["source"]] for edge in graph["edges"]
    ]
    assert spans and max(spans) == 1

    artifact_evidence = rank[
        "evidence:root/findings/boundary_is_inspectable/0"
    ]
    assert artifact_evidence == rank["output:root/boundary_qc"]


def _laid_out(nodes, edges):
    prepared = [
        {"id": node, "kind": "output", "parent": "analysis:root"} for node in nodes
    ]
    assign_layout(
        prepared,
        [{"source": source, "target": target} for source, target in edges],
    )
    return {node["id"]: (node["rank"], node["order"]) for node in prepared}


def test_a_rank_is_ordered_to_reduce_crossings_not_left_in_declaration_order():
    placed = _laid_out(
        ["d1", "d2", "o1", "o2"], [("d1", "o2"), ("d2", "o1")]
    )

    assert placed["d1"][0] == placed["d2"][0] == 0
    assert placed["o1"][0] == placed["o2"][0] == 1
    assert placed["d1"][1] == placed["o2"][1]
    assert placed["d2"][1] == placed["o1"][1]


def test_a_cycle_is_ranked_rather_than_hung_on():
    placed = _laid_out(["a", "b", "c"], [("a", "b"), ("b", "c"), ("c", "a")])

    assert set(placed) == {"a", "b", "c"}
    assert all(isinstance(rank, int) for rank, _ in placed.values())


# ---------------------------------------------------------------------------
# Presentation projection


def _view(projection, identifier):
    return next(node for node in projection["nodes"] if node["id"] == identifier)


def test_projection_draws_stages_clusters_and_a_result(bet_repo):
    graph = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")
    projection = graph["projection"]
    kinds = {node["kind"] for node in projection["nodes"]}
    edge_kinds = {edge["kind"] for edge in projection["edges"]}

    assert {"stage", "input", "output", "decision-cluster", "decision",
            "insight", "finding", "result"} <= kinds
    assert {"flow", "produces", "configures", "informs", "supports",
            "concludes"} <= edge_kinds

    assert any(
        edge["kind"] == "flow" and edge["target"] == "view:stage:root"
        for edge in projection["edges"]
    )
    assert any(
        edge["kind"] == "produces" and edge["source"] == "view:stage:root"
        for edge in projection["edges"]
    )

    cluster = _view(projection, "view:decisions:analysis:root")
    assert cluster["label"] == "1 decision"
    member = _view(projection, cluster["members"][0])
    assert member["label"].endswith("= f = 0.5")
    assert member["parent"] == cluster["id"]

    result = _view(projection, "view:result")
    assert result["label"].startswith("BET threshold sensitivity")
    assert any(
        edge["kind"] == "concludes" and edge["target"] == "view:result"
        for edge in projection["edges"]
    )


def test_projection_folds_evidence_into_the_claim_it_backs(bet_repo):
    graph = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")
    projection = graph["projection"]

    assert not any(node["kind"] == "evidence" for node in projection["nodes"])
    finding = _view(projection, "view:finding:root/boundary_is_inspectable")
    assert any(line.startswith("evidence:") for line in finding["meta"])
    assert any(member.startswith("evidence:") for member in finding["members"])
    insight = _view(
        projection, "view:insight:root/bet_threshold_affects_boundary"
    )
    assert "evidence: 10.1002/hbm.10062" in insight["meta"]


def test_projection_primary_edges_point_down_their_view_ranks(bet_repo):
    graph = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")
    projection = graph["projection"]
    rank = {node["id"]: node.get("rank") for node in projection["nodes"]}
    evidence = {
        node["id"]: node.get("evidence_rank") for node in projection["nodes"]
    }

    for edge in projection["edges"]:
        if edge["kind"] in ("flow", "produces", "supports", "concludes"):
            assert rank[edge["source"]] < rank[edge["target"]], edge
        if (
            edge["kind"] in ("informs", "configures", "supports", "concludes")
            and evidence[edge["source"]] is not None
            and evidence[edge["target"]] is not None
        ):
            assert evidence[edge["source"]] < evidence[edge["target"]], edge

    cluster = _view(projection, "view:decisions:analysis:root")
    assert cluster["rank"] is None and cluster["target"] == "view:stage:root"


def _synthetic_project(inputs, outputs):
    nodes = [
        {
            "id": "analysis:root",
            "kind": "analysis",
            "parent": None,
            "label": "Pipeline",
            "description": None,
            "status": "unknown",
        }
    ]
    edges = []
    for _index, local in enumerate(inputs):
        nodes.append(
            {
                "id": f"input:root/{local}",
                "kind": "input",
                "parent": "analysis:root",
                "label": local,
                "sub_kind": "data",
                "status": "unknown",
            }
        )
    for local, recipe in outputs:
        identifier = f"output:root/{local}"
        nodes.append(
            {
                "id": identifier,
                "kind": "output",
                "parent": "analysis:root",
                "label": local,
                "sub_kind": "dataset",
                "recipe": recipe,
                "selected_decisions": [],
                "status": "unknown",
            }
        )
        for local_input in inputs:
            edges.append(
                {
                    "id": f"dataflow:input:root/{local_input}->{identifier}",
                    "kind": "dataflow",
                    "source": f"input:root/{local_input}",
                    "target": identifier,
                }
            )
    return project_graph(
        nodes, edges, {"analysis_name": "Pipeline", "universe_id": "baseline"}
    )


def test_projection_groups_crowded_outputs_by_recipe_family():
    projection = _synthetic_project(
        ["catalog"],
        [(f"xi_lrg{index}", "python src/compute_xi.py {output}") for index in range(6)],
    )

    groups = [n for n in projection["nodes"] if n["kind"] == "output-group"]
    assert len(groups) == 1
    assert len(groups[0]["members"]) == 6
    assert groups[0]["label"].endswith("×6")
    assert not any(node["kind"] == "output" for node in projection["nodes"])
    assert any(
        edge["kind"] == "produces" and edge["target"] == groups[0]["id"]
        for edge in projection["edges"]
    )
    assert any(
        edge["kind"] == "concludes" and edge["source"] == groups[0]["id"]
        for edge in projection["edges"]
    )


def test_projection_groups_crowded_inputs_by_family():
    projection = _synthetic_project(
        [f"cov_lrg{index}" for index in range(10)],
        [("xi", "python src/compute_xi.py {output}")],
    )

    groups = [n for n in projection["nodes"] if n["kind"] == "input-group"]
    assert len(groups) == 1
    assert len(groups[0]["members"]) == 10
    assert groups[0]["label"].endswith("×10")
    flows = [
        edge
        for edge in projection["edges"]
        if edge["kind"] == "flow" and edge["source"] == groups[0]["id"]
    ]
    assert [edge["target"] for edge in flows] == ["view:stage:root"]


def test_projection_folds_alias_inputs_into_their_canonical_source():
    nodes = [
        {"id": "analysis:root", "kind": "analysis", "parent": None,
         "label": "Pipeline", "description": None, "status": "unknown"},
        {"id": "analysis:root/child", "kind": "analysis",
         "parent": "analysis:root", "label": "Child", "description": None,
         "status": "unknown"},
        {"id": "input:root/catalog", "kind": "input", "parent": "analysis:root",
         "label": "Catalog", "sub_kind": "data", "status": "unknown"},
        {"id": "input:root/child/catalog", "kind": "input",
         "parent": "analysis:root/child", "label": "Catalog", "sub_kind": "data",
         "status": "unknown"},
        {"id": "output:root/child/xi", "kind": "output",
         "parent": "analysis:root/child", "label": "Xi", "sub_kind": "dataset",
         "recipe": "python src/xi.py", "selected_decisions": [],
         "status": "unknown"},
    ]
    edges = [
        {"id": "a", "kind": "dataflow", "source": "input:root/catalog",
         "target": "input:root/child/catalog"},
        {"id": "b", "kind": "dataflow", "source": "input:root/child/catalog",
         "target": "output:root/child/xi"},
    ]

    projection = project_graph(
        nodes, edges, {"analysis_name": "Pipeline", "universe_id": "baseline"}
    )

    inputs = [node for node in projection["nodes"] if node["kind"] == "input"]
    assert [node["id"] for node in inputs] == ["view:input:root/catalog"]
    assert any(
        edge["kind"] == "flow"
        and edge["source"] == "view:input:root/catalog"
        and edge["target"] == "view:stage:root/child"
        for edge in projection["edges"]
    )


def test_a_small_analysis_is_not_grouped(bet_repo):
    graph = build_graph(bet_repo / "astra.yaml", "bet_f_0_5")
    projection = graph["projection"]

    assert not any(
        node["kind"] in ("input-group", "output-group", "finding-group")
        for node in projection["nodes"]
    )
    assert sum(node["kind"] == "output" for node in projection["nodes"]) == 4


def test_external_analysis_and_subanalysis_focus_resolve_with_qualified_ids(tmp_path):
    project = _git_copy(FIXTURES / "external", tmp_path / "external")
    adapted = adapt_project(project / "astra.yaml", "child_a")

    child = next(
        output for output in adapted["outputs"] if output["local_id"] == "child_result"
    )
    assert child["id"] == "output:root/child/child_result"
    decision = next(
        item for item in adapted["decisions"] if item["local_id"] == "child_choice"
    )
    assert decision["selected"] == "a"

    # Opening the sub-analysis file directly resolves from the repo top and records analysis_key.
    focused = build_graph(project / "child/astra.yaml", "child_a")
    assert focused["errors"] == []
    assert focused["meta"]["analysis_key"] == "child"
    assert focused["meta"]["shadowed"] is False


def test_external_analysis_escape_is_rejected_before_loading(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "astra.yaml").write_text('spec_version: "0.1.0"\nlabel: outside\n')
    project = tmp_path / "project"
    project.mkdir()
    (project / "astra.yaml").write_text(
        'spec_version: "0.1.0"\nlabel: escape\n'
        "analyses:\n  child:\n    path: ../outside\n"
    )
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "add", "."], cwd=project, check=True)

    with pytest.raises(AdapterError):
        adapt_project(project / "astra.yaml")


def test_gap_rules_g1_through_g6_are_stable_and_g5_is_run_only(tmp_path):
    project = _git_copy(FIXTURES / "gaps", tmp_path / "gaps")
    spec = project / "astra.yaml"

    spec_only = build_graph(spec, "only_a")
    spec_gap_ids = {gap["id"] for gap in spec_only["gaps"]}
    assert {"G1", "G3", "G4", "G6"} <= spec_gap_ids
    assert "G5" not in spec_gap_ids

    g2_repo = _git_copy(FIXTURES / "g2", tmp_path / "g2")
    disconnected = build_graph(g2_repo / "astra.yaml")
    assert "G2" in {gap["id"] for gap in disconnected["gaps"]}

    artifact = project / "processed.bin"
    artifact.write_bytes(b"processed")
    manifest = project / "run-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "verification": {"status": "passed"},
                "outputs": [
                    {
                        "output_id": "processed",
                        "artifact": "processed.bin",
                        "sha256": hashlib.sha256(b"processed").hexdigest(),
                    }
                ],
            }
        )
    )
    executed = build_graph(spec, "only_a", manifest)
    executed_gap_ids = {gap["id"] for gap in executed["gaps"]}
    assert {"G5", "G7"} <= executed_gap_ids
    assert executed["trust"]["level"] == "executed-verified"
    assert _node(executed, "output:root/processed")["units"] is None
    with_units = json.loads(manifest.read_text())
    with_units["outputs"][0]["units"] = "mm^3"
    manifest.write_text(json.dumps(with_units))
    executed_with_units = build_graph(spec, "only_a", manifest)
    assert _node(executed_with_units, "output:root/processed")["units"] == "mm^3"


def test_explicit_runtime_none_with_declared_container_is_red_and_non_dismissible(
    tmp_path,
):
    project = _git_copy(BET, tmp_path / "project")
    output = project / "brain.nii.gz"
    output.write_bytes(b"brain")
    manifest = project / "run-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "execution": {"runtime": "none"},
                "verified": True,
                "outputs": [
                    {
                        "output_id": "bet_brain",
                        "artifact": "brain.nii.gz",
                        "container_image": "docker://example.invalid/fsl@sha256:deadbeef",
                    }
                ],
            }
        )
    )

    graph = build_graph(project / "astra.yaml", "bet_f_0_5", manifest)

    assert graph["trust"]["level"] == "provenance-mismatch"
    assert graph["trust"]["dismissible"] is False
    assert "did not run" in graph["trust"]["message"]


def _bet_run(project, manifest_body):
    manifest = project / "run-manifest.json"
    manifest.write_text(json.dumps(manifest_body))
    return manifest


def test_execution_without_passing_verification_stays_amber(tmp_path):
    project = _git_copy(BET, tmp_path / "project")
    (project / "brain.nii.gz").write_bytes(b"brain")
    manifest = _bet_run(
        project,
        {
            "execution": {"runtime": "apptainer"},
            "outputs": [{"output_id": "bet_brain", "artifact": "brain.nii.gz"}],
        },
    )

    graph = build_graph(project / "astra.yaml", "bet_f_0_5", manifest)

    assert graph["errors"] == []
    assert graph["trust"]["level"] == "executed-unverified"
    assert graph["trust"]["output_integrity"] == "not-run"
    assert graph["trust"]["dismissible"] is True


def test_a_stale_recorded_hash_or_size_fails_closed(tmp_path):
    project = _git_copy(BET, tmp_path / "project")
    (project / "brain.nii.gz").write_bytes(b"brain")

    stale_hash = _bet_run(
        project,
        {
            "verification": {"status": "passed"},
            "outputs": [
                {
                    "output_id": "bet_brain",
                    "artifact": "brain.nii.gz",
                    "sha256": hashlib.sha256(b"different bytes").hexdigest(),
                }
            ],
        },
    )
    graph = build_graph(project / "astra.yaml", "bet_f_0_5", stale_hash)
    assert graph["meta"] == {"valid": False}
    assert "stale hash" in graph["errors"][0]

    stale_size = _bet_run(
        project,
        {
            "verification": {"status": "passed"},
            "outputs": [
                {
                    "output_id": "bet_brain",
                    "artifact": "brain.nii.gz",
                    "size": 999_999,
                }
            ],
        },
    )
    graph = build_graph(project / "astra.yaml", "bet_f_0_5", stale_size)
    assert graph["meta"] == {"valid": False}
    assert "stale size" in graph["errors"][0]


def test_a_run_artifact_outside_the_project_is_rejected(tmp_path):
    project = _git_copy(BET, tmp_path / "project")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    manifest = _bet_run(
        project,
        {
            "verification": {"status": "passed"},
            "outputs": [{"output_id": "bet_brain", "artifact": "../secret.txt"}],
        },
    )

    graph = build_graph(project / "astra.yaml", "bet_f_0_5", manifest)

    assert graph["meta"] == {"valid": False}
    assert "escapes" in graph["errors"][0]


def test_previews_are_confined_and_cover_metric_table_report_and_figure(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    metric = project / "metric.json"
    metric.write_text('{"value": 42, "units": "mm3"}')
    table = project / "table.csv"
    table.write_text("name,value\na,1\nb,2\n")
    report = project / "report.md"
    report.write_text("# Report\n")
    figure = project / "figure.png"
    figure.write_bytes(b"\x89PNG\r\n\x1a\n")

    assert preview_artifact(metric, project, "metric")["units"] == "mm3"
    assert preview_artifact(table, project, "table")["rows"] == [["a", "1"], ["b", "2"]]
    assert preview_artifact(report, project, "report")["text"] == "# Report\n"
    assert preview_artifact(figure, project, "figure")["data_url"].startswith(
        "data:image/png;base64,"
    )

    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    with pytest.raises(PreviewError, match="escapes"):
        preview_artifact(outside, project, "report")


def test_edited_astra_01_output_surfaces_as_stale_without_failing_graph(tmp_path):
    """Locally modified bytes on disk (`bytes_state='absent'`, `kept_by=None`) mark the node stale instead of breaking the whole graph."""
    from astra import api

    project = tmp_path / "recorded"
    project.mkdir()
    (project / "astra.yaml").write_text(
        'spec_version: "0.1.0"\n'
        'label: "Recorded"\n'
        "outputs:\n"
        "  answer:\n"
        '    label: "Answer"\n'
        "    type: data\n"
        "    format: txt\n"
        "    recipe:\n"
        '      command: "echo 42 > {output}"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=project, check=True)
    subprocess.run(["git", "add", "astra.yaml"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=project, check=True)

    resolved = api.resolve(project, offline=True)
    res = resolved.results[0]
    out_file = project / res.places[0].file_path
    out_file.parent.mkdir(parents=True, exist_ok=True)
    original = b"42\n"
    out_file.write_bytes(original)
    api.write_records(
        project,
        res,
        f"sha256:{hashlib.sha256(original).hexdigest()}",
        len(original),
        api.Generation(
            commit=resolved.head,
            environment=api.Environment(iri="urn:test:env"),
            runner=api.Runner(id="lightcone-cli", version="0.6.0"),
            inputs=(),
            started="2026-12-19T00:00:00.000Z",
            finished="2026-12-19T00:00:01.000Z",
        ),
    )

    clean = build_graph(project / "astra.yaml")
    assert clean["errors"] == []
    assert clean["trust"]["level"] == "executed-unverified"
    answer_node = next(n for n in clean["nodes"] if n["id"] == "output:root/answer")
    assert answer_node["status"] == "ok"
    assert any(n["kind"] == "artifact" for n in clean["nodes"])

    # Locally edit the output file: astra.api.status reports bytes absent (hash mismatch).
    out_file.write_bytes(b"edited locally\n")
    edited = build_graph(project / "astra.yaml")
    assert edited["errors"] == [], edited["errors"]
    edited_node = next(n for n in edited["nodes"] if n["id"] == "output:root/answer")
    assert edited_node["status"] == "stale"
    assert not any(n["kind"] == "artifact" for n in edited["nodes"])
    assert "modified" in ((edited_node.get("run") or {}).get("log_excerpt") or "")
