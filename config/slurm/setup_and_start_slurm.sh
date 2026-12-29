#!/bin/bash
set -euo pipefail

if [ "${EUID:-1}" -eq 0 ]; then
    PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    export PATH
fi

is_false() {
    local value
    value="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
    case "${value}" in
        0|false|no|off)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

can_write_dir() {
    local dir probe
    dir="$1"

    if [ ! -d "${dir}" ]; then
        return 1
    fi

    probe="${dir}/.nd-write-test-$$"
    if mkdir "${probe}" >/dev/null 2>&1; then
        rmdir "${probe}" >/dev/null 2>&1 || true
        return 0
    fi

    return 1
}

private_cgroup_v2_root() {
    local init_group self_group root_type
    [[ "$CGROUP_MOUNTPOINT" == /sys/fs/cgroup && -f /.dockerenv ]] || return 1
    [[ -z "${SLURM_JOB_ID:-}${SLURM_JOBID:-}" &&
       -z "${APPTAINER_NAME:-}${APPTAINER_CONTAINER:-}${APPTAINER_COMMAND:-}" &&
       -z "${SINGULARITY_NAME:-}${SINGULARITY_CONTAINER:-}${SINGULARITY_COMMAND:-}" &&
       ! -d /.apptainer.d && ! -d /.singularity.d ]] || return 1

    # A previous attempt may have moved either process before a write failed.
    # Use read: with bash 5.2, a missing file in "$(< file)" ends the script.
    read -r init_group < /proc/1/cgroup || return 1
    read -r self_group < /proc/self/cgroup || return 1
    [[ "$init_group" =~ ^0::/(neurodesktop)?$ && "$self_group" =~ ^0::/(neurodesktop)?$ ]] || return 1

    # The mount must start at this cgroup namespace's root, with no overmounts.
    # The global hierarchy root also shows "/" but never has cgroup.type.
    awk -v root="$CGROUP_MOUNTPOINT" '
        $5 == root { mounts++; valid = ($4 == "/" && $6 ~ /^rw,/ && $(NF-2) == "cgroup2") }
        index($5, root "/") == 1 { nested = 1 }
        END { exit !(mounts == 1 && valid && !nested) }
    ' /proc/self/mountinfo || return 1
    read -r root_type < "$CGROUP_MOUNTPOINT/cgroup.type" || return 1
    [[ "$root_type" == domain ]]
}

has_slurm_controllers() {
    local controllers
    read -r controllers < "$1" || return 1
    [[ " $controllers " == *" cpuset "* && " $controllers " == *" cpu "* && " $controllers " == *" memory "* ]]
}

enable_cgroup_v2_root() {
    local root="$CGROUP_MOUNTPOINT" pid attempt
    local -a pids
    # A domain cannot both contain processes and delegate memory. Move only
    # direct members, including PID 1 so runc can join its group on exec.
    mkdir -p "$root/neurodesktop" || return 1
    for ((attempt = 0; attempt < 3; attempt++)); do
        mapfile -t pids < "$root/cgroup.procs" || return 1
        for pid in "${pids[@]}"; do
            [[ "$pid" =~ ^[1-9][0-9]*$ ]] || continue
            printf '%s\n' "$pid" > "$root/neurodesktop/cgroup.procs" || true
        done
        # Processes can fork or exit mid-pass. The atomic write decides.
        echo '+cpuset +cpu +memory' > "$root/cgroup.subtree_control" && return 0
    done
    return 1
}

prepare_cgroup_v2() {
    local root="$CGROUP_MOUNTPOINT"
    if [[ "$CGROUP_PLUGIN" == disabled || "$CGROUP_PLUGIN" == cgroup/v1 ]]; then
        echo "[INFO] Skipping cgroup v2 preparation for plugin $CGROUP_PLUGIN."
    elif ! private_cgroup_v2_root; then
        echo "[INFO] Skipping cgroup v2 preparation because no private writable Docker root was verified."
    elif ! has_slurm_controllers "$root/cgroup.controllers"; then
        echo "[INFO] Skipping cgroup v2 preparation because cpuset, cpu and memory are not all available."
    elif ! has_slurm_controllers "$root/cgroup.subtree_control" && ! enable_cgroup_v2_root; then
        echo "[WARN] Slurm setup cannot enable cgroup v2 controllers at the container root."
    elif ! has_slurm_controllers "$root/system.slice/cgroup.subtree_control" &&
         ! echo '+cpuset +cpu +memory' > "$root/system.slice/cgroup.subtree_control"; then
        echo "[WARN] Slurm setup cannot enable cgroup v2 controllers in system.slice."
    else
        echo "[INFO] Slurm cgroup v2 controllers ready at the container root and in system.slice."
    fi
}

if is_false "${NEURODESKTOP_SLURM_ENABLE:-1}"; then
    echo "[INFO] Slurm startup disabled via NEURODESKTOP_SLURM_ENABLE."
    exit 0
fi

SLURM_MODE="$(printf '%s' "${NEURODESKTOP_SLURM_MODE:-local}" | tr '[:upper:]' '[:lower:]')"
if [ "${SLURM_MODE}" = "host" ]; then
    echo "[INFO] Slurm startup skipped in host mode (NEURODESKTOP_SLURM_MODE=host)."
    exit 0
fi
if [ "${SLURM_MODE}" != "local" ]; then
    echo "[WARN] Unknown NEURODESKTOP_SLURM_MODE='${NEURODESKTOP_SLURM_MODE:-}'. Falling back to local mode."
fi

if [ "${EUID}" -ne 0 ]; then
    echo "[WARN] Slurm setup requires root. Skipping."
    exit 0
fi

if ! command -v slurmctld >/dev/null 2>&1 || ! command -v slurmd >/dev/null 2>&1 || ! command -v munged >/dev/null 2>&1; then
    echo "[WARN] Slurm or MUNGE binaries not found. Skipping Slurm startup."
    exit 0
fi

if ! sha256sum --check --status /opt/neurodesktop/slurm-env/compatibility.sha256; then
    echo "[ERROR] Slurm packages changed after the environment compatibility build. Rebuild the image before starting local Slurm." >&2
    exit 1
fi

if ! id slurm >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/slurm --shell /usr/sbin/nologin slurm
fi

if ! id munge >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/munge --shell /usr/sbin/nologin munge
fi

extract_first_uint() {
    local raw
    raw="$(printf '%s' "${1:-}" | tr -d '[:space:]')"
    if [[ "${raw}" =~ ^([0-9]+) ]]; then
        echo "${BASH_REMATCH[1]}"
        return 0
    fi
    return 1
}

parse_memory_to_mb() {
    local raw value unit
    raw="$(printf '%s' "${1:-}" | tr -d '[:space:]')"
    if [ -z "${raw}" ]; then
        return 1
    fi

    if [[ "${raw}" =~ ^([0-9]+)([KkMmGgTt]?)$ ]]; then
        value="${BASH_REMATCH[1]}"
        unit="${BASH_REMATCH[2]}"
    else
        return 1
    fi

    if [ "${value}" -le 0 ]; then
        return 1
    fi

    case "${unit}" in
        ""|[Mm]) echo "${value}" ;;
        [Kk]) echo $(((value + 1023) / 1024)) ;;
        [Gg]) echo $((value * 1024)) ;;
        [Tt]) echo $((value * 1024 * 1024)) ;;
        *) return 1 ;;
    esac
}

