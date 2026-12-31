---
title: Agentic CI workflows
description: Failure reporting, issue repair, scheduled maintenance, and OpenCode execution behind a host credential-injecting API proxy through conventional Actions
parent: ../architecture.md
status: current
last-reviewed: "2026-12-31"
---

# Agentic CI workflows

Part of [Architecture](../architecture.md). See
[Agentic maintenance workflows](../agentic-maintenance.md) for installation,
repository variables, schedules, and recovery. The
[redesign record](../designs/agentic-subscription-redesign.md) explains the
previous gaps and the subscription requirement.

## Events lead to a reviewable result

A completed-workflow reporter observes CI, deployment, and agent failures and
creates or updates a linked issue. Product failures and user-created issues
enter [`agentic-issue.yml`](../../.github/workflows/agentic-issue.yml). External
reporters need a maintainer's `agentic-approved` label or manual dispatch before
subscription execution; owners, members, and collaborators enter automatically.
The reporter only records runs on the repository's default branch (excluding
`pull_request` and `pull_request_target` events, feature branches, and forks),
skipping pull-request and feature-branch completions so normal PR check failures
do not create issues. Agent operational failures are classified separately so they do not
recursively launch agents to repair their own unavailable authentication or runner.
Because GitHub Actions suppresses downstream `workflow_run` events for runs
dispatched with `GITHUB_TOKEN`, [`agentic-worker.yml`](../../.github/workflows/agentic-worker.yml)
also runs a hosted `report_failure` job when a bot-dispatched `workflow_dispatch`
run fails. That job reuses the same operational incident markers without secrets
and posts a non-recursive failure notice on the target open product issue.

The reporter groups unresolved failures only when the workflow ID, head
repository, exact branch scope, source SHA, and complete failure bundle
match. Matrix job names and failed step names remain part of the identity.
Complete Trivy finding tables, pytest failure sections, exit-2
object-storage missing-entry reports, and structured JupyterHub FSL notebook
execution and report failures supply diagnostic identity (still scoped
to the same source SHA and failure bundle). Successful setup output, runner IDs, and run-specific image tags do
not define a failure. Kasm release tags count as run-specific because they
contain the run number. The random `ndenv` account names of the multiuser Slurm
check are ignored too. Missing, oversized, incomplete, or unrecognized diagnostics
remain specific to the run and attempt. A different SHA or failure bundle can
create a separate incident even when a human later identifies a shared cause.

Diagnosis reads only the output of the failed steps. A job log over 16 MiB
counts as oversized. Image check logs reach 6.8 MB because they include the
image build. The log is untrusted, so no part of the parsing may take
quadratic time.

GitHub reports step times in whole seconds, so times alone cannot separate a
step from its neighbors. Except for the runner's own setup and cleanup steps,
every step that ran prints one top-level `Run` header. The reporter gives the
n-th of these steps the output from the n-th header up to the next one. The
diagnosis counts as incomplete if the numbers of steps and headers differ, if a
header is outside its step's time, if the start and end markers of composite
actions do not pair up by ID, or if the failed step's output has no exit line or
contains a line without a time from the step. In a composite action, all
parts around the last exit line must have failed the step, and no other part.
Notebook reports validate their own step headers instead.

A job whose recorded steps include no failed one also stays specific to the run,
because a failure in its log can be one that the job tolerated. So does a job
with a cancelled or unfinished step. A log over 1 MiB also needs step times and
the runner's closing line, `Cleaning up orphan processes`. Without that line,
the log is cut off.

A pytest report identifies a failure only if its summary lists as many failures
as its last line counts. After a pytest or Trivy report, the step's exit line
must follow with an exit code of that tool. Pytest reports with different exit
codes are different failures. Only the image test's container log and Trivy's
version notice can come in between, and they are not compared. After any other
output, the step can have failed for another reason, so the diagnosis counts as
incomplete. The same applies if the step has another `##[error]` line outside the
pytest report. For Trivy, such lines are compared.

A CVMFS mount failure is the one exception to the SHA rule. When the client
consistently reports one failure on the mirror's side of the manifest download,
such as `host serving data too slowly`, the diagnosis is marked `remote:`. If
every failed job in a run has that mark, later runs with the same bundle join
the same issue even after `main` moves. Each occurrence keeps its own SHA, and
recovery must descend from all of them. DNS, proxy, URL, corrupt-data, mixed,
and inventory failures stay specific to the run.

Such an issue gets one automatic repair. Later failures are recorded on it but
do not start another agent. If the first dispatch failed or repair was disabled,
the next failure starts the repair. A different set of failed mirrors, a
different error, or a new outage after recovery opens a new issue with its own
repair.

