"""Exercise the guided linking lifecycle without accounts or outbound traffic."""
import asyncio
import json
import sqlite3
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from testlib import repo_path

sys.path.insert(0, str(repo_path('extensions/t3-code-server')))
from neurodesk_t3_code.connect import ConnectManager, ConnectError, RoutePending
from tornado.web import HTTPError


@pytest.fixture
def manager(tmp_path):
    service = SimpleNamespace(policy=SimpleNamespace(base_dir=tmp_path),
                              close=AsyncMock(), start=lambda: None, wait_ready=AsyncMock())
    return ConnectManager(service)


def run(coroutine):
    return asyncio.run(coroutine)


def test_only_device_code_is_exposed(manager):
    manager.authorization_line('  https://accounts.t3.codes/device?user_code=ABCD-EFGH\n')
    manager.authorization_line('access_token=secret\n')
    assert manager.code is None
    manager.authorization_line('Confirm this code when asked: ABCD-EFGH\n')
    manager.authorization_line('Waiting for approval (expires in 10 min). Press Ctrl+C to cancel.\n')
    assert manager.snapshot()['verification_url'] == 'https://accounts.t3.codes/device'
    assert manager.code == 'ABCD-EFGH'
    assert manager.expires_at > time.time()
    assert 'secret' not in json.dumps(manager.snapshot())
    manager.set_state('connecting', 'Connecting')
    assert manager.code is manager.expires_at is None


def test_link_waits_for_idle_then_restarts_and_checks_route(manager, monkeypatch):
    async def scenario():
        states = iter([{'relayClient': {'status': 'available'}}, {'desired': True, 'authenticated': True, 'linked': False}])
        manager.saved_status = AsyncMock(side_effect=lambda: next(states))
        manager._process = AsyncMock(return_value=b'')
        checks = iter([True, False])
        manager.active_chats = lambda: next(checks)
        async def sleep(_):
            assert manager.state == 'waiting_idle'
            manager.service.close.assert_not_awaited()
        monkeypatch.setattr('neurodesk_t3_code.connect.asyncio.sleep', sleep)
        manager._wait_reachable = AsyncMock()
        await manager._link()
        manager.service.close.assert_awaited_once()
        manager.service.wait_ready.assert_awaited_once()
        manager._wait_reachable.assert_awaited_once()
    run(scenario())


def test_retry_saved_link_does_not_restart(manager):
    async def scenario():
        manager.saved_status = AsyncMock(return_value={'relayClient': {'status': 'available'}, 'desired': True, 'authenticated': True, 'linked': True})
        manager._process = AsyncMock(return_value=b'')
        manager._wait_reachable = AsyncMock()
        await manager._link()
        manager.service.close.assert_not_awaited()
        manager._wait_reachable.assert_awaited_once()
    run(scenario())


def test_restore_checks_reachability_without_reauthorizing(manager):
    async def scenario():
        manager.saved_status = AsyncMock(return_value={'desired': True, 'authenticated': True})
        manager._wait_reachable = AsyncMock()
        manager._process = AsyncMock()
        await manager.restore()
        await manager.task
        manager._wait_reachable.assert_awaited_once()
        manager._process.assert_not_awaited()
    run(scenario())


def test_restore_rechecks_after_a_retried_sidecar_but_never_interrupts_a_task(manager):
    """Retry SciGent restores again; the first startup's finished check must not block it."""
    async def scenario():
        manager.saved_status = AsyncMock(return_value={'desired': True, 'authenticated': True})
        manager._wait_reachable = AsyncMock()
        await manager.restore()
        await manager.task
        await manager.restore()
        await manager.task
        assert manager._wait_reachable.await_count == 2

        release = asyncio.Event()
        async def blocked():
            await release.wait()
        manager._wait_reachable = AsyncMock(side_effect=blocked)
        await manager.restore()
        active = manager.task
        await asyncio.sleep(0)
        await manager.restore()
        assert manager.task is active, 'an active check is left alone'
        release.set()
        await active
        manager._wait_reachable.assert_awaited_once()
    run(scenario())


def test_busy_actions_and_cancellation(manager):
    async def scenario():
        stopped = asyncio.Event()
        async def link():
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        manager._link = link
        await manager.action('link')
        await asyncio.sleep(0)
        with pytest.raises(HTTPError) as error:
            await manager.action('link')
        assert error.value.status_code == 409
        await manager.action('cancel')
        assert stopped.is_set()
        assert manager.state == 'idle'
        with pytest.raises(HTTPError):
            await manager.action('shell')
    run(scenario())


