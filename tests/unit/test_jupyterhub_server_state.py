"""Behavioral tests for the JupyterHub server-state helper and its workflow use.

The user models below follow the shape JupyterHub's REST API returns for
GET /hub/api/users/<user>, including its default ``json.dumps`` spacing.
"""

import json
import os
import subprocess

import pytest
import yaml

from testlib import repo_path


HELPER = repo_path(".github/workflows/jupyterhub_server_state.sh")
WORKFLOW = repo_path(".github/workflows/_jupyter_test_instance.yml")


def _model(server=None, pending=None, default=None):
    model = {
        "kind": "user",
        "name": "akshitbeniwal",
        "admin": False,
        "server": server,
        "pending": pending,
        "servers": {},
    }
    if default is not None:
        model["servers"][""] = {
            "name": "",
            "url": "/user/akshitbeniwal/",
            "progress_url": "/hub/api/users/akshitbeniwal/server/progress",
            **default,
        }
    return model


STOPPED = _model()
SPAWNING = _model(pending="spawn", default={"ready": False, "pending": "spawn"})
READY = _model(
    server="/user/akshitbeniwal/", default={"ready": True, "pending": None}
)
STOPPING = _model(pending="stop", default={"ready": False, "pending": "stop"})


def _state(body):
    return subprocess.run(
        ["bash", str(HELPER)], input=body, capture_output=True, text=True
    )


@pytest.mark.parametrize(
    "model, expected",
    [
        (STOPPED, "stopped"),
        (SPAWNING, "pending:spawn"),
        (READY, "ready"),
        (STOPPING, "pending:stop"),
        # Server reported by URL but not yet marked ready.
        (_model(default={"ready": False, "pending": None}), "starting"),
        # Tokens without read:servers see only the top-level fields.
        ({"name": "u", "server": "/user/u/", "pending": None}, "ready"),
        ({"name": "u", "server": None, "pending": "spawn"}, "pending:spawn"),
        ({"name": "u", "server": None, "pending": None}, "stopped"),
    ],
)
def test_user_model_reduces_to_default_server_state(model, expected):
    for body in (json.dumps(model), json.dumps(model, separators=(",", ":"))):
        result = _state(body)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected


@pytest.mark.parametrize(
    "body",
    [
        '{"status": 403, "message": "Forbidden"}',
        "<html>502 Bad Gateway</html>",
        "",
        " \n\t",
        '{"name":"u"}\n{"name":"v"}',
        "[]",
    ],
)
def test_non_user_model_reports_no_state(body):
    result = _state(body)
    assert result.returncode == 1
    assert result.stdout == ""


CURL_STUB = r"""#!/usr/bin/env bash
# DELETE and POST requests and status probes are recorded; GETs replay
# CURL_STUB_MODELS one line per call, repeating the last line.
for argument in "$@"; do
    case "$argument" in
        DELETE|POST)
            echo "$argument" >> "$CURL_STUB_LOG"
            exit 0
            ;;
        %{http_code})
            echo STATUS >> "$CURL_STUB_LOG"
            printf '%s' "${CURL_STUB_STATUS:-200}"
            exit 0
            ;;
    esac
done
echo GET >> "$CURL_STUB_LOG"
calls=$(grep -c GET "$CURL_STUB_LOG")
total=$(wc -l < "$CURL_STUB_MODELS")
[ "$calls" -gt "$total" ] && calls=$total
sed -n "${calls}p" "$CURL_STUB_MODELS"
"""


def _step(name):
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["test-jupyterhub"]["steps"]
    return next(step for step in steps if step.get("name") == name)


def _step_script(name):
    return _step(name)["run"]


