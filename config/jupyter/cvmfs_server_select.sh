#!/bin/bash
# Benchmark distinct CVMFS destinations, then validate real data transfers.
# The Python helper uses only the standard library and the image's curl.
# --force-probe bypasses the performance-validated, one-day selection cache.

TARGET_CONFIG="${NEURODESKTOP_CVMFS_TARGET_CONFIG:-/etc/cvmfs/config.d/neurodesk.ardc.edu.au.conf}"
CACHE_FILE="${NEURODESKTOP_CVMFS_CACHE_FILE:-${HOME}/.cache/neurodesktop/cvmfs-selection.env}"
TTL_SECONDS="${NEURODESKTOP_CVMFS_SELECTION_TTL_SECONDS:-86400}"
DEFAULT_HOST_POOL="
http://cvmfs-geoproximity.neurodesk.org
http://cvmfs.neurodesk.org
http://cvmfs-brisbane.neurodesk.org
http://cvmfs-melbourne.neurodesk.org
http://cvmfs-sydney.neurodesk.org
http://cvmfs-perth.neurodesk.org
http://cvmfs-jetstream.neurodesk.org
http://cvmfs-toronto.neurodesk.org
http://cvmfs-frankfurt.neurodesk.org
http://cvmfs01.nikhef.nl:8000
http://cvmfs-s1bnl.opensciencegrid.org:8000
http://cvmfs-s1fnal.opensciencegrid.org:8000
http://cvmfs-s1goc.opensciencegrid.org:8000
http://cvmfs-stratum-one.ihep.ac.cn:8000
http://sampacs01.if.usp.br:8000
http://s1brisbane-cvmfs.openhtc.io
http://s1melbourne-cvmfs.openhtc.io
http://s1sydney-cvmfs.openhtc.io
http://s1perth-cvmfs.openhtc.io
http://s1nikhef-cvmfs.openhtc.io
http://s1osggoc-cvmfs.openhtc.io:8080
http://s1bnl-cvmfs.openhtc.io:8080
http://s1fnal-cvmfs.openhtc.io:8080
http://s1sampa-cvmfs.openhtc.io:8080
http://s1ral-cvmfs.openhtc.io
http://s1ihep-cvmfs.openhtc.io
"
HOST_POOL="${NEURODESKTOP_CVMFS_HOST_POOL:-${DEFAULT_HOST_POOL}}"

# Static fallback when nothing is measurable (e.g. captive portal lets DNS
# through but blocks HTTP): distinct origins on three continents plus CDN entry
# points, ordered for each client by the GeoAPI. Use concrete hostnames: the
# geo-DNS aliases currently resolve to the Jetstream host, so listing them
# beside it would make failover retry the same machine. List a host whose
# GeoAPI answers first (Jetstream's returned HTTP 500 when this was written).
# Keep in sync with config/cvmfs/neurodesk.ardc.edu.au.conf.
FALLBACK_SERVER_URL="http://cvmfs-frankfurt.neurodesk.org/cvmfs/@fqrn@;http://cvmfs-sydney.neurodesk.org/cvmfs/@fqrn@;http://cvmfs-jetstream.neurodesk.org/cvmfs/@fqrn@;http://cvmfs-toronto.neurodesk.org/cvmfs/@fqrn@;http://s1brisbane-cvmfs.openhtc.io/cvmfs/@fqrn@;http://s1nikhef-cvmfs.openhtc.io/cvmfs/@fqrn@"

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [ "${EUID:-1}" -eq 0 ]; then
    PATH="/usr/sbin:/usr/bin:/sbin:/bin"
    export PATH
    if [ -x /usr/bin/python3 ]; then
        /usr/bin/python3 -I "${script_dir}/cvmfs_server_select.py" \
            --host-pool "$HOST_POOL" --target-config "$TARGET_CONFIG" \
            --cache-file "$CACHE_FILE" --ttl "$TTL_SECONDS" \
            --fallback "$FALLBACK_SERVER_URL" "$@"
    else
        python3 -I "${script_dir}/cvmfs_server_select.py" \
            --host-pool "$HOST_POOL" --target-config "$TARGET_CONFIG" \
            --cache-file "$CACHE_FILE" --ttl "$TTL_SECONDS" \
            --fallback "$FALLBACK_SERVER_URL" "$@"
    fi
    exit $?
fi
python3 "${script_dir}/cvmfs_server_select.py" \
    --host-pool "$HOST_POOL" --target-config "$TARGET_CONFIG" \
    --cache-file "$CACHE_FILE" --ttl "$TTL_SECONDS" \
    --fallback "$FALLBACK_SERVER_URL" "$@"
exit $?
