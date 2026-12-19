# BET threshold sensitivity — worked ASTRA 0.1 example

A minimal but complete ASTRA 0.1.0 `astra.yaml` you can copy as the starting
point for your own analysis. Its repository source doubles as a regression
fixture. It records one methodological decision — FSL BET's fractional
intensity threshold — with two defensible options, in-file universes, a prior
insight, four outputs, and an artifact-backed finding.

Neurodesktop installs it as a read-only Git repository at
`/opt/neurodesktop/examples/astra-bet`. Copy it somewhere writable before
editing:

```bash
cp -r /opt/neurodesktop/examples/astra-bet ~/my-analysis
cd ~/my-analysis
astra validate
```

Double-click `astra.yaml` in the JupyterLab file browser to open it in the
ASTRA viewer, or render it from a notebook:

```python
from neurodesk_astra_view import AstraView

AstraView("astra.yaml", universe="bet_f_0_5")
```

The example is specification-only: it declares what an analysis would do and
what its decision means, and nothing in it has been executed. The viewer says
so with a grey `Not executed` (`spec-only`) badge. After materializing results
with Lightcone (`lc materialize`), the viewer automatically reads the ASTRA 0.1
provenance records under `.astra/records/` and overlays execution status and
artifact previews.

Two references are deliberately placeholders so the example validates and
renders without shipping neuroimaging data or an FSL environment:

- `data/sub-01_ses-test_T1w.nii.gz` is a tracked placeholder for an OpenNeuro
  `ds000114` T1w volume; replace it with your own data (or register an external
  input with `lc register`).
- each `recipe.command` calls `src/materialize-bet-output.sh`, a script this
  example does not ship. Write it (or replace the commands outright) before
  you execute anything; `astra validate` checks the specification, not the
  existence of the commands it names.
- for plain `sbatch` runs with `neurodesk-astra-provenance check`, declare the
  actual software pin in `tags:` (e.g. `tags: ["neurodesk:fsl/6.0.7.22"]`)
  after inspecting the tool you run. For Lightcone module execution, commit the
  exact pins in `[tool.neurodesk.lightcone]`; see
  [the native execution guide](../../../docs/architecture/astra.md).

Each output declares its ASTRA 0.1 file `format`. Put walltime on the native
allocation, not on a recipe. Run
`neurodesk-lc-materialize bet_brain#bet_f_0_5` after preparing and committing
`pyproject.toml`, `uv.lock`, and `.python-version` with `lc init`. Plain
`sbatch` execution remains available.

Before running your copy, remove the illustrative `findings:` entry. It
demonstrates the schema and is not an observation from your data. Add findings
after inspecting the artifacts from your run. Preserve observations when
extending an actual prior analysis.

## Script interfaces and small outputs

Draft the recipes before execution and implement their positional interfaces
under `src/`, using names such as `analysis_01_bet.sh`. Update the example's
recipe commands to match. A dispatch argument can select the artifact without
requiring a separate script for each output:

```bash
bash src/analysis_02_qc.sh <artifact_id> <input> <threshold> <output>
```

Each output's recipe must name the invocation that produces it. When several
invocations are shorter than scheduling latency and use the same resources,
run those resolved recipe commands together in one Slurm allocation. Use an
array when independent scheduling, retries, or useful parallelism justify it.
Have a validation step that already computes mask volume write the metric
artifact rather than adding a job to compute it again.

Create `logs/` from the project root before submitting jobs. Match requests to
the selected partition and follow `/opt/AGENTS.md` for dependency submission,
pending-job diagnosis, and completion checks.
