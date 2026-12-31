---
title: Agentic maintenance workflows
description: Run OpenCode on GitHub-hosted runners behind a host credential-injecting API proxy and review its proposed fixes
parent: index.md
status: current
last-reviewed: "2026-12-31"
---

# Agentic maintenance workflows

Neurodesktop uses GitHub-hosted `ubuntu-latest` Actions runners to run OpenCode
behind a host-side credential-injecting reverse proxy authenticated with either
`OPENAI_API_KEY` or `ANTHROPIC_API_KEY`. New issues lead to investigation and
a proposed fix in a draft pull request. Scheduled jobs cover five maintenance
categories each week. Separate hosted jobs prepare tasks, generate and validate
candidates, and publish changes.

This page covers setup and operation. See
[Agentic CI workflows](architecture/agentic-workflows.md) for the trust
boundaries and [the September 2026 redesign record](designs/agentic-subscription-redesign.md)
for the earlier migration off gh-aw.

## Configure the worker

The repository contains the workflow implementation. Configure the required
secret and repository variables before enabling unattended execution.

| Setting | Kind | Default | Purpose |
| --- | --- | --- | --- |
| `OPENAI_API_KEY` | Secret | optional | OpenAI API key used on the host proxy when `AGENTIC_MODEL` starts with `openai/` |
| `ANTHROPIC_API_KEY` | Secret | optional | Anthropic API key used on the host proxy when `AGENTIC_MODEL` starts with `anthropic/` |
| `AGENTIC_ENABLED` | Variable | unset | Set to `true` after readiness checks to enable issue, maintenance, and review execution |
| `AGENTIC_MODEL` | Variable | `openai/gpt-5.6-sol` | Provider-qualified model for OpenCode (`openai/...` or `anthropic/...`, with optional `#variant`) |

No self-hosted runner or persistent authentication directory is required.
During each candidate run, the controller reads the selected provider API key
on the hosted runner, removes all provider key variables from the host process
environment, starts a private mode-`0600` host Unix-socket reverse proxy
(`HostLLMProxy`), and launches OpenCode in a `--network=none` container with
default seccomp and AppArmor profiles. The real API key never enters the
container. The host proxy forwards only allowlisted HTTPS inference endpoints
(`/v1/responses` or `/v1/chat/completions` on `api.openai.com`, or
`/v1/messages` on `api.anthropic.com`), strips container-supplied auth headers,
injects the host-only key, and shuts down before offline validation starts. Set
a hard monthly spend limit on the API key in the provider dashboard.

Each worker run builds `neurodesktop-agentic:opencode-2.2.5` from a staged trusted
context containing [`config/agentic/Dockerfile`](../config/agentic/Dockerfile),
`requirements-quality.txt`, `scripts/install_quality_tools.sh`, and the locked
JavaScript lint and launcher frontend manifests, reusing the runner's Docker cache.
This provides the offline quality tools (`ruff`, `mypy`, `shellcheck`, `shfmt`,
`actionlint`, ESLint, and frontend TypeScript/ESLint dependencies) inside the
`--network=none` container so agents can run every non-Docker gate of
`scripts/check_quality.sh` locally.
Its ASTRA and anywidget pins must match the viewer's exact
requirements in `extensions/astra-viewer/pyproject.toml`; the validation unit
tests guard this agreement. After changing these dependencies, rebuild the
worker and run the full checkout suite in its credential-free validation
container. A stale worker can reject every repair on unrelated viewer tests.

The worker also installs `jq` for the terminal-creation tests. Unit tests must
resolve repository sources through `testlib.repo_path()` because the frozen
baseline contains only tests. The validator redirects that helper to the
patched checkout. Merge baseline test-path fixes before retrying blocked
repairs, so their frozen snapshots include the corrected tests.

The image pins OpenCode CLI `2.2.5`. To build and probe the worker locally:

