import importlib.util
import json
import os
import socket
import subprocess
import sys
import time

import pytest
import requests

from testlib import repo_path

CLI = repo_path('scripts/check_fsl_notebook.py')


def _load_cli_module():
    spec = importlib.util.spec_from_file_location('check_fsl_notebook', CLI)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

@pytest.fixture(scope='module', params=['modern', 'legacy'])
def server(tmp_path_factory, request):
    directory = tmp_path_factory.mktemp('fsl-jupyter')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    token = 'local-acceptance-secret'
    data = directory / 'jupyter-data' / 'kernels' / 'python3'
    data.mkdir(parents=True)
    (data / 'kernel.json').write_text(json.dumps({'argv': [sys.executable, '-m',
        'ipykernel_launcher', '-f', '{connection_file}'], 'display_name': 'Python 3',
        'language': 'python'}))
    process = subprocess.Popen([
        sys.executable, '-m', 'jupyter_server', '--no-browser', '--allow-root',
        f'--ServerApp.port={port}', '--ServerApp.port_retries=0',
        '--ServerApp.base_url=/acceptance/', f'--ServerApp.root_dir={directory}',
        f'--IdentityProvider.token={token}',
        # The trash may be unwritable for a temporary directory on another mount.
        '--FileContentsManager.delete_to_trash=False',
        *(['--ZMQChannelsWebsocketConnection.kernel_ws_protocol=']
          if request.param == 'legacy' else []),
    ], env={**os.environ, 'JUPYTER_DATA_DIR': str(directory / 'jupyter-data')},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f'http://127.0.0.1:{port}/acceptance/'
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail('local Jupyter exited during startup')
            try:
                if requests.get(url + 'api', headers={'Authorization': f'token {token}'}, timeout=.2).ok:
                    break
            except requests.RequestException:
                pass
            time.sleep(.1)
        else:
            pytest.fail('local Jupyter did not become ready')
        yield url, token, directory
    finally:
        process.terminate()
        process.wait(timeout=15)


def run_cells(server, tmp_path, sources, timeout='20'):
    notebook = {'nbformat': 4, 'nbformat_minor': 5, 'metadata': {'kernelspec': {
        'name': 'python3', 'display_name': 'Python 3', 'language': 'python'}},
        'cells': [{'cell_type': 'code', 'id': f'acceptance-{index}', 'metadata': {},
                   'source': source, 'execution_count': None, 'outputs': []}
                  for index, source in enumerate(sources)]}
    fixture = tmp_path / 'input.json'
    fixture.write_text(json.dumps(notebook))
    url, token, _ = server
    env = {**os.environ, 'USER_TOKEN': token}
    return subprocess.run([sys.executable, str(CLI), '--server-url', url,
                           '--notebook', str(fixture), '--timeout', str(timeout),
                           '--evidence-dir', str(tmp_path / 'evidence')],
                          env=env, capture_output=True, text=True, timeout=40)


def run_notebook(server, tmp_path, source):
    return run_cells(server, tmp_path, [source])


@pytest.mark.parametrize('notebook', ['phantom', 'course'])
def test_missing_fsl_fails_in_the_module_cell(server, tmp_path, notebook):
    if notebook == 'phantom':
        path = repo_path('tests/container/fixtures/fsl-bet/anatomical-phantom.ipynb')
        case = json.loads(path.read_text())
    else:
        case = _load_cli_module().science_notebook()
    # The notebook loader can report an unknown version without raising.
    setup = """import os, sys, types
async def load(name):
    os.environ['LOADEDMODULES'] = name + '0'
    return 'unknown module'
sys.modules['module'] = types.SimpleNamespace(load=load)"""
    result = run_cells(server, tmp_path, [setup, case['cells'][0]['source']])
    assert result.returncode == 1
    assert 'cell 2 failed: AssertionError: Could not load fsl/' in result.stderr


def test_failed_command_cannot_pass_by_printing_success(server, tmp_path):
    result = run_notebook(server, tmp_path,
        "import subprocess\nprint('All steps completed structural_brain')\n"
        "subprocess.run(['sh', '-c', 'echo success; exit 7'], check=True)")
    assert result.returncode != 0
    assert 'local-acceptance-secret' not in result.stdout + result.stderr
    assert 'cell 1 failed: CalledProcessError:' in result.stderr
    assert not (tmp_path / 'evidence/executed.ipynb').exists()
    failed = json.loads((tmp_path / 'evidence/failed.ipynb').read_text())
    assert any(
        output.get('output_type') == 'error' and output.get('ename') == 'CalledProcessError'
        for output in failed['cells'][0]['outputs']
    )


def test_failed_cell_reports_sanitized_diagnostic_and_writes_failed_evidence(server, tmp_path):
    result = run_cells(server, tmp_path, [
        "print('cell-one-ok')",
        "import sys\n"
        "print('stderr-clue local-acceptance-secret', file=sys.stderr)\n"
        "raise RuntimeError('boom \\x1b[31mlocal-acceptance-secret\\x1b[0m\\n\\r\\x07 ' + 'x' * 400)",
    ])
    assert result.returncode == 1
    assert 'local-acceptance-secret' not in result.stdout + result.stderr
    stderr_line = result.stderr.strip()
    assert '\n' not in stderr_line
    assert '\r' not in stderr_line
    assert '\x1b' not in stderr_line
    assert all(ord(ch) >= 0x20 and not (0x7F <= ord(ch) <= 0x9F) for ch in stderr_line)
    assert len(stderr_line) <= 300
    assert stderr_line.startswith('cell 2 failed: RuntimeError: boom [REDACTED]')
    assert stderr_line.endswith('...')
    assert not (tmp_path / 'evidence/executed.ipynb').exists()
    failed_path = tmp_path / 'evidence/failed.ipynb'
    assert failed_path.is_file()
    failed_raw = failed_path.read_text()
    assert 'local-acceptance-secret' not in failed_raw
    failed = json.loads(failed_raw)
    assert failed['cells'][0]['execution_count'] == 1
    assert failed['cells'][0]['outputs'][0]['text'] == 'cell-one-ok\n'
    error_outputs = [
        output for output in failed['cells'][1]['outputs']
        if output.get('output_type') == 'error'
    ]
    assert len(error_outputs) == 1
    assert error_outputs[0]['ename'] == 'RuntimeError'
    assert error_outputs[0]['traceback']
    stderr_outputs = [
        output for output in failed['cells'][1]['outputs']
        if output.get('output_type') == 'stream' and output.get('name') == 'stderr'
    ]
    assert any('[REDACTED]' in output.get('text', '') for output in stderr_outputs)


def test_success_is_saved_and_retrieved_with_real_execution(server, tmp_path):
    result = run_notebook(server, tmp_path, "print('computed', 6 * 7)")
    assert result.returncode == 0, result.stderr
    saved = json.loads((tmp_path / 'evidence/executed.ipynb').read_text())
    assert saved['cells'][0]['execution_count'] == 1
    assert saved['cells'][0]['outputs'][0]['text'] == 'computed 42\n'
    url, token, _ = server
    assert requests.get(url + 'api/kernels', headers={'Authorization': 'token ' + token}).json() == []


def test_unexecuted_notebook_with_success_in_source_fails(tmp_path):
    fixture = tmp_path / 'source-only.ipynb'
    fixture.write_text(json.dumps({'cells': [{'cell_type': 'code',
        'source': "print('All steps completed structural_brain')", 'execution_count': None,
        'outputs': []}]}))
    result = subprocess.run([sys.executable, str(CLI), '--validate-notebook', str(fixture),
        '--expected-notebook', str(fixture)], capture_output=True, text=True)
    assert result.returncode != 0
    assert 'was not executed' in result.stderr


@pytest.mark.parametrize(('corruption', 'error'), [
    (None, None),
    ('error-output', 'saved notebook cell 2 contains an error'),
    ('repeated-count', 'saved notebook cell 2 execution result differs'),
    ('changed-source', 'saved notebook cell 2 differs'),
])
def test_saved_notebook_preserves_executed_cells(tmp_path, corruption, error):
    expected = {'cells': [{'cell_type': 'code', 'source': 'print(42)',
        'execution_count': 1, 'outputs': [{'output_type': 'stream', 'name': 'stdout',
                                         'text': '42\n'}]},
        {'cell_type': 'code', 'source': 'print(43)', 'execution_count': 2,
         'outputs': [{'output_type': 'stream', 'name': 'stdout', 'text': '43\n'}]}]}
    saved = json.loads(json.dumps(expected))
    if corruption == 'error-output':
        saved['cells'][1]['outputs'] = [{'output_type': 'error', 'ename': 'CalledProcessError',
            'evalue': 'failed', 'traceback': []}]
    elif corruption == 'repeated-count':
        saved['cells'][1]['execution_count'] = 1
    elif corruption == 'changed-source':
        saved['cells'][1]['source'] = "print('All steps completed')"
    original = tmp_path / 'expected.ipynb'
    artifact = tmp_path / 'saved.ipynb'
    original.write_text(json.dumps(expected))
    artifact.write_text(json.dumps(saved))
    result = subprocess.run([sys.executable, str(CLI), '--validate-notebook', str(artifact),
        '--expected-notebook', str(original)], capture_output=True, text=True)
    assert result.returncode == (1 if error else 0), result.stderr
    if error:
        assert result.stderr.strip() == error


def test_stdout_before_timeout_does_not_establish_completion(server, tmp_path):
    notebook = tmp_path / 'sleep.ipynb'
    notebook.write_text(json.dumps({'metadata': {'kernelspec': {'name': 'python3'}},
        'cells': [{'cell_type': 'code', 'source': "import time\nprint('All steps completed')\ntime.sleep(10)",
                   'execution_count': None, 'outputs': []}]}))
    url, token, _ = server
    result = subprocess.run([sys.executable, str(CLI), '--server-url', url,
        '--notebook', str(notebook), '--timeout', '2', '--evidence-dir', str(tmp_path / 'evidence')],
        env={**os.environ, 'USER_TOKEN': token}, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert result.stderr.strip() == 'cell 1 timed out'
    assert not (tmp_path / 'evidence/executed.ipynb').exists()
    failed = json.loads((tmp_path / 'evidence/failed.ipynb').read_text())
    assert any(
        output.get('output_type') == 'stream' and 'All steps completed' in output.get('text', '')
        for output in failed['cells'][0]['outputs']
    )


def test_binary_widget_traffic_does_not_break_notebook_execution(server, tmp_path):
    result = run_notebook(server, tmp_path,
        "kernel = get_ipython().kernel\n"
        "kernel.session.send(kernel.iopub_socket, 'comm_msg', "
        "content={'comm_id': 'acceptance', 'data': {}}, "
        "parent=kernel.get_parent(), buffers=[b'\\xff\\x00'])\nprint(42)")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('corruption', ['erased-outputs', 'changed-output', 'changed-count'])
def test_saved_results_must_match_the_executed_notebook(tmp_path, corruption):
    expected = {'cells': [{'cell_type': 'code', 'source': 'print(6 * 7)',
        'execution_count': 1, 'outputs': [{'output_type': 'stream', 'name': 'stdout',
                                          'text': '42\n'}]}]}
    saved = json.loads(json.dumps(expected))
    if corruption == 'erased-outputs':
        saved['cells'][0]['outputs'] = []
    elif corruption == 'changed-output':
        saved['cells'][0]['outputs'][0]['text'] = '99\n'
    else:
        saved['cells'][0]['execution_count'] = 2
    original = tmp_path / 'executed.ipynb'
    artifact = tmp_path / 'saved.ipynb'
    original.write_text(json.dumps(expected))
    artifact.write_text(json.dumps(saved))
    result = subprocess.run([sys.executable, str(CLI), '--validate-notebook', str(artifact),
        '--expected-notebook', str(original)], capture_output=True, text=True)
    assert result.returncode == 1
    assert 'execution result differs' in result.stderr


def test_format_cell_failure_handles_reply_only_errors_aborts_and_stderr():
    cli = _load_cli_module()
    assert cli._format_cell_failure(
        2,
        {'outputs': [{'output_type': 'stream', 'name': 'stderr', 'text': ['tar: ', 'unexpected EOF\n']}]},
        {'status': 'error', 'ename': 'CalledProcessError', 'evalue': 'exit 2'},
    ) == 'cell 2 failed: CalledProcessError: exit 2 (stderr: tar: unexpected EOF)'
    assert cli._format_cell_failure(
        3,
        {'outputs': []},
        {'status': 'abort', 'ename': None, 'evalue': None},
    ) == 'cell 3 failed: status=abort'
    assert cli._format_cell_failure(
        4,
        {'outputs': []},
        {'status': 'ok'},
    ) == 'cell 4 failed'
    redacted = cli._redact_value(
        {'a': 'top-secret', 'b': ['nested top-secret', 7]},
        'top-secret',
    )
    assert redacted == {'a': '[REDACTED]', 'b': ['nested [REDACTED]', 7]}
