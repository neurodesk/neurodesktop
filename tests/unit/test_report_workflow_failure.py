import json
import subprocess

import pytest

from testlib import load_source_module, repo_path


SCRIPT = repo_path(".github/scripts/report_workflow_failure.cjs")
WORKFLOW = repo_path(".github/workflows/report-workflow-failure.yml")

HARNESS = r"""
const fs = require('node:fs');
const { reportWorkflowFailure, WORKFLOWS } = require(process.argv[1]);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const issues = input.issues || [];
const comments = input.comments || [];
const calls = [];
let dispatchFailures = input.dispatchFailures || 0;
let markerFailures = input.markerFailures || 0;
let closeFailures = input.closeFailures || 0;
const attempts = new Map();
let current;
const bot = { login: 'github-actions[bot]' };
const rest = {
  actions: {
    listJobsForWorkflowRunAttempt() {},
    async getWorkflowRun(params) {
      calls.push({ type: 'attempt', ...params });
      const runs = [...attempts.values()].filter(run => run.id === params.run_id);
      return { data: runs.sort((a, b) => b.run_attempt - a.run_attempt)[0] };
    },
    async getWorkflowRunAttempt(params) {
      calls.push({ type: 'attempt', ...params });
      const run = attempts.get(`${params.run_id}/${params.attempt_number}`);
      if (!run) throw new Error('attempt unavailable');
      return { data: run };
    },
    async listWorkflowRuns(params) {
      calls.push({ type: 'history', ...params });
      if (input.historyError) throw new Error('history unavailable');
      const runs = input.history || [];
      return { data: { total_count: input.historyCount ?? runs.length, workflow_runs: runs } };
    },
    async downloadJobLogsForWorkflowRun(params) {
      calls.push({ type: 'log', ...params });
      if (current.logs?.[params.job_id] === null) throw new Error('log unavailable');
      return { data: current.logs?.[params.job_id] ?? input.logs?.[params.job_id] ?? '' };
    },
    async createWorkflowDispatch(params) {
      calls.push({ type: 'dispatch', ...params });
      if (dispatchFailures-- > 0) throw new Error('dispatch unavailable');
    },
  },
  repos: {
    async compareCommitsWithBasehead(params) {
      calls.push({ type: 'compare', ...params });
      const base = params.basehead.split('...')[0];
      return { data: { status: input.relations?.[base] || input.relation || 'diverged' } };
    },
  },
  pulls: { list() {} },
  issues: {
    listForRepo() {},
    listComments() {},
    async create(params) {
      calls.push({ type: 'issue', ...params });
      const issue = { number: issues.length + 100, state: 'open', user: bot, ...params };
      issues.push(issue);
      return { data: issue };
    },
    async update(params) {
      if (params.state === 'closed' && closeFailures-- > 0) throw new Error('close unavailable');
      calls.push({ type: 'update', ...params });
      Object.assign(issues.find(issue => issue.number === params.issue_number), params);
    },
    async createComment(params) {
      if (params.body.startsWith('<!-- neurodesktop-workflow-failure-dispatched:') && markerFailures-- > 0) {
        throw new Error('marker unavailable');
      }
      calls.push({ type: 'comment', ...params });
      const comment = { id: comments.length + 1, user: bot, ...params };
      comments.push(comment);
      return { data: comment };
    },
  },
};
const github = {
  rest,
  async paginate(method, params) {
    calls.push({ type: 'read', ...params });
    if (method === rest.actions.listJobsForWorkflowRunAttempt) {
      const run = attempts.get(`${params.run_id}/${params.attempt_number}`);
      return run?.jobs ?? input.jobs ?? [];
    }
    if (method === rest.pulls.list) return input.pulls || [];
    if (method === rest.issues.listForRepo) return issues;
    if (method === rest.issues.listComments) return comments.filter(c => c.issue_number === params.issue_number);
    throw new Error('Unexpected API method');
  },
};
(async () => {
  const results = [];
  const events = (input.runs || [{}]).map(override => ({
    id: 1234, run_attempt: 1, status: 'completed', conclusion: 'failure',
    workflow_id: 55, run_started_at: '2026-10-20T10:00:00Z', updated_at: '2026-10-20T10:10:00Z',
    name: 'Unit tests', repository: { full_name: 'NeuroDesk/neurodesktop' },
    event: 'push', head_branch: 'main', head_sha: 'a'.repeat(40),
    head_repository: { full_name: 'NeuroDesk/neurodesktop' }, pull_requests: [],
    ...override,
  }));
  for (const run of [...events, ...(input.history || [])]) attempts.set(`${run.id}/${run.run_attempt}`, run);
  for (const override of events) {
    current = override;
    attempts.set(`${override.id}/${override.run_attempt}`, override);
    const context = {
      repo: { owner: 'NeuroDesk', repo: 'neurodesktop' },
      serverUrl: 'https://github.com',
      payload: {
        repository: { default_branch: 'main' },
        workflow_run: {
          id: 1234, run_attempt: 1, status: 'completed', conclusion: 'failure',
          name: 'Unit tests', repository: { full_name: 'NeuroDesk/neurodesktop' },
          event: 'push', head_branch: 'main', head_sha: 'a'.repeat(40),
          head_repository: { full_name: 'NeuroDesk/neurodesktop' },
          pull_requests: [], ...override,
        },
      },
    };
    try {
      results.push(await reportWorkflowFailure({ github, context, core: { info() {} }, repairEnabled: override.repairEnabled ?? input.repairEnabled ?? true }));
    } catch (error) {
      results.push({ error: error.message });
    }
  }
  process.stdout.write(JSON.stringify({ issues, comments, calls, results, workflows: [...WORKFLOWS] }));
})();
"""


def run_reporter(**scenario):
    result = subprocess.run(
        ["node", "-e", HARNESS, str(SCRIPT)],
        input=json.dumps(scenario), text=True, capture_output=True, check=True,
    )
    output = json.loads(result.stdout)
    for call in output["calls"]:
        assert call["owner"] == "NeuroDesk"
        assert call["repo"] == "neurodesktop"
    return output


def calls_of(output, kind):
    return [call for call in output["calls"] if call["type"] == kind]


def marker_issue(number=42, user="github-actions[bot]", state="open"):
    return {
        "number": number, "state": state, "user": {"login": user},
        "body": "<!-- neurodesktop-workflow-failure: run=1234 -->\nFailure report",
    }


def marker_comment(kind, user="github-actions[bot]", issue=42):
    return {
        "issue_number": issue, "user": {"login": user},
        "body": f"<!-- neurodesktop-workflow-failure-{kind}: run=1234 attempt=1 -->\nDetails",
    }


@pytest.mark.parametrize("workflow", ["Unit tests", "Code quality"])
def test_completed_run_aggregates_matrix_failures_and_dispatches_default_branch(workflow):
    output = run_reporter(runs=[{"name": workflow}], jobs=[
        {"id": 1, "name": "amd64", "conclusion": "failure", "steps": [
            {"name": "pytest", "conclusion": "failure"},
            {"name": "checkout", "conclusion": "success"},
        ]},
        {"id": 2, "name": "arm64", "conclusion": "timed_out"},
        {"id": 3, "name": "lint", "conclusion": "success"},
    ])
    assert len(output["issues"]) == 1
    assert "Event: `push`; branch: `main`;" in output["issues"][0]["body"]
    comment = output["comments"][0]["body"]
    assert "2 failed or timed-out jobs" in comment
    assert "amd64" in comment and "arm64" in comment and "pytest" in comment
    assert "lint" not in comment and "checkout" not in comment
    assert "/actions/runs/1234/job/2" in comment
    dispatch = calls_of(output, "dispatch")[0]
    assert dispatch["workflow_id"] == "agentic-issue.yml"
    assert dispatch["ref"] == "main"
    assert dispatch["inputs"] == {"issue-number": "100"}
    assert any(call.get("attempt_number") == 1 for call in output["calls"])


@pytest.mark.parametrize("successful_jobs", [[], [
    {"id": 9, "name": "setup", "conclusion": "success", "steps": [
        {"name": "Prepare runner", "conclusion": "success"},
    ]},
]])
def test_cancelled_jobs_without_steps_are_reported_without_guessing_cause(successful_jobs):
    output = run_reporter(jobs=successful_jobs + [
        {"id": 7, "name": "Check for spelling errors", "conclusion": "cancelled", "steps": []},
        {"id": 8, "name": "lint", "conclusion": "skipped", "steps": []},
    ])
    body = output["issues"][0]["body"]
    assert "Cancelled jobs have no recorded steps" in body
    assert "did not assign a runner" not in body
    assert "No job started" not in body
    comment = output["comments"][0]["body"]
    assert "no job failed; 1 cancelled jobs" in comment
    assert "/actions/runs/1234/job/7): `cancelled`; no steps recorded" in comment
    assert "lint" not in comment
    assert not calls_of(output, "dispatch")
    assert output["results"][0]["dispatched"] is False


def test_cancelled_job_that_ran_steps_still_dispatches_repair():
    output = run_reporter(jobs=[
        {"id": 7, "name": "pytest", "conclusion": "cancelled", "steps": [
            {"name": "checkout", "conclusion": "success"},
            {"name": "Run unit tests", "conclusion": "cancelled"},
        ]},
    ])
    assert "did not assign a runner" not in output["issues"][0]["body"]
    comment = output["comments"][0]["body"]
    assert "/actions/runs/1234/job/7): `cancelled`\n" in comment + "\n"
    assert "never started" not in comment
    assert len(calls_of(output, "dispatch")) == 1


def test_cancelled_siblings_are_omitted_when_a_job_failed():
    output = run_reporter(jobs=[
        {"id": 1, "name": "amd64", "conclusion": "failure", "steps": []},
        {"id": 2, "name": "arm64", "conclusion": "cancelled", "steps": []},
    ])
    comment = output["comments"][0]["body"]
    assert "1 failed or timed-out jobs" in comment
    assert "arm64" not in comment and "never started" not in comment
    assert len(calls_of(output, "dispatch")) == 1


@pytest.mark.parametrize("override", [
    {"event": "pull_request", "head_branch": "user-branch", "pull_requests": [{"number": 23}]},
    {"event": "pull_request", "head_branch": "user-branch", "conclusion": "success", "pull_requests": [{"number": 23}]},
    {"event": "pull_request", "head_branch": "main", "pull_requests": [{"number": 23}]},
    {"event": "pull_request_target", "head_branch": "main", "pull_requests": [{"number": 23}]},
    {"event": "push", "head_branch": "user-branch"},
    {"event": "workflow_dispatch", "head_branch": "user-branch"},
    {"event": "pull_request", "head_branch": "user-branch", "head_repository": {"full_name": "contributor/neurodesktop"}},
    {"event": "pull_request", "head_branch": "main", "head_repository": {"full_name": "contributor/neurodesktop"}},
    {"event": "push", "head_branch": "main", "head_repository": {"full_name": "contributor/neurodesktop"}},
    {"event": "push", "head_branch": "main", "head_repository": None},
])
def test_pull_request_feature_branch_and_fork_runs_are_skipped_without_api_calls(override):
    output = run_reporter(runs=[override])

    assert output["results"] == [{"skipped": True}]
    assert not output["issues"]
    assert not output["comments"]
    assert not output["calls"]


