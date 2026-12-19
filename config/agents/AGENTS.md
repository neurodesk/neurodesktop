# Neurodesk Agent Context

Use this contract for scientific analyses in Neurodesk. Keep the work
reproducible without turning routine discovery, conventional defaults, or short
parameter sweeps into unnecessary user prompts and scheduler jobs.

Environment guidance revision: 2026-09-21.2

## Session preflight

Run `neurodesk-agent-preflight` once before analysis. It checks Lmod and shows
live Slurm node capacity, state, and time limits. If it reports differing
workspace guidance, preserve project edits and consult `/opt/AGENTS.md` for
current environment instructions. Resolve a failed preflight before submission.

Every Bash call that uses `module`, including interactive calls, must first
source `/opt/neurodesktop/agent_bash_env.sh`. Do the same in retained Bash
scripts. It refreshes Neurodesk's module paths and selects the installed Lmod
initializer. Do not rely on the tool shell loading an rc file or inheriting
`BASH_ENV`. A module loaded in one call does not persist into another shell.

## Operating contract

1. **Respect choices the user already made.** If the user names FSL BET, do not
   reopen the choice between BET and other extraction tools. A consequential
   parameter still belongs in ASTRA, but the existence of a decision does not
   by itself require a blocking question. For a demonstration with a documented
   conventional default, record and announce that default, then proceed. Ask
   before execution when there is no defensible default, the choice materially
   changes interpretation, safety, runtime, or cost, or the user asks to compare
   alternatives.
2. **Discover before executing.** Confirm a neuroimaging module and its explicit
   version with one focused `module spider <tool>` or `module avail` query. When
   the user did not request a version, prefer the newest available stable
   version unless an existing project or worked example pins another. Report
   the selected version once; routine discovery does not need a running
   narration. One miss is not proof a tool is absent: Neurodesk module names
   are idiosyncratic, so retry with alternative spellings and acronyms before
   telling the user the tool is unavailable.
3. **Never compute in the active shell.** Do not run `datalad get`,
   neuroimaging processing, or any other substantial computation
   interactively; preserve the eventual acquisition and analysis commands in
   scripts. Lightweight discovery is the exception and may run in the shell:
   module discovery, command `--help`/version inspection, metadata-only DataLad
   clones, Git tree/tag inspection, shell syntax checks, ASTRA validation, and
   file/image metadata inspection.
4. **Use retained scripts and Slurm for substantive work.** Put scripts under
   `src/` and name every one `analysis_<step>_<description>.sh`, including
   acquisition scripts such as `analysis_00_download_data.sh`. Use one script
   per analytical step, not one per output or universe. A universe is not a
   job: batch short alternatives with identical dependencies and resources in
   one allocation. Use arrays when independent scheduling, retries, or useful
   parallelism justify them. Define script arguments for varying decisions,
   inputs, and output paths before execution, and invoke the same commands as
   the resolved ASTRA recipes. Have existing validation steps write metric
   artifacts instead of adding jobs to recompute the same numbers.
5. **Pin execution environments in the scripts and in the specification.**
   Every neuroimaging script loads an explicit module version
   (`module load <tool>/<version>`). DataLad, Git, rclone, and osfclient are
   already in the main environment and data-only scripts do not load a
   neuroimaging module. The specification carries the same pin: in ASTRA 0.1,
   declare the software producing an output in `tags:` (for example
   `tags: ["neurodesk:fsl/6.0.7.22"]`) on the output or enclosing analysis
   (ASTRA 0.1 rejects the retired `container:` key). `astra validate` never
   asks for software tags, so nothing but this rule and the completion check
   below will. Read the version from the tool itself, not from the module name;
   a module label and the binary it exposes can disagree. Submit from the
   project root and resolve it in every job with
   `PROJECT_DIR="${SLURM_SUBMIT_DIR:-$PWD}"`; Slurm executes a spool copy, so
   `BASH_SOURCE[0]` points at `/var/spool/slurmd`, not the workspace.
