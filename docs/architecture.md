---
title: Architecture
description: Startup flow, services, directory layout, and the map of
  per-subsystem architecture pages
parent: index.md
status: current
last-reviewed: "2026-12-26"
---

# Architecture

This is the hub page: it covers the container startup flow, the running
services, and the repository layout, and links to one page per subsystem
under [`docs/architecture/`](architecture/). The wiki entry point is
[the docs index](index.md).

## Subsystem pages

| Page | Covers |
| --- | --- |
| [CVMFS and Neurocommand](architecture/cvmfs.md) | CVMFS server selection, mount configuration, the neuroimaging tool/module system, and container kernels |
| [Neurodesk command](architecture/neurodesk-cli.md) | The `neurodesk` dispatcher for the helper commands, and its `check`, `test` and `info` commands |
| [Tool citations](architecture/citations.md) | Lmod usage recording and the `neurodesk cite` command that writes `CITATIONS.md` |
| [uv Python environments](architecture/uv-environments.md) | Installed `neurodesk uv` CLI, project kernels, persistence, and migration |
| [Remote compute jobs](architecture/remote-jobs.md) | Experimental CLI that runs DataLad-prepared Apptainer jobs on Slurm over SSH, with recovery and archives |
| [Desktop environment](architecture/desktop.md) | LXDE over VNC/RDP through Guacamole, voxl desktop streaming, clipboard sync, Firefox profiles, office file associations |
| [Glass runtime](architecture/glass.md) | Experimental CC native desktop, initialization, security and acceptance |
| [Kasm image](architecture/kasm.md) | Separate Kasm Workspaces image, build and run commands, desktop startup, and home persistence |
| [Webapp system](architecture/webapps.md) | Container-backed and hosted webapp tiles, and the build-time Jupyter config generation |
| [Workspace link routing](architecture/workspace-link-routing.md) | Opening agent-authored absolute file links inside JupyterLab |
| [ASTRA integration](architecture/astra.md) | `astra`/`lc` CLIs, the shared agent skill, and the provenance viewer |
| [Coding agents](architecture/coding-agents.md) | Claude Code, the OpenCode terminal wrapper, and session pruning |
| [T3 Code remote access](architecture/t3-code.md) | T3 web app in JupyterLab, server lifecycle, providers, and desktop connection |
| [Jupyter AI](architecture/jupyter-ai.md) | ACP personas, chat workspace seeding, collaboration-stack workarounds |
| [Agentic CI workflows](architecture/agentic-workflows.md) | Issue investigation and the weekly maintenance suite |
| [Build-time behaviors](architecture/build.md) | Notebook Intelligence and MyST/RISE rebuilds, Apptainer build stage, user permissions |

## Container Initialization Flow

The startup sequence follows this order (per
[`config/jupyter/startup_order.md`](../config/jupyter/startup_order.md)):