@pytest.mark.parametrize(("name", "event", "expected_dispatch"), [
    ("PR image acceptance", "workflow_dispatch", 1),
    ("Agentic issue repair", "issues", 0),
    ("Agentic PR review", "issue_comment", 0),
])
def test_default_branch_dispatch_and_operational_events_still_report(name, event, expected_dispatch):
    output = run_reporter(runs=[{"name": name, "event": event, "head_branch": "main"}])

    assert len(output["issues"]) == 1
    assert len(calls_of(output, "dispatch")) == expected_dispatch


def test_malicious_job_name_cannot_change_its_report_link():
    output = run_reporter(jobs=[{
        "id": 99,
        "name": "job](https://attacker.invalid)\\[",
        "conclusion": "failure",
    }])
    comment = output["comments"][0]["body"]
    trusted_url = "https://github.com/NeuroDesk/neurodesktop/actions/runs/1234/job/99"
    assert f"]({trusted_url})" in comment
    assert "](https://attacker.invalid)" not in comment
    assert "job\\]\\(https://attacker.invalid\\)\\\\\\[" in comment


def test_duplicate_delivery_reuses_issue_comment_and_successful_dispatch():
    output = run_reporter(runs=[{}, {}])
    assert len(output["issues"]) == 1
    assert len(output["comments"]) == 2
    assert len(calls_of(output, "dispatch")) == 1
    assert output["results"][1]["dispatched"] is False


def test_failed_dispatch_remains_retryable_without_duplicate_evidence():
    output = run_reporter(runs=[{}, {}], dispatchFailures=1)
    assert output["results"][0] == {"error": "dispatch unavailable"}
    assert output["results"][1]["dispatched"] is True
    assert len(calls_of(output, "dispatch")) == 2
    assert len(output["issues"]) == 1
    assert len(output["comments"]) == 2
    assert [call["type"] for call in output["calls"] if call["type"] in {"issue", "comment", "update", "dispatch"}] == [
        "issue", "comment", "dispatch", "dispatch", "comment",
    ]


def test_crash_after_dispatch_allows_at_least_once_redelivery():
    output = run_reporter(runs=[{}, {}], markerFailures=1)
    assert output["results"][0] == {"error": "marker unavailable"}
    assert output["results"][1]["dispatched"] is True
    assert len(calls_of(output, "dispatch")) == 2
    assert len(output["issues"]) == 1


def test_rerun_attempt_gets_new_evidence_and_dispatch_on_existing_issue():
    output = run_reporter(runs=[{}, {"run_attempt": 2}])
    assert len(output["issues"]) == 1
    assert len(output["comments"]) == 4
    assert len(calls_of(output, "dispatch")) == 2
    assert "attempt=2" in output["comments"][2]["body"]


@pytest.mark.parametrize("name", ["Agentic issue repair", "Agentic maintenance", "Agentic PR review"])
def test_agent_failures_report_operational_issue_without_recursive_dispatch(name):
    output = run_reporter(runs=[{"name": name}, {"name": name}])
    assert not calls_of(output, "dispatch")
    assert output["issues"][0]["labels"] == ["agentic-operations"]
    assert "<!-- neurodesktop-agentic-operations -->" in output["issues"][0]["body"]
    assert len(output["comments"]) == 1


@pytest.mark.parametrize("override", [
    {"status": "in_progress"},
    {"conclusion": "cancelled"}, {"name": "Report workflow failure"},
    {"name": "Unrecognized workflow"}, {"name": "Self-hosted Runner Test"},
])
def test_non_failures_and_unlisted_workflows_do_nothing(override):
    output = run_reporter(runs=[override])
    assert output["results"] == [{"skipped": True}]
    assert not output["calls"]


@pytest.mark.parametrize("override", [
    {"id": "1234"}, {"run_attempt": -1},
    {"repository": {"full_name": "attacker/another-repository"}},
])
def test_invalid_run_identity_fails_before_any_api_access(override):
    output = run_reporter(runs=[override])
    assert "error" in output["results"][0]
    assert not output["calls"]


def test_untrusted_issue_and_comment_markers_cannot_suppress_reporting():
    output = run_reporter(
        issues=[marker_issue(user="contributor")],
        comments=[marker_comment("dispatched", user="contributor", issue=101)],
    )
    assert len(output["issues"]) == 2
    assert output["results"][0]["issue"] == 101
    assert len(calls_of(output, "dispatch")) == 1


def test_untrusted_comment_on_authoritative_issue_cannot_suppress_dispatch():
    output = run_reporter(
        issues=[marker_issue()],
        comments=[marker_comment("dispatched", user="contributor")],
    )
    assert len(output["issues"]) == 1
    assert len(calls_of(output, "dispatch")) == 1


def test_manually_closed_legacy_issue_is_not_reopened_or_treated_as_recovery():
    output = run_reporter(issues=[marker_issue(state="closed")])
    assert len(output["issues"]) == 1
    assert output["issues"][0]["state"] == "closed"
    assert not calls_of(output, "dispatch")


def test_disabled_repair_records_evidence_without_consuming_dispatch_marker():
    output = run_reporter(repairEnabled=False)
    assert len(output["issues"]) == 1
    assert calls_of(output, "comment")
    assert not calls_of(output, "dispatch")
    assert not any("failure-dispatched:" in c["body"] for c in output["comments"])
    retried = run_reporter(runs=[{"repairEnabled": False}, {"repairEnabled": True}])
    assert len(retried["issues"]) == 1
    assert len(calls_of(retried, "dispatch")) == 1


def test_fork_failure_cannot_create_issue_or_bypass_admission():
    output = run_reporter(runs=[{"head_repository": {"full_name": "outsider/neurodesktop"}}])
    assert output["results"] == [{"skipped": True}]
    assert not output["issues"]
    assert not output["calls"]


def test_workflow_subscribes_to_script_catalog_and_uses_trusted_checkout():
    workflow = WORKFLOW.read_text()
    catalog = run_reporter(runs=[])['workflows']
    subscription = workflow.split("    workflows:\n", 1)[1].split("    types:", 1)[0]
    assert {line.strip()[2:] for line in subscription.splitlines() if line.strip()} == set(catalog)
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "group: failure-report-${{ github.event.workflow_run.workflow_id }}" in workflow
    assert "queue: max" in workflow
    assert '["failure", "timed_out", "success"]' in workflow
    assert '!contains(fromJSON(\'["pull_request", "pull_request_target"]\'), github.event.workflow_run.event)' in workflow
    assert "github.event.workflow_run.head_branch == github.event.repository.default_branch" in workflow
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in workflow
    assert "pull-requests: read" in workflow
    assert "head_sha" not in workflow
    assert "download-artifact" not in workflow


def incident_run(number=1234, hour=10, *, conclusion="failure", **changes):
    start = f"2026-10-20T{hour:02d}:00:00Z"
    end = f"2026-10-20T{hour:02d}:10:00Z"
    jobs = [{
        "id": number * 10 + index, "name": name, "conclusion": conclusion,
        "status": "completed", "started_at": start, "completed_at": end,
        "steps": [{"name": "Check", "conclusion": conclusion}],
    } for index, name in enumerate(["scan (amd64)", "scan (arm64)", "runtime (arm64)"])]
    run = {
        "id": number, "workflow_id": 55, "run_attempt": 1, "status": "completed",
        "name": "Unit tests", "repository": {"full_name": "NeuroDesk/neurodesktop"},
        "head_repository": {"full_name": "NeuroDesk/neurodesktop"},
        "event": "push", "head_branch": "main", "head_sha": "a" * 40, "pull_requests": [],
        "conclusion": conclusion, "run_started_at": start, "updated_at": end, "jobs": jobs,
        "logs": {str(job["id"]): "CVE-2026-1111 libthing 1.0 HIGH fixed 1.1\n" if index < 2 else
                 "FAILED test_guac_vnc_tunnel[relative-xdg] - AssertionError: Guacamole protocol error\n"
                 for index, job in enumerate(jobs)},
    }
    run.update(changes)
    return run


def test_equivalent_failures_share_one_unresolved_incident_and_keep_all_occurrences():
    output = run_reporter(runs=[incident_run(), incident_run(1235, 11)])
    assert len(output["issues"]) == 1
    comments = "\n".join(comment["body"] for comment in output["comments"])
    assert "run=1234 attempt=1" in comments and "run=1235 attempt=1" in comments
    assert "/runs/1235/attempts/1" in comments


@pytest.mark.parametrize("change", [
    {"head_sha": "b" * 40}, {"workflow_id": 56}, {"workflow_id": None},
])
def test_failure_scope_and_revision_isolation(change):
    output = run_reporter(runs=[incident_run(), incident_run(1235, 11, **change)])
    assert len(output["issues"]) == 2


@pytest.mark.parametrize("change", [
    {"head_branch": "other"},
    {"event": "pull_request", "pull_requests": [{"number": 2}]},
    {"head_repository": {"full_name": "fork/neurodesktop"}},
])
def test_non_default_branch_or_pr_runs_never_join_or_open_incidents(change):
    output = run_reporter(runs=[incident_run(), incident_run(1235, 11, **change)])
    assert len(output["issues"]) == 1
    assert output["results"][1] == {"skipped": True}


@pytest.mark.parametrize("diagnosis", ["CVE-2026-2222 libthing 1.0 HIGH fixed 1.2", "", None])
def test_changed_or_unavailable_diagnosis_does_not_group_same_steps(diagnosis):
    later = incident_run(1235, 11)
    later["logs"]["12350"] = diagnosis
    output = run_reporter(runs=[incident_run(), later])
    assert len(output["issues"]) == 2


def test_success_with_complete_coverage_closes_and_new_failure_is_a_new_episode():
    output = run_reporter(runs=[
        incident_run(), incident_run(1235, 11, conclusion="success"),
        incident_run(1236, 12), incident_run(),
    ])
    assert [issue["state"] for issue in output["issues"]] == ["closed", "open"]
    assert output["results"][3]["issue"] == output["issues"][0]["number"]
    assert len(calls_of(output, "dispatch")) == 2


