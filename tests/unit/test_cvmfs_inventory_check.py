"""Behavioral tests for the scheduled CVMFS inventory health check."""

import os
import subprocess

import pytest

from testlib import repo_path


CHECKER = repo_path(".github/workflows/check_cvmfs_inventory.sh")
HEALTH_SCRIPTS = (
    repo_path(".github/workflows/test_cvmfs.sh"),
    repo_path(".github/workflows/test_cvmfs_1_2_3.sh"),
)


def _write_fake_wget(bin_dir):
    wget = bin_dir / "wget"
    wget.write_text(
        """#!/usr/bin/env bash
set -eu
output=""
for argument in "$@"; do
    case "$argument" in
        --output-document=*) output="${argument#*=}" ;;
    esac
done
if [[ -n "${FAKE_WGET_CALLS:-}" ]]; then
    printf '%s\\n' "$*" >> "$FAKE_WGET_CALLS"
    attempt=$(wc -l < "$FAKE_WGET_CALLS")
else
    attempt=1
fi
if [[ "${FAKE_WGET_FAIL:-false}" == "true" ]]; then
    if [[ -n "${FAKE_WGET_STDERR:-}" ]]; then
        printf '%s\\n' "$FAKE_WGET_STDERR" >&2
    fi
    exit 8
fi
if [[ -n "${FAKE_WGET_FAIL_UNTIL:-}" && "$attempt" -lt "$FAKE_WGET_FAIL_UNTIL" ]]; then
    if [[ -n "${FAKE_WGET_STDERR:-}" ]]; then
        printf '%s\\n' "$FAKE_WGET_STDERR" >&2
    fi
    exit 8
fi
if [[ -n "${FAKE_WGET_EMPTY_UNTIL:-}" && "$attempt" -lt "$FAKE_WGET_EMPTY_UNTIL" ]]; then
    : > "$output"
    exit 0
fi
cp "$FAKE_INVENTORY" "$output"
"""
    )
    wget.chmod(0o755)


def _write_fake_cvmfs_talk(bin_dir):
    cvmfs_talk = bin_dir / "cvmfs_talk"
    cvmfs_talk.write_text(
        """#!/usr/bin/env bash
set -eu
printf '%s\\n' "$*" >> "$FAKE_REFRESH_MARKER"
if [[ "$FAKE_REFRESH_STATUS" != 0 ]]; then exit "$FAKE_REFRESH_STATUS"; fi
# A refresh must not make the checker download a newer desired inventory.
printf 'replacement-inventory\\n' > "$FAKE_INVENTORY"
if [[ $(wc -l < "$FAKE_REFRESH_MARKER") -lt "$FAKE_APPEARS_ON_REFRESH" ]]; then exit 0; fi
if [[ -n "$FAKE_DISAPPEARS" ]]; then rm "$FAKE_REPOSITORY/containers/$FAKE_DISAPPEARS/commands.txt"; fi
for name in $FAKE_REFRESH_CONTAINERS; do
    container="$FAKE_REPOSITORY/containers/$name"
    mkdir -p "$container"
    printf 'tool\\n' > "$container/commands.txt"
done
"""
    )
    cvmfs_talk.chmod(0o755)


