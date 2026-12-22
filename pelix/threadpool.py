#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix Utilities: Cached thread pool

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

import contextvars
import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pelix.utilities import EventData

# ------------------------------------------------------------------------------

# Documentation strings format
__docformat__ = "restructuredtext en"

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

__all__ = ["EventData", "FutureResult", "ThreadPool"]

# ------------------------------------------------------------------------------


class FutureResult:
    """
    An object to wait for the result of a threaded execution
    """

    __slots__ = ("__callback", "__extra", "_done_event", "_logger")

    def __init__(self, logger: logging.Logger | None = None) -> None:
        """
        Sets up the FutureResult object

        :param logger: The Logger to use in case of error (optional)
        """
        self._logger = logger or logging.getLogger(__name__)
        self._done_event: EventData[Any] = EventData()
        self.__callback: Callable[[Any, BaseException | None, Any], None] | None = None
        self.__extra: Any = None

    def __notify(self) -> None:
        """
        Notify the given callback about the result of the execution
        """
        if self.__callback is not None:
            try:
                self.__callback(
                    self._done_event.data,
                    self._done_event.exception,
                    self.__extra,
                )
            except Exception:
                self._logger.exception("Error calling back method")

    def set_callback(
        self, method: Callable[[Any, BaseException | None, Any], None] | None, extra: Any = None
    ) -> None:
        """
        Sets a callback method, called once the result has been computed or in
        case of exception.

        The callback method must have the following signature:
        ``callback(result, exception, extra)``.

        :param method: The method to call back in the end of the execution
        :param extra: Extra parameter to be given to the callback method
        """
        self.__callback = method
        self.__extra = extra
        if self._done_event.is_set():
            # The execution has already finished
            self.__notify()

    def execute(
        self, method: Callable[..., Any], args: tuple[Any, ...] | None, kwargs: dict[str, Any] | None
    ) -> None:
        """
        Execute the given method and stores its result.
        The result is considered "done" even if the method raises an exception

        :param method: The method to execute
        :param args: Method positional arguments
        :param kwargs: Method keyword arguments
        :raise Exception: The exception raised by the method
        """
        if args is None:
            args = ()

        if kwargs is None:
            kwargs = {}

        try:
            # Call the method
            result = method(*args, **kwargs)
        except Exception as ex:
            # Something went wrong: propagate to the event and to the caller
            self._done_event.raise_exception(ex)
            raise
        else:
            # Store the result
            self._done_event.set(result)
        finally:
            # In any case: notify the call back (if any)
            self.__notify()

    def done(self) -> bool:
        """
        Returns True if the job has finished, else False
        """
        return self._done_event.is_set()

    def result(self, timeout: float | None = None) -> Any:
        """
        Waits up to timeout for the result the threaded job.
        Returns immediately the result if the job has already been done.

        :param timeout: The maximum time to wait for a result (in seconds)
        :raise OSError: The timeout raised before the job finished
        :raise Exception: The exception encountered during the call, if any
        """
        if self._done_event.wait(timeout):
            return self._done_event.data
        else:
            raise OSError("Timeout raised")


# ------------------------------------------------------------------------------


@dataclass
class _QueuedTask:
    """
    Keep track of a queued task
    """

    method: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    future: FutureResult

    # Context of the caller, to run the task with the same context variables.
    # Defaulted so that the _STOP sentinel can still be built
    context: contextvars.Context | None = None


_STOP = _QueuedTask(lambda: ..., (), {}, FutureResult())