```bash
agentic_control=$(mktemp -d)
python3 .github/scripts/agentic_worker.py stage \
  --workspace "$PWD" --directory "$agentic_control"
docker build --tag neurodesktop-agentic:opencode-2.2.5 \
  --build-arg WORKER_UID="$(id -u)" --build-arg WORKER_GID="$(id -g)" \
  "$agentic_control/config/agentic"
python3 .github/scripts/check_agentic_sandbox.py
```

The build arguments create the runner's UID/GID entry inside the image, which
tools such as `ssh-keygen` require. Use `--sudo` only when your local Docker
installation requires `sudo -n`.
The probe uses dummy credentials on a local dummy upstream and makes no external
API call. It verifies stdin, checkout writes, absent credential environment
variables, absent `/output` mount, read-only rootfs / `.git` / `/control`,
in-sandbox loopback TCP and Unix sockets, `--network=none` denial of external
TCP/UDP/DNS and host loopback listeners, host-only API key injection, and
`403` rejection of disallowed proxy methods, paths, traversal, and `CONNECT`
tunnels. Each attempt allows 120 seconds and retries once on a timeout (never
on a non-zero exit), reporting container state and bounded output tails when a
timeout occurs. Every worker run and pull-request unit-test run executes this
probe before OpenCode or canary validation.

A global Actions concurrency group (`neurodesktop-agentic-worker`) serializes
candidate jobs to bound concurrent API usage, and an internal container timeout
stops the agent after 5,350 seconds.

## Verify setup with one issue

After setting `OPENAI_API_KEY` (or `ANTHROPIC_API_KEY` with a matching
`AGENTIC_MODEL`), manually run **Agentic runner readiness**. It provisions the
four agent labels, builds the worker image on `ubuntu-latest`, runs the
credential-free sandbox probe and offline checkout canary, and checks that the
selected provider's API key is configured and the pinned OpenCode CLI and host
proxy work inside a `--network=none` container without displaying credentials
or calling an external API. The unit-test workflow runs the same sandbox probe
and test-readiness canary on pull requests without accessing any secrets.

Set the repository variable `AGENTIC_ENABLED=true`, then manually dispatch
the issue workflow for a small existing bug. Verify that preparation, candidate
execution, offline validation, and publication complete cleanly.

A successful fix produces a draft PR with the issue link, the concrete change,
and checkout test evidence. Required image validation that could not run must
remain explicit in the PR. Confirm the resulting branch and PR before enabling
unattended operation. A completed agent process without a published PR is not
proof that publication works.

Validate the rebuilt worker through the complete frozen and candidate suites
without credentials or network access. Run this from a committed checkout;
the canary tests its `HEAD` revision and leaves the original checkout intact:

```bash
agentic_control=$(mktemp -d)
agentic_canary=$(mktemp -d)
python3 .github/scripts/agentic_worker.py stage \
  --workspace "$PWD" --directory "$agentic_control"
printf 'Canary evidence: %s\n' "$agentic_canary/canary-validation.txt"
python3 .github/scripts/agentic_worker.py canary \
  --workspace "$PWD" --control "$agentic_control/config/agentic" \
  --directory "$agentic_canary"
```

The canary retains validation evidence in `$agentic_canary/canary-validation.txt`,
including when validation fails.

This check and the sandbox probe make no model request. Live API entitlement
and complete issue-to-PR publication are verified by dispatching a real task.

Until that variable is set, failure reporting still creates issues but does
not dispatch repair or record a dispatch marker. After activation, manually
dispatch repair for any earlier failure issue that still needs attention.
Clear the variable to stop new work while pausing automation. Existing running
jobs must be canceled separately.

## Issue and failure handling