@pytest.mark.parametrize("problem", ["missing", "cancelled", "skipped", "step", "duplicate", "older", "sha", "scope", "feature-branch", "attempt"])
def test_success_without_complete_authoritative_coverage_keeps_issue_open(problem):
    green = incident_run(1235, 11, conclusion="success")
    if problem == "missing":
        green["jobs"].pop()
    elif problem in {"cancelled", "skipped"}:
        green["jobs"][-1]["conclusion"] = problem
    elif problem == "step":
        green["jobs"][-1]["steps"] = []
    elif problem == "duplicate":
        green["jobs"].append(green["jobs"][-1])
    elif problem == "older":
        green["run_started_at"] = "2026-10-20T09:00:00Z"
    elif problem == "sha":
        green["head_sha"] = "b" * 40
    elif problem == "scope":
        green["workflow_id"] = 56
    elif problem == "feature-branch":
        green["head_branch"] = "other"
    else:
        green["run_attempt"] = 0
    output = run_reporter(runs=[incident_run(), green])
    assert output["issues"][0]["state"] == "open"


def test_descendant_success_and_retry_after_failed_close_finish_recovery():
    green = incident_run(1235, 11, conclusion="success", head_sha="b" * 40)
    output = run_reporter(runs=[incident_run(), green, green], relation="ahead", closeFailures=1)
    assert output["results"][1] == {"error": "close unavailable"}
    assert output["issues"][0]["state"] == "closed"
    assert len([c for c in output["comments"] if "workflow-recovery:" in c["body"]]) == 1


def test_success_before_failure_delivery_is_reconciled_from_targeted_history():
    green = incident_run(1235, 11, conclusion="success")
    output = run_reporter(runs=[green, incident_run()], history=[green])
    assert output["issues"][0]["state"] == "closed"
    assert not calls_of(output, "dispatch")
    assert len(calls_of(output, "history")) <= 2


def test_delayed_green_separates_recurrence_before_attaching_later_failure():
    green = incident_run(1235, 11, conclusion="success")
    output = run_reporter(runs=[incident_run(), incident_run(1236, 12)], history=[green])
    assert [issue["state"] for issue in output["issues"]] == ["closed", "open"]


@pytest.mark.parametrize("history", [{"historyError": True}, {"historyCount": 101}])
def test_incomplete_history_fails_closed_with_explicit_notice(history):
    green = incident_run(1235, 11, conclusion="success")
    output = run_reporter(runs=[incident_run()], history=[green], **history)
    assert output["issues"][0]["state"] == "open"
    assert "incomplete" in json.dumps(output).lower()


@pytest.mark.parametrize("spoof", [None, "human", "fork", "quoted", "old"])
def test_only_owned_canonical_pr_suppresses_repair_after_recording_occurrence(spoof):
    pr = {
        "number": 500, "state": "open", "user": {"login": "github-actions[bot]"},
        "head": {"repo": {"full_name": "NeuroDesk/neurodesktop"}},
        "body": "<!-- neurodesktop-agentic:issue:100 -->\nExisting proposal",
    }
    if spoof == "human":
        pr["user"]["login"] = "maintainer"
    elif spoof == "fork":
        pr["head"]["repo"]["full_name"] = "fork/neurodesktop"
    elif spoof == "quoted":
        pr["body"] = "Quoted:\n" + pr["body"]
    elif spoof == "old":
        pr["body"] = "<!-- neurodesktop-agentic:issue:99 -->"
    output = run_reporter(runs=[incident_run(), incident_run(1235, 11)], pulls=[pr])
    assert len(output["issues"]) == 1
    assert any("run=1235 attempt=1" in c["body"] for c in output["comments"])
    assert len(calls_of(output, "dispatch")) == (0 if spoof is None else 2)


@pytest.mark.parametrize("binding", ["current", "stale", "malformed", "version"])
def test_explicit_pr_binding_must_match_current_episode(binding):
    first = run_reporter(runs=[incident_run()], repairEnabled=False)
    episode = json.loads(first["issues"][0]["body"].splitlines()[1].removeprefix("<!-- neurodesktop-incident:v1 ").removesuffix(" -->"))
    value = {"key": episode["key"], "origin": episode["origin"]}
    if binding == "stale":
        value["origin"] = {"runId": 999, "attempt": 1}
    record = json.dumps(value) if binding != "malformed" else "{invalid"
    version = "v2" if binding == "version" else "v1"
    pr = {
        "number": 500, "state": "open", "user": {"login": "github-actions[bot]"},
        "head": {"repo": {"full_name": "NeuroDesk/neurodesktop"}},
        "body": "<!-- neurodesktop-agentic:issue:100 -->\n"
                f"<!-- neurodesktop-incident-binding:{version} {record} -->",
    }
    output = run_reporter(issues=first["issues"], comments=first["comments"],
                          runs=[incident_run(1235, 11)], pulls=[pr])
    assert len(output["issues"]) == 1
    assert any("run=1235 attempt=1" in c["body"] for c in output["comments"])
    assert len(calls_of(output, "dispatch")) == (0 if binding == "current" else 1)


def test_legacy_exact_run_is_adopted_only_with_matching_authoritative_attempt():
    output = run_reporter(issues=[marker_issue()], runs=[incident_run(), incident_run(1235, 11)])
    assert len(output["issues"]) == 1
    assert output["issues"][0]["number"] == 42
    assert "neurodesktop-incident:v1" in output["issues"][0]["body"]


def test_successful_exact_attempt_retry_closes_failure():
    output = run_reporter(runs=[incident_run(), incident_run(hour=11, run_attempt=2, conclusion="success")])
    assert output["issues"][0]["state"] == "closed"


def test_incomplete_history_can_be_reconsidered_on_failure_redelivery():
    first = run_reporter(runs=[incident_run()], historyError=True)
    green = incident_run(1235, 11, conclusion="success")
    output = run_reporter(issues=first["issues"], comments=first["comments"], runs=[incident_run()], history=[green])
    assert output["issues"][0]["state"] == "closed"
    assert not calls_of(output, "dispatch")


@pytest.mark.parametrize("newer_first", [True, False])
@pytest.mark.parametrize("closed", [False, True])
def test_legacy_attempt_owner_precedes_equivalent_newer_episode(newer_first, closed):
    original = marker_issue(state="closed" if closed else "open")
    receipts = [marker_comment("attempt"), marker_comment("dispatched")]
    pr = {
        "number": 500, "state": "open", "user": {"login": "github-actions[bot]"},
        "head": {"repo": {"full_name": "NeuroDesk/neurodesktop"}},
        "body": "<!-- neurodesktop-agentic:issue:42 -->\nExisting proposal",
    }
    older, newer = incident_run(), incident_run(1235, 11)
    runs = [newer, older] if newer_first else [older, newer]
    output = run_reporter(issues=[original], comments=receipts, pulls=[pr], runs=runs + [older])
    assert output["results"][1 if newer_first else 0]["issue"] == 42
    assert output["results"][-1]["issue"] == 42
    assert output["results"][-1]["dispatched"] is False
    for kind in ("attempt", "dispatched"):
        marker = f"<!-- neurodesktop-workflow-failure-{kind}: run=1234 attempt=1 -->"
        owners = [c["issue_number"] for c in output["comments"] if c["body"].splitlines()[0] == marker]
        assert owners == [42]
    assert not any(c["inputs"]["issue-number"] == "42" for c in calls_of(output, "dispatch"))
    assert output["issues"][0]["state"] == ("closed" if closed else "open")


def test_missing_scope_never_groups_two_runs_or_authorizes_recovery():
    output = run_reporter(runs=[
        incident_run(workflow_id=None), incident_run(1235, 11, workflow_id=None),
        incident_run(1236, 12, conclusion="success", workflow_id=None),
    ])
    assert [issue["state"] for issue in output["issues"]] == ["open", "open"]


def test_quoted_or_user_episode_cannot_authorize_recovery():
    first = run_reporter(runs=[incident_run()])
    issue = first["issues"][0]
    for altered in [{**issue, "body": "Quotation\n" + issue["body"]},
                    {**issue, "user": {"login": "maintainer"}}]:
        output = run_reporter(issues=[altered], runs=[incident_run(1235, 11, conclusion="success")])
        assert output["issues"][0]["state"] == "open"


def test_complete_trivy_diagnosis_ignores_successful_setup_and_candidate_tags():
    diagnosis = repo_path("tests/fixtures/workflow-failures/trivy-arm64.log").read_text()
    first = incident_run(39641150130)
    first["jobs"] = first["jobs"][:1]
    first["logs"] = {str(first["jobs"][0]["id"]): "Worker ID: first\nPull image sha256:111\n" + diagnosis}
    later = incident_run(39820073728, 11)
    later["jobs"] = later["jobs"][:1]
    later["logs"] = {str(later["jobs"][0]["id"]): "Worker ID: second\nPull image sha256:222\n" + diagnosis.replace("39641150130", "39820073728")}
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 1


@pytest.mark.parametrize("change", [
    ("CVE-2026-98571", "CVE-2026-11111"), ("2026.10.19", "2026.10.20"),
    ("0.13.1", "0.13.2"), ("Total: 4", "Total: 5"),
    ("##[error]Process completed with exit code 1.", ""),
])
def test_trivy_diagnosis_changes_and_incomplete_reports_never_group(change):
    diagnosis = repo_path("tests/fixtures/workflow-failures/trivy-arm64.log").read_text()
    first = incident_run(39641150130)
    first["jobs"] = first["jobs"][:1]
    first["logs"] = {str(first["jobs"][0]["id"]): diagnosis}
    later = incident_run(39820073728, 11)
    later["jobs"] = later["jobs"][:1]
    later["logs"] = {str(later["jobs"][0]["id"]): diagnosis.replace("39641150130", "39820073728").replace(*change)}
    assert len(run_reporter(runs=[first, later])["issues"]) == 2


@pytest.mark.parametrize("image,change,issues", [
    ("neurodesktop-kasm:1.19.0-2026122{}.{}", ("", ""), 1),
    ("neurodesktop-kasm:1.19.0-2026122{}.{}", ("CVE-2026-98571", "CVE-2026-11111"), 2),
    ("neurodesktop:1.19.0-2026122{}.{}", ("", ""), 2),
])
def test_kasm_release_tag_does_not_identify_a_scan_failure(image, change, issues):
    diagnosis = repo_path("tests/fixtures/workflow-failures/trivy-arm64.log").read_text()
    runs = [incident_run(), incident_run(1235, 11)]
    for number, run in enumerate(runs, start=5):
        report = diagnosis.replace("neurodesktop-test:run-39641150130-1-arm64", image.format(number, number + 3))
        run["logs"] = dict.fromkeys(run["logs"], report.replace(*change) if run is runs[1] else report)
    output = run_reporter(runs=runs)
    assert len(output["issues"]) == issues
    assert all("opaque:" not in issue["body"] for issue in output["issues"])