def test_errors_expiry_and_success_clear_code(manager):
    async def scenario():
        manager.code = 'ABCD-EFGH'
        await manager._run(AsyncMock(side_effect=TimeoutError()))
        assert manager.state == 'expired' and manager.code is None
        await manager._run(AsyncMock(side_effect=ValueError('secret-token')))
        assert manager.state == 'error' and 'secret-token' not in manager.message
    run(scenario())


def test_route_delay_is_not_reported_as_ready(manager, monkeypatch):
    async def scenario():
        manager.reachable = AsyncMock(side_effect=[False, True])
        async def sleep(_):
            assert manager.state == 'connecting'
        monkeypatch.setattr('neurodesk_t3_code.connect.asyncio.sleep', sleep)
        await manager._wait_reachable()
        assert manager.state == 'ready'
        assert manager.reachable.await_count == 2
    run(scenario())


def test_route_timeout_retains_saved_link(manager, monkeypatch):
    monkeypatch.setattr('neurodesk_t3_code.connect.ROUTE_TIMEOUT', 0)
    with pytest.raises(ConnectError, match='link is saved'):
        run(manager._wait_reachable())
    manager.service.close.assert_not_awaited()


def test_active_chat_check_fails_closed(manager):
    assert manager.active_chats()
    path = manager.service.policy.base_dir / 'userdata'
    path.mkdir()
    # A legacy V1 database does not satisfy the V2 restart-safety check.
    with sqlite3.connect(path / 'state.sqlite') as db:
        db.execute('CREATE TABLE projection_thread_sessions(status TEXT, active_turn_id TEXT)')
        db.execute("INSERT INTO projection_thread_sessions VALUES ('ready', NULL)")
    assert manager.active_chats()
    # Missing V2 tables also fail closed.
    with sqlite3.connect(path / 'statev2.sqlite') as db:
        db.execute('PRAGMA journal_mode = WAL')
        db.execute('CREATE TABLE projection_thread_sessions(status TEXT, active_turn_id TEXT)')
    assert manager.active_chats()
    with sqlite3.connect(path / 'statev2.sqlite') as db:
        db.execute('CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, deleted_at TEXT)')
        db.execute('CREATE TABLE orchestration_v2_projection_runs(run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, status TEXT NOT NULL)')
        db.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t-live', NULL)")
        db.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t-deleted', '2026-01-01T00:00:00Z')")
        # Active runs on soft-deleted threads and non-active statuses must not block restarts.
        db.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r-del', 't-deleted', 'running')")
        for index, status in enumerate(('completed', 'interrupted', 'failed', 'cancelled', 'rolled_back', 'queued')):
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?, 't-live', ?)", (f'r-idle-{index}', status))
    assert not manager.active_chats()
    for status in ('preparing', 'starting', 'running', 'waiting'):
        with sqlite3.connect(path / 'statev2.sqlite') as db:
            db.execute("INSERT OR REPLACE INTO orchestration_v2_projection_runs VALUES ('r-active', 't-live', ?)", (status,))
        assert manager.active_chats(), status
    with sqlite3.connect(path / 'statev2.sqlite') as db:
        db.execute("UPDATE orchestration_v2_projection_runs SET status = 'completed' WHERE run_id = 'r-active'")
    assert not manager.active_chats()


def test_readiness_never_sends_oauth_token_to_environment(manager):
    state = manager.service.policy.base_dir / 'userdata'
    (state / 'secrets').mkdir(parents=True)
    (state / 'environment-id').write_text('env-1')
    (state / 'secrets/cloud-cli-oauth-token.bin').write_text(json.dumps({'accessToken':'private', 'expiresAtEpochMs':time.time()*1000+60000}))
    async def scenario():
        manager._json = AsyncMock(side_effect=[{'environments': [{'environmentId':'env-1','label':'Neurodesk','endpoint':{'httpBaseUrl':'https://example.t3.codes/'}}]}, {'authenticated':False}])
        assert await manager.reachable()
        assert manager._json.call_args_list[0].kwargs == {'token':'private'}
        assert manager._json.call_args_list[1].kwargs == {}
        assert manager.label == 'Neurodesk'
        assert 'private' not in json.dumps(manager.snapshot())
    run(scenario())


