"""Drive the T3 Jupyter lifecycle adapter with fake process owners."""

from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace

import pytest

from testlib import repo_path


sys.path.insert(0, str(repo_path("extensions/t3-code-server")))


def serverext_state():
    from neurodesk_t3_code.supervisor import ServiceState

    return ServiceState


class FakeSupervisor:
    def __init__(self, policy, *, logger):
        self.policy = policy
        self.logger = logger
        self.events = []
        self.ready = asyncio.Event()
        self.failure = None
        self.state = serverext_state().STOPPED
        self._has_started = False

    @property
    def has_started(self):
        return self._has_started

    def start(self):
        self.events.append("start")
        self._has_started = True
        self.ready.clear()
        self.state = serverext_state().STARTING

    async def wait_ready(self):
        await self.ready.wait()
        if self.failure is not None:
            raise self.failure
        if self.state is not serverext_state().READY:
            raise RuntimeError(f"T3 Code did not start: {self.state.value}")

    async def close(self):
        self.events.append("close")
        self.state = serverext_state().STOPPED


class FakeConnect:
    def __init__(self, supervisor, *, ensure_started=None):
        self.supervisor = supervisor
        self.ensure_started = ensure_started
        self.events = []

    async def restore(self):
        self.events.append("restore")

    async def close(self):
        self.events.append("close")


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    from neurodesk_t3_code import serverext

    created = {}
    policy = SimpleNamespace(
        host="127.0.0.1",
        base_dir=tmp_path / ".t3",
        startup_mode="lazy",
    )

    def supervisor_factory(pol, *, logger):
        created["supervisor"] = FakeSupervisor(pol, logger=logger)
        return created["supervisor"]

    def connect_factory(supervisor, *, ensure_started=None):
        created["connect"] = FakeConnect(supervisor, ensure_started=ensure_started)
        return created["connect"]

    monkeypatch.setattr(serverext, "policy_from_environment", lambda environ: policy)
    monkeypatch.setattr(serverext, "T3Supervisor", supervisor_factory)
    monkeypatch.setattr(serverext, "ConnectManager", connect_factory)
    return serverext, created, policy


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def _start_response(app):
    from neurodesk_t3_code.web import T3StartHandler

    sent = {}
    handler = SimpleNamespace(
        t3_app=app, set_header=lambda *args: None, finish=sent.update
    )
    T3StartHandler.post.__wrapped__(handler)
    return sent


def _retry_response(app):
    from neurodesk_t3_code.web import T3RetryHandler

    sent = {}
    handler = SimpleNamespace(
        t3_app=app, set_header=lambda *args: None, finish=sent.update
    )
    T3RetryHandler.post.__wrapped__(handler)
    return sent


def test_lazy_startup_leaves_sidecar_stopped_until_started(lifecycle):
    serverext, created, policy = lifecycle
    ServiceState = serverext_state()

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        await app._start_jupyter_server_extension(object())
        supervisor, connect = created["supervisor"], created["connect"]
        assert supervisor.policy is policy
        assert connect.supervisor is supervisor
        assert connect.ensure_started == app.ensure_started
        assert supervisor.state is ServiceState.STOPPED
        assert supervisor.events == []
        assert app._readiness_task is None

        # Start on demand; repeated starts are idempotent.
        assert _start_response(app) == {"state": "starting"}
        assert _start_response(app) == {"state": "starting"}
        assert supervisor.events == ["start"]
        assert app._readiness_task is not None

        supervisor.state = ServiceState.READY
        supervisor.ready.set()
        await app._readiness_task
        assert connect.events == ["restore"]

        await app.stop_extension()
        assert connect.events == ["restore", "close"]
        assert supervisor.events == ["start", "close"]
        assert app._readiness_task is None
        assert app._connect is None
        assert app._supervisor is None

    asyncio.run(scenario())