@pytest.mark.parametrize("message,issues", [
    ("ERROR: disk is full", 1),
    ("ERROR: failed with exit code 1 in process b", 1),
    ("ERROR: process a failed with exit code 1", 2),
    ("ERROR: process a\rprocess b failed with exit code 1", 2),
])
def test_exit_code_of_a_wrapped_process_is_not_a_diagnosis(message, issues):
    runs = [incident_run(), incident_run(1235, 11)]
    for run in runs:
        run["logs"] = dict.fromkeys(run["logs"], message)
    assert len(run_reporter(runs=runs)["issues"]) == issues


@pytest.mark.parametrize("tail,issues", [("", 1), ("\npublish: error {}\n", 2)])
def test_pytest_report_with_failed_subtests_and_teardown_errors_groups_repeats(tail, issues):
    report = (
        "===== ERRORS =====\n_____ ERROR at teardown of test_both _____\nE   RuntimeError: teardown\n"
        "===== FAILURES =====\n_____ test_sub [i=1] _____\nE   assert 1 != 1\n"
        "===== short test summary info =====\nSUBFAILED(i=1) test_x.py::test_sub - assert 1 != 1\n"
        "FAILED test_x.py::test_sub - contains 1 failed subtest\nFAILED test_x.py::test_both - assert 0\n"
        "ERROR test_x.py::test_both - RuntimeError: teardown\n"
        "===== 3 failed, 1 passed, 1 error, 2 subtests passed in 0.06s =====\n"
    )
    runs = [incident_run(), incident_run(1235, 11)]
    for run in runs:
        run["logs"] = dict.fromkeys(run["logs"], report + tail.format(run["id"]))
    assert len(run_reporter(runs=runs)["issues"]) == issues


def test_trivy_diagnosis_compares_an_error_that_quotes_the_exit_line():
    diagnosis = repo_path("tests/fixtures/workflow-failures/trivy-arm64.log").read_text()
    runs = [incident_run(), incident_run(1235, 11)]
    for run in runs:
        run["logs"] = dict.fromkeys(run["logs"], f"##[error]Upload {run['id']}: Process completed with exit code 2.\n{diagnosis}")
    output = run_reporter(runs=runs)
    assert len(output["issues"]) == 2
    assert all("opaque:" not in issue["body"] for issue in output["issues"])


@pytest.mark.parametrize("line,code,issues", [
    ("  - Version {} of Trivy is now available, current version is 0.70.0", 1, 1),
    ("  - Version {} of Trivy is now available, current version is 0.70.0", 126, 2),
    ("publish: error {}", 1, 2),
])
def test_only_a_version_notice_and_exit_code_1_can_follow_a_trivy_report(line, code, issues):
    diagnosis = repo_path("tests/fixtures/workflow-failures/trivy-arm64.log").read_text()
    runs = [incident_run(), incident_run(1235, 11)]
    for run in runs:
        notice = f"\n📣 Notices:\n{line.format(run['id'])}\n##[error]Process completed with exit code {code}."
        run["logs"] = dict.fromkeys(run["logs"], diagnosis.replace(EXIT, notice))
    assert len(run_reporter(runs=runs)["issues"]) == issues


@pytest.mark.parametrize("same_error", [True, False])
def test_pytest_failure_sections_keep_assertions_and_ignore_setup(same_error):
    section = (
        "================ FAILURES ================\n"
        "________________ test_guac ________________\n"
        "E AssertionError: Guacamole protocol error\n"
        "================ short test summary info ================\n"
        "FAILED test_guac - AssertionError: Guacamole protocol error\n"
        "================ 1 failed in 1.00s ================\n"
    )
    first, later = incident_run(), incident_run(1235, 11)
    first["logs"]["12342"] = "Worker ID: one\n" + section
    later["logs"]["12352"] = "Worker ID: two\n" + section.replace("1.00s", "2.00s")
    if not same_error:
        later["logs"]["12352"] = later["logs"]["12352"].replace("Guacamole protocol error", "Connection refused")
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == (1 if same_error else 2)


def _stamped(clock, *lines):
    return "".join(f"2026-10-20T{clock}Z {line}\n" for line in lines)


BUILD_HEADER = "##[group]Run docker/build-push-action@v6"
SCAN_HEADER = "##[group]Run aquasecurity/trivy-action@v0"
SLURM_HEADER = '##[group]Run exec bash scripts/verify_slurm_image.sh "$IMAGE_REF"'
CLEANUP_HEADER = '##[group]Run docker image rm "$IMAGE_REF"'
EXIT = "##[error]Process completed with exit code 1."
BUSY = "10:05:00.1000000"
CLOSING = _stamped("10:05:02.0000000", "Post job cleanup.", "Cleaning up orphan processes")


def _pytest_failure(error, duration="0.12s"):
    return [
        "=================== FAILURES ===================", "_________ test_login_environments _________",
        f"E   {error}", "=========== short test summary info ============",
        "FAILED test_slurm_multiuser.py::test_login_environments", f"============== 1 failed in {duration} ==============",
    ]


def _swap(old, new):
    def edit(log):
        assert old in log
        return log.replace(old, new)
    return edit


def _insert(header, *lines):
    return _swap(f"{header}\n", f"{header}\n{_stamped(BUSY, *lines)}")


def _image_check_run(number, hour, edits=()):
    """A Slurm image check in a log over 1 MiB that shares one second with the steps around it."""
    log = "".join([
        _stamped("10:00:05.1000000", BUILD_HEADER, *["#33 84.57 Unpacking a package of the image build"] * 30_000),
        _stamped(BUSY, SCAN_HEADER, "##[start-action display=Run Trivy;id=trivy]", "##[group]Run entrypoint.sh",
                 "Report Summary", "", "│ candidate (ubuntu 26.04) │ ubuntu │ 0 │ - │", "##[end-action id=trivy;outcome=success]"),
        _stamped(BUSY, SLURM_HEADER, "shell: /usr/bin/bash -e {0}", "##[endgroup]", *_pytest_failure(
            "CalledProcessError: Command 'sacctmgr delete user name=ndenv8608ab958d17' returned non-zero exit status 1.",
            f"{hour}.39s"), EXIT),
        _stamped(BUSY, CLEANUP_HEADER, "##[endgroup]"), CLOSING,
    ])
    for edit in edits:
        log = edit(log)
    run = incident_run(number, hour, name="PR image acceptance")
    run["jobs"] = run["jobs"][:1]
    run["jobs"][0].update(name="Installed image (arm64)", steps=[
        {"name": name, "conclusion": conclusion, "started_at": f"2026-10-20T{start}Z", "completed_at": f"2026-10-20T{end}Z"}
        for name, conclusion, start, end in [
            ("Set up job", "success", "10:00:00", "10:00:05"),
            ("Build local candidate", "success", "10:00:05", "10:05:00"),
            ("Scan local candidate", "success", "10:05:00", "10:05:00"),
            ("Set up Docker Buildx", "skipped", "10:05:00", "10:05:00"),
            ("Validate Slurm under default Docker permissions", "failure", "10:05:00", "10:05:00"),
            ("Remove candidate", "failure" if EXIT in log.partition(CLEANUP_HEADER)[2] else "success", "10:05:00", "10:05:00"),
        ]
    ])
    run["logs"] = {str(run["jobs"][0]["id"]): log}
    return run


def _before_exit(*lines):
    return _swap(_stamped(BUSY, EXIT), _stamped(BUSY, *lines, EXIT))


CONTAINER_LOG = "##[group]Image test container log tail"


@pytest.mark.parametrize("first,later", [
    ([], []),
    ([_before_exit(CONTAINER_LOG, "Server start", "##[endgroup]")], [_before_exit(CONTAINER_LOG, "Slow start", "##[endgroup]")]),
], ids=["report", "container-log"])
def test_large_image_check_log_groups_repeats_of_the_failed_step(first, later):
    first = _image_check_run(1234, 10, first)
    assert len(first["logs"]["12340"]) > 1024 * 1024
    output = run_reporter(runs=[first, _image_check_run(1235, 11, [_swap("ndenv8608ab958d17", "ndenv0123456789ab"), *later])])
    assert len(output["issues"]) == 1
    assert "opaque:" not in output["issues"][0]["body"]


OTHER_ERROR = _swap("returned non-zero exit status 1", "timed out after 90 seconds")
# GitHub puts a byte order mark into large logs, here before the line with the error.
BYTE_ORDER_MARK = _swap(f"2026-10-20T{BUSY}Z E   ", f"\ufeff2026-10-20T{BUSY}Z E   ")


COMPOSITE_STEP = _insert(
    SLURM_HEADER, "##[start-action display=Clean up;id=x]", "##[debug]Starting: Clean up",
    "##[group]Run rm -f report", "##[end-action id=x;outcome=success;conclusion=success]")


def _failing_cleanup(error):
    return _insert(CLEANUP_HEADER, *_pytest_failure(error), EXIT)


@pytest.mark.parametrize("first,later", [
    ([], [OTHER_ERROR]),
    ([], [_swap("ndenv8608ab958d17", "jovyan")]),
    ([], [_swap(EXIT, "##[error]Process completed with exit code 2.")]),
    ([BYTE_ORDER_MARK], [BYTE_ORDER_MARK, OTHER_ERROR]),
    ([COMPOSITE_STEP], [COMPOSITE_STEP, OTHER_ERROR]),
    ([_failing_cleanup("alpha")], [_failing_cleanup("beta")]),
], ids=["error", "user", "exit-code", "byte-order-mark", "composite-step", "next-step-fails-too"])
def test_large_image_check_log_keeps_different_failures_apart(first, later):
    output = run_reporter(runs=[_image_check_run(1234, 10, first), _image_check_run(1235, 11, later)])
    assert len(output["issues"]) == 2
    assert all("opaque:" not in issue["body"] for issue in output["issues"])


PASSES, IGNORED, FAILS = (f"outcome={outcome};conclusion={conclusion}" for outcome, conclusion in [
    ("success", "success"), ("failure", "success"), ("failure", "failure")])


@pytest.mark.parametrize("build,scan,action,publish,issues", [
    (PASSES, FAILS, FAILS, PASSES, 1), (IGNORED, FAILS, FAILS, IGNORED, 1),
    (FAILS, FAILS, FAILS, PASSES, 2), (PASSES, FAILS, FAILS, FAILS, 2), (PASSES, IGNORED, PASSES, FAILS, 2),
    (PASSES, IGNORED, FAILS, PASSES, 2), (PASSES, FAILS, IGNORED, PASSES, 2),
], ids=["scan", "others-ignored", "build-too", "publish-too", "publish", "scan-ignored", "scan-action-ignored"])
def test_scan_in_a_composite_action_is_diagnosed_only_if_nothing_else_failed_the_step(build, scan, action, publish, issues):
    fixture = repo_path("tests/fixtures/workflow-failures/trivy-arm64.log").read_text()
    report = [line.partition(" ")[2] for line in fixture.splitlines()]

    def run(number, hour):
        step = _stamped(BUSY, SLURM_HEADER, "##[start-action display=Build;id=a]", f"build: error {number}", EXIT, f"##[end-action id=a;{build}]",
                        "##[start-action display=Trivy;id=b]", "##[start-action display=Scan;id=b.1]", *report,
                        f"##[end-action id=b.1;{scan}]", f"##[end-action id=b;{action}]",
                        "##[start-action display=Publish;id=c]", f"publish: error {number}", f"##[end-action id=c;{publish}]")
        return _image_check_run(number, hour, [
            lambda log: log.split(f"2026-10-20T{BUSY}Z {SLURM_HEADER}")[0] + step + _stamped(BUSY, CLEANUP_HEADER) + CLOSING])
    output = run_reporter(runs=[run(1234, 10), run(1235, 11)])
    assert len(output["issues"]) == issues


