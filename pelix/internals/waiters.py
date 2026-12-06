#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Coroutines waiting for a condition set by any thread or by the event loop.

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
import threading
from collections.abc import Callable

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["LoopWaiters"]

# ------------------------------------------------------------------------------


def _wake(future: "asyncio.Future[None]") -> None:
    if not future.done():
        future.set_result(None)


class LoopWaiters:
    """
    Coroutines waiting for a condition. The condition is changed first, then
    :meth:`notify_all` is called, from any thread or from the event loop: each
    waiter is woken on the loop it awaits on.
    """

    __slots__ = ("__lock", "__waiters")

    def __init__(self) -> None:
        self.__lock = threading.Lock()
        self.__waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = set()

    async def wait_for(self, predicate: Callable[[], bool], timeout: float | None = None) -> bool:
        """
        Waits until the predicate holds, without blocking the event loop

        :param predicate: The condition, checked after each notification
        :param timeout: Maximum time to wait, in seconds (None: no limit)
        :return: The value of the predicate at the end of the wait
        """
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            entry = (loop, loop.create_future())
            with self.__lock:
                # Checked under the lock of notify_all(): a change made before a
                # notification is either seen here or followed by a wake up
                if predicate():
                    return True
                self.__waiters.add(entry)
            try:
                remaining = None if deadline is None else max(deadline - loop.time(), 0)
                await asyncio.wait_for(entry[1], remaining)
            except TimeoutError:
                return predicate()
            finally:
                with self.__lock:
                    self.__waiters.discard(entry)

    def notify_all(self) -> None:
        """
        Wakes up all the waiting coroutines, so that they check their predicate again
        """
        with self.__lock:
            entries = list(self.__waiters)
        for loop, future in entries:
            try:
                loop.call_soon_threadsafe(_wake, future)
            except RuntimeError:
                # Closed loop: its coroutines won't wait anymore
                pass
