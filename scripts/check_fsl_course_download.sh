#!/usr/bin/env bash
# Download the FSL course archive once, the way a course participant would, and check that it is usable.
# There is deliberately no retry: a dropped connection is the fault this check exists to report.

set -euo pipefail

ARCHIVE_URL="${1:-https://fsl.fmrib.ox.ac.uk/fslcourse/downloads/preCourse.tar.gz}"
STRUCTURAL_IMAGE="fsl_course_data/intro/structural.nii.gz"

workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT
archive="$workdir/course.tar.gz"

echo "Downloading $ARCHIVE_URL"
curl_status=0
metrics=$(curl \
    --location \
    --fail \
    --silent \
    --show-error \
    --connect-timeout 30 \
    --max-time 900 \
    --output "$archive" \
    --write-out 'http=%{http_code} bytes=%{size_download} connect=%{time_connect}s tls=%{time_appconnect}s total=%{time_total}s' \
    "$ARCHIVE_URL") || curl_status=$?
echo "$metrics"
if [[ "$curl_status" -ne 0 ]]; then
    echo "ERROR: FSL course download failed (curl status $curl_status)."
    exit 1
fi

# tar reads to the end of the archive, so this also detects a truncated or corrupt download.
if ! tar -xzf "$archive" -C "$workdir" "$STRUCTURAL_IMAGE"; then
    echo "ERROR: FSL course archive is corrupt or does not contain $STRUCTURAL_IMAGE."
    exit 1
fi
if ! gzip -t "$workdir/$STRUCTURAL_IMAGE"; then
    echo "ERROR: $STRUCTURAL_IMAGE in the FSL course archive is corrupt."
    exit 1
fi

echo "FSL course archive downloaded and verified."