detect_slurm_cpu_limit() {
    local slurm_cpu_limit
    slurm_cpu_limit="$(extract_first_uint "${SLURM_CPUS_ON_NODE:-}" || true)"
    if [ -z "${slurm_cpu_limit}" ]; then
        slurm_cpu_limit="$(extract_first_uint "${SLURM_JOB_CPUS_PER_NODE:-}" || true)"
    fi
    if [ -z "${slurm_cpu_limit}" ]; then
        slurm_cpu_limit="$(extract_first_uint "${SLURM_CPUS_PER_TASK:-}" || true)"
    fi

    if [ -n "${slurm_cpu_limit}" ] && [ "${slurm_cpu_limit}" -gt 0 ]; then
        echo "${slurm_cpu_limit}"
    fi
}

detect_slurm_memory_limit_mb() {
    local slurm_mem_mb mem_per_cpu_mb slurm_cpu_limit
    slurm_mem_mb="$(parse_memory_to_mb "${SLURM_MEM_PER_NODE:-}" || true)"
    if [ -n "${slurm_mem_mb}" ] && [ "${slurm_mem_mb}" -gt 0 ]; then
        echo "${slurm_mem_mb}"
        return 0
    fi

    mem_per_cpu_mb="$(parse_memory_to_mb "${SLURM_MEM_PER_CPU:-}" || true)"
    if [ -z "${mem_per_cpu_mb}" ] || [ "${mem_per_cpu_mb}" -le 0 ]; then
        return 1
    fi

    slurm_cpu_limit="$(detect_slurm_cpu_limit || true)"
    if [ -n "${slurm_cpu_limit}" ] && [ "${slurm_cpu_limit}" -gt 0 ]; then
        echo $((mem_per_cpu_mb * slurm_cpu_limit))
        return 0
    fi

    return 1
}

