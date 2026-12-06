#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Component task handler, for the @ComponentTask decorator: runs the decorated
``async def`` method of the component as a task of an AsyncRunner service, and keeps
the component invalid until this task says it is ready.

The handler never waits for the task: an invalidation asks for its
cancellation and goes on, the clean up of the task is detached.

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
import contextlib
import logging
import threading
import weakref
from collections.abc import Awaitable, Callable, Coroutine, Generator, Iterable
from functools import partial
from typing import Any

import pelix.ipopo.constants as ipopo_constants
from pelix.constants import ActivatorProto, BundleActivator
from pelix.framework import BundleContext
from pelix.internals.events import ServiceEvent
from pelix.internals.registry import ServiceReference, ServiceRegistration
from pelix.internals.statestore import StateStore
from pelix.ipopo.contexts import ComponentContext
from pelix.ipopo.handlers import constants
from pelix.ipopo.instance import StoredInstance
from pelix.ipopo.runners import AsyncRunner, TaskHandle, parse_grace

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["TaskHandler"]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

SERIALIZER_KEY = "serializer"
""" Key of the serializer in the state store of the bundle """

# A serializer outlives a stop or an update of this bundle, its tasks may
# still be cleaning up: the new code calls the submit() of the old object and
# the cancel() of the handles it returns. This version must be changed when
# the signature or the meaning of those calls changes. Bundle.update() empties
# this module before reloading it, so such code only uses what it captured at
# its creation, never a module global.
SERIALIZER_VERSION = 1

# ------------------------------------------------------------------------------


def _resolve(future: "asyncio.Future[None]") -> None:
    """
    Wakes up a task waiting for its predecessors, unless it gave up
    """
    if not future.done():
        future.set_result(None)


class _NamedTask:
    """
    Handle of a task submitted through the _Serializer. Its members are
    read and written under the lock of the serializer.
    """

    __slots__ = ("_serializer", "done", "handle", "name", "started", "waiters")

    def __init__(self, serializer: "_Serializer", name: str) -> None:
        """
        :param serializer: The serializer which tracks the task
        :param name: Name of the component of the task
        """
        self._serializer = serializer
        self.name = name

        # Handle given by the runner
        self.handle: TaskHandle | None = None

        # The coroutine of the task has been called
        self.started = False

        # The task has ended or will never start
        self.done = False

        # Called when the task is done
        self.waiters: list[Callable[[], Any]] = []

    def cancel(self) -> None:
        """
        Asks for the cancellation of the task, without waiting for its end
        """
        self._serializer.drop(self)
        if self.handle is not None:
            self.handle.cancel()