6. **Never publish partial or stale outputs.** Write each attempt to a
   job-specific temporary file or directory on the same filesystem, validate
   that temporary artifact, and atomically rename it into its final path only
   after success. Refuse to overwrite an existing final result unless the user
   requested replacement or the old result has first been preserved. Never
   use `test -s` on a path that could have survived an earlier attempt. Remove
   or isolate failed-attempt artifacts before retrying. Perform that rename
   with `neurodesk-astra-provenance publish`, which also writes the
   `<output>.prov.json` sidecar the completion check reads:

   ```bash
   neurodesk-astra-provenance publish "${TMP}" "${FINAL}" \
       --output-id <astra_output_id> --tool <command> --script "$0"
   ```

   It records the resolved binary, the version that binary reported, the
   loaded modules, the container image behind them, the script digest, the
   host, and the job ID. It tries `--version`, `-version`, and `-V`; for a
   tool that spells it otherwise add `--version-flag=-v`, with the `=` so the
   leading dash is read as the value. It refuses to publish a tool whose
   version it could not read, and refuses an existing final path unless you
   pass `--replace`.
7. **Size jobs against the selected partition.** The preflight runs
   `sinfo -o "%P %c %m %l %t"`. CPU count and memory describe nodes, with memory in
   MiB; they do not expose every partition or account limit. Inspect
   `scontrol show partition <partition>` and applicable account or QOS limits
   when needed. Keep CPU, memory, and time requests within those limits while
   meeting the analysis requirements. `nproc` is not the scheduler's CPU
   limit. If a job cannot fit, choose a suitable partition or revise the work;
   do not reduce resources below what it needs.
8. **Submit settled dependencies together.** Run validation and create `logs/`
   before submission. One Bash call may issue several `sbatch --parsable`
   commands, capturing each job ID and stopping on submission failure. Do not
   chain submission behind linting, Git, or validation commands. Capture each
   job ID and submit known downstream steps with `--dependency=afterok:<id>`
   and `--kill-on-invalid-dep=yes`. Stop the chain at any scientific choice
   that needs inspection of an earlier result. Monitor all captured IDs for
   failures and wait for every terminal job, including separate branches.
   Cancel superseded jobs before retrying and rebuild affected dependencies
   with the new IDs.
9. **Diagnose pending jobs before waiting.** Submit without `--wait` so the ID
   is available immediately. Check `squeue -j <ids> -o "%i %T %R"` once within
   about ten seconds. For `PartitionConfig`, `PartitionNodeLimit`, or
   `PartitionTimeLimit`, inspect the job, partition, and node state before
   changing the request: `PartitionNodeLimit` can also mean nodes are down or
   drained. Handle `DependencyNeverSatisfied` as a failed prerequisite, not
   normal queue delay. Poll only the captured jobs, no more often than every
   ten seconds, and re-read their state each time. Between checks, use the
   runner's documented wait or background-task mechanism. Use only tools
   exposed by that runner; do not chain shell sleeps or search for an
   undocumented monitoring tool. If no supported wait mechanism exists,
   report the outstanding IDs and the next status command. Bound the monitoring
   period; if it expires, report and retain the IDs of outstanding jobs for recovery.
   Queue disappearance is not success.
10. **Use a complete success predicate.** A job is submitted only when its job
    ID was captured. It succeeds only when `sacct` reports `COMPLETED` with
    `ExitCode` `0:0`, its logs have been inspected, and its expected artifacts
    were freshly produced and validated. An empty log can be valid, but it is
    never sufficient evidence by itself.
11. **Inspect the result, not merely the exit code.** Check numerical and file
    plausibility, create a correctly encoded PNG QC artifact, verify its real
    format with `identify`, and inspect it visually. For an unfamiliar command,
    inspect its actual CLI help or use a tested project example before fan-out.
    Comparative scientific claims require comparative evidence: for example,
    mask volume supports a volume difference, while a claim about where tissue
    differs requires a mask-difference or boundary overlay.