def test_lazy_shutdown_without_starting_closes_cleanly(lifecycle):
    serverext, created, _policy = lifecycle

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        await app._start_jupyter_server_extension(object())
        await app.stop_extension()
        assert created["supervisor"].events == ["close"]
        assert created["connect"].events == ["close"]

    asyncio.run(scenario())


def test_ensure_started_never_restarts_parked_or_restarting_sidecar(lifecycle):
    serverext, created, _policy = lifecycle
    ServiceState = serverext_state()

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        await app._start_jupyter_server_extension(object())
        supervisor = created["supervisor"]

        assert _start_response(app) == {"state": "starting"}
        assert supervisor.events == ["start"]

        # Simulate ConnectManager._restart() calling close() so state briefly
        # becomes STOPPED; ensure_started() must not spawn a second task.
        supervisor.state = ServiceState.STOPPED
        assert _start_response(app) == {"state": "stopped"}
        assert supervisor.events == ["start"]

        # A parked sidecar must only be restarted by explicit Retry, not Start.
        supervisor.state = ServiceState.PARKED
        supervisor.failure = RuntimeError("T3 Code did not start: parked")
        supervisor.ready.set()
        await app._readiness_task
        assert _start_response(app) == {"state": "parked"}
        assert supervisor.events == ["start"]

        await app.stop_extension()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "setup_mode",
    ["eager_flag", "non_loopback", "desired_link", "native_link"],
)
def test_eager_triggers_autostart_on_boot(lifecycle, setup_mode):
    serverext, created, policy = lifecycle
    if setup_mode == "eager_flag":
        policy.startup_mode = "eager"
    elif setup_mode == "non_loopback":
        policy.host = "0.0.0.0"
    elif setup_mode == "desired_link":
        marker = policy.base_dir / "userdata/secrets/cloud-cli-desired-link.bin"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"managed")
    elif setup_mode == "native_link":
        secrets = policy.base_dir / "userdata/secrets"
        secrets.mkdir(parents=True)
        for name in (
            "cloud-endpoint-runtime-config.bin",
            "cloud-relay-url.bin",
            "cloud-linked-user-id.bin",
            "cloud-relay-environment-credential.bin",
        ):
            (secrets / name).write_bytes(b"1")

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        await app._start_jupyter_server_extension(object())
        supervisor, connect = created["supervisor"], created["connect"]
        assert supervisor.events == ["start"]
        await _settle()
        assert connect.events == []

        supervisor.state = serverext_state().READY
        supervisor.ready.set()
        await app._readiness_task
        assert connect.events == ["restore"]
        await app.stop_extension()

    asyncio.run(scenario())


def test_shutdown_before_readiness_cancels_restore(lifecycle):
    serverext, created, policy = lifecycle
    policy.startup_mode = "eager"

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        await app._start_jupyter_server_extension(object())
        await _settle()
        task = app._readiness_task
        await app.stop_extension()
        assert task.cancelled()
        assert created["connect"].events == ["close"]
        assert created["supervisor"].events == ["start", "close"]

    asyncio.run(scenario())


def test_failed_startup_is_reported_without_restoring_connect(lifecycle, caplog):
    serverext, created, policy = lifecycle
    policy.startup_mode = "eager"

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        app.log = logging.getLogger("t3-lifecycle-test")
        await app._start_jupyter_server_extension(object())
        created["supervisor"].failure = RuntimeError("T3 Code did not start: parked")
        created["supervisor"].ready.set()
        await app._readiness_task
        assert created["connect"].events == []

    with caplog.at_level(logging.WARNING, logger="t3-lifecycle-test"):
        asyncio.run(scenario())
    assert "startup did not complete: T3 Code did not start: parked" in caplog.text


def test_unsafe_configuration_starts_nothing(lifecycle, monkeypatch, caplog):
    serverext, created, _policy = lifecycle

    def reject(environ):
        raise serverext.ConfigError("HOME must be owned by uid 1000")

    monkeypatch.setattr(serverext, "policy_from_environment", reject)

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        app.log = logging.getLogger("t3-lifecycle-test")
        await app._start_jupyter_server_extension(object())
        assert app._readiness_task is None
        await app.stop_extension()

    with caplog.at_level(logging.WARNING, logger="t3-lifecycle-test"):
        asyncio.run(scenario())
    assert created == {}
    assert "was not started: HOME must be owned by uid 1000" in caplog.text


