---
title: CVMFS and Neurocommand
description: CVMFS server selection and mount configuration, and the
  neurocommand CLI/module system for neuroimaging tools
parent: ../architecture.md
status: current
last-reviewed: "2026-12-30"
---

# CVMFS and Neurocommand

Part of [Architecture](../architecture.md). Related environment variables are
listed in
[Environment variables](../environment-variables.md#cvmfs-and-modules).

## CVMFS

CVMFS, the CernVM File System, distributes neuroimaging software containers
without local storage. Server selection is handled by
[`config/jupyter/cvmfs_server_select.sh`](../../config/jupyter/cvmfs_server_select.sh):
the shell entry point runs
[`cvmfs_server_select.py`](../../config/jupyter/cvmfs_server_select.py), which
uses Python's standard library and curl without requiring a mounted repository.

Selection proceeds in three stages:

1. Probe manifests in parallel, including the FNAL Stratum 1 both directly and
   through its CDN endpoint. Geo-DNS names such as `cvmfs-geoproximity` resolve
   to FNAL only some of the time, so FNAL is also listed by name. Collapse direct
   aliases with the same observed IP, scheme, and port, while preserving separate
   `openhtc.io` hostnames because shared CDN edge IPs can route to different origins.
   When aliases collapse, keep a hostname that is its own DNS target over a
   CNAME such as `cvmfs.neurodesk.org`. A geo-DNS alias can resolve to a
   different host at mount time and duplicate another configured entry.
2. Download the same hash-verified root catalog from **every** distinct reachable
   destination, screening up to four at a time. This overlaps slow requests
   while limiting how many downloads share the client's bandwidth. Concurrent
   downloads can affect which mirrors reach the shortlist on a constrained link.
   Prefer the most widely advertised catalog
   hash, rather than trusting a claimed revision number. If a mirror cannot serve
   that snapshot, test its own verified catalog and objects so an untrusted or
   lagging source cannot exclude healthy alternatives. Shortlist by the workload
   estimate below, using the manifest and catalog request latencies and the
   catalog's transfer rate.
3. Test the five best-estimated responders one at a time so they do not compete
   for bandwidth during final ranking. Each test uses two immutable data objects
   discovered from the catalog, then three further small manifest requests.
   Select the smallest and largest eligible file chunks, with distinct hashes
   when sizes tie; inspect at most three catalogs and supplement with the root
   catalog if chunks are unavailable. A failed, truncated, or corrupt transfer
   disqualifies the finalist. Fill missing fallback slots from the remaining
   measured destinations.

Mirrors are ranked by the estimated time of a reference workload: 1,000
sequential requests at the median measured request latency, plus 256 MiB at the
measured bulk transfer rate. Module listing and tool startup each issue hundreds
of small-object requests, so request latency can matter more than bandwidth; a
throughput-only ranking favors a distant high-bandwidth mirror. Request latency
is the time from request to first byte. Bulk rate is the data objects' bytes
divided by their body-transfer time. Both exclude DNS, TCP, and TLS setup,
because the CVMFS client reuses connections. The weights are fixed and apply
equally to every region; the measured network path decides the order.

The candidate pool includes the Toronto Stratum 1 at
`http://cvmfs-toronto.neurodesk.org`. Clients in Toronto select it when its
measured workload estimate is lowest. It also appears in the image's static
GeoAPI fallback and the daily CVMFS health-check matrix. Adding it to the pool
invalidates cached rankings from earlier images at the next startup.

Each performance request has a unique query string to avoid reusing a CDN edge response.
This does not flush origin caches. CDN endpoints are therefore scored on their
cold path. The client's local CVMFS cache already serves the user's own repeat
reads. Edge hits depend on other Neurodesk users behind the same CDN location,
which varies by region and which a repeated probe would only measure after
warming the edge itself. All HTTP probes use direct connections,
matching the image's `CVMFS_HTTP_PROXY=DIRECT` configuration, and ignore user
curl configuration files. Downloads must
finish successfully with HTTP 200 and match the catalog's content hash.
These hashes detect corrupted transfers; the CVMFS client still verifies
repository signatures when mounting. Requests, object size, catalog expansion,
and the entire 180-second benchmark have bounds. Catalog inspection runs in an
isolated Python child with a clean environment, a four-second deadline, CPU and
file-size limits, and a 256 MiB Linux address-space limit. Root startup drops the
child to `nobody` with no supplementary groups before Python executes. Catalog
inspection failure falls back to catalog-object transfers without parsing those
bytes in the parent. An incomplete ranking is not cached. No verified finalist produces the static GeoAPI fallback and exit 1.
That fallback lists concrete origins in Europe, Australia, and North America
plus two CDN entry points, so failover always reaches a different machine. The
GeoAPI orders it for each client; the first entry is a host whose GeoAPI
answered when the list was chosen.

The four verified destinations with the lowest workload estimates become
`CVMFS_SERVER_URL`. If the
shortlist is entirely CDN endpoints, also test the fastest screened direct
endpoint and retain it as a fallback if its data checks succeed. With
`CVMFS_USE_GEOAPI=no`, the client walks this order.

A fast mirror that stops replicating keeps passing every performance and
hash check, because it still serves its own older, self-consistent snapshot.
Stage 1 therefore also reads each reachable destination's `.cvmfspublished`
once at the plain URL the CVMFS client requests, without the query string. The
cache-busted probes reach the origin, so only the plain read shows a CDN edge
that still serves an old manifest. These reads have a three-second timeout.

The reference is the newest revision that at least two distinct direct origins
serve with the same root catalog hash. Destinations are distinct under the
deduplication rules above. CDN endpoints are compared with the reference but
never corroborate it. Their hostnames forward to origins the selector cannot
identify, so an `openhtc.io` alias and its own Stratum 1 would otherwise count
as two witnesses. One endpoint advertising a higher revision therefore cannot
set the reference. If two direct origins disagree on the hash of the newest
revision, there is no reference.

Being behind the reference is normal while a new revision replicates, so it
alone never changes the ranking. A destination is stale when it serves an older
revision than the reference and either condition holds:

- The reference manifest's publication time, its `T` field, is at least eight
  hours old.
- The destination's own `.cvmfs_last_snapshot` is at least eight hours old.
  This cache-busted read happens only for destinations that are behind, and
  only when the publication time does not already establish staleness.

Eight hours is the age of a replica's last successful snapshot at which the
upstream [cvmfs-servermon](https://github.com/cvmfs-contrib/cvmfs-servermon)
`updated` test reports WARNING. CVMFS writes `.cvmfs_last_snapshot` as
`date --utc` text after each successful snapshot. A missing, malformed, or
future time proves nothing and leaves the destination's rank unchanged.

Stale destinations still get every data check. They sort after current
destinations at the Stage 3 shortlist, replacement, final order, and
direct-origin fallback. A verified stale mirror therefore remains a fallback
and is chosen first only when no current destination passes. Revision numbers
never exclude a mirror.

The check cannot detect every stale mirror:

- When fewer than two direct origins are reachable, or they disagree, there is
  no reference.
- A mirror that lags by less than eight hours and keeps snapshotting keeps its
  speed rank.
- A plain read can reach a different CDN edge from the one the client later
  uses.
- Ages use the client's clock. A clock running behind makes references look
  newer and reduces demotions; one running ahead can demote a lagging mirror
  before eight hours have passed.
- The selector does not verify manifest signatures, so two direct origins
  serving the same forged manifest would still corroborate it. The CVMFS client
  verifies signatures at mount time and fails over to the next listed server.

The check does not guarantee detection of the lag that removed the IHEP CDN
alias in issue #1312, whose timing is not recorded. Runtime failover settings
(`CVMFS_LOW_SPEED_LIMIT`, `CVMFS_TIMEOUT`, `CVMFS_MAX_RETRIES`,
`CVMFS_HOST_RESET_AFTER`) remain in
[`config/cvmfs/default.local`](../../config/cvmfs/default.local).

File-bundle prefetching is enabled with `CVMFS_PREFETCH_FILEBUNDLES=yes` in
`config/cvmfs/default.local`. The pinned CVMFS client reads this option at
mount time.
When a published module opens its bundle trigger, CVMFS prefetches the listed
startup files asynchronously. Loading the module does not wait for those
downloads. The feature remains experimental and requires a publisher-defined
bundle; enabling the client alone does not select files to download. See the
[CVMFS file-bundle documentation](https://cvmfs.readthedocs.io/en/2.14/cpt-file-bundles/).

Rankings are cached in `~/.cache/neurodesktop/cvmfs-selection.env` for one day.
At startup, the primary must complete both hash-verified samples and the
latency requests within twice its recorded workload estimate. The first fallback
must also complete them; a failed transfer or a fallback with an estimate more
than 20% lower triggers a full re-ranking. The primary must also serve a
valid manifest. After the sequential transfer checks, the primary probe and
plain manifest reads from all cached destinations run in parallel.
A stale primary under the freshness rule above also triggers a full
re-ranking. This check sees only the cached destinations. It needs two of them
to be direct origins that corroborate a newer revision, so a cache of mostly
CDN endpoints cannot detect a stale primary until the next full selection.
A mirror that recovers is restored at the next full selection: after the
one-day cache expires, after a failed cache check, or with `--force-probe`. Old cache formats, changed candidate pools, expired caches, and
failed checks trigger a new benchmark. Cache contents are parsed as data, never
executed as shell commands. Config and cache writes are atomic. Eager startup
restores notebook ownership of the home cache path after root writes it.

These checks select mirrors at startup, not continuously while a mount is in
use. A failed mount forces a re-probe. Runtime failover only detects a server
that crosses the client's failure thresholds; it does not continuously compare
healthy mirrors. Use `cvmfs_server_select.sh --force-probe` to bypass the cache.
A benchmark measures this client's current network path and cannot guarantee
that its winner will remain fastest for every object or future workload.

Configuration lives in [`config/cvmfs/`](../../config/cvmfs/). CVMFS can be
disabled with `CVMFS_DISABLE=true`. The client keeps its cache in
`cvmfs_cache` in the home directory. Root startup creates it and assigns it to
the `cvmfs` user, as described in the
[startup flow](../architecture.md#container-initialization-flow).
The Dockerfile pins both the CVMFS client
package and the repository bootstrap package. It downloads the bootstrap from
the versioned upstream pool path and verifies it by SHA-256, so a moving
`latest` alias cannot change or interrupt a reproducible build.

The scheduled [CVMFS health workflow](../../.github/workflows/test-cvmfs.yml)
first mounts the authoritative Stratum 0 repository and compares it with
neurocommand's desired container inventory. Only after that source is complete
does it upload that validated inventory snapshot as a workflow artifact and fan
out across the advertised replicas and the fallback-list job. This turns a
publication omission into one source failure instead of an identical failure
from every downstream replica, ensures every replica checks the same snapshot
verified on Stratum 0, and avoids dozens of parallel downloads from
`raw.githubusercontent.com`.
The replica matrix is exactly the selector's candidate pool, including direct
Stratum 1 servers, geo-DNS names, and Cloudflare aliases. A unit test keeps
the two lists identical, so every mirror that users can select is checked for
a complete inventory. Both its single-server and fallback-list
jobs first run
[`check_cvmfs_mount.sh`](../../.github/workflows/check_cvmfs_mount.sh). It triggers
a repository read with a 45-second timeout and confirms a `fuse` or `fuse.cvmfs`
mount with source `cvmfs2` using `findmnt`. An unavailable mount produces one
mount-failure annotation and stops before inventory download, replica propagation
waits, or the FSL file copy.
The checker permits at most two read-and-mount checks within a shared
180-second verification budget. Each command's timeout is limited by the
remaining budget, reserving five seconds for kill grace and one second for
Bash's whole-second clock rounding. A failed first check records command exit
status and elapsed time before the second attempt. When the first repository
read fails, the checker waits 61 seconds before the second read, because autofs
[caches failed mounts for 60 seconds](https://man7.org/linux/man-pages/man8/automount.8.html)
and an immediate read only replays the cached failure. After a timed-out
read the wait is best effort: killing `ls` does not stop the autofs mount
attempt, which can fail later and start its cache then. It skips the second
read when the budget cannot fit that wait plus a 10-second read. A mount-type
failure after a successful read retries immediately. A recovered check is
visible in the log. Both attempts use the same configured
mirror and repository; the checker does not restart autofs or change servers.
Failure diagnostics include effective client configuration, the repository probe
and status, autofs status and journal, and client logs. Each diagnostic has a
10-second timeout. The diagnostic timeout runs under noninteractive sudo so it
can terminate privileged child processes. All mount checks and diagnostics have
a five-second kill grace period; diagnostic failures preserve the mount-failure
exit status.
The seven diagnostics can take a further 105 seconds including kill grace.
The verification budget does not include that diagnostic allowance.
Once the mount passes, both jobs use
[`check_cvmfs_inventory.sh`](../../.github/workflows/check_cvmfs_inventory.sh).
When `CVMFS_INVENTORY_FILE` is set (as in the downstream replica and
fallback-list jobs), the checker reads that pre-downloaded snapshot directly.
Otherwise, it downloads the desired inventory with bounded retries (three
attempts by default with exponential backoff and a 30-second per-attempt
timeout), surfaces `wget` error output when downloads fail, fails unavailable
or empty downloads, and reports every missing container in the snapshot before
failing. When `CVMFS_INVENTORY_OUTPUT` is set, the checker saves the exact
validated snapshot only after all entries pass. When the first comparison finds
a mismatch, the checker synchronously asks the mounted client to remount the
latest catalog and repeats the complete comparison against the same snapshot. The Stratum 0 job fails if that comparison still finds missing
entries. Replica jobs set `CVMFS_INVENTORY_REPLICA_RETRY=true` to allow one
further refresh after a 240-second propagation grace period. This wait does not
guarantee that replication finishes. Persistent omissions still fail the job.
The default is `false`, and complete inventories return without waiting. Every comparison checks all
entries from the original snapshot, including entries that were present earlier.
Each refresh has a 45-second timeout and a five-second kill grace period, uses
noninteractive sudo when needed, and records catalog status before and after.
A refresh failure or timeout still checks the inventory. After the final
comparison, the checker reports every remaining omission and exits with code 2.

A failing replica job reports that mirror's state on that run. It does not show
that the mirror should leave the selector pool or the matrix: a lagging or
briefly unreachable Stratum 1 or CDN alias normally recovers, and the incident
closes when the original job passes again. Repeated runs with the same mirror
outage join one issue, and only the first starts a repair agent; see
[how failures are grouped](agentic-workflows.md#events-lead-to-a-reviewable-result).
Remove an endpoint only after a maintainer decides to decommission it, and keep
the pool and matrix identical when doing so. See
[incident repair scope](agentic-workflows.md#incident-repair-scope).

When a maintainer announces that a mirror is shut down for a while, list it in
`CVMFS_PLANNED_OUTAGES` in the health workflow with the last UTC date to skip.
Until the end of that date, its job shows a warning and skips the check. The
check resumes the next day without another change. List every name of the
machine, including its CDN alias. An open incident for the mirror stays open
during the pause, because only a passed check closes it. The mirror stays in
the selector pool: clients skip a server that does not answer and can use it
again once it returns.

The scheduled [object-storage health workflow](../../.github/workflows/test-objectstorage.yml)
checks a validated snapshot of the same Neurocommand inventory. Each object's
HEAD request must finish successfully with HTTP 200. Redirects, other HTTP
responses except 404, and transport failures stop the check. Missing objects
receive up to three total checks, with a 30-second delay between attempts by
default. Persistent omissions produce one annotation per object and exit code 2.
The checker reports publication omissions; it does not upload or repair objects.

## Module cache warm-up

Lmod lists modules by reading every modulefile in `MODULEPATH`. On a cold
CVMFS cache, the first `ml av` therefore makes about 2,000 sequential CVMFS
requests. In a test container this took 55 seconds. Afterwards, Lmod reads one
per-user spider cache file, and `ml av` takes about 0.1 seconds. Request latency
sets that cost, so it is largest for users far from every mirror.

After the deferred worker's CVMFS attempt, it launches
[`warm_module_cache.sh`](../../config/jupyter/warm_module_cache.sh) in the
background. The script runs as the notebook user with a clean environment and
`nice -n 10`. It initializes Lmod before sourcing
`environment_variables.sh` so `LMOD_VERSION` is known when `LMOD_RC` is
configured.

When `/cvmfs/neurodesk.ardc.edu.au/lmod-cache/lmodrc.lua` is readable and
`NEURODESK_LMOD_SYSTEM_CACHE` is not `0`, both `environment_variables.sh` and
`jupyterlmod_modulepath.py` wire `LMOD_RC` to the pre-built CVMFS system spider
cache (appending on Lmod 8+ and preserving a pre-existing single-file `LMOD_RC`
on Lmod 6) and remove that entry if CVMFS becomes unavailable. When
`module --config-json` reports a readable system spider cache,
`warm_module_cache.sh` invalidates any existing user cache directory so newly
added local modules are never hidden, then warms both `module --quiet avail`
and `module --quiet --terse avail` without forcing a per-user cache rebuild.

Without an active system cache, `warm_module_cache.sh` creates the cache
directory reported by `module --config-json` (installed Lmod 8.7.60 uses
`~/.cache/lmod` and does not honor `XDG_CACHE_HOME`; the warm-up follows Lmod's
reported directory, including site overrides) with a private umask, invalidates
it so a restart lists tools published since the last build, and runs
`module avail` with `LMOD_SHORT_TIME=0` so Lmod writes the user cache even when
the build is quick. The build does not delay the worker's completion marker or
Slurm. It is skipped when CVMFS modules are unavailable or when
`NEURODESKTOP_LMOD_CACHE_WARMUP=0`, and it stops after 15 minutes. Failures are
logged and leave Lmod to build the cache on demand. An `ml av` that runs during
the warm-up still benefits from the modulefiles the warm-up has already
fetched. The warm-up runs whenever the deferred worker does, which includes
eager CVMFS with the default lazy Slurm. It does not run when both CVMFS and
Slurm use eager mode.

## Container kernels

`neurodesk kernel` registers the Python inside a tool container as a Jupyter
kernel, so a notebook can run with that container's libraries. The command is
installed from
[`config/jupyter/neurodesk_kernel.py`](../../config/jupyter/neurodesk_kernel.py):

```bash
neurodesk kernel add fsl/6.0.7.24    # or a bare tool name for its default version
neurodesk kernel list
neurodesk kernel remove fsl/6.0.7.24
```

`add` loads the module in a subshell to resolve its full name, so a bare tool
name selects the default version. This works whether or not the module is
already loaded in the calling shell. It then searches the loaded shell's `PATH`,
in order, first for a `python3` wrapper and then for `python`. Use
`--python COMMAND` to choose another wrapper the module provides, such as
`fslpython`.

A candidate counts only if it is a container wrapper for the requested module.
That means a script of at most 64 KiB, starting with `#!`, whose non-comment
lines run `neurodesk_container`, `apptainer` or `singularity` `exec` on an image
named after the module. The image name must be exactly the module name with `/`
replaced by `_`, then `_` and an eight-digit build date: `fsl/6.0.7.24` runs
`fsl_6.0.7.24_20261202.simg`, and `fsl_arm64/6.0.7.23` runs
`fsl_arm64_6.0.7.23_20261013.simg`. A prefix match is not enough:
`amico/2.1.0` must not accept `amico_2.1.0_arm64_20250512.simg`, which belongs
to the separate module `amico_2.1.0/arm64`. All published CVMFS modulefiles
except the `bidstools` meta-module follow this rule; that module has no
container of its own and is refused. Provenance comes from the
wrapper itself, not from parsing modulefiles, because Lmod's `show` output does
not escape quotes or brackets inside values. As a result, neither a
dependency's container nor the image's own Python is ever registered under the
requested module, whatever the modulefile does to `PATH`.

Each wrapper is probed with a short program that reports its Python version and
then imports `ipykernel_launcher`. A Python that runs but cannot import
ipykernel is reported as missing ipykernel. Any other failure, such as a missing
image or an Apptainer error, is reported as a launch failure with its last
error line. If no wrapper can run ipykernel, `add` lists each one it checked and
writes nothing. Nothing is installed into the container. The probe allows 10
minutes for the first CVMFS fetch, and module resolution allows 5 minutes. Both
run in their own session. On timeout, the session receives SIGTERM and, after a
5-second grace period, SIGKILL. That stops the whole process tree, including
Apptainer, the container's processes, and descendants that ignore SIGTERM.
Filesystem errors, such as an unwritable kernels directory, are reported with
the affected path instead of a traceback.

The kernelspec goes in the user's Jupyter data directory as
`neurodesk-<tool>-<version>`, so it persists with the home directory. Its
display name is `Python <version> (<module>)`, and the running server lists it
without a restart. The kernel command is `kernel_wrapper.sh` followed by the
absolute wrapper path, `-m ipykernel_launcher` and the connection file. The
transparent-singularity wrapper runs `neurodesk_container exec`, which owns bind
paths, GPU, overlay and display handling. It also uses `--cleanenv`, so the
kernel sees the container's own environment, such as FSL's `FSLDIR`, and loading
the module at launch would add nothing. Jupyter interrupts the kernel's process
group, which reaches the container's Python through the wrapper. A registered
kernel needs its container path at launch, so in lazy CVMFS mode it starts once
CVMFS is mounted.

The kernelspec's `metadata.neurodesk_container` records the module and wrapper.
`list` and `remove` act only on kernelspecs with that marker, and `remove`
matches the exact kernel name or stored module. `add` refreshes a kernel it
created for the same module. It refuses to replace an unmarked kernelspec, a
symbolic link, or a kernel created for a different module whose name maps to
the same kernel name. Writes go through a unique temporary file and an atomic
rename, under a lock in the kernels directory that serializes concurrent
invocations. The unit tests use a fake Lmod. `tests/container/test_container_kernels.py`
covers, in the installed image:

- an FSL 6.0.7.24 kernel, including interrupt and graceful shutdown
- the Tcl-only FSL 6.0.6.4 module with its explicit `--python fslpython` wrapper
- refusal to register DataLad 1.8.0, with evidence that its Python ran and
  could not import ipykernel

When updating these pins, check the [published module inventory](https://github.com/NeuroDesk/neurocommand/blob/main/cvmfs/log.txt)
and run all three cases in the image. A container directory can remain on
CVMFS after its modulefile leaves the catalog.

## Build-time CVMFS setup

The active repository configuration is generated at startup by
`cvmfs_server_select.sh` (see above). The image bakes in
[`config/cvmfs/neurodesk.ardc.edu.au.conf`](../../config/cvmfs/neurodesk.ardc.edu.au.conf)
as a static default so mounts that happen before the selection ran still work;
PR acceptance and production image tests generate a verified mirror ranking
on the host before mounting. Other CVMFS host jobs can use the static default.

## Neurocommand

Neurocommand is cloned from
[`neurodesk/neurocommand`](https://github.com/neurodesk/neurocommand) during the
build. It provides the CLI and module system for neuroimaging tools, uses Lmod
for module management, and stores containers in
`/neurodesktop-storage/containers`.

Neurocommand may keep bundled module files in a real
`/neurocommand/local/containers` directory. Image build and startup preserve
that directory and create the storage symlink only when the path is absent.
Existing files and symlinks are also preserved. The launchers use
`NEURODESKTOP_LOCAL_CONTAINERS` for the container store; Sherlock sets it to
the shared group store bound into the image.

The notebook user owns `/neurocommand`. The Neurodesk menu's **Update**
entry runs `/usr/local/bin/neurodesk-update`, which invokes
`bash build.sh --update` in that checkout as the current user. The helper
restores the generated `local/bin/update.sh` launcher after each rebuild,
including failed builds. The terminal waits for Enter and preserves the update's
exit status. Menu updates require no sudo access.

Root startup repairs checkout ownership when the notebook UID or GID changes.
It does not execute checkout code or traverse symbolic links, and skips files
with multiple hard links. Read-only or foreign-owned HPC checkouts refuse the
update with a permission error. The helper also refuses root execution.

Container kernel readiness has a 180-second default budget, configured by
`MappingKernelManager.kernel_info_timeout` in the image's Jupyter Server config.
The patched documents WebSocket bridge uses the same budget, allowing cold
CVMFS imports to finish before its readiness probe gives up. Operators can
override the trait in server configuration or single-user server arguments.
This bounds the initial handshake; it does not repair an already-stuck session
or guarantee recovery when startup exceeds the budget.
The budget also applies to upstream kernel startup and restart checks, so a
failed restart can take up to 180 seconds to report.