1. [`config/jupyter/entrypoint.sh`](../config/jupyter/entrypoint.sh) (invoked
   by `/usr/bin/tini -g --`) delegates directly to `/usr/local/bin/start.sh`
   for non-root starts. When started as root, it normalizes zero-padded
   decimal `NB_UID`/`NB_GID` values, saves the incoming `PATH` in
   `NEURODESKTOP_USER_PATH`, confines root startup (`start.sh` and its hooks)
   to system directories (`/usr/sbin:/usr/bin:/sbin:/bin`), and wraps the
   target command with
   [`config/jupyter/user_entrypoint.sh`](../config/jupyter/user_entrypoint.sh).
   [`config/jupyter/10activate-conda-env.sh`](../config/jupyter/10activate-conda-env.sh)
   returns early for that root path so conda activation and
   `/opt/conda/etc/conda/activate.d` run in `user_entrypoint.sh` after
   `start.sh` drops privileges to `NB_USER`. Both `user_entrypoint.sh` and
   `10activate-conda-env.sh` source
   [`config/jupyter/activate_conda_base.sh`](../config/jupyter/activate_conda_base.sh),
   which activates the default `/opt/conda` base environment directly in bash
   (sourcing Conda's `etc/profile.d/conda.sh`, exporting the base `CONDA_*`
   variables, and sourcing `/opt/conda/etc/conda/activate.d/*.sh` in C-locale
   order) without spawning `conda` twice, falling back to
   `eval "$(conda shell.bash hook)"` whenever a custom `conda`, `CONDA_DIR`,
   modified `.condarc` (compared against `/opt/neurodesktop/default-condarc`),
   any user/system `condarc`/`condarc.d`, `conda-meta/state`, `env_vars.d`, or
   activation variable is present. `user_entrypoint.sh` restores
   `PATH` in the order set by `environment_variables.sh` and execs the command
   with every other variable that root startup exported.

   Hooks in `start-notebook.d` and `before-notebook.d` that run as root get the
   same system `PATH`. Variables they export reach the command, except those that
   conda activation sets, because conda is activated after the hooks. In the
   `PATH` that the hooks leave, the command's `PATH` takes the place of the four
   system directories, so directories that a hook adds before or after them stay
   there. If the hooks leave a `PATH` without these four directories in a row, the
   command gets that value, without empty or repeated entries. A deployment that
   adds root hooks must follow these rules:

   - Name programs in `/usr/local/bin` by full path.
   - Do not run programs from `/opt/conda` or another directory that the notebook
     user can change, and do not add such a directory to `PATH`: the remaining
     root steps would search it too. Run work that needs conda as `NB_USER`.
   - List variables that conda activation sets in the container's
     `JUPYTER_ENV_VARS_TO_UNSET`, not in one that a hook exports.

   Three setups are not covered. With `NB_USER=root` the command and its conda
   activation run as root. With unrestricted sudo (`GRANT_SUDO=yes`) the
   notebook user can run any program as root, and sudo searches
   `/opt/conda/bin` first. Overriding the container entry point skips
   `entrypoint.sh`.
2. [`config/jupyter/start_notebook.sh`](../config/jupyter/start_notebook.sh)
   sets ownership permissions for the home directory.
