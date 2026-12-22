#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the utility module

:author: Thomas Calmant
"""

# Same version as the tested bundle
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------

import io
import logging
import random
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from typing import Any, cast
from unittest import mock

import pelix.constants
import pelix.framework
from pelix import utilities
from tests.interfaces import IEchoService

# ------------------------------------------------------------------------------


class SynchronizationUtilitiesTest(unittest.TestCase):
    """
    Tests for utility module synchronization methods
    """

    lock: threading.Lock

    def setUp(self) -> None:
        """
        Sets up the test
        """
        self.lock = threading.Lock()

    def testIsLock(self) -> None:
        """
        Tests the is_lock method
        """
        valid = (threading.Lock(), threading.RLock(), threading.Semaphore(), threading.Condition())
        invalid = (None, "", 1234, object())

        for test in valid:
            self.assertTrue(utilities.is_lock(test), f"Valid lock not detected: {type(test).__name__}")

        for test in invalid:
            self.assertFalse(utilities.is_lock(test), f"Invalid lock not detected: {type(test).__name__}")

    @utilities.SynchronizedClassMethod("lock")
    def testSynchronizedClassMethod(self) -> None:
        """
        Tests the @SynchronizedClassMethod decorator
        """
        # Just test if the lock is really locked
        self.assertFalse(self.lock.acquire(False), "Method is not locked")

    def testSynchronizedMethod(self, no_lock: bool = False) -> None:
        """
        Tests the @Synchronized decorator, with or without a given lock

        :param no_lock: If True, create the lock, else let the decorator do it
        """
        # Thread results: ID -> starting time
        result: dict[int, float] = {}

        # Synchronization lock
        if no_lock:
            lock = None
        else:
            lock = threading.Lock()

        @utilities.Synchronized(lock)
        def sleeper(wait: float, sleep_id: int) -> None:
            """
            Sleeps during *wait* seconds
            """
            if lock is not None:
                self.assertFalse(lock.acquire(False), "Lock not locked")

            result[sleep_id] = time.time()
            time.sleep(wait)

        # Get first call time
        start = time.time()

        # Launch first waiter
        thread1 = threading.Thread(target=sleeper, args=(0.5, 1))
        thread1.start()

        # Wait a little before starting 2nd thread: on Windows, thread 2
        # can start before thread 1
        time.sleep(0.1)

        # Launch second waiter
        thread2 = threading.Thread(target=sleeper, args=(0, 2))
        thread2.start()

        # Get intermediate time
        interm = time.time()

        # Wait for threads
        for thread in (thread1, thread2):
            thread.join()

        # Validate conditions :
        # .. Thread 1 started after start (obvious)
        self.assertGreaterEqual(result[1], start, "Thread 1 started too soon")

        # .. Thread 2 started at least 0.4 secs after thread 1
        # (due to the lock)
        # (0.4 instead of 0.5: some systems are not that precise)
        self.assertGreaterEqual(
            result[2], result[1] + 0.4, f"Thread 2 started too soon (after {result[2] - result[1]}s)"
        )

        # .. Thread 2 must not have blocked the main thread
        self.assertGreater(result[2], interm, "Thread 2 blocked the main thread")

    def testSynchronizedMethod2(self) -> None:
        """
        Tests the @Synchronized decorator, without a given lock
        """
        self.testSynchronizedMethod(True)

    def testNoLockException(self) -> None:
        """
        Verifies that @SynchronizedClassMethod raises an error when no lock
        is given
        """
        try:

            @utilities.SynchronizedClassMethod()
            def dummy() -> None:
                pass

            self.fail("@SynchronizedClassMethod() should raise a ValueError")
        except ValueError:
            # We must be there to succeed
            pass

        try:

            @utilities.SynchronizedClassMethod(None)  # type: ignore
            def dummy() -> None:
                pass

            self.fail("@SynchronizedClassMethod(None) should raise a ValueError")
        except ValueError:
            # We must be there to succeed
            pass

    def testNoneLockException(self) -> None:
        """
        Verifies that @SynchronizedClassMethod raises an error when a None lock
        is used for locking
        """
        self.lock = None  # type: ignore
        self.assertRaises(AttributeError, self.testSynchronizedClassMethod)


# ------------------------------------------------------------------------------


class UtilitiesTest(unittest.TestCase):
    """
    Tests for utility module methods
    """

    def testReadOnlyProperty(self) -> None:
        """
        Tests the read only property generator
        """
        value_1 = 42
        value_2 = random.random()

        # Prepare the class members
        class Dummy:
            inside = utilities.read_only_property(value_1)

        Dummy.outside = utilities.read_only_property(value_2)  # type: ignore

        # Work on an instance
        instance = Dummy()

        # Test read values
        self.assertEqual(instance.inside, value_1, "Invalid initial value (in)")
        self.assertEqual(instance.outside, value_2, "Invalid initial value (out)")  # type: ignore

        # Test set values
        try:
            instance.inside = random.random()
            self.fail("Instance value (in) must not be modified.")
        except AttributeError:
            # We must be there
            pass

        try:
            instance.outside = random.random()  # type: ignore
            self.fail("Instance value (out) must not be modified.")
        except AttributeError:
            # We must be there
            pass

        # Test final values (just in case)
        self.assertEqual(instance.inside, value_1, "Invalid final value (in)")
        self.assertEqual(instance.outside, value_2, "Invalid final value (out)")  # type: ignore

    def testRemoveAllOccurrences(self) -> None:
        """
        Tests the remove_all_occurrences() method
        """
        try:
            # Must not raise an exception
            utilities.remove_all_occurrences(None, 12)  # type: ignore
        except:  # noqa: E722
            self.fail("remove_all_occurrences(None) must not raise an exception")

        min_value = -1
        max_value = 4

        # Create a random list
        list_org = []
        for i in range(random.randint(10, 20)):
            list_org.append(random.randint(min_value, max_value))

        # Create a copy
        list_copy = list_org[:]

        # Pick a random element
        for i in range(min_value, max_value + 1):
            # Get the original count
            count_base = list_org.count(i)
            self.assertEqual(list_copy.count(i), count_base, "Copies doesn't have the same count of values")

            # Get the current length of the copy
            len_base = len(list_copy)

            # Remove the element
            utilities.remove_all_occurrences(list_copy, i)

            # The new count must be 0
            self.assertEqual(list_copy.count(i), 0, "Some references remain")

            # The new length must be len_base - count_base
            self.assertEqual(len(list_copy), len_base - count_base, "Incorrect new list size")

    def testIsString(self) -> None:
        """
        Tests the is_string() method
        """
        valid = ["", "aaa", str(42)]
        invalid = [42, None, [], {}, (), b"", b"aaa"]

        for value in valid:
            self.assertTrue(utilities.is_string(value), f"'{value}' is a string")

        for value in invalid:
            self.assertFalse(utilities.is_string(value), f"'{value}' is not a string")

    def testAddRemoveListener(self) -> None:
        """
        Tests add/remove listener methods
        """
        registry: list[Any] = []
        values = (42, "test", (1, 2, 3))

        # None value
        self.assertFalse(utilities.add_listener(registry, None), "None value must not be accepted")

        self.assertFalse(utilities.remove_listener(registry, None), "None value must not be accepted")

        for value in values:
            # Non-present value
            self.assertFalse(utilities.remove_listener(registry, value), "Non-present value removed")

            # Add value
            self.assertTrue(utilities.add_listener(registry, value), "Value has been refused")
            self.assertEqual(registry.count(value), 1, "Value not inserted in registry")

            # Second add
            self.assertFalse(utilities.add_listener(registry, value), "Value has been added twice")
            self.assertEqual(registry.count(value), 1, "Value has been added twice")

        for value in values:
            # Remove value
            self.assertTrue(utilities.remove_listener(registry, value), "Value has not been removed")
            # Ensure the value has been remove
            self.assertEqual(registry.count(value), 0, "Value has not been removed")

            # Second removal
            self.assertFalse(utilities.remove_listener(registry, value), "Value has been removed twice")

    def testUseService(self) -> None:
        """
        Tests utilities.use_service()
        """
        framework = pelix.framework.create_framework([])
        try:
            framework.start()
            context = framework.get_bundle_context()

            # Try without the service reference: TypeError
            self.assertRaises(TypeError, utilities.use_service(context, None).__enter__)  # type: ignore

            # Start the service bundle
            bundle = context.install_bundle("tests.framework.service_bundle")
            bundle.start()

            # Get the service reference
            svc_ref = context.get_service_reference(IEchoService)
            assert svc_ref is not None

            # Use it
            with utilities.use_service(context, svc_ref) as service:
                # Test the usage information
                self.assertIn(
                    context.get_bundle(), svc_ref.get_using_bundles(), "Bundles using the service not updated"
                )

                # Get the service the Pelix way
                got_service = context.get_service(svc_ref)

                # Test the service object
                self.assertIs(service, got_service, "Found a different service.")

                # Clean up the test usage
                context.unget_service(svc_ref)
                got_service = None

                # Re-test the usage information
                self.assertIn(
                    context.get_bundle(), svc_ref.get_using_bundles(), "Bundles using service not kept"
                )

            # Test the usage information
            self.assertNotIn(
                context.get_bundle(), svc_ref.get_using_bundles(), "Bundles using service kept after block"
            )

            # Stop the iPOPO bundle
            bundle.stop()

            # Ensure the service is not accessible anymore
            self.assertRaises(
                pelix.constants.BundleException, utilities.use_service(context, svc_ref).__enter__
            )

            # Uninstall the bundle
            bundle.uninstall()

            # Ensure the service is not accessible anymore
            self.assertRaises(
                pelix.constants.BundleException, utilities.use_service(context, svc_ref).__enter__
            )
        finally:
            framework.stop()
            framework.delete(True)

    def testToIterable(self) -> None:
        """
        Tests the to_iterable() method
        """
        # None value
        self.assertIsNone(utilities.to_iterable(None, True), "None value refused")
        self.assertListEqual(utilities.to_iterable(None, False), [], "None value accepted")  # type: ignore

        # Check iterable types
        for clazz in (list, tuple, set, frozenset):
            iterable = clazz()
            self.assertIs(
                utilities.to_iterable(iterable), iterable, "to_iterable() didn't returned the original object"
            )

        # Check other types
        for value in ("hello", 123, {1: 2}, object()):
            self.assertListEqual(
                utilities.to_iterable(value),  # type: ignore
                [value],
                "to_iterable() didn't returned a list",
            )


# ------------------------------------------------------------------------------


class CountdownEventTest(unittest.TestCase):
    """
    Tests for the CountdownEvent class
    """

    def testInitCheck(self) -> None:
        """
        Tests the value check when creating the event
        """
        for invalid in (-1, 0):
            self.assertRaises(ValueError, utilities.CountdownEvent, invalid)

    def testSteps(self) -> None:
        """
        Tests the count down event behavior
        """
        event = utilities.CountdownEvent(3)
        # Stepping...
        self.assertFalse(event.step(), "Finished on first step...")
        self.assertFalse(event.is_set(), "Set on first step...")
        self.assertFalse(event.step(), "Finished on second step...")
        self.assertFalse(event.is_set(), "Set on second step...")

        # Last one
        self.assertTrue(event.step(), "Not done on last step...")
        self.assertTrue(event.is_set(), "Not set on last step...")

        # No more
        self.assertRaises(ValueError, event.step)
        self.assertTrue(event.is_set(), "Not set after last step...")

    def testWait(self) -> None:
        """
        Tests the wait() method
        """
        event = utilities.CountdownEvent(1)
        self.assertFalse(event.wait(0.1), "Timed out wait must return False")

        start = time.time()
        threading.Timer(1, event.step).start()
        self.assertFalse(event.wait(0.1), "Timed out wait must return False")
        self.assertTrue(event.wait(), "Wait should return true on set")
        self.assertLessEqual(time.time() - start, 2, "Too long to wait")

        self.assertTrue(event.wait(0.5), "Already set event shoudn't block wait()")
        self.assertTrue(event.wait(), "Already set event shoudn't block wait()")


# ------------------------------------------------------------------------------


class EventDataTest(unittest.TestCase):
    """
    Tests for the EventData class
    """

    def testSetClear(self) -> None:
        """
        Tests set() and clear() operations
        """
        # Initial condition
        event = utilities.EventData[Any]()
        self.assertFalse(event.is_set(), "Event initially set")
        self.assertIsNone(event.data, "Non-None data")
        self.assertIsNone(event.exception, "Non-None exception")

        # No-data set
        event.set()
        self.assertTrue(event.is_set(), "Event not set")
        self.assertIsNone(event.data, "Non-None data")
        self.assertIsNone(event.exception, "Non-None exception")

        # Clear
        event.clear()
        self.assertFalse(event.is_set(), "Event still set")
        self.assertIsNone(event.data, "Non-None data")
        self.assertIsNone(event.exception, "Non-None exception")

        # Set data
        data = object()
        event.set(data)
        self.assertTrue(event.is_set(), "Event not set")
        self.assertIs(event.data, data, "Invalid event data")
        self.assertIsNone(event.exception, "Non-None exception")

        # Clear
        event.clear()
        self.assertFalse(event.is_set(), "Event still set")
        self.assertIsNone(event.data, "Non-None data")
        self.assertIsNone(event.exception, "Non-None exception")

    def testException(self) -> None:
        """
        Tests the exception storage
        """
        event = utilities.EventData[Any]()

        # "Raise" an exception
        exception = Exception("Some dummy exception")
        event.raise_exception(exception)

        # Check content
        self.assertTrue(event.is_set(), "Event has not been set")
        self.assertIsNone(event.data, "Non-None data")
        self.assertIs(event.exception, exception, "Invalid exception")

        # Check the behavior of "wait"
        try:
            event.wait()
        except Exception as ex:  # noqa: BLE001
            self.assertIs(ex, exception, "Not the same exception")
            self.assertTrue(event.is_set(), "Event has been cleared")
        else:
            self.fail("Exception not raised")

        # Clear
        event.clear()
        self.assertFalse(event.is_set(), "Event has been set")
        self.assertIsNone(event.data, "Non-None data")
        self.assertIsNone(event.exception, "Non-None exception")

    def testWait(self) -> None:
        """
        Tests the wait() method
        """
        event = utilities.EventData[Any]()
        self.assertFalse(event.wait(0.1), "Timed out wait must return False")

        start = time.time()
        threading.Timer(1, event.set).start()
        self.assertFalse(event.wait(0.1), "Timed out wait must return False")
        self.assertTrue(event.wait(), "Wait should return true on set")
        self.assertLessEqual(time.time() - start, 2, "Too long to wait")

        self.assertTrue(event.wait(0.5), "Already set event shoudn't block wait()")
        self.assertTrue(event.wait(), "Already set event shoudn't block wait()")

    def testWaitException(self) -> None:
        """
        Tests the exception effect on wait()
        """
        event = utilities.EventData[Any]()
        exception = Exception("Some dummy exception")

        # "Raise" an exception
        threading.Timer(0.5, event.raise_exception, [exception]).start()

        # Check the behavior of "wait"
        try:
            event.wait()
        except Exception as ex:  # noqa: BLE001
            self.assertIs(ex, exception, "Not the same exception")
        else:
            self.fail("Exception not raised")

        # Check content
        self.assertTrue(event.is_set(), "Event has been cleared")
        self.assertIsNone(event.data, "Non-None data")
        self.assertIs(event.exception, exception, "Invalid exception")


# ------------------------------------------------------------------------------


class MiscUtilitiesTest(unittest.TestCase):
    """
    Tests various small utility methods
    """

    def testRemoveDuplicates(self) -> None:
        """
        Tests the remove_duplicates() method
        """
        self.assertIsNone(utilities.remove_duplicates(None))  # type: ignore
        self.assertListEqual(utilities.remove_duplicates(["a", "b", "a", "c", "b"]), ["a", "b", "c"])

    def testStr2Bool(self) -> None:
        """
        Tests the str2bool() method
        """
        for value in ("true", "True", "yes", "y", "on", "1", " TRUE "):
            self.assertTrue(utilities.str2bool(value), f"{value!r} should be True")

        for value in (None, "", "false", "no", "0", "whatever"):
            self.assertFalse(utilities.str2bool(value), f"{value!r} should be False")

    def testToBytes(self) -> None:
        """
        Tests the to_bytes() method
        """
        data = b"\xc3\xa9t\xc3\xa9"
        self.assertIs(utilities.to_bytes(data), data)
        for value in ("\u00e9t\u00e9", bytearray(data)):
            with self.subTest(value=value):
                result = utilities.to_bytes(value)
                self.assertIs(type(result), bytes)
                self.assertEqual(result, data)

    def testGetLogLevel(self) -> None:
        """
        Tests the get_log_level() method
        """
        # Integer levels are returned as-is
        self.assertEqual(utilities.get_log_level(42), 42)

        # Level names are converted
        self.assertEqual(utilities.get_log_level("DEBUG"), logging.DEBUG)
        self.assertEqual(utilities.get_log_level("ERROR"), logging.ERROR)

        # Unknown names
        self.assertIsNone(utilities.get_log_level("NO_SUCH_LEVEL"))

    def testDeprecated(self) -> None:
        """
        Tests the Deprecated decorator
        """

        @utilities.Deprecated("Use something else", __name__)
        def old_method(value: int) -> int:
            return value * 2

        # The warning must be logged on the first call only
        with self.assertLogs(__name__, "WARNING") as log_ctx:
            self.assertEqual(old_method(21), 42)
        self.assertTrue(any("Use something else" in line for line in log_ctx.output))

        with self.assertNoLogs(__name__, "WARNING"):
            self.assertEqual(old_method(2), 4)

    def testSetReuseAddressPlatform(self) -> None:
        """
        Tests the options set by set_reuse_address() on each platform
        """
        # SO_EXCLUSIVEADDRUSE only exists on Windows: -5 is its value there
        with mock.patch("socket.SO_EXCLUSIVEADDRUSE", -5, create=True):
            for platform, option in (
                ("linux", socket.SO_REUSEADDR),
                ("darwin", socket.SO_REUSEADDR),
                ("win32", -5),
            ):
                with self.subTest(platform=platform), mock.patch("sys.platform", platform):
                    sock = mock.Mock()
                    utilities.set_reuse_address(sock)
                    sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, option, 1)

    def testSetReuseAddressBind(self) -> None:
        """
        Tests that no other socket can bind the port of a server, even with SO_REUSEADDR
        """
        # Imported here: those modules are much heavier than the utilities
        from pelix.http.basic import _HttpServerFamily
        from pelix.shell.remote import _create_server

        def plain() -> tuple[socket.socket, Any]:
            sock = socket.socket()
            utilities.set_reuse_address(sock)
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            return sock, sock.close

        def http_server() -> tuple[socket.socket, Any]:
            server = _HttpServerFamily(("127.0.0.1", 0), BaseHTTPRequestHandler)
            return server.socket, server.server_close

        def remote_shell() -> tuple[socket.socket, Any]:
            _, server, _ = _create_server(cast(Any, None), "127.0.0.1", 0)

            def close() -> None:
                server.shutdown()
                server.server_close()

            return server.socket, close

        for name, start in (("socket", plain), ("HTTP", http_server), ("remote shell", remote_shell)):
            with self.subTest(server=name):
                server_sock, close = start()
                try:
                    with socket.socket() as other:
                        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        with self.assertRaises(OSError):
                            other.bind(server_sock.getsockname())
                finally:
                    close()

    def testRetryBind(self) -> None:
        """
        Tests that retry_bind() tries again on WSAEADDRINUSE only, a bounded number of times,
        renewing the socket before each new try
        """
        in_use = OSError(10048, "WSAEADDRINUSE")
        # Linux value: errno.EADDRINUSE is WSAEADDRINUSE on Windows
        posix_in_use = OSError(98, "EADDRINUSE")
        attempts = utilities.BIND_ATTEMPTS
        for name, errors, calls, raised in (
            ("first try", [], 1, None),
            ("released", [in_use] * (attempts - 1), attempts, None),
            ("still in use", [in_use] * attempts, attempts, in_use),
            ("POSIX", [posix_in_use], 1, posix_in_use),
        ):
            with self.subTest(name), mock.patch.object(utilities, "BIND_RETRY_DELAY", 0):
                bind = mock.Mock(side_effect=[*errors, None])
                renew = mock.Mock()
                if raised is None:
                    utilities.retry_bind(bind, renew)
                else:
                    with self.assertRaises(OSError) as ctx:
                        utilities.retry_bind(bind, renew)
                    self.assertIs(ctx.exception, raised)
                self.assertEqual(bind.call_count, calls)
                self.assertEqual(renew.call_count, calls - 1)

    def testCloseGracefully(self) -> None:
        """
        Tests that close_gracefully() ends the sending side, drops what the peer still
        sends, and waits for the peer no longer than its timeout
        """
        for name, peer_closes in (("peer closes", True), ("peer silent", False)):
            with self.subTest(name):
                server, peer = socket.socketpair()
                with server, peer:
                    peer.settimeout(2)
                    peer.sendall(b"late data")
                    if peer_closes:
                        peer.shutdown(socket.SHUT_WR)

                    start = time.monotonic()
                    utilities.close_gracefully(server, 0.5)
                    elapsed = time.monotonic() - start

                    # The peer sees the end of the stream
                    self.assertEqual(peer.recv(4096), b"")
                    if peer_closes:
                        self.assertLess(elapsed, 0.4)
                    else:
                        self.assertGreaterEqual(elapsed, 0.4)

    def testRetryBindServers(self) -> None:
        """
        Tests that the HTTP service and the remote shell retry a bind refused by Windows,
        on a new socket
        """
        # Imported here: those modules are much heavier than the utilities
        from pelix.http.basic import _HttpServerFamily
        from pelix.shell.remote import _create_server

        def http_server() -> tuple[socket.socket, Any]:
            server = _HttpServerFamily(("127.0.0.1", 0), BaseHTTPRequestHandler)
            return server.socket, server.server_close

        def remote_shell() -> tuple[socket.socket, Any]:
            _, server, _ = _create_server(cast(Any, None), "127.0.0.1", 0)

            def close() -> None:
                server.shutdown()
                server.server_close()

            return server.socket, close

        real_bind = socket.socket.bind
        for name, start in (("HTTP", http_server), ("remote shell", remote_shell)):
            with self.subTest(server=name):
                calls: list[Any] = []

                def bind(sock: socket.socket, address: Any, calls: list[Any] = calls) -> None:
                    if sys._getframe(1).f_globals.get("__name__") == "socket":
                        # socket.socketpair() binds too on Windows, for the wake-up sockets
                        real_bind(sock, address)
                        return

                    calls.append(sock)
                    if len(calls) == 1:
                        # As Windows does while a connection of the previous server is active
                        raise OSError(10048, "WSAEADDRINUSE")
                    real_bind(sock, address)

                with (
                    mock.patch.object(socket.socket, "bind", bind),
                    mock.patch.object(utilities, "BIND_RETRY_DELAY", 0),
                ):
                    server_sock, close = start()
                close()
                self.assertEqual(len(calls), 2)

                # The socket which failed is closed, and the server uses a new one
                self.assertIsNot(calls[0], calls[1])
                self.assertEqual(calls[0].fileno(), -1)
                self.assertIs(server_sock, calls[1])


# ------------------------------------------------------------------------------


class XmlDoctypeTest(unittest.TestCase):
    """
    Tests the rejection of XML document type declarations.

    Entities can only be declared in a DTD: refusing document type declarations
    prevents entity expansion attacks on the XML documents Pelix reads from the
    network.
    """

    EDEF = "<endpoint-descriptions><endpoint-description/></endpoint-descriptions>"

    def assertRefused(self, document: Any) -> None:
        """
        The given document must be refused
        """
        self.assertRaises(ValueError, utilities.check_xml_no_doctype, document)

    def assertAccepted(self, document: Any) -> None:
        """
        The given document must be accepted
        """
        utilities.check_xml_no_doctype(document)

    def test_doctype_is_refused(self) -> None:
        """
        A document type declaration must be refused, wherever it is in the prolog
        """
        doctype = '<!DOCTYPE lolz [<!ENTITY lol "lol">]>'
        for document in (
            doctype + self.EDEF,
            f'<?xml version="1.0"?>{doctype}{self.EDEF}',
            f"\n\n \t{doctype}{self.EDEF}",
            f"<!-- a comment -->{doctype}{self.EDEF}",
            f"<!-- <fake> markup -->{doctype}{self.EDEF}",
            f'<?xml version="1.0"?><!--c1--><?pi data?><!--c2-->\n{doctype}{self.EDEF}',
        ):
            with self.subTest(document=document[:40]):
                self.assertRefused(document)

    def test_doctype_is_refused_in_bytes(self) -> None:
        """
        Documents are also read as bytes, e.g. from an MQTT payload
        """
        document = f"<!DOCTYPE a []>{self.EDEF}"
        self.assertRefused(document.encode("utf-8"))
        self.assertRefused(bytearray(document.encode("utf-8")))

    def test_doctype_is_refused_with_bom(self) -> None:
        """
        A byte order mark must not hide a document type declaration
        """
        document = f"<!DOCTYPE a []>{self.EDEF}"
        self.assertRefused(b"\xef\xbb\xbf" + document.encode("utf-8"))
        self.assertRefused(document.encode("utf-16"))
        self.assertRefused("\ufeff" + document)

    def test_valid_documents_are_accepted(self) -> None:
        """
        Documents without a document type declaration must be accepted
        """
        for document in (
            self.EDEF,
            f'<?xml version="1.0" encoding="UTF-8"?>{self.EDEF}',
            f"<!-- a comment --><?pi data?>{self.EDEF}",
            self.EDEF.encode("utf-8"),
            self.EDEF.encode("utf-16"),
            "<root>a &amp; b &lt;c&gt;</root>",
            "<root>mentions &lt;!DOCTYPE in its text</root>",
        ):
            with self.subTest(document=str(document)[:40]):
                self.assertAccepted(document)

    def test_invalid_documents_are_left_to_the_parser(self) -> None:
        """
        The check must not raise on malformed documents: the XML parser gives
        a better error message
        """
        for document in ("", "   \n ", "<!-- unterminated", "<?unterminated", "not xml at all"):
            with self.subTest(document=document):
                self.assertAccepted(document)


# ------------------------------------------------------------------------------


class _LinesReader(utilities.StreamBase[str]):
    """
    Read-only stream returning predefined lines
    """

    _MODE = "r"
    _READABLE = True

    def __init__(self, lines: list[str]) -> None:
        super().__init__()
        self._lines = list(lines)

    def readline(self, limit: int = -1) -> str:
        self._check_open()
        return self._lines.pop(0) if self._lines else ""


class _ListWriter(utilities.StreamBase[str]):
    """
    Write-only stream storing what it receives
    """

    _MODE = "w"
    _WRITABLE = True

    def __init__(self) -> None:
        super().__init__()
        self.written: list[str] = []

    def write(self, data: str) -> int:
        self._check_open()
        self.written.append(data)
        return len(data)


class StreamBaseTest(unittest.TestCase):
    """
    Tests the StreamBase class
    """

    def test_flags(self) -> None:
        """
        Tests the mode and capability flags
        """
        reader = _LinesReader([])
        self.assertEqual(reader.mode, "r")
        self.assertTrue(reader.readable())
        self.assertFalse(reader.writable())
        self.assertFalse(reader.seekable())
        self.assertFalse(reader.isatty())
        self.assertIn("_LinesReader", reader.name)

        writer = _ListWriter()
        self.assertEqual(writer.mode, "w")
        self.assertFalse(writer.readable())
        self.assertTrue(writer.writable())

    def test_unsupported(self) -> None:
        """
        Tests operations that can't be done on those streams
        """
        reader = _LinesReader(["a"])
        writer = _ListWriter()

        for method, args in (
            (reader.fileno, ()),
            (reader.seek, (0,)),
            (reader.tell, ()),
            (reader.truncate, ()),
            (reader.write, ("a",)),
            (writer.read, ()),
            (writer.readline, ()),
        ):
            self.assertRaises(io.UnsupportedOperation, method, *args)

        # The standard exception is an OSError
        self.assertRaises(OSError, writer.fileno)

    def test_close(self) -> None:
        """
        Tests the close() method and the context manager behaviour
        """
        writer = _ListWriter()
        with writer as stream:
            self.assertIs(stream, writer)
            self.assertFalse(writer.closed)
            stream.write("a")

        self.assertTrue(writer.closed)
        self.assertEqual(writer.written, ["a"])

        # Closing twice is allowed
        writer.close()

        # Using a closed stream isn't
        self.assertRaises(ValueError, writer.write, "b")
        self.assertRaises(ValueError, writer.flush)
        self.assertRaises(ValueError, writer.isatty)

        reader = _LinesReader(["a"])
        reader.close()
        self.assertRaises(ValueError, reader.readline)

    def test_read_lines(self) -> None:
        """
        Tests iteration and readlines(), which stop at the first empty line
        """
        lines = ["a\n", "bc\n", "def\n"]
        self.assertEqual(list(_LinesReader(lines)), lines)
        self.assertEqual(_LinesReader(lines).readlines(), lines)
        self.assertEqual(_LinesReader([]).readlines(), [])

        # Stop as soon as the hint is reached
        self.assertEqual(_LinesReader(lines).readlines(3), lines[:2])
        self.assertEqual(_LinesReader(lines).readlines(0), lines)

    def test_writelines(self) -> None:
        """
        Tests writelines()
        """
        writer = _ListWriter()
        writer.writelines(line for line in ("a", "b"))
        self.assertEqual(writer.written, ["a", "b"])


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
