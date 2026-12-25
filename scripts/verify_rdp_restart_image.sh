#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 1 ] || [[ "$1" == -* ]] || [ -z "$1" ]; then
    echo 'Usage: verify_rdp_restart_image.sh IMAGE' >&2
    exit 2
fi

image_ref=$1
rdp_container=""

cleanup() {
    local status=$?
    trap - EXIT
    if [ -n "$rdp_container" ]; then
        if [ "$status" -ne 0 ]; then
            echo '::group::RDP restart test container log tail' >&2
            docker logs --tail 120 "$rdp_container" >&2 || true
            echo '::endgroup::' >&2
        fi
        if ! docker rm -f "$rdp_container" >/dev/null 2>&1; then
            echo 'Could not remove the RDP restart test container.' >&2
            if [ "$status" -eq 0 ]; then status=1; fi
        fi
    fi
    exit "$status"
}
trap cleanup EXIT

wait_for_rdp() {
    local label=$1
    local ready=0
    local code nb_uid rdp_port i

    for i in $(seq 1 60); do
        if ! docker inspect -f '{{.State.Running}}' "$rdp_container" 2>/dev/null | grep -q true; then
            echo "Container exited during ${label}." >&2
            return 1
        fi
        code=$(docker exec "$rdp_container" curl -so /dev/null -w '%{http_code}' \
            --max-time 2 http://localhost:8888/api/status 2>/dev/null || echo 000)
        if [[ "$code" =~ ^[1-4][0-9]{2}$ ]]; then
            echo "Jupyter ready after ${label} (~$((i * 2))s, HTTP ${code})"
            ready=1
            break
        fi
        sleep 2
    done
    if [ "$ready" -ne 1 ]; then
        echo "Jupyter did not answer after ${label}." >&2
        return 1
    fi

    nb_uid=$(docker exec -u root "$rdp_container" id -u jovyan)
    rdp_port=$(docker exec -u jovyan "$rdp_container" cat "/run/neurodesktop/rdp/${nb_uid}/port" 2>/dev/null || true)
    if [[ ! "$rdp_port" =~ ^[0-9]+$ ]]; then
        echo "Missing or invalid /run/neurodesktop/rdp/${nb_uid}/port after ${label}." >&2
        return 1
    fi

    for _ in $(seq 1 30); do
        if docker exec -u root "$rdp_container" bash -c '
            port=$1
            pgrep -x xrdp >/dev/null && pgrep -x xrdp-sesman >/dev/null || exit 1
            listeners=$(ss -H -lnt "sport = :${port}")
            [ -n "$listeners" ] || exit 1
            while read -r _ _ _ addr _; do
                [ "$addr" = "127.0.0.1:${port}" ] || exit 1
            done <<<"$listeners"
        ' check-rdp "$rdp_port"; then
            echo "RDP ready after ${label}: xrdp and xrdp-sesman running on 127.0.0.1:${rdp_port}"
            return 0
        fi
        sleep 1
    done

    echo "RDP did not become ready on 127.0.0.1:${rdp_port} within 30s after ${label}." >&2
    return 1
}

rdp_container=$(docker create --shm-size=1gb --user root \
    --name "neurodesktop-rdp-restart-test-$$" \
    -e CVMFS_DISABLE=true \
    -e NEURODESKTOP_SLURM_ENABLE=0 \
    "$image_ref")
docker start "$rdp_container"

wait_for_rdp "initial start"

docker kill "$rdp_container"
# A killed container keeps the PID files that used to stop xrdp from starting.
for daemon in xrdp xrdp-sesman; do
    if ! docker cp "$rdp_container:/run/xrdp/$daemon.pid" - >/dev/null; then
        echo "The killed container has no $daemon PID file, so this check proves nothing." >&2
        exit 1
    fi
done
docker start "$rdp_container"
wait_for_rdp "docker kill and start"

docker stop "$rdp_container"
docker start "$rdp_container"
wait_for_rdp "docker stop and start"

docker restart "$rdp_container"
wait_for_rdp "docker restart"

docker exec -e NEURODESKTOP_TEST_ALLOW_GLOBAL_DESKTOP_SERVICES=1 \
    -u jovyan "$rdp_container" \
    pytest /opt/tests/test_desktops.py -k test_guac_rdp_tunnel -v