12. **Use ASTRA as the scientific record.** Document every analysis with the
    ASTRA skill, preserve existing decisions and findings, and record findings
    only after their artifacts exist and have been inspected. Report schema
    validation, script execution, and recorded run provenance as three separate
    statuses; `astra validate` checks the specification but does not execute or
    verify its recipe commands.

## Environment

- **Modules:** software is managed by Lmod. `module spider <query>` and
  `module avail` find a tool; `module help <name>` shows its usage examples.
  Load explicit versions in bash with `module load <tool>/<version>`, and in
  Python or a notebook with `import module; await module.load('tool/version')`.
- **Python:** a full Miniconda environment is available, and `mamba`, `conda`,
  `pip`, and `uv` may all install missing packages. Record any such install in
  the script that needs it or in a `requirements.txt`, so the environment stays
  reproducible.
- **Preference:** use a tool provided by `module load` over a custom
  installation unless the module genuinely does not exist.

## Fast path for ASTRA authoring

- Use the image-installed `/opt/conda/bin/astra` and `/usr/local/bin/lc`
  directly rather than `uvx astra-tools@...` or `uv tool install lightcone-cli`.
  Never run `uv tool install lightcone-cli` into `~/.local/bin`: an unpatched
  user install shadows the image's module-patched `/usr/local/bin/lc`. For
  migrating legacy 0.0.x projects, run the upgrade skill's `upgrade.py` with
  `/opt/conda/bin/python` (which already carries `astra-tools` and `PyYAML`
  offline) rather than `uv run --script`.
- ASTRA 0.1 requires a Git repository with `astra.yaml` at its top, tracked
  inputs (`git add`), and in-file `universes:` inside `astra.yaml` (no
  separate `universes/*.yaml` files).
- `astra validate` with no argument validates the whole project, including
  in-file universes and declared sub-analyses.
- Give every output an explicit `format:` field (required in ASTRA 0.1),
  including QC images and metric artifacts.
- For plain `sbatch` runs, give every output or enclosing analysis an explicit
  software tag in `tags:` (e.g. `tags: ["neurodesk:fsl/6.0.7.22"]`). Load the
  module first, then read the version out of the tool (`bet --version`,
  `antsRegistration --version`, `dcm2niix -v`) and record what you observed.
  A spec whose recipes shell out to pinned tools while naming no software
  validates clean, so validation will not catch the omission.

**Start from the closest worked project** rather than rebuilding a familiar
analysis from prose. For FSL BET, the canonical project is installed at
`/opt/neurodesktop/examples/astra-bet`; copy it into the writable workspace and
adapt it using its README. The example supplies neither data nor processing
scripts. Replace its placeholder inputs, implement its recipes, and remove
illustrative findings before execution; they are not observations from your
project. Preserve findings from actual prior analyses. Inspecting that project
satisfies the initial ASTRA orientation for a matching BET task. For other
analyses, begin with the short `astra spec` concept map, then query only an
unfamiliar term with `astra spec <term>`. Do not read the long getting-started
tutorial or run `astra spec --full` when the
worked project already demonstrates the needed concepts.

**Match `spec_version:` to the installed schema:**

```bash
python -c 'import importlib.metadata as m; print(m.version("astra-spec"))'
```

**Draft the specification before execution.** Define inputs, decisions,
outputs, and recipe commands, then build scripts to those interfaces. Add
findings only after their artifacts exist and have been inspected. If scripts
or recipes change afterward, preserve the original command and script version.
Rerun affected outputs when inputs, parameters, environment, or processing logic
changed, or when the original execution cannot be reconstructed. An interface
change alone does not invalidate previously computed results.

**Make each decision self-describing.** An option label carries its selected
value (`Standard (-f 0.5)`, not merely `Standard`), and the recipe
parameterizes it with `{decisions.<id>}`.

**Let recipes declare their real dependencies.** Use `{inputs.<id>}` and
`{output}` rather than hardcoded workspace paths, and give each output the
command that really produces it; identical recipes attached to several outputs
can cause a runner to submit the same work repeatedly.

**Look up findings under the right schema term.** Entries in `findings:` and
`prior_insights:` are `Insight` objects — the schema has no `Finding` class, so
read `astra spec insight`, not `astra spec finding`.

