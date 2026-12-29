"""Protect the hosted API-key agentic workflow's event and credential boundaries."""

import os
import re
import shlex
import subprocess
import sys
import textwrap

import pytest

from testlib import load_source_module, repo_path


WORKFLOWS = repo_path('.github/workflows')


def source(name):
    return (WORKFLOWS / name).read_text()


def test_no_generated_workflow_or_subscription_auth_survives_migration():
    assert not list(WORKFLOWS.glob('*.lock.yml'))
    assert not list(WORKFLOWS.glob('*.md'))
    for path in WORKFLOWS.glob('agentic-*.yml'):
        text = path.read_text()
        for retired in ('llm.neurodesk.org', 'CODEX_API_KEY', 'AGENTIC_CODEX_HOME', 'AGENTIC_RUNNER', 'gh aw', 'GH_AW_'):
            assert retired not in text, path.name
    worker = repo_path('.github/scripts/agentic_worker.py').read_text()
    assert 'forced_login_method="api"' in worker
    assert 'forced_login_method="chatgpt"' not in worker
    assert '--dangerously-bypass-approvals-and-sandbox' not in worker


def test_issue_events_and_reporter_dispatch_share_one_worker():
    issue = source('agentic-issue.yml')
    reporter = repo_path('.github/scripts/report_workflow_failure.cjs').read_text()
    assert 'types: [opened, reopened, labeled]' in issue
    assert "github.event.issue.author_association" in issue
    assert "github.event.label.name == 'agentic-approved'" in issue
    assert "github.event_name == 'workflow_dispatch'" in issue
    assert 'workflow_dispatch:' in issue
    assert 'issue-number:' in issue
    assert 'kind: issue' in issue
    assert 'uses: ./.github/workflows/agentic-worker.yml' in issue
    assert 'agentic-operations' in issue and 'agentic-ignore' in issue
    assert 'workflow_id: "agentic-issue.yml"' in reporter
    assert not repo_path('.github/actions/report-job-failure/action.yml').exists()
    for path in WORKFLOWS.glob('*.yml'):
        assert 'create-an-issue@' not in path.read_text(), path.name
        assert 'report-job-failure' not in path.read_text(), path.name


def test_model_runner_and_publisher_have_separate_permissions_and_artifacts():
    import yaml

    workflow = source('agentic-worker.yml')
    parsed = yaml.safe_load(workflow)
    prepare, candidate = workflow.split('  candidate:\n')
    assert "if: vars.AGENTIC_ENABLED == 'true'" in prepare
    candidate, publish = candidate.split('  publish:\n')
    assert 'runs-on: ubuntu-latest' in prepare and 'runs-on: ubuntu-latest' in publish
    assert 'runs-on: ubuntu-latest' in candidate
    assert 'group: neurodesktop-agentic-worker' in candidate
    assert 'queue: max' in candidate and 'cancel-in-progress: false' in candidate
    assert 'persist-credentials: false' in candidate
    assert 'ref: ${{ needs.prepare.outputs.base_sha }}' not in workflow
    assert 'ref: ${{ github.event.repository.default_branch }}' in candidate
    assert 'ref: ${{ github.event.repository.default_branch }}' in publish
    assert 'GH_TOKEN:' not in candidate
    assert 'AGENTIC_CI_TOKEN' not in candidate and 'AGENTIC_PUSH_TOKEN' not in candidate
    assert 'OPENAI_API_KEY' not in str(parsed['jobs']['prepare'])
    assert 'OPENAI_API_KEY' not in str(parsed['jobs']['publish'])
    assert 'OPENAI_API_KEY' not in str(parsed['jobs']['report_failure'])
    assert 'contents: write' not in candidate and 'pull-requests: write' not in candidate
    assert "needs.prepare.result == 'success' && needs.prepare.outputs.skip == 'false'" in candidate
    candidate_steps = parsed['jobs']['candidate']['steps']
    secret_steps = [step for step in candidate_steps if 'secrets.' in str(step)]
    assert [step['name'] for step in secret_steps] == ['Generate and independently validate a candidate']
    assert secret_steps[0]['env']['OPENAI_API_KEY'] == '${{ secrets.OPENAI_API_KEY }}'
    assert 'GH_TOKEN: ${{ github.token }}' in publish
    assert 'AGENTIC_CI_TOKEN: ${{ secrets.AGENTIC_CI_TOKEN }}' in publish
    assert 'auth.json' not in workflow
    assert candidate.index('check_agentic_sandbox.py') < candidate.index('Generate and independently')
    assert publish.index('name: agentic-candidate') < publish.index('name: agentic-task')
    assert 'agentic_worker.py" publish' in publish
    assert 'pytest' not in publish
    for caller in ('agentic-issue.yml', 'agentic-maintenance.yml', 'agentic-review.yml'):
        assert 'OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}' in source(caller), caller