def _closed_scan(end_marker):
    """After this marker the scan's own commands look like the steps that are missing at the end of the log."""
    return [_insert(
        "##[group]Run entrypoint.sh", end_marker, "##[group]Run pytest", *_pytest_failure("alpha"), EXIT,
        "##[group]Run report", "##[start-action display=Report;id=report]", "##[end-action id=report;outcome=success]",
    ), lambda log: log.split("Report Summary")[0] + "\n" + CLOSING]


UNCLEAR_LOGS = {
    "oversized": [_insert(BUILD_HEADER, "#" * 16 * 1024 * 1024)],
    "no-exit": [_swap(EXIT, "The runner stopped"), _failing_cleanup("alpha")],
    "cut-off": [_failing_cleanup("alpha"), _swap(CLOSING, "")],
    "exit-only-in-report": [_swap(_stamped(BUSY, EXIT), ""), _insert("=================== FAILURES ===================", EXIT)],
    "late-exit": [_swap(f"2026-10-20T{BUSY}Z {EXIT}", f"2026-10-20T10:05:02.0000000Z {EXIT}")],
    "line-without-time": [_swap(f"2026-10-20T{BUSY}Z E   ", "E   ")],
    "line-with-unclear-time": [_swap(f"{BUSY}Z E   ", f"{BUSY}Z-Z E   ")],
    "end-without-time": [_swap(f"{EXIT}\n", f"{EXIT}\nThe runner stopped\n")],
    "end-with-earlier-line": [_swap(f"{EXIT}\n", f"{EXIT}\n" + _stamped("10:00:05.1000000", "Unpacking"))],
    "second-report": [_insert(SLURM_HEADER, *_pytest_failure("alpha"))],
    "captured-report": [_insert("=================== FAILURES ===================", *_pytest_failure("alpha")[3:])],
    "captured-report-and-exit": [_insert("=================== FAILURES ===================", *_pytest_failure("alpha")[3:], EXIT)],
    # The step ignores the failed tests and then fails for another reason.
    "failure-after-report": [_before_exit("publish: No space left on device")],
    "silent-failure-after-report": [_swap(EXIT, "##[error]Process completed with exit code 126.")],
    "failure-after-report-in-composite": [
        _insert(SLURM_HEADER, "##[start-action display=Test;id=x]"),
        _swap(f"{EXIT}\n", f"{EXIT}\n" + _stamped(BUSY, "##[end-action id=x;outcome=failure;conclusion=success]", "publish: No space left", EXIT))],
    "part-ends-after-step": [
        _insert(SLURM_HEADER, "##[start-action display=Test;id=x]"),
        _swap(_stamped(BUSY, EXIT), _stamped(BUSY, EXIT) + _stamped("10:05:02.0000000", f"##[end-action id=x;{IGNORED}]"))],
    "error-before-report": [_insert(SLURM_HEADER, "##[error]Could not publish the image")],
    "error-after-exit": [_swap(f"{EXIT}\n", f"{EXIT}\n" + _stamped(BUSY, "##[error]Unable to process file command 'env' successfully."))],
    "unclosed-container-log": [_before_exit(CONTAINER_LOG, "publish: No space left on device")],
    "unlisted-failure": [_swap(_stamped(BUSY, "FAILED test_slurm_multiuser.py::test_login_environments"), "")],
    "uncounted-failure": [_swap("= 1 failed in", "= failed in"), _swap("FAILED test_slurm", "test_slurm")],
    "extra-header": [_insert(SLURM_HEADER, *_pytest_failure("alpha"), EXIT, "##[group]Run diagnostics")],
    # An extra header in the build and a missing one at the end give the scan's output to the failed step.
    "shifted-headers": [
        _swap(f"{BUILD_HEADER}\n", f"{BUILD_HEADER}\n" + _stamped("10:03:00.1000000", "##[group]Run diagnostics")),
        _swap("Report Summary\n", "Probe\n" + _stamped(BUSY, *_pytest_failure("alpha"), EXIT)),
        _swap("id=trivy;outcome=success", f"id=trivy;{FAILS}"), _swap(CLEANUP_HEADER, "Removed")],
    # The scan's own commands look like the two steps that are missing at the end of the log.
    "nested-headers": [
        _insert("##[group]Run entrypoint.sh", "##[debug]Probe", "##[group]Run pytest", *_pytest_failure("alpha"), EXIT,
                "##[group]Run report"), lambda log: log.split(f"2026-10-20T{BUSY}Z {SLURM_HEADER}")[0] + CLOSING],
    "unclosed-composite": [_insert(CLEANUP_HEADER, "##[start-action display=Clean up;id=x]")],
    "misordered-composite": [
        _insert(CLEANUP_HEADER, "##[end-action id=x;outcome=success]", "##[start-action display=Clean up;id=x]")],
    "mismatched-composite": _closed_scan("##[end-action id=other;outcome=success]"),
    "marker-with-two-ids": _closed_scan("##[end-action id=other;outcome=success;id=trivy]"),
    "marker-cut-off": _closed_scan("##[end-action id=trivy"),
    "marker-without-id": [_swap(";id=trivy]", "]"), *_closed_scan("##[end-action outcome=success]")],
    "marker-without-start": [_insert(CLEANUP_HEADER, "##[end-action outcome=success]")],
    "marker-without-time": [
        *_closed_scan("##[debug]Probe"), _swap("##[group]Run entrypoint.sh", "Probe"),
        _swap(f"2026-10-20T{BUSY}Z ##[start-action display=Run Trivy", "##[start-action display=Run Trivy")],
}


@pytest.mark.parametrize("edits", UNCLEAR_LOGS.values(), ids=UNCLEAR_LOGS)
def test_oversized_or_unclear_image_check_log_stays_opaque_and_never_groups(edits):
    output = run_reporter(runs=[_image_check_run(1234, 10, edits), _image_check_run(1235, 11, edits)])
    assert len(output["issues"]) == 2
    assert all("opaque:" in issue["body"] for issue in output["issues"])


@pytest.mark.parametrize("change", [
    lambda job: job.pop("steps"), lambda job: job.update(steps=[]),
    lambda job: next(step for step in job["steps"] if step["conclusion"] == "failure").update(completed_at=None),
    lambda job: job["steps"][-1].update(conclusion="cancelled"),
    lambda job: job["steps"][-1].update(conclusion=None),
], ids=["no-steps", "empty-steps", "no-end", "cancelled-step", "unfinished-step"])
def test_large_log_with_unclear_steps_stays_opaque_and_never_groups(change):
    edits = [_swap("Report Summary", "No findings")]
    runs = [_image_check_run(1234, 10, edits), _image_check_run(1235, 11, edits)]
    for run in runs:
        change(run["jobs"][0])
    output = run_reporter(runs=runs)
    assert len(output["issues"]) == 2
    assert all("opaque:" in issue["body"] for issue in output["issues"])


@pytest.mark.parametrize("last", ["success", "cancelled", None])
def test_tolerated_failure_of_a_job_without_a_failed_step_stays_opaque(last):
    # A small log without a scan report, so that only the step conclusions keep it opaque.
    edits = [_swap("Report Summary", "No findings"),
             _swap(_stamped("10:00:05.1000000", "#33 84.57 Unpacking a package of the image build"), "")]
    runs = [_image_check_run(1234, 10, edits), _image_check_run(1235, 11, edits)]
    for run in runs:
        for step in run["jobs"][0]["steps"]:
            step["conclusion"] = step["conclusion"].replace("failure", "success")
        run["jobs"][0]["steps"][-1].update(conclusion=last, started_at=None, completed_at=None)
    output = run_reporter(runs=runs)
    assert len(output["issues"]) == 2
    assert all("opaque:" in issue["body"] for issue in output["issues"])


def _object_storage_log(missing, total=790, server="https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/",
                        *, include_exit=True, exit_code=2, extra_error=None, trailing_error=None,
                        include_annotations=True):
    lines = [
        f"[DEBUG] fsl_6.0.5.1_20221016.simg exists in {server}",
        f"WARNING: retrying {len(missing)} missing entries after 30 seconds (attempt 2/3).",
        f"WARNING: retrying {len(missing)} missing entries after 30 seconds (attempt 3/3).",
    ]
    if extra_error:
        lines.append(extra_error)
    for image in missing:
        lines.append(f"ERROR: object-storage inventory entry is missing: {image}")
        if include_annotations:
            lines.append(f"##[error]{image} is missing from {server}")
    lines.append(f"ERROR: {len(missing)} of {total} object-storage inventory entries are missing.")
    if include_exit:
        lines.append(f"##[error]Process completed with exit code {exit_code}.")
    if trailing_error:
        lines.append(trailing_error)
    return "\n".join(lines) + "\n"


def _object_storage_run(number, hour, log):
    run = incident_run(number, hour, name="Test Objectstorage", workflow_id=49800492, event="schedule")
    run["jobs"] = [{
        "id": number * 10,
        "name": "test_objectstorage (https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/)",
        "conclusion": "failure",
        "status": "completed",
        "started_at": run["run_started_at"],
        "completed_at": run["updated_at"],
        "steps": [{
            "name": "check if https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/ is online and up-to-date",
            "conclusion": "failure",
        }],
    }]
    run["logs"] = {str(number * 10): log}
    return run


def test_complete_object_storage_missing_entries_group_across_runs():
    missing = ["code_20261114.simg", "mne_20261114.simg"]
    header = (
        "##[group]Run /bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "/bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "shell: /usr/bin/bash -e {0}\n"
        "env:\n"
        "  DOCKERHUB_ORG: vnmd\n"
        "##[endgroup]\n"
    )
    first = _object_storage_run(44928390055, 17, header + _object_storage_log(missing))
    later = _object_storage_run(45047696727, 18, header + "[DEBUG] extra_ok.simg exists in https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n" + _object_storage_log(list(reversed(missing))))
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 1
    assert "opaque:" not in output["issues"][0]["body"]


