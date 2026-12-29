#!/usr/bin/env bash

set -euo pipefail

INVENTORY_URL="${CVMFS_INVENTORY_URL:-https://raw.githubusercontent.com/NeuroDesk/neurocommand/main/cvmfs/log.txt}"
INVENTORY_FILE="${CVMFS_INVENTORY_FILE:-}"
INVENTORY_OUTPUT="${CVMFS_INVENTORY_OUTPUT:-}"
DOWNLOAD_ATTEMPTS="${CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS:-3}"
DOWNLOAD_RETRY_DELAY="${CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY:-5}"
REPOSITORY_ROOT="${CVMFS_REPOSITORY_ROOT:-/cvmfs/neurodesk.ardc.edu.au}"
REPOSITORY_NAME="${CVMFS_REPOSITORY_NAME:-$(basename "$REPOSITORY_ROOT")}"

refresh_delays=(0)
case "${CVMFS_INVENTORY_REPLICA_RETRY:-false}" in
    true) refresh_delays+=(240) ;;
    false) ;;
    *)
        echo "ERROR: CVMFS_INVENTORY_REPLICA_RETRY must be true or false."
        exit 1
        ;;
esac

if [[ ! "$DOWNLOAD_ATTEMPTS" =~ ^[0-9]+$ ]] || (( 10#$DOWNLOAD_ATTEMPTS == 0 )); then
    echo "ERROR: CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS must be a positive integer."
    exit 1
fi
if [[ ! "$DOWNLOAD_RETRY_DELAY" =~ ^[0-9]+$ ]]; then
    echo "ERROR: CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY must be a non-negative integer."
    exit 1
fi
DOWNLOAD_ATTEMPTS=$((10#$DOWNLOAD_ATTEMPTS))
DOWNLOAD_RETRY_DELAY=$((10#$DOWNLOAD_RETRY_DELAY))

temp_files=()
cleanup() {
    if (( ${#temp_files[@]} > 0 )); then
        rm -f "${temp_files[@]}"
    fi
}
trap cleanup EXIT

if [[ -n "$INVENTORY_FILE" ]]; then
    if [[ ! -f "$INVENTORY_FILE" || ! -r "$INVENTORY_FILE" ]]; then
        echo "ERROR: could not read CVMFS inventory file: $INVENTORY_FILE"
        exit 1
    fi
    if [[ ! -s "$INVENTORY_FILE" ]]; then
        echo "ERROR: CVMFS inventory file was empty: $INVENTORY_FILE"
        exit 1
    fi
    inventory_file="$INVENTORY_FILE"
else
    inventory_file=$(mktemp) || {
        echo "ERROR: could not create a temporary CVMFS inventory file."
        exit 1
    }
    temp_files+=("$inventory_file")

    download_error_file=$(mktemp) || {
        echo "ERROR: could not create a temporary CVMFS inventory error log."
        exit 1
    }
    temp_files+=("$download_error_file")

    attempt=1
    delay=$DOWNLOAD_RETRY_DELAY
    while true; do
        wget_status=0
        : > "$download_error_file"
        : > "$inventory_file"
        wget --no-verbose --timeout=30 --tries=1 \
            --output-document="$inventory_file" "$INVENTORY_URL" \
            2>"$download_error_file" || wget_status=$?

        if (( wget_status == 0 )) && [[ -s "$inventory_file" ]]; then
            break
        fi

        if (( attempt < DOWNLOAD_ATTEMPTS )); then
            if (( wget_status != 0 )); then
                echo "WARNING: CVMFS inventory download attempt $attempt/$DOWNLOAD_ATTEMPTS failed (wget exit $wget_status); retrying in ${delay}s."
            else
                echo "WARNING: CVMFS inventory download attempt $attempt/$DOWNLOAD_ATTEMPTS was empty; retrying in ${delay}s."
            fi
            if [[ -s "$download_error_file" ]]; then
                cat "$download_error_file"
            fi
            sleep "$delay"
            attempt=$((attempt + 1))
            delay=$((delay * 2))
            continue
        fi

        if (( wget_status != 0 )); then
            if [[ -s "$download_error_file" ]]; then
                cat "$download_error_file"
            fi
            echo "ERROR: could not download CVMFS inventory from $INVENTORY_URL (wget exit $wget_status)."
            exit 1
        fi

        echo "ERROR: CVMFS inventory download was empty: $INVENTORY_URL"
        exit 1
    done
fi

images=()
invalid_count=0
while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -n "$line" ]] || continue
    image="${line%%[[:space:]]*}"

    case "$image" in
        ""|.|..|*[!A-Za-z0-9._+-]*)
            echo "ERROR: invalid container identifier in CVMFS inventory: $line"
            invalid_count=$((invalid_count + 1))
            continue
            ;;
    esac

    images+=("$image")
done < "$inventory_file"

entry_count=${#images[@]}
if [[ "$entry_count" -eq 0 ]]; then
    echo "ERROR: CVMFS inventory did not contain any container entries."
    exit 1
fi
if [[ "$invalid_count" -ne 0 ]]; then
    echo "ERROR: $invalid_count invalid CVMFS inventory entries were found."
    exit 1
fi

missing_images=()
find_missing_images() {
    local image
    local commands_file

    missing_images=()
    for image in "${images[@]}"; do
        commands_file="$REPOSITORY_ROOT/containers/$image/commands.txt"
        if [[ ! -f "$commands_file" ]]; then
            missing_images+=("$image")
        fi
    done
}

# The health jobs run on Linux with GNU timeout and passwordless sudo.
# Diagnostics are best effort; a failed refresh never hides omissions.
catalog_status() {
    timeout --kill-after=5s 10s cvmfs_config stat -v "$REPOSITORY_NAME" || true
}

refresh_catalog() {
    local -a prefix=()
    if [[ "$EUID" -ne 0 ]]; then
        prefix=(sudo -n)
    fi
    "${prefix[@]}" timeout --kill-after=5s 45s \
        cvmfs_talk -i "$REPOSITORY_NAME" remount sync
}

find_missing_images
for delay in "${refresh_delays[@]}"; do
    [[ "${#missing_images[@]}" -ne 0 ]] || break
    if [[ "$delay" -gt 0 ]]; then
        echo "WARNING: ${#missing_images[@]} CVMFS inventory entries remain missing; waiting $delay seconds for replica propagation before the final refresh."
        sleep "$delay"
    fi
    echo "WARNING: ${#missing_images[@]} CVMFS inventory entries were not visible; refreshing the catalog before checking again."
    catalog_status
    if ! refresh_catalog; then
        echo "WARNING: CVMFS catalog refresh failed or timed out; checking the same inventory again."
    fi
    catalog_status
    find_missing_images
done

missing_count=${#missing_images[@]}
if [[ "$missing_count" -ne 0 ]]; then
    for image in "${missing_images[@]}"; do
        echo "ERROR: CVMFS inventory entry is missing commands.txt: $image"
        echo "::error title=CVMFS inventory mismatch::$image is missing from the mounted repository"
    done
    echo "ERROR: $missing_count of $entry_count CVMFS inventory entries are missing."
    exit 2
fi

if [[ -n "$INVENTORY_OUTPUT" ]]; then
    output_dir=$(dirname "$INVENTORY_OUTPUT")
    mkdir -p "$output_dir"
    if [[ ! "$inventory_file" -ef "$INVENTORY_OUTPUT" ]]; then
        staged_output=$(mktemp "$output_dir/.cvmfs-inventory.XXXXXX")
        temp_files+=("$staged_output")
        cp "$inventory_file" "$staged_output"
        mv "$staged_output" "$INVENTORY_OUTPUT"
    fi
fi

echo "Validated $entry_count CVMFS inventory entries."
