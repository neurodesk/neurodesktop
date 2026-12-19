---
title: ASTRA integration
description: The astra/lc command-line tools, Lightcone agent skills and hooks
  for the bundled coding agents, and the read-only provenance viewer
parent: ../architecture.md
status: current
last-reviewed: "2026-12-19"
---

# ASTRA integration

Part of [Architecture](../architecture.md). The assessment and design record
behind this integration is
[ASTRA and Lightcone integration](../designs/astra-lightcone-integration.md);
focused tests are listed in
[Testing](../testing.md#focused-tests-by-area).

## ASTRA and Lightcone command-line tools

The [shared-environment investigation](../designs/image-packaging-and-lightcone.md)
records the dependency comparison and validation needed to retire Lightcone's
isolated environment.

`astra` on the image `PATH` comes from the `astra-tools==0.3.0` (`astra-spec==0.1.0`)
install in the conda environment — the same one the viewer imports. The isolated
Lightcone tool environment receives the exact same ASTRA pins, but does not
expose a second `astra` entry point on the image `PATH`, so its schema cannot
drift from the viewer. The build asserts that exactly `/opt/conda/bin/astra`
answers there.

`lc` (`lightcone-cli==0.6.0`) is installed as an isolated `uv` tool under
`/opt/uv/tools/lightcone-cli` with its console scripts placed in the private
`/opt/uv/bin` directory, and only `/usr/local/bin/lc` is symlinked onto `PATH`.
Keeping its console scripts out of `/usr/local/bin` prevents Lightcone's bundled
`git-annex` wheel shims (pinned via `LIGHTCONE_GIT_ANNEX_VERSION`) from shadowing
apt's `/usr/bin/git-annex` for DataLad, neurocommand, and user shells. The image
build selects `/opt/conda/bin/python` explicitly and disables uv-managed Python
downloads, so changes to uv's default Python release cannot change the Lightcone
interpreter.

Lightcone 0.6.0 runs ASTRA 0.1 analyses natively with compute allocation and
pinned-checkout materialization, writing ASTRA 0.1 provenance records under
`.astra/records/` (RO-Crate generation and `[project].license` gating were
removed upstream in 0.6.0). The image verifies the source archive SHA-256 and
pins ASTRA and `git-annex` without changing upstream dependency declarations. A
separate source-anchored adapter (`config/lightcone/patch_modules.py`) enables
only the explicit external-module profile described below. The image also places
default compute connection material in `/tmp/neurodesk-lightcone-<uid>`, with
mode 0700. The image's group-writable home cannot satisfy upstream's ancestor
checks. Those ownership, symlink, and permission checks remain intact. A user
compute catalog can still set `connection_root`; remote Slurm workers require a
shared path that satisfies the same checks. The default state is local to the
container and is discarded when the container is recreated.

## Recording what ran

`astra validate` checks an ASTRA 0.1 specification against the schema, Git
repository layout, and input tracking rules. It does not require software version
tags for plain `sbatch` scripts, so an agent can omit or misstate a tool version
while `astra validate` passes cleanly.

`/usr/local/bin/neurodesk-astra-provenance` closes that gap for plain `sbatch`
runs, and [the analysis contract](../../config/agents/AGENTS.md) distinguishes
the two paths:

- **Plain `sbatch` runs:** `publish` performs the atomic temporary-to-final
  rename and writes a `<output>.prov.json` sidecar holding the resolved binary
  path, observed version output, `LOADEDMODULES`, container image, script
  digest, hostname, and Slurm job ID. `check` resolves the ASTRA 0.1 analysis
  (via `astra.api.resolve()`, falling back to YAML walking for legacy 0.0.x or
  non-git specs) and compares each executable output's software declaration in
  `tags:` (for example `tags: ["neurodesk:fsl/6.0.7.22"]`), legacy `container:`,
  or `[tool.neurodesk.lightcone].modules` against the sidecars. Version tokens
  are compared whole, so `2.5.1` does not satisfy `12.5.10`.
- **Lightcone runs:** do not run `neurodesk-astra-provenance publish` inside a
  Lightcone recipe. Lightcone 0.6 collects only the declared result file and its
  ASTRA record (`Task.owns()`), discarding any sidecar written beside the
  result. Under Lightcone, `.astra/records/` plus the committed
  `[tool.neurodesk.lightcone]` module profile (hashed into the environment IRI)
  form the execution record.

## Executing an analysis with `lc`

Lightcone 0.6 materializes ASTRA 0.1 result IDs (`OUTPUT#UNIVERSE`,
`STAGE.OUTPUT#UNIVERSE`, or `OUTPUT` for every universe), including declared
sub-analyses.

The default Neurodesktop flow is one plain `sbatch` script per analysis step
with `module load` pinning each tool. It produces no ASTRA execution record, so
the viewer reads `spec-only` — see [the trust ladder](#astra-provenance-viewer)
— and that is the honest reading, not a defect.

`neurodesk lightcone materialize` (`neurodesk-lc-materialize`) is the optional
Lightcone 0.6 module path. Run it from the project root, outside an existing
allocation. It uses native `lc compute launch`, waits for readiness, runs
`lc materialize`, and releases only the full cluster ID allocated by this
invocation. It does not retry an ambiguous submission. After an interrupted
submission, inspect `lc compute status` before submitting again.

Prepare the repository explicitly with `git init` and `lc init`. Configure your
Git identity, track inputs with `git add`, supply the scientific scripts, and
commit the project. Each output requires `format`, such as `nii.gz`. Put
walltime on the allocation, not `recipe.resources.time_limit`. The helper
refuses a dirty project, uncommitted module profile, or competing legacy
`status.json`, `manifest.json`, `run-manifest.json`, or `ro-crate-metadata.json`
evidence.

```toml
[tool.neurodesk.lightcone]
execution = "modules"
modules = ["fsl/6.0.7.22"]
```

```bash
neurodesk lightcone materialize --cpus 2 --memory 8 --time 2h bet_brain#bet_f_0_5
```

The installed `/opt/neurodesktop/lightcone-compute.yaml` offers one native Slurm
node with two CPUs, 8 GiB, partition `neurodesktop`, and the isolated Lightcone
Python. It disables local fallback. This is a requested resource shape, not a
capacity probe. A smaller container or host cluster needs a suitable user
`~/.lightcone/compute.yaml` or explicit `LC_COMPUTE_CONFIG`. Inspect the catalog
with `lc compute resources --json` and `lc compute launch --dry-run --json`.
Driver and workers need the same project, interpreter, and connection root.

The adapter reloads the committed exact module pins on each worker. It includes
the ordered pins and a digest of the engine's Python version and installed
Lightcone sources, including the adapter, in `env_version` (hashed into the
ASTRA record's environment IRI). Changing a module pin or upgrading the image's
adapted Lightcone engine marks existing module results `behind` (not `stale`),
and `--refresh` remakes them. Module recipes intentionally use the upstream open
backend (`mechanism: none`, `fs: open`). Per-task HOME, scratch, and GPU masks
remain in effect, and inherited Bash initialization cannot override the loaded
environment. Because Neurodesk's Apptainer wrappers bind `$TMPDIR` onto `/tmp`
and tool containers can ship a restrictive `/home/jovyan` directory owned by a
different UID, the adapter maps `APPTAINER_HOME` and `SINGULARITY_HOME` from the
per-task home onto the user's real `$HOME` path (`tmp_home:real_home`, keeping
real dotfiles hidden), also self-binds per-task homes located outside `/tmp`
(for example HPC job-local scratch), sets `TMP`, `TEMP`, and `TEMPDIR` to the
per-task `TMPDIR`, drops bare `/tmp` entries from the inherited bind path
(following Apptainer's `APPTAINER_BINDPATH` over `SINGULARITY_BINDPATH`
precedence), and binds the resolved staged checkout (read-write) plus each
declared input's link and target (read-only, collapsing annexed inputs under
`<gitdir>/annex/objects` to one directory bind) into both `APPTAINER_BINDPATH`
and `SINGULARITY_BINDPATH`. Because `tmp_home` replaces `$HOME` inside tool
containers, inherited home-relative variables such as `APPTAINERENV_SUBJECTS_DIR`
resolve inside the ephemeral per-task home unless a recipe sets them explicitly
within the staged output directory. This is neither filesystem
isolation nor cryptographic verification of CVMFS packages. Unprofiled projects
retain upstream sandbox behavior. Module profiles cannot also declare
`[tool.lightcone.image]`.

Module run records make `datalad rerun` use the image-owned Lightcone interpreter
and check its engine digest before executing the worker. Keep the original
Neurodesktop image available for reruns. A missing interpreter or adapter, or a
different engine digest, fails with a request to use that image. Ordinary
unprofiled projects retain upstream's pinned
`uv run --no-project --with 'lightcone-cli==0.6.0'` engine reconstruction, which
requires network access to resolve upstream `lightcone-cli`.

For ordinary uv projects, use `lc compute launch`, `lc run CLUSTER -- COMMAND`,
`lc materialize CLUSTER TARGET`, and `lc compute down CLUSTER` directly.
`lc materialize --check TARGET` is the freshness gate. `lc status --json` is a
read-only report whose successful exit does not mean outputs are current. Never
run `uv tool install lightcone-cli` into `~/.local/bin`, as an unpatched user
install shadows the image's module-patched `/usr/local/bin/lc`.

## Lightcone agent skills

A commit-pinned checkout of the Lightcone Research agent marketplace is stored
at `/opt/neurodesktop/agent-skills`. The self-contained `lightcone` plugin
provides `astra`, `lightcone`, `upgrade`, and `feedback`; all three bundled
coding agents get the same four skills without a first-run marketplace download.

Before Codex and Claude register the plugin (both copy plugin files into their
own caches), `config/agents/patch_agent_skills.py` adapts the plugin with exact
anchors:

- replaces `uvx astra-tools@0.3.0` and `command -v uvx` checks in hooks and
  skills with the image-owned `/opt/conda/bin/astra`, so validation and session
  orientation work offline and never pick up a shadowed project `.venv` binary;
- replaces `uv run --script ... upgrade.py` with `/opt/conda/bin/python` (which
  already carries `astra-tools` and `PyYAML`) so legacy 0.0.x project upgrades
  run offline; and
- disables automatic `uv tool install lightcone-cli` remedies in
  `lightcone-session-start.sh` and skill docs so agents never shadow the
  module-patched `/usr/local/bin/lc`.

| Agent | Mechanism | Hooks |
| --- | --- | --- |
| Codex | `codex plugin add lightcone@lightcone-research` | plugin installed (hooks require Codex hook trust / activation) |
| Claude Code | `claude plugin install lightcone@lightcone-research` | yes |
| OpenCode | skills copied to `~/.config/opencode/skills`; local adapter in `~/.config/opencode/plugins` | yes |

The `lightcone` plugin already bundles `astra`, so the standalone `astra` plugin
is not installed alongside it. That avoids registering the same skill and hooks
twice.

For existing persistent homes seeded by older images that carried the retired
`reproduction@lightcone-research` plugin, `restore_home_defaults.sh` invokes
`config/agents/migrate_lightcone_plugins.py` to migrate Claude and Codex plugin
entries to `lightcone@lightcone-research` (preserving enabled/disabled choices
and surrounding config), refresh stale OpenCode `lightcone-hooks.js` adapters
that still point at `plugins/reproduction`, drop retired cache directories, and
remove the retired `reproduce`, `assess-reproducibility`, and
`figure-comparison` OpenCode skill folders while preserving user-added skills,
plugins, and symlinks.

OpenCode does not consume the marketplace's Claude/Codex hook manifest. The
image therefore installs
[`opencode_lightcone_hooks.js`](../../config/agents/opencode_lightcone_hooks.js)
as a native OpenCode 2 plugin. It executes the hook scripts from the pinned
`lightcone` checkout: both `astra-session-start.sh` and
`lightcone-session-start.sh` are added to the system prompt through the session
`context` hook, while `validate-on-save.sh` runs on `write`, `edit`, `patch`,
and `apply_patch` completions through `execute.after` (90 s timeout). Hook
failures stay non-blocking, matching the upstream informational hooks.

## ASTRA provenance viewer

The image installs the in-repo `extensions/astra-viewer` wheel as
`neurodesk_astra_view`. Its public seam is deliberately small:

```python
from neurodesk_astra_view import AstraView, build_graph

AstraView(
    "astra.yaml",
    universe="bet_f_0_5",          # optional in-file universe ID ("" for spec-only)
    run=None,                      # optional legacy manifest; .astra/records/ loads automatically
    mode="flow",                   # flow, decisions, or evidence
)
```

`adapter.py` is the only viewer module coupled to `astra-spec==0.1.0` and
`astra-tools==0.3.0`. It uses `astra.api.validate()`, `astra.api.resolve()`, and
`astra.api.status()` (all with `offline=True`):

- **Real ASTRA 0.1 repositories:** validates, resolves, and reads `.astra/records/`
  status directly at the repository top. Opening a declared sub-analysis
  `astra.yaml` resolves from the repository top and records `meta.analysis_key`
  rather than shadowing it as a standalone root.
- **Standalone drafts (`*.astra.yaml` or directories outside an ASTRA repo):**
  stages an isolated temporary Git shadow (clean `GIT_*` environment, YAML
  specs and confined input placeholders only, never copying `.gitattributes` or
  following symlinks), maps diagnostics back to the real filename, skips
  `status()`, and badges the graph honestly as
  `Standalone draft (not in a repository)`.
- **Pre-0.1 (`version:`) specs:** renders an invalid-graph error directing the
  user to the `upgrade` skill.

The drawn picture is a *presentation projection* of that semantic graph,
derived by `projection.py` and ranked by `layout.py`, with a self-contained SVG
frontend (`static/index.js`) and no runtime network path.

Without execution records, the graph is grey `spec-only` (`Not executed`).
When `.astra/records/` contains records for the selected universe, the viewer
loads them automatically without a `run=` argument, verifies artifact
confinement and SHA-256/size on disk, distinguishes unfetched annex/LFS
stand-ins (`kept_by` set, no preview) from modified or deleted bytes (`kept_by`
absent — failing closed on stale hashes and marking deleted bytes `stale`), and
displays amber `Executed, unverified` (never synthesizing green). Saved
`lc status --json` snapshots are rejected as standalone evidence. Explicit
`run=` arguments remain supported for legacy Lightcone 0.5 archives and generic
`run-manifest.json` files.

`tests/fixtures/astra-bet` is the source for the shipped worked ASTRA 0.1
example, installed as a deterministic read-only Git repository at
`/opt/neurodesktop/examples/astra-bet` (with system `safe.directory` configured
so `jovyan` can run `astra validate` directly on it). It is specification-only,
so it renders grey; users copy it out as a starting point for their own
analysis.

## File-browser viewer

Double-clicking an `astra.yaml` (or `*.astra.yaml`) in the JupyterLab file
browser renders the same viewer without a kernel, the way NIfTI volumes open
in NiiVue. The `neurodesk_astra_view.serverext` Jupyter server extension
answers `GET <Jupyter Server base URL>/neurodesk-astra-view/graph?spec=…[&universe_id=…][&run=…]`
by running `build_graph()` off the Tornado event loop in an executor — request
paths are workspace-relative and rejected with a 404 before any read when
absolute, traversing, or resolving outside the server root, and `universe_id`
is validated against ASTRA's identifier pattern — and serves the anywidget's
own frontend at `/neurodesk-astra-view/asset/(esm|css)`.

On initial open, the `neurodesk-launcher:astra-viewer` plugin makes a single
request for the spec: the server returns the default first in-file universe's
graph along with `meta.universes` so the universe picker populates without a
second round trip or a legacy `universes/` directory probe. Subsequent switches,
saves, and `Refresh` clicks pass `universe_id=` (or `universe_id=` empty for
`(spec only)`), keeping the selected universe intact. Legacy run-evidence
filenames (`run-manifest.json`, `manifest.json`, `status.json`,
`ro-crate-metadata.json`) are still discovered beside the spec when no native
`.astra/records/` exist.
