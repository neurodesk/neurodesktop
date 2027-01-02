---
title: Environment variables
description: Reference for runtime environment variables and Dockerfile build
  arguments supported by Neurodesktop
parent: index.md
status: current
last-reviewed: "2026-12-31"
---

# Environment Variables

Runtime variables are grouped by subsystem; [build arguments](#build-arguments)
are listed at the end. The subsystems themselves are described in
[Architecture](architecture.md).

## Kasm image

These settings apply to the separate [Kasm image](architecture/kasm.md):

- `NEURODESKTOP_IMAGE`: build argument selecting the existing Neurodesktop
  base image. Pass a release tag or digest explicitly for reproducible builds.
- `KASM_IMAGE`: build argument selecting the image that supplies Kasm's startup
  services. The Kasm Dockerfile pins the tested 1.19.0 image by digest.
- `KASMVNC_VERSION` and `KASMVNC_AMD64_SHA256`: build arguments selecting the
  KasmVNC release and the checksum of its Ubuntu 26.04 amd64 package. Change
  them together.
- `VNC_PW`: required session password, supplied by Kasm Workspaces or by the
  user when running standalone. There is no image default password.
- `VNC_VIEW_ONLY_PW`: has no effect. Kasm's 1.19.0 startup script gives the
  read-only `kasm_viewer` account the same password as `VNC_PW`.
- `VNC_RESOLUTION`: initial desktop size, default `1280x800`.
- `NO_VNC_PORT`: KasmVNC HTTPS port, default `6901`.
- `KASM_SVC_*`: upstream Kasm service switches. Printer, smartcard, gamepad,
  webcam, and recording default to disabled in this variant.

The session home is `/home/kasm-user`; persist that path instead of overriding
`HOME`. The underlying Neurodesktop CVMFS and Apptainer settings still apply.

## CVMFS and modules

- `LMOD_AVAIL_EXTENSIONS`: defaults to `no`, hiding the extension inventory
  from `ml av` and `module avail`. Set to `yes` to show it again. Module
  loading and `module spider` searches are unchanged.
- `LMOD_PACKAGE_PATH`: set by the image to `/opt/neurodesktop/lmod`, whose
  `SitePackage.lua` records Neurodesk module loads for `neurodesk cite`.
  Replacing it disables that recording. See
  [Tool citations](architecture/citations.md).
- `NEURODESKTOP_CITE_CATALOGUE_URL`: application catalogue that
  `neurodesk cite` fetches, in the neurocontainers `apps.json` format; defaults
  to `https://apps-json.scigetorg.workers.dev/neuroimaging/apps.json` (mainly
  for testing)
- `NEURODESKTOP_LMOD_CACHE_WARMUP`: defaults to `1`, building or warming the
  Lmod module cache in the background after CVMFS mounts so the first
  `ml av` does not fetch every modulefile. Set to `0` to skip it, for example
  on metered connections. See
  [Module cache warm-up](architecture/cvmfs.md#module-cache-warm-up).
- `NEURODESK_LMOD_SYSTEM_CACHE`: defaults to `1`, wiring `LMOD_RC` to the
  pre-built CVMFS Lmod system spider cache at
  `/cvmfs/neurodesk.ardc.edu.au/lmod-cache/lmodrc.lua` when CVMFS is mounted
  (preserving single-file `LMOD_RC` semantics on Lmod 6 and appending on
  Lmod 8+). Set to `0` to opt out and fall back to per-user spider caches.
- `CVMFS_DISABLE`: set to `true` to disable CVMFS mounting
- `CVMFS_MODULES`: CVMFS module catalogue path used when refreshing
  `MODULEPATH`. Fixed to `/cvmfs/neurodesk.ardc.edu.au/neurodesk-modules/` by
  `environment_variables.sh`; not a user override
- `NEURODESKTOP_CVMFS_SELECTION_TTL_SECONDS`: lifetime of the cached CVMFS
  server ranking produced by `cvmfs_server_select.sh`; defaults to `86400`
  (1 day). Cached rankings also undergo transfer-speed and fallback comparison
  checks at startup. Set to `0` to re-probe on every startup
- `NEURODESKTOP_CVMFS_HOST_POOL`: whitespace-separated `http://host[:port]`
  list overriding the built-in pool of CVMFS servers that
  `cvmfs_server_select.sh` probes (mainly for testing)
- `NEURODESKTOP_CVMFS_TARGET_CONFIG`: file that `cvmfs_server_select.sh`
  writes the generated repository config to; defaults to
  `/etc/cvmfs/config.d/neurodesk.ardc.edu.au.conf` (mainly for testing)
- `NEURODESKTOP_CVMFS_CACHE_FILE`: location of the CVMFS server selection
  cache; defaults to `~/.cache/neurodesktop/cvmfs-selection.env` (mainly for
  testing)
- `NEURODESKTOP_LOCAL_CONTAINERS`: local container root used to derive
  `OFFLINE_MODULES`; defaults to `/neurodesktop-storage/containers`
- `OFFLINE_MODULES`: local Lmod module path derived from
  `NEURODESKTOP_LOCAL_CONTAINERS`

## Lightcone execution

- `LC_COMPUTE_CONFIG`: upstream native compute catalog path. The module helper
  honors an explicit value or `~/.lightcone/compute.yaml`, otherwise it selects
  `/opt/neurodesktop/lightcone-compute.yaml` with local fallback disabled.
- `NEURODESKTOP_TEST_LIGHTCONE_SCIENCE=1`: requires the installed-image test to
  run real native Slurm, pinned FSL, CVMFS, and nested Apptainer execution.
  The test fails if those prerequisites are absent.

Module execution is selected only by the committed project profile, never an
environment toggle. The removed `NEURODESK_ASTRA_PROJECT`,
`NEURODESK_ASTRA_MODULES`, `NEURODESK_ASTRA_UNIVERSE`, and
`NEURODESK_ASTRA_JOBS` wrapper variables have no 0.5 meaning. Use helper
arguments and `[tool.neurodesk.lightcone]` instead. See
[ASTRA integration](architecture/astra.md).

## Startup privileges

- `GRANT_SUDO`: defaults to `packages` when the container starts as root.
  The notebook user can run `apt update` and `apt install PACKAGE...`, with or
  without `sudo`. The root-owned `/usr/local/bin/apt` and `apt-get` helpers accept
  repository package names, optional architecture qualifiers, `-y`, `--yes`,
  `--assume-yes`, and `--no-install-recommends`. Installs are noninteractive,
  retain existing configuration files, and reject package removals. Other apt
  commands, local `.deb` files, version or release selectors, and caller-supplied
  apt configuration are rejected. Read-only queries remain available through
  `/usr/bin/apt`, without sudo. Under `packages`, `sudo rm` also resolves via
  sudo's `secure_path` to the root-owned
  `/usr/local/libexec/neurodesktop/sudo-bin/rm` helper so users can remove
  root-owned files inside their home directory or `/neurodesktop-storage`
  (without affecting plain `rm` on `PATH`). The helper traverses with
  `O_NOFOLLOW` file descriptors, rejects paths outside those roots, refuses to
  remove the roots themselves or cross mount points, and never follows symlinks.
  `no` removes managed sudo grants. An explicit `yes` restores unrestricted
  passwordless sudo for deployments that require it. Root startup removes legacy
  grants from both Neurodesktop and the base image.

The package-only policy reduces accidental privileged operations. Installed
packages still execute maintainer scripts as root, so it is not a boundary
against a determined user or a compromised repository. Container capabilities,
mounts, and host isolation still determine the consequences of root access.
Unprivileged Apptainer startup cannot grant sudo rights or change host passwords.

The Neurodesk menu's **Update** entry runs as the notebook user and needs no sudo grant.
It requires a writable `/neurocommand` checkout. See
[Neurocommand](architecture/cvmfs.md#neurocommand).

See [desktop credentials and service access](architecture/desktop.md#credentials-and-service-access)
for RDP initialization and VS Code isolation.

## Apptainer

- `APPTAINER_HOME`: home directory passed to Apptainer. When this variable is
  unset or empty and `HOME` names an existing directory,
  `environment_variables.sh` defaults it to `HOME`; an explicit override is
  preserved. This avoids a failed password-database lookup on the mapped host
  uid in the rootless Podman setup reported in issue #804.
- `APPTAINER_NV`: enables Apptainer's NVIDIA device and host-library binds.
  `environment_variables.sh` defaults it to `1` when
  `/proc/driver/nvidia/version` shows that the proprietary driver is loaded.
  An explicit value is preserved. Set `APPTAINER_NV=0` for a command if a host
  NVIDIA library fails with a `GLIBC_* not found` error in an older tool
  container.

  NVIDIA binds are also required for OpenGL applications when the NVIDIA GPU
  drives the display. The X server selects `libGLX_nvidia.so.0`, but Neurodesk
  tool containers ship Mesa's GLX vendor library. Without the bind, programs
  such as FSLeyes, ITK-SNAP, MRView, and Slicer can fail to open even when they
  do not use CUDA.

## Startup

- `NEURODESKTOP_RUNTIME`: `container` by default; `glass` opts into the CC VM
  desktop initialization, Glass-only VirGL launcher path, and private
  scientific-tool overlay. It does not boot a VM. See
  [Glass runtime](architecture/glass.md) for systemd deployment, CVMFS,
  authenticated on-demand Jupyter and native acceptance requirements.
- `NEURODESKTOP_DISABLE_VIRGL`: set to `1` on an individual command or Glass
  session to bypass the Glass VirGL Apptainer/Singularity wrapper and leave
  nested container graphics settings untouched (useful for container images
  whose Mesa build lacks `virpipe`).

- `NB_UID`, `NB_GID`: user and group IDs for permission matching
- `NEURODESKTOP_CVMFS_STARTUP_MODE`, `NEURODESKTOP_SLURM_STARTUP_MODE`: set
  either service to `eager` for disposable runtime-acceptance containers that
  must wait for CVMFS/module and local scheduler readiness before testing
- `NEURODESKTOP_PRINT_ACCESS_URL`: set to `0` to disable the end-of-startup
  access-link banner that `print_access_url.sh` reprints once the Jupyter
  server answers HTTP (the ServerApp's own token banner scrolls away behind
  extension startup logs). The banner reads only numeric
  `jpserver-<pid>.json` files, excluding the MCP server's runtime file
- `NEURODESKTOP_ACCESS_URL_MAX_WAIT`: seconds `print_access_url.sh` waits for
  the Jupyter server to answer before giving up; defaults to `180`. Values must
  be integers from `0` to `999999`; an invalid value makes the watcher warn and
  exit without printing a link rather than leaving an unbounded background task
- `NEURODESKTOP_ACCESS_URL_SETTLE`: seconds `print_access_url.sh` waits after
  the server answers so the banner lands after the startup log burst;
  defaults to `3`
- `NEURODESKTOP_VERSION`: version tag set by CI
- `MEM_LIMIT`, `CPU_LIMIT`: exported by startup for the Jupyter resource
  indicator, in bytes and CPUs. `detect_resource_limits.sh` reads them from
  cgroup v2 or v1 limit files. For cgroup v2, it uses the smallest limit
  between the process's own group and `/sys/fs/cgroup`, so `--cgroupns=host`
  works too. Inside a Slurm job (`SLURM_JOB_ID` set), a
  valid `SLURM_MEM_PER_NODE`, or `SLURM_MEM_PER_CPU` times the CPU count, and
  `SLURM_CPUS_ON_NODE`, `SLURM_JOB_CPUS_PER_NODE` or `SLURM_CPUS_PER_TASK`
  override them. A preset value is kept when no limit is detected.
  The Sherlock interactive launcher forwards those Slurm memory and CPU
  variables across its compute-node SSH connection so the indicator receives
  the allocation limits. Slurm enforces the allocation independently

## Slurm

- `NEURODESKTOP_SLURM_MODE`: selects the scheduler contract. `local` starts and
  uses the integrated single-node `neurodesktop` partition; `host` skips
  in-container Slurm startup and uses the host cluster. See
  [`config/slurm/README.md`](../config/slurm/README.md)
- `SLURM_CONF`, `MUNGE_SOCKET`, `SLURM_SACK_SOCKET`: in host mode, a preset
  readable config or existing socket takes precedence; otherwise
  `host_slurm_environment.sh` exports the bound host paths it finds. Local
  mode sets `SLURM_CONF=/etc/slurm/slurm.conf`
- `NEURODESKTOP_SLURM_USE_CGROUP`: set `1` or `true` to request local job
  limits. The default (`auto`) and false values such as `0` disable them.
  Prepared cgroups also work outside Docker. For automatic preparation on
  cgroup v2, use rootful Docker 28 or later with `--user root`,
  `--cgroupns=private` and `--security-opt writable-cgroups=true`.
  Keep the default mount and plugin. See [Cgroup mode](../config/slurm/README.md#cgroup-mode).
- Further Slurm tuning variables (`NEURODESKTOP_SLURM_ENABLE`,
  `NEURODESKTOP_SLURM_PARTITION`, `NEURODESKTOP_SLURM_MEMORY_RESERVE_MB`,
  the cgroup plugin/mountpoint overrides, and
  `NEURODESKTOP_MUNGE_NUM_THREADS`) are documented in
  [`config/slurm/README.md`](../config/slurm/README.md)

## Desktop (VNC/RDP, Guacamole, Firefox)

- `NEURODESKTOP_DISABLE_SSH`: set to `true` to prevent the Guacamole SFTP
  daemon and Jupyter SSH proxy from starting. Defaults to unset, preserving
  SSH availability. Apply it before starting Jupyter and the desktop. The
  Sherlock launcher passes `--env NEURODESKTOP_DISABLE_SSH=true` to Apptainer.
  Guacamole's VNC SFTP transfers and SSH through Jupyter are disabled.
  RDP drive transfers, Jupyter uploads and downloads, host SSH connections,
  and the Sherlock tunnel remain available
- `NVIDIA_DRIVER_CAPABILITIES`: NVIDIA Container Toolkit's driver-library
  capabilities. The image defaults to `compute,utility,graphics,display` so
  an allocated GPU has OpenGL/EGL libraries as well as CUDA and diagnostics.
  Override at deployment if needed; this setting does not allocate a GPU.
- `VGL_DISPLAY`: VirtualGL rendering device. `neurodesktop-gpu-check` uses
  this value, or `egl0` when unset/empty; its device argument takes precedence.
  It does not change the desktop's X11 `DISPLAY` or enable nested tool rendering.
- `NEURODESKTOP_DESKTOP_BACKEND`: desktop backend started by `guacamole.sh`;
  supported values are `rdp`, `vnc`, and `both`. The Jupyter launcher sets this
  automatically for the separate RDP and VNC desktop entries
- `NEURODESKTOP_RDP_PORT`: root-startup xrdp listener port, default `3389`.
  It binds only loopback and must be between 1024 and 65535. Changing it requires
  a container restart; notebook sessions reuse the root-provisioned port
- `NEURODESKTOP_TOMCAT_PORT`, `NEURODESKTOP_GUACD_PORT`,
  `NEURODESKTOP_VNC_PORT`, `NEURODESKTOP_SFTP_PORT`:
  port overrides for the desktop stack; by default each is allocated
  automatically starting from its conventional port
- `CATALINA_OPTS`: JVM options for Guacamole's Tomcat. `guacamole.sh` adds
  `-Xmx512m` unless this variable, `JAVA_OPTS`, `JDK_JAVA_OPTIONS`, or
  `JAVA_TOOL_OPTIONS` already sets a maximum heap size
- `NEURODESKTOP_VOXL_RESIZE_SCALE`: desktop pixels per CSS pixel of the
  viewer's window in the
  [voxl desktop](architecture/desktop.md#voxl-desktop-streaming); defaults to
  `1`. Use `2` for HiDPI displays. A viewer can override it for one page with
  `?scale=` in the URL. The launcher refuses values that are not positive numbers
- `NEURODESKTOP_VOXL_SCREEN_SIZE`: largest voxl desktop, as `WIDTHxHEIGHT`;
  defaults to `3840x2160`. Xvfb starts at this size and voxl shrinks the
  screen to fit the viewer, never beyond it. Larger sizes enlarge the shared
  framebuffer and the encoder's work
- `NEURODESKTOP_RUNTIME_DIR`: base directory for per-backend Guacamole,
  Tomcat, and runtime state; defaults under `~/.neurodesk`
- `NEURODESKTOP_GUACAMOLE_USER`, `NEURODESKTOP_GUACAMOLE_PASSWORD`,
  `NEURODESKTOP_VNC_PASSWORD`: override the per-user desktop credentials
  generated by `init_secrets.sh` (mainly for testing)
- `NEURODESKTOP_REAL_FIREFOX`: real Firefox binary the
  `neurodesktop-firefox` wrapper launches; defaults to `/usr/bin/firefox`
- `NEURODESKTOP_FIREFOX_PROFILE_ROOT`: directory where the Neurodesktop Firefox
  wrapper stores display-specific profiles when an explicit profile root is
  needed. By default, the wrapper lets Firefox create and register profiles in
  its standard `~/.mozilla/firefox` profile store using names like
  `neurodesktop-display-1`
- `NEURODESKTOP_FIREFOX_PROFILE_DIR`: absolute Firefox profile directory override
  for the Neurodesktop Firefox wrapper; when unset, the wrapper derives a
  profile from `NEURODESKTOP_FIREFOX_PROFILE_ROOT` and the current `DISPLAY`

## Container-backed webapps

- `NEURODESK_WEBAPP_IDLE_TIMEOUT`: seconds without traffic before the webapp
  wrapper stops an idle backend; defaults to `90`
- `NEURODESK_WEBAPP_IDLE_CHECK_INTERVAL`, `NEURODESK_WEBAPP_HEARTBEAT_INTERVAL`,
  `NEURODESK_WEBAPP_STOP_TIMEOUT`: idle-check cadence (`5`), client heartbeat
  interval (`60`), and backend stop grace period (`10`) for the same wrapper
- `NEURODESK_WEBAPP_PORT`: fixed port override for a wrapped webapp backend
  (mainly for testing; by default a Unix socket is used)

## AI tooling (providers, agents, Notebook Intelligence)

### T3 Code server

T3 runs as the notebook user under a Jupyter Server extension. By default it
starts on demand when opened in JupyterLab or linked via T3 Connect, and starts
automatically on boot when `NEURODESKTOP_T3_CODE_STARTUP_MODE=eager`, when
bound to a non-loopback host (such as `0.0.0.0` in published Docker mode), or
when a saved T3 Connect link exists.

- `NEURODESKTOP_T3_CODE_STARTUP_MODE`: `lazy` (default) or `eager`. Use `eager`
  in the Jupyter server environment when unattended Tailscale, SSH-forwarded, or
  launcher-less access needs T3 running immediately after container start
- `NEURODESKTOP_T3_CODE_HOST`: interface passed to T3; defaults to
  `127.0.0.1`. Use `0.0.0.0` inside Docker when publishing container port
  `3773`; the launcher maps it to host loopback port `3774`
- `NEURODESKTOP_T3_CODE_PORT`: fixed server port; defaults to `3773`
- `NEURODESKTOP_T3_CODE_LABEL`: optional T3 environment display name. Defaults
  to `user@hub-host` on JupyterHub, including `/server` for named servers.
  Public Hub URLs take precedence over the remembered authenticated request
  hostname. Outside JupyterHub, T3 keeps its normal hostname fallback. An
  explicit `/etc/machine-info` pretty hostname remains T3's first choice.
- `NEURODESKTOP_T3_CODE_STARTUP_TIMEOUT`: seconds each start attempt may take
  before T3 answers HTTP; defaults to `120`. Accepts values above `0` up to
  `3600`. Raise it on hosts where heavy user activity slows the first start.
- `NEURODESKTOP_T3_CODE_HOME`: persistent T3 data directory; defaults to
  `~/.t3`
- `NEURODESKTOP_T3_CODE_WORKDIR`: initial project directory; defaults to the
  notebook user's home
- `NEURODESKTOP_T3_CODE_EXECUTABLE`,
  `NEURODESKTOP_T3_CODE_PROVIDER_BIN`: installed server and quiet provider
  directory overrides. These are intended for image tests and development.
  The defaults are `/opt/t3-code/t3` and
  `/opt/neurodesktop/t3-provider-bin`.

See [T3 Code remote access](architecture/t3-code.md) for the Docker and T3
Connect procedures.

- `NEURODESK_API_KEY`: API key for `https://llm.neurodesk.org`. Shared by
  OpenCode and by the Notebook Intelligence JupyterLab plugin. OpenCode
  persists it to `~/.bashrc` on first setup. T3 Code's quiet OpenCode
  launcher reads it back from there when the environment lacks it, because
  T3 execs that launcher without a login shell. `nbi_setup.sh` injects it
  into `~/.jupyter/nbi/config.json` on each JupyterLab startup and after
  each OpenCode run. `nbi_setup.sh` also mirrors the model selected in
  OpenCode (the top-level `model` in `~/.config/opencode/opencode.json`)
  into Notebook Intelligence, so picking a model in the OpenCode startup
  menu updates both tools; Notebook Intelligence sections pointed at a
  custom endpoint via its Settings UI are left alone. Without an OpenCode
  selection, Notebook Intelligence uses the gateway's stable `neurodesk`
  alias; `nbi_setup.sh` migrates the `kimi-k2.5` ID that earlier images
  seeded for llm.neurodesk.org, which the gateway now hides, to that alias
  and keeps every other model choice. After writing the
  files, `nbi_setup.sh` asks every running Jupyter server (discovered via
  `jpserver-*.json` under the Jupyter runtime directory) to re-read the
  config so the change applies without a JupyterLab restart. An NBI
  Settings tab that was already open in the browser still shows the old
  values until the page is reloaded, and saving from such a stale tab
  writes the old values back. Automatic key injection requires HTTPS, exactly
  `llm.neurodesk.org`, and the default HTTPS port. URLs with user-info or
  fragments are rejected. Changing the model endpoint does not carry the old
  provider's key to the new endpoint
- `NEURODESK_BASE_URL`, `JETSTREAM_BASE_URL`: provider endpoints probed by the
  OpenCode wrapper; default to `https://llm.neurodesk.org/openai` and
  `https://llm.jetstream-cloud.org/v1`
- `BR_MCP_TOKEN`: Brain Researcher MCP token consumed by the Claude wrapper
  and mirrored into Notebook Intelligence by `nbi_setup.sh`
- `BASH_ENV`: agent launchers set this to
  `/opt/neurodesktop/agent_bash_env.sh` for noninteractive Bash tool shells.
  `NEURODESKTOP_PREVIOUS_BASH_ENV` retains the caller's initializer, which runs
  before Neurodesk's module setup. An unreadable initializer, such as a host
  path that Apptainer passes into the container, is skipped. Retained Slurm scripts source the shared
  initializer explicitly, including when job environment export is disabled.
- `CODEX_PATH`, `CLAUDE_CODE_EXECUTABLE`: executable paths used by the Jupyter
  AI ACP adapters. They default to quiet selectors under `/opt/neurodesktop/`.
  Each selector prefers the user-managed executable in `~/.local/bin` and
  falls back to the version installed in the image. An explicit value replaces
  the selector
- `OLLAMA_HOST`: Ollama endpoint used by the AI tools; defaults to
  `http://host.docker.internal:11434` (an Ollama server on the Docker host —
  the image does not bundle Ollama itself). At container startup,
  `before_notebook.sh` sources `guard_ollama_host.sh` to probe the endpoint
  (1s connect timeout, ignoring user curl configuration files) and repoints
  the Jupyter server process at `http://127.0.0.1:11434` when it is
  unreachable, so a black-holed host cannot block server startup while
  Notebook Intelligence enumerates Ollama models
- `OLLAMA_DEFAULT_CONTEXT_LIMIT`, `OLLAMA_DEFAULT_OUTPUT_LIMIT`: context and
  output token limits the OpenCode wrapper assumes for Ollama models that do
  not declare an explicit `limit`; default to `32768` and `8192`
- `OPENCODE_MODEL_PROFILE`: set to `ollama`, `neurodesk`, `jetstream`, or
  `provider/model` to skip the interactive OpenCode model picker. The
  `neurodesk` profile prefers llm.neurodesk.org's curated `neurodesk` alias
  model when it is available and otherwise uses the first listed model
- `OPENCODE_STARTUP_VERBOSE`: set to `1` to show detailed OpenCode provider
  probe output during startup
- `INITIAL_AGENT_MODE`: initial approval/sandbox mode of the Jupyter AI Codex
  ACP persona (`read-only`, `agent`, or `agent-full-access`); defaults to
  `agent-full-access` in `environment_variables.sh` so chats start as
  "Agent (full access)", matching the image's no-approval Codex defaults.
  Only the codex-acp adapter reads it; an unrecognised value falls back to
  the adapter's own sandboxed `agent` default, and each chat's mode selector
  can still switch modes per session
- `NBI_TOUR_CONFIG_PATH`: Notebook Intelligence tour override file; defaults to
  `/opt/jovyan_defaults/.jupyter/nbi/tour_config.json`, which disables the
  first-run tour in Neurodesktop
- `NBI_REFRESH_OPEN_FILES_ON_DISK_CHANGE_POLICY`: Notebook Intelligence policy
  for its 3-second open-file disk-change watcher (`user-choice`, `force-on`, or
  `force-off`); defaults image-wide to `force-off` in `Dockerfile` and
  `environment_variables.sh` (including when `jupyter-collaboration` is
  disabled). With `jupyter-collaboration` active, server-side saves advance the
  on-disk timestamp without updating each tab's `contentsModel.last_modified`,
  causing the watcher to repeatedly reload open notebooks and show "changed on
  disk and was reloaded" toasts during cell execution. Set to `user-choice` to
  return control to the user setting, or `force-on` to lock it on; unrecognized
  non-empty values raise a `ValueError` in Notebook Intelligence

## OpenCode

- `NEURODESKTOP_OPENCODE_PRUNE_SESSIONS`: set to `0` (or `false`/`no`/`off`)
  to disable an explicit invocation of the manual recovery tool
  `/opt/neurodesktop/opencode_prune_sessions.py`. Container startup never runs
  the tool automatically. Without `--apply` it reports sessions and projects
  whose directory has been deleted; with `--apply` it drops them from
  `~/.local/share/opencode/opencode.db`, writes a single rolling
  `opencode.db.prune-backup`, and runs `VACUUM`. Sessions whose whole parent
  tree is missing are left alone, so an unmounted volume is not mistaken for a
  deleted directory. Because backup and vacuum work scales with database size,
  applying the cleanup is an explicit operator action

## Build arguments

Exact pins for the image build. The default values below are the declared
pins in the [`Dockerfile`](../Dockerfile) at the time this page was last
reviewed; the Dockerfile itself is authoritative.

- `OPENCODE_VERSION`: the OpenCode 2 release installed into
  the image from OpenCode's `/v2/install` script; defaults to the validated pin
  in the Dockerfile (currently `2.2.5`). That installer accepts only 2.x
  versions. Override to bump the pin, or set it to an empty value to
  install the latest release
- `CLAUDE_CODE_VERSION`: exact Claude Code native release installed as the
  image fallback; defaults to `2.1.316`. The direct-version audit compares the
  pin with the official `@anthropic-ai/claude-code` release stream
- `CVMFS_VERSION`: exact Ubuntu CVMFS client package version;
  defaults to `2.14.2+ubuntu26.04`
- `CVMFS_RELEASE_VERSION`, `CVMFS_RELEASE_SHA256`: expected
  version and SHA-256 digest of the CVMFS apt repository bootstrap package;
  defaults to release `4.9` and its validated digest
- `NBI_JUPYTERLAB_BUILDER_VERSION`: JupyterLab builder used
  to rebuild the JupyterLab 4.6 collaboration frontends;
  defaults to
  `4.5.11`
- `PIP_VERSION`, `CERTIFI_VERSION`, `UV_VERSION`, `ASTRA_TOOLS_VERSION`, `ASTRA_SPEC_VERSION`,
  `ANYWIDGET_VERSION`, `LIGHTCONE_CLI_VERSION`, `LIGHTCONE_CLI_SHA256`,
  `LIGHTCONE_GIT_ANNEX_VERSION`: exact `pip`, `certifi`, `uv`, ASTRA CLI/schema,
  viewer runtime, isolated Lightcone CLI, and pinned `git-annex` wheel releases
  installed in the image; defaults to `26.2.2`, `2026.11.20`, `0.13.14`,
  `0.3.0`, `0.1.0`, `0.11.0`, `0.6.0`, the verified SHA-256 of that Lightcone
  source archive, and `10.20261208`. Only `lc` is linked into `/usr/local/bin`
  so apt's `/usr/bin/git-annex` remains on `PATH` (verified `>= 10.20250721`).
  The `pip`, `certifi`, and `uv` pins exclude compromised emSign G3 trust paths
  from their bundled CA stores
- `SNAKEMAKE_VERSION`: user-facing Snakemake workflow release; defaults to
  `9.27.1` in an isolated tool environment. Its metadata requires
  `packaging<26`, so that environment holds `packaging` at `25.0`.
  The main Python environment retains Conda's compatible `packaging` release
- `PYJWT_VERSION`: exact PyJWT release installed into the main Python
  environment; defaults to `2.15.1`. It retains the rejection of non-canonical
  public-key PEM encodings introduced in `2.14.0`, preventing their reuse as
  HMAC secrets (CVE-2026-102268)
- `BROTLI_VERSION`: exact Brotli Python release that replaces the base image's
  Conda build in the main Python environment; defaults to `1.2.1`, which fixes
  the decoder out-of-bounds write in `1.2.0` (GHSA-9v8h-qqgm-4m35)
- `AGENT_SKILLS_REF`: exact commit of
  `LightconeResearch/agent-skills` used for the Codex and Claude `lightcone`
  plugin and OpenCode's copied skills and hook adapter;
  defaults to `f7fc9fa95d38014435073219d4bbc1bf88887d3e` (ASTRA 0.1 / Lightcone
  0.6). `config/agents/patch_agent_skills.py` adapts its hooks and skills with
  exact anchors before plugin registration so they invoke `/opt/conda/bin/astra`
  and `/opt/conda/bin/python` offline and never overwrite `/usr/local/bin/lc`
- `JUPYTER_AI_VERSION`: Jupyter AI metapackage release;
  defaults to `3.2.0`, with its direct pre-1.0 extensions and Jupyter
  Collaboration pinned alongside it
- `CODEX_ACP_VERSION`, `CLAUDE_AGENT_ACP_VERSION`: pinned
  ACP adapters that expose the Codex and Claude personas in Jupyter AI;
  defaults to `2.14.1` and `0.99.1`. They install without their vendored agent
  binaries and drive the selected user or image CLIs through `CODEX_PATH` and
  `CLAUDE_CODE_EXECUTABLE` (runtime variables exported by
  `environment_variables.sh`)
- `CODEX_CLI_VERSION`: the `@openai/codex` CLI release
  installed globally. The default is `0.177.4`. Upgrades must pass the real T3 and
  ACP initialization probes. The build also rejects a CLI outside the pinned
  adapter's declared `@openai/codex` dependency range before removing the
  adapter's bundled executable unless `CODEX_ACP_RANGE_EXCEPTION` is set to the
  exact `CODEX_CLI_VERSION` to record a deliberate, probe-validated exception.
  Users can run `codex update` for the terminal and Jupyter AI.
  The [bundled T3 provider](architecture/t3-code.md#updating-providers-in-scigent)
  also uses newer stable home versions.
- `CODEX_ACP_RANGE_EXCEPTION`: optional build-time override allowing an
  out-of-range `CODEX_CLI_VERSION` when its value equals `CODEX_CLI_VERSION`
  exactly; defaults to empty (strict enforcement)
- `T3_CLOUDFLARED_VERSION`: the relay client release bundled for guided T3 Connect
  linking; defaults to `2026.10.7` and uses T3's supported executable override. Update
  both architecture SHA-256 values in `Dockerfile` whenever this version changes.
- `T3_CODE_VERSION`: the headless T3 Code server release installed from its
  GitHub release archive; defaults to `0.1.16`. Update `T3_CODE_AMD64_SHA256`
  and `T3_CODE_ARM64_SHA256` together with the version, using the release's
  `SHA256SUMS`. Each archive is self-contained, so the layer compiles nothing
- `TAILSCALE_VERSION`: static Tailscale CLI and daemon release; defaults to
  `1.104.4`. Update `TAILSCALE_AMD64_SHA256` and `TAILSCALE_ARM64_SHA256`
  together with the version, using the official archive checksums. Installation
  does not start or authenticate the daemon; see
  [manual userspace setup](architecture/t3-code.md#connect-through-tailscale-inside-the-container).
- `JUPYTER_COLLABORATION_VERSION`, `JUPYTER_COLLABORATION_REF`: release and
  exact source commit used to rebuild Jupyter AI's collaboration frontends for
  JupyterLab 4.6's YDoc 4 contract; defaults to `4.4.2` and
  `3bf11cb7b271b554998105a11e6c9b8c3e376615`
- `MYST_PNPM_VERSION`, `MYST_YDOC_VERSION`: pnpm and Jupyter
  YDoc releases used for the MyST/RISE compatibility rebuild; defaults to
  `11.28.10` and `4.2.0`
- `APPTAINER_VERSION`, `APPTAINER_GO_VERSION`, `APPTAINER_GRPC_VERSION`,
  `APPTAINER_CRYPTO_VERSION`: Apptainer source release and the Go
  toolchain/grpc/crypto module versions used in its dedicated build stage;
  defaults to `1.5.5`, `1.27.3`, `1.85.0`, and `0.58.0`. The crypto override
  also updates the separately vendored gocryptfs build.
- `BASE_IMAGE_TAG`: tag of the upstream Jupyter Docker base image; defaults to
  the multi-architecture `2026-10-28` release
- `NPM_VERSION`: npm release installed with the runtime Node.js distribution;
  defaults to `12.2.1`
- `FREEBROWSE_REF`: exact FreeBrowse source commit used to build the default
  neuroimaging viewer from `neurodesk/freebrowse`, including its authenticated
  JupyterLab/JupyterHub integration.
- `JUPYTER_BUILDER_VERSION`, `JUPYTERLAB_SLURM_REF`: current Jupyter Builder
  release and exact `jupyterlab-slurm` source revision used to build its
  JupyterLab 4 extension; defaults to `1.2.3` and
  `8dccb39808f8a1b77712a9a5773a7d2601a56683`
- `GUACAMOLE_VERSION`, `TOMCAT_REL`, `TOMCAT_VERSION`,
  `TOMCAT_MIGRATION_VERSION`: Guacamole release (`1.6.0`) and the Tomcat
  major/exact/migration-tool versions serving it (`11`, `11.0.29`, `1.0.13`)
- `VIRTUALGL_VERSION`, `VIRTUALGL_AMD64_SHA256`, `VIRTUALGL_ARM64_SHA256`:
  VirtualGL release and architecture-specific Debian package checksums.
  The version defaults to `3.1.5`; update its verified checksums together with
  the version. GPU rendering remains an explicit application launch choice.
- `VOXL_VERSION`: `voxl-server` crate release built for the
  [voxl desktop streaming](architecture/desktop.md#voxl-desktop-streaming);
  defaults to `0.3.4`. The build stage compiles it with `--locked` against the
  base image's distro x264, libyuv, Opus and PulseAudio libraries. The same
  stage rebuilds the distro Xvfb with voxl's scroll-axis patch; update
  `config/voxl/xorg-server-xtest-scroll.patch` from the new release's
  `patches/` directory with the version
- `CODE_SERVER_VERSION`: code-server release; defaults to `4.144.0`
- `SHELL_QUOTE_VERSION`: shell-quote release for VS Code's nested package;
  defaults to `1.12.0`
- `PROXY_ADDR_VERSION`: proxy-addr release for code-server's npm dependency
  tree; defaults to `2.0.8`
- `CROSS_SPAWN_VERSION`: cross-spawn 7.x release for code-server's npm
  dependency tree; defaults to `7.1.2`
- `NEUROCOMMAND_REF`: neurocommand git ref cloned during the build; CI passes
  a resolved `main` SHA so neurocommand changes invalidate the install layer
- `NODE_TAR_VERSION`: patched `node-tar` version applied to every bundled
  Node.js `tar` copy; defaults to `7.5.22`
