---
title: T3 Code remote access
description: T3 Code in JupyterLab, server lifecycle, provider paths, persistent
  state, and desktop connection procedures
parent: ../architecture.md
status: current
last-reviewed: "2026-12-13"
---

# T3 Code remote access

Part of [Architecture](../architecture.md). The image includes a pinned T3 Code
server. A Jupyter Server extension owns it as the notebook user and starts it on
demand by default (keeping idle containers ~350 MiB lighter) unless eager startup
is requested or required for remote desktop access.

## Open inside JupyterLab

Choose **scigent.ai** in the JupyterLab launcher's **Neurodesk** section. It opens
a main-panel tab immediately, starts the supervised T3 process on demand if it is
idle (`POST /neurodesk-t3-start`), waits for readiness, pairs a browser session,
and loads the installed web application. Reopening the launcher focuses the
existing tab and, if the container restarted underneath a surviving tab, restarts
the sidecar and reloads the frame. Closing the tab leaves the Jupyter-owned T3
process running for the lifetime of the container (there is no idle shutdown).

Ordinary clicks on absolute workspace file links in T3 chat open the file in
JupyterLab with its configured default document handler. Directories open in
the Jupyter file browser. This includes NIfTI files that T3 cannot preview.
The launcher attaches a capture listener to the same-origin T3 iframe and
reattaches it after reloads; closing the panel removes the listener. Paths
must be inside Jupyter's configured server root. External links, downloads,
and modified clicks keep their existing behavior. T3's own file explorer
continues to use its internal preview pane.

