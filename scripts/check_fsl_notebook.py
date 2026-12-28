#!/usr/bin/env python3
"""Execute and verify a notebook using authenticated Jupyter kernel/Contents APIs."""
import argparse
import json
import os
from pathlib import Path
import re
import struct
import sys
import time
from urllib.parse import quote, urlsplit, urlunsplit
import uuid

import requests
import websocket


class AcceptanceError(Exception):
    pass


ANSI_ESCAPE_RE = re.compile(
    r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])'
)
CONTROL_CHAR_RE = re.compile(r'[\x00-\x1f\x7f-\x9f]+')
MAX_DIAGNOSTIC_LENGTH = 300


def _sanitize_diagnostic(text, token=''):
    if not isinstance(text, str):
        text = str(text)
    text = ANSI_ESCAPE_RE.sub('', text)
    if token:
        text = text.replace(token, '[REDACTED]')
    text = CONTROL_CHAR_RE.sub(' ', text)
    if token:
        text = text.replace(token, '[REDACTED]')
    return ' '.join(text.split())


def _output_text(output):
    text = output.get('text')
    if isinstance(text, list):
        return ''.join(str(part) for part in text)
    return '' if text is None else str(text)


def _format_cell_failure(index, cell, reply, token=''):
    prefix = f'cell {index} failed'
    outputs = [output for output in cell.get('outputs', []) if isinstance(output, dict)]
    error_output = next(
        (output for output in outputs if output.get('output_type') == 'error'),
        None,
    )
    reply_dict = reply if isinstance(reply, dict) else {}
    ename = _sanitize_diagnostic(
        (error_output.get('ename') if error_output else None)
        or reply_dict.get('ename')
        or '',
        token,
    )
    evalue = _sanitize_diagnostic(
        (error_output.get('evalue') if error_output else None)
        or reply_dict.get('evalue')
        or '',
        token,
    )
    detail = ''
    if ename and evalue:
        detail = f'{ename}: {evalue}'
    elif ename or evalue:
        detail = ename or evalue
    elif reply_dict.get('status') and reply_dict.get('status') != 'ok':
        status = _sanitize_diagnostic(reply_dict['status'], token)
        if status:
            detail = f'status={status}'

    stderr_text = _sanitize_diagnostic(
        ' '.join(
            _output_text(output)
            for output in outputs
            if output.get('output_type') == 'stream' and output.get('name') == 'stderr'
        ),
        token,
    )
    if stderr_text and stderr_text not in detail:
        detail = f'{detail} (stderr: {stderr_text})' if detail else f'stderr: {stderr_text}'

    if not detail:
        return prefix
    message = f'{prefix}: {detail}'
    if len(message) > MAX_DIAGNOSTIC_LENGTH:
        return message[: MAX_DIAGNOSTIC_LENGTH - 3].rstrip() + '...'
    return message


def _redact_value(value, token):
    if not token:
        return value
    if isinstance(value, str):
        return value.replace(token, '[REDACTED]')
    if isinstance(value, list):
        return [_redact_value(item, token) for item in value]
    if isinstance(value, dict):
        return {
            _redact_value(key, token): _redact_value(item, token)
            for key, item in value.items()
        }
    return value


def _write_failed_evidence(evidence, notebook, token):
    try:
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / 'failed.ipynb').write_text(
            json.dumps(_redact_value(notebook, token), indent=2)
        )
    except OSError:
        pass