def _run_checker(
    tmp_path,
    inventory,
    present=(),
    download_fails=False,
    refresh_catalog=False,
    appears_after_refresh=(),
    refresh_status=0,
    disappears_after_refresh="",
    replica_retry=False,
    appears_on_refresh=1,
    extra_env=None,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    repository = tmp_path / "repository"
    repository.mkdir()
    inventory_file = tmp_path / "desired.log"
    inventory_file.write_text(inventory)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_wget(bin_dir)
    # Never invoke the host's sudo or CVMFS tools, even on a configured client.
    for name, script in {
        "sudo": '[[ "$1" == "-n" ]] || exit 99; shift; exec "$@"',
        "timeout": '''
[[ "$1" == "--kill-after=5s" ]] || exit 99
shift
case "$1 $2" in
    "10s cvmfs_config"|"45s cvmfs_talk") ;;
    *) exit 99 ;;
esac
shift
if [[ "$1" == cvmfs_talk && "$FAKE_REFRESH_STATUS" == 124 ]]; then
    exit 124
fi
exec "$@"
''',
        "sleep": 'printf "%s\\n" "$*" >> "$FAKE_SLEEP_MARKER"',
        "cvmfs_config": 'echo "File Catalog Revision: 69976"',
        "cvmfs_talk": 'exit 1',
    }.items():
        tool = bin_dir / name
        tool.write_text("#!/usr/bin/env bash\n" + script + "\n")
        tool.chmod(0o755)
    refresh_marker = tmp_path / "refresh.log"
    if refresh_catalog:
        _write_fake_cvmfs_talk(bin_dir)
    for name in present:
        _add_container(repository, name)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
            "FAKE_INVENTORY": str(inventory_file),
            "FAKE_WGET_CALLS": str(tmp_path / "wget.log"),
            "CVMFS_REPOSITORY_ROOT": str(repository),
            "CVMFS_INVENTORY_URL": "https://example.invalid/cvmfs/log.txt",
            "FAKE_WGET_FAIL": "true" if download_fails else "false",
            "FAKE_REFRESH_CONTAINERS": " ".join(appears_after_refresh),
            "FAKE_REFRESH_MARKER": str(refresh_marker),
            "FAKE_REPOSITORY": str(repository),
            "FAKE_REFRESH_STATUS": str(refresh_status),
            "FAKE_DISAPPEARS": disappears_after_refresh,
            "FAKE_APPEARS_ON_REFRESH": str(appears_on_refresh),
            "FAKE_SLEEP_MARKER": str(tmp_path / "sleep.log"),
            "CVMFS_INVENTORY_REPLICA_RETRY": str(replica_retry).lower(),
        }
    )
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        ["bash", str(CHECKER)],
        capture_output=True,
        env=env,
        text=True,
        timeout=10,
    )
    return result, repository, refresh_marker


def _add_container(repository, name):
    container = repository / "containers" / name
    container.mkdir(parents=True)
    (container / "commands.txt").write_text("tool\n")


