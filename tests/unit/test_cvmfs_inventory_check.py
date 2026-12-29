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
printf '%s\\n' "$*" >> "$FAKE_WGET_LOG"
attempt=$(wc -l < "$FAKE_WGET_LOG")
output=""
for argument in "$@"; do
    case "$argument" in
        --output-document=*) output="${argument#*=}" ;;
    esac
done
if [[ "${FAKE_WGET_FAIL:-false}" == "true" || "$attempt" -le "${FAKE_WGET_FAIL_ATTEMPTS:-0}" ]]; then
    if [[ -n "${FAKE_WGET_ERROR:-}" ]]; then
        printf '%s\\n' "$FAKE_WGET_ERROR" >&2
    fi
    exit 8
fi
if [[ "$attempt" -le "${FAKE_WGET_EMPTY_ATTEMPTS:-0}" ]]; then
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
    inventory_file_path=None,
    save_path=None,
    download_attempts=None,
    download_retry_delay=None,
    download_timeout=None,
    wget_fail_attempts=0,
    wget_empty_attempts=0,
    wget_error="",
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
    for var in (
        "CVMFS_INVENTORY_FILE",
        "CVMFS_INVENTORY_SAVE_PATH",
        "CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS",
        "CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY",
        "CVMFS_INVENTORY_DOWNLOAD_TIMEOUT",
    ):
        env.pop(var, None)
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
            "FAKE_INVENTORY": str(inventory_file),
            "FAKE_WGET_LOG": str(tmp_path / "wget.log"),
            "FAKE_WGET_FAIL_ATTEMPTS": str(wget_fail_attempts),
            "FAKE_WGET_EMPTY_ATTEMPTS": str(wget_empty_attempts),
            "FAKE_WGET_ERROR": wget_error,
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
    if inventory_file_path is not None:
        env["CVMFS_INVENTORY_FILE"] = str(inventory_file_path)
    if save_path is not None:
        env["CVMFS_INVENTORY_SAVE_PATH"] = str(save_path)
    if download_attempts is not None:
        env["CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS"] = str(download_attempts)
    if download_retry_delay is not None:
        env["CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY"] = str(download_retry_delay)
    if download_timeout is not None:
        env["CVMFS_INVENTORY_DOWNLOAD_TIMEOUT"] = str(download_timeout)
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


