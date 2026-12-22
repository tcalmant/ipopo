#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Cached thread pool tests

:license: Apache License 2.0
"""

# ------------------------------------------------------------------------------

import contextvars
import queue
import threading
import time
import unittest
import unittest.mock
from typing import Any, TypeVar

from pelix import threadpool
from pelix.utilities import EventData

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

T = TypeVar("T")

_TEST_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("test_var")

# ------------------------------------------------------------------------------


def _slow_call(wait: float, result: T | None = None, event: EventData[Any] | None = None) -> T | None:
    """
    Method that returns after the given time (in seconds)
    """
    if event is not None:
        event.wait(wait)
    else:
        time.sleep(wait)
    return result


def _trace_call(result_list: list[T], result: T) -> None:
    """
    Methods stores the result in the result list
    """
    result_list.append(result)


# ------------------------------------------------------------------------------


class FutureTest(unittest.TestCase):
    """
    Tests the Future utility class
    """

    def _simple_call(self, pos1: Any, pos2: Any, result: Any) -> tuple[Any, Any, Any]:
        """
        Method that returns the 3 given arguments in a tuple
        """
        return pos1, pos2, result

    def _raise_call(self) -> None:
        """
        Method that raises a ValueError exception
        """
        raise ValueError("Buggy method")

    def _callback(self, data: Any, exception: BaseException | None, event: EventData[Any]) -> None:
        """
        Sets up an EventData
        """
        if exception is not None:
            event.raise_exception(exception)
        else:
            event.set(data)

    def testSimple(self) -> None:
        """
        Simple, error-less execution
        """
        # Create the future object
        future = threadpool.FutureResult()

        # Assert we have no result yet
        self.assertFalse(future.done(), "Execution flag up")
        self.assertRaises(OSError, future.result, 0)

        # Execute the method
        result1, result2, result3 = range(3)
        future.execute(self._simple_call, (result1, result2), {"result": result3})

        # Assert it is done
        self.assertTrue(future.done(), "Execution flag not updated")
        self.assertEqual(future.result(), (result1, result2, result3), "Invalid result")

    def testRaise(self) -> None:
        """
        Tests the traversal of an exception
        """
        # Let the method raise its exception
        future = threadpool.FutureResult()

        try:
            future.execute(self._raise_call, None, None)
        except ValueError as ex:
            exception = ex
        else:
            self.fail("Execute didn't propagate the error")

        # The call must be considered as done
        self.assertTrue(future.done(), "Execution flag not updated")
        try:
            future.result()
        except ValueError as ex:
            self.assertIs(ex, exception, "Result exception changed")
        else:
            self.fail("Result didn't propagate the error")

    def testTimeout(self) -> None:
        """
        Checks the timeout exit of result()
        """
        future = threadpool.FutureResult()
        result = object()

        # Call the method in a new thread
        thread = threading.Thread(target=future.execute, args=(_slow_call, (1, result), None))
        thread.daemon = True
        thread.start()

        # Check without wait
        self.assertRaises(OSError, future.result, 0)
        self.assertFalse(future.done(), "Execution flag up")

        # Check waiting a little
        self.assertRaises(OSError, future.result, 0.2)
        self.assertFalse(future.done(), "Execution flag up")

        # Check waiting longer
        self.assertIs(future.result(2), result, "Invalid result")
        self.assertTrue(future.done(), "Execution flag not updated")

    def testCallback(self) -> None:
        """
        Tests the callback method
        """
        # Set the callback before calling the method
        flag = threadpool.EventData[Any]()
        future = threadpool.FutureResult()
        future.set_callback(self._callback, flag)
        self.assertFalse(flag.is_set(), "Flag already set")

        # Execute
        args = (1, 2, 3)
        future.execute(self._simple_call, args, None)

        # Check event content
        self.assertTrue(flag.is_set(), "Callback method not called")
        self.assertIsNone(flag.exception, "Exception set")
        self.assertEqual(flag.data, args, "Data not set")

        # ... Re-set the callback (should be re-called)
        flag.clear()
        self.assertFalse(flag.is_set(), "Flag already set")
        future.set_callback(self._callback, flag)

        # Check event content
        self.assertTrue(flag.is_set(), "Callback method not called")
        self.assertIsNone(flag.exception, "Exception set")
        self.assertEqual(flag.data, args, "Data not set")

    def testCallbackException(self) -> None:
        """
        Tests the callback method in case of exception
        """
        # Set the callback before calling the method
        flag = threadpool.EventData[Any]()
        future = threadpool.FutureResult()
        future.set_callback(self._callback, flag)
        self.assertFalse(flag.is_set(), "Flag already set")

        # Execute
        try:
            future.execute(self._raise_call, None, None)
        except Exception as ex:  # noqa: BLE001
            # Store it
            exception = ex
        else:
            self.fail("Exception wasn't propagated")

        # Check event content
        self.assertTrue(flag.is_set(), "Callback method not called")
        self.assertIs(flag.exception, exception, "Exception not set")
        self.assertIsNone(flag.data, "Data set")

        # ... Re-set the callback (should be re-called)
        flag.clear()
        self.assertFalse(flag.is_set(), "Flag already set")
        future.set_callback(self._callback, flag)

        # Check event content
        self.assertTrue(flag.is_set(), "Callback method not called")
        self.assertIs(flag.exception, exception, "Exception not set")
        self.assertIsNone(flag.data, "Data set")

    def testBadCallback(self) -> None:
        """
        Tests behavior on callback error
        """
        future = threadpool.FutureResult()
        args = (1, 2, 3)
        flag = threadpool.EventData[Any]()

        def dummy() -> None:
            """
            Callback without arguments
            """
            flag.set()

        # Bad number of arguments: no exception must be raised
        future.set_callback(dummy)  # type: ignore
        future.execute(self._simple_call, args, None)
        self.assertFalse(flag.is_set(), "Flag shouldn't be set...")

        def raising(data: Any, exception: BaseException | None, ex: Any) -> None:
            """
            Callback raising an exception
            """
            flag.set()
            raise ex

        exception = ValueError("Dummy error")
        future.set_callback(raising, exception)
        self.assertTrue(flag.is_set(), "Callback not called")


# ------------------------------------------------------------------------------


class ThreadPoolTest(unittest.TestCase):
    """
    Tests the thread pool utility class
    """

    def setUp(self) -> None:
        """
        Sets up the test
        """
        # Pool member
        self.pool: threadpool.ThreadPool = None  # type: ignore

    def tearDown(self) -> None:
        """
        Cleans up the test
        """
        # Clear pool, if any
        if self.pool is not None:
            self.pool.stop()

    def testInitParameters(self) -> None:
        """
        Tests the validity checks on thread pool creation
        """
        # Invalid maximum number of threads
        for invalid_nb in (0, -1, 0.1, "abc"):
            # Invalid max threads
            self.assertRaises(ValueError, threadpool.ThreadPool, invalid_nb)

        # Invalid minimum threads
        self.assertRaises(ValueError, threadpool.ThreadPool, 10, "abc")

        # Normalization of the minimum number of thread
        # ... < 0 => 0
        pool = threadpool.ThreadPool(10, -1)
        self.assertEqual(pool._min_threads, 0)

        # ... > max => max
        pool = threadpool.ThreadPool(10, 100)
        self.assertEqual(pool._min_threads, 10)

        # Check queue size
        for queue_size in (-1, 0, 0.1, "abc"):
            pool = threadpool.ThreadPool(10, queue_size=queue_size)  # type: ignore
            self.assertLessEqual(pool._queue.maxsize, 0)

    def testDoubleStartStop(self) -> None:
        """
        Check double call to start() and stop()
        """
        self.pool = threadpool.ThreadPool(1)
        result_list: list[Any] = []

        # Enqueue the call
        future = self.pool.enqueue(_trace_call, result_list, None)

        # Double start
        self.pool.start()
        self.pool.start()

        # Wait for the result
        future.result()

        # Ensure the method has been called only once
        self.assertEqual(len(result_list), 1)

        # Double stop: shouldn't raise any error
        self.pool.stop()
        self.pool.stop()

    def testPreStartEnqueue(self) -> None:
        """
        Tests the late start of the poll
        """
        self.pool = threadpool.ThreadPool(1)
        result = object()

        # Add the call to the queue
        future = self.pool.enqueue(_slow_call, 0, result)
        self.assertFalse(future.done(), "Execution flag up")

        # Start the pool
        self.pool.start()

        # Wait for the result
        self.assertIs(future.result(1), result, "Invalid result")
        self.assertTrue(future.done(), "Execution flag not updated")

        # Stop the pool
        self.pool.stop()

        # Create a new pool
        max_threads = 5
        futures = []

        # Prepare the pool
        self.pool = threadpool.ThreadPool(max_threads)

        # Enqueue more tasks than the maximum threads for the pool
        for i in range(max_threads * 2):
            futures.append(self.pool.enqueue(_slow_call, 0, result))

        # Start the pool
        self.pool.start()

        # Ensure all methods are called
        for future in futures:
            future.result(2)

        # Stop the pool
        self.pool.stop()

    def testPreRestartEnqueue(self) -> None:
        """
        Tests the restart of the poll
        """
        self.pool = threadpool.ThreadPool(1)
        result = object()

        # Start the pool
        self.pool.start()

        # Add the call to the queue
        future = self.pool.enqueue(_slow_call, 0, result)

        # Wait for the result
        self.assertIs(future.result(1), result, "Invalid result")
        self.assertTrue(future.done(), "Execution flag not updated")

        # Stop the pool
        self.pool.stop()

        # Add the call to the queue
        future = self.pool.enqueue(_slow_call, 0, result)
        self.assertFalse(future.done(), "Execution flag up")

        # Start the pool
        self.pool.start()

        # Wait for the result
        self.assertIs(future.result(5), result, "Invalid result")
        self.assertTrue(future.done(), "Execution flag not updated")

    def testException(self) -> None:
        """
        Tests if an exception is correctly hidden
        """

        # Define the exception
        def thrower(ex: Exception) -> None:
            raise ex

        exception = ValueError("Some error")

        # Start the pool
        self.pool = threadpool.ThreadPool(1)
        self.pool.start()

        # Enqueue the method
        future = self.pool.enqueue(thrower, exception)

        # Wait for the method to be executed
        self.pool.join()

        # Method has been called
        self.assertTrue(future.done())

        try:
            future.result()
        except ValueError as catched_ex:
            # result() must raise the exact exception
            self.assertIs(catched_ex, exception)

    def testClearWaitsForRunningTask(self) -> None:
        """
        Tests that clear() waits for the task taken by a worker thread and
        doesn't deadlock while doing so
        """
        self.pool = threadpool.ThreadPool(1)

        # Pause the worker thread between the queue get() and the task
        # execution, to simulate an in-flight task
        got_task = threading.Event()
        release_worker = threading.Event()
        task_executed = threading.Event()
        original_get = self.pool._queue.get

        def paused_get(block: bool = True, timeout: float | None = None) -> Any:
            task = original_get(block, timeout)
            if block:
                # Blocking call: we're in the worker thread
                got_task.set()
                release_worker.wait(5)
            return task

        self.pool._queue.get = paused_get  # type: ignore
        self.pool.start()

        # Enqueue a task and wait for the worker to grab it
        self.pool.enqueue(task_executed.set)
        self.assertTrue(got_task.wait(5), "Worker didn't take the task")

        # Call clear() from another thread
        clear_done = threading.Event()
        executed_before_clear_returned = False

        def call_clear() -> None:
            nonlocal executed_before_clear_returned
            self.pool.clear()
            executed_before_clear_returned = task_executed.is_set()
            clear_done.set()

        thread = threading.Thread(target=call_clear, daemon=True)
        thread.start()

        # Let clear() reach its waiting point, then release the worker
        time.sleep(0.2)
        release_worker.set()

        # clear() must return: the worker needs the pool lock to finish
        # the task
        self.assertTrue(clear_done.wait(5), "clear() deadlocked")

        # ... and it must have waited for the in-flight task
        self.assertTrue(executed_before_clear_returned, "clear() returned before the in-flight task was done")
        thread.join(5)

    def testJoin(self) -> None:
        """
        Tests the join() method
        """
        # Start the pool
        self.pool = threadpool.ThreadPool(1)
        self.pool.start()

        # Empty, with or without timeout
        self.assertTrue(self.pool.join())

        start = time.time()
        self.assertTrue(self.pool.join(5))
        end = time.time()
        self.assertLess(end - start, 1)

        # Not empty, without timeout
        self.pool.enqueue(_slow_call, 2)
        start = time.time()
        self.assertTrue(self.pool.join())
        end = time.time()
        self.assertLess(end - start, 3)

        # Really join
        self.pool.join()

        # Not empty, with timeout not reached
        self.pool.enqueue(_slow_call, 1)
        start = time.time()
        self.assertTrue(self.pool.join(5))
        end = time.time()
        self.assertLess(end - start, 3)

        # Really join
        self.pool.join()

        # Not empty, with timeout reached
        # Use an event to ensure that the thread stays alive
        event = threading.Event()
        self.pool.enqueue(_slow_call, 10, event=event)
        start = time.time()
        self.assertFalse(self.pool.join(1))
        end = time.time()
        event.set()
        self.assertLess(end - start, 2)

        # Really join
        self.pool.join()

    def testPendingCount(self) -> None:
        """
        Checks that the count of pending tasks returns to zero, whether the
        tasks were queued before the start or dropped by clear()
        """
        for clear in (False, True):
            with self.subTest(clear=clear):
                self.pool = threadpool.ThreadPool(2)
                for _ in range(3):
                    self.pool.enqueue(_slow_call, 0, None)
                if clear:
                    self.pool.clear()
                self.pool.start()
                self.pool.join()
                time.sleep(0.1)
                self.assertEqual(self.pool._ThreadPool__nb_pending_task, 0)  # type: ignore
                self.pool.stop()

    def testFullQueueWaitsForRoom(self) -> None:
        """
        Checks that enqueueing in a full queue returns once a worker frees room,
        not after the whole timeout
        """
        self.pool = threadpool.ThreadPool(1, queue_size=1, timeout=3)
        self.pool.start()

        # One task running, one waiting: the queue is full
        self.pool.enqueue(_slow_call, 0.4, None)
        time.sleep(0.1)
        self.pool.enqueue(_slow_call, 0.4, None)

        start = time.monotonic()
        self.pool.enqueue(_slow_call, 0, None)
        self.assertLess(time.monotonic() - start, 2)
        self.pool.join()

    def testFailedPutUncounted(self) -> None:
        """
        Checks that a task which could not be queued (full queue, interrupted
        wait) is not counted as pending
        """
        for error in (queue.Full, KeyboardInterrupt):
            with self.subTest(error=error.__name__):
                self.pool = threadpool.ThreadPool(1)
                with unittest.mock.patch.object(self.pool._queue, "put", side_effect=error):
                    self.assertRaises(error, self.pool.enqueue, _slow_call, 0, None)
                self.assertEqual(self.pool._ThreadPool__nb_pending_task, 0)  # type: ignore

    def testOffer(self) -> None:
        """
        Checks that offer() queues while the queue has room, and returns None
        at once when it is full, without counting the refused task
        """
        self.pool = threadpool.ThreadPool(1, queue_size=1, timeout=3)
        self.pool.start()
        event = EventData[Any]()

        # One task running, one waiting: the queue is full
        running = self.pool.offer(_slow_call, 10, None, event)
        self.assertIsNotNone(running)
        time.sleep(0.1)
        waiting = self.pool.offer(_slow_call, 0, 42)
        self.assertIsNotNone(waiting)
        self.assertEqual(self.pool.backlog, 1)

        start = time.monotonic()
        self.assertIsNone(self.pool.offer(_slow_call, 0, None))
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(self.pool.backlog, 1)

        event.set()
        self.assertEqual(waiting.result(2), 42)  # type: ignore
        self.pool.join()
        self.assertEqual(self.pool.backlog, 0)
        self.assertRaises(ValueError, self.pool.offer, "not callable")

    def testCountedTaskKeepsWorker(self) -> None:
        """
        Checks that a task counted but not yet in the queue keeps the idle
        worker which will run it
        """
        self.pool = threadpool.ThreadPool(1, min_threads=0, timeout=0.1)
        self.pool.start()
        put = self.pool._queue.put

        def late_put(*args: Any, **kwargs: Any) -> None:
            # The new worker finds the queue empty before the task is put
            time.sleep(0.3)
            put(*args, **kwargs)

        with unittest.mock.patch.object(self.pool._queue, "put", side_effect=late_put):
            future = self.pool.enqueue(_slow_call, 0, 42)
        self.assertEqual(future.result(2), 42)

    def testMaxThread(self) -> None:
        """
        Checks if the maximum number of threads is respected
        """
        # Start the pool
        self.pool = threadpool.ThreadPool(3)
        self.pool.start()

        # Enqueue & check
        for _ in range(10):
            time.sleep(0.1)
            self.pool.enqueue(_slow_call, 0.8, None)
            self.assertLessEqual(self.pool._ThreadPool__nb_threads, self.pool._max_threads)  # type: ignore

        self.pool.join()


# ------------------------------------------------------------------------------


class ThreadPoolContextTest(unittest.TestCase):
    """
    Tests the propagation of context variables through the thread pool
    """

    def setUp(self) -> None:
        """
        Sets up the test
        """
        self.pool = threadpool.ThreadPool(1)
        self.pool.start()

        # The context of the main thread outlives a test method: give the variable a
        # known value, and take it back afterwards
        self._token = _TEST_VAR.set("initial")

    def tearDown(self) -> None:
        """
        Cleans up the test
        """
        self.pool.stop()
        _TEST_VAR.reset(self._token)

    def testContextIsPropagated(self) -> None:
        """
        The task must see the context variables of its caller
        """
        _TEST_VAR.set("caller")
        future = self.pool.enqueue(_TEST_VAR.get, "unset")
        self.assertEqual(future.result(2), "caller")

    def testContextIsCapturedAtEnqueue(self) -> None:
        """
        The value seen by the task is the one set when it was queued, not the one
        set while it was waiting in the queue
        """
        _TEST_VAR.set("at-enqueue")
        blocker = EventData[Any]()
        self.pool.enqueue(blocker.wait, 5)
        future = self.pool.enqueue(_TEST_VAR.get, "unset")

        # The task is queued behind the blocker: change the value in the meantime
        _TEST_VAR.set("after-enqueue")
        blocker.set(None)

        self.assertEqual(future.result(5), "at-enqueue")

    def testTaskDoesNotLeakIntoTheNextOne(self) -> None:
        """
        A pool thread is reused: what a task sets must not reach the next one
        """
        future = self.pool.enqueue(_TEST_VAR.set, "leaked")
        future.result(2)

        future = self.pool.enqueue(_TEST_VAR.get, "unset")
        self.assertEqual(future.result(2), "initial")

    def testTaskDoesNotAffectTheCaller(self) -> None:
        """
        A task runs in a copy: what it sets must not reach the caller either
        """
        _TEST_VAR.set("caller")
        self.pool.enqueue(_TEST_VAR.set, "task").result(2)
        self.assertEqual(_TEST_VAR.get(), "caller")

    def testHandMadeTaskKeepsTheOldBehaviour(self) -> None:
        """
        A task built without a context (the stop sentinel is one) is still executed,
        in the context of the worker thread, as every task used to be
        """
        task = threadpool._QueuedTask(_TEST_VAR.get, ("unset",), {}, threadpool.FutureResult())
        self.assertIsNone(task.context)

        self.pool._queue.put(task)
        self.assertEqual(task.future.result(2), "unset")


# ------------------------------------------------------------------------------


if __name__ == "__main__":
    unittest.main()