class Jupyter:
    def __init__(self, url, token):
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or parsed.query:
            raise AcceptanceError('server URL must be credential-free HTTP(S)')
        if parsed.scheme == 'http' and parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
            raise AcceptanceError('remote Jupyter requires HTTPS')
        self.url = url.rstrip('/') + '/'
        self.session = requests.Session()
        self.session.headers['Authorization'] = 'token ' + token
        self.token = token

    def request(self, method, path, body=None):
        try:
            response = self.session.request(method, self.url + path, json=body, timeout=60, allow_redirects=False)
        except requests.RequestException:
            raise AcceptanceError('Jupyter HTTP transport failed') from None
        if method == 'DELETE' and response.status_code == 404:
            return None
        if not 200 <= response.status_code < 300:
            raise AcceptanceError(f'Jupyter {method} request failed with HTTP {response.status_code}')
        if response.content:
            try:
                return response.json()
            except ValueError:
                raise AcceptanceError('Jupyter returned invalid JSON') from None

    def execute(self, notebook, timeout):
        kernel = self.request('POST', 'api/kernels', {'name': notebook['metadata']['kernelspec']['name']})
        kernel_path = 'api/kernels/' + quote(kernel['id'], safe='')
        connection = None
        try:
            parsed = urlsplit(self.url + kernel_path + '/channels')
            ws_url = urlunsplit(parsed._replace(scheme='wss' if parsed.scheme == 'https' else 'ws'))
            try:
                connection = websocket.create_connection(ws_url,
                    header={'Authorization': 'token ' + self.token}, timeout=timeout, redirect_limit=0,
                    subprotocols=['v1.kernel.websocket.jupyter.org'])
            except websocket.WebSocketException:
                connection = websocket.create_connection(ws_url,
                    header={'Authorization': 'token ' + self.token}, timeout=timeout, redirect_limit=0)
            protocol = connection.getsubprotocol()
            for index, cell in enumerate(notebook['cells'], 1):
                if cell['cell_type'] != 'code':
                    continue
                message_id = uuid.uuid4().hex
                request = {'header': {'msg_id': message_id, 'username': 'acceptance',
                    'session': uuid.uuid4().hex, 'msg_type': 'execute_request', 'version': '5.3'},
                    'parent_header': {}, 'metadata': {}, 'channel': 'shell',
                    'content': {'code': ''.join(cell['source']), 'silent': False,
                        'store_history': True, 'user_expressions': {}, 'allow_stdin': False,
                        'stop_on_error': True}}
                if protocol == 'v1.kernel.websocket.jupyter.org':
                    parts = [b'shell'] + [json.dumps(request[key]).encode()
                        for key in ('header', 'parent_header', 'metadata', 'content')]
                    offsets = [8 * (len(parts) + 2)]
                    for part in parts:
                        offsets.append(offsets[-1] + len(part))
                    frame = b''.join([len(offsets).to_bytes(8, 'little'),
                        *[offset.to_bytes(8, 'little') for offset in offsets], *parts])
                    connection.send_binary(frame)
                else:
                    connection.send(json.dumps(request))
                cell['outputs'] = []
                reply = None
                idle = False
                deadline = time.monotonic() + timeout
                while reply is None or not idle:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AcceptanceError(f'cell {index} timed out')
                    connection.settimeout(remaining)
                    try:
                        frame = connection.recv()
                    except (websocket.WebSocketTimeoutException, TimeoutError):
                        raise AcceptanceError(f'cell {index} timed out') from None
                    if protocol == 'v1.kernel.websocket.jupyter.org':
                        parts = int.from_bytes(frame[:8], 'little')
                        if not 6 <= parts < len(frame) // 8:
                            raise ValueError('invalid binary kernel frame')
                        offsets = [int.from_bytes(frame[8 * (i + 1):8 * (i + 2)], 'little')
                            for i in range(parts)]
                        if offsets[0] != 8 * (parts + 1) or offsets[-1] != len(frame) or offsets != sorted(offsets):
                            raise ValueError('invalid binary kernel offsets')
                        message = {'channel': frame[offsets[0]:offsets[1]].decode()}
                        for i, key in enumerate(('header', 'parent_header', 'metadata', 'content'), 1):
                            message[key] = json.loads(frame[offsets[i]:offsets[i + 1]])
                    else:
                        if isinstance(frame, bytes):
                            if len(frame) < 8:
                                raise ValueError('invalid binary kernel frame')
                            parts = struct.unpack('!I', frame[:4])[0]
                            if not 1 <= parts < len(frame) // 4:
                                raise ValueError('invalid binary kernel frame')
                            start = struct.unpack('!I', frame[4:8])[0]
                            end = struct.unpack('!I', frame[8:12])[0] if parts > 1 else len(frame)
                            if not 4 * (parts + 1) <= start <= end <= len(frame):
                                raise ValueError('invalid binary kernel offsets')
                            frame = frame[start:end]
                        message = json.loads(frame)
                    if message.get('parent_header', {}).get('msg_id') != message_id:
                        continue
                    kind = message['header']['msg_type']
                    content = message['content']
                    if kind == 'execute_reply' and message.get('channel') == 'shell':
                        reply = content
                        cell['execution_count'] = content.get('execution_count')
                    elif kind == 'status' and content['execution_state'] == 'idle':
                        idle = True
                    elif kind in ('stream', 'display_data', 'execute_result', 'error'):
                        output = {'output_type': kind, **content}
                        if kind in ('display_data', 'execute_result'):
                            output.pop('transient', None)
                        cell['outputs'].append(output)
                    elif kind == 'clear_output':
                        cell['outputs'] = []
                if reply['status'] != 'ok' or any(o['output_type'] == 'error' for o in cell['outputs']):
                    if reply.get('status') == 'error' and not any(
                        o['output_type'] == 'error' for o in cell['outputs']
                    ):
                        cell['outputs'].append({
                            'output_type': 'error',
                            'ename': reply.get('ename') or '',
                            'evalue': reply.get('evalue') or '',
                            'traceback': reply.get('traceback') or [],
                        })
                    raise AcceptanceError(_format_cell_failure(index, cell, reply, self.token))
        except (websocket.WebSocketException, ValueError, KeyError, TypeError,
                IndexError, AttributeError, struct.error) as error:
            detail = str(error) if str(error) in ('invalid binary kernel frame', 'invalid binary kernel offsets') else type(error).__name__
            raise AcceptanceError(f'Jupyter kernel protocol failed ({detail})') from None
        finally:
            if connection is not None:
                connection.close()
            failing = sys.exc_info()[0] is not None
            try:
                self.request('DELETE', kernel_path)
            except AcceptanceError:
                if not failing:
                    raise