def test_maintenance_runs_every_weekday_and_retains_manual_selection():
    workflow = source('agentic-maintenance.yml')
    assert "cron: '23 4 * * 1-5'" in workflow
    assert 'options: [updates, security, dead-code, test-coverage, refactoring]' in workflow
    assert 'kind: maintenance' in workflow
    assert 'matrix:' not in workflow
    assert 'uses: ./.github/workflows/agentic-worker.yml' in workflow


def test_readiness_is_manual_hosted_and_scopes_api_key_secret_to_auth_check():
    import yaml

    workflow = source('agentic-readiness.yml')
    parsed = yaml.safe_load(workflow)
    assert 'workflow_dispatch:' in workflow
    assert 'schedule:' not in workflow
    assert 'github.event.repository.default_branch' in workflow
    assert parsed['jobs']['readiness']['runs-on'] == 'ubuntu-latest'
    assert 'check_agentic_sandbox.py' in workflow
    assert 'check_agentic_readiness.py' in workflow
    assert 'contents: write' not in workflow
    steps = parsed['jobs']['readiness']['steps']
    secret_steps = [step for step in steps if 'secrets.' in str(step)]
    assert len(secret_steps) == 1
    assert 'check_agentic_readiness.py' in secret_steps[0]['run']
    assert secret_steps[0]['env'] == {'OPENAI_API_KEY': '${{ secrets.OPENAI_API_KEY }}'}