[`agentic-issue.yml`](../.github/workflows/agentic-issue.yml) handles incoming
issues and delegates to the reusable worker. It skips issues labeled
`agentic-operations` or `agentic-ignore`. Manual dispatch accepts an issue
number. Issues from repository owners, organization members, and collaborators
start automatically. For an external reporter's issue, a maintainer must add
`agentic-approved` or manually dispatch repair. Adding other labels does not
start work. This admission check limits public consumption of the subscription;
issue contents remain untrusted even after approval. Pull-request,
feature-branch, and fork CI runs are skipped by the failure reporter, so fork CI
cannot open issues or bypass issue admission.
A confirmed repository defect leads to implementation and validation in the
same task. The agent must not
stop at a diagnosis when it can produce a fix. Insufficient evidence,
external-service failures, and requests with no safe code change produce an
explicit blocker or no-change result instead of an empty PR.

The completed-workflow reporter watches CI, deployment, and agent jobs on the
repository's default branch. It creates or updates a failure issue with a link
to the run, and product failures enter automatic issue handling. Pull-request,
feature-branch, and fork runs are skipped so normal PR check failures do not
create issues. Agent authentication,
runner, and other operational failures are marked as operational so their
reports do not launch a recursive chain of repair jobs. The reporter does not
watch Self-hosted Runner Test, a manual probe of the cluster's runner pool,
because its failures belong to the cluster team rather than the repository.

Issue branches use `agentic/issue-N-RUNID`; maintenance branches use
`agentic/maintenance-category-YYYY-Www`. Preparation skips an issue or category that already has an owned open PR.
Retrying a failed publisher reuses its original prepared task and artifacts. It must not create another PR for
the same issue. Publication verifies the current branch state before writing
and never merges changes.

## Weekly maintenance

[`agentic-maintenance.yml`](../.github/workflows/agentic-maintenance.yml)
runs at 04:23 UTC on weekdays, selecting one category by UTC weekday. Each
category therefore runs weekly,
rather than once every several weeks. Manual dispatch supports a focused
canary or a rerun.

| UTC weekday | Category | Expected work |
| --- | --- | --- |
| Monday | `updates` | Check upstream releases and implement one justified compatible update |
| Tuesday | `security` | Investigate one concrete vulnerability, stale exception, or hardening opportunity |
| Wednesday | `dead-code` | Prove code, configuration, or a dependency has no remaining callers before removing it |
| Thursday | `test-coverage` | Add a behavioral test for an important unprotected contract |
| Friday | `refactoring` | Improve one confusing structure or domain concept with demonstrated benefit |

Each run makes one coherent change. It checks for an existing PR in its
category before starting another. Findings are implemented when validation
is feasible. A useful no-change result states what was examined and why no
change is justified. A blocked result names the missing evidence or check.
There is no separate report-only package radar that stops before an update PR.

## Review and validation

