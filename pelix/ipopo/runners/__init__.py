#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Runners of the component tasks: the specification of the service which runs
the ``@ComponentTask`` coroutines on an event loop. This module doesn't import
asyncio: the implementations are in the other modules of this package.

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

import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Protocol, TypeVar

from pelix.constants import Specification

T = TypeVar("T")

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["DEFAULT_GRACE", "SERVICE_ASYNC_RUNNER", "AsyncRunner", "TaskHandle", "parse_grace"]

# ------------------------------------------------------------------------------

SERVICE_ASYNC_RUNNER = "pelix.ipopo.async_runner"
""" Specification of the service which runs the component tasks """

DEFAULT_GRACE = 5.0
""" Default delay, in seconds, left to a cancelled task before complaining """

_logger = logging.getLogger(__name__)


def parse_grace(value: Any) -> float | None:
    """
    Converts the value of a grace delay property

    :param value: Value of the property (int, float or str), None if absent
    :return: The delay in seconds (``inf`` accepted), None if the value is
             absent or invalid (negative, NaN or not a number)
    """
    if value is None:
        return None

    try:
        grace = float(value)
    except (TypeError, ValueError):
        grace = -1.0

    # "not >=" also rejects NaN
    if not grace >= 0:
        _logger.warning("Invalid grace delay: %r, using the default one", value)
        return None
    return grace


# ------------------------------------------------------------------------------


class TaskHandle(Protocol):
    """
    Handle of a submitted task, usable from any thread
    """

    def cancel(self) -> None:
        """
        Asks for the cancellation of the task, without waiting for its end.
        A task which hasn't started yet never runs its coroutine.
        """
        ...


@Specification(SERVICE_ASYNC_RUNNER)
class AsyncRunner(Protocol):
    """
    Runs coroutines as tasks of an event loop, without ordering them: the
    task handler keeps the tasks of a component name from overlapping, across
    runners. No method blocks its caller.
    """

    def submit(
        self,
        factory: Callable[[], Coroutine[Any, Any, None]],
        name: str,
        grace: float | None = None,
        on_abandon: Callable[[], None] | None = None,
    ) -> TaskHandle:
        """
        Schedules a task running the coroutine made by the given factory.
        Can be called from any thread.

        :param factory: Creates the coroutine, called from the task itself
        :param name: Name of the task, for the logs of the runner
        :param grace: Seconds left to the task to end once cancelled before
                      the runner complains (None for the default of the runner)
        :param on_abandon: Called at most once, from any thread, if the task
                           will never run or end: the runner gives it up once
                           nothing can run it anymore (e.g. its loop is
                           closed), or the task is cancelled by someone else
                           than the caller before its coroutine is created
        :return: The handle to cancel the task
        """
        ...

    def call_sync(self, function: Callable[[], T]) -> Awaitable[T]:
        """
        Runs a synchronous function on behalf of a task: out of the loop
        thread when the runner has threads, else during this call.
        Must be called from a task of this runner.

        :param function: A function which can take locks and call the framework
        :return: An awaitable giving the result of the function
        """
        ...

    async def drain(self) -> None:
        """
        Waits for the end of every task of this runner, e.g. after the stop of
        a framework and before the start of a new one.
        Must be awaited on the loop of this runner.
        """
        ...