def test_disconnect_requires_verified_removal(manager):
    async def scenario():
        manager._process = AsyncMock(return_value=b'')
        manager.saved_status = AsyncMock(return_value={'desired':True, 'linked':True})
        with pytest.raises(ConnectError, match='not completed'):
            await manager._unlink()
        manager.saved_status.return_value = {'desired':False, 'linked':False}
        await manager._unlink()
        assert manager.state == 'idle'
    run(scenario())


def test_device_cli_is_bounded_and_killed_on_cancel(manager, tmp_path, monkeypatch):
    import os
    executable = tmp_path / 't3'
    executable.write_text('#!/usr/bin/env python3\nimport time\nprint("Confirm this code when asked: ABCD-EFGH", flush=True)\ntime.sleep(60)\n')
    executable.chmod(0o755)
    manager.service.policy.executable = executable
    manager.service.policy.workdir = tmp_path
    manager.service.environ = os.environ.copy()
    monkeypatch.setattr('neurodesk_t3_code.connect.server_environment', lambda p, e: e)
    async def scenario():
        ready = asyncio.Event()
        def on_line(line):
            manager.authorization_line(line)
            ready.set()
        task = asyncio.create_task(manager._process('link', '--headless', timeout=10, on_line=on_line))
        await asyncio.wait_for(ready.wait(), 5)
        assert manager.code == 'ABCD-EFGH'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(asyncio.TimeoutError):
            await manager._process('link', '--headless', timeout=0.05)
    run(scenario())


def test_cancel_during_restart_finishes_restart(manager):
    async def scenario():
        manager.saved_status = AsyncMock(return_value={'relayClient':{'status':'available'}, 'desired':True,'authenticated':True,'linked':False})
        manager._process = AsyncMock(return_value=b'')
        manager.active_chats = lambda: False
        closing = asyncio.Event()
        release = asyncio.Event()
        async def close():
            closing.set()
            await release.wait()
        manager.service.close = close
        await manager.action('link')
        await closing.wait()
        cancelling = asyncio.create_task(manager.action('cancel'))
        await asyncio.sleep(0)
        release.set()
        await cancelling
        manager.service.wait_ready.assert_awaited_once()
    run(scenario())


@pytest.mark.parametrize('operation', ['_wait_reachable', '_link'])
def test_cancel_background_restart_waits_for_readiness(manager, operation):
    async def scenario():
        started = asyncio.Event()
        release_ready = asyncio.Event()
        ready = asyncio.Event()
        manager.service.environ = {'JUPYTERHUB_USER': 'user'}
        manager.active_chats = lambda: True
        await manager.configure_name('a.example.org')
        manager.active_chats = lambda: False
        manager.saved_status = AsyncMock(return_value={
            'relayClient': {'status': 'available'}, 'desired': True,
            'authenticated': True, 'linked': False})
        manager._process = AsyncMock(return_value=b'')
        manager.reachable = AsyncMock(return_value=True)

        async def wait_ready():
            started.set()
            await release_ready.wait()
            ready.set()

        manager.service.wait_ready = wait_ready
        manager.task = asyncio.create_task(manager._run(getattr(manager, operation)))
        await started.wait()
        manager.task.cancel()
        release_ready.set()
        await manager.close()
        assert ready.is_set()
        manager.service.close.assert_awaited_once()

    run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize('operation', ['_wait_reachable', '_link'])
def test_cancel_background_restart_waiting_for_manager_lock(manager, operation):
    async def scenario():
        attempted_restart = asyncio.Event()

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                attempted_restart.set()
                return await super().acquire()

        manager.service.environ = {'JUPYTERHUB_USER': 'user'}
        manager.active_chats = lambda: True
        await manager.configure_name('a.example.org')
        manager.active_chats = lambda: False
        manager.saved_status = AsyncMock(return_value={
            'relayClient': {'status': 'available'}, 'desired': True,
            'authenticated': True, 'linked': False})
        manager._process = AsyncMock(return_value=b'')
        manager.reachable = AsyncMock(return_value=True)
        manager.service.close = AsyncMock(side_effect=attempted_restart.set)
        manager.lock = ObservedLock()
        async with manager.lock:
            attempted_restart.clear()
            manager.task = asyncio.create_task(manager._run(getattr(manager, operation)))
            await attempted_restart.wait()
            await manager.close()
            manager.service.close.assert_not_awaited()

    run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize('operation', ['_wait_reachable', '_link'])