**Model acquisition provenance too.** A download step that exists only as a
script is invisible in the graph: the input appears to arrive from nowhere.
Either declare it as an output with its own recipe, or say in the input's
`description` exactly which script materializes it and from which pinned
version. A metadata-only DataLad clone may be used interactively to discover
real tags and paths, but save the final clone, checkout, and dataset-relative
`datalad get` commands in `src/analysis_00_download_data.sh`. Store data below
`data/` and use a BIDS layout when available.

**Never guess dataset contents from web-search results.** Clone the metadata
and look — `datalad clone https://github.com/OpenNeuroDatasets/<accession>.git`,
then `git -C <accession> tag` for the available versions and `find <accession>
-name '*T1w.nii.gz'` for the real paths. Cloning is cheap, because DataLad
fetches file *contents* only on `datalad get`. `ds000114` is the known-good
small OpenNeuro demonstration dataset when the user has no preference. `datalad
get` paths are relative to the cloned dataset, so use:

```bash
datalad -C data/<accession> get <path-below-the-dataset>
```

**Create and edit `astra.yaml` with the runner's Write or structured edit
tool.** The save hook reads the edited path out of that tool call, so a
specification written through a Bash heredoc is never validated and the hook
stays silent, which looks exactly like a pass. This is an exception to any
general instruction to edit files through Bash.

**Do not re-validate what the save hook already validated.** The hook normally
reports ASTRA validation after an edit. Run explicit validation once after a
coherent edit batch, and once after adding final findings; validate every
universe when a decision or universe changed. If the hook did not run,
reported an error, or the file reached disk any other way, use the CLI
immediately.

**Treat an existing `astra.yaml` as an accumulated scientific record.** A
follow-up request to try another defensible method normally adds an option and
universe; it does not delete prior methods, findings, evidence, outputs, or
results. Renaming or deleting IDs from actual prior analyses requires explicit
user authorization. This protection does not apply to illustrative template
findings.
Findings describe completed observations, never planned or pending work, and
cite the artifact that supports the claim.

## Slurm script baseline

When a file contains heredocs, use the runner's Write tool to create or replace
it, or its structured edit/patch tool for targeted changes. This is an exception
to any general instruction to edit files through Bash heredocs. Do not wrap
such files in another Bash heredoc.

Check the selected partition's resources as described above. From the project
root, run `mkdir -p logs` before submission; Slurm opens the logs before the
script runs. Comment only commands whose purpose or contract is not obvious:

```bash
#!/bin/bash
#SBATCH --job-name=<descriptive_name>
#SBATCH --output=logs/%x_%j.out
#SBATCH --error=logs/%x_%j.err
#SBATCH --time=HH:MM:SS
#SBATCH --mem=<X>G
#SBATCH --cpus-per-task=<N>

set -euo pipefail
source /opt/neurodesktop/agent_bash_env.sh

# Slurm executes a spool copy; the submission directory is the project root.
PROJECT_DIR="${SLURM_SUBMIT_DIR:-$PWD}"
cd "${PROJECT_DIR}"

ALGORITHM="${1:?usage: $0 <algorithm> <input> <output>}"
INPUT="${2:?usage: $0 <algorithm> <input> <output>}"
FINAL="${3:?usage: $0 <algorithm> <input> <output>}"

module load <tool>/<version>

# Keep the output's own name: FSL and others read the format off the suffix,
# and several refuse a path that already exists.
TMP_DIR="$(mktemp -d "${FINAL}.attempt.XXXXXX")"
trap 'rm -rf "${TMP_DIR}"' EXIT
TMP="${TMP_DIR}/$(basename "${FINAL}")"

<commands writing "${TMP}">
<checks on "${TMP}">

# Publishes atomically and records the tool version, modules, image, and
# script digest in "${FINAL}.prov.json" for the completion check.
neurodesk-astra-provenance publish "${TMP}" "${FINAL}" \
    --output-id <astra_output_id> --tool <command> --script "$0"
```