The `remote:` mark groups repeats of one symptom. It does not prove an external
cause: a wrong port or path in the mirror list can also produce
`host returned HTTP error`. If the cause changes but the error does not, no new
agent looks at it. To request another investigation, run the **Agentic issue
repair** workflow manually with the issue number.

Bot-authored first-line run markers and reserved versioned records establish
ownership. Each episode retains its origin and failure observations, with
per-attempt comments linking every affected run. Existing run, attempt, and
dispatch receipts remain valid. A particular legacy report can be adopted when
its exact attempts reconstruct the same complete identity. Manually closed
reports do not establish recovery and are not automatically reopened. Exact
run ownership, including legacy reports, takes precedence over a matching open
failure signature. Delivery order cannot move a recorded attempt to a newer
episode or invalidate its dispatch receipt or existing owned proposal.

A successful completion closes an incident only when one exact attempt proves
that every failed job and step passed. Scope must match, execution must start
after every covered failure completed, and the revision must be identical to or
a verified descendant of every failed revision. Missing, skipped, cancelled, or
ambiguous checks leave the incident open. The reporter saves recovery proof
before closing, so a retry can finish an interrupted close. A later failure
starts a new episode. Replayed historical attempts retain their original owner.

For delayed delivery, the reporter queries one page of at most 100 completed
runs for the same workflow and branch since the relevant failure. It also
queries known run IDs because reruns retain their original creation dates.
At most ten known runs and ten exact attempts are examined. Missing pages,
metadata, or a reached bound leave an explicit incomplete-history notice and
cannot prove recovery. Later completion events and redelivery can reconsider
an open report. Reporter runs queue by workflow ID with cancellation disabled.

An owned open PR suppresses repair only with a matching first-line canonical
issue marker and, when present, the exact episode binding. User-authored PRs,
foreign heads, quoted markers, and bindings to old episodes do not count.
The reporter records each occurrence before checking PR coverage or dispatch
receipts. Failed dispatch remains retryable. A crash after GitHub accepts a
dispatch can repeat delivery; whole-issue worker concurrency and publication
rechecks prevent duplicate proposals.

The issue workflow delegates investigation, implementation, and validation to
[`agentic-worker.yml`](../../.github/workflows/agentic-worker.yml). There is
no separate manual handoff between diagnosis and fixing. A confirmed defect
with a feasible fix leads to a draft PR. A task with no justified code change
reports its evidence or blocker.

### Incident repair scope