def test_chat_becoming_active_during_restart_admission_defers_restart(manager, monkeypatch, operation):
    async def scenario():
        admission = asyncio.Event()
        checked = asyncio.Event()
        busy = False

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                admission.set()
                return await super().acquire()

        async def sleep(_):
            checked.set()
            await asyncio.Event().wait()

        manager.lock = ObservedLock()
        manager._name_pending = True
        manager.active_chats = lambda: busy
        manager.saved_status = AsyncMock(return_value={
            'relayClient': {'status': 'available'}, 'desired': True,
            'authenticated': True, 'linked': False})
        manager._process = AsyncMock(return_value=b'')
        manager.reachable = AsyncMock(return_value=False)
        manager.service.close = AsyncMock(side_effect=admission.set)
        monkeypatch.setattr('neurodesk_t3_code.connect.asyncio.sleep', sleep)

        async with manager.lock:
            admission.clear()
            manager.task = asyncio.create_task(manager._run(getattr(manager, operation)))
            await admission.wait()
            busy = True
        await checked.wait()
        manager.service.close.assert_not_awaited()
        assert manager._name_pending
        await manager.action('cancel')
        assert manager.state == 'idle'

    run(asyncio.wait_for(scenario(), timeout=5))


def test_dns_failure_reports_cluster_resolution_problem(manager, monkeypatch):
    import socket
    real_sleep = asyncio.sleep
    monkeypatch.setattr('neurodesk_t3_code.connect.ROUTE_TIMEOUT', 0.1)
    async def sleep(_):
        await real_sleep(0.15)
    monkeypatch.setattr('neurodesk_t3_code.connect.asyncio.sleep', sleep)
    manager.reachable = AsyncMock(side_effect=socket.gaierror(-2, 'private-hostname'))
    with pytest.raises(ConnectError, match='check cluster DNS') as error:
        run(manager._wait_reachable())
    assert 'private-hostname' not in str(error.value)
    manager.service.close.assert_not_awaited()


@pytest.mark.parametrize('url', [
    'https://example.com/api/auth/session',
    'http://prod-a.t3coderelay.com/api/auth/session',
    'https://prod-a.t3coderelay.com.evil.test/api/auth/session',
    'https://prod-a.t3coderelay.com:8443/api/auth/session',
    'https://user@prod-a.t3coderelay.com/api/auth/session',
    'https://prod-a.t3coderelay.com/other',
])
def test_public_dns_fallback_rejects_unrelated_destinations(url):
    from neurodesk_t3_code.connect import fetch_tunnel_with_public_dns
    with pytest.raises(RoutePending):
        run(fetch_tunnel_with_public_dns(url))


def test_public_dns_preserves_hostname_and_omits_credentials(monkeypatch):
    from neurodesk_t3_code import connect
    host = 'prod-test.t3coderelay.com'
    calls = []
    clients = []
    class Client:
        def __init__(self, **kwargs):
            self.options = kwargs
            self.closed = False
            clients.append(self)
        async def fetch(self, url, **kwargs):
            calls.append((url, kwargs))
            if 'dns-query' in url:
                return SimpleNamespace(body=json.dumps({'Status': 0, 'Answer': [
                    {'type': 1, 'data': '127.0.0.1'}, {'type': 1, 'data': '10.0.0.1'},
                    {'type': 1, 'data': '104.26.2.228'}]}).encode())
            return SimpleNamespace(code=200, body=b'{"authenticated":false}')
        def close(self):
            self.closed = True
    monkeypatch.setattr(connect, 'SimpleAsyncHTTPClient', Client)
    result = run(connect.fetch_tunnel_with_public_dns('https://' + host + '/api/auth/session'))
    assert result.code == 200
    assert clients[1].options['resolver'].mapping == {host: '104.26.2.228'}
    assert calls[1][0] == 'https://' + host + '/api/auth/session'
    assert all(c.closed for c in clients)
    for _, options in calls:
        assert options['follow_redirects'] is False
        assert 'Authorization' not in options['headers']
        assert 'Cookie' not in options['headers']
        assert options.get('validate_cert', True) is True