def validate_notebook(notebook, expected):
    cells = notebook.get('cells', [])
    if len(cells) != len(expected['cells']):
        raise AcceptanceError('saved notebook cell count differs')
    counts = []
    for index, (cell, original) in enumerate(zip(cells, expected['cells'], strict=True), 1):
        if cell.get('cell_type') != original['cell_type'] or ''.join(cell.get('source', [])) != ''.join(original['source']):
            raise AcceptanceError(f'saved notebook cell {index} differs')
        if cell['cell_type'] == 'code':
            count = cell.get('execution_count')
            if type(count) is not int or count < 1:
                raise AcceptanceError(f'saved notebook cell {index} was not executed')
            if any(output.get('output_type') == 'error' for output in cell.get('outputs', [])):
                raise AcceptanceError(f'saved notebook cell {index} contains an error')
            if count != original.get('execution_count') or cell.get('outputs', []) != original.get('outputs', []):
                raise AcceptanceError(f'saved notebook cell {index} execution result differs')
            counts.append(count)
    if not counts or counts != sorted(set(counts)):
        raise AcceptanceError('saved notebook execution counts are invalid')


def run(url, token, notebook, output_name, timeout, evidence):
    client = Jupyter(url, token)
    path = 'api/contents/' + quote(output_name, safe='')
    failure_artifact = None
    try:
        response = client.session.delete(client.url + path, timeout=60, allow_redirects=False)
        if response.status_code not in (204, 404):
            raise AcceptanceError('could not remove previous notebook')
        failure_artifact = notebook
        client.execute(notebook, timeout)
        expected = json.loads(json.dumps(notebook))
        client.request('PUT', path, {'type': 'notebook', 'format': 'json', 'content': notebook})
        saved = client.request('GET', path)['content']
        failure_artifact = saved
        validate_notebook(saved, expected)
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / 'executed.ipynb').write_text(json.dumps(saved, indent=2))
        print('Notebook executed and verified through the Contents API')
    except AcceptanceError:
        if failure_artifact is not None:
            _write_failed_evidence(evidence, failure_artifact, token)
        raise
    finally:
        failing = sys.exc_info()[0] is not None
        try:
            client.request('DELETE', path)
        except AcceptanceError:
            if not failing:
                raise
        finally:
            client.session.close()