Many workflow incidents report the state of an external service rather than
of this repository. The [CVMFS health workflow](cvmfs.md#cvmfs) checks every
selectable mirror, so a mirror that falls behind replication or is briefly
unreachable fails its job until it recovers. Such a failure is not by itself
evidence of a repository defect. The worker prompt therefore directs the agent
to return `no_change` with its evidence for remote unreachability, lag, stale
revisions, or incomplete inventories. A repository change requires a
demonstrated defect, such as a wrong hostname, port, path, checker, or selector,
or an explicit maintainer decision to decommission the endpoint. A pass of the
same check from another endpoint, runner, or attempt is evidence about the
cause, not proof that the failing endpoint's configuration is correct.

A repair must not make the original check pass by removing the endpoint,
skipping or disabling the check, or loosening its thresholds, retries, or
grace periods. Removing a temporarily lagging mirror also removes a fallback
that users could select after it recovers. Proven repository defects remain
eligible for an ordinary fix.

Only a maintainer can pause a check, for a mirror shutdown they announced. The
pause is dated and ends by itself; see [CVMFS](cvmfs.md#cvmfs).

Recovery is unchanged: the incident stays open until the original checks pass.
Every default-branch failure still dispatches the worker, except a repeat of a
[grouped CVMFS mount failure](#events-lead-to-a-reviewable-result). The worker
does not infer an external cause from the share of failed matrix jobs. A single
lagging mirror and a defect affecting one hostname can both fail exactly one
job.

[`agentic-maintenance.yml`](../../.github/workflows/agentic-maintenance.yml)
uses the same worker for five weekly categories: updates, security, dead code,
test coverage, and structural refactoring. The 04:23 UTC weekday schedule selects those categories in the listed order. Each task creates at most one coherent improvement and
skips a category with an existing owned open PR.

[`agentic-review.yml`](../../.github/workflows/agentic-review.yml) handles
CodeRabbit feedback on generated PRs once a review is requested with
`@coderabbitai review` (either by the publisher using `AGENTIC_CI_TOKEN` as a
human user PAT or manually by a maintainer; the publisher never posts ignored
bot review requests with `GH_TOKEN`). It validates findings against the latest
head and uses the worker to update that branch. A PR permits at most three
automatic follow-up commits. Human review owns readiness and merging.

## Preparation, execution, validation, and publication

Hosted preparation collects the task context and a known repository revision.
Preparation runs only when `AGENTIC_ENABLED=true`; the manual runner-readiness
workflow checks deployment prerequisites before activation.
Issue text, review comments, and failure logs remain data. The worker's trusted
task markers must occupy the first line; quoted markers cannot suppress other
issues. Context sections have explicit size budgets and truncation notices,
so unrelated PR descriptions cannot exhaust the prompt. The worker's trusted
control code is separate from the checkout the model can edit. Actions checkout
steps always use the default branch. The controller fetches validated full
candidate SHAs as Git objects and checks out the candidate only before isolated
execution; it never executes candidate scripts in the hosted publisher.
Failure evidence samples the root and latest exact attempts, with an explicit
omitted-run count. Every failed job is queried, including jobs after an
unavailable log. Run, job, and step metadata use allowlists. The shared
`failure_evidence` budget is 40,000 ASCII-escaped JSON characters, including
metadata and notices. Each job contains separate diagnostic sections and a
tail for every failed step. Step attribution uses exact CLI step prefixes or
unique job-step time ranges. Lines without unique attribution, including
overlapping boundary seconds or missing timestamps without a known CLI prefix,
remain explicitly unattributed. Error text never determines a step name.
Known successful-step output is omitted with a line count. Unavailable logs
remain named on the job and each failed step.

Job and failed-step identities receive space before long logs. The packer
shares the remaining budget across step slots, then across separate diagnostic
sections within each slot. Large sections preserve their beginning and end,
alongside each step's tail. Pytest assertions, failed-test summaries, Trivy
finding rows, and substantive errors precede cleanup tails. Omitted diagnostic
sections and shortened tails have explicit counts or notices. If the manifest
itself cannot fit,
the record names the exact omitted job and step counts and links the source
attempt. Generic context trimming does not trim packed failure evidence again.

The agent job runs on a GitHub-hosted `ubuntu-latest` runner. It starts a
host-side Unix-socket reverse proxy (`HostLLMProxy`) and invokes
`opencode run --standalone --auto --format json` in a disposable
`--network=none` Docker container. Global Actions concurrency
(`neurodesktop-agentic-worker`) serializes candidate jobs to bound concurrent
API spend. Jobs have finite execution bounds.

The agent container receives a checkout, read-only control scripts, and a
private Unix socket at `/proxy/llm.sock` connected to the host proxy. It never
receives any API key (neither in environment variables nor in mounted files),
any GitHub publication token, any `/output` mount, or the Docker socket.
Docker runs the container with `--network=none`, `--read-only`,
`--cap-drop=ALL`, `no-new-privileges`, read-only `/workspace/.git`, and default
seccomp and AppArmor profiles. Inside the container, `/control/llm_bridge.py`
bridges local `127.0.0.1` loopback requests to `/proxy/llm.sock` so OpenCode
can reach only the host proxy's allowlisted HTTPS inference endpoints
(`/v1/responses` or `/v1/chat/completions` on `api.openai.com`, or
`/v1/messages` on `api.anthropic.com`), while direct external TCP/UDP/DNS,
host loopback listeners, and disallowed proxy methods or paths remain denied.
In-container loopback TCP and `/tmp` Unix-socket test fixtures (such as local
HTTP servers, sshd, code-server, and Xvfb) work directly inside the container's
isolated network namespace. Before each model run, a credential-free Docker
probe checks those restrictions using the actual image and a dummy local
upstream, allowing 120 seconds per attempt with one retry on timeout (never on
non-zero exit) and recording container state and bounded output tails on
timeout. The controller reconstructs
the candidate from its exact patch in a clean checkout. A second container
validates that checkout with no account credentials and no network. Its
default-branch test suite was snapshotted before the model ran and is mounted
read-only. Review tasks snapshot that trusted validation baseline from the
merge-base of the default branch and the PR head, keeping the frozen suite on
trusted default-branch history without failing on unrelated tests merged after
the PR branched.
It exercises the patched sources before the candidate suite runs, using
trusted pytest configuration. Both suites run with the patched checkout as
the working directory, so relative source paths resolve there while frozen
tests and their configuration remain independent of candidate pytest controls.
Captured output is limited to 8 MiB per stream;
overflow and timeouts terminate the command. The
validation record includes the patch hash and retains bounded failure logs.
Both the frozen and candidate suites retain their own exit status, elapsed
time, and bounded output. A failure in the first suite does not prevent the
second suite from running or disappear behind its output. Missing tools,
test failures, and interrupted validation remain failures; a failed unchanged
checkout is not automatically classified as an environment problem.
Each suite has a 1,500-second deadline, an 8 MiB output limit, and an 8 KiB
retained output tail. These limits leave time for both reports beneath the
controller's 3,120-second validation deadline, which in turn fits the job
timeouts. The suite takes about 900 seconds on the self-hosted runner, roughly
twice as long as on a GitHub-hosted runner, so size these limits from
self-hosted timings and raise them together. A timeout or output overflow
terminates that suite's process group and still fails validation.
When a suite's leader exits, the validator kills remaining processes in its
group and drains buffered output for at most one second. It retains the leader's
exit status so a child holding the output pipe cannot turn a completed suite
into a timeout.
This separates the agent's own test claims from the checks that authorize
publication.

Hosted publication reads `task.json`, `result.json`, `change.patch`, and
`validation.txt`, then writes a task branch and opens or updates its draft PR.
Raw Codex stdout and authentication state are excluded from artifacts. The
publisher owns GitHub write credentials. Patches are bounded and cannot add
credential paths, Git metadata, symlinks, or submodules. Proposed workflow
changes do not replace the current run's separately prepared controller.
The publisher rejects a stale target rather than overwriting a newer change.
A review whose PR closed or merged during execution ends successfully with a
`superseded` step summary before changing PR text, posting comments, or pushing
commits. This applies to change, no-change, and blocked outcomes, including
incident-linked reviews.
For change outcomes, the publisher refreshes PR state after listing open PRs
and before applying the patch, so closure during that lookup also supersedes
the review.
A review whose PR branch moved during the run ends successfully with a
`superseded` step summary without pushing, changing PR text, or commenting
across change, no-change, and blocked outcomes; CodeRabbit's summary of the
newer push starts its review.
Rerunning a failed publisher reconciles the same task branch and PR. Rerunning
preparation skips an issue with an existing owned open PR. That distinction
matters when publication failed after creating the PR. An unconditional
cleanup step removes the recorded execution container after cancellation or
failure.

Workflow-incident proposals use `Tracks` links. The publisher rechecks the
trusted incident binding, open state, eligibility labels, and owned PRs before
publication. It neutralizes generated closing references in the title, body,
and commit message, including review follow-ups. Each closing keyword must
directly precede a reference to that incident, with an optional colon.
References to other issues or repositories retain their own closing keywords,
including mixed lists in one sentence. Diagnostic improvements do
not close the original incident. Reused proposals and review follow-ups also
reconcile the saved PR title and body through PATCH, preserving task markers,
episode bindings, and other content. The publisher reads current ownership and
incident eligibility before changing the saved text. Retries after an accepted
PATCH read the saved result and do not repeat an already completed change.
Pending validation names the original checks;
only the reporter's verified recovery establishes success. Ordinary human
issue proposals retain their `Fixes` footer.

The PR API retains `GITHUB_TOKEN` so generated PRs have the expected bot
author. Optional `AGENTIC_PUSH_TOKEN` authenticates initial and review pushes,
including workflow changes, with repository Contents and Workflows write
permissions. Optional `AGENTIC_CI_TOKEN` creates a later empty commit for
ordinary CI and posts the `@coderabbitai review` comment as a human user account
so CodeRabbit honors the trigger on bot-authored draft PRs; if `AGENTIC_CI_TOKEN`
is unset or refused for authentication or permissions (HTTP 401/403/404,
excluding rate limits), the publisher logs an allowlisted warning and skips
posting rather than leaving an ignored bot comment, while deduplicating against
`github-actions[bot]` and trusted repository authors (`OWNER`, `MEMBER`,
`COLLABORATOR`). Both tokens remain in the hosted publisher.

For workflow changes, the publisher seeds the branch at the trusted base
using `GITHUB_TOKEN`, then includes `[skip ci]` in the token-authenticated
candidate push. The CI helper refuses to trigger checks when the cumulative
PR diff changes `.github/workflows`. Those checks wait for maintainer review.

Checkout tests gate draft publication. Image-specific checks that cannot run
in the offline validator remain explicit pending work in the draft, following
[Testing](../testing.md). A green worker job is not evidence that those image
checks passed.

## API-key authentication and remaining trust

Each worker run builds `neurodesktop-agentic:opencode-2.2.5` from the trusted
[`config/agentic/Dockerfile`](../../config/agentic/Dockerfile) on
`ubuntu-latest`. The controller's `stage` command assembles a narrow build
context from that trusted checkout, including `requirements-quality.txt`,
`scripts/install_quality_tools.sh`, and the locked JavaScript lint and launcher
frontend package manifests. The preparation artifact carries these inputs separately
from the candidate checkout. `WORKER_UID` and `WORKER_GID` build arguments
create the runner's identity inside the image. The image pins OpenCode CLI
`2.2.5`.
The build rejects a different installed CLI version. Renovate updates the
installation pin and the matching version check together.

The trusted image build also installs the unit-test workflow's Python, system,
and pinned DOM dependencies, including JupyterHub, NIfTI support, and ACL tools,
as well as the offline code-quality tools (`ruff`, `mypy`, `shellcheck`,
`shfmt`, and `actionlint` via `requirements-quality.txt` and the checksum-verified
`scripts/install_quality_tools.sh`). `RUFF_CACHE_DIR` and `MYPY_CACHE_DIR` point
to `/tmp` so running Python quality checks does not leave untracked cache directories
in `/workspace`.
It includes the C compiler, C and X11 development headers, Xvfb, and `xrandr`
needed by the native helper tests. Locked ESLint and launcher frontend dependencies
are installed with lifecycle scripts disabled under `/opt/javascript-lint` and
`/opt/neurodesk-launcher`. The trusted validator's `--prepare-workspace` command
links those image-owned dependency trees at the checkout's expected
`tools/javascript-lint/node_modules` and `extensions/neurodesk-launcher/node_modules`
paths before OpenCode starts. After `git clean` and patch reconstruction, the offline
validator recreates the ignored links for both test suites. Neither setup installs packages
selected by candidate manifests or follows redirected checkout directories.
The worker uses Python 3.15 and also exposes it at `/usr/bin/python3` for launcher
shebangs. Checkout CI uses Python 3.15; the offline canary validates the worker's
interpreter separately.
`NEURODESKTOP_LAUNCHER_TEST_NODE_MODULES` points both validation suites to the
image-owned DOM packages. Dependency downloads happen during the image build;
validation remains offline and credential-free.

The `canary` command validates a disposable unchanged clone through the same
credential-free Docker path and frozen-suite runner used for candidates. It
does not modify the caller's checkout or make a model request. Both the manual
readiness workflow and the unit-test workflow build the staged worker on
`ubuntu-latest` and run both `check_agentic_sandbox.py` and this check. A
failure writes the bounded report for artifact upload and emits the same report
in the credential-free step log so workflow incidents retain the failing suite
detail. The required `pytest tests/unit` context gates both the
checkout unit job and the offline canary, so a failing canary blocks merge.
The canary result applies to the tested source revision and worker image;
an API-key setup check alone does not establish test readiness.
Both workflows run unconditional cleanup through the staged controller before
uploading canary evidence, including after cancellation or failure.

`AGENTIC_MODEL` defaults to `openai/gpt-5.6-sol` and accepts either
`openai/<model>` or `anthropic/<model>` (with an optional `#variant` suffix).
`OPENAI_API_KEY` and `ANTHROPIC_API_KEY` are provided only to the candidate
execution step (and to the final readiness check in manual readiness) as GitHub
Actions repository secrets; they are popped from the host environment before
subprocesses start and never passed into the agent container, `prepare`,
`publish`, `report_failure`, `check_agentic_sandbox.py`, `canary`, or the
offline validation container.

Docker separates agent execution from unrelated host resources and the GitHub
publisher using `--network=none`, `--read-only`, `--cap-drop=ALL`,
`no-new-privileges`, and default seccomp and AppArmor profiles (no unconfined
container options or host sysctl changes are required). The host-side reverse
proxy injects the provider key outside the container and rejects all methods
and paths outside the provider inference allowlist. The automatic probe
verifies that boundary before every model run.

The controller parses OpenCode's `--format json` output on the host, validates
the structured result against the result schema, scans both `change.patch` and
`result.json` for the exact API key value as defense-in-depth, and shuts down
the host proxy before offline validation starts.

The agent container also enforces an internal 5,350-second timeout. When the
agent container fails or times out, the controller classifies the exit status
and final stderr error line against a fixed allowlist (workspace preparation,
CLI/auth startup, API auth/scopes/quota/model/rate-limit/4xx/5xx, network
errors, output limits, and fatal container signals) and raises that allowlisted
reason without emitting raw subprocess output or credentials. The Actions
cleanup step removes any remaining task container when the job can still finish
its steps.