Before a Git-only check such as `git diff --check`, first run
`git rev-parse --is-inside-work-tree`. Analysis workspaces are often not Git
repositories; skip optional Git checks there without treating that as an
analysis failure or initializing a repository.

## Completion and reporting

After processing, inspect the exact accounting record, logs, declared outputs,
and unexpected leftovers. A bounded final check should establish all of:

- `sacct` state `COMPLETED` and `ExitCode` `0:0` for each submitted job or array
  task;
- fresh expected artifacts with the intended file types and dimensions;
- no partial or stale files from failed attempts mixed into final results;
- visual QC that supports no stronger claim than it displays;
- a passing `neurodesk-astra-provenance check` for plain `sbatch` runs, which
  fails when an output names no software tag or disagrees with the version the
  tool reported at execution time (for Lightcone runs, rely on `.astra/records/`
  and `[tool.neurodesk.lightcone].modules` instead — do not run
  `neurodesk-astra-provenance publish` inside Lightcone recipes because
  Lightcone collects only the result file and its ASTRA record); and
- a final `astra validate` pass after evidence-backed findings were recorded.

In the final response, link key artifacts with absolute workspace paths so
JupyterLab opens them in the main panel. State separately:

- **Specification:** whether `astra.yaml` validates.
- **Execution:** which Slurm jobs completed and which outputs were inspected.
- **Provenance:** for plain `sbatch`, the `neurodesk-astra-provenance check`
  result (plain `sbatch` execution remains honestly `spec-only` in the viewer
  even when scripts succeeded; sidecars are the record of what ran, not a
  badge). For Lightcone, the `astra status` / `lc status` result from
  `.astra/records/`.

For optional Lightcone execution, use the installed 0.6 lifecycle with ASTRA
0.1. Initialize with `git init` and `lc init`, configure the user's Git
identity, track inputs, and commit the project before execution. Each output
needs `format`. Put walltime on the allocation, not
`recipe.resources.time_limit`. Targets use ASTRA 0.1 result IDs
(`OUTPUT#UNIVERSE`, `STAGE.OUTPUT#UNIVERSE`, or `OUTPUT` for every universe).

For module recipes, commit `[tool.neurodesk.lightcone]` with `execution =
"modules"` and exact pins such as `modules = ["fsl/6.0.7.22"]`. Run
`neurodesk-lc-materialize OUTPUT#UNIVERSE` outside `sbatch`. The helper owns
native allocation and cleanup. Set `LC_COMPUTE_CONFIG` for a host cluster or a
resource shape different from the installed two-CPU, 8-GiB Slurm offer.

This profile reloads pinned modules on workers and runs with `fs: open`; do not
claim sandbox isolation or verified CVMFS package bytes. Pin or adapted engine
changes make outputs `behind`; `--refresh` remakes them. Keep the original
Neurodesktop image for `datalad rerun`; module records require its installed
interpreter and matching engine source digest. Unprofiled projects use the stock
sandbox and native `lc compute launch`, `lc materialize CLUSTER TARGET`, and
`lc compute down CLUSTER`. `lc run CLUSTER -- COMMAND` probes the environment.
Never reuse removed `lc run --universe`, `--jobs`, or `UNIVERSE/OUTPUT` target
syntax.

Do not call `neurodesk-astra-provenance publish` inside a Lightcone recipe:
Lightcone's collector retains only the declared result file and its ASTRA
record, discarding any sidecar written beside the result. Under Lightcone, the
committed `[tool.neurodesk.lightcone]` module pins (hashed into the
environment IRI) plus the ASTRA provenance record under `.astra/records/` are
the execution record. The module profile refuses a simultaneous
`[tool.lightcone.image]` declaration.

The viewer reads ASTRA 0.1 provenance records directly from `.astra/records/`.
Do not save `lc status --json` as a `status.json` file; `lc status --json` is a
read-only report and `lc materialize --check TARGET` is the freshness gate.
Neither establishes independent output verification, so executed Lightcone
results display as amber (`Executed, unverified`), never synthesized green.