def science_notebook():
    sources = [
        'import module, os\nfsl = "fsl/6.0.7.24"\nawait module.load(fsl)\n'
        'assert fsl in os.environ.get("LOADEDMODULES", "").split(":"), f"Could not load {fsl}"',
        'import tempfile, pathlib, urllib.request, shutil, subprocess\n'
        'work = pathlib.Path(tempfile.mkdtemp(prefix="neurodesktop-bet-"))\n'
        'archive = work / "preCourse.tar.gz"\n'
        'with urllib.request.urlopen("https://fsl.fmrib.ox.ac.uk/fslcourse/downloads/preCourse.tar.gz", timeout=120) as response, archive.open("wb") as target:\n'
        '    shutil.copyfileobj(response, target)\n'
        'subprocess.run(["tar", "-xzf", str(archive), "-C", str(work)], check=True, timeout=120)\n'
        'image = work / "fsl_course_data/intro/structural.nii.gz"\n'
        'assert image.is_file(), "course structural image missing"',
        'brain = work / "structural_brain.nii.gz"\n'
        'mask = work / "structural_brain_mask.nii.gz"\n'
        'subprocess.run(["bet", str(image), str(brain), "-m", "-s"], check=True, timeout=900)',
        Path(__file__).with_name('validate_fsl_bet.py').read_text().split('\ndef main():')[0]
        + '\nprint(json.dumps(validate(image, brain, mask), sort_keys=True))',
        'shutil.rmtree(work)',
    ]
    return {'nbformat': 4, 'nbformat_minor': 5, 'metadata': {'kernelspec': {
        'name': 'python3', 'display_name': 'Python 3', 'language': 'python'}},
        'cells': [{'cell_type': 'code', 'id': f'bet-{index}', 'metadata': {},
            'source': source, 'execution_count': None, 'outputs': []}
            for index, source in enumerate(sources)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server-url')
    parser.add_argument('--validate-notebook', type=Path)
    parser.add_argument('--expected-notebook', type=Path)
    parser.add_argument('--notebook', type=Path)
    parser.add_argument('--output-name', default='FSL_course_bet_test_output.ipynb')
    parser.add_argument('--timeout', type=float, default=1200)
    parser.add_argument('--evidence-dir', type=Path, default=Path('fsl-evidence'))
    args = parser.parse_args()
    try:
        if args.validate_notebook:
            if not args.expected_notebook:
                raise AcceptanceError('--expected-notebook is required')
            validate_notebook(json.loads(args.validate_notebook.read_text()),
                json.loads(args.expected_notebook.read_text()))
            return 0
        if not args.server_url:
            raise AcceptanceError('--server-url is required')
        token = os.environ.get('USER_TOKEN', '')
        if not token:
            raise AcceptanceError('USER_TOKEN is required')
        notebook = json.loads(args.notebook.read_text()) if args.notebook else science_notebook()
        run(args.server_url, token, notebook, args.output_name,
            args.timeout, args.evidence_dir)
    except (AcceptanceError, requests.RequestException):
        error = sys.exc_info()[1]
        print(str(error) if isinstance(error, AcceptanceError) else 'Jupyter transport failed', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
