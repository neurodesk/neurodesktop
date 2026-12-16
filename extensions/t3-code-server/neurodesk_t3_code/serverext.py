"""Jupyter lifecycle adapter for the T3 Code supervisor."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import os

from jupyter_server.extension.application import ExtensionApp

from .connect import ConnectManager, T3ConnectHandler
from .web import (
    T3ProxyHandler,
    T3RetryHandler,
    T3SessionHandler,
    T3StartHandler,
    T3StatusHandler,
)

from .supervisor import (
    ConfigError,
    ServiceState,
    T3Supervisor,
    policy_from_environment,
    should_autostart,
)


class NeurodeskT3CodeApp(ExtensionApp):
    """Own the T3 Code sidecar lifecycle inside Jupyter Server."""

    name = "neurodesk_t3_code"
    load_other_extensions = True

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._supervisor: T3Supervisor | None = None
        self._connect: ConnectManager | None = None
        self._readiness_task: asyncio.Task[None] | None = None

    def initialize_handlers(self) -> None:
        self.handlers.extend(
            [
                (r"/neurodesk-t3-status", T3StatusHandler, {"t3_app": self}),
                (r"/neurodesk-t3-start", T3StartHandler, {"t3_app": self}),
                (r"/neurodesk-t3-retry", T3RetryHandler, {"t3_app": self}),
                (r"/neurodesk-t3/_session", T3SessionHandler, {"t3_app": self}),
                (r"/neurodesk-t3/_connect", T3ConnectHandler, {"t3_app": self}),
                (r"/neurodesk-t3/(.*)", T3ProxyHandler, {"t3_app": self}),
            ]
        )

    def _launch_sidecar(self) -> None:
        supervisor, connect = self._supervisor, self._connect
        if supervisor is None or connect is None:
            return
        supervisor.start()
        # A previous watcher may already be woken by a park; it must not
        # report on this new start.
        if self._readiness_task is not None:
            self._readiness_task.cancel()
        self._readiness_task = asyncio.create_task(
            self._report_readiness(supervisor, connect)
        )

    async def _start_jupyter_server_extension(self, _serverapp: object) -> None:
        try:
            policy = policy_from_environment(os.environ)
        except ConfigError as error:
            self.log.warning("T3 Code sidecar was not started: %s", error)
            return

        supervisor = T3Supervisor(policy, logger=self.log)
        connect = ConnectManager(supervisor, ensure_started=self.ensure_started)
        self._supervisor = supervisor
        self._connect = connect
        autostart, reason = should_autostart(policy)
        if autostart:
            self.log.info("Starting T3 Code sidecar automatically (%s).", reason)
            self._launch_sidecar()
        else:
            self.log.info(
                "T3 Code sidecar left idle (%s); it will start on demand.", reason
            )

    def ensure_started(self) -> None:
        """Start an idle sidecar on demand without disturbing active or parked ones."""

        supervisor = self._supervisor
        if supervisor is None or supervisor.has_started:
            return
        self._launch_sidecar()

    def retry(self) -> None:
        """Start a parked sidecar again without touching Jupyter's own processes."""

        supervisor = self._supervisor
        if supervisor is None or supervisor.state is not ServiceState.PARKED:
            return
        self._launch_sidecar()

    async def _report_readiness(
        self, supervisor: T3Supervisor, connect: ConnectManager
    ) -> None:
        try:
            await supervisor.wait_ready()
            await connect.restore()
        except (TimeoutError, RuntimeError) as error:
            self.log.warning("T3 Code sidecar startup did not complete: %s", error)

    async def stop_extension(self) -> None:
        if self._readiness_task is not None:
            self._readiness_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._readiness_task
            self._readiness_task = None
        if self._connect is not None:
            await self._connect.close()
            self._connect = None
        if self._supervisor is not None:
            await self._supervisor.close()
            self._supervisor = None