class ThreadPool:
    """
    Executes the tasks stored in a FIFO in a thread pool
    """

    def __init__(
        self,
        max_threads: int,
        min_threads: int = 1,
        queue_size: int = 0,
        timeout: float = 60,
        logname: str | None = None,
    ) -> None:
        """
        Sets up the thread pool.

        Threads are kept alive 60 seconds (timeout argument).

        :param max_threads: Maximum size of the thread pool
        :param min_threads: Minimum size of the thread pool
        :param queue_size: Size of the task queue (0 for infinite)
        :param timeout: Queue timeout (in seconds, 60s by default)
        :param logname: Name of the logger
        :raise ValueError: Invalid number of threads
        """
        # Validate parameters
        try:
            max_threads = int(max_threads)
            if max_threads < 1:
                raise ValueError("Pool size must be greater than 0")
        except (TypeError, ValueError) as ex:
            raise ValueError(f"Invalid pool size: {ex}")

        try:
            min_threads = int(min_threads)
            if min_threads < 0:
                min_threads = 0
            elif min_threads > max_threads:
                min_threads = max_threads
        except (TypeError, ValueError) as ex:
            raise ValueError(f"Invalid pool size: {ex}")

        # The logger
        self._logger = logging.getLogger(logname or __name__)

        # The loop control event
        self._done_event = threading.Event()
        self._done_event.set()

        # The task queue
        try:
            queue_size = int(queue_size)
        except (TypeError, ValueError):
            # Not a valid integer
            queue_size = 0

        self._queue = queue.Queue[_QueuedTask](queue_size)
        self._timeout = timeout
        self.__lock = threading.RLock()

        # The thread pool
        self._min_threads = min_threads
        self._max_threads = max_threads
        self._threads: list[threading.Thread] = []

        # Thread count
        self._thread_id = 0

        # Current number of threads, active and alive,
        # and number of task waiting
        self.__nb_threads = 0
        self.__nb_active_threads = 0
        self.__nb_pending_task = 0

    def start(self) -> None:
        """
        Starts the thread pool. Does nothing if the pool is already started.
        """
        if not self._done_event.is_set():
            # Stop event not set: we're running
            return

        # Clear the stop event
        self._done_event.clear()

        # Compute the number of threads to start to handle pending tasks
        nb_pending_tasks = self._queue.qsize()
        if nb_pending_tasks > self._max_threads:
            nb_threads = self._max_threads
        elif nb_pending_tasks < self._min_threads:
            nb_threads = self._min_threads
        else:
            nb_threads = nb_pending_tasks

        # The pending tasks were already counted by enqueue()
        for _ in range(nb_threads):
            self.__start_thread()

    def __start_thread(self) -> bool:
        """
        Starts a new thread, if possible
        """
        with self.__lock:
            if self.__nb_threads >= self._max_threads:
                # Can't create more threads
                return False

            if self._done_event.is_set():
                # We're stopped: do nothing
                return False

            # Prepare thread and start it
            name = f"{self._logger.name}-{self._thread_id}"
            self._thread_id += 1

            thread = threading.Thread(target=self.__run, name=name)
            thread.daemon = True
            try:
                self.__nb_threads += 1
                thread.start()
                self._threads.append(thread)
                return True
            except (RuntimeError, OSError):
                self.__nb_threads -= 1
                return False

    def stop(self) -> None:
        """
        Stops the thread pool. Does nothing if the pool is already stopped.
        """
        if self._done_event.is_set():
            # Stop event set: we're stopped
            return

        # Set the stop event
        self._done_event.set()

        with self.__lock:
            # Add something in the queue (to unlock the join())
            try:
                for _ in self._threads:
                    self._queue.put(_STOP, True, self._timeout)
            except queue.Full:
                # There is already something in the queue
                pass

            # Copy the list of threads to wait for
            threads = self._threads[:]

        # Join threads outside the lock
        for thread in threads:
            while thread.is_alive():
                # Wait 3 seconds
                thread.join(3)
                if thread.is_alive():
                    # Thread is still alive: something might be wrong
                    self._logger.warning("Thread %s is still alive...", thread.name)

        # Clear storage
        del self._threads[:]
        self.clear()

    def enqueue(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> FutureResult:
        """
        Queues a task in the pool.

        Tasks can be enqueued while the pool is stopped (or not yet started):
        they will be executed once the pool is started.

        The task is executed in a copy of the context of the caller, so it sees the
        context variables set here, and what it sets reaches neither the caller nor
        the next task run by the same thread.

        :param method: Method to call
        :return: A FutureResult object, to get the result of the task
        :raise ValueError: Invalid method
        :raise Full: The task queue is full
        """
        return self.__queue_task(method, args, kwargs, True)

    def offer(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> FutureResult | None:
        """
        Queues a task as enqueue() does, but only if the queue has room: never
        waits for it

        :param method: Method to call
        :return: A FutureResult object, or None if the queue is full
        :raise ValueError: Invalid method
        """
        try:
            return self.__queue_task(method, args, kwargs, False)
        except queue.Full:
            return None

    @property
    def backlog(self) -> int:
        """
        Number of tasks queued and not yet taken by a thread
        """
        with self.__lock:
            return self.__nb_pending_task - self.__nb_active_threads

    def __queue_task(
        self, method: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any], block: bool
    ) -> FutureResult:
        """
        Queues a task, waiting for room up to the pool timeout if block is True

        :raise ValueError: Invalid method
        :raise Full: The task queue is full
        """
        if not callable(method):
            raise ValueError(f"{method} is not callable.")  # noqa: TRY004

        # Prepare the future result object
        future = FutureResult(self._logger)

        # Copy the caller context: a reused pool thread must not inherit the previous task's
        task = _QueuedTask(method, args, kwargs, future, contextvars.copy_context())
        with self.__lock:
            # Counted before the task is queued: the worker taking it uncounts it
            self.__nb_pending_task += 1
            if self.__nb_pending_task > self.__nb_threads:
                # All threads are taken: start a new one
                self.__start_thread()

        try:
            # Waits for room out of the lock: the workers need it to finish
            # their task, which is what frees room in a bounded queue
            self._queue.put(task, block, self._timeout)
        except BaseException:
            # Full queue or interrupted wait: the task will never run
            with self.__lock:
                self.__nb_pending_task -= 1
            raise
        return future

    def clear(self) -> None:
        """
        Empties the current queue content.
        Returns once the queue have been emptied.
        """
        with self.__lock:
            # Empty the current queue
            try:
                while True:
                    task = self._queue.get_nowait()
                    self._queue.task_done()
                    if task is not _STOP:
                        # Dropped before running: no worker will uncount it
                        self.__nb_pending_task -= 1
            except queue.Empty:
                # Queue is now empty
                pass

        # Wait for the remaining tasks outside the lock
        self.join()

    def join(self, timeout: float | None = None) -> bool:
        """
        Waits for all the tasks to be executed

        :param timeout: Maximum time to wait (in seconds)
        :return: True if the queue has been emptied, else False
        """
        # Check unfinished_tasks instead of empty(): a task taken by a worker
        # thread is out of the queue but still not done
        if not self._queue.unfinished_tasks:
            # Nothing to wait for...
            return True
        elif timeout is None:
            # Use the original join
            self._queue.join()
            return True
        else:
            # Wait for the condition
            with self._queue.all_tasks_done:
                self._queue.all_tasks_done.wait(timeout)
                return not bool(self._queue.unfinished_tasks)

    def __run(self) -> None:
        """
        The main loop
        """
        already_cleaned = False
        try:
            while not self._done_event.is_set():
                try:
                    # Wait for an action (blocking)
                    task = self._queue.get(True, self._timeout)
                    if task is _STOP:
                        # Stop event in the queue: get out
                        self._queue.task_done()
                        return
                except queue.Empty:
                    # Nothing to do yet
                    pass
                else:
                    with self.__lock:
                        self.__nb_active_threads += 1
                    try:
                        # Call the method
                        if task.context is not None:
                            task.context.run(task.future.execute, task.method, task.args, task.kwargs)
                        else:
                            task.future.execute(task.method, task.args, task.kwargs)
                    except Exception:
                        self._logger.exception(
                            "Error executing %s", getattr(task.method, "__name__", repr(task.method))
                        )
                    finally:
                        # Mark the action as executed
                        self._queue.task_done()

                        # Thread is not active anymore
                        with self.__lock:
                            self.__nb_pending_task -= 1
                            self.__nb_active_threads -= 1

                # Clean up thread if necessary
                with self.__lock:
                    extra_threads = self.__nb_threads - self.__nb_active_threads
                    # The counted backlog, not qsize(): a task is counted before it is put
                    backlog = self.__nb_pending_task - self.__nb_active_threads
                    if self.__nb_threads > self._min_threads and extra_threads > backlog:
                        # No more work for this thread
                        # if there are more non active_thread than task
                        # and we're above the  minimum number of threads:
                        # stop this one
                        self.__nb_threads -= 1

                        # To avoid a race condition: decrease the number of
                        # threads here and mark it as already accounted for
                        already_cleaned = True
                        return
        finally:
            # Always clean up
            with self.__lock:
                # Thread stops: clean up references
                try:
                    self._threads.remove(threading.current_thread())
                except ValueError:
                    pass

                if not already_cleaned:
                    self.__nb_threads -= 1
