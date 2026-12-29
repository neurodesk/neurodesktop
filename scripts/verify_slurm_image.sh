#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 1 ] || [[ "$1" == -* ]] || [ -z "$1" ]; then
    echo 'Usage: verify_slurm_image.sh IMAGE' >&2
    exit 2
fi

image_ref=$1
# Register only IDs returned by docker create. A name may already be in use.
containers=()
cleanup() {
    local status=$? container
    trap - EXIT
    for container in "${containers[@]}"; do
        if ! docker stop "$container" >/dev/null || ! docker rm "$container" >/dev/null; then
            echo "Could not remove Slurm test container $container." >&2
            if [ "$status" -eq 0 ]; then status=1; fi
        fi
    done
    exit "$status"
}
trap cleanup EXIT

slurm_container=$(docker create --init --user root --name "neurodesktop-slurm-test-$$" \
    -e NEURODESKTOP_SLURM_ENABLE=1 -e NEURODESKTOP_SLURM_MODE=local \
    --entrypoint /bin/bash "$image_ref" -c 'sleep infinity')
containers+=("$slurm_container")
docker start "$slurm_container"

# Each container must create its own MUNGE key on first startup rather than
# inheriting one from the image.
docker exec "$slurm_container" bash -c '
    if [ -e /etc/munge/munge.key ] || [ -L /etc/munge/munge.key ]; then
        echo "Image must not contain /etc/munge/munge.key." >&2
        exit 1
    fi'

# Check the owner and mode of the MUNGE key, then run the given command on the key
# and the copy of the first one. Both stay inside the container.
check_munge_key() {
    docker exec "$slurm_container" bash -c '
        key=/etc/munge/munge.key
        if [ ! -s "$key" ] || [ "$(stat -c "%U:%G %a" "$key")" != "munge:munge 400" ]; then
            echo "MUNGE key is missing, empty, or has the wrong owner or mode." >&2
            exit 1
        fi
        if ! "$@" "$key" /root/first-munge.key; then
            echo "MUNGE key could not be copied, or a restart changed it." >&2
            exit 1
        fi' check-munge-key "$@"
}

# Root-run MariaDB commands must ignore user option files on first start and restart.
docker exec --user jovyan "$slurm_container" bash -c '
    printf "%s\n" \
        "[client]" "nd-ignored-client-option=1" \
        "[mysql]" "nd-ignored-mysql-option=1" \
        "[mariadb]" "nd-ignored-mariadb-option=1" \
        "[client-server]" "nd-ignored-client-server-option=1" \
        "[mysqld]" "nd-ignored-mysqld-option=1" \
        "[mariadbd]" "nd-ignored-mariadbd-option=1" \
        "[server]" "nd-ignored-server-option=1" \
        "[mariadb-install-db]" "nd-ignored-install-option=1" \
        "[mysql_install_db]" "nd-ignored-mysql-install-option=1" \
        > "$HOME/.my.cnf"'

docker exec "$slurm_container" /opt/neurodesktop/setup_and_start_slurm.sh
check_munge_key cp
docker exec "$slurm_container" bash -c '
    if ! scontrol show config | grep -Eq "^AccountingStorageType += accounting_storage/slurmdbd$"; then
        echo "Slurm started without its accounting database." >&2
        exit 1
    fi'

# Print the ID of a finished job once accounting has recorded it.
record_job() {
    docker exec --user jovyan "$slurm_container" bash -c '
        job=$(timeout 120 sbatch --parsable --wait --output=/dev/null --wrap=true) || exit 1
        for _ in {1..30}; do
            if [ "$(sacct -n -X -P -j "$job" -o State)" = COMPLETED ]; then
                echo "$job"
                exit 0
            fi
            sleep 1
        done
        echo "Accounting did not record job $job." >&2
        exit 1'
}

# Stop the container with the given Docker command, start it again, and require
# accounting to be on with the given jobs still recorded.
restart_and_check_accounting() {
    local stop_command=$1
    shift
    docker "$stop_command" "$slurm_container"
    docker start "$slurm_container"
    docker exec "$slurm_container" /opt/neurodesktop/setup_and_start_slurm.sh
    check_munge_key cmp -s
    docker exec "$slurm_container" bash -c '
        if ! scontrol show config | grep -Eq "^AccountingStorageType += accounting_storage/slurmdbd$"; then
            echo "Slurm came back without its accounting database." >&2
            exit 1
        fi
        for job; do
            if [ "$(sacct -a -n -X -P -j "$job" -o State)" != COMPLETED ]; then
                echo "Accounting lost job $job." >&2
                exit 1
            fi
        done' check-accounting "$@"
}

