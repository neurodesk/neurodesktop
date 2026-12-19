#!/usr/bin/env bash
set -euo pipefail

# Keep the scanner version used by trivy-action v0.36.0, without its redirector.
version=0.70.0
case "$(uname -m)" in
    x86_64)
        arch=64bit
        pinned_sha256="8b4376d5d6befe5c24d503f10ff136d9e0c49f9127a4279fd110b727929a5aa9"
        ;;
    aarch64|arm64)
        arch=ARM64
        pinned_sha256="2f6bb988b553a1bbac6bdd1ce890f5e412439564e17522b88a4541b4f364fc8d"
        ;;
    *) echo "Unsupported Trivy runner architecture" >&2; exit 1 ;;
esac
expected_sha256="${NEURODESKTOP_TRIVY_EXPECTED_SHA256:-$pinned_sha256}"
: "${RUNNER_TEMP:?}" "${GITHUB_PATH:?}"
work=$(mktemp -d "${RUNNER_TEMP}/trivy-download.XXXXXX")
trap 'rm -rf "$work"' EXIT
archive="trivy_${version}_Linux-${arch}.tar.gz"
checksums="trivy_${version}_checksums.txt"
release="https://github.com/aquasecurity/trivy/releases/download/v${version}"
for asset in "$archive" "$checksums"; do
    curl --fail --show-error --silent --location --retry 5 --retry-all-errors \
        --connect-timeout 20 --max-time 300 \
        "${release}/${asset}" --output "${work}/${asset}"
done
(
    cd "$work"
    awk -v archive="$archive" '$2 == archive { print; found = 1 } END { exit !found }' \
        "$checksums" > selected.sha256
    sha256sum --check --strict selected.sha256
    printf '%s  %s\n' "$expected_sha256" "$archive" | sha256sum --check --strict -
    tar -xzf "$archive" trivy
)
install_dir="${RUNNER_TEMP}/neurodesktop-trivy"
mkdir -p "$install_dir"
install -m 755 "${work}/trivy" "${install_dir}/trivy"
"${install_dir}/trivy" --version
printf '%s\n' "$install_dir" >> "$GITHUB_PATH"