def test_relay_credentials_never_use_public_dns_fallback(manager, monkeypatch):
    import socket
    from neurodesk_t3_code import connect
    client = SimpleNamespace(fetch=AsyncMock(side_effect=socket.gaierror()))
    fallback = AsyncMock()
    monkeypatch.setattr(connect.httpclient, 'AsyncHTTPClient', lambda: client)
    monkeypatch.setattr(connect, 'fetch_tunnel_with_public_dns', fallback)
    with pytest.raises(socket.gaierror):
        run(manager._json(connect.RELAY + '/v1/environments', token='private'))
    fallback.assert_not_awaited()


def test_cold_link_starts_sidecar_and_serializes_with_restore(tmp_path):
    from neurodesk_t3_code.supervisor import ServiceState

    async def scenario():
        ready = asyncio.Event()
        started = []

        class ColdService:
            def __init__(self):
                self.policy = SimpleNamespace(base_dir=tmp_path)
                self.state = ServiceState.STOPPED
                self.has_started = False
                self.close = AsyncMock()

            def start(self):
                self.has_started = True
                self.state = ServiceState.STARTING
                started.append('start')

            async def wait_ready(self):
                await ready.wait()
                if self.state is not ServiceState.READY:
                    raise RuntimeError(f'T3 Code did not start: {self.state.value}')

        service = ColdService()
        mgr = ConnectManager(service, ensure_started=service.start)
        mgr.saved_status = AsyncMock(return_value={
            'relayClient': {'status': 'available'},
            'desired': True,
            'authenticated': True,
            'linked': True,
        })
        mgr._process = AsyncMock(return_value=b'')
        mgr._wait_reachable = AsyncMock()

        await mgr.action('link')
        link_task = mgr.task
        await asyncio.sleep(0)
        assert started == ['start']
        assert service.state is ServiceState.STARTING
        mgr.saved_status.assert_not_awaited()

        # Simulate _report_readiness calling restore() once T3 becomes READY:
        # restore() must not replace or conflict with the active link task.
        service.state = ServiceState.READY
        ready.set()
        await mgr.restore()
        assert mgr.task is link_task
        await link_task
        mgr.saved_status.assert_awaited()
        mgr._wait_reachable.assert_awaited_once()

    run(scenario())


def test_cold_link_fails_fast_when_sidecar_is_parked_and_disconnect_stays_cold(tmp_path):
    from neurodesk_t3_code.supervisor import ServiceState

    async def scenario():
        started = []
        service = SimpleNamespace(
            policy=SimpleNamespace(base_dir=tmp_path),
            state=ServiceState.PARKED,
            has_started=True,
            close=AsyncMock(),
            start=lambda: started.append('start'),
            wait_ready=AsyncMock(),
        )
        mgr = ConnectManager(service, ensure_started=lambda: started.append('ensure'))
        mgr.saved_status = AsyncMock(return_value={'desired': False, 'linked': False})
        mgr._process = AsyncMock(return_value=b'')

        await mgr.action('link')
        await mgr.task
        assert mgr.state == 'error'
        assert 'Retry SciGent' in mgr.message
        assert started == []
        mgr._process.assert_not_awaited()

        # Disconnect works even when the sidecar is stopped, without starting it.
        service.state = ServiceState.STOPPED
        service.has_started = False
        await mgr.action('disconnect')
        await mgr.task
        assert mgr.state == 'idle'
        assert started == []

    run(scenario())


def test_cold_link_cancellation_while_starting(tmp_path):
    from neurodesk_t3_code.supervisor import ServiceState

    async def scenario():
        wait_started = asyncio.Event()
        never_ready = asyncio.Event()
        service = SimpleNamespace(
            policy=SimpleNamespace(base_dir=tmp_path),
            state=ServiceState.STOPPED,
            has_started=False,
            close=AsyncMock(),
        )

        def ensure():
            service.has_started = True
            service.state = ServiceState.STARTING

        async def wait_ready():
            wait_started.set()
            await never_ready.wait()

        service.wait_ready = wait_ready
        mgr = ConnectManager(service, ensure_started=ensure)
        mgr.saved_status = AsyncMock(return_value={'desired': False, 'linked': False})

        await mgr.action('link')
        await wait_started.wait()
        await mgr.action('cancel')
        assert mgr.state == 'idle'
        assert mgr.task is None

    run(scenario())