@pytest.mark.parametrize('category', ['updates', 'security', 'dead-code', 'test-coverage', 'refactoring'])
def test_maintenance_manual_selector_executes(category, tmp_path):
    workflow = source('agentic-maintenance.yml')
    script = textwrap.dedent(workflow.split("python3 - <<'PY'\n", 1)[1].split('\n          PY', 1)[0])
    output = tmp_path / 'outputs'
    result = subprocess.run([sys.executable, '-c', script], env={
        'PATH': '/usr/bin:/bin', 'REQUESTED_CATEGORY': category, 'GITHUB_OUTPUT': str(output),
    }, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert output.read_text() == f'category={category}\n'


def test_maintenance_selector_refuses_unlisted_category(tmp_path):
    workflow = source('agentic-maintenance.yml')
    script = textwrap.dedent(workflow.split("python3 - <<'PY'\n", 1)[1].split('\n          PY', 1)[0])
    result = subprocess.run([sys.executable, '-c', script], env={
        'PATH': '/usr/bin:/bin', 'REQUESTED_CATEGORY': 'unknown', 'GITHUB_OUTPUT': str(tmp_path / 'outputs'),
    }, text=True, capture_output=True)
    assert result.returncode != 0
    assert not (tmp_path / 'outputs').exists()


def test_review_runs_only_for_coderabbit_on_owned_agent_prs():
    workflow = source('agentic-review.yml')
    assert "github.event.comment.user.login == 'coderabbitai[bot]'" in workflow
    assert "github.event.issue.user.login == 'github-actions[bot]'" in workflow
    assert "github.event.issue.state == 'open'" in workflow
    assert "contains(github.event.issue.labels.*.name, 'agentic-workflow')" in workflow
    assert "contains(github.event.comment.body, 'summarize by coderabbit.ai')" in workflow
    assert 'kind: review' in workflow


def test_reporter_catalog_covers_each_top_level_test_deployment_and_agent_workflow():
    import yaml

    reporter = source('report-workflow-failure.yml')
    # self-hosted-runner-test.yml probes the cluster's runner pool; its failures
    # belong to the cluster team, not to a repository repair.
    excluded = {
        'report-workflow-failure.yml', 'on-opening-issue.yml', 'self-hosted-runner-test.yml',
    }
    for path in WORKFLOWS.glob('*.yml'):
        if path.name in excluded:
            continue
        workflow = path.read_text()
        # PyYAML reads the `on` key as True. A workflow that is only called has no
        # run of its own: its failures reach the reporter through its caller's run.
        if list(yaml.safe_load(workflow)[True]) == ['workflow_call']:
            continue
        name = re.search(r'^name: (.+)$', workflow, re.M).group(1).strip('"\'')
        assert f'- {name}\n' in reporter, path.name


def test_all_worker_checkouts_disable_persisted_credentials():
    workflow = source('agentic-worker.yml')
    assert workflow.count('persist-credentials: false') == workflow.count('uses: actions/checkout@')


def test_worker_stages_trusted_build_inputs_before_upload():
    workflow = source('agentic-worker.yml')
    prepare = workflow.split('  candidate:\n', 1)[0]
    assert 'agentic_worker.py stage' in prepare
    assert prepare.index('agentic_worker.py stage') < prepare.index('name: Save trusted task and controller')
    assert 'path: ${{ runner.temp }}/agentic-control/' in prepare


def test_readiness_and_unit_ci_exercise_the_offline_validator():
    import yaml

    for filename, job_name in (('agentic-readiness.yml', 'readiness'), ('unit-tests.yml', 'worker-validation')):
        job = yaml.safe_load(source(filename))['jobs'][job_name]
        commands = '\n'.join(step.get('run', '') for step in job['steps'])
        assert 'agentic_worker.py stage' in commands
        assert 'check_agentic_sandbox.py' in commands
        assert 'agentic_worker.py canary' in commands
        assert commands.index('agentic_worker.py stage') < commands.index('docker build')
        assert commands.index('docker build') < commands.index('check_agentic_sandbox.py')
        assert commands.index('check_agentic_sandbox.py') < commands.index('agentic_worker.py canary')
        checkout = next(step for step in job['steps'] if step.get('uses', '').startswith('actions/checkout@'))
        assert checkout['with']['ref'] == '${{ github.sha }}'
        assert checkout['with']['persist-credentials'] is False

    unit_job = yaml.safe_load(source('unit-tests.yml'))['jobs']['worker-validation']
    assert 'secrets.' not in str(unit_job)
    assert 'OPENAI_API_KEY' not in str(unit_job)


@pytest.mark.parametrize(('filename', 'job_name', 'guarded_marker'), [
    ('agentic-worker.yml', 'candidate', 'agentic_worker.py" run'),
    ('agentic-readiness.yml', 'readiness', 'check_agentic_sandbox.py'),
    ('unit-tests.yml', 'worker-validation', 'check_agentic_sandbox.py'),
])
def test_hosted_codex_jobs_toggle_and_restore_apparmor_userns_policy(
    filename, job_name, guarded_marker
):
    import yaml

    steps = yaml.safe_load(source(filename))['jobs'][job_name]['steps']
    permit_index, permit = next(
        (index, step) for index, step in enumerate(steps)
        if 'kernel.apparmor_restrict_unprivileged_userns=0' in step.get('run', '')
    )
    restore_index, restore = next(
        (index, step) for index, step in enumerate(steps)
        if 'kernel.apparmor_restrict_unprivileged_userns=$userns_policy' in step.get('run', '')
    )
    sandbox_index = next(
        index for index, step in enumerate(steps)
        if 'check_agentic_sandbox.py' in step.get('run', '')
    )
    guarded_index = next(
        index for index, step in enumerate(steps)
        if guarded_marker in step.get('run', '')
    )
    assert permit['if'] == "runner.environment == 'github-hosted'"
    assert 'sysctl -n kernel.apparmor_restrict_unprivileged_userns' in permit['run']
    assert restore['if'] == "always() && runner.environment == 'github-hosted'"
    assert permit_index < sandbox_index <= guarded_index < restore_index


def test_nested_validation_deadlines_leave_time_to_report():
    import yaml

    validator = load_source_module(
        'agentic_validator_deadlines', '/opt/validate.py', 'config/agentic/validate.py')
    worker = load_source_module(
        'agentic_worker_deadlines', '/opt/agentic_worker.py', '.github/scripts/agentic_worker.py')

    def job_seconds(filename, job):
        return yaml.safe_load(source(filename))['jobs'][job]['timeout-minutes'] * 60

    # Both suites may use their full deadline and still report within the
    # controller deadline; each job then needs time for setup and artifacts.
    assert worker.VALIDATION_TIMEOUT >= 2 * validator.STAGE_TIMEOUT + 60
    setup = 600
    assert job_seconds('agentic-worker.yml', 'candidate') >= (
        worker.CODEX_TIMEOUT + worker.VALIDATION_TIMEOUT + setup)
    for filename, job in (('agentic-readiness.yml', 'readiness'), ('unit-tests.yml', 'worker-validation')):
        assert job_seconds(filename, job) >= worker.VALIDATION_TIMEOUT + setup


def test_worker_image_tags_and_renovate_sources_match_installed_codex():
    from fnmatch import fnmatch
    import json
    import yaml

    dockerfile = repo_path('config/agentic/Dockerfile').read_text()
    version = re.search(r'@openai/codex@(\d+\.\d+\.\d+)', dockerfile).group(1)
    image = f'neurodesktop-agentic:codex-{version}'
    controller = repo_path('.github/scripts/agentic_worker.py').read_text()
    assert re.search(r'^IMAGE = "([^"]+)"$', controller, re.M).group(1) == image

    config = json.loads(repo_path('renovate.json').read_text())
    manager = next(
        m for m in config['customManagers']
        if m.get('depNameTemplate') == '@openai/codex'
        and '/^config/agentic/Dockerfile$/' in m['managerFilePatterns']
    )
    rule = next(r for r in config['packageRules'] if r.get('groupName') == 'agentic worker image')
    for filename, job_name in (
        ('agentic-readiness.yml', 'readiness'),
        ('agentic-worker.yml', 'candidate'),
        ('unit-tests.yml', 'worker-validation'),
    ):
        job = yaml.safe_load(source(filename))['jobs'][job_name]
        builds = [
            shlex.split(step['run']) for step in job['steps']
            if step.get('run', '').startswith('docker build ')
        ]
        assert len(builds) == 1, filename
        assert builds[0][builds[0].index('--tag') + 1] == image, filename
        path = f'.github/workflows/{filename}'
        assert any(re.search(pattern[1:-1], path) for pattern in manager['managerFilePatterns'])
        assert any(fnmatch(path, pattern) for pattern in rule['matchFileNames'])


@pytest.mark.parametrize(('filename', 'job_name'), [
    ('agentic-readiness.yml', 'readiness'),
    ('unit-tests.yml', 'worker-validation'),
])
def test_canary_jobs_always_clean_up_before_uploading_evidence(filename, job_name):
    import yaml

    steps = yaml.safe_load(source(filename))['jobs'][job_name]['steps']
    cleanup_steps = [
        (index, step) for index, step in enumerate(steps)
        if 'cleanup' in shlex.split(step.get('run', ''))
    ]
    assert len(cleanup_steps) == 1, f'{filename} must have one canary cleanup step'
    cleanup_index, cleanup = cleanup_steps[0]
    assert cleanup['if'] == 'always()'
    assert shlex.split(cleanup['run']) == [
        'python3', '$RUNNER_TEMP/agentic-control/.github/scripts/agentic_worker.py',
        'cleanup', '--directory', '$RUNNER_TEMP/agentic-canary',
    ]
    canary_index = next(
        index for index, step in enumerate(steps)
        if 'canary' in shlex.split(step.get('run', ''))
    )
    upload_index = next(
        index for index, step in enumerate(steps)
        if step.get('uses', '').startswith('actions/upload-artifact@')
    )
    assert canary_index < cleanup_index < upload_index


def test_required_unit_context_gates_both_parallel_suites():
    import yaml

    jobs = yaml.safe_load(source('unit-tests.yml'))['jobs']
    assert jobs['unit-tests']['name'] == 'Checkout unit tests'
    for name in ('unit-tests', 'worker-validation'):
        assert not jobs[name].get('needs')
    gates = [job for job in jobs.values() if job.get('name') == 'pytest tests/unit']
    assert len(gates) == 1
    gate = gates[0]
    assert set(gate['needs']) == {'unit-tests', 'worker-validation'}
    assert gate['if'] == 'always()'
    step, = gate['steps']
    assert step['env'] == {
        'CHECKOUT_RESULT': '${{ needs.unit-tests.result }}',
        'WORKER_RESULT': '${{ needs.worker-validation.result }}',
    }
    assert 'continue-on-error' not in gate
    assert 'continue-on-error' not in step


@pytest.mark.parametrize('checkout', ['success', 'failure', 'cancelled', 'skipped', ''])
@pytest.mark.parametrize('worker', ['success', 'failure', 'cancelled', 'skipped', ''])
def test_required_unit_gate_only_accepts_two_successes(checkout, worker):
    import yaml

    jobs = yaml.safe_load(source('unit-tests.yml'))['jobs']
    gate = next(job for job in jobs.values() if job.get('name') == 'pytest tests/unit')
    step, = gate['steps']

    result = subprocess.run(
        ['bash', '-e', '-o', 'pipefail', '-c', step['run']],
        env={**os.environ, 'CHECKOUT_RESULT': checkout, 'WORKER_RESULT': worker},
        capture_output=True, text=True, timeout=5,
    )

    assert (result.returncode == 0) is (checkout == worker == 'success'), result.stdout + result.stderr


def test_auth_storage_readiness_requires_built_image_but_not_passing_canary():
    import yaml

    steps = yaml.safe_load(source('agentic-readiness.yml'))['jobs']['readiness']['steps']
    auth = next(step for step in steps if 'check_agentic_readiness.py' in step.get('run', ''))
    assert auth['if'] == "${{ !cancelled() && steps.build_worker.outcome == 'success' }}"
    build = next(step for step in steps if step.get('id') == 'build_worker')
    assert 'docker build --tag neurodesktop-agentic:' in build['run']
    assert steps.index(build) < steps.index(auth)


def test_worker_reports_bot_dispatched_operational_failures_from_hosted_job():
    import yaml

    job = yaml.safe_load(source('agentic-worker.yml'))['jobs']['report_failure']
    assert job['runs-on'] == 'ubuntu-latest'
    assert job['needs'] == ['prepare', 'candidate', 'publish']
    condition = job['if']
    assert 'always()' in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "github.triggering_actor == 'github-actions[bot]'" in condition
    for dependency in ('prepare', 'candidate', 'publish'):
        assert f"needs.{dependency}.result == 'failure'" in condition
    assert job['permissions'] == {
        'contents': 'read',
        'actions': 'read',
        'issues': 'write',
        'pull-requests': 'read',
    }
    assert 'secrets.' not in str(job)
    checkout = next(step for step in job['steps'] if step.get('uses', '').startswith('actions/checkout@'))
    assert checkout['with']['ref'] == '${{ github.event.repository.default_branch }}'
    assert checkout['with']['persist-credentials'] is False
    report_step = next(step for step in job['steps'] if step.get('uses', '').startswith('actions/github-script@'))
    assert report_step['env'] == {
        'TASK_KIND': '${{ inputs.kind }}',
        'TASK_SUBJECT': '${{ inputs.subject }}',
    }
    assert 'reportOperationalRunFailure' in report_step['with']['script']
