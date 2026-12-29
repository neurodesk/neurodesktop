#!/usr/bin/env bash

set -euo pipefail

INVENTORY_URL="${CVMFS_INVENTORY_URL:-https://raw.githubusercontent.com/NeuroDesk/neurocommand/main/cvmfs/log.txt}"
INVENTORY_FILE="${CVMFS_INVENTORY_FILE:-}"
INVENTORY_SAVE_PATH="${CVMFS_INVENTORY_SAVE_PATH:-}"
DOWNLOAD_ATTEMPTS="${CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS:-3}"
DOWNLOAD_RETRY_DELAY="${CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY:-5}"
DOWNLOAD_TIMEOUT="${CVMFS_INVENTORY_DOWNLOAD_TIMEOUT:-30}"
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

if [[ ! "$DOWNLOAD_ATTEMPTS" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS must be a positive integer."
    exit 1
fi
if [[ ! "$DOWNLOAD_RETRY_DELAY" =~ ^(0|[1-9][0-9]*)$ ]]; then
    echo "ERROR: CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY must be a non-negative integer."
    exit 1
fi
if [[ ! "$DOWNLOAD_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: CVMFS_INVENTORY_DOWNLOAD_TIMEOUT must be a positive integer."
    exit 1
fi

workdir=$(mktemp -d) || {
    echo "ERROR: could not create a temporary CVMFS inventory directory."
    exit 1
}
trap 'rm -rf "$workdir"' EXIT
inventory_file="$workdir/inventory.txt"
download_log="$workdir/wget.log"

if [[ -n "$INVENTORY_FILE" ]]; then
    if [[ ! -f "$INVENTORY_FILE" || ! -r "$INVENTORY_FILE" ]]; then
        echo "ERROR: could not read CVMFS inventory file: $INVENTORY_FILE"
        exit 1
    fi
    if [[ ! -s "$INVENTORY_FILE" ]]; then
        echo "ERROR: CVMFS inventory file was empty: $INVENTORY_FILE"
        exit 1
    fi
    cat -- "$INVENTORY_FILE" > "$inventory_file"
else
    download_ok=false
    last_failure=""
    wget_status=0
    for ((attempt = 1; attempt <= DOWNLOAD_ATTEMPTS; attempt++)); do
        rm -f "$inventory_file" "$download_log"
        wget_status=0
        if wget --no-verbose --timeout="$DOWNLOAD_TIMEOUT" --tries=1 \
            --output-document="$inventory_file" "$INVENTORY_URL" \
            >"$download_log" 2>&1; then
            if [[ -s "$inventory_file" ]]; then
                download_ok=true
                break
            fi
            last_failure="empty"
            if [[ "$attempt" -lt "$DOWNLOAD_ATTEMPTS" ]]; then
                echo "WARNING: CVMFS inventory download was empty from $INVENTORY_URL (attempt $attempt/$DOWNLOAD_ATTEMPTS); retrying in $DOWNLOAD_RETRY_DELAY seconds."
            fi
        else
            wget_status=$?
            last_failure="wget"
            if [[ "$attempt" -lt "$DOWNLOAD_ATTEMPTS" ]]; then
                echo "WARNING: could not download CVMFS inventory from $INVENTORY_URL (attempt $attempt/$DOWNLOAD_ATTEMPTS, wget exit status $wget_status); retrying in $DOWNLOAD_RETRY_DELAY seconds."
                if [[ -s "$download_log" ]]; then
                    cat "$download_log"
                fi
            fi
        fi
        if [[ "$attempt" -lt "$DOWNLOAD_ATTEMPTS" && "$DOWNLOAD_RETRY_DELAY" -gt 0 ]]; then
            sleep "$DOWNLOAD_RETRY_DELAY"
        fi
    done

    if [[ "$download_ok" != "true" ]]; then
        if [[ "$last_failure" == "empty" ]]; then
            echo "ERROR: CVMFS inventory download was empty: $INVENTORY_URL"
        else
            if [[ -s "$download_log" ]]; then
                cat "$download_log"
            fi
            echo "ERROR: could not download CVMFS inventory from $INVENTORY_URL (wget exit status $wget_status)."
        fi
        exit 1
    fi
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

if [[ -n "$INVENTORY_SAVE_PATH" ]]; then
    if [[ -d "$INVENTORY_SAVE_PATH" ]]; then
        echo "ERROR: CVMFS_INVENTORY_SAVE_PATH must be a file path, not a directory: $INVENTORY_SAVE_PATH"
        exit 1
    fi
    save_dir=$(dirname "$INVENTORY_SAVE_PATH")
    mkdir -p "$save_dir"
    tmp_save=$(mktemp "$save_dir/.cvmfs-inventory.XXXXXX") || {
        echo "ERROR: could not create a temporary file to save CVMFS inventory at $INVENTORY_SAVE_PATH."
        exit 1
    }
    if ! cat -- "$inventory_file" > "$tmp_save" || ! mv -f "$tmp_save" "$INVENTORY_SAVE_PATH"; then
        rm -f "$tmp_save"
        echo "ERROR: could not save CVMFS inventory to $INVENTORY_SAVE_PATH."
        exit 1
    fi
fi

echo "Validated $entry_count CVMFS inventory entries."