CodeRabbit does not review automatically and ignores bot-authored review
requests, so the publisher never posts `@coderabbitai review` with `GH_TOKEN`.
When `AGENTIC_CI_TOKEN` is configured as a human user's fine-grained PAT with
`Pull requests: write` (or `Issues: write`), the publisher uses it to post
`@coderabbitai review` on each generated PR so CodeRabbit starts a review. If
`AGENTIC_CI_TOKEN` is unset or refused for authentication or permissions
(HTTP 401/403/404, excluding rate limits), the publisher writes a safe warning
to stderr and the step summary and skips posting instead of leaving a dead bot
comment. Review-request deduplication recognizes `github-actions[bot]` and
trusted repository authors (`OWNER`, `MEMBER`, `COLLABORATOR`) with the exact
first-line marker. When CodeRabbit reviews a generated PR (via
`AGENTIC_CI_TOKEN` or a maintainer's manual `@coderabbitai review` comment),
CodeRabbit's review activity triggers
[`agentic-review.yml`](../.github/workflows/agentic-review.yml), which collects
feedback for the existing PR. The worker checks each finding against the
current head, applies accepted fixes together, validates them, and updates the
same branch. A completed CodeRabbit review must name the current head SHA.
The publisher records each processed head, including no-change and blocked
outcomes, so repeated summary edits do not start another run for that head.
At most three automatic follow-up commits are allowed per PR.
Each follow-up comment identifies the published revision and includes its
independent validation evidence and pending checks. Later feedback remains for
human review. The workflow never marks a draft
ready or merges it.

All Actions checkouts disable persisted Git credentials. The hosted publisher
passes authentication to Git through process environment configuration.

The agent container runs with `--network=none`, `--read-only`, `--cap-drop=ALL`,
`no-new-privileges`, and default seccomp and AppArmor profiles. It receives no
API key, no GitHub publishing token, and no `/output` mount; it reaches only the
host-side allowlisted LLM reverse proxy through a private mode-`0600` Unix
socket mounted at `/proxy/llm.sock`. Tools can edit `/workspace` and run local
loopback TCP or `/tmp` Unix socket test fixtures inside the container, but
cannot write `.git` metadata or reach any external network or host loopback
listener. Validation runs in a second `--network=none` container after the host
proxy has shut down. Hosted publication consumes `task.json`, `result.json`,
`change.patch`, and `validation.txt`. Raw OpenCode output and credentials are
not uploaded, and an exact credential-value scan still rejects the proposed
patch or result if the API key ever appears. The pre-run sandbox probe checks
these restrictions against the actual image.

Before independent testing, the controller resets the checkout and reapplies
exactly `change.patch`, removing ignored or untracked state left by the agent.
Before the model starts, the controller snapshots the trusted default-branch
revision's tests, including for review tasks whose candidate is a PR head.
The validator mounts that snapshot read-only and runs it against the patched
source using trusted pytest settings, then runs the candidate's own suite.
A candidate `conftest.py` cannot silence the preserved suite. Imported candidate
code still runs inside pytest, so these results are not a security proof.
Subprocess stdout and stderr are each capped at 8 MiB; overflow or timeout
terminates the command instead of retaining unbounded output on the host.
The first line of `validation.txt` records whether validation passed and the
patch's SHA-256. The publisher checks that proof against the submitted patch.
Failed validation retains a bounded test-log tail for diagnosis.

The full checkout unit suite must pass before a draft PR is published. Container-dependent
checks follow [Testing](testing.md). A draft can state that image checks are
pending, but must not claim they passed. Failing checkout tests, invalid
patches, credential or Git-metadata paths, and stale PR heads stop publication.
Patches are bounded to 50 files and 2 MiB, and new symlinks or submodules need
manual changes. Proposed workflow edits cannot replace the trusted controller
artifact used by their current run.

For changes to these workflows or their controller scripts, run:

```bash
pytest tests/unit/test_agentic_*.py tests/unit/test_report_workflow_failure.py
```

The PR API uses the normal `GITHUB_TOKEN`, so PRs remain authored by
`github-actions[bot]`. Two optional GitHub repository secrets have distinct
roles. They are GitHub credentials, not OpenAI model API keys.

| Secret | Repository permissions | Hosted publisher use |
| --- | --- | --- |
| `AGENTIC_PUSH_TOKEN` | Contents: write; Workflows: write | Push initial and review patches, including proposed workflow changes |
| `AGENTIC_CI_TOKEN` | Contents: write; Pull requests: write (or Issues: write) | Push an empty commit after publication to trigger ordinary PR CI and post `@coderabbitai review` as a user account |

Scope a fine-grained token to this repository and the listed permissions.
Never pass either token into the Codex or validation container. The default
push uses `GITHUB_TOKEN` when no push token is configured.

When a proposal changes `.github/workflows`, the publisher first creates its
branch at the trusted base with `GITHUB_TOKEN`. It then pushes the candidate
with `AGENTIC_PUSH_TOKEN` and a `[skip ci]` commit message. The CI helper checks
the cumulative workflow diff, including earlier review commits, and refuses
the automatic empty commit while workflow changes remain. A maintainer must
review those changes before running their checks. This prevents a proposed
workflow from immediately executing through the more capable push token.

For ordinary code changes, `AGENTIC_CI_TOKEN` triggers CI without changing the
PR author and also posts the `@coderabbitai review` comment from a human user
account so CodeRabbit honors the request on `github-actions[bot]` draft PRs.
If `AGENTIC_CI_TOKEN` is unset or lacks `Pull requests: write` (or
`Issues: write`), the publisher writes a step-summary warning and skips posting
rather than leaving an ignored bot comment, so draft publication still succeeds.
With only `GITHUB_TOKEN`, PR CI can wait for a maintainer to select
**Approve workflows to run**. GitHub suppresses other token-generated events
such as ordinary pushes.
[GitHub workflow triggering](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)

The workflows are conventional YAML. There are no gh-aw source Markdown files,
compiled locks, or custom gh-aw timeout detector to regenerate.

## Recover a stopped run

For authentication, model-access, or quota failures, check the candidate step
log for `Agent candidate run failed (model MODEL): REASON`. Raw agent
subprocess output is withheld so credentials and prompt text cannot reach the
public log, and the controller maps the failure to a fixed allowlisted reason
(such as HTTP 401/403, missing API scopes, quota exceeded, model access, HTTP
400/429/5xx, startup/config failure, or container timeout/signal). Check
`AGENTIC_MODEL`, the matching `OPENAI_API_KEY` or `ANTHROPIC_API_KEY`
repository secret, and the key's project permissions, model access, rate
limits, and spend cap in the provider dashboard, then run **Agentic runner
readiness** before retrying work. Note that **Agentic runner readiness**
validates the pinned CLI, host proxy, and secret presence offline without
calling an external API, so a passing readiness check does not verify live API
quota or model entitlement.

For a queued job, check the job currently holding the
`neurodesktop-agentic-worker` concurrency slot.

For publication failures, choose **Re-run failed jobs** after correcting the
cause. This preserves the prepared task and candidate artifacts for the
publisher's reconciliation. **Re-run all jobs** prepares a new task and skips
an issue that already has an open agent PR, so it cannot repair an incomplete
publication after that PR was created. Artifacts expire after seven days.

A refused publisher push ends the job log with `Could not push BRANCH with
CREDENTIAL` and a likely reason. Git's own output is withheld because it can
contain credentials, so confirm the reason before you change anything:

- For `AGENTIC_PUSH_TOKEN` or `AGENTIC_CI_TOKEN`, check the token's expiry,
  repository, and permissions in its owner's GitHub settings. Replace an expired
  or revoked token and update the repository secret. Check both tokens:
  `AGENTIC_CI_TOKEN` is used only after the patch is pushed, so its failure
  appears after the PR exists. If the publisher's step summary warns that
  `AGENTIC_CI_TOKEN` skipped the CodeRabbit review request (or posted as a bot
  account), grant `Pull requests: write` (or `Issues: write`) on a human user's
  fine-grained PAT for future runs, then post `@coderabbitai review` manually
  from a human account on the affected PR.
- `GH_TOKEN` is the job's built-in `GITHUB_TOKEN`, not a repository secret. Check
  the publish job's `permissions` and the repository's Actions and branch rules.

Then rerun the failed publisher. It uses the controller saved by the original
run, so a run prepared before this message existed still reports only
`git -c exited 128`.

If GitHub rejects a workflow-file push, configure `AGENTIC_PUSH_TOKEN` with
repository Contents and Workflows write permissions, then rerun the failed
publisher. `AGENTIC_CI_TOKEN` does not authenticate that initial patch push.
Keep the candidate artifacts while resolving permissions. Workflow-change
PRs still require maintainer review before their checks run.

For validation failures, read the result or issue comment and correct the
candidate before submitting it again. A blocked result does not publish the
patch. Keep existing task branches and PRs so retries can reconcile them.
An unconditional cleanup step removes the recorded agent or validator
container after failure or cancellation. If the runner itself disappeared,
check its Docker daemon for the recorded container before restarting work.
Do not bypass validation or start a competing worker to clear the queue.
