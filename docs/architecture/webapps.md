---
title: Webapp system
description: Container-backed and hosted webapps, launcher tiles and icons,
  and the build-time Jupyter config generation that wires them up
parent: ../architecture.md
status: current
last-reviewed: "2026-11-24"
---

# Webapp System

Part of [Architecture](../architecture.md). Related environment variables are
listed in
[Environment variables](../environment-variables.md#container-backed-webapps).

Container-backed webapps are defined in `webapps.json`, which is fetched from
the neurocommand repository. The startup page keeps these local app launchers,
including RStudio and ezBIDS, and places one **More webapps** tile after the
local apps, linking to
[webapps.neurodesk.org](https://webapps.neurodesk.org/). Individual legacy hosted
app links are no longer shown. dicompare and QSMbly are maintained externally
and are available through More webapps, with no local launchers. The catalog
link and local overrides are defined
in [`config/jupyter/webapp_links.json`](../../config/jupyter/webapp_links.json) and
applied by [`scripts/generate_jupyter_config.py`](../../scripts/generate_jupyter_config.py)
when generating Jupyter Server Proxy entries. The same merged webapp config is
written to `/opt/neurodesktop/webapps.json` so runtime wrapper settings such as
path rewrites and `rewrite_location` use the local overrides too. By default
the wrapper injects `<base href>` and a `History.replaceState` snippet into
uncompressed main HTML so root-relative single-page apps work under `/<app>/`;
base-path-aware apps can set `"rewrite_location": false` in `webapps.json` (or
a local override) to inject only the heartbeat/close-beacon script and keep
`/<app>/` in the address bar across reloads. When a local test container is
mounted at `/opt/neurodesktop-test-webapps/<app>/<app>.sif`, the wrapper splits
`startup_command` with shell-style quoting before passing it to
`apptainer exec`, matching multi-word commands such as `<app> start`. The wrapper streams fixed-length
request bodies to the backend in bounded chunks, so large uploads are not
duplicated in wrapper memory; Jupyter Server and the hosting proxy still apply
their own request-size and multipart limits before the wrapper receives a
request. Container-backed webapps launch through
[`config/jupyter/webapp_launcher.sh`](../../config/jupyter/webapp_launcher.sh) and
use Unix sockets such as `/tmp/neurodesk_webapp_{name}.sock` to avoid port
conflicts. The wrapper creates each socket mode `0600`; only the notebook user
and its Jupyter Server Proxy can connect, so another user on a shared host
cannot bypass Jupyter authentication through the local proxy. Wrapper logs can
include backend output, so they are also created mode `0600`; each append
repairs an older permissive mode and refuses links or non-regular files at the
predictable `/tmp/{name}_wrapper.log` path. Entries with
`direct_url` open the hosted application directly from the Neurodesk launcher.
Direct URLs must be printable-ASCII absolute HTTP(S) URLs (no raw control or
non-ASCII characters). Config generation rejects invalid targets, and the
fallback redirect server repeats that validation before writing a `Location`
header.
Launcher tile icons for retained container-backed entries are downloaded from
the URLs in neurocommand's catalog during Jupyter config generation. The local
catalog entry uses the installed Neurodesk brain icon. The custom Neurodesk
launcher reads icons through the server-proxy icon endpoint and wraps raster
images as SVGs for JupyterLab `LabIcon` support.
The Webapps section heading uses the same icon as the More webapps tile.
The launcher copies the rendered catalog SVG into the heading after React
updates, retaining the heading dimensions. The catalog has the last launcher
rank and a final CSS order so it stays after local apps when tiles refresh.

The Neurodesk section includes a **Getting started** tile that opens the
[Accessing Tools in Neurodesk](https://neurodesk.org/edu/tutorials/about-neurodesk/accessing-neurodesk-tools)
tutorial as a notebook inside JupyterLab. On first use it downloads
`accessing_neurodesk_tools.ipynb` from the `main` branch of
[neurodesk/neurodeskedu](https://github.com/neurodesk/neurodeskedu) into
`neurodesk-getting-started/` under the Jupyter server root. The book resolves
root-relative image paths such as `/static/...` against its `books/` directory,
so the copy rewrites those Markdown and `<img>` paths to the matching
`raw.githubusercontent.com` URLs. Later clicks open
that copy without downloading again, so the user's edits and outputs are kept.
If the download fails, a notification reports the error. It follows the server-proxy tiles and precedes
the terminal. The launcher registers it before requesting server-proxy metadata,
so it remains available if that request fails.

The Neurodesk Slurm tile invokes `jupyterlab-slurm:open`, the command supplied
by the pinned NERSC extension. Its label and icon come from that command;
the former `slurm:open` name has no compatibility alias. The upstream HPC Tools
section is hidden because Neurodesk includes the dashboard in its own section.
At image build time, `config/jupyter/patch_jupyterlab_slurm.py` patches the
authenticated user endpoint to resolve the Jupyter process's effective UID
through the OS account database. Slurm commands run as that account, which can
differ from the JupyterHub login or token-generated identity. This keeps both
My jobs only and Job History filters aligned with local or host Slurm job owners.
The anchored patch fails the build if the upstream identity code changes.

Jupyter Server Proxy buffers ordinary webapp responses through Tornado's HTTP
client. Neurodesktop initially raises Tornado's matching `max_buffer_size` and
`max_body_size` defaults from 100 MiB to 1024 MiB in
[`jupyter_server_config_extra.py`](../../config/jupyter/jupyter_server_config_extra.py),
but JupyterHub replaces those mutable defaults later in single-user startup.
An anchored build-time patch in
[`patch_jupyter_server_proxy.py`](../../config/jupyter/patch_jupyter_server_proxy.py)
therefore passes the bounded limits directly to both TCP and Unix-socket proxy
clients. The Unix branch still uses the configured `AsyncHTTPClient` factory
and preserves its `UnixResolver`; constructing `SimpleAsyncHTTPClient` directly
would retain Tornado's 100 MiB default. This lets large binary responses such
as ezBIDS ZIP exports complete. The limit is a per-response ceiling, not
reserved memory: each concurrent buffered download can make the single-user
Jupyter process consume up to the response size, so the limit must remain
finite and deployment memory limits must account for concurrent large
downloads.

## Build-time config generation

The Dockerfile clones neurocommand, copies its `neurodesk/webapps.json`, applies
[`config/jupyter/webapp_links.json`](../../config/jupyter/webapp_links.json), and
generates `jupyter_notebook_config.py` using a template system. Webapp metadata,
including quotes and backslashes, is preserved as literal values. It also writes
the merged webapp configuration back to `/opt/neurodesktop/webapps.json`, which
is what the webapp wrapper reads at launch time. To add new container-backed
webapps, update the source `webapps.json`. To change the catalog link or local
launcher overrides, update `webapp_links.json`. Keep external webapp discovery
in the single More webapps tile. A `null` app entry in the overlay removes that
app from the generated proxies and runtime webapp config, even when it is
present in neurocommand's source config.
This config generation runs after the neurocommand install layer so local
launcher-link edits do not invalidate the earlier runtime setup layers.
Cached CI builds pass `NEUROCOMMAND_REF` as a resolved neurocommand `main` SHA
so that neurocommand changes invalidate the install layer without requiring
BuildKit to make unauthenticated GitHub API requests from inside the Dockerfile.
The Dockerfile resets the local neurocommand `main` branch to that ref and keeps
it tracking `origin/main` so the runtime Update launcher can use
`git pull --rebase --autostash`.

## Default neuroimaging viewer

The image builds [Neurodesk's FreeBrowse fork](https://github.com/neurodesk/freebrowse/tree/main/jupyter)
from the commit pinned by `FREEBROWSE_REF` in the Dockerfile. Double-clicking
`.nii` or `.nii.gz` files opens Korbinian Eckstein's NiiVue viewer
(`jupyterlab-niivue`). FreeBrowse remains available through **Open With**;
`.nvd` documents still open in FreeBrowse by default.
The file browser also offers **Open in FreeBrowse** in its context menu.
The build limits FreeBrowse's default registration to `.nvd` documents;
`ipyniivue` remains available in notebooks.

The serverless frontend and in-DOM embed module are built with upstream's
`build:jupyter` target and packaged with its federated JupyterLab extension.
It runs without a separate backend, Pixi environment, or external data service.
In the default `document` mode, FreeBrowse mounts directly in-DOM inside the
JupyterLab tab (no `<iframe>`, preserving JupyterHub's `frame-ancestors 'none'`
CSP), resolves downloads through the contents service, and fetches bytes with
Jupyter's authenticated `ServerConnection` (stripping `_xsrf` from the query
string and handing the viewer an in-memory `File`). Both standalone viewer
assets and file requests respect the single-user server's base path, including
JupyterHub paths such as `/user/alice/`.

The fork owns Jupyter authentication, embedded document tabs, filename encoding,
and rename/disposal cleanup. The asset handler permits cookie authentication
for same-origin GET/HEAD requests identified by browser Fetch Metadata. This
covers module scripts and crossorigin stylesheets, which use CORS mode without
an XSRF header. The exception applies only to packaged static assets;
anonymous access, cross-site requests, missing Fetch Metadata, and mutations
retain authentication and XSRF checks. Workspace downloads still use Jupyter's
Contents service and its XSRF protection.

Closing the tab aborts pending downloads, revokes the blob URL, unloads the
iframe, and disconnects its path listener. A rename cancels the earlier download
before loading the new path. The image builds both bundles from the same exact
fork commit, without a local source patch.
The serverless build supports viewing and browser downloads; upstream's
backend-dependent save and AI annotation services are not configured.