def test_inventory_check_accepts_a_complete_snapshot(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present-one_1.0_20260101 categories:testing,\n"
        "present-two_2.0_20260202 categories:testing,\n",
        present=("present-one_1.0_20260101", "present-two_2.0_20260202"),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validated 2 CVMFS inventory entries" in result.stdout


def test_inventory_check_reports_every_missing_container(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present_1.0_20260101 categories:testing,\n"
        "missing-one_1.0_20260101 categories:testing,\n"
        "missing-two_2.0_20260202 categories:testing,",
        present=("present_1.0_20260101",),
    )

    assert result.returncode == 2
    assert "missing-one_1.0_20260101" in result.stdout
    assert "missing-two_2.0_20260202" in result.stdout
    assert "2 of 3 CVMFS inventory entries are missing" in result.stdout


def test_inventory_check_rejects_failed_or_empty_download(tmp_path):
    result, _, _ = _run_checker(tmp_path, "")
    assert result.returncode != 0
    assert "inventory download was empty" in result.stdout

    result, _, _ = _run_checker(
        tmp_path / "failed-download", "ignored\n", download_fails=True
    )

    assert result.returncode != 0
    assert "could not download CVMFS inventory" in result.stdout


@pytest.mark.parametrize(
    "invalid", [" missing", "\tmissing", " invalid/name", "../outside", ".", ".."]
)
def test_inventory_check_rejects_malformed_records(tmp_path, invalid):
    result, _, _ = _run_checker(
        tmp_path, f"present\n{invalid}\n", present=("present",)
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "invalid container identifier" in result.stdout


@pytest.mark.parametrize("replica_retry", [False, True])
def test_inventory_check_refreshes_catalog_before_reporting_missing_entries(
    tmp_path, replica_retry,
):
    result, _, refresh_marker = _run_checker(
        tmp_path,
        "present_1.0_20260101 categories:testing,\n"
        "late_2.0_20260202 categories:testing,\n",
        present=("present_1.0_20260101",),
        refresh_catalog=True,
        appears_after_refresh=("late_2.0_20260202",),
        replica_retry=replica_retry,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "refreshing the catalog before checking again" in result.stdout
    assert "Validated 2 CVMFS inventory entries" in result.stdout
    assert "::error" not in result.stdout
    assert not (tmp_path / "sleep.log").exists()
    assert refresh_marker.read_text().splitlines() == [
        "-i repository remount sync"
    ]


def test_inventory_check_reports_persistent_mismatch_after_catalog_refresh(
    tmp_path,
):
    result, _, refresh_marker = _run_checker(
        tmp_path,
        "missing-one_1.0_20260101 categories:testing,\n"
        "missing-two_2.0_20260202 categories:testing,\n",
        refresh_catalog=True,
    )

    assert result.returncode == 2
    assert "missing-one_1.0_20260101" in result.stdout
    assert "missing-two_2.0_20260202" in result.stdout
    assert "2 of 2 CVMFS inventory entries are missing" in result.stdout
    assert refresh_marker.read_text().splitlines() == [
        "-i repository remount sync"
    ]


def test_health_jobs_share_the_inventory_checker():
    for script_path in HEALTH_SCRIPTS:
        script = script_path.read_text()
        assert "check_cvmfs_inventory.sh" in script
        assert 'check_cvmfs_inventory.sh" || exit $?' in script
        assert "done < log.txt" not in script


@pytest.mark.parametrize("status", [1, 124])
@pytest.mark.parametrize("replica_retry", [False, True])
def test_failed_or_timed_out_refresh_still_fails_missing_inventory(
    tmp_path, status, replica_retry,
):
    result, _, _ = _run_checker(
        tmp_path, "missing\n", refresh_catalog=True, refresh_status=status,
        replica_retry=replica_retry,
    )
    assert result.returncode == 2
    assert "refresh failed or timed out" in result.stdout
    assert "1 of 1 CVMFS inventory entries are missing" in result.stdout
    assert result.stdout.count("File Catalog Revision:") == (4 if replica_retry else 2)
    assert (tmp_path / "sleep.log").exists() == replica_retry


def test_refresh_rechecks_previously_present_entries(tmp_path):
    result, _, _ = _run_checker(
        tmp_path, "present\nlate\n", present=("present",), refresh_catalog=True,
        appears_after_refresh=("late",), disappears_after_refresh="present",
    )
    assert result.returncode == 2
    assert "mismatch::present is missing" in result.stdout
    assert "replacement-inventory" not in result.stdout


@pytest.mark.parametrize("replica_retry", [False, True])
def test_complete_inventory_does_not_refresh(tmp_path, replica_retry):
    result, _, marker = _run_checker(
        tmp_path, "present\n", present=("present",), refresh_catalog=True,
        replica_retry=replica_retry,
    )
    assert result.returncode == 0
    assert not marker.exists()
    assert not (tmp_path / "sleep.log").exists()


def test_replica_inventory_waits_for_delayed_publication(tmp_path):
    result, _, marker = _run_checker(
        tmp_path, "present\nlate\n", present=("present",),
        refresh_catalog=True, appears_after_refresh=("late",),
        replica_retry=True, appears_on_refresh=2,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validated 2 CVMFS inventory entries" in result.stdout
    assert "::error" not in result.stdout
    assert marker.read_text().splitlines() == ["-i repository remount sync"] * 2
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["240"]


def test_replica_inventory_fails_after_retry_budget(tmp_path):
    result, _, marker = _run_checker(
        tmp_path, "missing-one\nmissing-two\n", refresh_catalog=True,
        replica_retry=True,
    )
    assert result.returncode == 2
    assert "2 of 2 CVMFS inventory entries are missing" in result.stdout
    assert result.stdout.count("::error title=CVMFS inventory mismatch::") == 2
    assert marker.read_text().splitlines() == ["-i repository remount sync"] * 2
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["240"]


def test_origin_inventory_does_not_wait_for_replication(tmp_path):
    result, _, marker = _run_checker(
        tmp_path, "late\n", refresh_catalog=True,
        appears_after_refresh=("late",), appears_on_refresh=2,
    )
    assert result.returncode == 2
    assert marker.read_text().splitlines() == ["-i repository remount sync"]
    assert not (tmp_path / "sleep.log").exists()


def test_replica_retry_rechecks_all_entries_in_original_snapshot(tmp_path):
    result, _, marker = _run_checker(
        tmp_path, "present\nlate\n", present=("present",),
        refresh_catalog=True, appears_after_refresh=("late",),
        disappears_after_refresh="present", replica_retry=True,
        appears_on_refresh=2,
    )
    assert result.returncode == 2
    assert "mismatch::present is missing" in result.stdout
    assert "replacement-inventory" not in result.stdout
    assert marker.read_text().splitlines() == ["-i repository remount sync"] * 2


@pytest.mark.parametrize("replica_retry", ["invalid", "1"])
def test_replica_retry_rejects_invalid_setting(tmp_path, replica_retry):
    result, _, marker = _run_checker(
        tmp_path, "missing\n", refresh_catalog=True, replica_retry=replica_retry,
    )
    assert result.returncode == 1
    assert "CVMFS_INVENTORY_REPLICA_RETRY must be true or false" in result.stdout
    assert not marker.exists()
    assert not (tmp_path / "sleep.log").exists()


def test_inventory_download_retries_transient_http_errors_and_surfaces_stderr(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present_1.0_20260101 categories:testing,\n",
        present=("present_1.0_20260101",),
        extra_env={
            "FAKE_WGET_FAIL_UNTIL": "3",
            "FAKE_WGET_STDERR": "2026-12-28 17:13:50 ERROR 429: Too Many Requests.",
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ERROR 429: Too Many Requests." in result.stdout
    assert "download attempt 1/3 failed (wget exit 8); retrying in 5s." in result.stdout
    assert "download attempt 2/3 failed (wget exit 8); retrying in 10s." in result.stdout
    assert "Validated 1 CVMFS inventory entries" in result.stdout
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["5", "10"]
    assert len((tmp_path / "wget.log").read_text().splitlines()) == 3


def test_inventory_download_retries_transient_empty_response(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present_1.0_20260101 categories:testing,\n",
        present=("present_1.0_20260101",),
        extra_env={"FAKE_WGET_EMPTY_UNTIL": "2"},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "download attempt 1/3 was empty; retrying in 5s." in result.stdout
    assert "Validated 1 CVMFS inventory entries" in result.stdout
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["5"]
    assert len((tmp_path / "wget.log").read_text().splitlines()) == 2


def test_inventory_download_reports_wget_error_after_exhausting_retries(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "ignored\n",
        download_fails=True,
        extra_env={
            "FAKE_WGET_STDERR": "2026-12-28 17:13:50 ERROR 503: Service Unavailable.",
        },
    )

    assert result.returncode == 1
    assert "ERROR 503: Service Unavailable." in result.stdout
    assert "could not download CVMFS inventory" in result.stdout
    assert "(wget exit 8)" in result.stdout
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["5", "10"]
    assert len((tmp_path / "wget.log").read_text().splitlines()) == 3


def test_inventory_output_saves_snapshot_only_after_validation_passes(tmp_path):
    inventory_text = "present_1.0_20260101 categories:testing,\n"
    saved_ok = tmp_path / "ok" / "nested" / "log.txt"
    result, _, _ = _run_checker(
        tmp_path / "ok-run",
        inventory_text,
        present=("present_1.0_20260101",),
        extra_env={"CVMFS_INVENTORY_OUTPUT": str(saved_ok)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert saved_ok.read_text() == inventory_text

    saved_fail = tmp_path / "fail" / "log.txt"
    result, _, _ = _run_checker(
        tmp_path / "fail-run",
        "missing_1.0_20260101 categories:testing,\n",
        extra_env={"CVMFS_INVENTORY_OUTPUT": str(saved_fail)},
    )
    assert result.returncode == 2
    assert not saved_fail.exists()


def test_inventory_file_reuses_snapshot_without_downloading(tmp_path):
    snapshot = tmp_path / "snapshot.txt"
    snapshot_text = "present_1.0_20260101 categories:testing,\n"
    snapshot.write_text(snapshot_text)

    result, _, _ = _run_checker(
        tmp_path / "run",
        "unused\n",
        present=("present_1.0_20260101",),
        download_fails=True,
        extra_env={"CVMFS_INVENTORY_FILE": str(snapshot)},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validated 1 CVMFS inventory entries" in result.stdout
    assert not (tmp_path / "run" / "wget.log").exists()
    assert snapshot.read_text() == snapshot_text


def test_inventory_file_allows_same_path_as_output(tmp_path):
    snapshot = tmp_path / "snapshot.txt"
    snapshot_text = "present_1.0_20260101 categories:testing,\n"
    snapshot.write_text(snapshot_text)

    result, _, _ = _run_checker(
        tmp_path / "run",
        "unused\n",
        present=("present_1.0_20260101",),
        download_fails=True,
        extra_env={
            "CVMFS_INVENTORY_FILE": str(snapshot),
            "CVMFS_INVENTORY_OUTPUT": str(snapshot),
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert snapshot.read_text() == snapshot_text


def test_inventory_file_rejects_missing_or_empty_snapshot(tmp_path):
    missing = tmp_path / "does-not-exist.txt"
    result, _, _ = _run_checker(
        tmp_path / "missing-run",
        "present\n",
        present=("present",),
        extra_env={"CVMFS_INVENTORY_FILE": str(missing)},
    )
    assert result.returncode == 1
    assert "could not read CVMFS inventory file" in result.stdout
    assert not (tmp_path / "missing-run" / "wget.log").exists()

    empty = tmp_path / "empty.txt"
    empty.write_text("")
    result, _, _ = _run_checker(
        tmp_path / "empty-run",
        "present\n",
        present=("present",),
        extra_env={"CVMFS_INVENTORY_FILE": str(empty)},
    )
    assert result.returncode == 1
    assert "CVMFS inventory file was empty" in result.stdout
    assert not (tmp_path / "empty-run" / "wget.log").exists()


@pytest.mark.parametrize(
    "var_name,value,expected",
    [
        ("CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS", "0", "must be a positive integer"),
        ("CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS", "00", "must be a positive integer"),
        ("CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS", "-1", "must be a positive integer"),
        ("CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS", "abc", "must be a positive integer"),
        ("CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY", "-1", "must be a non-negative integer"),
        ("CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY", "abc", "must be a non-negative integer"),
    ],
)
def test_inventory_download_rejects_invalid_retry_settings(
    tmp_path, var_name, value, expected
):
    result, _, _ = _run_checker(
        tmp_path,
        "present\n",
        present=("present",),
        extra_env={var_name: value},
    )
    assert result.returncode == 1
    assert expected in result.stdout
    assert not (tmp_path / "wget.log").exists()


def test_inventory_download_parses_zero_padded_decimal_retry_settings(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present\n",
        present=("present",),
        extra_env={
            "CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS": "08",
            "CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY": "00",
            "FAKE_WGET_FAIL_UNTIL": "2",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["0"]
