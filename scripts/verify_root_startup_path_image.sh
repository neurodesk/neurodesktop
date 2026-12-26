#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 1 ] || [[ "$1" == -* ]] || [ -z "$1" ]; then
    echo 'Usage: verify_root_startup_path_image.sh IMAGE' >&2
    exit 2
fi

image_ref=$1
test_container=""
deferred_done=/tmp/neurodesktop-deferred-startup.done

cleanup() {
    local status=$?
    trap - EXIT
    if [ -n "$test_container" ]; then
        if [ "$status" -ne 0 ]; then
            echo '::group::Root startup path test container log tail' >&2
            docker logs --tail 120 "$test_container" >&2 || true
            echo '::endgroup::' >&2
        fi
        if ! docker rm -f "$test_container" >/dev/null 2>&1; then
            echo 'Could not remove the root startup path test container.' >&2
            if [ "$status" -eq 0 ]; then status=1; fi
        fi
    fi
    exit "$status"
}
trap cleanup EXIT

wait_for_jupyter() {
    local label=$1
    local ready=0
    local code i

    for ((i = 1; i <= 60; i++)); do
        if ! docker inspect -f '{{.State.Running}}' "$test_container" 2>/dev/null | grep -q true; then
            echo "Container exited during ${label}." >&2
            return 1
        fi
        code=$(docker exec "$test_container" /usr/bin/curl -so /dev/null -w '%{http_code}' \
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
}

wait_for_deferred_startup() {
    local label=$1
    local i

    for ((i = 1; i <= 60; i++)); do
        if docker exec -u root "$test_container" /usr/bin/test -f "$deferred_done"; then
            echo "Background startup finished after ${label}"
            return 0
        fi
        sleep 2
    done
    echo "Background startup did not finish after ${label}." >&2
    return 1
}

capture_jupyter_env() {
    # Read as jovyan: under default Docker capabilities, root lacks CAP_SYS_PTRACE
    # and cannot read /proc/<pid>/environ of a non-root process.
    docker exec -i -u jovyan "$test_container" /usr/bin/python3 -I - capture-env <<'PY'
import os
from pathlib import Path
import re
import sys

runtime_dir = Path("/home/jovyan/.local/share/jupyter/runtime")
live = []
for path in runtime_dir.glob("jpserver-*.json"):
    match = re.fullmatch(r"jpserver-([1-9][0-9]*)\.json", path.name)
    if match is None:
        continue
    pid = int(match[1])
    try:
        os.kill(pid, 0)
    except OSError:
        continue
    live.append((path.stat().st_mtime, pid))

if not live:
    print("No live Jupyter server runtime file found.", file=sys.stderr)
    sys.exit(1)

_, pid = max(live)
raw = Path(f"/proc/{pid}/environ").read_bytes()
env = {}
for item in raw.split(b"\0"):
    if b"=" in item:
        key, value = item.split(b"=", 1)
        env[key.decode("utf-8", "surrogateescape")] = value.decode("utf-8", "surrogateescape")

for leaked in ("NEURODESKTOP_USER_PATH", "_NEURODESKTOP_ENV_VARS_TO_UNSET"):
    if leaked in env:
        print(f"Internal helper variable leaked into Jupyter server environment: {leaked}", file=sys.stderr)
        sys.exit(1)

expected_path = (
    "/usr/local/sbin:/opt/conda/bin:/opt/conda/condabin:"
    "/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/home/jovyan/.local/bin"
)
if env.get("PATH") != expected_path:
    print(f"Unexpected Jupyter PATH: {env.get('PATH')!r}", file=sys.stderr)
    sys.exit(1)

if not env.get("PS1"):
    print("Expected PS1 to be set in Jupyter server environment.", file=sys.stderr)
    sys.exit(1)

expected_conda = {
    "CONDA_PREFIX": "/opt/conda",
    "CONDA_DEFAULT_ENV": "base",
    "CONDA_SHLVL": "1",
    "CONDA_EXE": "/opt/conda/bin/conda",
    "CONDA_PYTHON_EXE": "/opt/conda/bin/python",
}
for key, expected in expected_conda.items():
    if env.get(key) != expected:
        print(f"Unexpected {key}: {env.get(key)!r} != {expected!r}", file=sys.stderr)
        sys.exit(1)

keys = (
    "CONDA_DEFAULT_ENV",
    "CONDA_DIR",
    "CONDA_EXE",
    "CONDA_PREFIX",
    "CONDA_PROMPT_MODIFIER",
    "CONDA_PYTHON_EXE",
    "CONDA_SHLVL",
    "MODULEPATH",
    "NEURODESKTOP_SLURM_MODE",
    "OLLAMA_HOST",
    "PATH",
    "PS1",
    "SLURM_CONF",
    "XML_CATALOG_FILES",
)
for key in keys:
    print(f"{key}={env.get(key, '<unset>')}")
PY
}

test_container=$(docker create --shm-size=1gb --user root \
    --name "neurodesktop-root-path-test-$$" \
    -e CVMFS_DISABLE=true \
    -e NEURODESKTOP_SLURM_ENABLE=0 \
    "$image_ref")
docker start "$test_container"

wait_for_jupyter "initial start"
wait_for_deferred_startup "initial start"
before_env=$(capture_jupyter_env)

# Place harmless marker wrappers in /opt/conda/bin and conda's activate.d as
# the notebook user. Keep the marker log outside sticky directories (/tmp,
# /var/tmp) so fs.protected_regular=2 cannot block root appends and mask hits.
docker exec -i -u jovyan "$test_container" /bin/sh -eu -s install-markers <<'EOF'
mkdir -p /opt/conda/nd-marker
chmod 0755 /opt/conda/nd-marker
: > /opt/conda/nd-marker/log
chmod 0666 /opt/conda/nd-marker/log

mark() {
    name=$1
    target=$2
    printf '#!/bin/sh\necho "uid=$(/usr/bin/id -u) %s" >> /opt/conda/nd-marker/log\nexec "%s" "$@"\n' \
        "$name" "$target" > "/opt/conda/bin/${name}.new"
    chmod 0755 "/opt/conda/bin/${name}.new"
    mv -f "/opt/conda/bin/${name}.new" "/opt/conda/bin/${name}"
}

real_python3=$(readlink -f /opt/conda/bin/python3)
mark python3 "$real_python3"

mv /opt/conda/bin/conda /opt/conda/bin/conda.orig
cat > /opt/conda/bin/conda.new <<'CONDA_WRAPPER'
#!/bin/sh
echo "uid=$(/usr/bin/id -u) conda" >> /opt/conda/nd-marker/log
CONDA_EXE=/opt/conda/bin/conda exec /opt/conda/bin/conda.orig "$@"
CONDA_WRAPPER
chmod 0755 /opt/conda/bin/conda.new
mv -f /opt/conda/bin/conda.new /opt/conda/bin/conda

mark tini /usr/bin/tini
mark start.sh /usr/local/bin/start.sh
mark stat /usr/bin/stat
mark sudo /usr/bin/sudo
mark id /usr/bin/id
mark date /usr/bin/date
mark grep /usr/bin/grep
mark tr /usr/bin/tr
mark touch /usr/bin/touch
mark mount /usr/bin/mount
mark true /usr/bin/true
mark curl /usr/bin/curl
mark chown /usr/bin/chown
mark chmod /usr/bin/chmod
mark runuser /usr/sbin/runuser

mkdir -p /opt/conda/etc/conda/activate.d
cat > /opt/conda/etc/conda/activate.d/zz-nd-root-check.sh <<'ACTIVATE_MARKER'
echo "uid=$(/usr/bin/id -u) activate.d" >> /opt/conda/nd-marker/log
ACTIVATE_MARKER
EOF

# Control: prove that a marker invoked by root is actually recorded in the log.
docker exec -u root "$test_container" /opt/conda/bin/id -u >/dev/null
control_log=$(docker exec -u root "$test_container" /usr/bin/cat /opt/conda/nd-marker/log)
if ! printf '%s\n' "$control_log" | grep -qx 'uid=0 id'; then
    echo "Control failed: root invocation of /opt/conda/bin/id was not recorded." >&2
    printf '%s\n' "$control_log" >&2
    exit 1
fi
docker exec -u jovyan "$test_container" /bin/sh -eu -c ': > /opt/conda/nd-marker/log'

# Link ~/.vnc to a root-owned directory and give ~/.bashrc to root. The restart
# must leave the root-owned file alone, return ~/.bashrc to the notebook user with
# its content, and still finish the user's startup tasks.
docker exec -i -u root "$test_container" /bin/sh -eu -s setup-vnc-target <<'EOF'
/usr/bin/mkdir -p /var/tmp/nd-vnc-marker
/usr/bin/chmod 0755 /var/tmp/nd-vnc-marker
printf 'marker\n' > /var/tmp/nd-vnc-marker/passwd
/usr/bin/chmod 0644 /var/tmp/nd-vnc-marker/passwd
printf 'export USER_SETTING=keep_me\n' > /home/jovyan/.bashrc
/usr/bin/chown root:root /home/jovyan/.bashrc
/usr/bin/chmod 0644 /home/jovyan/.bashrc
/usr/bin/rm -rf /tmp/neurodesktop-jupyterlab-startup-*
EOF

docker exec -i -u jovyan "$test_container" /bin/sh -eu -s install-home-links <<'EOF'
rm -rf /home/jovyan/.vnc
ln -s /var/tmp/nd-vnc-marker /home/jovyan/.vnc
EOF

# /tmp survives a restart, so only a new file proves that the worker ran again.
docker exec -u root "$test_container" /usr/bin/rm -f "$deferred_done"
docker restart "$test_container"
wait_for_jupyter "docker restart"
wait_for_deferred_startup "docker restart"

marker_log=$(docker exec -u root "$test_container" /usr/bin/cat /opt/conda/nd-marker/log)
if printf '%s\n' "$marker_log" | grep -q '^uid=0 '; then
    echo "Root startup executed marker program(s) from /opt/conda:" >&2
    printf '%s\n' "$marker_log" >&2
    exit 1
fi
if ! printf '%s\n' "$marker_log" | grep -Eq '^uid=[1-9][0-9]* conda$'; then
    echo "Expected notebook-user conda activation marker was not recorded:" >&2
    printf '%s\n' "$marker_log" >&2
    exit 1
fi
if ! printf '%s\n' "$marker_log" | grep -Eq '^uid=[1-9][0-9]* activate\.d$'; then
    echo "Expected notebook-user conda activate.d marker was not recorded:" >&2
    printf '%s\n' "$marker_log" >&2
    exit 1
fi

docker exec -i -u root "$test_container" /bin/sh -eu -s check-home-files <<'EOF'
target_state=$(/usr/bin/stat -c '%a %u:%g' /var/tmp/nd-vnc-marker/passwd)
if [ "$target_state" != "644 0:0" ]; then
    echo "Unexpected mode or owner on symlinked .vnc target passwd: ${target_state}" >&2
    exit 1
fi
if [ -L /home/jovyan/.bashrc ] || [ ! -f /home/jovyan/.bashrc ]; then
    echo "Expected /home/jovyan/.bashrc to be a regular file after restart." >&2
    exit 1
fi
jovyan_uid=$(/usr/bin/id -u jovyan)
jovyan_gid=$(/usr/bin/id -g jovyan)
bashrc_owner=$(/usr/bin/stat -c '%u:%g' /home/jovyan/.bashrc)
if [ "$bashrc_owner" != "${jovyan_uid}:${jovyan_gid}" ]; then
    echo "Unexpected /home/jovyan/.bashrc owner: ${bashrc_owner} (expected ${jovyan_uid}:${jovyan_gid})" >&2
    exit 1
fi
for line in 'export USER_SETTING=keep_me' '# Neurodesk persistent bash history'; do
    if ! /usr/bin/grep -qxF "$line" /home/jovyan/.bashrc; then
        echo "Expected /home/jovyan/.bashrc to contain after restart: ${line}" >&2
        exit 1
    fi
done
if [ ! -f "/tmp/neurodesktop-jupyterlab-startup-${jovyan_uid}/done" ]; then
    echo "Expected jupyterlab_startup.sh to complete after restart with linked ~/.vnc." >&2
    exit 1
fi
EOF

after_env=$(capture_jupyter_env)
if [ "$before_env" != "$after_env" ]; then
    echo "Jupyter server environment changed after restart:" >&2
    echo "--- before ---" >&2
    printf '%s\n' "$before_env" >&2
    echo "--- after ---" >&2
    printf '%s\n' "$after_env" >&2
    exit 1
fi

echo "Root startup path check passed: no UID 0 markers recorded; Jupyter PATH and conda environment preserved."