@pytest.mark.parametrize("mutator", [
    lambda: _object_storage_log(["code_20261114.simg", "other_20261114.simg"]),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], total=791),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], server="https://other.example.org/neurodesk/"),
])
def test_object_storage_diagnosis_changes_never_group(mutator):
    first = _object_storage_run(44928390055, 17, _object_storage_log(["code_20261114.simg", "mne_20261114.simg"]))
    later = _object_storage_run(45047696727, 18, mutator())
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 2
    assert all("opaque:" not in issue["body"] for issue in output["issues"])


@pytest.mark.parametrize("malformed_log", [
    lambda: "ERROR: 2 of 790\n",
    lambda: "ERROR: 2 of 790 object-storage inventory entries are missing.\n",
    lambda: "ERROR: 2 of 790 object-storage inventory entries are missing\n",
    lambda: "ERROR: object-storage inventory entry is missing: code_20261114.simg\n",
    lambda: "ERROR: object-storage inventory entry is missing\n",
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], include_exit=False),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], exit_code=1),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], extra_error="ERROR: object-storage request failed for foo.simg (curl status 28, HTTP status 000)."),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], extra_error="FATAL: curl aborted unexpectedly"),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], extra_error="FATAL:connection lost"),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], extra_error="  ERROR: indented failure"),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], extra_error="##[error]Runner lost communication with the server."),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], trailing_error="##[error]Runner lost communication with the server."),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], trailing_error="  ##[error]Runner lost communication with the server."),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], trailing_error="Post job cleanup.\n  ##[error]Runner lost communication with the server."),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"], trailing_error="FATAL:connection lost"),
    lambda: _object_storage_log(["code_20261114.simg", "mne_20261114.simg"]).replace("2 of 790", "3 of 790"),
    lambda: (
        "##[group]Run /bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "/bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "##[endgroup]\n"
        + _object_storage_log(["code_20261114.simg", "mne_20261114.simg"])
    ),
    lambda: (
        "##[group]Run /bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "  ERROR: runner lost communication\n"
        "shell: /usr/bin/bash -e {0}\n"
        "##[endgroup]\n"
        + _object_storage_log(["code_20261114.simg", "mne_20261114.simg"])
    ),
    lambda: (
        "##[group]Run /bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "  AssertionError: pytest assertion failed\n"
        "shell: /usr/bin/bash -e {0}\n"
        "##[endgroup]\n"
        + _object_storage_log(["code_20261114.simg", "mne_20261114.simg"])
    ),
    lambda: (
        "##[group]Run /bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "shell: /usr/bin/bash -e {0}\n"
        "env:\n"
        "  ERROR: runner lost communication\n"
        "##[endgroup]\n"
        + _object_storage_log(["code_20261114.simg", "mne_20261114.simg"])
    ),
    lambda: (
        "##[group]Run /bin/bash .github/workflows/test_objectstorage.sh https://object-store.rc.nectar.org.au/v1/AUTH_test/neurodesk/\n"
        "================ FAILURES ================\n"
        "FAILED test_guac - AssertionError: Guacamole protocol error\n"
        "##[endgroup]\n"
        + _object_storage_log(["code_20261114.simg", "mne_20261114.simg"])
    ),
    lambda: (
        "================ FAILURES ================\n"
        "________________ test_guac ________________\n"
        "E AssertionError: Guacamole protocol error\n"
        "================ short test summary info ================\n"
        "FAILED test_guac - AssertionError: Guacamole protocol error\n"
        "================ 1 failed in 1.00s ================\n"
        + _object_storage_log(["code_20261114.simg", "mne_20261114.simg"])
    ),
])
def test_malformed_or_mixed_object_storage_logs_stay_opaque_and_never_group(malformed_log):
    log = malformed_log()
    first = _object_storage_run(44928390055, 17, log)
    later = _object_storage_run(45047696727, 18, log)
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 2
    assert all("opaque:" in issue["body"] for issue in output["issues"])


def _notebook_job_log(
    diagnostic,
    *,
    server_start="true",
    server_stop="true",
    notebook_success="false",
    primary_diagnostic=None,
    exec_exit=1,
    report_exit=1,
    extra_exec_line=None,
    post_cleanup_error=None,
    exec_header_override=None,
):
    exec_ts_start = "2026-10-20T10:01:00.1000000Z"
    exec_ts_end = "2026-10-20T10:01:03.7000000Z"
    report_ts = "2026-10-20T10:01:17.9000000Z"
    lines = []
    if exec_header_override is not None:
        lines.extend(f"{exec_ts_start} {line}" for line in exec_header_override)
    else:
        lines.extend([
            f'{exec_ts_start} ##[group]Run python scripts/check_fsl_notebook.py \\',
            f'{exec_ts_start} python scripts/check_fsl_notebook.py \\',
            f'{exec_ts_start}   --server-url "$API_URL/user/$USER/" \\',
            f'{exec_ts_start}   --notebook tests/container/fixtures/fsl-bet/anatomical-phantom.ipynb \\',
            f'{exec_ts_start}   --output-name "$OUTPUT_NAME" \\',
            f'{exec_ts_start}   --evidence-dir fsl-evidence',
            f'{exec_ts_start} echo "NOTEBOOK_SUCCESS=true" >> "$GITHUB_ENV"',
            f'{exec_ts_start} shell: /usr/bin/bash -e {{0}}',
            f'{exec_ts_start} env:',
            f'{exec_ts_start}   USER_TOKEN: ***',
            f'{exec_ts_start}   pythonLocation: /opt/hostedtoolcache/Python/3.15.3/x64',
            f'{exec_ts_start}   Python_ROOT_DIR: /opt/hostedtoolcache/Python/3.15.3/x64',
            f'{exec_ts_start} ##[endgroup]',
        ])
    if extra_exec_line is not None:
        lines.append(f"{exec_ts_end} {extra_exec_line}")
    if diagnostic is not None:
        lines.append(f"{exec_ts_end} {diagnostic}")
    if exec_exit is not None:
        lines.append(f"{exec_ts_end} ##[error]Process completed with exit code {exec_exit}.")
    # Adjacent step starting in the same wall-clock second as exec step completion.
    lines.extend([
        "2026-10-20T10:01:03.8500000Z ##[group]Run actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02",
        "2026-10-20T10:01:03.8600000Z ##[endgroup]",
        # Preceding stop-step tail in the same second as Generate Test Report.
        "2026-10-20T10:01:17.8500000Z http=200 remote_ip=192.0.2.1 curl_exit=0",
        "2026-10-20T10:01:17.8600000Z Server stopped successfully",
        f'{report_ts} ##[group]Run echo "Server start: ${{SERVER_START_SUCCEEDED:-false}}"',
        f'{report_ts} echo "Server start: ${{SERVER_START_SUCCEEDED:-false}}"',
        f'{report_ts} shell: /usr/bin/bash -e {{0}}',
        f'{report_ts} env:',
        f'{report_ts}   pythonLocation: /opt/hostedtoolcache/Python/3.15.3/x64',
        f'{report_ts} ##[endgroup]',
        f"{report_ts} Server start: {server_start}",
        f"{report_ts} Server stop: {server_stop}",
        f"{report_ts} Executed notebook and numerical BET validation: {notebook_success}",
    ])
    if primary_diagnostic is not None:
        lines.append(f"{report_ts} Primary diagnostic: {primary_diagnostic}")
    if report_exit is not None:
        lines.append(f"{report_ts} ##[error]Process completed with exit code {report_exit}.")
    lines.extend([
        "2026-10-20T10:01:17.9500000Z Post job cleanup.",
        "2026-10-20T10:01:17.9600000Z [command]/usr/bin/git version",
    ])
    if post_cleanup_error is not None:
        lines.append(f"2026-10-20T10:01:17.9700000Z {post_cleanup_error}")
    return "\n".join(lines) + "\n"


def _notebook_run(number, hour, log, *, include_start_failure=False):
    run = incident_run(
        number,
        hour,
        name="JupyterHub Notebook Testing (All instances)",
        workflow_id=241582595,
        event="schedule",
    )
    steps = [
        {
            "name": "Create and Execute FSL Notebook",
            "conclusion": "failure",
            "started_at": "2026-10-20T10:01:00Z",
            "completed_at": "2026-10-20T10:01:03Z",
        },
        {
            "name": "Generate Test Report",
            "conclusion": "failure",
            "started_at": "2026-10-20T10:01:17Z",
            "completed_at": "2026-10-20T10:01:17Z",
        },
    ]
    if include_start_failure:
        steps.insert(
            0,
            {
                "name": "Start JupyterHub Server",
                "conclusion": "failure",
                "started_at": "2026-10-20T10:00:10Z",
                "completed_at": "2026-10-20T10:00:50Z",
            },
        )
    run["jobs"] = [{
        "id": number * 10,
        "name": "test-notebooks (edu-neurodesk, JUPYTER_EDU_NEURODESK_TOKEN)",
        "conclusion": "failure",
        "status": "completed",
        "started_at": run["run_started_at"],
        "completed_at": run["updated_at"],
        "steps": steps,
    }]
    run["logs"] = {str(number * 10): log}
    return run


@pytest.mark.parametrize(
    ("first_diag", "second_diag"),
    [
        (
            "cell 2 failed: CalledProcessError: Command '['bet', '/tmp/neurodesktop-bet-phantom-abc123/head.nii.gz']' returned non-zero exit status 1.",
            "cell 2 failed: CalledProcessError: Command '['bet', '/tmp/neurodesktop-bet-phantom-xyz987/head.nii.gz']' returned non-zero exit status 1.",
        ),
        ("cell 1 timed out", "cell 1 timed out"),
        (
            "Jupyter POST request failed with HTTP 503",
            "Jupyter POST request failed with HTTP 503",
        ),
    ],
)
def test_notebook_diagnostics_group_identical_failures_across_runs(first_diag, second_diag):
    first = _notebook_run(51262753879, 10, _notebook_job_log(first_diag))
    later = _notebook_run(51262753880, 11, _notebook_job_log(second_diag))
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 1
    assert "opaque:" not in output["issues"][0]["body"]


@pytest.mark.parametrize(
    ("first_kwargs", "second_kwargs"),
    [
        (
            {"diagnostic": "cell 2 failed: HTTPError: HTTP Error 503: Service Unavailable"},
            {"diagnostic": "cell 2 failed: HTTPError: HTTP Error 502: Bad Gateway"},
        ),
        (
            {"diagnostic": "cell 2 failed: AssertionError: known inner brain must be retained"},
            {"diagnostic": "cell 2 timed out"},
        ),
        (
            {"diagnostic": "cell 2 timed out", "server_stop": "true"},
            {"diagnostic": "cell 2 timed out", "server_stop": "false"},
        ),
    ],
)
def test_changed_notebook_diagnostics_never_group(first_kwargs, second_kwargs):
    first = _notebook_run(51262753879, 10, _notebook_job_log(**first_kwargs))
    later = _notebook_run(51262753880, 11, _notebook_job_log(**second_kwargs))
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 2
    assert all("opaque:" not in issue["body"] for issue in output["issues"])


