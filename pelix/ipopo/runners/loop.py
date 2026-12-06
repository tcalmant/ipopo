#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Runner of the component tasks on an asyncio event loop.

As a bundle, it registers a runner on the loop running in the thread which
starts it (a Pyodide page, or an application started from a coroutine): the
transitions asked by the tasks are then applied on the loop thread.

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
import math
import threading
from collections.abc import Callable, Coroutine
from concurrent.futures import Executor
from functools import partial
from typing import Any, TypeVar

from pelix.constants import ActivatorProto, BundleActivator, BundleException
from pelix.framework import BundleContext
from pelix.internals.registry import ServiceRegistration
from pelix.ipopo.constants import IPOPO_TASK_DEFAULT_GRACE
from pelix.ipopo.runners import DEFAULT_GRACE, AsyncRunner, parse_grace

T = TypeVar("T")

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["LoopRunner", "get_default_grace"]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------


def get_default_grace(context: BundleContext) -> float:
    """
    Reads the default grace delay from the framework properties

    :param context: A bundle context
    :return: The grace delay, in seconds
    """
    grace = parse_grace(context.get_property(IPOPO_TASK_DEFAULT_GRACE))
    return DEFAULT_GRACE if grace is None else grace


def _await_chain(task: "asyncio.Task[Any]") -> str:
    """
    Describes where the given task is suspended: Task.get_stack() only gives
    the outermost frame of a suspended coroutine
    """
    lines: list[str] = []
    step: Any = task.get_coro()
    while step is not None:
        frame = (
            getattr(step, "cr_frame", None)
            or getattr(step, "gi_frame", None)
            or getattr(step, "ag_frame", None)
        )
        if frame is None:
            break

        lines.append(f'  File "{frame.f_code.co_filename}", line {frame.f_lineno}, in {frame.f_code.co_name}')
        step = (
            getattr(step, "cr_await", None)
            or getattr(step, "gi_yieldfrom", None)
            or getattr(step, "ag_await", None)
        )

    return "\n".join(lines)


class _Handle:
    """
    Handle of a task of a LoopRunner. Except for ``cancel()``, its members
    are used from the loop thread only.
    """

    def __init__(
        self, runner: "LoopRunner", name: str, grace: float, on_abandon: Callable[[], None] | None
    ) -> None:
        """
        :param runner: The runner which owns the task
        :param name: Name of the task, for the logs
        :param grace: Seconds left to the task to end once cancelled
        :param on_abandon: Called if the runner gives up the task before its end
        """
        self._runner = runner
        self._grace = grace
        self.name = name
        self.on_abandon = on_abandon
        self.task: asyncio.Task[None] | None = None
        self._timer: asyncio.TimerHandle | None = None

        # The coroutine of the task has been called; loop thread only
        self.started = False

        # Only ever set, from any thread, and read from the loop thread
        self.cancelled = False
        self._lock = threading.Lock()

    def cancel(self) -> None:
        """
        Asks for the cancellation of the task, from any thread
        """
        with self._lock:
            # Checked and set at once: two threads could both schedule it
            if self.cancelled:
                return
            self.cancelled = True

        try:
            self._runner.on_loop(self._cancel_task)
        except RuntimeError:
            # Closed loop: nothing runs anymore
            pass

    def _cancel_task(self) -> None:
        """
        Cancels the task, if it has been created: if not, it never will be
        """
        task = self.task
        if task is not None and not task.done():
            task.cancel()
            if 0 < self._grace < math.inf:
                if self._timer is None:
                    task.add_done_callback(self._disarm)
                else:
                    # One timer per task, whoever cancels it again
                    self._timer.cancel()
                self._timer = self._runner.loop.call_later(self._grace, self._complain)

    def _disarm(self, _: "asyncio.Task[None]") -> None:
        """
        The task has ended: no complaint to come
        """
        if self._timer is not None:
            self._timer.cancel()

    def _complain(self) -> None:
        """
        The task is still running after its grace delay: tells where it is and
        cancels it again, which cuts a clean up which waits. Its successors
        keep waiting for it.
        """
        task = self.task
        if task is None or task.done():
            return

        _logger.error(
            "%s: task still running %.1f s after its cancellation, cancelling it again:\n%s",
            self.name,
            self._grace,
            _await_chain(task),
        )

        # Complain less and less often about a task which never ends
        self._grace *= 2
        self._cancel_task()


