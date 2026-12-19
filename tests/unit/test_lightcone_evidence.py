"""Execution-evidence contracts for ASTRA 0.1 native records and legacy Lightcone manifests."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from testlib import repo_path

pytest.importorskip("astra.api")
sys.path.insert(0, str(repo_path("extensions/astra-viewer")))
from astra import api  # noqa: E402
from neurodesk_astra_view.graph import build_graph  # noqa: E402
from neurodesk_astra_view.manifest import RunManifestError, load_run  # noqa: E402

LEGACY_FIXTURE = repo_path("tests/fixtures/lightcone-0.5")


def _git(root, *args):
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def astra01_project(tmp_path):
    """A minimal real ASTRA 0.1.0 git project with two universes and two outputs."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "data").mkdir()
    (root / "data/seed.txt").write_text("seed\n", encoding="utf-8")
    (root / "astra.yaml").write_text(
        """spec_version: "0.1.0"
label: Lightcone 0.6 evidence fixture
inputs:
  seed:
    path: data/seed.txt
decisions:
  mode:
    label: Mode
    options:
      fast: {label: Fast}
      slow: {label: Slow}
outputs:
  answer:
    type: data
    format: txt
    inputs: [seed]
    decisions: [mode]
    recipe:
      command: "echo 42 {inputs.seed} {decisions.mode} > {output}"
  pending:
    type: data
    format: txt
    inputs: [seed]
    decisions: [mode]
    recipe:
      command: "echo pending {inputs.seed} {decisions.mode} > {output}"
universes:
  baseline:
    decisions:
      mode: fast
  alternative:
    decisions:
      mode: slow
""",
        encoding="utf-8",
    )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "initial",
    )
    return root


def _record_answer(root, *, universe="baseline", payload=b"42\n"):
    resolved = api.resolve(root, offline=True)
    res = next(r for r in resolved.results if r.id == f"answer#{universe}")
    out_file = root / res.places[0].file_path
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_bytes(payload)
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    seed_bytes = (root / "data/seed.txt").read_bytes()
    seed_digest = "sha256:" + hashlib.sha256(seed_bytes).hexdigest()
    api.write_records(
        root,
        res,
        digest,
        len(payload),
        api.Generation(
            commit=resolved.head,
            environment=api.Environment(iri="urn:lightcone:env:sha256:" + "0" * 64),
            runner=api.Runner(id="lightcone-cli", version="0.6.0"),
            inputs=(api.RecordedInput("seed", seed_digest, len(seed_bytes)),),
            started="2026-12-18T10:00:00.000Z",
            finished="2026-12-18T10:00:01.000Z",
        ),
    )
    return out_file


def test_native_astra01_records_load_automatically_with_amber_trust(astra01_project):
    # Before any record exists, the graph is spec-only.
    before = build_graph(astra01_project / "astra.yaml", "baseline")
    assert not before["errors"]
    assert before["trust"]["level"] == "spec-only"

    out_file = _record_answer(astra01_project)

    # With `.astra/records/` present, no explicit run= argument is needed.
    after = build_graph(astra01_project / "astra.yaml", "baseline")
    assert not after["errors"]
    assert after["meta"]["run_source"] == "astra-0.1"
    assert after["trust"]["level"] == "executed-unverified"
    assert after["trust"]["output_integrity"] == "not-run"
    outputs = {
        node["id"].removeprefix("output:root/"): node
        for node in after["nodes"]
        if node["kind"] == "output"
    }
    assert outputs["answer"]["status"] == "ok"
    assert outputs["answer"]["published"] is True
    assert outputs["answer"]["artifact"]["path"] == str(
        out_file.relative_to(astra01_project)
    )
    assert outputs["pending"]["status"] == "not_run"

    # An unmaterialized other universe stays grey spec-only.
    alt = build_graph(astra01_project / "astra.yaml", "alternative")
    assert not alt["errors"]
    assert alt["trust"]["level"] == "spec-only"


def test_native_astra01_modified_and_deleted_bytes_surface_as_stale(
    astra01_project,
):
    out_file = _record_answer(astra01_project)

    # Locally modifying recorded bytes on disk must surface as stale with no preview
    # (never "ok", never "unfetched", and never breaking the whole graph).
    out_file.write_text("tampered\n", encoding="utf-8")
    tampered = build_graph(astra01_project / "astra.yaml", "baseline")
    assert not tampered["errors"]
    tampered_answer = next(
        n for n in tampered["nodes"] if n["id"] == "output:root/answer"
    )
    assert tampered_answer["status"] == "stale"
    assert tampered_answer["published"] is False
    assert "modified" in (tampered_answer["run"].get("log_excerpt") or "")

    # Deleting bytes with no annex/LFS stand-in (`kept_by=None`) must mark stale, not unfetched.
    out_file.unlink()
    deleted = build_graph(astra01_project / "astra.yaml", "baseline")
    assert not deleted["errors"]
    answer = next(n for n in deleted["nodes"] if n["id"] == "output:root/answer")
    assert answer["status"] == "stale"
    assert answer["published"] is False
    assert "absent on disk" in (answer["run"].get("log_excerpt") or "")


def test_native_astra01_stale_input_propagates_stale_status(astra01_project):
    _record_answer(astra01_project)
    (astra01_project / "data/seed.txt").write_text("changed\n", encoding="utf-8")
    _git(astra01_project, "add", "data/seed.txt")
    _git(
        astra01_project,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "update seed",
    )

    result = build_graph(astra01_project / "astra.yaml", "baseline")
    assert not result["errors"]
    answer = next(n for n in result["nodes"] if n["id"] == "output:root/answer")
    assert answer["status"] == "stale"
    assert result["trust"]["level"] == "executed-unverified"


def test_saved_lc06_status_snapshot_is_rejected_as_standalone_evidence(astra01_project):
    snapshot = astra01_project / "status.json"
    snapshot.write_text(
        json.dumps(
            {
                "environment": "sha256:" + "0" * 64,
                "online": False,
                "results": [
                    {
                        "result": "answer#baseline",
                        "state": "ok",
                        "why": None,
                        "unfetched": False,
                        "remotes": [],
                        "astra": {"state": "unchanged"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RunManifestError, match="lc status --json"):
        load_run(snapshot, project_root=astra01_project, universe_id="baseline")


def test_legacy_lightcone_05_crate_and_status_still_verify_hashes(tmp_path):
    """Existing Lightcone 0.5 manifest/crate archives retain fail-closed verification."""
    root = tmp_path / "legacy"
    shutil.copytree(LEGACY_FIXTURE / "project", root)
    crate = root / "ro-crate-metadata.json"

    overlay = load_run(crate, project_root=root, universe_id="baseline")
    record = overlay["records"]["answer"]
    assert Path(record["artifact_path"]).read_bytes() == b"42\n"
    assert record["hermeticity"]["fs"] == "declared"

    (root / "results/baseline/answer.txt").write_text("tampered")
    with pytest.raises(RunManifestError, match="stale hash"):
        load_run(crate, project_root=root, universe_id="baseline")