3. [`config/jupyter/before_notebook.sh`](../config/jupyter/before_notebook.sh)
   runs [`config/jupyter/prepare_home.sh`](../config/jupyter/prepare_home.sh)
   as `NB_USER`, also when the container starts as root, because the notebook
   user can replace any path in the home directory with a link. If root cannot
   switch to `NB_USER`, it skips the script. The script adds the `/data` link,
   extends `.bashrc` under `HOME` (falling back to `/home/${NB_USER}`) and
   restricts `~/.vnc/passwd` to its owner. It can change only what `NB_USER` can
   change, and warns about anything else. It replaces a readable `.bashrc` that
   belongs to another user, for example root, with a copy that belongs to
   `NB_USER`. It skips a `.bashrc` that is not a regular file, or that `NB_USER`
   cannot read and write, also when the container starts as root. A root start
   also skips a linked `.bashrc`, while other starts follow the link. Failures warn
   without stopping startup.
   Root still creates `HOME/cvmfs_cache` for the `cvmfs` user, both in eager mode
   and in the deferred worker. `startup_security.py cvmfs-cache` does this through
   open directory descriptors, so replacing a path during startup does not redirect
   it. It changes owners only on the mount that holds the cache directory. It
   refuses a linked cache, and the deferred worker then does not mount CVMFS. What
   the CVMFS client itself does in that directory is not covered.
   The hook configures the environment, sources
   [`detect_resource_limits.sh`](../config/jupyter/detect_resource_limits.sh)
   and calls `detect_resource_limits` to export `MEM_LIMIT` and `CPU_LIMIT`
   from cgroup v2/v1 files, or from the Slurm allocation inside a Slurm job,
   for the Jupyter resource indicator. It also sources
   [`guard_ollama_host.sh`](../config/jupyter/guard_ollama_host.sh) to bound the
   Ollama availability check. In `NEURODESKTOP_SLURM_MODE=host` it sources
   [`host_slurm_environment.sh`](../config/jupyter/host_slurm_environment.sh)
   and calls `configure_host_slurm_environment --warn`, which exports the
   bound host `SLURM_CONF`, `MUNGE_SOCKET` and `SLURM_SACK_SOCKET` and warns
   about missing binds. `environment_variables.sh` makes the same call without
   warnings for every shell and kernel. These helpers are installed under
   `/opt/neurodesktop/` and sourced rather than executed: docker-stacks sources
   the hook into the shell that starts Jupyter, so their exports reach the
   server. The hook then launches the deferred worker for lazy
   CVMFS and Slurm startup, the default. Eager mode runs each selected service
   synchronously. The worker reads the live Jupyter server's runtime file and
   probes its local HTTP endpoint, including its configured port and base path.
   It starts CVMFS and Slurm independently after readiness, or after a
   120-second timeout. CVMFS ranks servers by measured request latency and download speed via
   [`config/jupyter/cvmfs_server_select.sh`](../config/jupyter/cvmfs_server_select.sh).
   After acquiring its lock, the worker removes any leftover completion marker
   before waiting for Jupyter so a restarted container does not report
   completion while CVMFS and Slurm are still starting; marker write or removal
   errors are logged without failing the worker.
   The worker waits for both components before writing its completion marker;
   that marker records completion of the attempts, not service health.
   A lock admits one worker per user at a time. The kernel releases it when the worker
   ends, so a container stopped during startup starts both services next time.
   After the CVMFS attempt it also launches the background
   [module cache warm-up](architecture/cvmfs.md#module-cache-warm-up), which
   does not delay the marker.
   The hook also launches
   [`config/jupyter/print_access_url.sh`](../config/jupyter/print_access_url.sh)
   in the background, which waits until the Jupyter server answers HTTP and
   then reprints the access URL (read from the server's `jpserver-<pid>.json`
   runtime info file) at the end of the startup log, where the ServerApp's own
   token banner has already scrolled out of view.
4. [`config/jupyter/jupyterlab_startup.sh`](../config/jupyter/jupyterlab_startup.sh)
   prepares the user's home before Jupyter starts. It validates workspace JSON
   in one Python process and quarantines invalid files. Default restoration
   preserves missing-file restoration, newer-default migration, and privileged
   ownership repair without launching a process per destination path. It leaves
   user-managed symbolic-link destinations and linked parent directories
   untouched rather than migrating image defaults through them. The special
   `.bashrc_append` handler also skips existing and dangling `.bashrc` links
   before reading, creating, or appending to their targets, including through
   sudo. A symlinked `HOME` remains supported. Ordinary `.bashrc` files retain
   marker-based idempotency and the permission fallback. This policy applies
   to `restore_home_defaults.sh`; the earlier `prepare_home.sh` helper
   (invoked from `before_notebook.sh`) updates `.bashrc` separately as
   `NB_USER`. SSH default ACLs are applied once, and matplotlib cache
   permissions are set at the cache root without traversing generated files.
   Notebook Intelligence setup uses `--no-refresh` to write configuration
   without probing saved server addresses. Interactive OpenCode changes still
   refresh running Jupyter servers. Valid user-installed kernelspecs are also
   wrapped once so newly launched kernels refresh the Neurodesk environment;
   malformed kernelspecs are skipped independently instead of stopping the
   remaining batch.
   OpenCode database maintenance is
   deliberately excluded from this startup path; the manual recovery tool is
   described under
   [OpenCode session pruning](architecture/coding-agents.md#opencode-session-pruning).
5. `jupyter_notebook_config.py` is loaded when the Jupyter ServerApp starts.
   It is generated at image build time (see
   [config generation](architecture/webapps.md#build-time-config-generation))
   and defines JupyterLab server proxies for webapps. It also installs
   [`config/jupyter/jupyterlmod_modulepath.py`](../config/jupyter/jupyterlmod_modulepath.py)
   so the jupyter-lmod side panel refreshes the Jupyter server process
   `MODULEPATH` after lazy CVMFS startup. To keep pre-HTTP Jupyter startup
   fast (especially on cold container page caches), anchored build-time
   patches defer four upstream eager-startup costs until first use or
   background startup:
   [`patch_rfc3987_syntax.py`](../config/jupyter/patch_rfc3987_syntax.py)
   (lazy Lark Earley validators),
   [`patch_conda_kernel_discovery.py`](../config/jupyter/patch_conda_kernel_discovery.py)
   (background `nb_conda_kernels` warm-up in dynamic mode),
   [`patch_jupyter_server_mcp.py`](../config/jupyter/patch_jupyter_server_mcp.py)
   (async background `MCPServer` import/start), and
   [`patch_jupyter_ai_acp_client.py`](../config/jupyter/patch_jupyter_ai_acp_client.py)
   (lazy `BaseAcpPersona` import in `routes.py`).

## Services

- JupyterLab: main interface on port 8888
- code-server: VS Code in JupyterLab, with default extensions installed in the
  background from [`config/jupyter/jupyterlab_startup.sh`](../config/jupyter/jupyterlab_startup.sh)
  after Jupyter answers HTTP (falling back after a 300 s readiness wait, or
  running directly in Glass mode where Jupyter starts on demand), including
  Python, Jupyter notebook, CSV table editing, NIfTI viewing, GitHub, Slurm,
  and assistant tooling
- Apache Tomcat: serves the Guacamole web application
- RDP and VNC: desktop access through Guacamole, started on demand by the
  selected launcher entry
- SSH: optional SSH server proxy
- T3 Code: on-demand coding-agent web app in JupyterLab and desktop-accessible server on port 3773 (starts automatically for published non-loopback hosts, saved T3 Connect links, or `NEURODESKTOP_T3_CODE_STARTUP_MODE=eager`)
- Slurm: integrated single-node scheduler (or host-cluster mode); see
  [`config/slurm/README.md`](../config/slurm/README.md)

The AI tools can additionally use an Ollama server reachable via
`OLLAMA_HOST` (by default the Docker host); the image does not bundle Ollama
itself.

## Directory Structure

- [`config/`](../config/): service configurations
- [`config/jupyter/`](../config/jupyter/): JupyterLab config, startup scripts,
  and webapp infrastructure
- [`config/agents/`](../config/agents/): coding-agent wrappers, OpenCode
  session-pruning recovery tooling, and Notebook Intelligence setup
- [`config/guacamole/`](../config/guacamole/): remote desktop gateway config
- [`config/cvmfs/`](../config/cvmfs/): CVMFS mount configurations and keys
- [`config/lxde/`](../config/lxde/): desktop environment customization
- [`config/slurm/`](../config/slurm/): integrated Slurm scheduler setup
- [`config/ssh/`](../config/ssh/): SSH/SFTP server setup
- [`config/firefox/`](../config/firefox/), [`config/vscode/`](../config/vscode/),
  and [`config/itksnap/`](../config/itksnap/): application-specific configs
- [`scripts/`](../scripts/): build-time utilities, installed runtime CLIs, and
  external cluster launchers such as `connectSherlock.sh`
- [`extensions/`](../extensions/): in-repo JupyterLab extensions
  (`neurodesk-launcher`, `astra-viewer`)
- [`tools/javascript-lint/`](../tools/javascript-lint/): the locked ESLint
  toolchain and runtime map for owned JavaScript; see
  [code quality checks](testing.md#code-quality-checks)
- [`tests/`](../tests/): the two-tier test suite (see [Testing](testing.md));
  [`tests/fixtures/astra-bet/`](../tests/fixtures/astra-bet/) is the canonical
  worked ASTRA spec installed into the image as an example
- [`docs/`](index.md): this wiki
- [`.github/workflows/`](../.github/workflows/): CI/CD pipelines
- [`.github/workflows/build-neurodesktop.yml`](../.github/workflows/build-neurodesktop.yml):
  daily automated builds at 17:00 UTC
- [`.github/workflows/test-cvmfs.yml`](../.github/workflows/test-cvmfs.yml):
  CVMFS server health checks

CI includes multi-architecture builds for amd64 and arm64. Registry-sensitive
build paths use local composite actions under
[`.github/actions/`](../.github/actions/) so transient registry transport
failures are retried at login, manifest-check, and registry-copy boundaries
without turning registry timeouts into false cache misses.

## Apptainer

When `HOME` names an existing directory and
[`APPTAINER_HOME`](environment-variables.md#apptainer) is unset or empty,
`environment_variables.sh` defaults `APPTAINER_HOME` to `HOME`; an explicit
override is preserved. This makes Apptainer use a supplied home path instead
of resolving one from the host uid in `/proc/self/uid_map`. In the rootless
Podman setup reported in issue #804, that uid has no `/etc/passwd` entry inside
the container, leaving the default home empty and causing nested tool
containers to abort with `failed to add  as session directory: path . is not
an absolute path`.
