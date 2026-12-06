#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the iPOPO @ComponentTask decorator, its handler and the task runners.

:author: Thomas Calmant
"""

import asyncio
import contextlib
import math
import threading
import time
import types
import unittest
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest import mock

import pelix.framework
from pelix.constants import SERVICE_RANKING
from pelix.framework import FrameworkFactory
from pelix.internals.statestore import StateStore
from pelix.ipopo.constants import IPOPO_TASK_DEFAULT_GRACE, IPOPO_TASK_GRACE
from pelix.ipopo.decorators import (
    ComponentFactory,
    ComponentTask,
    Invalidate,
    Property,
    Provides,
    Requires,
    RequiresBest,
    RequiresBroadcast,
    RequiresMap,
    RequiresVarFilter,
    Validate,
)
from pelix.ipopo.handlers.constants import KIND_ACTIVATION
from pelix.ipopo.handlers.task import _Serializer
from pelix.ipopo.instance import StoredInstance
from pelix.ipopo.runners import DEFAULT_GRACE, AsyncRunner, parse_grace
from pelix.ipopo.runners.loop import LoopRunner, _Handle
from tests.ipopo import install_bundle, install_ipopo

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

HANDLER_BUNDLE = "pelix.ipopo.handlers.task"
LOOP_RUNNER = "pelix.ipopo.runners.loop"
THREADED_RUNNER = "pelix.ipopo.runners.threaded"

# Runner bundles: transitions on the loop thread, then in a pool
RUNNERS = (LOOP_RUNNER, THREADED_RUNNER)

SPEC = "test.task.service"
DEPENDENCY = "test.task.dependency"
FACTORY = "test-task-factory"
NAME = "test-task"

# ------------------------------------------------------------------------------


class Fatal(BaseException):
    """
    An exception which is not an Exception
    """


def make_factory(run: Callable[..., Any], *decorators: Callable[[type], type], **members: Any) -> type:
    """
    Makes a component factory around the given task

    :param run: The task: ``async def run(self, ready)``
    :param decorators: Class decorators to apply, besides the task and the provided service
    :param members: Other members of the class
    """
    cls: type = type("TaskComponent", (), {"_run": ComponentTask(run), "go": False, **members})
    for decorator in (*decorators, Provides(SPEC), ComponentFactory(FACTORY)):
        cls = decorator(cls)
    return cls


async def settle(turns: int = 20) -> None:
    """
    Lets the tasks of the running loop, and the callbacks queued on it from
    other threads, take a few steps: enough for the chains of awaits of these
    tests, without waiting for a wall-clock delay
    """
    for _ in range(turns):
        await asyncio.sleep(0)


class TaskHandlerTest(unittest.IsolatedAsyncioTestCase):
    """
    Tests the component task handler, with each runner bundle
    """

    # Value of the framework property of the default grace delay
    default_grace: Any = 1

    @contextlib.asynccontextmanager
    async def _framework(self, runner: str | None) -> AsyncGenerator[None]:
        """
        Runs a framework with iPOPO, the task handler and the given runner bundle
        """
        self.framework = FrameworkFactory.get_framework({IPOPO_TASK_DEFAULT_GRACE: self.default_grace})
        self.framework.start()
        self.context = self.framework.get_bundle_context()
        try:
            self.ipopo = install_ipopo(self.framework)
            install_bundle(self.framework, HANDLER_BUNDLE)
            if runner is not None:
                install_bundle(self.framework, runner)
            yield
        finally:
            svc_ref = self.context.get_service_reference(AsyncRunner)
            loop_runner = self.context.get_service(svc_ref) if svc_ref is not None else None
            self.framework.stop()
            FrameworkFactory.delete_framework()
            if runner == LOOP_RUNNER and loop_runner is not None:
                # Nobody waited for the tasks cancelled by the stop
                await asyncio.wait_for(loop_runner.drain(), 5)

    async def _wait(self, condition: Callable[[], Any], message: str = "") -> None:
        """
        Waits for the given condition, with or without threads
        """
        limit = time.monotonic() + 5
        while not condition():
            if time.monotonic() > limit:
                self.fail(f"Timeout: {message or condition}")
            await asyncio.sleep(0.002)

    def _state(self) -> int:
        """
        Returns the state of the test component
        """
        return self.ipopo.get_instance_details(NAME)["state"]

    def _waiting(self) -> list[str]:
        """
        Returns what the test component is waiting for
        """
        return self.ipopo.get_instance_details(NAME)["waiting"]

    def _published(self) -> bool:
        """
        Tests if the service of the test component is registered
        """
        return self.context.get_service_reference(SPEC) is not None

    async def test_life_cycle(self) -> None:
        """
        The component is valid once its task is ready, and the task is
        cancelled, not waited for, when the component is killed
        """
        for runner in RUNNERS:
            with self.subTest(runner=runner):
                await self._life_cycle(runner)

    async def _life_cycle(self, runner: str) -> None:
        """
        Life cycle with the given runner bundle
        """
        events: list[str] = []

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            events.append("started")
            while not self.go:
                await asyncio.sleep(0.002)
            events.append(f"valid={await ready()}")
            try:
                await asyncio.sleep(3600)
            finally:
                await asyncio.sleep(0.01)
                events.append("closed")

        def validate(self: Any, _: Any) -> None:
            events.append("validate")

        async with self._framework(runner):
            self.ipopo.register_factory(self.context, make_factory(run, validate=Validate(validate)))
            component = self.ipopo.instantiate(FACTORY, NAME)
            self.assertEqual(self._state(), StoredInstance.INVALID)

            await self._wait(lambda: events, "task not started")
            self.assertEqual(self._waiting(), ["task not ready"])
            self.assertFalse(self._published())

            component.go = True
            await self._wait(lambda: len(events) == 3, "task not ready")
            self.assertEqual(events, ["started", "validate", "valid=True"])
            self.assertEqual(self._state(), StoredInstance.VALID)
            self.assertEqual(self._waiting(), [])
            self.assertTrue(self._published())

            self.ipopo.kill(NAME)
            self.assertFalse(self._published())
            await self._wait(lambda: events[-1] == "closed", "task not cancelled")

    async def test_dependency_lost(self) -> None:
        """
        A dependency lost during the preparation cancels the task, which is
        started again when the dependency is back
        """
        requirements: dict[str, tuple[Callable[[type], type], ...]] = {
            "Requires": (Requires("_dep", DEPENDENCY),),
            "RequiresBest": (RequiresBest("_dep", DEPENDENCY),),
            "RequiresMap": (RequiresMap("_dep", DEPENDENCY, "key"),),
            "RequiresBroadcast": (RequiresBroadcast("_dep", DEPENDENCY, optional=False),),
            "RequiresVarFilter": (
                RequiresVarFilter("_dep", DEPENDENCY, spec_filter="(key={key})"),
                Property("_key", "key", "a"),
            ),
        }
        for runner in RUNNERS:
            for kind, decorators in requirements.items():
                with self.subTest(runner=runner, requirement=kind):
                    await self._dependency_lost(runner, decorators)

    async def _dependency_lost(self, runner: str, decorators: tuple[Callable[[type], type], ...]) -> None:
        """
        Loss of a dependency declared by the given decorators, with the given runner bundle
        """
        starts: list[bool] = []
        stale: list[bool] = []

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            starts.append(bool(self._dep))
            try:
                while not self.go:
                    await asyncio.sleep(0.002)
            except asyncio.CancelledError:
                # The answer of a stale task must be ignored
                stale.append(await ready())
                raise

        async with self._framework(runner):
            self.ipopo.register_factory(self.context, make_factory(run, *decorators))
            component = self.ipopo.instantiate(FACTORY, NAME)
            self.assertIn("another handler is invalid", self._waiting()[0])

            registration = self.context.register_service(DEPENDENCY, object(), {"key": "a"})
            await self._wait(lambda: starts, "task not started")

            registration.unregister()
            await self._wait(lambda: stale, "task not cancelled")
            self.assertEqual(stale, [False])
            self.assertEqual(self._state(), StoredInstance.INVALID)

            self.context.register_service(DEPENDENCY, object(), {"key": "a"})
            await self._wait(lambda: len(starts) == 2, "task not started again")
            self.assertEqual(self._state(), StoredInstance.INVALID)

            component.go = True
            await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated")
            self.assertEqual(starts, [True, True])

    async def test_failures(self) -> None:
        """
        A task which ends with an exception makes its component erroneous
        """

        async def before_ready(self: Any, ready: Callable[[], Any]) -> None:
            if not self.go:
                raise ValueError("before")
            await ready()

        async def after_ready(self: Any, ready: Callable[[], Any]) -> None:
            await ready()
            if not self.go:
                raise ValueError("after")

        async def base_exception(self: Any, ready: Callable[[], Any]) -> None:
            if not self.go:
                raise Fatal("fatal")

        async def self_cancel(self: Any, ready: Callable[[], Any]) -> None:
            if not self.go:
                raise asyncio.CancelledError

        async def system_exit(self: Any, ready: Callable[[], Any]) -> None:
            if not self.go:
                raise SystemExit(1)

        async def validate_fails(self: Any, ready: Callable[[], Any]) -> None:
            try:
                self.valid = await ready()
            except asyncio.CancelledError:
                # The task of a component which failed to validate stops there
                self.valid = "cancelled"
                raise
            await asyncio.sleep(3600)

        def validate(self: Any, _: Any) -> None:
            if not self.go:
                raise ValueError("validate")

        # Task, expected error, was the component validated first
        cases: dict[str, tuple[Callable[..., Any], type[BaseException], bool]] = {
            "before ready": (before_ready, ValueError, False),
            "after ready": (after_ready, ValueError, True),
            "not an Exception": (base_exception, Fatal, False),
            "cancelled by itself": (self_cancel, RuntimeError, False),
            "@Validate fails": (validate_fails, ValueError, False),
        }
        for runner in RUNNERS:
            for case, (run, error, validated) in cases.items():
                with self.subTest(runner=runner, case=case):
                    await self._failure(runner, run, error, validated, validate, run is validate_fails)

        with self.subTest(runner=THREADED_RUNNER, case="SystemExit"):
            # asyncio lets it out of the loop: the one of the runner must go on
            await self._failure(THREADED_RUNNER, system_exit, SystemExit, False, validate, False)

    async def _failure(
        self,
        runner: str,
        run: Callable[..., Any],
        error: type[BaseException],
        validated: bool,
        validate: Callable[..., None],
        cancelled: bool,
    ) -> None:
        """
        Failure of the given task, with the given runner bundle

        :param error: Expected error of the component
        :param validated: The component is valid before the failure
        :param validate: The @Validate callback of the component
        :param cancelled: The task is cancelled while it waits for its validation
        """
        invalidated: list[bool] = []

        def invalidate(self: Any, _: Any) -> None:
            invalidated.append(True)

        async with self._framework(runner):
            factory = make_factory(
                run, validate=Validate(validate), invalidate=Invalidate(invalidate), valid=None
            )
            self.ipopo.register_factory(self.context, factory)
            component = self.ipopo.instantiate(FACTORY, NAME)
            await self._wait(lambda: self._state() == StoredInstance.ERRONEOUS, "no error")
            self.assertIsInstance(self.ipopo.get_instance_error(NAME), error)
            self.assertFalse(self._published())
            if cancelled:
                await self._wait(lambda: component.valid is not None, "ready() not answered")
                self.assertEqual(component.valid, "cancelled")
            else:
                self.assertEqual(invalidated, [True] if validated else [])

            # Nothing restarts by itself: proving an absence with the threads
            # of the threaded runner takes a delay
            await asyncio.sleep(0.02)
            self.assertEqual(self._state(), StoredInstance.ERRONEOUS)

            component.go = True
            self.ipopo.retry_erroneous(NAME)
            await self._wait(lambda: self._state() == StoredInstance.VALID, "no retry")

    async def test_serialization(self) -> None:
        """
        The task of a component waits for the end of the task of the previous
        component of the same name, and the runner complains about a task
        which doesn't end
        """
        # Grace delay, clean up duration, clean up cut by the second cancellation
        cases = {"short clean up": (None, 0.05, False), "grace expired": (0.05, 3600, True)}
        for runner in RUNNERS:
            for case, (grace, duration, cut) in cases.items():
                with self.subTest(runner=runner, case=case):
                    await self._serialization(runner, grace, duration, cut)

    async def _serialization(self, runner: str, grace: float | None, duration: float, cut: bool) -> None:
        """
        Successor of a task with the given clean up, with the given runner bundle

        :param grace: Grace delay of the first component
        :param duration: Duration of the clean up of the first task
        :param cut: The clean up is cut by the second cancellation
        """
        events: list[str] = []

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            me = self.rank
            events.append(f"start {me}")
            try:
                # With threads, the kill can come before the task resumes
                await ready()
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                if me == 1:
                    try:
                        await asyncio.sleep(duration)
                    except asyncio.CancelledError:
                        events.append("cut 1")
                        raise
                    finally:
                        events.append("end 1")
                raise

        async with self._framework(runner):
            factory = make_factory(run, Property("rank", "rank", 0))
            self.ipopo.register_factory(self.context, factory)
            properties = {} if grace is None else {IPOPO_TASK_GRACE: grace}
            self.ipopo.instantiate(FACTORY, NAME, {"rank": 1, **properties})
            await self._wait(lambda: self._state() == StoredInstance.VALID, "first not valid")

            with contextlib.ExitStack() as stack:
                if cut:
                    logs = stack.enter_context(self.assertLogs(LOOP_RUNNER, "ERROR"))

                self.ipopo.kill(NAME)
                self.ipopo.instantiate(FACTORY, NAME, {"rank": 2})
                self.assertEqual(self._state(), StoredInstance.INVALID)
                self.assertIn("task not started", self._waiting()[0])
                await self._wait(lambda: self._state() == StoredInstance.VALID, "second not valid")

            expected = ["start 1", "end 1", "start 2"]
            if cut:
                expected.insert(1, "cut 1")
                # The complaint tells where the task is stuck
                self.assertIn("in run", logs.output[0])
            self.assertEqual(events, expected)

    async def test_abandoned_task(self) -> None:
        """
        A task abandoned by a stopped threaded runner doesn't block its
        component name on the next runner
        """
        events: list[str] = []

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            events.append("start")
            await ready()
            try:
                await asyncio.sleep(3600)
            finally:
                if len(events) == 1:
                    # A clean up which ignores its cancellations
                    while True:
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.sleep(3600)

        async with self._framework(THREADED_RUNNER):
            self.ipopo.register_factory(self.context, make_factory(run))
            self.ipopo.instantiate(FACTORY, NAME)
            await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated")

            # The handler moves to this runner when the threaded one leaves
            runner = LoopRunner(asyncio.get_running_loop())
            self.context.register_service(AsyncRunner, runner, {})
            bundle = next(b for b in self.context.get_bundles() if b.get_symbolic_name() == THREADED_RUNNER)
            with self.assertLogs("pelix.ipopo.handlers.task", "ERROR") as logs:
                bundle.stop()
                self.assertIn("task not started", self._waiting()[0])

                # Released by the runner as soon as it has closed its loop,
                # which can come after the stop gave up waiting for its thread
                await self._wait(lambda: logs.output, "not abandoned")
                self.assertIn("abandoned by its runner", logs.output[0])
                await self._wait(lambda: self._state() == StoredInstance.VALID, "name still blocked")

            self.assertEqual(events, ["start", "start"])

    async def test_handler_restart(self) -> None:
        """
        The task of a component started after a restart or an update of the
        handler bundle waits for the clean up of the previous one, even on
        another runner
        """
        for action in ("restart", "update"):
            with self.subTest(action=action):
                await self._handler_restart(action)

    async def _handler_restart(self, action: str) -> None:
        """
        Restart or update of the handler bundle during a clean up
        """
        # Running tasks of the component, and their number at each start
        active = [0]
        starts: list[int] = []
        release = asyncio.Event()

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            active[0] += 1
            starts.append(active[0])
            try:
                await ready()
                await asyncio.sleep(3600)
            finally:
                # A clean up which lasts until the end of the restart
                await release.wait()
                active[0] -= 1

        async with self._framework(None):
            loop = asyncio.get_running_loop()
            self.context.register_service(AsyncRunner, LoopRunner(loop), {})
            self.ipopo.register_factory(self.context, make_factory(run))
            self.ipopo.instantiate(FACTORY, NAME)
            await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated")

            # The new handler factory takes the preferred runner
            self.context.register_service(AsyncRunner, LoopRunner(loop), {SERVICE_RANKING: 10})
            bundle = next(b for b in self.context.get_bundles() if b.get_symbolic_name() == HANDLER_BUNDLE)
            if action == "restart":
                bundle.stop()
                bundle.start()
            else:
                bundle.update()

            await settle()
            self.assertEqual(starts, [1])
            release.set()
            await self._wait(lambda: len(starts) == 2, "not started again")
            await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated again")
            self.assertEqual(starts, [1, 1])

    async def test_update_during_clean_up(self) -> None:
        """
        The clean up of a task which ends while the handler bundle is being
        updated (its module emptied) neither fails nor overlaps the next task
        """
        active = [0]
        starts: list[int] = []
        # Loop and event the clean up waits for, set once it waits
        cleanup: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        cleaning = threading.Event()

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            active[0] += 1
            starts.append(active[0])
            try:
                await ready()
                await asyncio.sleep(3600)
            finally:
                if len(starts) == 1:
                    release = asyncio.Event()
                    cleanup.append((asyncio.get_running_loop(), release))
                    cleaning.set()
                    await release.wait()
                active[0] -= 1

        async with self._framework(THREADED_RUNNER):
            self.ipopo.register_factory(self.context, make_factory(run))
            self.ipopo.instantiate(FACTORY, NAME)
            await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated")

            bundle = next(b for b in self.context.get_bundles() if b.get_symbolic_name() == HANDLER_BUNDLE)
            store_context = bundle.get_bundle_context()
            svc_ref = store_context.get_service_reference(StateStore)
            assert svc_ref is not None
            stored = store_context.get_service(svc_ref).get("serializer", range(100))
            assert stored is not None
            # Set when the serializer has forgotten the task, clean up included
            ended = threading.Event()
            serializer = stored.value
            with serializer._lock:
                serializer._tasks[NAME][0].waiters.append(ended.set)
            real_reload = pelix.framework.reload_module

            def reload(module: types.ModuleType) -> types.ModuleType:
                # The module is empty: let the clean up end on the loop thread now.
                # Blocking waits: the update itself blocks its caller
                self.assertTrue(cleaning.wait(5), "clean up not started")
                loop, release = cleanup[0]
                loop.call_soon_threadsafe(release.set)
                self.assertTrue(ended.wait(5), "clean up not ended")
                return real_reload(module)

            with (
                self.assertNoLogs("pelix.ipopo.runners.loop", "ERROR"),
                mock.patch("pelix.framework.reload_module", reload),
            ):
                bundle.update()
                await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated again")

            self.assertEqual(starts, [1, 1])

    async def test_cancelled_successors(self) -> None:
        """
        The successors cancelled while they wait for a task which doesn't
        end leave nothing behind them
        """
        cleaned = asyncio.Event()
        hanging = asyncio.Event()

        async def hang() -> None:
            hanging.set()
            try:
                await asyncio.sleep(3600)
            finally:
                await cleaned.wait()

        async def nothing() -> None:
            pass

        loop = asyncio.get_running_loop()
        serializer = _Serializer()
        previous = serializer.submit(LoopRunner(loop), NAME, hang, None)
        await hanging.wait()
        previous.cancel()

        # The successors run on another runner, as after a change of runner
        runner = LoopRunner(loop)
        for _ in range(50):
            successor = serializer.submit(runner, NAME, nothing, None)
            await self._wait(lambda: previous.waiters, "successor not waiting")
            successor.cancel()
        await runner.drain()

        self.assertEqual(previous.waiters, [])
        self.assertEqual(serializer._tasks[NAME], [previous])
        cleaned.set()
        await self._wait(lambda: NAME not in serializer._tasks, "previous task not forgotten")

    async def test_cancelled_by_loop(self) -> None:
        """
        A task cancelled by its loop before its first step releases its
        component name
        """
        ran: list[str] = []

        async def run(name: str) -> None:
            ran.append(name)

        serializer = _Serializer()
        runner = LoopRunner(asyncio.get_running_loop())
        first = serializer.submit(runner, NAME, lambda: run("first"), None)
        assert isinstance(first.handle, _Handle) and first.handle.task is not None

        # As the shutdown of a loop does
        first.handle.task.cancel()
        serializer.submit(runner, NAME, lambda: run("second"), None)
        await asyncio.wait_for(runner.drain(), 5)
        self.assertEqual(ran, ["second"])
        self.assertNotIn(NAME, serializer._tasks)

    async def test_reentrant_invalidation(self) -> None:
        """
        A life cycle check re-entered from the invalidation of the component
        neither validates it again nor loses its next task
        """
        for runner in RUNNERS:
            with self.subTest(runner=runner):
                await self._reentrant_invalidation(runner)

    async def _reentrant_invalidation(self, runner: str) -> None:
        """
        Restart of a component whose consumer changes one of its dependencies when it is invalidated
        """
        events: list[str] = []
        registrations: list[Any] = []

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            events.append("start")
            await ready()
            await asyncio.sleep(3600)

        def validate(self: Any, _: Any) -> None:
            events.append("validate")

        def invalidate(self: Any, _: Any) -> None:
            events.append("invalidate")

        def consumer_validate(self: Any, _: Any) -> None:
            registrations.append(context.register_service(DEPENDENCY, object(), {}))

        def consumer_invalidate(self: Any, _: Any) -> None:
            # Service event on a dependency of the provider, during its invalidation
            registrations.pop().unregister()

        async with self._framework(runner):
            context = self.context
            factory = make_factory(
                run,
                Requires("_deps", DEPENDENCY, aggregate=True, optional=True),
                validate=Validate(validate),
                invalidate=Invalidate(invalidate),
            )
            consumer: type = type(
                "Consumer", (), {"v": Validate(consumer_validate), "i": Invalidate(consumer_invalidate)}
            )
            consumer = ComponentFactory("test-task-consumer")(Requires("_svc", SPEC)(consumer))
            self.ipopo.register_factory(context, factory)
            self.ipopo.register_factory(context, consumer)
            self.ipopo.instantiate("test-task-consumer", "consumer")

            # New handlers each time: their order in the component varies
            for _ in range(8):
                self.ipopo.instantiate(FACTORY, NAME)
                await self._wait(lambda: len(registrations) == 1, "consumer not validated")
                stored = self.ipopo._IPopoService__instances[NAME]
                handler = stored.get_handlers(KIND_ACTIVATION)[0]
                with stored._lock:
                    # As invalidate() does before it tells the handlers
                    stored.state = StoredInstance.INVALID
                    try:
                        self.assertFalse(handler.is_valid())
                    finally:
                        stored.state = StoredInstance.VALID

                del events[:]
                stored.reconfigure({}, True)
                await self._wait(lambda: events[-1:] == ["validate"], "not validated again")
                self.assertEqual(events, ["invalidate", "start", "validate"])
                self.assertEqual(self._state(), StoredInstance.VALID)
                await self._wait(lambda: len(registrations) == 1, "consumer not validated again")
                self.ipopo.kill(NAME)

    async def test_runner_service(self) -> None:
        """
        The components wait for a runner service, and are invalidated when it leaves
        """
        events: list[str] = []
        release = asyncio.Event()

        async def run(self: Any, ready: Callable[[], Any]) -> None:
            events.append("start")
            await ready()
            try:
                await asyncio.sleep(3600)
            finally:
                # A clean up which outlives the runner of the task
                await release.wait()
                events.append("end")

        async with self._framework(None):
            self.ipopo.register_factory(self.context, make_factory(run))
            self.ipopo.instantiate(FACTORY, NAME)
            self.assertEqual(self._state(), StoredInstance.INVALID)
            self.assertEqual(self._waiting(), ["no runner service"])

            with self.subTest("runner on a closed loop"):
                closed = asyncio.new_event_loop()
                closed.close()
                registration = self.context.register_service(AsyncRunner, LoopRunner(closed), {})
                self.assertEqual(self._state(), StoredInstance.ERRONEOUS)
                self.assertIsInstance(self.ipopo.get_instance_error(NAME), RuntimeError)
                registration.unregister()
                self.assertEqual(self.ipopo.retry_erroneous(NAME), StoredInstance.INVALID)

            with self.subTest("runner coming and leaving"):
                runner = LoopRunner(asyncio.get_running_loop())
                registration = self.context.register_service(AsyncRunner, runner, {})
                await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated")

                # The task moves to another runner when its own leaves, once
                # the clean up of the previous task is over
                other = self.context.register_service(AsyncRunner, LoopRunner(asyncio.get_running_loop()), {})
                registration.unregister()
                await settle()
                self.assertIn("task not started", self._waiting()[0])
                self.assertEqual(events, ["start"])
                release.set()
                await self._wait(lambda: self._state() == StoredInstance.VALID, "not validated again")
                self.assertEqual(events, ["start", "end", "start"])

                other.unregister()
                self.assertEqual(self._state(), StoredInstance.INVALID)
                self.assertEqual(self._waiting(), ["no runner service"])


class LoopRunnerTest(unittest.IsolatedAsyncioTestCase):
    """
    Tests the loop runner alone
    """

    def test_parse_grace(self) -> None:
        """
        A grace delay is a number >= 0, infinity included
        """
        cases: dict[Any, float | None] = {
            None: None,
            0: 0.0,
            "2.5": 2.5,
            "inf": math.inf,
            -1: None,
            "nan": None,
            "invalid": None,
            (): None,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                if expected is None and value is not None:
                    with self.assertLogs("pelix.ipopo.runners", "WARNING"):
                        self.assertIsNone(parse_grace(value))
                else:
                    self.assertEqual(parse_grace(value), expected)

    async def test_infinite_grace(self) -> None:
        """
        The threaded runner stops with an infinite default grace, and gets the
        default one from an invalid framework property
        """
        for grace in ("inf", "invalid"):
            with self.subTest(grace=grace):
                framework = FrameworkFactory.get_framework({IPOPO_TASK_DEFAULT_GRACE: grace})
                framework.start()
                try:
                    context = framework.get_bundle_context()
                    bundle = context.install_bundle(THREADED_RUNNER)
                    bundle.start()
                    svc_ref = context.get_service_reference(AsyncRunner)
                    assert svc_ref is not None
                    runner = context.get_service(svc_ref)
                    expected = math.inf if grace == "inf" else DEFAULT_GRACE
                    self.assertEqual(runner._grace, expected)

                    # The stop waits for the loop thread without overflowing
                    bundle.stop()
                finally:
                    framework.stop()
                    FrameworkFactory.delete_framework()

    async def test_serialization(self) -> None:
        """
        The tasks of a name run one after the other, even when one of them is
        cancelled while it waits, and the runner doesn't order them itself
        """
        runner = LoopRunner(asyncio.get_running_loop())
        serializer = _Serializer()
        events: list[str] = []
        release = asyncio.Event()

        def factory(name: str) -> Callable[[], Any]:
            async def run() -> None:
                events.append(f"start {name}")
                await release.wait()
                events.append(f"end {name}")

            return run

        serializer.submit(runner, "key", factory("a"), None)
        waiting = serializer.submit(runner, "key", factory("b"), None)
        serializer.submit(runner, "key", factory("c"), None)
        serializer.submit(runner, "other key", factory("other"), None)
        runner.submit(factory("direct"), "key")
        await settle()
        self.assertEqual(events, ["start a", "start other", "start direct"])

        # The third task still waits for the first one
        waiting.cancel()
        await settle()
        self.assertEqual(events, ["start a", "start other", "start direct"])

        release.set()
        await asyncio.wait_for(runner.drain(), 5)
        self.assertEqual(
            events,
            [
                "start a",
                "start other",
                "start direct",
                "end a",
                "end other",
                "end direct",
                "start c",
                "end c",
            ],
        )
        self.assertEqual(runner._handles, {})
        self.assertEqual(serializer._tasks, {})

    async def test_cancel_before_start(self) -> None:
        """
        A task cancelled before its creation never creates its coroutine,
        whatever the thread which submits it
        """
        runner = LoopRunner(asyncio.get_running_loop())
        called: list[str] = []

        async def run() -> None:
            called.append("run")

        def factory() -> Any:
            called.append("factory")
            return run()

        def submit_and_cancel() -> None:
            runner.submit(factory, "key").cancel()

        submit_and_cancel()
        thread = threading.Thread(target=submit_and_cancel)
        thread.start()
        thread.join()
        await settle()
        await runner.drain()
        self.assertEqual(called, [])
        self.assertEqual(runner._handles, {})

    def test_lost_creation(self) -> None:
        """
        A task whose creation was still queued when the loop stopped is
        abandoned once the loop is closed
        """
        loop = asyncio.new_event_loop()
        runner = LoopRunner(loop)
        abandoned: list[str] = []

        async def run() -> None:
            abandoned.append("run")

        # Not on the loop thread: the creation is queued
        runner.submit(run, "name", None, lambda: abandoned.append("abandoned"))
        loop.close()
        runner.abandon()
        self.assertEqual(abandoned, ["abandoned"])

    async def test_cancel_timers(self) -> None:
        """
        A task cancelled several times, by several threads or by its
        complaints, has one complaint timer at a time
        """
        runner = LoopRunner(asyncio.get_running_loop(), grace=3600)
        release = asyncio.Event()

        async def run() -> None:
            # A clean up which ignores its cancellations until released
            while not release.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()

        handle = runner.submit(run, "name")
        await asyncio.sleep(0)
        threads = [threading.Thread(target=handle.cancel) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        await settle()
        first = handle._timer
        assert first is not None

        # As a complaint does
        handle._cancel_task()
        self.assertTrue(first.cancelled())
        self.assertFalse(handle._timer.cancelled())

        release.set()
        await asyncio.wait_for(runner.drain(), 5)
        self.assertTrue(handle._timer.cancelled())

    async def test_call_sync(self) -> None:
        """
        A transition runs during the call without executor, else in a thread
        """
        with ThreadPoolExecutor(1) as executor:
            for label, pool in (("inline", None), ("executor", executor)):
                with self.subTest(label):
                    runner = LoopRunner(asyncio.get_running_loop(), pool)
                    thread_id = await runner.call_sync(threading.get_ident)
                    self.assertEqual(thread_id == threading.get_ident(), pool is None)

                    with self.assertRaises(ZeroDivisionError):
                        await runner.call_sync(lambda: 1 // 0)


if __name__ == "__main__":
    unittest.main()