def test_inventory_download_retries_transient_wget_failure_with_diagnostics(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present_1.0_20260101 categories:testing,\n",
        present=("present_1.0_20260101",),
        wget_fail_attempts=2,
        wget_error="2026-12-28 17:13:50 ERROR 429: Too Many Requests.",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validated 1 CVMFS inventory entries." in result.stdout
    assert "attempt 1/3, wget exit status 8" in result.stdout
    assert "attempt 2/3, wget exit status 8" in result.stdout
    assert "ERROR 429: Too Many Requests." in result.stdout
    wget_calls = (tmp_path / "wget.log").read_text().splitlines()
    assert len(wget_calls) == 3
    assert all("--no-verbose" in call and "--timeout=30" in call and "--tries=1" in call for call in wget_calls)
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["5", "5"]


def test_inventory_download_retries_transient_empty_response(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present_1.0_20260101 categories:testing,\n",
        present=("present_1.0_20260101",),
        wget_empty_attempts=1,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validated 1 CVMFS inventory entries." in result.stdout
    assert "download was empty" in result.stdout
    assert len((tmp_path / "wget.log").read_text().splitlines()) == 2
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["5"]


def test_inventory_download_exhausts_retries_and_reports_wget_diagnostics(tmp_path):
    result, _, _ = _run_checker(
        tmp_path,
        "present_1.0_20260101\n",
        present=("present_1.0_20260101",),
        download_fails=True,
        wget_error="2026-12-28 17:13:50 ERROR 503: Service Unavailable.",
    )

    assert result.returncode == 1
    assert "ERROR 503: Service Unavailable." in result.stdout
    assert "could not download CVMFS inventory from https://example.invalid/cvmfs/log.txt (wget exit status 8)." in result.stdout
    assert len((tmp_path / "wget.log").read_text().splitlines()) == 3
    assert (tmp_path / "sleep.log").read_text().splitlines() == ["5", "5"]


def test_local_inventory_file_skips_download_and_supports_catalog_refresh(tmp_path):
    snapshot = tmp_path / "shared-inventory.txt"
    snapshot.write_text(
        "present_1.0_20260101 categories:testing,\n"
        "late_2.0_20260202 categories:testing,\n"
    )
    result, _, refresh_marker = _run_checker(
        tmp_path,
        "unused-remote\n",
        present=("present_1.0_20260101",),
        download_fails=True,
        refresh_catalog=True,
        appears_after_refresh=("late_2.0_20260202",),
        inventory_file_path=snapshot,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Validated 2 CVMFS inventory entries." in result.stdout
    assert not (tmp_path / "wget.log").exists()
    assert refresh_marker.read_text().splitlines() == ["-i repository remount sync"]


def test_local_inventory_file_rejects_missing_directory_and_empty_inputs(tmp_path):
    missing = tmp_path / "does-not-exist.txt"
    result, _, _ = _run_checker(
        tmp_path / "missing", "ignored\n", inventory_file_path=missing
    )
    assert result.returncode == 1
    assert "could not read CVMFS inventory file" in result.stdout
    assert not (tmp_path / "missing" / "wget.log").exists()

    directory = tmp_path / "a-dir"
    directory.mkdir()
    result, _, _ = _run_checker(
        tmp_path / "dir", "ignored\n", inventory_file_path=directory
    )
    assert result.returncode == 1
    assert "could not read CVMFS inventory file" in result.stdout

    empty = tmp_path / "empty.txt"
    empty.write_text("")
    result, _, _ = _run_checker(
        tmp_path / "empty", "ignored\n", inventory_file_path=empty
    )
    assert result.returncode == 1
    assert "CVMFS inventory file was empty" in result.stdout


def test_inventory_save_path_writes_only_after_validation_succeeds(tmp_path):
    inventory = (
        "present-one_1.0_20260101 categories:testing,\n"
        "present-two_2.0_20260202 categories:testing,\n"
    )
    saved = tmp_path / "nested" / "cvmfs-inventory.txt"
    result, _, _ = _run_checker(
        tmp_path / "pass",
        inventory,
        present=("present-one_1.0_20260101", "present-two_2.0_20260202"),
        save_path=saved,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert saved.read_text() == inventory

    unsaved = tmp_path / "failed-save.txt"
    result, _, _ = _run_checker(
        tmp_path / "fail",
        inventory,
        present=("present-one_1.0_20260101",),
        save_path=unsaved,
    )
    assert result.returncode == 2
    assert not unsaved.exists()

    save_dir = tmp_path / "existing-dir"
    save_dir.mkdir()
    result, _, _ = _run_checker(
        tmp_path / "dir-save",
        inventory,
        present=("present-one_1.0_20260101", "present-two_2.0_20260202"),
        save_path=save_dir,
    )
    assert result.returncode == 1
    assert "CVMFS_INVENTORY_SAVE_PATH must be a file path, not a directory" in result.stdout


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"download_attempts": "0"}, "CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS must be a positive integer"),
        ({"download_attempts": "08"}, "CVMFS_INVENTORY_DOWNLOAD_ATTEMPTS must be a positive integer"),
        ({"download_retry_delay": "-1"}, "CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY must be a non-negative integer"),
        ({"download_retry_delay": "08"}, "CVMFS_INVENTORY_DOWNLOAD_RETRY_DELAY must be a non-negative integer"),
        ({"download_timeout": "0"}, "CVMFS_INVENTORY_DOWNLOAD_TIMEOUT must be a positive integer"),
        ({"download_timeout": "abc"}, "CVMFS_INVENTORY_DOWNLOAD_TIMEOUT must be a positive integer"),
    ],
)
def test_inventory_download_tuning_rejects_invalid_values(tmp_path, kwargs, expected):
    result, _, _ = _run_checker(tmp_path, "present\n", present=("present",), **kwargs)
    assert result.returncode == 1
    assert expected in result.stdout
    assert not (tmp_path / "wget.log").exists()