def test_retry_restarts_only_a_parked_sidecar_and_restores_connect(lifecycle):
    serverext, created, policy = lifecycle
    policy.startup_mode = "eager"
    ServiceState = serverext_state()

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        app.log = logging.getLogger("t3-lifecycle-test")
        await app._start_jupyter_server_extension(object())
        supervisor, connect = created["supervisor"], created["connect"]

        assert _retry_response(app) == {"state": "starting"}
        assert supervisor.events == ["start"], "a starting sidecar is left alone"

        supervisor.state = ServiceState.PARKED
        supervisor.failure = RuntimeError("T3 Code did not start: parked")
        supervisor.ready.set()
        await app._readiness_task
        assert connect.events == []

        supervisor.ready.clear()
        supervisor.failure = None
        assert _retry_response(app) == {"state": "starting"}
        assert _retry_response(app) == {"state": "starting"}
        assert supervisor.events == ["start", "start"], "repeated clicks start once"

        supervisor.state = ServiceState.READY
        supervisor.ready.set()
        await app._readiness_task
        assert connect.events == ["restore"]
        assert _retry_response(app) == {"state": "ready"}
        assert supervisor.events == ["start", "start"], "a ready sidecar is never restarted"
        await app.stop_extension()

    asyncio.run(scenario())


def test_start_and_retry_are_unavailable_without_a_configured_sidecar(lifecycle):
    from tornado.web import HTTPError

    serverext, _created, _policy = lifecycle
    app = serverext.NeurodeskT3CodeApp()
    with pytest.raises(HTTPError) as start_err:
        _start_response(app)
    assert start_err.value.status_code == 503
    with pytest.raises(HTTPError) as retry_err:
        _retry_response(app)
    assert retry_err.value.status_code == 503


def test_start_and_retry_require_jupyter_authentication():
    from neurodesk_t3_code.web import T3RetryHandler, T3StartHandler
    from tornado.web import HTTPError

    calls = []
    handler = SimpleNamespace(
        current_user=None,
        request=SimpleNamespace(method="POST"),
        t3_app=SimpleNamespace(
            _supervisor=object(),
            ensure_started=lambda: calls.append("start"),
            retry=lambda: calls.append("retry"),
        ),
        set_header=lambda *args: None,
        finish=lambda *args: None,
    )
    with pytest.raises(HTTPError) as start_err:
        T3StartHandler.post(handler)
    assert start_err.value.status_code == 403
    with pytest.raises(HTTPError) as retry_err:
        T3RetryHandler.post(handler)
    assert retry_err.value.status_code == 403
    assert calls == []


def test_retry_racing_the_previous_watcher_still_restores_connect(lifecycle, caplog):
    """The parked watcher may be woken but not yet resumed when Retry starts T3."""
    serverext, created, policy = lifecycle
    policy.startup_mode = "eager"
    ServiceState = serverext_state()

    async def scenario():
        app = serverext.NeurodeskT3CodeApp()
        app.log = logging.getLogger("t3-lifecycle-test")
        await app._start_jupyter_server_extension(object())
        supervisor, connect = created["supervisor"], created["connect"]
        await _settle()
        stale = app._readiness_task

        supervisor.state = ServiceState.PARKED
        supervisor.ready.set()
        app.retry()  # No await: the stale watcher has not resumed yet.
        assert app._readiness_task is not stale
        await _settle()
        assert stale.done()

        supervisor.state = ServiceState.READY
        supervisor.ready.set()
        await app._readiness_task
        assert connect.events == ["restore"]
        await app.stop_extension()

    with caplog.at_level(logging.WARNING, logger="t3-lifecycle-test"):
        asyncio.run(scenario())
    assert "did not start: starting" not in caplog.text