# Print the cgroup v2 directories that limit this process, from its own group up
# to the root. With a host cgroup namespace the root has no limits of its own.
cgroup_v2_dirs() {
    local root="$1" group
    group="$(sed -n 's/^0:://p' "$2" 2>/dev/null || true)"
    group="${group%/}"
    # A path with ".." lies outside this cgroup namespace.
    if [[ "$group" == /* && "$group/" != */../* && -d "$root$group" ]]; then
        while [ -n "$group" ]; do
            echo "$root$group"
            group="${group%/*}"
        done
    fi
    echo "$root"
}

detect_cpu_limit() {
    local cpu_limit
    cpu_limit="$(nproc 2>/dev/null || echo 1)"

    local slurm_cpu_limit
    slurm_cpu_limit="$(detect_slurm_cpu_limit || true)"
    if [ -n "${slurm_cpu_limit}" ] && [ "${slurm_cpu_limit}" -gt 0 ] && [ "${slurm_cpu_limit}" -lt "${cpu_limit}" ]; then
        cpu_limit="${slurm_cpu_limit}"
    fi

    local dir quota period quota_limit
    while IFS= read -r dir; do
        [ -f "${dir}/cpu.max" ] || continue
        read -r quota period < "${dir}/cpu.max" || true
        if [ -n "${quota:-}" ] && [ "${quota}" != "max" ] && [ -n "${period:-}" ] && [ "${period}" -gt 0 ]; then
            quota_limit="$(awk -v q="$quota" -v p="$period" 'BEGIN { v=int(q/p); if (v < 1) v = 1; print v }')"
            if [ "${quota_limit}" -lt "${cpu_limit}" ]; then
                cpu_limit="${quota_limit}"
            fi
        fi
    done <<< "$(cgroup_v2_dirs "/sys/fs/cgroup" "/proc/self/cgroup")"

    local quota_file period_file
    for quota_file in /sys/fs/cgroup/cpu/cpu.cfs_quota_us /sys/fs/cgroup/cpu,cpuacct/cpu.cfs_quota_us /sys/fs/cgroup/cpu.cfs_quota_us; do
        if [ ! -f "${quota_file}" ]; then
            continue
        fi

        period_file="${quota_file%cpu.cfs_quota_us}cpu.cfs_period_us"
        if [ ! -f "${period_file}" ]; then
            continue
        fi

        quota="$(cat "${quota_file}")"
        period="$(cat "${period_file}")"
        if [ -n "${quota:-}" ] && [ "${quota}" -gt 0 ] && [ -n "${period:-}" ] && [ "${period}" -gt 0 ]; then
            quota_limit="$(awk -v q="$quota" -v p="$period" 'BEGIN { v=int(q/p); if (v < 1) v = 1; print v }')"
            if [ "${quota_limit}" -lt "${cpu_limit}" ]; then
                cpu_limit="${quota_limit}"
            fi
            break
        fi
    done

    local cpuset_file cpuset_value cpuset_limit
    for cpuset_file in /sys/fs/cgroup/cpuset.cpus.effective /sys/fs/cgroup/cpuset.cpus /sys/fs/cgroup/cpuset/cpuset.cpus.effective /sys/fs/cgroup/cpuset/cpuset.cpus; do
        if [ -f "${cpuset_file}" ]; then
            cpuset_value="$(tr -d '[:space:]' < "${cpuset_file}")"
            if [ -n "${cpuset_value}" ]; then
                cpuset_limit="$(awk -v list="${cpuset_value}" '
                    BEGIN {
                        total = 0
                        split(list, chunks, ",")
                        for (i in chunks) {
                            if (chunks[i] ~ /^[0-9]+-[0-9]+$/) {
                                split(chunks[i], bounds, "-")
                                total += (bounds[2] - bounds[1] + 1)
                            } else if (chunks[i] ~ /^[0-9]+$/) {
                                total += 1
                            }
                        }
                        print total
                    }'
                )"
                if [ -n "${cpuset_limit}" ] && [ "${cpuset_limit}" -gt 0 ] && [ "${cpuset_limit}" -lt "${cpu_limit}" ]; then
                    cpu_limit="${cpuset_limit}"
                fi
                break
            fi
        fi
    done

    if [ "${cpu_limit}" -lt 1 ]; then
        cpu_limit=1
    fi

    echo "${cpu_limit}"
}

detect_memory_limit_mb() {
    local mem_kb mem_mb cgroup_bytes cgroup_mb reserve_mb slurm_mem_mb cgroup_bytes_file dir
    mem_kb="$(awk '/MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || echo 1048576)"
    mem_mb=$((mem_kb / 1024))

    slurm_mem_mb="$(detect_slurm_memory_limit_mb || true)"
    if [ -n "${slurm_mem_mb}" ] && [ "${slurm_mem_mb}" -gt 0 ] && [ "${slurm_mem_mb}" -lt "${mem_mb}" ]; then
        mem_mb="${slurm_mem_mb}"
    fi

    while IFS= read -r dir; do
        [ -f "${dir}/memory.max" ] || continue
        read -r cgroup_bytes < "${dir}/memory.max" || true
        if [ -n "${cgroup_bytes:-}" ] && [ "${cgroup_bytes}" != "max" ]; then
            cgroup_mb=$((cgroup_bytes / 1024 / 1024))
            if [ "${cgroup_mb}" -gt 0 ] && [ "${cgroup_mb}" -lt "${mem_mb}" ]; then
                mem_mb="${cgroup_mb}"
            fi
        fi
    done <<< "$(cgroup_v2_dirs "/sys/fs/cgroup" "/proc/self/cgroup")"

    for cgroup_bytes_file in /sys/fs/cgroup/memory/memory.limit_in_bytes /sys/fs/cgroup/memory.limit_in_bytes; do
        if [ ! -f "${cgroup_bytes_file}" ]; then
            continue
        fi

        cgroup_bytes="$(cat "${cgroup_bytes_file}")"
        if ! [[ "${cgroup_bytes}" =~ ^[0-9]+$ ]] || [ "${cgroup_bytes}" -le 0 ]; then
            continue
        fi

        cgroup_mb=$((cgroup_bytes / 1024 / 1024))
        if [ "${cgroup_mb}" -gt 0 ] && [ "${cgroup_mb}" -lt "${mem_mb}" ]; then
            mem_mb="${cgroup_mb}"
        fi
        break
    done

    reserve_mb="${NEURODESKTOP_SLURM_MEMORY_RESERVE_MB:-256}"
    if ! [[ "${reserve_mb}" =~ ^[0-9]+$ ]]; then
        reserve_mb=256
    fi
    if [ "${mem_mb}" -gt $((reserve_mb + 256)) ]; then
        mem_mb=$((mem_mb - reserve_mb))
    fi

    if [ "${mem_mb}" -lt 256 ]; then
        mem_mb=256
    fi

    echo "${mem_mb}"
}

can_set_cpu_affinity() {
    # Best-effort check for sched_setaffinity support.
    # This does not guarantee every Slurm launch path can set affinity, so affinity
    # stays opt-in via NEURODESKTOP_SLURM_ENABLE_TASK_AFFINITY=1.
    if command -v taskset >/dev/null 2>&1; then
        local mask
        mask="$(taskset -p "$$" 2>/dev/null | awk -F': ' 'NR==1 {print $2}')"
        if [ -z "${mask}" ]; then
            return 1
        fi
        taskset -p "${mask}" "$$" >/dev/null 2>&1
        return $?
    fi
    return 1
}

detect_node_addr() {
    local host ip
    host="$1"
    ip="$(getent ahostsv4 "${host}" 2>/dev/null | awk 'NR==1 {print $1}')"
    if [ -z "${ip}" ]; then
        ip="$(hostname -i 2>/dev/null | awk '{print $1}')"
    fi
    if [ -z "${ip}" ]; then
        ip="127.0.0.1"
    fi
    echo "${ip}"
}

SLURM_ETC_DIR=/etc/slurm
SLURM_CONF_PATH="${SLURM_ETC_DIR}/slurm.conf"
SLURM_CGROUP_CONF_PATH="${SLURM_ETC_DIR}/cgroup.conf"
SLURMCTLD_PID_FILE=/run/slurm/slurmctld.pid
SLURMD_PID_FILE=/run/slurm/slurmd.pid

mkdir -p "${SLURM_ETC_DIR}" /run/slurm /var/log/slurm /var/spool/slurmctld /var/spool/slurmd
mkdir -p /etc/munge /run/munge /var/log/munge

chown -R slurm:slurm /run/slurm /var/log/slurm /var/spool/slurmctld /var/spool/slurmd
chown -R munge:munge /etc/munge /run/munge
chown -R root:root /var/log/munge
# /etc/munge must stay private, but /run/munge needs traversal for non-root clients.
chmod 0700 /etc/munge
chmod 0755 /run/munge
chmod 0700 /var/log/munge
touch /var/log/slurm/slurmctld.log /var/log/slurm/slurmd.log
touch /var/log/munge/munged.log
chown slurm:slurm /var/log/slurm/slurmctld.log /var/log/slurm/slurmd.log
chmod 0644 /var/log/slurm/slurmctld.log /var/log/slurm/slurmd.log
chown root:root /var/log/munge/munged.log
chmod 0600 /var/log/munge/munged.log

if [ ! -s /etc/munge/munge.key ]; then
    MUNGE_KEY_TMP=/etc/munge/.munge.key.new
    rm -f "${MUNGE_KEY_TMP}"
    if command -v mungekey >/dev/null 2>&1; then
        mungekey --create --keyfile="${MUNGE_KEY_TMP}" >/dev/null || rm -f "${MUNGE_KEY_TMP}"
    else
        (umask 077 && dd if=/dev/urandom of="${MUNGE_KEY_TMP}" bs=1 count=1024 status=none) || rm -f "${MUNGE_KEY_TMP}"
    fi
    if [ ! -s "${MUNGE_KEY_TMP}" ]; then
        rm -f "${MUNGE_KEY_TMP}"
        echo "[ERROR] Failed to create /etc/munge/munge.key." >&2
        exit 1
    fi
    chown munge:munge "${MUNGE_KEY_TMP}"
    chmod 0400 "${MUNGE_KEY_TMP}"
    mv -f "${MUNGE_KEY_TMP}" /etc/munge/munge.key
fi

chown munge:munge /etc/munge/munge.key
chmod 0400 /etc/munge/munge.key

MUNGE_NUM_THREADS="${NEURODESKTOP_MUNGE_NUM_THREADS:-10}"
if ! [[ "${MUNGE_NUM_THREADS}" =~ ^[0-9]+$ ]] || [ "${MUNGE_NUM_THREADS}" -lt 1 ]; then
    MUNGE_NUM_THREADS=10
fi

if ! pgrep -x munged >/dev/null 2>&1; then
    /usr/sbin/munged --force --num-threads "${MUNGE_NUM_THREADS}"
fi

if [ -S /run/munge/munge.socket.2 ]; then
    chmod 0777 /run/munge/munge.socket.2
fi

# ── MariaDB + slurmdbd functions ──────────────────────────────────────
# Provides real accounting so SLURM 23.11+ does not reject jobs with
# Reason=InvalidAccount when accounting_storage/none is used.

ensure_mysql_user() {
    if id mysql >/dev/null 2>&1; then
        return 0
    fi

    if useradd --system --home-dir /var/lib/mysql --shell /usr/sbin/nologin mysql >/dev/null 2>&1; then
        return 0
    fi

    echo "[WARN] mysql user is missing and could not be created. Skipping MariaDB-backed accounting."
    return 1
}

initialize_mysql_data_dir() {
    local -a init_cmd
    local defaults_opt

    if command -v mariadb-install-db >/dev/null 2>&1; then
        init_cmd=(mariadb-install-db)
    elif command -v mysql_install_db >/dev/null 2>&1; then
        init_cmd=(mysql_install_db)
    else
        echo "[WARN] No MariaDB initialization command found (mariadb-install-db/mysql_install_db)."
        return 1
    fi

    defaults_opt="$(mariadb_server_defaults_option)"
    "${init_cmd[@]}" "${defaults_opt}" --basedir=/usr --user=mysql --datadir=/var/lib/mysql >/dev/null 2>&1
}

mariadb_server_defaults_option() {
    # Pin server and data-directory initialization to the system configuration
    # so root-run MariaDB commands do not read user option files.
    if [ -f /etc/mysql/my.cnf ] && [ -r /etc/mysql/my.cnf ]; then
        echo "--defaults-file=/etc/mysql/my.cnf"
    else
        echo "--no-defaults"
    fi
}

# Ask the server itself. An unclean stop leaves the socket file behind, and a
# running process may still be recovering its data.
wait_for_mariadb() {
    local mariadb_pid="$1" mariadb_log="$2" deadline=$((SECONDS + 15))

    while [ "${SECONDS}" -lt "${deadline}" ]; do
        # The client catches SIGTERM and keeps waiting for a server that never answers.
        if timeout -s KILL 5 mariadb-admin --no-defaults --socket=/run/mysqld/mysqld.sock --user=root ping >/dev/null 2>&1; then
            return 0
        fi
        if ! kill -0 "${mariadb_pid}" >/dev/null 2>&1; then
            echo "[WARN] MariaDB exited before accepting connections. Recent log output:"
            tail -n 20 "${mariadb_log}" 2>/dev/null || true
            return 1
        fi
        sleep 0.5
    done
    echo "[WARN] MariaDB did not accept connections within 15 seconds."
    tail -n 20 "${mariadb_log}" 2>/dev/null || true
    return 1
}

start_mariadb() {
    local mariadb_log="/var/log/slurm/mariadbd.log" mariadb_pid defaults_opt
    local init_marker="/var/lib/mysql/.neurodesktop-initializing" contents

    if mariadb_pid="$(pgrep -o -x mariadbd || pgrep -o -x mysqld)"; then
        wait_for_mariadb "${mariadb_pid}" "${mariadb_log}"
        return
    fi

    if ! ensure_mysql_user; then
        return 1
    fi

    mkdir -p /var/lib/mysql /run/mysqld
    if ! chown -R mysql:mysql /var/lib/mysql /run/mysqld >/dev/null 2>&1; then
        echo "[WARN] Could not prepare /var/lib/mysql or /run/mysqld for mysql user."
        return 1
    fi

    # The marker is set only on an empty directory and removed once that is
    # initialized, before MariaDB first starts. A directory that still has it
    # holds nothing but an interrupted attempt. No other directory is cleared.
    if [ -e "${init_marker}" ]; then
        echo "[INFO] Repeating an interrupted MariaDB data directory initialization."
        find /var/lib/mysql -mindepth 1 ! -path "${init_marker}" -delete || return 1
    elif [ ! -d /var/lib/mysql/mysql ]; then
        # A listing that fails prints nothing either, so it must not pass as empty.
        if ! contents="$(ls -A /var/lib/mysql)"; then
            echo "[WARN] Could not read the MariaDB data directory."
            return 1
        fi
        if [ -z "${contents}" ]; then
            touch "${init_marker}" || return 1
        fi
    fi

    if [ ! -d /var/lib/mysql/mysql ]; then
        if ! initialize_mysql_data_dir; then
            echo "[WARN] MariaDB data directory initialization failed."
            return 1
        fi
        rm -f "${init_marker}" || return 1
    fi

    # Socket-only (no TCP) — no port exposure
    : > "${mariadb_log}" || true
    chown mysql:mysql "${mariadb_log}" >/dev/null 2>&1 || true

    defaults_opt="$(mariadb_server_defaults_option)"
    /usr/sbin/mariadbd "${defaults_opt}" --user=mysql --datadir=/var/lib/mysql \
        --socket=/run/mysqld/mysqld.sock \
        --skip-networking \
        --pid-file=/run/mysqld/mysqld.pid \
        >"${mariadb_log}" 2>&1 &
    wait_for_mariadb "$!" "${mariadb_log}"
}

setup_slurm_database() {
    mysql --no-defaults --socket=/run/mysqld/mysqld.sock -u root <<'EOSQL'
CREATE DATABASE IF NOT EXISTS slurm_acct_db;
CREATE USER IF NOT EXISTS 'slurm'@'localhost' IDENTIFIED VIA unix_socket;
ALTER USER 'slurm'@'localhost' IDENTIFIED VIA unix_socket;
GRANT ALL ON slurm_acct_db.* TO 'slurm'@'localhost';
FLUSH PRIVILEGES;
EOSQL
}

generate_slurmdbd_conf() {
    cat > "${SLURM_ETC_DIR}/slurmdbd.conf" <<EOF
AuthType=auth/munge
DbdHost=localhost
StorageType=accounting_storage/mysql
StorageLoc=slurm_acct_db
StorageHost=localhost
StorageUser=slurm
LogFile=/var/log/slurm/slurmdbd.log
PidFile=/run/slurm/slurmdbd.pid
SlurmUser=slurm
EOF
    chown slurm:slurm "${SLURM_ETC_DIR}/slurmdbd.conf"
    chmod 0600 "${SLURM_ETC_DIR}/slurmdbd.conf"
    touch /var/log/slurm/slurmdbd.log
    chown slurm:slurm /var/log/slurm/slurmdbd.log
}

start_slurmdbd() {
    if pgrep -x slurmdbd >/dev/null 2>&1; then
        return 0
    fi

    # Clear log so the "started" grep below only matches this invocation
    : > /var/log/slurm/slurmdbd.log

    /usr/sbin/slurmdbd -D &
    local dbd_pid=$!

    # Wait for slurmdbd to finish initialising (up to 30 seconds).
    # We cannot use sacctmgr here because slurm.conf (which sacctmgr reads
    # to find AccountingStorageHost) has not been generated yet.
    local _i
    for _i in $(seq 1 60); do
        if grep -q "slurmdbd version.*started" /var/log/slurm/slurmdbd.log 2>/dev/null; then
            return 0
        fi
        # Check the daemon is still alive
        if ! kill -0 "${dbd_pid}" 2>/dev/null; then
            echo "[WARN] slurmdbd exited prematurely."
            tail -n 20 /var/log/slurm/slurmdbd.log 2>/dev/null || true
            return 1
        fi
        sleep 0.5
    done
    echo "[WARN] slurmdbd did not become ready within 30 seconds."
    tail -n 20 /var/log/slurm/slurmdbd.log 2>/dev/null || true
    return 1
}

setup_slurm_accounts() {
    local nb_user="${NB_USER:-jovyan}"

    # Add cluster (idempotent — already exists is fine)
    sacctmgr --immediate add cluster neurodesktop >/dev/null 2>&1 || true

    # Add default account
    sacctmgr --immediate add account default \
        Description="Default account" Organization="neurodesktop" >/dev/null 2>&1 || true

    # Add the notebook user
    sacctmgr --immediate add user "${nb_user}" Account=default >/dev/null 2>&1 || true

    # Add root user
    sacctmgr --immediate add user root Account=default >/dev/null 2>&1 || true
}

# Try to bring up the full accounting stack.  On any failure, fall back to
# accounting_storage/none (the old behaviour, which may still trigger
# InvalidAccount on SLURM 23.11+, but at least the container starts).
USE_SLURMDBD=0
if command -v slurmdbd >/dev/null 2>&1 && command -v mariadbd >/dev/null 2>&1; then
    if start_mariadb; then
        if setup_slurm_database; then
            generate_slurmdbd_conf
            if start_slurmdbd; then
                USE_SLURMDBD=1
                echo "[INFO] slurmdbd is running with MariaDB accounting backend."
            else
                echo "[WARN] slurmdbd failed to start. Falling back to accounting_storage/none."
            fi
        else
            echo "[WARN] Failed to set up Slurm accounting database. Falling back to accounting_storage/none."
        fi
    else
        echo "[WARN] MariaDB failed to start. Falling back to accounting_storage/none."
    fi
else
    echo "[INFO] slurmdbd or mariadbd not found. Using accounting_storage/none."
fi

if [ "${USE_SLURMDBD}" -eq 1 ]; then
    ACCOUNTING_STORAGE_TYPE="accounting_storage/slurmdbd"
    ACCOUNTING_STORAGE_HOST="AccountingStorageHost=localhost"
else
    ACCOUNTING_STORAGE_TYPE="accounting_storage/none"
    ACCOUNTING_STORAGE_HOST=""
fi

NODE_HOSTNAME="$(hostname -s 2>/dev/null || hostname)"
NODE_HOSTNAME_FULL="$(hostname 2>/dev/null || echo "${NODE_HOSTNAME}")"
NODE_ADDR="$(detect_node_addr "${NODE_HOSTNAME}")"
NODE_CPUS="$(detect_cpu_limit)"
NODE_MEMORY_MB="$(detect_memory_limit_mb)"
PARTITION_NAME="${NEURODESKTOP_SLURM_PARTITION:-neurodesktop}"
CGROUP_PLUGIN="${NEURODESKTOP_SLURM_CGROUP_PLUGIN:-autodetect}"
CGROUP_MOUNTPOINT="${NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT:-/sys/fs/cgroup}"
if [[ ! "${PARTITION_NAME}" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "[ERROR] Invalid NEURODESKTOP_SLURM_PARTITION: must match [A-Za-z0-9._-]+" >&2
    exit 1
fi
case "${CGROUP_PLUGIN}" in
    autodetect|cgroup/v1|cgroup/v2|disabled) ;;
    *)
        echo "[ERROR] Invalid NEURODESKTOP_SLURM_CGROUP_PLUGIN: ${CGROUP_PLUGIN}" >&2
        exit 1
        ;;
esac
if [[ ! "${CGROUP_MOUNTPOINT}" =~ ^/[^[:space:][:cntrl:]]*$ ]]; then
    echo "[ERROR] Invalid NEURODESKTOP_SLURM_CGROUP_MOUNTPOINT" >&2
    exit 1
fi
USE_CGROUP_MODE=0
CGROUP_DISABLE_REASON=""

if is_false "${NEURODESKTOP_SLURM_USE_CGROUP:-auto}"; then
    CGROUP_DISABLE_REASON="disabled via NEURODESKTOP_SLURM_USE_CGROUP"
elif [ "${NEURODESKTOP_SLURM_USE_CGROUP:-auto}" = "auto" ]; then
    # Default to non-cgroup mode in containers; opt in with NEURODESKTOP_SLURM_USE_CGROUP=1.
    CGROUP_DISABLE_REASON="auto mode defaults to non-cgroup mode for container compatibility"
else
    if [ ! -d "${CGROUP_MOUNTPOINT}" ]; then
        CGROUP_DISABLE_REASON="mountpoint ${CGROUP_MOUNTPOINT} is missing"
    elif [ -f "${CGROUP_MOUNTPOINT}/cgroup.controllers" ]; then
        # cgroup v2: slurmd needs writable scope directories under system.slice when IgnoreSystemd=yes.
        if ! mkdir -p "${CGROUP_MOUNTPOINT}/system.slice" >/dev/null 2>&1 || \
           ! can_write_dir "${CGROUP_MOUNTPOINT}/system.slice"; then
            CGROUP_DISABLE_REASON="cgroup v2 system.slice is not writable"
        elif ! mkdir -p "${CGROUP_MOUNTPOINT}/system.slice/${NODE_HOSTNAME}_slurmstepd.scope" >/dev/null 2>&1; then
            CGROUP_DISABLE_REASON="cgroup v2 slurmstepd scope directory is not creatable"
        elif [ "${NODE_HOSTNAME_FULL}" != "${NODE_HOSTNAME}" ] && \
             ! mkdir -p "${CGROUP_MOUNTPOINT}/system.slice/${NODE_HOSTNAME_FULL}_slurmstepd.scope" >/dev/null 2>&1; then
            CGROUP_DISABLE_REASON="cgroup v2 slurmstepd scope directory is not creatable"
        else
            USE_CGROUP_MODE=1
            # Preparation is optional. Let slurmd try the selected mode and handle fallback as usual.
            prepare_cgroup_v2 2>/dev/null || true
        fi
    elif can_write_dir "${CGROUP_MOUNTPOINT}"; then
        USE_CGROUP_MODE=1
    else
        CGROUP_DISABLE_REASON="mountpoint ${CGROUP_MOUNTPOINT} is not writable"
    fi
fi

if is_false "${NEURODESKTOP_SLURM_ENABLE_TASK_AFFINITY:-0}"; then
    AFFINITY_TASK_PLUGIN="task/none"
    echo "[INFO] CPU affinity task plugin disabled by default; using TaskPlugin=task/none."
elif can_set_cpu_affinity; then
    AFFINITY_TASK_PLUGIN="task/affinity"
    echo "[INFO] CPU affinity explicitly enabled; using TaskPlugin=task/affinity."
else
    AFFINITY_TASK_PLUGIN="task/none"
    echo "[WARN] CPU affinity requested but unavailable; using TaskPlugin=task/none."
fi

if [ "${USE_CGROUP_MODE}" -eq 1 ]; then
    mkdir -p "${CGROUP_MOUNTPOINT}" >/dev/null 2>&1 || true
    PROCTRACK_TYPE="proctrack/cgroup"
    if [ "${AFFINITY_TASK_PLUGIN}" = "task/affinity" ]; then
        TASK_PLUGIN="task/cgroup,task/affinity"
    else
        TASK_PLUGIN="task/cgroup"
    fi
    JOBACCT_GATHER_TYPE="jobacct_gather/cgroup"
    CGROUP_CONSTRAIN_CORES="yes"
    CGROUP_CONSTRAIN_RAM="yes"
    CGROUP_CONSTRAIN_SWAP="yes"
    echo "[INFO] Slurm cgroup mode enabled (plugin: ${CGROUP_PLUGIN}, mountpoint: ${CGROUP_MOUNTPOINT})."
else
    PROCTRACK_TYPE="proctrack/linuxproc"
    TASK_PLUGIN="${AFFINITY_TASK_PLUGIN}"
    JOBACCT_GATHER_TYPE="jobacct_gather/none"
    CGROUP_CONSTRAIN_CORES="no"
    CGROUP_CONSTRAIN_RAM="no"
    CGROUP_CONSTRAIN_SWAP="no"
    if [ -n "${CGROUP_DISABLE_REASON}" ]; then
        echo "[INFO] Slurm cgroup mode disabled (${CGROUP_DISABLE_REASON})."
    else
        echo "[INFO] Slurm cgroup mode disabled."
    fi
fi

SLURMD_FALLBACK_ATTEMPTED=0
SLURMD_FALLBACK_REASON=""
SLURMD_LEGACY_CGROUP_COMPAT_ATTEMPTED=0
SLURMD_LEGACY_CGROUP_COMPAT_REASON=""
LEGACY_CGROUP_COMPAT_PLUGIN="${NEURODESKTOP_SLURM_LEGACY_CGROUP_PLUGIN:-cgroup/v1}"
LEGACY_CGROUP_COMPAT_MOUNTPOINT="${NEURODESKTOP_SLURM_LEGACY_CGROUP_MOUNTPOINT:-/tmp/cgroup}"
case "${LEGACY_CGROUP_COMPAT_PLUGIN}" in
    autodetect|cgroup/v1|cgroup/v2|disabled) ;;
    *)
        echo "[ERROR] Invalid NEURODESKTOP_SLURM_LEGACY_CGROUP_PLUGIN: ${LEGACY_CGROUP_COMPAT_PLUGIN}" >&2
        exit 1
        ;;
esac
if [[ ! "${LEGACY_CGROUP_COMPAT_MOUNTPOINT}" =~ ^/[^[:space:][:cntrl:]]*$ ]]; then
    echo "[ERROR] Invalid NEURODESKTOP_SLURM_LEGACY_CGROUP_MOUNTPOINT" >&2
    exit 1
fi

DEF_MEM_PER_CPU=$((NODE_MEMORY_MB / NODE_CPUS))
if [ "${DEF_MEM_PER_CPU}" -lt 1 ]; then
    DEF_MEM_PER_CPU=1
fi

cat > "${SLURM_CONF_PATH}" <<EOF
ClusterName=neurodesktop
SlurmctldHost=${NODE_HOSTNAME}

SlurmUser=slurm
AuthType=auth/munge
MpiDefault=none
ProctrackType=${PROCTRACK_TYPE}
TaskPlugin=${TASK_PLUGIN}
JobAcctGatherType=${JOBACCT_GATHER_TYPE}
AccountingStorageType=${ACCOUNTING_STORAGE_TYPE}
${ACCOUNTING_STORAGE_HOST}
AccountingStoreFlags=job_comment
SelectType=select/cons_tres
SelectTypeParameters=CR_Core_Memory
SchedulerType=sched/backfill
SwitchType=switch/none

SlurmctldPidFile=${SLURMCTLD_PID_FILE}
SlurmdPidFile=${SLURMD_PID_FILE}
SlurmdParameters=config_overrides
StateSaveLocation=/var/spool/slurmctld
SlurmdSpoolDir=/var/spool/slurmd

SlurmctldPort=6817
SlurmdPort=6818

SlurmctldTimeout=120
SlurmdTimeout=300
InactiveLimit=0
MinJobAge=30
KillWait=30
Waittime=0
ReturnToService=2
DefMemPerCPU=${DEF_MEM_PER_CPU}

NodeName=${NODE_HOSTNAME} NodeAddr=${NODE_ADDR} CPUs=${NODE_CPUS} RealMemory=${NODE_MEMORY_MB} State=UNKNOWN
PartitionName=${PARTITION_NAME} Nodes=${NODE_HOSTNAME} Default=YES MaxTime=INFINITE State=UP
EOF

if [ "${USE_CGROUP_MODE}" -eq 1 ]; then
    cat > "${SLURM_CGROUP_CONF_PATH}" <<EOF
CgroupPlugin=${CGROUP_PLUGIN}
CgroupMountpoint=${CGROUP_MOUNTPOINT}
IgnoreSystemd=yes
IgnoreSystemdOnFailure=yes
ConstrainCores=${CGROUP_CONSTRAIN_CORES}
ConstrainRAMSpace=${CGROUP_CONSTRAIN_RAM}
ConstrainSwapSpace=${CGROUP_CONSTRAIN_SWAP}
AllowedRAMSpace=100
AllowedSwapSpace=0
EOF
else
    mkdir -p "${LEGACY_CGROUP_COMPAT_MOUNTPOINT}" >/dev/null 2>&1 || true
    cat > "${SLURM_CGROUP_CONF_PATH}" <<EOF
CgroupPlugin=${LEGACY_CGROUP_COMPAT_PLUGIN}
CgroupMountpoint=${LEGACY_CGROUP_COMPAT_MOUNTPOINT}
ConstrainCores=no
ConstrainRAMSpace=no
ConstrainSwapSpace=no
AllowedRAMSpace=100
AllowedSwapSpace=0
EOF
fi

if [ -d /etc/slurm-llnl ]; then
    ln -sf "${SLURM_CONF_PATH}" /etc/slurm-llnl/slurm.conf
    ln -sf "${SLURM_CGROUP_CONF_PATH}" /etc/slurm-llnl/cgroup.conf
fi

export SLURM_CONF="${SLURM_CONF_PATH}"

slurmd_log_indicates_cgroup_failure() {
    local offset="${1:-0}"
    if [ ! -r /var/log/slurm/slurmd.log ]; then
        return 1
    fi

    grep -Eiq \
        -e "Could not create scope directory .*system\.slice|_slurmstepd\.scope|cgroup.*(read-only|permission denied|no such file)|failed to create cgroup" \
        -e "cgroup mountpoint .* is not mounted|not a valid cgroup2? mountpoint" \
        -e "Cannot enable .*cgroup\.subtree_control|Controller [[:alnum:]_.-]+ is not enabled" \
        -e "Couldn't load specified plugin name for (proctrack|task|jobacct_gather)/cgroup|cannot create .* context for (proctrack|task|jobacct_gather)/cgroup" \
        -e "Unable to move process .* cgroup|cannot setup the scope for cgroup|Unable to initialize cgroup plugin|Trying to initialize cgroups but CgroupPlugin=disabled" \
        < <(tail -c "+$((offset + 1))" /var/log/slurm/slurmd.log 2>/dev/null)
}

slurmd_log_indicates_disabled_plugin_unsupported() {
    local offset="${1:-0}"
    if [ ! -r /var/log/slurm/slurmd.log ]; then
        return 1
    fi

    grep -Eiq \
        "plugin name for disabled|cannot find cgroup plugin for disabled|cannot create cgroup context for disabled" \
        < <(tail -c "+$((offset + 1))" /var/log/slurm/slurmd.log 2>/dev/null)
}

switch_to_non_cgroup_mode() {
    local reason
    reason="${1:-automatic fallback to non-cgroup mode}"

    USE_CGROUP_MODE=0
    CGROUP_DISABLE_REASON="${reason}"
    SLURMD_FALLBACK_REASON="${reason}"
    PROCTRACK_TYPE="proctrack/linuxproc"
    TASK_PLUGIN="${AFFINITY_TASK_PLUGIN}"
    JOBACCT_GATHER_TYPE="jobacct_gather/none"
    CGROUP_CONSTRAIN_CORES="no"
    CGROUP_CONSTRAIN_RAM="no"
    CGROUP_CONSTRAIN_SWAP="no"

    echo "[WARN] SLURM fallback activated: ${reason}"
    echo "[WARN] Using ProctrackType=${PROCTRACK_TYPE}, TaskPlugin=${TASK_PLUGIN}, JobAcctGatherType=${JOBACCT_GATHER_TYPE}"

    if [ -f "${SLURM_CONF_PATH}" ]; then
        sed -i \
            -e "s|^ProctrackType=.*|ProctrackType=${PROCTRACK_TYPE}|" \
            -e "s|^TaskPlugin=.*|TaskPlugin=${TASK_PLUGIN}|" \
            -e "s|^JobAcctGatherType=.*|JobAcctGatherType=${JOBACCT_GATHER_TYPE}|" \
            "${SLURM_CONF_PATH}"
    fi

    mkdir -p "${LEGACY_CGROUP_COMPAT_MOUNTPOINT}" >/dev/null 2>&1 || true
    cat > "${SLURM_CGROUP_CONF_PATH}" <<EOF
CgroupPlugin=${LEGACY_CGROUP_COMPAT_PLUGIN}
CgroupMountpoint=${LEGACY_CGROUP_COMPAT_MOUNTPOINT}
ConstrainCores=no
ConstrainRAMSpace=no
ConstrainSwapSpace=no
AllowedRAMSpace=100
AllowedSwapSpace=0
EOF

    if pgrep -x slurmctld >/dev/null 2>&1; then
        scontrol reconfigure >/dev/null 2>&1 || true
    fi
}

switch_to_legacy_cgroup_compat_mode() {
    local reason
    reason="${1:-automatic compatibility fallback for legacy Slurm cgroup plugin behavior}"

    SLURMD_LEGACY_CGROUP_COMPAT_REASON="${reason}"
    mkdir -p "${LEGACY_CGROUP_COMPAT_MOUNTPOINT}" >/dev/null 2>&1 || true

    echo "[WARN] Legacy cgroup compatibility fallback activated: ${reason}"
    echo "[WARN] Writing cgroup.conf with CgroupPlugin=${LEGACY_CGROUP_COMPAT_PLUGIN} and CgroupMountpoint=${LEGACY_CGROUP_COMPAT_MOUNTPOINT}"

    cat > "${SLURM_CGROUP_CONF_PATH}" <<EOF
CgroupPlugin=${LEGACY_CGROUP_COMPAT_PLUGIN}
CgroupMountpoint=${LEGACY_CGROUP_COMPAT_MOUNTPOINT}
ConstrainCores=no
ConstrainRAMSpace=no
ConstrainSwapSpace=no
AllowedRAMSpace=100
AllowedSwapSpace=0
EOF

    if pgrep -x slurmctld >/dev/null 2>&1; then
        scontrol reconfigure >/dev/null 2>&1 || true
    fi
}

log_slurmd_fallback_success_if_needed() {
    if [ "${SLURMD_FALLBACK_ATTEMPTED}" -eq 1 ]; then
        echo "[INFO] slurmd started successfully using non-cgroup fallback (${SLURMD_FALLBACK_REASON:-unspecified reason})."
    fi
}

log_slurmd_legacy_cgroup_compat_success_if_needed() {
    if [ "${SLURMD_LEGACY_CGROUP_COMPAT_ATTEMPTED}" -eq 1 ]; then
        echo "[INFO] slurmd started successfully using legacy cgroup compatibility fallback (${SLURMD_LEGACY_CGROUP_COMPAT_REASON:-unspecified reason})."
    fi
}

ensure_cgroup_v2_scope_dirs() {
    if [ "${USE_CGROUP_MODE}" -ne 1 ]; then
        return 0
    fi
    if [ ! -f "${CGROUP_MOUNTPOINT}/cgroup.controllers" ]; then
        return 0
    fi

    if ! mkdir -p "${CGROUP_MOUNTPOINT}/system.slice/${NODE_HOSTNAME}_slurmstepd.scope" >/dev/null 2>&1; then
        return 1
    fi

    if [ "${NODE_HOSTNAME_FULL}" != "${NODE_HOSTNAME}" ] && \
       ! mkdir -p "${CGROUP_MOUNTPOINT}/system.slice/${NODE_HOSTNAME_FULL}_slurmstepd.scope" >/dev/null 2>&1; then
        return 1
    fi

    return 0
}

slurmd_pid() {
    local pid stat_line=""
    while IFS= read -r pid; do
        [[ "${pid}" =~ ^[0-9]+$ ]] || continue
        if { IFS= read -r stat_line < "/proc/${pid}/stat"; } 2>/dev/null; then
            case "${stat_line##*) }" in
                "${stat_line}"|""|Z*|X*) ;;
                *) echo "${pid}"; return 0 ;;
            esac
        fi
    done < <(pgrep -x slurmd 2>/dev/null || true)
    return 1
}

slurmd_is_running() {
    slurmd_pid >/dev/null
}

slurmd_answers() {
    timeout 2 scontrol show slurmd "${NODE_HOSTNAME}" >/dev/null 2>&1
}

stop_slurmd() {
    local sig deadline signalled_pid current_pid
    for sig in TERM KILL; do
        if ! signalled_pid="$(slurmd_pid)"; then
            break
        fi
        if ! pkill "-${sig}" -x slurmd >/dev/null 2>&1; then
            break
        fi
        deadline=$((SECONDS + 10))
        while current_pid="$(slurmd_pid)" && [ "${SECONDS}" -lt "${deadline}" ]; do
            # A reconfigure can hand off to a new slurmd after TERM reached the old one.
            if [[ "${USE_CGROUP_MODE}" == 1 && "${sig}" == TERM && "${current_pid}" != "${signalled_pid}" ]]; then
                pkill -TERM -x slurmd >/dev/null 2>&1 || break 2
                signalled_pid="${current_pid}"
            fi
            sleep 0.1
        done
    done
    if slurmd_is_running && [ "${USE_CGROUP_MODE}" -eq 1 ]; then
        echo "[ERROR] Existing slurmd could not be stopped; cannot start a new one in cgroup mode." >&2
        return 1
    fi
    rm -f "${SLURMD_PID_FILE}"
}

wait_for_cgroup_slurmd_start() {
    local deadline=$((SECONDS + 10))
    while [ "${SECONDS}" -lt "${deadline}" ]; do
        if slurmd_answers; then
            return 0
        elif ! slurmd_is_running; then
            return 1
        fi
        sleep 0.05
    done
    return 0
}

node_has_bad_state() {
    local state node_info
    node_info="$(scontrol show node "${NODE_HOSTNAME}" 2>/dev/null || true)"
    state="$(printf '%s\n' "${node_info}" | awk '
        /State=/ {
            for (i = 1; i <= NF; i++) {
                if ($i ~ /^State=/) {
                    sub(/^State=/, "", $i)
                    print $i
                    exit
                }
            }
        }'
    )"
    [[ -z "${state}" || "${state}" == *UNKNOWN* || "${state}" == *NOT_RESPONDING* || "${state}" == *DRAIN* || "${state}" == *DOWN* || "${state}" == *FAIL* ]]
}

# Make the state that a stopped slurmctld left behind usable again. slurmctld
# replaces a state file "X" like this: write "X.new", link "X" to "X.old", remove
# "X", link "X.new" to "X", remove "X.new". A stop can come after any of these steps.
SLURMCTLD_RECOVERY_ARGS=()
prepare_slurmctld_state() {
    local state_dir=/var/spool/slurmctld name state_file

    # Stopped while it first wrote its cluster ID, which slurmdbd supplies again.
    if [ ! -s "${state_dir}/clustername" ]; then
        rm -f "${state_dir}/clustername"
    fi

    # Stopped before the last step. The next save would empty "X" with "X.new".
    for state_file in "${state_dir}"/*.new; do
        if [ "${state_file}" -ef "${state_file%.new}" ]; then
            rm -f "${state_file}"
        fi
    done

    for name in assoc_usage fed_mgr_state job_state node_state resv_state trigger_state; do
        state_file="${state_dir}/${name}"
        if [ -s "${state_file}" ]; then
            continue
        elif [ -s "${state_file}.old" ]; then
            # slurmctld never reads this copy. Without its queue it refuses to
            # start, or deletes the files of the jobs that it no longer knows.
            echo "[INFO] Restoring ${state_file} from its .old copy after an interrupted save."
            ln -f "${state_file}.old" "${state_file}" || return 1
        elif [ -e "${state_file}" ] || [ -e "${state_file}.old" ]; then
            echo "[ERROR] ${state_file} is empty or missing and has no usable copy. Not starting slurmctld without it."
            return 1
        elif [ "${USE_SLURMDBD}" -eq 1 ] && [ -e "${state_dir}/clustername" ]; then
            # Never saved. slurmctld registers with slurmdbd at once, but saves some
            # of these files only after five minutes or on a clean exit, which
            # stopping the container does not give it. Once registered it refuses
            # to start without them, unless told to ignore that (-i).
            SLURMCTLD_RECOVERY_ARGS=(-i)
        fi
    done
}

start_slurmctld() {
    if /usr/sbin/slurmctld "${SLURMCTLD_RECOVERY_ARGS[@]}" -f "${SLURM_CONF_PATH}" -L /var/log/slurm/slurmctld.log; then
        return 0
    fi
    echo "[ERROR] Failed to start slurmctld. Recent log output:"
    tail -n 80 /var/log/slurm/slurmctld.log || true
    return 1
}

start_slurmd() {
    local log_size

    if ! ensure_cgroup_v2_scope_dirs; then
        if [ "${USE_CGROUP_MODE}" -eq 1 ] && [ "${SLURMD_FALLBACK_ATTEMPTED}" -eq 0 ]; then
            SLURMD_FALLBACK_ATTEMPTED=1
            echo "[WARN] Failed to prepare cgroup scope directories; falling back to non-cgroup mode."
            switch_to_non_cgroup_mode "auto fallback after cgroup scope directory setup failure"
        else
            echo "[ERROR] Failed to prepare cgroup v2 scope directories in ${CGROUP_MOUNTPOINT}/system.slice."
            return 1
        fi
    fi

    log_size="$(stat -c %s /var/log/slurm/slurmd.log 2>/dev/null || echo 0)"
    if /opt/neurodesktop/slurm-env/slurmd -N "${NODE_HOSTNAME}" -f "${SLURM_CONF_PATH}" -L /var/log/slurm/slurmd.log; then
        if [ "${USE_CGROUP_MODE}" -ne 1 ] || wait_for_cgroup_slurmd_start || ! slurmd_log_indicates_cgroup_failure "${log_size}"; then
            log_slurmd_fallback_success_if_needed
            log_slurmd_legacy_cgroup_compat_success_if_needed
            return 0
        fi
    fi

    if [ "${USE_CGROUP_MODE}" -eq 1 ] && [ "${SLURMD_FALLBACK_ATTEMPTED}" -eq 0 ] && slurmd_log_indicates_cgroup_failure "${log_size}"; then
        SLURMD_FALLBACK_ATTEMPTED=1
        echo "[WARN] slurmd failed with cgroup errors; falling back to non-cgroup mode and retrying."
        switch_to_non_cgroup_mode "auto fallback after slurmd cgroup startup failure"
        log_size="$(stat -c %s /var/log/slurm/slurmd.log 2>/dev/null || echo 0)"
        if /opt/neurodesktop/slurm-env/slurmd -N "${NODE_HOSTNAME}" -f "${SLURM_CONF_PATH}" -L /var/log/slurm/slurmd.log; then
            log_slurmd_fallback_success_if_needed
            log_slurmd_legacy_cgroup_compat_success_if_needed
            return 0
        fi
    fi

    if [ "${SLURMD_LEGACY_CGROUP_COMPAT_ATTEMPTED}" -eq 0 ] && slurmd_log_indicates_disabled_plugin_unsupported "${log_size}"; then
        SLURMD_LEGACY_CGROUP_COMPAT_ATTEMPTED=1
        switch_to_legacy_cgroup_compat_mode "auto compatibility fallback after unsupported CgroupPlugin=disabled"
        if /opt/neurodesktop/slurm-env/slurmd -N "${NODE_HOSTNAME}" -f "${SLURM_CONF_PATH}" -L /var/log/slurm/slurmd.log; then
            log_slurmd_fallback_success_if_needed
            log_slurmd_legacy_cgroup_compat_success_if_needed
            return 0
        fi
    fi

    echo "[ERROR] Failed to start slurmd. Recent log output:"
    tail -n 80 /var/log/slurm/slurmd.log || true
    return 1
}

wait_for_healthy_node() {
    local retries="${1:-10}"
    local _i
    for _i in $(seq 1 "${retries}"); do
        if scontrol ping >/dev/null 2>&1 && slurmd_is_running && ! node_has_bad_state; then
            if [ "${USE_CGROUP_MODE}" -ne 1 ] || slurmd_answers; then
                scontrol update NodeName="${NODE_HOSTNAME}" State=RESUME >/dev/null 2>&1 || true
                return 0
            fi
        fi
        sleep 1
    done
    return 1
}

if [ -f "${SLURMCTLD_PID_FILE}" ] && ! pgrep -x slurmctld >/dev/null 2>&1; then
    rm -f "${SLURMCTLD_PID_FILE}"
fi
if [ -f "${SLURMD_PID_FILE}" ] && ! slurmd_is_running; then
    rm -f "${SLURMD_PID_FILE}"
fi

if pgrep -x slurmctld >/dev/null 2>&1; then
    scontrol reconfigure >/dev/null 2>&1 || true
else
    prepare_slurmctld_state
    start_slurmctld
fi

if slurmd_is_running; then
    if [ "${USE_CGROUP_MODE}" -eq 1 ] || node_has_bad_state; then
        stop_slurmd
        start_slurmd
    else
        pkill -HUP -x slurmd >/dev/null 2>&1 || true
    fi
    scontrol update NodeName="${NODE_HOSTNAME}" State=RESUME >/dev/null 2>&1 || true
else
    start_slurmd
fi

if ! wait_for_healthy_node 10; then
    echo "[WARN] Node ${NODE_HOSTNAME} not healthy yet. Forcing slurmd restart."
    stop_slurmd
    start_slurmd
    if ! wait_for_healthy_node 10; then
        echo "[ERROR] Node ${NODE_HOSTNAME} failed to become healthy after restart."
        scontrol show node "${NODE_HOSTNAME}" || true
        tail -n 120 /var/log/slurm/slurmd.log || true
        exit 1
    fi
fi

# Set up accounting associations now that slurmctld is running
if [ "${USE_SLURMDBD}" -eq 1 ]; then
    if setup_slurm_accounts; then
        echo "[INFO] Slurm accounting associations configured (cluster=neurodesktop, account=default, users=${NB_USER:-jovyan},root)."
    else
        echo "[WARN] Failed to configure Slurm accounting associations."
    fi
fi

echo "[INFO] Slurm single-node queue '${PARTITION_NAME}' ready on ${NODE_HOSTNAME} (${NODE_ADDR}) (CPUs=${NODE_CPUS}, RealMemory=${NODE_MEMORY_MB}MB, DefMemPerCPU=${DEF_MEM_PER_CPU}MB)."