class LoopRunner(AsyncRunner):
    """
    Runs the component tasks on one event loop
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        executor: Executor | None = None,
        grace: float = DEFAULT_GRACE,
    ) -> None:
        """
        :param loop: The loop which runs the tasks
        :param executor: Runs the synchronous transitions asked by the tasks.
                         If None, they are run on the loop thread (Pyodide)
        :param grace: Default delay left to a cancelled task before complaining
        """
        self.loop = loop
        self._executor = executor
        self._grace = grace

        # Unfinished task -> its handle; loop thread only
        self._handles: dict[asyncio.Task[None], _Handle] = {}

        # Handles submitted, whose task isn't created yet
        self._lock = threading.Lock()
        self._submitted: set[_Handle] = set()

    def on_loop(self, callback: Callable[[], None]) -> None:
        """
        Runs the callback on the loop thread: at once if it is the current
        one (no step of a task can then run before it), else as soon as possible
        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is self.loop:
            callback()
        else:
            # Raises a RuntimeError if the loop is closed, but a loop which
            # stops before running the callback drops it silently: abandon()
            # catches up with the tasks whose creation was lost that way
            self.loop.call_soon_threadsafe(callback)

    def submit(
        self,
        factory: Callable[[], Coroutine[Any, Any, None]],
        name: str,
        grace: float | None = None,
        on_abandon: Callable[[], None] | None = None,
    ) -> _Handle:
        """
        Schedules a task

        :param factory: Creates the coroutine, called from the task itself
        :param name: Name of the task, for the logs
        :param grace: Seconds left to the task to end once cancelled
        :param on_abandon: Called by abandon() if the task is unfinished then
        :return: The handle to cancel the task
        :raise RuntimeError: The loop is closed
        """
        handle = _Handle(self, name, self._grace if grace is None else grace, on_abandon)
        with self._lock:
            self._submitted.add(handle)
        try:
            self.on_loop(partial(self._create, handle, factory))
        except BaseException:
            with self._lock:
                self._submitted.discard(handle)
            raise
        return handle

    def _create(self, handle: _Handle, factory: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """
        Creates the task of the given handle, unless it is already cancelled
        """
        with self._lock:
            self._submitted.discard(handle)

        if handle.cancelled:
            return

        task = self.loop.create_task(self._run(handle, factory))
        self._handles[task] = handle
        task.add_done_callback(partial(self._forget, handle))
        handle.task = task

    @staticmethod
    async def _run(handle: _Handle, factory: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """
        Runs the coroutine of a task
        """
        # Never run the code of the component in the caller of submit(),
        # even with an eager task factory
        await asyncio.sleep(0)
        handle.started = True
        await factory()

    def _forget(self, handle: _Handle, task: "asyncio.Task[None]") -> None:
        """
        Removes a finished task from the registry
        """
        self._handles.pop(task, None)

        if not handle.started and handle.on_abandon is not None:
            # Cancelled by someone else than its owner before its coroutine
            # was called (e.g. the shutdown of the loop): it will never run
            handle.on_abandon()

        if not task.cancelled() and (error := task.exception()) is not None:
            # The submitter is expected to handle the errors of its coroutine
            _logger.error("%s: error in a task: %r", handle.name, error, exc_info=error)

    def call_sync(self, function: Callable[[], T]) -> "asyncio.Future[T]":
        """
        Runs a synchronous function on behalf of a task

        :param function: A function which can take locks and call the framework
        :return: A future of the loop, with the result of the function
        :raise RuntimeError: The executor is shut down
        """
        if self._executor is not None:
            return self.loop.run_in_executor(self._executor, function)

        future: asyncio.Future[T] = self.loop.create_future()
        try:
            future.set_result(function())
        except Exception as ex:  # noqa: BLE001
            future.set_exception(ex)

        return future

    def abandon(self) -> None:
        """
        Tells the owners of the unfinished tasks that they will never end.
        Must be called once the loop is closed, from any thread.
        """
        with self._lock:
            lost, self._submitted = self._submitted, set()
        for handle in lost:
            # Submitted, but the loop stopped before creating its task
            if handle.on_abandon is not None:
                try:
                    handle.on_abandon()
                except Exception:
                    _logger.exception("%s: error in the abandon callback of a task", handle.name)

        handles, self._handles = self._handles, {}
        for task, handle in handles.items():
            if task.done():
                # Its done callback may not have run before the loop stopped
                self._forget(handle, task)
            elif handle.on_abandon is not None:
                try:
                    handle.on_abandon()
                except Exception:
                    _logger.exception("%s: error in the abandon callback of a task", handle.name)

    async def drain(self) -> None:
        """
        Waits for the end of every task of this runner but the calling one
        """
        current = asyncio.current_task()
        while pending := {task for task in self._handles if task is not current}:
            await asyncio.wait(pending)


# ------------------------------------------------------------------------------


@BundleActivator
class Activator(ActivatorProto):
    """
    Registers a runner on the loop running in the thread starting the bundle
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self._registration: ServiceRegistration[AsyncRunner] | None = None

    def start(self, context: BundleContext) -> None:
        """
        Bundle started

        :raise BundleException: No loop is running in this thread
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as ex:
            raise BundleException(f"{__name__} must be started from a running event loop") from ex

        runner = LoopRunner(loop, grace=get_default_grace(context))
        self._registration = context.register_service(AsyncRunner, runner, {})

    def stop(self, context: BundleContext) -> None:
        """
        Bundle stopped: the tasks are cancelled by their owners, nobody waits
        for their end
        """
        if self._registration is not None:
            self._registration.unregister()
            self._registration = None
