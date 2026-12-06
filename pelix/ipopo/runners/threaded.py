#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Runner of the component tasks on an event loop running in its own thread,
for the applications which don't have a loop of their own.

The transitions asked by the tasks are applied by a pool of threads: the
loop thread never takes the lock of a component.

:author: Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0
:version: 3.3.0

..

    Copyright 2026 Thomas Calmant

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

        https://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.
"""

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from pelix.constants import ActivatorProto, BundleActivator
from pelix.framework import BundleContext
from pelix.internals.registry import ServiceRegistration
from pelix.ipopo.runners import AsyncRunner
from pelix.ipopo.runners.loop import LoopRunner, get_default_grace

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__: list[str] = []

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

# Threads applying the transitions: more than one, as a transition can wait
# for another one (a @Validate callback waiting for a service)
POOL_SIZE = 4

# ------------------------------------------------------------------------------


def _run_loop(runner: LoopRunner) -> None:
    """
    Runs the loop until it is stopped: asyncio lets the SystemExit and
    KeyboardInterrupt of a task out of the loop, which must outlive them
    """
    loop = runner.loop
    while True:
        try:
            loop.run_forever()
        except BaseException:
            _logger.exception("Exception out of the loop of the tasks")
        else:
            break

    # Closed as soon as it stops, even after the stop gave up waiting for it:
    # only then can't the tasks still on it run again
    loop.close()
    runner.abandon()


@BundleActivator
class Activator(ActivatorProto):
    """
    Runs an event loop in a thread and registers its runner
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self._registration: ServiceRegistration[AsyncRunner] | None = None
        self._runner: LoopRunner | None = None
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._grace = 0.0

    def start(self, context: BundleContext) -> None:
        """
        Bundle started
        """
        loop = asyncio.new_event_loop()
        self._grace = get_default_grace(context)
        self._executor = ThreadPoolExecutor(POOL_SIZE, thread_name_prefix="ipopo-task-transition")
        self._runner = LoopRunner(loop, self._executor, self._grace)
        self._thread = threading.Thread(
            target=_run_loop, args=(self._runner,), name="ipopo-task-loop", daemon=True
        )
        self._thread.start()
        self._registration = context.register_service(AsyncRunner, self._runner, {})

    def stop(self, context: BundleContext) -> None:
        """
        Bundle stopped: the tasks cancelled by the departure of the runner
        have their grace delay to end, as nothing can run once the loop is stopped
        """
        if self._registration is not None:
            self._registration.unregister()
            self._registration = None

        runner, thread, executor = self._runner, self._thread, self._executor
        self._runner = self._thread = self._executor = None
        if runner is None or thread is None or executor is None:
            return

        loop = runner.loop
        # A timeout above threading.TIMEOUT_MAX, e.g. an infinite grace, raises
        # an OverflowError (documentation of threading.TIMEOUT_MAX)
        grace = min(self._grace, threading.TIMEOUT_MAX)
        if thread is threading.current_thread():
            # Stopped from a task: waiting here would block the loop itself
            _logger.warning("Runner stopped from its own loop: its tasks are abandoned")
        else:
            drained = asyncio.run_coroutine_threadsafe(runner.drain(), loop)
            try:
                drained.result(grace)
            except TimeoutError:
                drained.cancel()
                _logger.error("Tasks still running after %.1f s: abandoned", grace)

        loop.call_soon_threadsafe(loop.stop)
        executor.shutdown(wait=False)
        if thread is not threading.current_thread():
            thread.join(grace)
            if thread.is_alive():
                # A step of a task is blocked: the loop closes after it
                _logger.error("The loop of the tasks is still running after %.1f s: abandoned", grace)