class _Serializer:
    """
    Keeps the tasks of a component name from overlapping, whatever the
    runners they are submitted to: the runners don't order their tasks, and
    the runner of a component can be replaced while its task cleans up.
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self._lock = threading.Lock()

        # Name -> unfinished tasks, in submission order
        self._tasks: dict[str, list[_NamedTask]] = {}

        # Captured: see the comment of SERIALIZER_VERSION
        self._new_task = _NamedTask
        self._resolve = _resolve
        self._partial = partial
        self._get_running_loop = asyncio.get_running_loop
        self._suppress = contextlib.suppress
        self._logger = _logger

    def submit(
        self,
        runner: AsyncRunner,
        name: str,
        factory: Callable[[], Coroutine[Any, Any, None]],
        grace: float | None,
    ) -> _NamedTask:
        """
        Submits a task to the given runner, to start once every unfinished
        task of the same name, on any runner, has ended

        :param runner: The runner of the task
        :param name: Name of the component
        :param factory: Creates the coroutine of the task
        :param grace: Grace delay of the task (None for the default of the runner)
        :return: The handle of the task
        :raise Exception: The runner refused the task
        """
        task = self._new_task(self, name)
        with self._lock:
            self._tasks.setdefault(name, []).append(task)

        try:
            task.handle = runner.submit(
                lambda: self._run(task, factory), name, grace, self._partial(self._abandoned, task)
            )
        except BaseException:
            self._finish(task)
            raise

        return task

    def drop(self, task: _NamedTask) -> None:
        """
        A task cancelled before it started will never start: its successors
        don't have to wait for it
        """
        # Checked and finished under the same lock: a task starting meanwhile
        # would run while its successors don't wait for it anymore
        self._finish(task, unstarted_only=True)

    async def _run(self, task: _NamedTask, factory: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """
        Waits for the end of the previous tasks of the same name, then runs
        the coroutine of the task
        """
        with self._lock:
            if task.done:
                # Cancelled before it started
                return
            task.started = True

        try:
            loop = self._get_running_loop()
            while True:
                future = loop.create_future()
                with self._lock:
                    previous = self._tasks[task.name][0]
                    if previous is task:
                        break

                    # Called from the thread of the runner of the previous task
                    waiter = self._partial(loop.call_soon_threadsafe, self._resolve, future)
                    previous.waiters.append(waiter)

                try:
                    await future
                except BaseException:
                    # Cancelled: a previous task which never ends must not
                    # keep a waiter per successor given up
                    with self._lock, self._suppress(ValueError):
                        previous.waiters.remove(waiter)
                    raise

            await factory()
        finally:
            self._finish(task)

    def _abandoned(self, task: _NamedTask) -> None:
        """
        The runner of the task gave it up: nothing will run it anymore, its
        successors can't wait for the end of its clean up
        """
        if self._finish(task):
            self._logger.error("%s: task abandoned by its runner before its end", task.name)

    def _finish(self, task: _NamedTask, unstarted_only: bool = False) -> bool:
        """
        Forgets a task which is over and wakes up its successors

        :param task: The task which is over
        :param unstarted_only: Only forget the task if it hasn't started
        :return: True if the task has been forgotten by this call
        """
        with self._lock:
            if task.done or (unstarted_only and task.started):
                return False

            task.done = True
            tasks = self._tasks[task.name]
            tasks.remove(task)
            if not tasks:
                del self._tasks[task.name]
            waiters, task.waiters = task.waiters, []

        for waiter in waiters:
            try:
                waiter()
            except RuntimeError:
                # Closed loop: the successor will never run
                pass

        return True


# Any runner, for _HandlerFactory._set_runner()
_ANY = object()


def _get_serializer(context: BundleContext) -> _Serializer:
    """
    Returns the serializer of the previous start of this bundle, if any: the
    tasks it knows may still be cleaning up

    :param context: The context of the handler bundle
    :return: The serializer to use
    """
    svc_ref = context.get_service_reference(StateStore)
    if svc_ref is None:
        _logger.warning("No state store: a restart of this bundle can make the tasks of a component overlap")
        return _Serializer()

    store = context.get_service(svc_ref)
    try:
        stored = store.get(SERIALIZER_KEY, SERIALIZER_VERSION)
        if stored is not None:
            return stored.value

        serializer = _Serializer()
        store.put(SERIALIZER_KEY, serializer, SERIALIZER_VERSION)
        return serializer
    finally:
        context.unget_service(svc_ref)


class _HandlerFactory(constants.HandlerFactory):
    """
    Factory service for component task handlers: follows the runner service
    its handlers submit their tasks to
    """

    def __init__(self, context: BundleContext) -> None:
        """
        :param context: The context of the handler bundle
        """
        self._context = context
        self._lock = threading.Lock()
        self._runner_ref: ServiceReference[AsyncRunner] | None = None
        self._handlers: weakref.WeakSet[TaskHandler] = weakref.WeakSet()

        self.serializer = _get_serializer(context)
        """ Orders the tasks of a component name, whatever their runner """

        self.runner: AsyncRunner | None = None
        """ The runner to use, read by the handlers under their component lock """

    def get_handlers(self, component_context: ComponentContext, instance: Any) -> Iterable[constants.Handler]:
        """
        Sets up the task handler of the given component

        :param component_context: The ComponentContext bean
        :param instance: The component instance
        :return: The list of handlers associated to the given component
        """
        config = component_context.get_handler(ipopo_constants.HANDLER_COMPONENT_TASK)
        if not config:
            return ()

        # None: default of the runner
        grace = parse_grace(component_context.properties.get(ipopo_constants.IPOPO_TASK_GRACE))

        handler = TaskHandler(self, config["method"], grace)
        with self._lock:
            self._handlers.add(handler)
        return (handler,)

    def start(self) -> None:
        """
        Starts following the runner services
        """
        self._context.add_service_listener(self, None, AsyncRunner)
        self._set_runner(self._context.get_service_reference(AsyncRunner), None)

    def stop(self) -> None:
        """
        Releases the runner
        """
        self._context.remove_service_listener(self)
        self._set_runner(None)

    def service_changed(self, event: ServiceEvent[AsyncRunner]) -> None:
        """
        A runner service has been registered or is going away
        """
        svc_ref = event.get_service_reference()
        if event.get_kind() == ServiceEvent.REGISTERED:
            # Only if there is none: two runners can be registered at once
            self._set_runner(svc_ref, None)
        elif event.get_kind() == ServiceEvent.UNREGISTERING and self._set_runner(None, svc_ref):
            # The tasks have been cancelled while their runner still runs: the
            # listeners are called before the end of the unregistration. The
            # departing service is already out of the registry
            # (Framework.unregister_service()): any runner found is another one
            other_ref = self._context.get_service_reference(AsyncRunner)
            if other_ref is not None:
                self._set_runner(other_ref, None)

    def _set_runner(self, svc_ref: ServiceReference[AsyncRunner] | None, expected: Any = _ANY) -> bool:
        """
        Changes the runner and tells every live handler about it

        :param svc_ref: The new runner service, None for none
        :param expected: Change the runner only if it is this one (None for
                         none), checked under the lock
        :return: True if the runner has been changed
        """
        with self._lock:
            if svc_ref is self._runner_ref or (expected is not _ANY and expected is not self._runner_ref):
                return False

            if self._runner_ref is not None:
                self._context.unget_service(self._runner_ref)

            self._runner_ref = svc_ref
            self.runner = self._context.get_service(svc_ref) if svc_ref is not None else None
            handlers = list(self._handlers)

        # Out of the lock: the handlers take the lock of their component
        for handler in handlers:
            handler.on_runner_change()
        return True


@BundleActivator
class Activator(ActivatorProto):
    """
    The bundle activator
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self._factory: _HandlerFactory | None = None
        self._registration: ServiceRegistration[constants.HandlerFactory] | None = None

    def start(self, context: BundleContext) -> None:
        """
        Bundle started
        """
        self._factory = _HandlerFactory(context)
        self._factory.start()
        self._registration = context.register_service(
            constants.HandlerFactory,
            self._factory,
            {constants.PROP_HANDLER_ID: ipopo_constants.HANDLER_COMPONENT_TASK},
        )

    def stop(self, context: BundleContext) -> None:
        """
        Bundle stopped
        """
        if self._registration is not None:
            # Kills the components using the handler
            self._registration.unregister()
            self._registration = None

        if self._factory is not None:
            self._factory.stop()
            self._factory = None