# Each restart must start from the state it is meant to test. Run the given test
# in the controller's state directory and stop with the message if it fails.
require_state() {
    if ! docker exec --workdir /var/spool/slurmctld "$slurm_container" bash -c "$1"; then
        echo "$2" >&2
        exit 1
    fi
}

# The first stop is forced, and comes before the first five-minute checkpoint of
# slurmctld: the MariaDB socket is stale and the controller state incomplete.
# slurmctld saves its queue up to five seconds late, so wait for the first save.
first_job=$(record_job)
docker exec "$slurm_container" timeout 30 bash -c \
    'until [ -e /var/spool/slurmctld/job_state ]; do sleep 0.5; done'
require_state '[ -S /run/mysqld/mysqld.sock ] && [ -e clustername ] && [ ! -e assoc_usage ]' \
    'Slurm already saved its complete state, so an early stop cannot be tested.'
restart_and_check_accounting kill "$first_job"
second_job=$(record_job)
if [ "$second_job" -le "$first_job" ]; then
    echo "Job $second_job reused an ID from before the restart." >&2
    exit 1
fi

# A clean controller exit writes its complete state, which must survive as well:
# the held job exists only there.
held_job=$(docker exec --user jovyan "$slurm_container" \
    sbatch --parsable --hold --output=/dev/null --wrap=true)
docker exec "$slurm_container" pkill -x slurmctld
docker exec "$slurm_container" timeout 30 bash -c \
    'while pgrep -x slurmctld >/dev/null; do sleep 0.5; done'
require_state 'ls clustername assoc_usage fed_mgr_state job_state node_state resv_state trigger_state' \
    'slurmctld did not save its complete state on a clean exit.'
restart_and_check_accounting stop "$first_job" "$second_job"
held_state=$(docker exec "$slurm_container" squeue -h -j "$held_job" -o %T)
if [ "$held_state" != PENDING ]; then
    echo "The queue lost held job $held_job across a restart." >&2
    exit 1
fi
docker exec "$slurm_container" scancel "$held_job"
record_job

docker exec --user jovyan "$slurm_container" pytest /opt/tests/test_slurm.py -v
docker exec "$slurm_container" pytest /opt/tests/test_slurm_multiuser.py -v

# Requesting cgroup mode on a writable non-cgroup directory must fall back to
# non-cgroup mode after real slurmd daemonizes and exits, and still run jobs.
docker stop "$slurm_container"
docker start "$slurm_container"
docker exec "$slurm_container" mkdir -p /tmp/nd-fake-cgroup
fallback_status=0
fallback_output=$(docker exec -e NEURODESKTOP_SLURM_USE_CGROUP=1 \
    -e NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT=/tmp/nd-fake-cgroup \
    "$slurm_container" /opt/neurodesktop/setup_and_start_slurm.sh 2>&1) || fallback_status=$?
printf '%s\n' "$fallback_output"
if [ "$fallback_status" -ne 0 ]; then
    exit "$fallback_status"
fi
if ! grep -Fq "SLURM fallback activated" <<< "$fallback_output"; then
    echo "Slurm setup did not report a cgroup fallback." >&2
    exit 1
fi
docker exec "$slurm_container" bash -c '
    if ! scontrol show config | grep -Eq "^ProctrackType += proctrack/linuxproc$"; then
        echo "Slurm did not fall back to proctrack/linuxproc after a cgroup startup failure." >&2
        exit 1
    fi'
record_job

# Docker rejects writable-cgroups on Fusion's rootless daemon.
if [[ ${RUNNER_ARCH:-} == ARM64 && ${DOCKER_HOST:-} == unix:///run/arc-docker/docker.sock ]]; then
    echo '::warning::Skipping Slurm limit enforcement on the rootless Fusion runner.'
    exit 0
fi

# Ask for a private writable tree with no manual preparation. A separate exec
# after setup must reach the job and see the kernel's limit on its step.
limits_container=$(docker create --init --user root --name "neurodesktop-slurm-limits-$$" --cgroupns=private \
    --security-opt writable-cgroups=true -e NEURODESKTOP_SLURM_USE_CGROUP=1 \
    --entrypoint sleep "$image_ref" infinity)
containers+=("$limits_container")
docker start "$limits_container"
docker exec "$limits_container" /opt/neurodesktop/setup_and_start_slurm.sh
docker exec --user jovyan "$limits_container" timeout 120 srun -n1 --mem=100 bash -ec '
    group=$(cut -d: -f3 /proc/self/cgroup)
    limit=$(cat "/sys/fs/cgroup$group/../memory.max")
    echo "Slurm step memory limit: $limit bytes"
    test "$limit" = 104857600'