def _run_step(tmp_path, name, models, **env_overrides):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(CURL_STUB)
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    model_file = tmp_path / "models"
    model_file.write_text(
        "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in models)
    )
    log = tmp_path / "log"
    log.write_text("")

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "CURL_STUB_MODELS": str(model_file),
            "CURL_STUB_LOG": str(log),
            "ADMIN_TOKEN": "secret-token",
            "USER": "akshitbeniwal",
            "API_URL": "https://hub.example",
            "GITHUB_ENV": str(tmp_path / "github_env"),
            **env_overrides,
        }
    )
    result = subprocess.run(
        ["bash", "-e", "-c", _step_script(name)],
        cwd=repo_path("."),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, log.read_text().split()


def test_cleanup_stops_waiting_once_the_hub_reports_server_null(tmp_path):
    # Issue #990: the old loop waited for the "server" key to vanish, which the
    # Hub never does, so every run sat out the full 120 seconds.
    result, calls = _run_step(tmp_path, "Stop JupyterHub Server", [STOPPED])

    assert result.returncode == 0, result.stderr
    assert "✅ Server stopped successfully" in result.stdout
    assert "(10s elapsed)" not in result.stdout
    assert calls == ["DELETE", "GET"]


def test_cleanup_retries_stop_while_spawn_is_still_pending(tmp_path):
    # A timed-out start leaves the spawn pending, and the Hub refuses to stop a
    # spawning server, so the stop request has to be repeated.
    result, calls = _run_step(
        tmp_path, "Stop JupyterHub Server", [SPAWNING, STOPPING, STOPPED]
    )

    assert result.returncode == 0, result.stderr
    assert "✅ Server stopped successfully" in result.stdout
    assert calls == ["DELETE", "GET", "DELETE", "GET", "GET"]


def test_start_waits_through_pending_spawn_until_ready(tmp_path):
    result, calls = _run_step(
        tmp_path,
        "Start JupyterHub Server",
        [STOPPED, SPAWNING, SPAWNING, READY],
    )

    assert result.returncode == 0, result.stderr
    assert "Server is still starting... (20s elapsed)" in result.stdout
    assert "✅ Server started successfully (30s elapsed)" in result.stdout
    assert calls == ["STATUS", "GET", "POST", "GET", "GET", "GET"]


def test_start_allows_a_slow_spawn_to_finish(tmp_path):
    # The probe's cap must not cut off a spawn the Hub is still pursuing;
    # run 41257003887 failed while play-eu still reported pending:spawn.
    result, calls = _run_step(
        tmp_path,
        "Start JupyterHub Server",
        [STOPPED, *([SPAWNING] * 24), READY],
    )

    assert result.returncode == 0, result.stderr
    assert "Server is still starting... (240s elapsed)" in result.stdout
    assert "✅ Server started successfully (250s elapsed)" in result.stdout
    assert calls == ["STATUS", "GET", "POST", *(["GET"] * 25)]


def test_start_restarts_a_running_server_before_spawning(tmp_path):
    result, calls = _run_step(
        tmp_path, "Start JupyterHub Server", [READY, STOPPED, SPAWNING, READY]
    )

    assert result.returncode == 0, result.stderr
    assert "✅ Server stopped successfully" in result.stdout
    assert calls == ["STATUS", "GET", "DELETE", "GET", "POST", "GET", "GET"]


def test_start_times_out_reporting_the_last_state(tmp_path):
    result, calls = _run_step(
        tmp_path, "Start JupyterHub Server", [STOPPED, SPAWNING]
    )

    assert result.returncode == 1
    assert "Server is still starting... (600s elapsed)" in result.stdout
    assert "Server failed to start within timeout (last state: pending:spawn)" in (
        result.stdout
    )
    assert calls == ["STATUS", "GET", "POST", *(["GET"] * 60)]


def test_start_fails_fast_when_the_hub_abandons_the_spawn(tmp_path):
    # Run 41273966444: play-eu reported pending:spawn, then the Hub's own
    # spawn timeout returned the server to stopped. Polling on after that
    # cannot succeed, so the step reports a Hub-side failure immediately.
    result, calls = _run_step(
        tmp_path,
        "Start JupyterHub Server",
        [STOPPED, SPAWNING, SPAWNING, STOPPED, READY],
    )

    assert result.returncode == 1
    assert "JupyterHub abandoned the spawn" in result.stdout
    assert "after 30s" in result.stdout
    assert "within timeout" not in result.stdout
    assert calls == ["STATUS", "GET", "POST", "GET", "GET", "GET"]


def test_start_keeps_waiting_through_an_unreadable_hub_response(tmp_path):
    # A proxy error page has no server state; it is not evidence that the
    # Hub abandoned the spawn.
    result, _ = _run_step(
        tmp_path,
        "Start JupyterHub Server",
        [STOPPED, SPAWNING, "<html>502 Bad Gateway</html>", READY],
    )

    assert result.returncode == 0, result.stderr
    assert "Waiting for server to start (state: unknown)... (20s elapsed)" in (
        result.stdout
    )
    assert "✅ Server started successfully (30s elapsed)" in result.stdout


def test_start_rejects_an_invalid_token(tmp_path):
    result, calls = _run_step(
        tmp_path, "Start JupyterHub Server", [STOPPED], CURL_STUB_STATUS="403"
    )

    assert result.returncode == 1
    assert "403 Forbidden" in result.stdout
    assert calls == ["STATUS"]


def test_server_steps_use_the_state_helper_instead_of_json_substrings():
    for name in ("Start JupyterHub Server", "Stop JupyterHub Server"):
        script = _step_script(name)
        assert "bash .github/workflows/jupyterhub_server_state.sh || true" in script
        assert '\\"server\\":' not in script
        assert '\\"ready\\": true' not in script


def _run_report_step(**env_overrides):
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "START_SERVER_OUTCOME",
            "RUN_TESTS_OUTCOME",
            "STOP_SERVER_OUTCOME",
            "BASIC_TESTS_PASSED",
            "TOTAL_BASIC_TESTS",
            "FSL_TESTS_PASSED",
            "TOTAL_FSL_TESTS",
        }
    }
    env.update(env_overrides)
    return subprocess.run(
        ["bash", "-e", "-c", _step_script("Generate Test Report")],
        cwd=repo_path("."),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_generate_test_report_wires_step_outcomes_through_env():
    assert _step("Start JupyterHub Server").get("id") == "start_server"
    assert _step("Test Terminal and FSL Functionality").get("id") == "run_tests"
    assert _step("Stop JupyterHub Server").get("id") == "stop_server"

    report_step = _step("Generate Test Report")
    assert report_step.get("env") == {
        "START_SERVER_OUTCOME": "${{ steps.start_server.outcome }}",
        "RUN_TESTS_OUTCOME": "${{ steps.run_tests.outcome }}",
        "STOP_SERVER_OUTCOME": "${{ steps.stop_server.outcome }}",
    }
    assert "${{" not in report_step["run"]


def test_generate_test_report_passes_when_all_completed_tests_pass():
    result = _run_report_step(
        START_SERVER_OUTCOME="success",
        RUN_TESTS_OUTCOME="success",
        STOP_SERVER_OUTCOME="success",
        BASIC_TESTS_PASSED="3",
        TOTAL_BASIC_TESTS="3",
        FSL_TESTS_PASSED="2",
        TOTAL_FSL_TESTS="2",
    )

    assert result.returncode == 0, result.stderr
    assert "- Server Management: ✅" in result.stdout
    assert "- Basic Terminal Tests: 3/3 ✅" in result.stdout
    assert "- FSL Functionality Tests: 2/2 ✅" in result.stdout
    assert "- Server Cleanup: ✅" in result.stdout
    assert "Overall: 5/5 tests passed" in result.stdout
    assert "ALL TESTS PASSED!" in result.stdout


def test_generate_test_report_fails_when_completed_functional_tests_fail():
    result = _run_report_step(
        START_SERVER_OUTCOME="success",
        RUN_TESTS_OUTCOME="success",
        STOP_SERVER_OUTCOME="success",
        BASIC_TESTS_PASSED="3",
        TOTAL_BASIC_TESTS="3",
        FSL_TESTS_PASSED="1",
        TOTAL_FSL_TESTS="2",
    )

    assert result.returncode == 1
    assert "- Server Management: ✅" in result.stdout
    assert "- Basic Terminal Tests: 3/3 ✅" in result.stdout
    assert "- FSL Functionality Tests: 1/2 ❌" in result.stdout
    assert "- Server Cleanup: ✅" in result.stdout
    assert "Overall: 4/5 tests passed" in result.stdout
    assert "Some tests failed" in result.stdout


def test_generate_test_report_preserves_start_failure_without_secondary_failure():
    # Issues #1471 and #1623: when Start JupyterHub Server times out in
    # pending:spawn, Test Terminal and FSL Functionality is skipped.
    result = _run_report_step(
        START_SERVER_OUTCOME="failure",
        RUN_TESTS_OUTCOME="skipped",
        STOP_SERVER_OUTCOME="success",
    )

    assert result.returncode == 0, result.stderr
    assert "- Server Management: ❌ (failure)" in result.stdout
    assert "- Server Management: ✅" not in result.stdout
    assert "- Basic Terminal Tests: not completed (skipped)" in result.stdout
    assert "- FSL Functionality Tests: not completed (skipped)" in result.stdout
    assert "- Server Cleanup: ✅" in result.stdout
    assert "0/3" not in result.stdout
    assert "0/2" not in result.stdout
    assert "0/5" not in result.stdout
    assert "ALL TESTS PASSED!" not in result.stdout


def test_generate_test_report_preserves_earlier_setup_or_terminal_failure():
    pre_start = _run_report_step(
        START_SERVER_OUTCOME="skipped",
        RUN_TESTS_OUTCOME="skipped",
        STOP_SERVER_OUTCOME="success",
    )
    assert pre_start.returncode == 0, pre_start.stderr
    assert "- Server Management: ⏭️ (skipped)" in pre_start.stdout
    assert "- Basic Terminal Tests: not completed (skipped)" in pre_start.stdout
    assert "- FSL Functionality Tests: not completed (skipped)" in pre_start.stdout

    terminal_failure = _run_report_step(
        START_SERVER_OUTCOME="success",
        RUN_TESTS_OUTCOME="failure",
        STOP_SERVER_OUTCOME="success",
    )
    assert terminal_failure.returncode == 0, terminal_failure.stderr
    assert "- Server Management: ✅" in terminal_failure.stdout
    assert "- Basic Terminal Tests: not completed (failure)" in terminal_failure.stdout
    assert "- FSL Functionality Tests: not completed (failure)" in terminal_failure.stdout


def test_generate_test_report_handles_cleanup_failure_without_claiming_all_passed():
    result = _run_report_step(
        START_SERVER_OUTCOME="success",
        RUN_TESTS_OUTCOME="success",
        STOP_SERVER_OUTCOME="failure",
        BASIC_TESTS_PASSED="3",
        TOTAL_BASIC_TESTS="3",
        FSL_TESTS_PASSED="2",
        TOTAL_FSL_TESTS="2",
    )

    assert result.returncode == 0, result.stderr
    assert "- Server Cleanup: ❌ (failure)" in result.stdout
    assert "ALL TESTS PASSED!" not in result.stdout


@pytest.mark.parametrize(
    "env_overrides",
    [
        {
            "START_SERVER_OUTCOME": "success",
            "RUN_TESTS_OUTCOME": "success",
            "STOP_SERVER_OUTCOME": "success",
        },
        {
            "START_SERVER_OUTCOME": "success",
            "RUN_TESTS_OUTCOME": "success",
            "STOP_SERVER_OUTCOME": "success",
            "BASIC_TESTS_PASSED": "3",
            "TOTAL_BASIC_TESTS": "0",
            "FSL_TESTS_PASSED": "2",
            "TOTAL_FSL_TESTS": "2",
        },
        {
            "START_SERVER_OUTCOME": "success",
            "RUN_TESTS_OUTCOME": "success",
            "STOP_SERVER_OUTCOME": "success",
            "BASIC_TESTS_PASSED": "4",
            "TOTAL_BASIC_TESTS": "3",
            "FSL_TESTS_PASSED": "1",
            "TOTAL_FSL_TESTS": "2",
        },
        {},
    ],
)
def test_generate_test_report_fails_closed_on_missing_or_invalid_inputs(env_overrides):
    result = _run_report_step(**env_overrides)
    assert result.returncode == 1
    assert "ALL TESTS PASSED!" not in result.stdout