@pytest.mark.parametrize(
    "log_factory",
    [
        lambda: _notebook_job_log("cell 2 failed"),
        lambda: _notebook_job_log("cell 2 timed out", exec_exit=None),
        lambda: _notebook_job_log("cell 2 timed out", exec_exit=2),
        lambda: _notebook_job_log("cell 2 timed out", extra_exec_line="unexpected line"),
        lambda: _notebook_job_log(
            "cell 2 timed out",
            post_cleanup_error="##[error]Runner lost communication with the server.",
        ),
        lambda: _notebook_job_log(
            "cell 2 timed out",
            exec_header_override=[
                "##[group]Run python scripts/check_fsl_notebook.py",
                "shell: /usr/bin/bash -e {0}",
                "env:",
                "  ERROR: injected failure",
                "##[endgroup]",
            ],
        ),
    ],
)
def test_malformed_or_incomplete_notebook_logs_stay_opaque_and_never_group(log_factory):
    log = log_factory()
    first = _notebook_run(51262753879, 10, log)
    later = _notebook_run(51262753880, 11, log)
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 2
    assert all("opaque:" in issue["body"] for issue in output["issues"])


def test_notebook_server_start_failure_stays_opaque():
    log = _notebook_job_log("cell 2 timed out")
    first = _notebook_run(51262753879, 10, log, include_start_failure=True)
    later = _notebook_run(51262753880, 11, log, include_start_failure=True)
    output = run_reporter(runs=[first, later])
    assert len(output["issues"]) == 2
    assert all("opaque:" in issue["body"] for issue in output["issues"])


CVMFS_TIMEOUT = "failed to download repository manifest (15 - host serving data too slowly)"
CVMFS_MOUNT_ERROR = (
    "##[error]Cannot read a mounted CVMFS repository at /cvmfs/neurodesk.ardc.edu.au; "
    "inventory comparison was not run.\n"
)


def _cvmfs_log(*reasons, pid=6850, error=CVMFS_MOUNT_ERROR, trailing=""):
    client = "".join(
        f"Dec 24 17:13:39 runner{pid} cvmfs2[{pid}]: (neurodesk.ardc.edu.au) {message}\n"
        f"2026-12-24T17:13:39.191902+00:00 runner{pid} cvmfs2: (neurodesk.ardc.edu.au) {message}\n"
        for reason in reasons
        for message in (reason, "Failed to initialize root file catalog (16 - file catalog failure)")
    )
    return (
        "Setting up cvmfs (2.13.3~1+ubuntu24.04) ...\n"
        f"[INFO]: CVMFS attempt=2 read_status=2 findmnt_status=not_run elapsed={pid % 100}s remaining=62s\n"
        f"{error}{client}##[error]Process completed with exit code 1.\n{trailing}"
    )


def _cvmfs_run(number, hour, *logs, conclusion="failure", sha="a", mirrors=("melbourne", "s1melbourne")):
    run = incident_run(number, hour, name="Test cvmfs", event="schedule", conclusion=conclusion,
                       head_sha=sha * 40)
    run["jobs"] = [{
        "id": number * 10 + index, "name": f"test_cvmfs ({mirror})", "conclusion": conclusion,
        "status": "completed", "started_at": run["run_started_at"], "completed_at": run["updated_at"],
        "steps": [{"name": f"check if {mirror} is online and up-to-date", "conclusion": conclusion}],
    } for index, mirror in enumerate(mirrors)]
    logs = logs or tuple(_cvmfs_log(CVMFS_TIMEOUT, pid=number + index) for index in range(len(mirrors)))
    run["logs"] = {str(job["id"]): log for job, log in zip(run["jobs"], logs, strict=True)}
    return run


def test_cvmfs_host_outage_groups_across_revisions_and_starts_one_repair():
    output = run_reporter(runs=[
        _cvmfs_run(1234, 10), _cvmfs_run(1235, 11, sha="b"), _cvmfs_run(1236, 12, sha="c"),
    ])
    assert len(output["issues"]) == 1
    comments = "\n".join(comment["body"] for comment in output["comments"])
    assert all(f"/runs/{number}/attempts/1" in comments for number in (1234, 1235, 1236))
    assert "cannot be grouped" not in comments
    assert [result["dispatched"] for result in output["results"]] == [True, False, False]
    assert len(calls_of(output, "dispatch")) == 1


@pytest.mark.parametrize("first,scenario", [
    ({}, {"dispatchFailures": 1}), ({"repairEnabled": False}, {}),
], ids=["dispatch-failed", "repair-disabled"])
def test_next_failure_of_a_cvmfs_outage_starts_the_repair_that_never_started(first, scenario):
    output = run_reporter(runs=[
        {**_cvmfs_run(1234, 10), **first}, _cvmfs_run(1235, 11, sha="b"), _cvmfs_run(1236, 12, sha="c"),
    ], **scenario)
    assert len(output["issues"]) == 1
    assert [result.get("dispatched", False) for result in output["results"]] == [False, True, False]


def test_new_cvmfs_outage_after_recovery_starts_its_own_repair():
    output = run_reporter(runs=[
        _cvmfs_run(1234, 10), _cvmfs_run(1235, 11, conclusion="success"), _cvmfs_run(1236, 12),
    ])
    assert [issue["state"] for issue in output["issues"]] == ["closed", "open"]
    assert [call["inputs"]["issue-number"] for call in calls_of(output, "dispatch")] == ["100", "101"]


def test_paused_cvmfs_check_keeps_the_outage_open_until_the_mirror_passes():
    paused = _cvmfs_run(1235, 11, conclusion="success")
    for job in paused["jobs"]:
        job["steps"][0]["conclusion"] = "skipped"
    outage = _cvmfs_run(1234, 10)
    assert [issue["state"] for issue in run_reporter(runs=[outage, paused])["issues"]] == ["open"]
    resumed = _cvmfs_run(1236, 12, conclusion="success")
    assert [issue["state"] for issue in run_reporter(runs=[outage, paused, resumed])["issues"]] == ["closed"]


def test_untrusted_receipt_cannot_suppress_the_repair_of_a_cvmfs_outage():
    output = run_reporter(comments=[marker_comment("dispatched", user="contributor", issue=100)],
                          runs=[_cvmfs_run(1235, 11)])
    assert output["results"][0] == {"issue": 100, "dispatched": True, "operational": False}


def test_cvmfs_outage_longer_than_the_history_bound_stays_one_issue_until_recovery():
    outage = [_cvmfs_run(1234 + day, 10 + day, sha=f"{day:x}") for day in range(12)]
    output = run_reporter(runs=[*outage, _cvmfs_run(1300, 23, conclusion="success", sha="f")], relation="ahead")
    assert [issue["state"] for issue in output["issues"]] == ["closed"]
    assert {result["issue"] for result in output["results"][:-1]} == {output["issues"][0]["number"]}


def test_repair_worker_accepts_every_occurrence_of_a_grouped_cvmfs_outage():
    output = run_reporter(runs=[_cvmfs_run(1234, 10), _cvmfs_run(1235, 11, sha="b")])
    worker = load_source_module(
        "agentic_worker_reporter_test", "/opt/agentic_worker.py", ".github/scripts/agentic_worker.py")
    record = worker.incident_record(output["issues"][0])
    assert [(item["runId"], item["sha"]) for item in record["observations"]] == [
        (1234, "a" * 40), (1235, "b" * 40)]


@pytest.mark.parametrize("later", [
    _cvmfs_run(1235, 11, mirrors=("melbourne", "sydney")),
    _cvmfs_run(1235, 11, mirrors=("melbourne",)),
    _cvmfs_run(1235, 11, _cvmfs_log(CVMFS_TIMEOUT), _cvmfs_log(
        "failed to download repository manifest (9 - host returned HTTP error)")),
], ids=["other-mirror", "fewer-mirrors", "other-reason"])
def test_changed_cvmfs_outage_opens_its_own_incident(later):
    output = run_reporter(runs=[_cvmfs_run(1234, 10), later])
    assert len(output["issues"]) == 2
    assert len(calls_of(output, "dispatch")) == 2
    assert all("opaque:" not in issue["body"] for issue in output["issues"])


@pytest.mark.parametrize("log", [
    _cvmfs_log(),
    _cvmfs_log("failed to download repository manifest (4 - failed to resolve host address)"),
    _cvmfs_log("failed to download repository manifest (2 - malformed URL)"),
    _cvmfs_log("failed to download repository manifest (14 - proxy serving data too slowly)"),
    _cvmfs_log("failed to download repository manifest (10 - corrupted data received)"),
    _cvmfs_log(CVMFS_TIMEOUT, "failed to download repository manifest (9 - host returned HTTP error)"),
    _cvmfs_log(CVMFS_TIMEOUT, "failed to fetch neurodesk.ardc.edu.au:/ (24) (error 9 [host returned HTTP error])"),
    _cvmfs_log(CVMFS_TIMEOUT).replace("(neurodesk.ardc.edu.au) failed", "(cvmfs-config.cern.ch) failed"),
    _cvmfs_log(CVMFS_TIMEOUT, error=""),
    _cvmfs_log(CVMFS_TIMEOUT, error="##[error]fsl_6.0.5.1_20221016 is missing from the mounted repository\n"),
    _cvmfs_log(CVMFS_TIMEOUT, trailing="##[error]Runner lost communication with the server.\n"),
    _cvmfs_log(CVMFS_TIMEOUT).replace("exit code 1.", "exit code 2."),
    None,
], ids=["no-reason", "dns", "url", "proxy", "corrupt", "two-host-reasons", "catalog-fetch", "other-repository",
        "no-mount-error", "inventory", "runner-lost", "exit-code", "no-log"])
def test_cvmfs_failure_without_one_clear_host_cause_never_groups(log):
    output = run_reporter(runs=[
        _cvmfs_run(1234, 10, log, mirrors=("melbourne",)), _cvmfs_run(1235, 11, log, mirrors=("melbourne",)),
    ])
    assert len(output["issues"]) == 2
    assert all("opaque:" in issue["body"] for issue in output["issues"])


def test_cvmfs_outage_beside_an_ungroupable_failure_never_groups():
    logs = (_cvmfs_log(CVMFS_TIMEOUT), _cvmfs_log())
    output = run_reporter(runs=[_cvmfs_run(1234, 10, *logs), _cvmfs_run(1235, 11, *logs)])
    assert len(output["issues"]) == 2


