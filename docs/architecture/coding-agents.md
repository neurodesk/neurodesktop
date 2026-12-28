---
title: Coding agents
description: Claude Code and Codex installation, the OpenCode terminal wrapper,
  and OpenCode session pruning
parent: ../architecture.md
status: current
last-reviewed: "2026-12-15"
---

# Coding agents

Part of [Architecture](../architecture.md). Related environment variables are
listed in [Environment variables](../environment-variables.md); focused tests
in [Testing](../testing.md#focused-tests-by-area). The ASTRA skill all
three agents share is described in [ASTRA integration](astra.md).

## Analysis workspace contract

The image installs [`config/agents/AGENTS.md`](../../config/agents/AGENTS.md)
as `/opt/AGENTS.md` and seeds it into agent-authored workspaces. The Codex,
OpenCode, and Claude wrappers (Claude as `CLAUDE.md`), the T3 Codex launcher,
and the Jupyter AI chat hook all seed through
[`seed_agents_guidance.sh`](../../config/agents/seed_agents_guidance.sh). It
copies the guidance when the file is absent and replaces an existing file only
when its SHA-256 matches an earlier shipped revision listed in
[`agents_previous_seeds.sha256`](../../config/agents/agents_previous_seeds.sha256),
so unedited seeds follow image upgrades while project edits, symlinks, and
unrelated files stay untouched. The shell helper publishes only by exclusive
hard link, so it neither seeds nor refreshes on a filesystem without hard links.
The Jupyter AI hook creates an absent file with an exclusive `O_EXCL` write and
uses the same hard-link rule only for refreshes. A refresh renames the old file
aside, checks what it actually moved, and deletes it only after publishing
while it is still unedited, so a file saved, created or swapped in meanwhile is
restored or kept. An edit written through an editor's open file before that
final check survives as `AGENTS.md.previous.*` beside the destination; a write
landing between the final check and the deletion can still be lost, because
closing that window would need cooperative locking.
Changing `config/agents/AGENTS.md` must add the
outgoing revision's digest; a unit test checks the list against git history.
The contract keeps
substantive data retrieval and neuroimaging computation in retained Slurm
scripts while allowing lightweight module, command-interface, dataset-metadata,
ASTRA, and file-format discovery in the active shell.

NBI setup writes a short pointer to `/opt/AGENTS.md` in the managed
`$HOME/CLAUDE.md`. Existing managed notebook-rule copies migrate on the next
setup; user-authored home files are preserved. Notebook-specific rules remain
in NBI's rules directory rather than loading in every Claude project session.

The contract has a bounded fast path: an explicit user tool choice is not
reopened, a conventional demonstration default is recorded in ASTRA without an
automatic blocking question, a matching worked project is reused, and short
same-resource universes share an allocation when scheduling overhead would
dominate. Arrays are used when independent scheduling, retries, or useful
parallelism justify them. Scripts take the arguments declared by the ASTRA
recipes before execution. Copied examples supply structure; their illustrative
findings must be removed before recording actual observations.

Agents size jobs against the selected partition, submit settled dependencies
with `afterok` and `--kill-on-invalid-dep=yes`, and check pending reasons before
waiting. Submission is asynchronous so this check can run promptly. Monitoring
may begin after one Bash call submits several jobs and captures each ID;
validation and linting must finish in an earlier call. Monitoring
covers all captured job IDs and every terminal branch, with a bounded wait and
retained IDs for recovery. Retries cancel superseded jobs and rebuild affected
dependencies. Jobs publish
validated temporary outputs atomically, and completion requires Slurm
accounting (`COMPLETED`, exit code `0:0`), inspected logs, and fresh expected
artifacts. The final report distinguishes a valid ASTRA specification, actual
script execution, and recognised run provenance; plain `sbatch` execution does
not turn the viewer's `spec-only` badge into run evidence.

Alongside the rules the contract carries the environment facts and schema
gotchas an agent cannot rediscover from the worked example: Lmod and notebook
module loading, the Miniconda/`pip`/`uv` install paths, retrying a missed
`module spider` with alternative spellings, and that `findings:` entries are
`Insight` objects, so the schema term to read is `astra spec insight` and
never `astra spec finding`. It also keeps data acquisition visible in the
graph — a download that exists only as a script leaves its input arriving from
nowhere, so the step is declared as an output with a recipe or named in the
input's `description`.

A browser-based "OpenCode Web" launcher tile — a rewriting reverse proxy
around `opencode web` — shipped until July 2026 and was removed. Upstream
OpenCode does not support base-path/reverse-proxy deployments
(anomalyco/opencode issue #7624; PR #28326 unmerged), so the tile depended on
regex-patching OpenCode's minified web bundle per pinned release, which was
not sustainable. The original design is recorded in
[OpenCode web interface plan](../designs/opencode-integration-plan.md);
reintroducing a web interface waits on an upstream solution.

## Claude Code

The current audited Claude Code release is installed into
`/opt/jovyan_defaults/.local/bin/claude` when the image is built and is launched
through `/usr/local/sbin/claude`. The quiet
`/opt/neurodesktop/claude-exec` selector uses a native installation at
`~/.local/bin/claude` when one exists. Otherwise, it uses the image binary.
The selector removes the legacy Neurodesktop symlink to the image binary once,
which lets `claude update` create and manage Anthropic's native installation
under `~/.local/share/claude/versions/`. A read-only or fresh home continues to
use the image binary without a download or a copy into the home.

Background updates remain disabled. Users can run `claude update` explicitly.
The updated executable takes effect on the next terminal or Jupyter AI Claude
process. Both prefer the home installation across image upgrades. Remove the
native home installation to return to the version supplied by the image.

The image seeds a user-level `~/.claude/settings.json` (from
[`config/agents/claude_settings.json`](../../config/agents/claude_settings.json))
that defaults the permission mode to `auto` and the effort level to `high` for
both the CLI and the Jupyter AI Claude persona; per-project
`.claude/settings.local.json` files seeded by the wrapper still layer the
Neurodesktop tool allowlist on top.

## Codex CLI

The image installs its tested Codex version at `/usr/bin/codex`. The root
build probe uses a private `CODEX_HOME` because even `codex --version` creates
state. The notebook user must be able to write `~/.codex` for the T3 app
server to start.

The terminal wrapper sets `NPM_CONFIG_PREFIX=~/.local` for `codex update`, so npm installs
the new version into the persistent home without root access. The quiet
`/opt/neurodesktop/codex-exec` selector prefers `~/.local/bin/codex` and uses
`/usr/bin/codex` as its fallback. New terminal and Jupyter AI Codex processes
therefore use the updated version immediately.

Codex defaults to `model_reasoning_effort = "high"` in its seeded
`~/.codex/config.toml`. A user-installed version can move outside the version
range tested with the image's pinned `codex-acp`; removing the home installation
restores the tested image version.

## T3 Code and Gemini

[Updating providers in SciGent](t3-code.md#updating-providers-in-scigent)
covers the T3 launchers for Codex and Claude Code, which accept newer stable
home releases and retain the image version as a fallback. The same guide
describes installing or updating Antigravity (`agy`) for Gemini. Each user
can manage these CLIs without changing the shared image.

## OpenCode terminal wrapper

OpenCode is installed at image build time (pinned by the `OPENCODE_VERSION`
build argument) and launched through `/usr/local/sbin/opencode`
([config/agents/opencode](../../config/agents/opencode)). The wrapper probes
the available model providers (JetStream, local Ollama, llm.neurodesk.org),
interactively prompts for `NEURODESK_API_KEY` and persists it to `~/.bashrc`,
rewrites `~/.config/opencode/opencode.json`, optionally sets up the Brain
Researcher MCP token, and mirrors provider settings into Notebook
Intelligence via [nbi_setup.sh](../../config/agents/nbi_setup.sh) before
exec-ing the real binary as a TUI. Its Lightcone reproduction skills and the
native adapter for their ASTRA hooks are described in
[ASTRA integration](astra.md#lightcone-agent-skills).

Before saving `NEURODESK_API_KEY` or `BR_MCP_TOKEN`, the wrapper sets
`~/.bashrc` to owner-only permissions (`0600`). Recording a Brain Researcher
decline preserves the existing permissions unless the file already contains
either credential. If permissions cannot be restricted when saving a new
credential, the wrapper skips the write and warns the user. A newly entered
credential remains available to the current OpenCode session.

OpenCode 2 clients attach to a shared background server by default. That
server outlives the TUI and keeps the environment of whichever command
started it, so a key or token the wrapper has just set up would not reach the
providers. The wrapper therefore appends `--standalone` to the TUI and to the
`run`, `mini`, `models`, `session`, `stats`, and `api` commands, giving each a
private server. An explicit `--server` or `--standalone` is passed through
unchanged, as are the commands that manage OpenCode itself.

The image default config and the helpers write `opencode.json` in the
OpenCode 2 layout. A managed provider is a `providers` entry with `package`,
`settings.baseURL`, and `settings.apiKey`, and the Brain Researcher server is
an `mcp.servers` entry that a decline marks `disabled`. OpenCode 2 still reads
the OpenCode 1 layout (`provider`, `npm`, `options`, and a flat `mcp` map) and
normalizes each file before merging, so a project's 1.x override still applies
over the global 2.x entry. Within one file, a `providers` entry replaces a
`provider` entry of the same name entirely.

Homes written by earlier images move to the new layout as the wrapper
refreshes them. A managed 1.x provider entry moves to `providers` when it
holds only the fields the image wrote (`npm`, `name`, `options.baseURL`,
`options.apiKey`, and model names and limits). An entry with any other field
is refreshed where it is, because that field's OpenCode 2 spelling differs. A
user's own Ollama entry with a custom SDK or endpoint is never moved. A
malformed managed entry is replaced. The old `mcp.brain-researcher` entry
moves to `mcp.servers`.

The shared model helper,
[`config/agents/opencode_update_config.py`](../../config/agents/opencode_update_config.py),
is installed as `/opt/neurodesktop/opencode_update_config.py`. Both the terminal
wrapper and T3's quiet launcher use its Ollama discovery. The default endpoint
is `http://host.docker.internal:11434`. Docker launchers supply
`--add-host=host.docker.internal:host-gateway`; the host must run Ollama and
permit connections from the container. `OLLAMA_HOST` can select another server
and can include a trailing `/v1`.

Discovery reads `/api/tags` and `/api/show` within one six-second deadline.
Each response is limited to 2 MiB. Catalogs are limited to 256 model IDs of at
most 512 characters. The process-local observation is limited to 64 KiB.
Explicit `num_ctx` parameters take precedence over architecture context metadata.
Missing metadata falls back to a 32768-token context and an output allowance of
8192 tokens, capped to the context. Requests have bounded response sizes, do not
follow redirects, and carry no Neurodesk or Brain Researcher credentials.
A failed or malformed listing leaves saved models available. A successful empty
listing is an empty catalog. Discovered names and endpoints containing
`{env:` or `{file:` are rejected before config generation. User-authored
configuration references remain under OpenCode's native interpolation rules.

The terminal wrapper passes the observed models, endpoints, and selected model
to the helper as `--option=value` arguments. Only observed managed providers are
refreshed. Ollama providers with a custom SDK or endpoint are preserved. The
helper keeps unrelated providers, MCP servers, instructions, model options, and
explicit default models. It drops the legacy `/opt/AGENTS.md` instruction and
replaces the JSON file atomically, keeping its mode. A corrupt config remains
unchanged and produces one diagnostic on stderr. The wrapper still launches
OpenCode.

T3's `serve` and the terminal wrapper's `acp` command use the helper's
`--quiet-exec` path. It observes Ollama once and carries the bounded snapshot in
a private process environment variable. It leaves `OPENCODE_CONFIG_CONTENT`
unchanged, including JSONC and user-authored interpolation references.

The image installs
[`opencode_ollama_config.js`](../../config/agents/opencode_ollama_config.js)
under the default home's `.config/opencode/plugins/`. Startup restores this
plugin alongside the existing Lightcone plugin. OpenCode discovers it in the
user's global plugin directory even when `OPENCODE_CONFIG` or
`OPENCODE_CONFIG_DIR` selects additional config. It activates only when the quiet
launcher supplies an observation. The observation carries the discovered
endpoint and contexts, the endpoints that mark a provider as image-managed, and
the image's seed Ollama models.

OpenCode 2 applies configured providers after plugin provider transforms, so a
provider transform cannot change a configured endpoint. The plugin registers a
model transform instead. That transform runs once per location (project
directory), after the location's configuration has resolved, including
projects opened after the server started. It reads the resolved Ollama
provider and leaves it alone when the provider uses another SDK package or an
endpoint outside the managed set: a custom endpoint or SDK remains user-owned.
Otherwise it adds each discovered model with its observed context, keeping a
saved model's own limits unless that entry is the unchanged image seed. It
puts the observed endpoint on every Ollama model, because model settings are
the layer that wins over configured provider settings. It disables an
unchanged seed model that Ollama did not report, which hides it from the
model list; removing a configured model has no effect in OpenCode 2. User
models stay visible. It never writes user configuration.

OpenCode merges managed administrator configuration, project `.opencode`
files, project `opencode.json` files, and global configuration, with inline
`OPENCODE_CONFIG_CONTENT` above project files. No quiet launch prompts, copies
project instructions, refreshes NBI, or restarts an active chat. `--version`
executes the real binary before any setup.

`nbi_setup.sh` mirrors the OpenCode model selection into Notebook Intelligence
with
[`config/agents/nbi_mirror_opencode.py`](../../config/agents/nbi_mirror_opencode.py),
installed beside it as `/opt/neurodesktop/nbi_mirror_opencode.py`. The setup
script runs it with `python3` from the caller's `PATH`, as the notebook user,
both at JupyterLab startup and after each OpenCode run. It passes the NBI and
OpenCode config paths as arguments. Credentials travel only in the
environment: `NEURODESK_API_KEY_VALUE` carries the Neurodesk key, and other
`{env:VAR}` placeholders in OpenCode's provider options resolve from `VAR`. The
helper retargets only the openai-compatible `chat_model` and
`inline_completion_model` sections that point at an endpoint OpenCode
manages, or at none. It sets the base URL, model ID, and context window, and
it sends the Neurodesk key only to the exact `https://llm.neurodesk.org`
authority. It keeps a section's existing key when the endpoint is unchanged
and the selection has no key. Other sections, properties, and settings stay
unchanged. A missing, corrupt, or unusable config is skipped silently with
exit status 0. A change replaces `config.json` atomically as a 0600 file and
writes one `nbi_setup.sh: synced Notebook Intelligence ...` line to stderr. If
the write fails, the helper keeps the old file, writes one line to stderr, and
exits with status 1; `nbi_setup.sh` continues. The helper never prints keys
and writes nothing to stdout. It makes no network requests, so boot-time
`nbi_setup.sh --no-refresh` stays free of live-server probes.

Session sharing is disabled by default in
[`config/agents/opencode_config.json`](../../config/agents/opencode_config.json)
(`"share": "disabled"`) so research conversations are not uploaded to the
OpenCode share service unless a user opts in.

The wrapper also hides the TUI's right-hand session sidebar (context usage,
LSP status) by default so the full width goes to the conversation. OpenCode 2
keeps that choice as `session.sidebar` in `~/.config/opencode/cli.json`. Its
first TUI start creates that file by migrating the OpenCode 1
`~/.local/state/opencode/kv.json`, so the wrapper seeds `"sidebar": "hide"` in
`kv.json` until `cli.json` exists and in `cli.json` afterwards. It writes the
value only when absent, so a user who re-enables the sidebar with `ctrl+x b`
keeps that choice, and it leaves a `cli.json` it cannot parse unchanged.

## Agent tool shells and preflight

The terminal and ACP launchers for Codex and Claude, the OpenCode wrapper,
and all T3 provider launchers export
`BASH_ENV=/opt/neurodesktop/agent_bash_env.sh` through a shared shell setup.
An existing `BASH_ENV` is retained in `NEURODESKTOP_PREVIOUS_BASH_ENV` and
sourced before Neurodesk initialization. As in Bash, an unreadable initializer
is skipped; host clusters such as Sherlock export a `BASH_ENV` path that is not
mounted in the container. Launchers do not emit setup banners
into agent protocol streams.
For login tool shells, `/etc/profile.d/zz-neurodesk-agent.sh` restores the
shared `BASH_ENV` after Lmod's system profile. It applies only to descendants
of agent launchers.

Each noninteractive Bash tool shell refreshes Neurodesk's module paths and
loads `/etc/profile.d/lmod.sh` when installed. Older layouts fall back to
`/usr/share/module.sh`, then `/usr/share/lmod/lmod/init/bash`. Retained Slurm
scripts source the same initializer explicitly. It restores the caller's
nounset option after initialization, so the script baseline can use `set -u`.
Initialization failures stop the shell before its tool command runs.
Module loads remain local to each shell.

The analysis contract requires explicit sourcing before `module` in every
Bash call, including interactive calls. Automatic initialization depends on
the runner preserving `BASH_ENV`; interactive Bash does not read that variable.
Agents must not assume that a fresh tool shell has initialized Lmod.

`neurodesk astra` is the other agent-facing command. Agent guidance calls it
by its installed name, `neurodesk-astra-provenance`, as released agent skills
do. The
contract routes every published output through its `publish` subcommand and
ends every analysis with its `check` subcommand, which is the only mechanism
that compares a specification's declared software with what really ran. See
[ASTRA integration](astra.md#recording-what-ran).

`neurodesk agent preflight` (`neurodesk-agent-preflight` in agent guidance) reports the installed guidance revision, differences
from workspace `AGENTS.md` or `CLAUDE.md`, Lmod availability, and live Slurm
node capacity and state. Its scheduler query has a 15-second timeout.
It names a file that is an unedited copy of a listed earlier revision and
otherwise treats a difference as a project edit; preflight never rewrites
those files. Existing workspaces can run the command after an image
upgrade to consult current environment guidance without replacing project rules.
The command does not verify module payloads or account/QOS limits.

The analysis contract requires preflight before submission and runner-supported
waiting between job checks. Runners without a wait mechanism return outstanding
job IDs and the next status command instead of chaining shell sleeps.

## OpenCode session pruning

OpenCode keeps session history in `~/.local/share/opencode/opencode.db`, not in
the working directory, and never prunes it. Deleting a project directory
therefore leaves its sessions in OpenCode's session index forever, pointing at
paths that are gone. OpenCode 2.2.5 still behaves this way. Its
`opencode session list` shows only the current project, but the server's
unscoped `/api/session` and `/api/project` lists, which the web app reads, keep
the deleted directory's sessions and project. OpenCode 2 offers only
`opencode session delete <id>`, with no bulk or stale-directory pruning.

[`config/agents/opencode_prune_sessions.py`](../../config/agents/opencode_prune_sessions.py)
(installed as `/opt/neurodesktop/opencode_prune_sessions.py`) is a manual
recovery and administration tool that removes sessions and projects whose
directory no longer exists. Run it without `--apply` to review a dry-run report, then run
it with `--apply` to perform the deletion. It is never invoked automatically by
container startup. `NEURODESKTOP_OPENCODE_PRUNE_SESSIONS=0` disables an
explicit invocation, which can be useful as a site-level safety override.

Keeping it off the startup path is deliberate. The `--apply` operation writes
a full rolling backup and runs `VACUUM`, making its runtime proportional to the
database size. A large database can therefore take minutes; running it during
startup can delay the Jupyter server bind, while detaching it can instead
contend with a newly launched OpenCode process. Database maintenance must be an
explicit operator action rather than a prerequisite for starting a session.

OpenCode 2 stores sessions in `session_v2`. When it migrates an OpenCode 1
home it copies the sessions there and keeps the original `session` table, so
the tool reads and deletes both. Three details make the deletion safe and
complete:

- **A missing directory is not enough.** The parent must still exist, which
  proves the filesystem is mounted and the directory really was removed. A
  session under a volume that is not mounted yet keeps its whole subtree
  missing and is left alone — startup ordering must never be able to destroy
  live history.
- **`PRAGMA foreign_keys` must be on.** SQLite leaves it off by default, so a
  plain `DELETE` orphans every cascading table: `session_message`,
  `session_part`, `session_inbox`, the instruction tables, `schedule`, and
  `blob_ref` in OpenCode 2, and `message`, `part`, `todo`, and
  `session_share` in the OpenCode 1 tables.
- **`event_sequence` and `job` never cascade.** They key off the session id
  but declare no foreign key, so the rows for each pruned session are deleted
  explicitly; deleting a sequence cascades to its `event` rows.

A project is removed only when every directory recorded for it (its worktree,
`project_directory`, and `worktree` rows) passes the same deleted-directory
test and none of its sessions survive the prune. Deleting a project cascades
to its sessions, so a project that still holds a live session is kept. The
`global` project is never removed. Its `permission`, `project_directory`, and
`worktree` rows cascade, and its `event_sequence` rows are deleted explicitly.
Against OpenCode 2.2.5, a pruned session and project stay absent from
`/api/session` and `/api/project` after the server restarts.

The pre-prune database is kept as a single rolling `opencode.db.prune-backup`
so repeated manual maintenance cannot grow backup history without bound.