The launcher connects using your existing Jupyter login. It establishes T3's
browser session automatically; no terminal command or pairing token is needed.
The one-time credential stays on the server, and the browser receives only an
HttpOnly session cookie scoped to the T3 route. Existing sessions are reused.
Provider authentication still belongs to the container, as described
[below](#providers).

This route requires only the Jupyter endpoint, including its existing HTTPS
and JupyterHub user prefix. It does not require Tailscale or a separately
published T3 port. Leave `NEURODESKTOP_T3_CODE_HOST` at its loopback default
when using only JupyterLab. The launcher reports when the sidecar is still
starting. The supervisor requires an HTTP response from T3's local environment
endpoint before reporting readiness; a listening TCP port alone does not mean
startup has finished.

If every start attempt fails, the **scigent.ai** tab displays **Retry SciGent**
inline. It restarts only the T3 process group with a fresh retry budget. Jupyter
kernels, terminals and open notebooks keep running. Retry has no effect while T3
is starting or ready, so it cannot interrupt an active chat. See
[Lifecycle and state](#lifecycle-and-state) for the retry budget.

The server extension authenticates `/neurodesk-t3/` and proxies HTTP and
WebSockets to its supervised process. It strips Jupyter credentials before
forwarding requests and scopes T3 session cookies to that route. The pinned
T3 client assumes root-relative URLs, so the proxy adapts its router, asset
loader and file URLs, with a transport adapter running only inside the T3
frame. T3 blocks framing by default. For the adapted application shell the
proxy changes the pinned frame policy to allow only the same origin. File
previews, sign-in callbacks and unfamiliar policies retain their original
restrictions. Upstream anchor changes fail explicitly. Adapted assets are
not cached as immutable files. Desktop access uses the unmodified client.

JupyterHub 6 applies XSRF checks to CORS-mode GET requests, including native
JavaScript module imports. These imports cannot attach the fetch adapter's
XSRF header. The proxy accepts authenticated GET/HEAD requests for static
JS, CSS, WASM bundles and the manifest when the browser supplies
`Sec-Fetch-Site: same-origin`. Other origins, API requests and writes retain
Jupyter's XSRF checks. The manifest also uses `crossorigin="use-credentials"`
so its request carries the Jupyter login cookie. Without this handling, the
entry module loops through Hub login redirects and T3 stays on its splash screen.
Bundle names can contain dots before the build hash, such as
`BranchToolbar.logic-QOG-LgPV.js`; these transitive imports need the same
handling. The image browser test also runs with Hub's GET XSRF policy to
exercise the complete startup module graph.

## Connect through a published Docker port

Publish T3 only on the Docker host's loopback interface. Use host port 3774
to avoid conflicting with the desktop app's local server on port 3773;
the container server still listens on port 3773:

```bash
docker run \
  -e NEURODESKTOP_T3_CODE_HOST=0.0.0.0 \
  -p 127.0.0.1:8888:8888 \
  -p 127.0.0.1:3774:3773 \
  neurodesktop:latest
```

The repository's [`build_and_run.sh`](../../build_and_run.sh) uses these T3
settings in its normal interactive mode.

After Neurodesktop starts, open a JupyterLab terminal and mint a one-time
pairing link for the address your desktop reaches:

```bash
t3 auth pairing create --ttl 5m --base-url http://127.0.0.1:3774
```

In the T3 Code desktop app, open **Settings → Connections → Add environment**
and paste the printed `Pair URL` into the **Host** field; it fills in the host
and the pairing code. Each new desktop device needs a fresh link. `t3 pair`
mints the same kind of token, but builds its URL and QR code from the
container's own address, which the desktop cannot reach.

If Docker runs on another machine, forward the host's loopback port through
SSH before pairing:

```bash
ssh -N -L 3774:127.0.0.1:3774 user@docker-host
```

## Connect through Tailscale inside the container

The image includes `tailscale` and `tailscaled` in `/usr/local/bin` for amd64
and arm64. The Dockerfile downloads the pinned official static archive,
verifies its architecture-specific SHA-256 checksum, and installs only those
two binaries. It does not install a system service or start a daemon.

For a Kubernetes pod without a public IP, run Tailscale as the notebook user
in [userspace mode](https://tailscale.com/docs/concepts/userspace-networking).
This needs no sidecar, `/dev/net/tun`, or network administration capability.
The pod must permit outbound access to Tailscale's coordination and relay
services; see [Tailscale firewall requirements](https://tailscale.com/docs/reference/faq/firewall-ports).
Your desktop must also be connected to the tailnet and allowed to reach this
device by its access policy.

T3 starts on demand by default. Its default host, `127.0.0.1`, works for this
setup: open **scigent.ai** in the JupyterLab launcher before running the wizard
(or while the wizard is waiting), or set `NEURODESKTOP_T3_CODE_STARTUP_MODE=eager`
in the Jupyter server's launch environment for unattended restarts. In a
JupyterLab terminal, run the guided setup as the notebook user:

```bash
neurodesk t3
```

The [setup script](../../scripts/t3_neurodesk_setup.py) checks T3, starts a
userspace daemon in the background, guides browser login, and configures
private HTTPS access. It prints the private `https://…ts.net` address and a
command to test from your desktop. After you confirm that the desktop reaches
the same T3 environment, it prints one pairing link to paste into the **Host**
field of **Settings → Connections → Add environment**, which fills in the host
and the pairing code. It builds that link with `t3 auth pairing create
--base-url`, not `t3 pair`, because `t3 pair` builds its URL and QR code from
the container's own address, which no desktop can reach. Login links and
pairing links appear only in your interactive terminal; the script does not
save them to a log.

Rerun the command after a container restart. It reuses the saved login and
matching Serve configuration.

The container's hostname is its container ID, so a recreated container would
join the tailnet under a new name and every address printed by an earlier
setup would stop resolving. Setup therefore names the device `neurodesktop`
once, which keeps its address stable across restarts. Use
`--tailscale-hostname` for a different name, or pass an empty value to keep
the name Tailscale chooses. Tailscale appends a suffix when the name is
already taken in the tailnet; that assigned name is stable too, so setup
keeps it.

Tailscale answers only on the name a device holds now, so a Serve endpoint
left under an earlier name resolves nowhere. Setup reports such an endpoint as
superseded and configures the current name instead of offering an address the
desktop cannot reach. It leaves the old entry in place; clear it with
`tailscale serve reset` when nothing else uses Serve. Setup refuses to
overwrite a different service on port 443 or continue with public Funnel
access enabled. If you stop before
pairing, the daemon and completed Tailscale setup remain available. A daemon
started by this script survives closing the terminal; a reused, manually
started daemon keeps its original lifecycle. To disconnect this device from
the tailnet, run
`tailscale --socket=/tmp/tailscale-$(id -u)/tailscaled.sock down`.

For a local check without login prompts, configuration changes, or tokens:

```bash
neurodesk t3 --check
```

This checks local configuration, not reachability from the desktop. The
wizard uses `NEURODESKTOP_T3_CODE_PORT` and `NEURODESKTOP_T3_CODE_HOME` when
set, with defaults `3773` and `~/.t3`. Use `--port` and `--base-dir` if the
terminal does not inherit the server's settings. Tailscale state defaults to
`~/.local/state/tailscale`, and the socket to
`/tmp/tailscale-$(id -u)/tailscaled.sock`. Use `--state-dir` and `--socket` for
a separate instance. Keep state on persistent storage and give concurrent
instances separate state directories. The wizard leaves T3 startup to the
Jupyter extension. If T3 is unavailable after Jupyter starts, check the
Jupyter server log before rerunning setup.

### Manual setup

To run the same steps yourself, start the daemon in the foreground:

```bash
install -d -m 0700 "$HOME/.local/state/tailscale" "/tmp/tailscale-$(id -u)"
tailscaled --tun=userspace-networking --port=0 \
  --statedir="$HOME/.local/state/tailscale" \
  --state="$HOME/.local/state/tailscale/tailscaled.state" \
  --socket="/tmp/tailscale-$(id -u)/tailscaled.sock"
```

Keep that terminal running. In a second terminal, authenticate and configure
the private HTTPS proxy:

```bash
tailscale --socket="/tmp/tailscale-$(id -u)/tailscaled.sock" up \
  --accept-dns=false --hostname=neurodesktop
tailscale --socket="/tmp/tailscale-$(id -u)/tailscaled.sock" serve --bg http://127.0.0.1:3773
t3 auth pairing create --ttl 5m --base-url https://<name>.ts.net
```

Follow the login link from `up`. If prompted by `serve`, enable HTTPS for the
tailnet. Use the `https://…ts.net` name that `serve` printed as `--base-url`,
then paste the printed `Pair URL` into the **Host** field of
**Add environment**.
Tailscale Serve is private to the tailnet; no public ingress is required.
See [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve).

This manual setup uses an explicit user-owned socket. `t3 pair --tailscale`
expects to invoke the Tailscale CLI itself, so the commands above configure
Serve directly instead. On container restart, start the daemon again with the
same state directory. Keep that directory on the persistent home volume and
give each Neurodesktop instance its own Tailscale state directory.

## Connect through T3 Connect

On JupyterHub, the default T3 environment name is `user@hub-host`, for example
`stebo85@edu.neurodesk.org`. Named servers use `user/server@hub-host`.
The extension prefers JupyterHub's public URL settings. When these are empty,
the authenticated, XSRF-protected T3 session exchange remembers the request
hostname in `$NEURODESKTOP_T3_CODE_HOME/neurodesktop-public-host` with mode 0600.
It never uses the internal Hub API address or changes DNS.

The image supplies T3's `hostnamectl --pretty` naming probe through its private
provider PATH. Other hostnamectl commands delegate to the system executable.
T3 still honors an explicit `/etc/machine-info` pretty hostname first; desktop
connection aliases remain user-owned. `NEURODESKTOP_T3_CODE_LABEL` overrides
the generated label. Local installations keep T3's normal hostname fallback.
Existing links retain their environment ID and credentials. An idle T3 sidecar
restarts once when it learns the public hostname; active or unknown chat state
defers this until an idle session open, connection check, or normal server restart.
The extension serializes hostname updates with restarts, so updates received
during a readiness wait cannot be cleared by the earlier restart.

Choose **Setup T3 connect** in the compact bar inside the scigent.ai tab.
Desktop linking is optional; the embedded app already uses your Jupyter login.
The guided panel displays a short-lived device code and an underlined link to
`https://accounts.t3.codes/device`, which opens
T3's hosted authorization page. Approve it using the account signed into your
T3 desktop app. This grants that account remote access to the environment.

The extension runs `t3 connect link --headless` as the notebook user. A pinned,
checksum-verified relay client is installed in the image, so users do not need
a terminal or a download prompt. The supervisor sets `T3CODE_CLOUDFLARED_PATH`
to `/usr/local/bin/cloudflared` so older per-user cached clients cannot override
the security-maintained image copy. The panel waits for authorization, waits for
active chats to finish before restarting only T3, then checks that the public
tunnel reaches T3. Routing can take several minutes. Only a successful live
probe is shown as **Ready**. A tunnel that never becomes reachable ends with a
saved link and an error that names the T3 account default of 3 connected
environments. That error and the reported quota error both show an underlined
link to `https://app.t3.codes/settings/general`, where a connection that is no
longer used can be removed. If system DNS cannot resolve a `*.t3coderelay.com` tunnel hostname, the
credential-free readiness probe retries through Cloudflare DNS-over-HTTPS.
Only public IPv4 addresses are accepted, the original HTTPS hostname and
certificate validation are retained, and the system DNS configuration is
unchanged. OAuth and Jupyter credentials are never sent to the DNS service. Select the displayed environment in the desktop
app under **Settings → Connections**.

The link persists in T3's private home directory and reconnects when Jupyter
starts. **Retry** reuses saved authorization where possible; expired grants
receive a fresh code. **Cancel setup** stops the current attempt without revoking
an approved link. **Disconnect** invokes T3's unlink operation. Closing the
panel leaves an in-progress setup running; reopening it restores its state.

If the relay rejects registration because the account has reached its managed
tunnel limit, setup immediately shows the limit reported by T3 and directs the
user to disconnect an unused environment or request a higher limit from T3
support, then Retry. Signing in again does not free a tunnel. The supervisor
drains T3 output without saving or forwarding raw logs, recognizes only the
pinned quota error wording, and retains only its numeric limit. This error is
cleared on the next T3 process start so Retry can recover after capacity is freed.
The connections link is a fixed client-side destination. The panel shows it only
when the server sets `connections_url` to that exact address, and never builds a
link or markup from server text.

All controls use Jupyter authentication and XSRF protection. Device codes stay
in memory and responses are not cached. OAuth credentials stay in T3's private
store and never reach the browser or logs. The official relay is the only
recipient of the CLI access token; the subsequent public endpoint probe sends
no credentials. The adapter replaces the embedded cloud sign-in button because
T3's production Clerk application rejects self-hosted Jupyter origins.

For deployments without the launcher, set `NEURODESKTOP_T3_CODE_STARTUP_MODE=eager`
in the Jupyter server environment so T3 is already running, then use the terminal
fallback:

```bash
t3 connect link --headless
```

Then restart T3 after active chats finish. T3 Connect uses an outbound managed
connection and does not require a published port. Keep the default loopback host.

T3 Connect is the supported route for an HPC allocation when the site permits
its outbound traffic. Desktop-managed SSH to a cluster login node starts T3 on
that login node. It does not enter the Neurodesktop allocation.

## Lifecycle and state

[`neurodesk_t3_code`](../../extensions/t3-code-server/neurodesk_t3_code/)
is a Jupyter `ExtensionApp`. It owns one T3 process group and stops it when
Jupyter stops. By default (`NEURODESKTOP_T3_CODE_STARTUP_MODE=lazy`), the
sidecar stays `stopped` until a user opens **scigent.ai** (`POST /neurodesk-t3-start`)
or starts T3 Connect setup (`POST /neurodesk-t3/_connect` with `link`/`retry`).
It starts automatically on Jupyter Server boot when any of the following holds:

- `NEURODESKTOP_T3_CODE_STARTUP_MODE=eager` is set.
- `NEURODESKTOP_T3_CODE_HOST` is not a loopback address (for example `0.0.0.0`
  in published Docker port mode).
- A persisted T3 Connect link exists under `~/.t3/userdata/secrets`
  (`cloud-cli-desired-link.bin` from `t3 connect link`, or a complete,
  non-revoked native tunnel registration; a retained OAuth token left behind by
  `t3 connect unlink` does not trigger autostart).

Read-only probes (`GET /neurodesk-t3-status`, `GET /neurodesk-t3/_connect`) and
proxy requests (`/neurodesk-t3/...`) never start an idle sidecar. Once started,
T3 stays running until Jupyter stops; there is no idle shutdown.

Each start attempt has
`NEURODESKTOP_T3_CODE_STARTUP_TIMEOUT` seconds, 120 by default, to answer HTTP
before the supervisor stops that attempt. It makes up to five attempts, waiting
1, 2, 4 and 8 seconds between them, then parks the sidecar and leaves Jupyter
available. A port conflict or an unexpected supervisor error parks the sidecar
at once, so **Retry SciGent** can recover it after the cause is repaired. Readiness waiters,
including the T3 Connect restore, wait for the final outcome of the whole retry
budget rather than one attempt. `POST /neurodesk-t3-start` starts an idle
sidecar without touching active or parked ones; `POST /neurodesk-t3-retry`
starts a parked sidecar again. Both require Jupyter authentication and XSRF
protection.

The extension runs T3 only as the notebook user. It refuses uid 0 and a home
directory owned by another uid. T3 stores its database, connection identity,
and provider settings under `~/.t3`, which survives when the Neurodesktop home
is mounted.

T3 creates a one-time owner token during server startup. The extension sets
warning-only logging, disables trace output, and sends startup output to
`/dev/null`, so this credential does not enter the Jupyter or container log.
For the standalone desktop app, users create pairing tokens explicitly with
`t3 pair`. The JupyterLab launcher uses an authenticated, XSRF-protected POST
to `/neurodesk-t3/_session`. The server creates a one-minute credential using
T3's CLI and immediately exchanges it for a browser session on the supervised
server. Neither the credential nor upstream error bodies are returned to the
frontend or written to logs. A failed exchange leaves a short-lived credential
that expires automatically.

## Providers

### Codex turn startup

If Codex is signed in but T3 reports that the provider could not start the
turn, check the chat's permission selector. A managed account can allow
workspace writes while rejecting **Full access**. Choose **Auto-accept edits**
and retry the turn. This requests workspace write access and asks for approvals
on request. The account's policy still applies.

When setting up the bundled Codex provider or migrating earlier defaults,
Neurodesktop seeds **Auto-accept edits** as T3's shared default for new chats
if the profile has no explicit default. This affects new chats across providers.
Existing chats retain their permission mode. User and project overrides take
precedence.

### Updating providers in SciGent

Run `codex update` or `claude update` in a Neurodesktop terminal. Both commands
install into the user's persistent home without sudo. Refresh the provider in
**Settings → Providers** and start a new chat. Running processes keep their
current version. The bundled T3 launchers use a home CLI only when it reports
a newer stable version than the image copy. A failed or timed-out version
probe, a prerelease, or an older version falls back to the image automatically.
To undo an incompatible update, remove the user installation or set the
provider's binary path to `/usr/bin/codex` or
`/opt/jovyan_defaults/.local/bin/claude`.

For Gemini, open **Settings → Providers → Antigravity**. Enable the provider
if it was previously disabled. Install or update the runtime there, sign in
with Google or configure a Gemini API key, and refresh models. T3 uses a
compatible `agy` on the server's PATH when available. For
a standalone user installation, run `agy update` in the terminal. Leave the
binary path empty for automatic discovery and T3-managed installation.
If a previous profile names the old ACP helper, clear that custom path
before installing. T3 keeps provider credentials in the user's profile.
A separate terminal login may use a different profile.

Earlier images disabled provider update checks. Turn on **Settings →
Maintenance → Provider update checks** to check for new versions and refresh
model catalogs. Provider-settings preparation preserves this preference across
restarts.

### Provider defaults

The [provider-settings component](../../extensions/t3-code-server/neurodesk_t3_code/provider_settings.py)
prepares `userdata/settings.json` before the supervisor starts T3, using only
the settings paths from the server policy. It owns provider-instance migration
and persistence; the supervisor owns the process lifecycle. Preparation uses
one JSON read and at most one atomic replacement. It preserves the file bytes
when no provider needs seeding. Malformed documents and provider data remain
untouched.

Codex, Claude Code and OpenCode use quiet launchers set in `config.binaryPath`.
Antigravity uses T3's own runtime discovery. T3 enables Codex and Claude by
default. OpenCode and Antigravity ship disabled, so their instances carry
`enabled: true` on the instance envelope.

The bundled Codex instance uses `config.setupMode: "existing"` so T3 probes
the installed CLI and reuses its login under the notebook user's home.
Provider-settings preparation adds the mode in place to an earlier bundled
instance whose only configuration was the image's binary path. If a profile is
already set to managed mode, use **Add provider → Codex → Configure manually**
with the bundled binary path to use the CLI's login.

Seeding never overwrites a user's choice. An instance under the seed's own id,
or any instance that declares the same driver, prevents that driver's seed, and
so does a `providers.<driver>` entry that configures the driver. Preparation
still promotes the exact legacy `providers.codex` default written by earlier
images and retains that entry for backward compatibility. T3 writes
`providers.opencode.enabled` false into every fresh environment as its own
bookkeeping, so that entry and an empty one carry no user intent and do not
block the OpenCode seed.

Seeding Codex avoids T3's login-shell PATH refresh selecting an old
`~/.local/bin/codex`. An obsolete home CLI can fail the `initialize` response
schema even when the image's Codex is compatible. Provider tests must check the
actual T3 probe, including `decode-payload` failures, not merely the installed
CLI version.

T3 discovers provider commands through
[`config/agents/t3-provider-bin`](../../config/agents/t3-provider-bin/). These
quiet launchers call the selected Codex, Claude, and OpenCode binaries
without the interactive Neurodesktop wrapper output. The Codex launcher still
seeds `/opt/AGENTS.md` into its working directory through the shared
[guidance seed](coding-agents.md#analysis-workspace-contract), which also
refreshes an unedited earlier seed such as the one T3's probe leaves in `$HOME`. The OpenCode
launcher exports `NEURODESK_API_KEY` from `~/.bashrc` when the environment
lacks it. The interactive wrapper stores that key there, T3 execs the launcher
without a login shell, and the image's default OpenCode provider authenticates
with it. On first provider use, the quiet OpenCode launcher discovers Ollama
models and their context limits. Select `ollama/<model>` in T3's model picker.
No terminal OpenCode launch is needed. The default server is
`http://host.docker.internal:11434`, using Docker's host-gateway mapping.
The [shared discovery contract](coding-agents.md#opencode-terminal-wrapper)
describes deadlines, custom configuration, offline behavior, and process-local
configuration. Discovery runs only when starting a new OpenCode server or ACP
process. A native model-transform plugin applies the observation separately
after each project's settings resolve, including projects opened later in the
same server. T3 drives OpenCode 2 through its own client and supplies
`OPENCODE_PASSWORD`, which the quiet launcher passes through.
Existing chats keep their running server and selected model.

T3 reloads the login-shell `PATH` at startup, which can put the interactive
Codex wrapper before the quiet directory. When `T3CODE_HOME` is set, that
wrapper sends `codex app-server` straight to the quiet image launcher before
printing banners, rewriting config, or injecting CLI flags. This keeps the
app-server stdout stream valid JSON.

On an older image, a `decode-wire-message` provider-probe error can mean an
interactive banner entered that stream. In the remote environment's Codex
provider settings, set **Binary path** to
`/opt/neurodesktop/t3-provider-bin/codex`, then refresh the provider status.

Provider authentication belongs to the Neurodesktop instance. Configure the
remote environment under **Settings → Providers** in T3 Code. Existing CLI
authentication under the persistent home is available to the same binaries.

The desktop app can warn when its server protocol differs from the image's
pinned T3 version. Update the Neurodesktop image to update the server rather
than using T3's systemd service installer or self-update flow.

## Build and architecture limits

T3 publishes one self-contained archive per platform on its GitHub release,
with the executable, its web client, its `node-pty` prebuild, its other native
modules and `libatomic` bundled together. The PTY binding lives under
`node_modules/node-pty/prebuilds/linux-x64/pty.node` on amd64 and
`node_modules/node-pty/prebuilds/linux-arm64/pty.node` on arm64. The
Dockerfile downloads the archive for `T3_CODE_VERSION`, verifies it against
the pinned `T3_CODE_AMD64_SHA256` or `T3_CODE_ARM64_SHA256`, and extracts it
into `/opt/t3-code`. The layer compiles nothing, runs no install script, and
fails if the executable has an unresolved shared library.

Since 0.1.1 the `t3` npm package is only a launcher. It downloads the same
archive into the caller's `~/.t3/runtime` on first run, which would make each
user fetch about 370 MB and bypass the image's checksum. The image therefore
runs `/opt/t3-code/t3` directly. A version bump must refresh both SHA256
values from the release's `SHA256SUMS`.

Both amd64 and arm64 images must pass the installed server and PTY checks.
The release ships a resource monitor for both Linux architectures, so arm64 no
longer omits resource telemetry; server, terminal, pairing, and provider
behavior must still pass.