@pytest.mark.parametrize("relations,state", [
    ({"a": "ahead", "b": "ahead"}, "closed"),
    ({"a": "ahead", "b": "diverged"}, "open"),
])
def test_grouped_cvmfs_outage_recovers_only_past_every_failed_revision(relations, state):
    output = run_reporter(runs=[
        _cvmfs_run(1234, 10), _cvmfs_run(1235, 11, sha="b"),
        _cvmfs_run(1236, 12, conclusion="success", sha="c"),
    ], relations={sha * 40: relation for sha, relation in relations.items()})
    assert [issue["state"] for issue in output["issues"]] == [state]


@pytest.mark.parametrize("workflow,log", [
    ("Unit tests", "=" * 512 * 1024),
    ("Unit tests", "= FAILURES =\n= short test summary info =\n= " + "failed " * 100_000 + "x"),
    ("Unit tests", "ERROR: " + "process " * 100_000 + "x"),
    ("Test cvmfs", CVMFS_MOUNT_ERROR + "cvmfs2: (a) failed to " * 45_000 + f"\rx\n{EXIT}"),
    ("Test Objectstorage", "##[group]Run /bin/bash .github/workflows/test_objectstorage.sh\n"
     f"shell: /{'a' * 512 * 1024}\rx\n##[error]Process completed with exit code 2."),
    ("JupyterHub Notebook Testing (All instances)",
     f"##[group]Run python scripts/check_fsl_notebook.py\nshell: /{'a' * 512 * 1024}\rx"),
], ids=["separator", "pytest-summary", "message", "cvmfs-client", "object-storage-shell", "notebook-shell"])
def test_hostile_log_is_diagnosed_in_bounded_time(workflow, log):
    assert len(log) <= 1024 * 1024  # Without steps, the reporter diagnoses the whole log up to this size.
    run = incident_run(name=workflow)
    run["logs"] = dict.fromkeys(run["logs"], log)
    for job in run["jobs"]:
        job["steps"] = []
    result = subprocess.run(
        ["node", "-e", HARNESS, str(SCRIPT)],
        input=json.dumps({"runs": [run]}), text=True, capture_output=True, check=True, timeout=30,
    )
    assert len(json.loads(result.stdout)["issues"]) == 1


SELF_REPORT_HARNESS = r"""
const fs = require('node:fs');
const { reportOperationalRunFailure, reportWorkflowFailure } = require(process.argv[1]);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const issues = input.issues || [];
const comments = input.comments || [];
const calls = [];
const warnings = [];
const bot = { login: 'github-actions[bot]' };
const run = {
  id: 51825647750,
  run_attempt: 1,
  status: 'in_progress',
  conclusion: null,
  workflow_id: 999,
  run_started_at: '2026-12-25T17:59:01Z',
  updated_at: '2026-12-25T18:03:55Z',
  name: 'Agentic issue repair',
  repository: { full_name: 'NeuroDesk/neurodesktop' },
  event: 'workflow_dispatch',
  head_branch: 'main',
  head_sha: 'a'.repeat(40),
  head_repository: { full_name: 'NeuroDesk/neurodesktop' },
  pull_requests: [],
  ...(input.run || {}),
};
const jobs = input.jobs || [
  {
    id: 1, name: 'repair / prepare', status: 'completed', conclusion: 'success',
    started_at: '2026-12-25T18:01:37Z', completed_at: '2026-12-25T18:01:53Z', steps: [],
  },
  {
    id: 2, name: 'repair / candidate', status: 'completed', conclusion: 'failure',
    started_at: '2026-12-25T18:01:57Z', completed_at: '2026-12-25T18:03:54Z',
    steps: [{ name: 'Verify container mounts and Codex sandbox without credentials', conclusion: 'failure' }],
  },
  {
    id: 3, name: 'repair / publish', status: 'completed', conclusion: 'skipped',
    started_at: '2026-12-25T18:03:55Z', completed_at: '2026-12-25T18:03:54Z', steps: [],
  },
  {
    id: 4, name: 'repair / report_failure', status: 'in_progress', conclusion: null,
    started_at: '2026-12-25T18:03:55Z', completed_at: null, steps: [],
  },
];
const rest = {
  actions: {
    listJobsForWorkflowRunAttempt() {},
    async getWorkflowRun(params) {
      calls.push({ type: 'run', ...params });
      return { data: run };
    },
    async getWorkflowRunAttempt(params) {
      calls.push({ type: 'attempt', ...params });
      return { data: run };
    },
    async listWorkflowRuns(params) {
      calls.push({ type: 'history', ...params });
      return { data: { total_count: 0, workflow_runs: [] } };
    },
    async downloadJobLogsForWorkflowRun(params) {
      calls.push({ type: 'log', ...params });
      return { data: 'subprocess.TimeoutExpired' };
    },
    async createWorkflowDispatch(params) {
      calls.push({ type: 'dispatch', ...params });
    },
  },
  repos: {
    async get(params) {
      calls.push({ type: 'repo', ...params });
      return { data: { default_branch: 'main' } };
    },
    async compareCommitsWithBasehead(params) {
      calls.push({ type: 'compare', ...params });
      return { data: { status: 'diverged' } };
    },
  },
  pulls: { list() {} },
  issues: {
    listForRepo() {},
    listComments() {},
    async get(params) {
      calls.push({ type: 'issue-get', ...params });
      if (input.targetError) throw new Error(input.targetError);
      const found = issues.find(issue => issue.number === params.issue_number);
      if (!found) throw new Error('Not Found');
      return { data: found };
    },
    async create(params) {
      calls.push({ type: 'issue', ...params });
      const issue = { number: issues.length + 100, state: 'open', user: bot, ...params };
      issues.push(issue);
      return { data: issue };
    },
    async update(params) {
      calls.push({ type: 'update', ...params });
      Object.assign(issues.find(issue => issue.number === params.issue_number), params);
    },
    async createComment(params) {
      calls.push({ type: 'comment', ...params });
      const comment = { id: comments.length + 1, user: bot, ...params };
      comments.push(comment);
      return { data: comment };
    },
  },
};
const github = {
  rest,
  async paginate(method, params) {
    calls.push({ type: 'read', ...params });
    if (method === rest.actions.listJobsForWorkflowRunAttempt) return jobs;
    if (method === rest.pulls.list) return [];
    if (method === rest.issues.listForRepo) return issues;
    if (method === rest.issues.listComments) return comments.filter(c => c.issue_number === params.issue_number);
    throw new Error('Unexpected API method');
  },
};
const core = {
  info() {},
  warning(message) { warnings.push(message); },
};
(async () => {
  const results = [];
  const context = {
    repo: { owner: 'NeuroDesk', repo: 'neurodesktop' },
    serverUrl: 'https://github.com',
    runId: run.id,
    payload: { repository: { default_branch: 'main' } },
  };
  for (let index = 0; index < (input.repeat || 1); index++) {
    results.push(await reportOperationalRunFailure({
      github, context, core, kind: input.kind ?? 'issue', subject: input.subject ?? '1576', runAttempt: run.run_attempt,
    }));
  }
  if (input.alsoRunCompletedReporter) {
    results.push(await reportWorkflowFailure({
      github,
      context: {
        ...context,
        payload: {
          repository: { default_branch: 'main' },
          workflow_run: { ...run, status: 'completed', conclusion: 'failure' },
        },
      },
      core,
      repairEnabled: true,
    }));
  }
  process.stdout.write(JSON.stringify({ issues, comments, calls, results, warnings }));
})();
"""


def run_self_reporter(**scenario):
    result = subprocess.run(
        ["node", "-e", SELF_REPORT_HARNESS, str(SCRIPT)],
        input=json.dumps(scenario), text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def test_bot_dispatched_operational_failure_reports_incident_and_notifies_issue_idempotently():
    target = {
        "number": 1576, "state": "open", "user": {"login": "github-actions[bot]"},
        "labels": [{"name": "bug"}], "body": "CVMFS outage",
    }
    output = run_self_reporter(issues=[target], repeat=2, alsoRunCompletedReporter=True)

    ops_issues = [issue for issue in output["issues"] if issue["number"] != 1576]
    assert len(ops_issues) == 1
    ops = ops_issues[0]
    assert ops["title"] == "Agent operation failure - Agentic issue repair - run 51825647750"
    assert ops["labels"] == ["agentic-operations"]
    assert "<!-- neurodesktop-workflow-failure: run=51825647750 -->" in ops["body"]
    assert "<!-- neurodesktop-agentic-operations -->" in ops["body"]
    # The in-progress report_failure job is excluded so completedAt stays finite.
    incident_line = ops["body"].split("\n")[1]
    prefix = "<!-- neurodesktop-incident:v1 "
    record = json.loads(incident_line[len(prefix):-4])
    assert record["observations"][0]["completedAt"] is not None
    assert record["bundle"]["failures"][0]["check"] == {
        "jobName": "repair / candidate",
        "failedStepNames": ["Verify container mounts and Codex sandbox without credentials"],
    }
    assert not calls_of(output, "dispatch")

    ops_comments = [comment for comment in output["comments"] if comment["issue_number"] == ops["number"]]
    assert len(ops_comments) == 1
    assert "Verify container mounts and Codex sandbox without credentials" in ops_comments[0]["body"]

    target_comments = [comment for comment in output["comments"] if comment["issue_number"] == 1576]
    assert len(target_comments) == 1
    assert target_comments[0]["body"].startswith("<!-- neurodesktop-agentic-failure: run=51825647750 attempt=1 -->")
    assert f"Operational failure tracked in #{ops['number']}." in target_comments[0]["body"]
    assert "/actions/runs/51825647750/attempts/1" in target_comments[0]["body"]
    assert output["results"][0]["notifiedIssue"] == 1576
    assert output["results"][-1]["dispatched"] is False


def test_bot_dispatched_operational_failure_skips_non_operational_workflow():
    output = run_self_reporter(run={"name": "Unit tests"})
    assert output["results"] == [{"skipped": True}]
    assert output["issues"] == []
    assert output["comments"] == []


@pytest.mark.parametrize("target", [
    {"number": 1576, "state": "closed", "labels": [{"name": "bug"}]},
    {"number": 1576, "state": "open", "pull_request": {}, "labels": []},
    {"number": 1576, "state": "open", "labels": [{"name": "agentic-operations"}]},
], ids=["closed", "pull-request", "operational"])
def test_bot_dispatched_operational_failure_only_notifies_open_product_issues(target):
    output = run_self_reporter(issues=[target])
    assert len([issue for issue in output["issues"] if issue["number"] != 1576]) == 1
    assert not [comment for comment in output["comments"] if comment["issue_number"] == 1576]


def test_bot_dispatched_operational_failure_warns_without_failing_if_target_lookup_fails():
    output = run_self_reporter(targetError="target lookup failed")
    assert len(output["issues"]) == 1
    assert any("Could not notify issue #1576" in message for message in output["warnings"])
