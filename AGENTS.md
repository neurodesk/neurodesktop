# AGENTS.md

## Delivery workflow

1. Keep changes scoped to the request, add appropriate feature tests, and update
   affected documentation. Update AGENTS.md when agent instructions change.
2. Read [testing](docs/testing.md) before changing tests. Run the full unit suite
   and required subsystem checks; test fixes before reporting success. Default
   to `tests/unit/`, using `tests/container/` for checks that need a running image.
   Execute the subject; reserve source assertions for packaging contracts.
   Run `bash scripts/check_quality.sh all` with the dependencies described in
   [code quality checks](docs/testing.md#code-quality-checks) before delivery.
3. Commit and push a branch, then open or update its PR with the change summary
   and validation results. Stay with it until review and CI finish.
4. After each push, read all bot review summaries and inline comments. Fix and
   test actionable findings; reply with evidence for inapplicable findings.
   Resolve threads after addressing the feedback.
5. Merge without another confirmation once the latest commit passes all
   applicable tests and CI, bot reviews finish, feedback is addressed, required
   approvals are satisfied, and the PR is mergeable. Respect branch protection;
   pending, cancelled, or missing required checks do not satisfy this gate.
6. Report the PR link, validation results, and merge status. If access or another
   blocker prevents creation or merge, identify it and leave the PR open.

## Documentation

- Follow the [wiki conventions](docs/index.md#conventions). Keep current behavior
  in reference pages and historical records under [docs/designs/](docs/designs/index.md).
- For subsystem changes, read [architecture](docs/architecture.md) and its
  relevant subsystem page. For runtime or build variables, read
  [environment variables](docs/environment-variables.md).
- Preserve `docs/architecture.md`, `docs/testing.md`, and
  `docs/environment-variables.md`; tests and agent workflows reference them.

## Subsystem safeguards

- When changing `config/agents/AGENTS.md`, append the outgoing revision's
  SHA-256 to `config/agents/agents_previous_seeds.sha256` so unedited workspace
  seeds refresh; run `pytest tests/unit/test_agents_guidance_seed.py`.

- When changing the root image's base tag or direct package pins, run
  `python scripts/audit_image_versions.py` for the live release report and
  `pytest tests/unit/test_audit_image_versions.py`. The Dockerfile owns current
  versions; keep only package authority and compatibility policy in the audit
  catalog. A complete upgrade still requires a built-image inventory and the
  subsystem checks selected by the changed packages.
- Use [`docs/architecture.md`](docs/architecture.md) for project architecture,
  startup flow, and directory layout; it links to one page per subsystem
  under [`docs/architecture/`](docs/architecture/), including
  [build-time behavior](docs/architecture/build.md).
- Use [`docs/environment-variables.md`](docs/environment-variables.md) for
  supported runtime and build environment variables.
- The optional Kasm image lives in `config/kasm/`. Build it on an existing
  Neurodesktop image and run `bash scripts/verify_kasm_image.sh IMAGE` after
  runtime changes; see [`docs/architecture/kasm.md`](docs/architecture/kasm.md).
- Kasm release preparation uses `scripts/prepare_kasm_submission.py` and
  `.github/workflows/release-kasm.yml`. Run `pytest
  tests/unit/test_kasm_submission.py tests/unit/test_kasm_release_workflow.py` after
  packaging or release workflow changes. The manual release workflow publishes to
  GHCR by default; clear its `publish` input for a dry run. See
  [`docs/architecture/kasm-publishing.md`](docs/architecture/kasm-publishing.md)
  for publication gates; generated metadata does not establish official-store
  acceptance or full Kasm platform compatibility.
- `docs/architecture.md`, `docs/testing.md`, and
  `docs/environment-variables.md` are referenced by path from tests and the
  agent workflows; do not move or rename them.

- An external endpoint that is unreachable, lagging, or incomplete is not by
  itself a repository defect. Do not remove a CVMFS mirror or other endpoint,
  skip its check, or loosen thresholds, retries, or grace periods to make an
  incident check pass. Change the repository only for a demonstrated defect,
  such as a wrong hostname, port, checker, or selector, or for a maintainer's
  explicit decommission decision; otherwise report the evidence. See
  [incident repair scope](docs/architecture/agentic-workflows.md#incident-repair-scope).

- Image workflows must test and scan run-specific candidates before promoting
  architecture, date, or latest tags. Preserve native arm64 runtime coverage,
  pin all checkouts to the run SHA, and install test cleanup before startup.
  See [image release validation](docs/testing.md#image-release-validation).

- Coding-agent CLI upgrades must pass the installed-image T3 and ACP initialization
  probes; check adapter dependency ranges and record any deliberate exception
  with `CODEX_ACP_RANGE_EXCEPTION` matching `CODEX_CLI_VERSION`.

- Preserve the restricted `GRANT_SUDO=packages` default (package-only `apt` and
  home/storage-scoped `sudo rm` via `secure_path`) and private VS Code socket.
  For startup privilege or desktop credential changes, follow
  [the security contract](docs/architecture/desktop.md#credentials-and-service-access)
  and run `tests/unit/test_startup_security.py` plus the installed-image checks
  in `tests/container/test_security_policy.py`. Keep root initialization outside
  the notebook user's sudo allowlist. Provider credential injection must validate
  the exact HTTPS authority, including during endpoint changes.

- For webapp or startup-page launcher changes, follow the catalog, exclusions,
  ordering, and heading-icon rules in [Webapp system](docs/architecture/webapps.md).
  Cover launcher re-renders with DOM regression tests.

- Startup changes must preserve workspace quarantine, default restoration and
  ownership repair, and interactive NBI refresh. Keep boot-time NBI setup free
  of live-server probes. Deferred CVMFS and Slurm run independently after the
  actual Jupyter endpoint answers; cover custom ports and base paths with the
  [startup regression tests](docs/testing.md#startup-performance-regressions).
  Root hooks must not change files under `HOME` by path, because the notebook user
  can replace any path there. Use `config/jupyter/prepare_home.sh`, which runs as
  that user, or open directory descriptors as `startup_security.py cvmfs-cache` does.
  Keep root startup on system programs only and run
  `pytest tests/unit/test_root_startup_path.py` plus
  `bash scripts/verify_root_startup_path_image.sh IMAGE`.

### T3 Code

- T3 Connect changes must preserve Jupyter authentication/XSRF, keep device codes
  transient and OAuth credentials out of browser responses/logs, and distinguish
  a saved link from a reachable tunnel. Cover cancellation, active-chat restart
  protection, expired authorization, and delayed relay routing. T3 provider tests
  must exercise the initialization probe with the image-owned provider path
  for both fresh modern defaults and migration of the exact legacy default.
  Exercise a complete Codex turn with the default permissions served by T3.
  Preserve explicit permission choices and provider update preferences.

- Seeded T3 provider instances must keep the user's own instances and configured
  `providers.<driver>` entries intact, and must carry an explicit envelope
  `enabled` flag for any driver T3 ships disabled. Confirm that default against
  the pinned T3 release whenever the seed table changes; the flag is static
  data, not a runtime lookup. Set `config.setupMode` to `existing` for bundled
  Codex and preserve explicitly chosen setup modes. Keep T3's own default-off
  bookkeeping distinct from a user decision, and promote a legacy
  `providers.<driver>` entry only for a driver an earlier image wrote one for.
  Cover T3's OpenCode start contract with a semantic `--version`, the `serve`
  announcement line, and the password-authenticated `/api/info`. Other agents
  use the ACP probe.

- T3 relay DNS fallback must remain limited to credential-free HTTPS session
  probes on `*.t3coderelay.com`, use public addresses, and retain TLS validation.

- T3 environment naming must preserve environment IDs, credentials and custom
  aliases. Learn public hostnames only from configured public URLs or an
  authenticated, XSRF-protected request; never restart an active chat to rename.

- T3 startup error reporting must allowlist safe fields and discard raw child
  output. Cover quota detection through the real subprocess boundary and reset
  stale errors on restart; do not infer a quota from the environment count.

- Embedded T3 chat file links must use Jupyter's default document handler for
  paths inside the server root. Preserve iframe reload/disposal cleanup and
  leave external links, downloads, and modified clicks alone. Cover routing
  with DOM tests that prevent T3's own preview handler from running.