# ------------------------------------------------------------------------------


class _Readiness:
    """
    Awaitable result of ``ready()``: not a coroutine, as it may be left unawaited
    """

    __slots__ = ("_future",)

    def __init__(self, future: "asyncio.Future[bool]") -> None:
        """
        :param future: The future result of the validation
        """
        self._future = future

    def __await__(self) -> Generator[Any, None, bool]:
        """
        Waits for the end of the validation

        :return: True if the component is valid
        """
        # Shielded: a caller which gives up (wait_for()) cancels its own wait only
        valid = yield from asyncio.shield(self._future).__await__()

        # A cancellation asked during the validation (failed @Validate) must
        # reach the task here, wherever the validation ran
        yield from asyncio.sleep(0).__await__()
        return valid


class TaskHandler(constants.ActivationHandler):
    """
    Runs the task of a component and holds its validation until the task is
    ready.

    The members are written under the lock of the component, except
    ``_started``, written by the task. The task reads ``_generation`` without
    the lock: an attribute access is atomic, even without the GIL, and those
    reads only skip work early, every decision being checked again under the
    lock (``_confirm()``, ``_failed()``). ``_started`` only feeds the waiting
    reason, which can then lag behind.
    """

    # Captured for the clean up of a task: see the comment of SERIALIZER_VERSION
    _CancelledError = asyncio.CancelledError
    _logger = _logger

    def __init__(self, factory: _HandlerFactory, method_name: str, grace: float | None) -> None:
        """
        :param factory: The handler factory, which knows the runner to use
        :param method_name: Name of the task method of the component
        :param grace: Seconds left to the task to end once cancelled (None for the default)
        """
        self._factory = factory
        self._method_name = method_name
        self._grace = grace

        self._stored: StoredInstance | None = None
        self._component: Any = None
        self._name = ""

        # Incremented each time the current task, if any, becomes stale
        self._generation = 0

        # Handle of the current task, kept until this task is stale, and its runner
        self._handle: TaskHandle | None = None
        self._runner: AsyncRunner | None = None

        # Generation of the last task whose coroutine has started
        self._started = 0

        # The current task said it was ready
        self._ready = False

        # The component has been validated since then
        self._validated = False

        # Between pre_invalidate() and post_invalidate()
        self._invalidating = False
        self._stopped = False

    def get_kinds(self) -> tuple[str]:
        """
        Returns the kinds of this handler
        """
        return (constants.KIND_ACTIVATION,)

    def manipulate(self, stored_instance: StoredInstance, component_instance: Any) -> None:
        """
        Stores the given StoredInstance bean.

        :param stored_instance: The iPOPO component StoredInstance
        :param component_instance: The component instance
        """
        self._stored = stored_instance
        self._component = component_instance
        self._name = stored_instance.name

    def is_valid(self) -> bool:
        """
        The component can be validated once its task is ready, and only once:
        a life cycle check re-entered from a callback of its invalidation,
        before this handler is told about it, must not validate it again
        """
        stored = self._stored
        return self._ready and not (
            self._validated and stored is not None and stored.state != StoredInstance.VALID
        )

    def get_waiting_reason(self) -> str | None:
        """
        Tells what keeps this handler invalid
        """
        if self._ready:
            return None
        if self._factory.runner is None:
            return "no runner service"
        if self._handle is None:
            return (
                "task not submitted: the component is erroneous, another handler is invalid or "
                "nothing happened since its invalidation"
            )
        if self._started != self._generation:
            return "task not started: the previous task of this component name may still be running"
        return "task not ready"

    def on_others_validity(self, others_valid: bool) -> None:
        """
        Starts the task when everything else is ready for the validation, and
        cancels its preparation when that is not true anymore

        :param others_valid: True if the handlers of the other kinds are all valid
        """
        stored = self._stored
        if (
            stored is None
            or self._stopped
            or self._invalidating
            or stored.state != StoredInstance.INVALID
            or stored._ipopo_service is None
        ):
            # Valid: check_lifecycle() invalidates if needed, pre_invalidate()
            # cancels. A check re-entered from a callback of an invalidation
            # or of a kill must not start anything (the state is INVALID by then)
            return

        # Written under the lock of the factory: a change seen late here is
        # followed by on_runner_change(), which compares it again
        runner = self._factory.runner
        if runner is None or not others_valid or not stored._ipopo_service.running:
            # Nothing to prepare for
            self._cancel()
        elif self._handle is None:
            self._generation += 1
            generation = self._generation
            try:
                # Bound under the lock: a kill() can clear the handler before the task starts
                method = getattr(self._component, self._method_name)
                self._handle = self._factory.serializer.submit(
                    runner, self._name, lambda: self._run(runner, generation, method), self._grace
                )
                self._runner = runner
            except Exception as ex:  # noqa: BLE001
                # A runner which can't take the task, e.g. its loop is closed
                stored.set_erroneous(ex)

    def on_runner_change(self) -> None:
        """
        Called by the handler factory when the runner to use has changed
        """
        stored = self._stored
        if stored is None:
            return

        with stored._lock:
            if self._stopped or stored._ipopo_service is None:
                return

            if self._runner is not self._factory.runner:
                # The component can't stay valid without the loop of its task.
                # Compared to the runner of the task: another one may already
                # have replaced it when this notification comes
                self._cancel()

            stored.check_lifecycle()

    def _cancel(self) -> None:
        """
        Makes the current task stale and asks for its cancellation
        """
        if self._handle is not None or self._ready:
            self._generation += 1
            self._ready = self._validated = False
            handle, self._handle, self._runner = self._handle, None, None
            if handle is not None:
                handle.cancel()

    async def _run(
        self, runner: AsyncRunner, generation: int, method: Callable[..., Coroutine[Any, Any, None]]
    ) -> None:
        """
        The coroutine of the task: runs the method of the component and
        reports its end
        """
        if generation != self._generation:
            # Cancelled from another thread: the request is on its way
            return

        self._started = generation
        ready = self._make_ready(runner, generation)
        try:
            await method(ready)
        except self._CancelledError:
            if generation == self._generation:
                # Not cancelled by this handler: the loop is shutting down or
                # the task cancelled itself
                self._report(runner, generation, RuntimeError("Component task cancelled"))
            raise
        except GeneratorExit:
            # Coroutine closed without running (loop gone): nothing to report
            raise
        except BaseException as ex:
            # A task ended by any exception is a dead task
            self._report(runner, generation, ex)
            if isinstance(ex, (KeyboardInterrupt, SystemExit)):
                raise
        else:
            # A task which returns without calling ready() was a preparation
            ready()

    def _make_ready(self, runner: AsyncRunner, generation: int) -> Callable[[], Awaitable[bool]]:
        """
        Prepares the function given to the task of the given generation
        """
        future: asyncio.Future[bool] | None = None

        def ready() -> Awaitable[bool]:
            """
            Tells the component is ready to be validated. The result can be
            awaited to go on only once the validation is over.

            :return: An awaitable giving True if the component is valid
            """
            nonlocal future
            if future is None:
                future = asyncio.ensure_future(runner.call_sync(lambda: self._confirm(generation)))

            return _Readiness(future)

        return ready

    def _confirm(self, generation: int) -> bool:
        """
        Applies a call to ready(): validates the component if the task is
        still the current one. Must never raise: the task could wait forever.

        :return: True if the component is valid
        """
        stored = self._stored
        if stored is None:
            return False

        with stored._lock:
            if generation != self._generation or stored.state != StoredInstance.INVALID:
                _logger.debug("%s: ready() of a stale task ignored", self._name)
                return False

            self._ready = True
            try:
                stored.check_lifecycle()
            except Exception as ex:
                # check_lifecycle() lets the exceptions of the handlers out
                _logger.exception("%s: error validating the component", self._name)
                self._cancel()
                stored.set_erroneous(ex)

            return stored.state == StoredInstance.VALID

    def _report(self, runner: AsyncRunner, generation: int, error: BaseException) -> None:
        """
        Hands the failure of a task over to a thread which can take locks
        """
        try:
            runner.call_sync(lambda: self._failed(generation, error))
        except RuntimeError:
            self._logger.exception(
                "%s: can't report the failure of the component task: %r", self._name, error
            )

    def _failed(self, generation: int, error: BaseException) -> None:
        """
        Applies the failure of a task: the component becomes erroneous if the
        task was the current one
        """
        stored = self._stored
        if stored is None:
            return

        with stored._lock:
            if generation != self._generation or stored.state == StoredInstance.KILLED:
                _logger.warning("%s: stale component task failed: %r", self._name, error, exc_info=error)
                return

            self._generation += 1
            self._ready = self._validated = False
            self._handle = self._runner = None
            stored.set_erroneous(error)

    def post_validate(self) -> None:
        """
        The component is valid
        """
        self._validated = True

    def pre_invalidate(self) -> None:
        """
        The component is being invalidated: its task is cancelled, and its
        clean up runs on its own
        """
        self._invalidating = True
        self._cancel()

    def post_invalidate(self) -> None:
        """
        The invalidation is over: a new task can be started
        """
        self._invalidating = False

    def stop(self) -> None:
        """
        The component is being killed
        """
        self._stopped = True
        self._cancel()

    def clear(self) -> None:
        """
        Cleans up the handler. The handler can't be used after this method has been called
        """
        self._stored = None
        self._component = None
