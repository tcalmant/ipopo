#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix async HTTP service test module.

:author: Thomas Calmant
"""

import asyncio
import gc
import http.client as httplib
import importlib.util
import io
import logging
import os
import pathlib
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from typing import Any, cast
from unittest import mock

import tests.http.test_basic as basic_tests
from pelix import http, utilities
from pelix.framework import FrameworkFactory
from tests.http.utils import (
    ASYNC_SERVLET_FACTORY,
    DEFAULT_HOST,
    SIMPLE_SERVLET_FACTORY,
    install_ipopo,
    instantiate_server,
    kill_server,
)

if importlib.util.find_spec("aiohttp") is None:
    raise unittest.SkipTest("aiohttp library not available")

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------


def make_test_class(
    test_class: str,
    servlet_factory: str,
    prop_servlet_path: str,
    servlet_class: str = "SimpleServlet",
    servlet_type: http.ServletType = http.ServletType.SYNC,
    server_factory: str = http.FACTORY_HTTP_ASYNC,
) -> type:
    """
    Creates a test class for the given factory

    :param http_bundle: The HTTP implementation bundle name
    :param factory: The factory name
    :return: A test class
    """
    base_class = cast(type, getattr(basic_tests, test_class))

    return type(
        f"Async{base_class.__name__}",
        (base_class,),
        {
            "http_bundle": "pelix.http.basic_async",
            "http_factory": server_factory,
            "instance_name": f"test-{server_factory.replace('.', '-')}",
            "test_servlet_factory": servlet_factory,
            "test_servlet_path_prop": prop_servlet_path,
            "test_servlet_class_name": servlet_class,
            "test_servlet_type": servlet_type,
            # llhttp only accepts the methods it knows
            "unknown_method_code": 400,
        },
    )


# Test the behaviour of synchronous servlets
AsyncHTTPServiceMethodsTest = make_test_class(
    "BasicHTTPServiceMethodsTest", SIMPLE_SERVLET_FACTORY, http.HTTP_SERVLET_PATH
)
AsyncHTTPServiceServletsTest = make_test_class(
    "BasicHTTPServiceServletsTest", SIMPLE_SERVLET_FACTORY, http.HTTP_SERVLET_PATH
)

FullAsyncHTTPServiceMethodsTest = make_test_class(
    "BasicHTTPServiceMethodsTest",
    ASYNC_SERVLET_FACTORY,
    http.HTTP_SERVLET_ASYNC_PATH,
    "AsyncSimpleServlet",
    http.ServletType.ASYNC,
)
FullAsyncHTTPServiceServletsTest = make_test_class(
    "BasicHTTPServiceServletsTest",
    ASYNC_SERVLET_FACTORY,
    http.HTTP_SERVLET_ASYNC_PATH,
    "AsyncSimpleServlet",
    http.ServletType.ASYNC,
)


BLOCK = b"x" * 64 * 1024
""" A block of the size from which the async service streams a synchronous response """


class StreamingServlet:
    """
    Synchronous servlet writing its body in blocks, waiting for the test
    between the first and the next ones
    """

    def __init__(self) -> None:
        self.release = threading.Event()

    def do_GET(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        """
        Writes the body as the "mode" query parameter says
        """
        mode = request.get_query().get("mode", ["block"])[0]
        if mode == "length":
            response.set_header("content-length", 3 * len(BLOCK))
        response.end_headers()

        if mode == "flush":
            response.write(b"first")
            response.get_wfile().flush()
        elif mode == "small":
            response.write(b"small")
            return
        elif mode == "small-error":
            response.write(b"partial")
            raise ValueError("Error before streaming")
        else:
            response.write(BLOCK)

        # The client must receive the first part before the servlet ends
        if mode in ("block", "flush", "length") and not self.release.wait(10):
            raise TimeoutError("The client did not get the first block")

        if mode == "error":
            raise ValueError("Error after streaming")

        response.write(BLOCK)
        response.write(BLOCK)

    do_HEAD = do_GET


class FloodServlet:
    """
    Synchronous servlet writing a big body as fast as the server lets it
    """

    SIZE = 64 * 1024 * 1024
    """ Far more than the kernel buffers of a connection """

    def __init__(self) -> None:
        self.written = 0
        self.error: OSError | None = None
        self.done = threading.Event()

    def do_GET(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        response.set_header("content-length", self.SIZE)
        response.end_headers()
        try:
            while self.written < self.SIZE:
                response.write(BLOCK)
                self.written += len(BLOCK)
        except OSError as ex:
            self.error = ex
            raise
        finally:
            self.done.set()


class ThreadsServlet:
    """
    Synchronous servlet keeping the threads running it
    """

    def __init__(self) -> None:
        self.threads: set[int] = set()

    def do_GET(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        self.threads.add(threading.get_ident())
        # Long enough for all the requests to wait for a thread
        time.sleep(0.3)
        response.send_content(200, "ok", "text/plain")


class FileServlet:
    """
    Asynchronous servlet sending a part of a file as the query says
    """

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.sent: list[int] = []

    async def do_async_GET(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ) -> None:
        query = request.get_query()
        offset, count = int(query["offset"][0]), int(query["count"][0])
        if "length" in query:
            response.set_header("content-length", query["length"][0])
        await response.end_headers()
        with self.path.open("rb") as file:
            if "default" in query:
                # The implementation without sendfile
                sent = await http.AbstractAsyncHTTPServletResponse.send_file(response, file, offset, count)
            else:
                sent = await response.send_file(file, offset, count)
        self.sent.append(sent)
        if "error" in query:
            raise {"value": ValueError, "connection": ConnectionResetError}[query["error"][0]](
                "After headers"
            )

    do_async_HEAD = do_async_GET


class AsyncHeaderNamesTest(basic_tests.HeaderNamesTest):
    """
    Tests the checks of the headers set on the responses of the async HTTP service
    """

    def responses(self) -> list[http.AbstractHTTPServletResponse | http.AbstractAsyncHTTPServletResponse]:
        from pelix.http.basic_async import _AsyncHTTPServletResponse, _SyncHTTPServletResponse

        # The request and loop aren't used to set the headers
        return [
            _SyncHTTPServletResponse(cast(Any, None), cast(Any, None)),
            _AsyncHTTPServletResponse(cast(Any, None)),
        ]


class WriteWrapperTest(unittest.TestCase):
    """
    Tests the stream given to synchronous servlets
    """

    def test_write(self) -> None:
        """
        Tests writing then closing the stream
        """
        from pelix.http.basic_async import _SyncHTTPServletResponse

        # The request and loop aren't used while the body is small
        response = _SyncHTTPServletResponse(cast(Any, None), cast(Any, None))
        stream = response.get_wfile()
        self.assertEqual(stream.mode, "wb")
        self.assertTrue(stream.writable())
        self.assertFalse(stream.readable())
        self.assertRaises(io.UnsupportedOperation, stream.read)

        self.assertEqual(stream.write(b"Hello, "), 7)
        stream.writelines([b"World", b"!"])
        stream.close()
        self.assertRaises(ValueError, stream.write, b"more")
        self.assertRaises(ValueError, stream.flush)

        # Data is still sent after close
        self.assertEqual(cast(Any, response.to_aiohttp_response()).body, b"Hello, World!")

    def test_end_cancels_drain(self) -> None:
        """
        Tests that the writes still queued when the request handling ends (the
        servlet failed) are not sent anymore
        """
        from pelix.http.basic_async import _SyncHTTPServletResponse

        async def run() -> None:
            response = _SyncHTTPServletResponse(cast(Any, None), asyncio.get_running_loop())
            # A drain waiting for the client
            task = response._drain_task = asyncio.create_task(asyncio.Event().wait())
            await asyncio.sleep(0)
            response.end()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)

            # Nor started once the handling ended
            response._start_drain()
            self.assertIs(response._drain_task, task)

        asyncio.run(run())

    def test_client_trickle(self) -> None:
        """
        Tests that a client reading a trickle gets cut like a stalled one: it must
        read a whole write queue within the timeout, or the servlet holds its
        thread for as long as the client wants
        """
        from pelix.http.basic_async import _SyncHTTPServletResponse

        class Stream:
            """
            The connection to a client reading a block per delay
            """

            def __init__(self, delay: float) -> None:
                self.delay = delay

            async def write(self, data: bytes) -> None:
                await asyncio.sleep(self.delay)

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever)
        thread.start()
        self.addCleanup(loop.close)
        self.addCleanup(thread.join)
        self.addCleanup(loop.call_soon_threadsafe, loop.stop)

        # 1 KiB blocks, a 4 KiB queue to read every 0.5 s
        for delay, cut in ((0.2, True), (0.01, False)):
            with self.subTest(delay=delay):
                request = types.SimpleNamespace(method="GET", transport=None)
                response = _SyncHTTPServletResponse(cast(Any, request), loop, 4096, 0.5)
                response._headers_set = True
                response._stream = cast(Any, Stream(delay))
                end = time.monotonic() + 3
                try:
                    while time.monotonic() < end:
                        response.write(b"x" * 1024)
                except TimeoutError:
                    self.assertTrue(cut)
                else:
                    self.assertFalse(cut)
                    response.wait_sent()
                finally:
                    # The loop owns the drain task
                    loop.call_soon_threadsafe(response.end)

    def test_response_multiple_writes(self) -> None:
        """
        Tests that a synchronous servlet can write its response in several calls
        """
        from pelix.http.basic_async import _SyncHTTPServletResponse

        response = _SyncHTTPServletResponse(cast(Any, None), cast(Any, None))
        response.set_response(200)
        response.write(b"Hello, ")
        response.write(b"World")
        response.get_wfile().write(b"!")

        self.assertEqual(cast(Any, response.to_aiohttp_response()).body, b"Hello, World!")


class StreamedSyncResponseTest(unittest.TestCase):
    """
    Tests that the async service streams the large bodies of synchronous servlets
    """

    def setUp(self) -> None:
        """
        Starts the async HTTP service with the streaming servlet
        """
        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.ipopo = install_ipopo(self.framework)
        self.framework.install_bundle("pelix.http.basic_async").start()
        svc = instantiate_server(self.ipopo, http.FACTORY_HTTP_ASYNC, "test-async-streaming", DEFAULT_HOST, 0)
        self.port = svc.get_access()[1]

        self.servlet = StreamingServlet()
        self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET, self.servlet, {http.HTTP_SERVLET_PATH: "/stream"}
        )

    def tearDown(self) -> None:
        """
        Releases the servlet and stops the framework
        """
        self.servlet.release.set()
        FrameworkFactory.delete_framework()

    def request(self, mode: str, method: str = "GET") -> httplib.HTTPResponse:
        """
        Sends a request to the streaming servlet

        :param mode: How the servlet writes its body
        :param method: HTTP method
        :return: The response, its body not read yet
        """
        self.servlet.release.clear()
        self.conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=5)
        self.addCleanup(self.conn.close)
        self.conn.request(method, f"/stream?mode={mode}")
        return self.conn.getresponse()

    def test_streamed(self) -> None:
        """
        Tests that the client gets the first part of the body while the servlet still runs
        """
        for mode, first, length in (
            ("block", BLOCK, None),
            ("flush", b"first", None),
            ("length", BLOCK, str(3 * len(BLOCK))),
        ):
            with self.subTest(mode=mode):
                response = self.request(mode)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("content-length"), length)
                self.assertEqual(response.read(len(first)), first)

                self.servlet.release.set()
                self.assertEqual(response.read(), 2 * BLOCK)

    def test_not_streamed(self) -> None:
        """
        Tests the responses which aren't streamed or have no body
        """
        for mode, method, status, body, length in (
            ("small", "GET", 200, b"small", "5"),
            ("small", "HEAD", 200, b"", "5"),
            ("large", "GET", 200, 3 * BLOCK, None),
            ("large", "HEAD", 200, b"", None),
            ("small-error", "GET", 500, None, None),
        ):
            with self.subTest(mode=mode, method=method):
                response = self.request(mode, method)
                self.assertEqual(response.status, status)
                if body is not None:
                    self.assertEqual(response.getheader("content-length"), length)
                    self.assertEqual(response.read(), body)

                if method == "HEAD":
                    # A body sent anyway would be read as the next response
                    self.conn.request("GET", "/stream?mode=small")
                    self.assertEqual(self.conn.getresponse().read(), b"small")

    def test_error_after_streaming(self) -> None:
        """
        Tests that an error after the start of the response cuts the connection
        """
        response = self.request("error")
        self.assertEqual(response.status, 200)
        self.assertRaises(httplib.IncompleteRead, response.read)

    def flood(self) -> tuple[FloodServlet, httplib.HTTPResponse]:
        """
        Starts a request to a servlet writing a body bigger than the buffers

        :return: The servlet and the response, its body not read yet
        """
        servlet = FloodServlet()
        self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET, servlet, {http.HTTP_SERVLET_PATH: "/flood"}
        )
        self.conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=10)
        self.addCleanup(self.conn.close)
        self.conn.request("GET", "/flood")
        return servlet, self.conn.getresponse()

    def test_backpressure(self) -> None:
        """
        Tests that a servlet writing faster than its client reads waits for it,
        instead of queueing its body in memory
        """
        servlet, response = self.flood()
        self.assertFalse(servlet.done.wait(1))
        self.assertLess(servlet.written, FloodServlet.SIZE // 2)

        self.assertEqual(len(response.read()), FloodServlet.SIZE)
        self.assertTrue(servlet.done.wait(5))
        self.assertIsNone(servlet.error)

    def test_client_gone(self) -> None:
        """
        Tests that the writes of a servlet fail once its client is gone
        """
        servlet, response = self.flood()
        self.assertEqual(len(response.read(len(BLOCK))), len(BLOCK))
        with self.assertNoLogs("aiohttp.server", logging.ERROR):
            self.conn.close()

            self.assertTrue(servlet.done.wait(5))
            # Not an error of the servlet: aiohttp must not log it
            self.assertIsInstance(servlet.error, ConnectionError)
            time.sleep(0.5)
        self.assertLess(servlet.written, FloodServlet.SIZE)

    def test_slow_clients(self) -> None:
        """
        Tests that streamed responses to slow clients leave a thread to the
        other synchronous servlets: the one too many is refused, until the
        others end
        """
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                self.servlet.release.clear()
                connections = []
                for _ in range(5):
                    conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=5)
                    self.addCleanup(conn.close)
                    conn.request("GET", "/stream?mode=block")
                    connections.append(conn)
                responses = [conn.getresponse() for conn in connections]

                # Answered while the streaming servlets still wait for their clients
                conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=3)
                self.addCleanup(conn.close)
                conn.request("GET", "/stream?mode=small")
                self.assertEqual(conn.getresponse().read(), b"small")
                self.assertEqual(sorted(response.status for response in responses), [200] * 4 + [503])
                refused = next(response for response in responses if response.status == 503)
                self.assertEqual(refused.getheader("retry-after"), "5")

                self.servlet.release.set()
                for response in responses:
                    if response.status == 200:
                        self.assertEqual(len(response.read()), 3 * len(BLOCK))

    def test_client_stalled(self) -> None:
        """
        Tests that a client which stops reading gets its connection cut after the
        socket timeout, freeing the thread of the servlet
        """
        self.ipopo.reconfigure("test-async-streaming", {http.HTTP_SOCKET_TIMEOUT: 1})
        servlet, response = self.flood()
        self.assertTrue(servlet.done.wait(5))
        self.assertIsInstance(servlet.error, TimeoutError)
        with self.assertRaises((httplib.IncompleteRead, ConnectionError)):
            response.read()


class DualServlet:
    """
    Servlet providing both specifications, with a coroutine for GET only
    """

    async def do_async_GET(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ) -> None:
        await response.send_content(200, "async", "text/plain")

    def do_GET(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        response.send_content(200, "sync", "text/plain")

    def do_POST(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        response.send_content(200, "sync", "text/plain")


class DualServletTest(unittest.TestCase):
    """
    Tests a servlet providing both specifications on the synchronous path property
    """

    def setUp(self) -> None:
        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        ipopo = install_ipopo(self.framework)
        self.framework.install_bundle("pelix.http.basic_async").start()
        self.svc = instantiate_server(ipopo, http.FACTORY_HTTP_ASYNC, "test-async-dual", DEFAULT_HOST, 0)
        self.framework.get_bundle_context().register_service(
            [http.HTTP_SERVLET, http.HTTP_SERVLET_ASYNC], DualServlet(), {http.HTTP_SERVLET_PATH: "/dual"}
        )

    def tearDown(self) -> None:
        FrameworkFactory.delete_framework()

    def test_dispatch(self) -> None:
        """
        The coroutines answer when they exist, the synchronous methods otherwise
        """
        servlet = self.svc.get_servlet("/dual")
        assert servlet is not None
        self.assertEqual(servlet[3], http.ServletType.ASYNC)
        port = self.svc.get_access()[1]
        for method, body in (("GET", b"async"), ("POST", b"sync")):
            with self.subTest(method=method):
                conn = httplib.HTTPConnection(DEFAULT_HOST, port, timeout=10)
                try:
                    conn.request(method, "/dual", body=b"" if method == "POST" else None)
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), body)
                finally:
                    conn.close()


class ExecutorSizeTest(unittest.TestCase):
    """
    Tests the size of the executor running the synchronous servlets
    """

    def setUp(self) -> None:
        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.ipopo = install_ipopo(self.framework)
        self.framework.install_bundle("pelix.http.basic_async").start()

    def tearDown(self) -> None:
        FrameworkFactory.delete_framework()

    def test_write_queue_size(self) -> None:
        """
        Tests the normalization of the size of the write queue
        """
        default = http.DEFAULT_WRITE_QUEUE_SIZE
        for size, expected in ((None, default), (1024, 1024), ("2048", 2048), (0, default), ("x", default)):
            with self.subTest(size=size):
                properties: dict[str, Any] = {
                    http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST,
                    http.HTTP_SERVICE_PORT: 0,
                }
                if size is not None:
                    properties[http.HTTP_WRITE_QUEUE_SIZE] = size
                svc = self.ipopo.instantiate(http.FACTORY_HTTP_ASYNC, "test-queue", properties)
                try:
                    self.assertEqual(svc._write_queue_size, expected)
                finally:
                    self.ipopo.kill("test-queue")

        # Updates of the running server, as strings from the shell: the size applies, not the executor's
        svc = self.ipopo.instantiate(
            http.FACTORY_HTTP_ASYNC,
            "test-queue",
            {http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST, http.HTTP_SERVICE_PORT: 0},
        )
        registration = self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET, ThreadsServlet(), {http.HTTP_SERVLET_PATH: "/threads"}
        )
        try:
            for size, expected in (
                ("2048", 2048),
                ("0", default),
                (-1, default),
                ("x", default),
                (float("inf"), default),
            ):
                with self.subTest(update=size):
                    self.ipopo.reconfigure("test-queue", {http.HTTP_WRITE_QUEUE_SIZE: size})
                    self.assertEqual(svc._write_queue_size, expected)
                    conn = httplib.HTTPConnection(DEFAULT_HOST, svc.get_access()[1], timeout=10)
                    try:
                        conn.request("GET", "/threads")
                        self.assertEqual(conn.getresponse().status, 200)
                    finally:
                        conn.close()

            with self.assertLogs("test-queue", "WARNING"):
                self.ipopo.reconfigure("test-queue", {http.HTTP_EXECUTOR_SIZE: "1"})
            self.assertEqual(svc._executor_size, 5)
        finally:
            registration.unregister()
            self.ipopo.kill("test-queue")

    def test_executor_size(self) -> None:
        """
        Tests that the property bounds the synchronous servlets running at once
        """
        context = self.framework.get_bundle_context()
        for size, threads in ((None, 5), (2, 2), ("3", 3), (0, 5), ("invalid", 5)):
            with self.subTest(size=size):
                properties: dict[str, Any] = {
                    http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST,
                    http.HTTP_SERVICE_PORT: 0,
                }
                if size is not None:
                    properties[http.HTTP_EXECUTOR_SIZE] = size
                svc = self.ipopo.instantiate(http.FACTORY_HTTP_ASYNC, "test-executor", properties)
                servlet = ThreadsServlet()
                registration = context.register_service(
                    http.HTTP_SERVLET, servlet, {http.HTTP_SERVLET_PATH: "/threads"}
                )
                try:
                    port = svc.get_access()[1]
                    statuses: list[int] = []

                    def request(port: int = port, statuses: list[int] = statuses) -> None:
                        conn = httplib.HTTPConnection(DEFAULT_HOST, port, timeout=10)
                        try:
                            conn.request("GET", "/threads")
                            statuses.append(conn.getresponse().status)
                        finally:
                            conn.close()

                    clients = [threading.Thread(target=request) for _ in range(8)]
                    for client in clients:
                        client.start()
                    for client in clients:
                        client.join()

                    self.assertEqual(statuses, [200] * 8)
                    self.assertEqual(len(servlet.threads), threads)
                finally:
                    registration.unregister()
                    self.ipopo.kill("test-executor")


class SendFileTest(unittest.TestCase):
    """
    Tests the sending of files by the asynchronous servlets
    """

    DATA = os.urandom(200 * 1024 + 7)

    BIG_SIZE = 64 * 1024 * 1024

    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="pelix-send-file-")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = pathlib.Path(tmp) / "data.bin"
        path.write_bytes(self.DATA)

        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.ipopo = install_ipopo(self.framework)
        self.framework.install_bundle("pelix.http.basic_async").start()
        svc = instantiate_server(self.ipopo, http.FACTORY_HTTP_ASYNC, "test-async-send-file", DEFAULT_HOST, 0)
        self.port = svc.get_access()[1]
        self.servlet = FileServlet(path)
        self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET_ASYNC, self.servlet, {http.HTTP_SERVLET_ASYNC_PATH: "/file"}
        )

        # Far more than the kernel buffers of a connection, without using the disk
        big = pathlib.Path(tmp) / "big.bin"
        with big.open("wb") as file:
            file.truncate(self.BIG_SIZE)
        self.big_servlet = FileServlet(big)
        self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET_ASYNC, self.big_servlet, {http.HTTP_SERVLET_ASYNC_PATH: "/big"}
        )

    def tearDown(self) -> None:
        FrameworkFactory.delete_framework()

    def test_send_file(self) -> None:
        """
        Tests the parts of files sent with sendfile, or by blocks when the body
        must go through aiohttp (chunked encoding) or by the default implementation
        """
        size = len(self.DATA)
        cases = [
            # Query, method, body, bytes sent
            (f"offset=0&count={size}&length={size}", "GET", self.DATA, size),
            ("offset=10&count=1000&length=1000", "GET", self.DATA[10:1010], 1000),
            # Nothing beyond the announced length
            (f"offset={size - 5}&count=100&length=5", "GET", self.DATA[-5:], 5),
            ("offset=0&count=10&length=0", "GET", b"", 0),
            # Chunked encoding: by blocks
            (f"offset=0&count={size}", "GET", self.DATA, size),
            # Shorter file
            (f"offset={size - 5}&count=100", "GET", self.DATA[-5:], 5),
            ("offset=3&count=70000&length=70000&default", "GET", self.DATA[3:70003], 70000),
            (f"offset=0&count={size}&length={size}", "HEAD", b"", 0),
        ]
        for query, method, body, sent in cases:
            with self.subTest(query=query, method=method):
                self.servlet.sent.clear()
                conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=10)
                try:
                    conn.request(method, f"/file?{query}")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), body)
                    # The connection is still usable, once the first request is handled
                    conn.request("GET", "/file?offset=0&count=3&length=3")
                    self.assertEqual(conn.getresponse().read(), self.DATA[:3])
                    # The servlet records the count after the client got the whole body
                    deadline = time.monotonic() + 2
                    while len(self.servlet.sent) < 2 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(self.servlet.sent, [sent, 3])
                finally:
                    conn.close()

    def test_error_after_headers(self) -> None:
        """
        A servlet failing after its headers were sent gets its connection cut,
        instead of an error page in its body; a lost connection is not an error
        """
        for error, logged in (("value", True), ("connection", False)):
            with self.subTest(error=error):
                conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=5)
                try:
                    with self.assertLogs(level="DEBUG") as logs:
                        conn.request("GET", f"/file?offset=0&count=5&length=100&error={error}")
                        response = conn.getresponse()
                        with self.assertRaises(httplib.IncompleteRead) as context:
                            response.read()
                    self.assertEqual(context.exception.partial, self.DATA[:5])
                    self.assertEqual(any(record.levelno >= logging.ERROR for record in logs.records), logged)
                finally:
                    conn.close()

    def test_client_stalled(self) -> None:
        """
        A client which stops reading gets its connection cut after the socket
        timeout, whether the file goes through sendfile or writes
        """
        self.ipopo.reconfigure("test-async-send-file", {http.HTTP_SOCKET_TIMEOUT: 1})
        for query in ("", "&default"):
            with self.subTest(query=query):
                self.big_servlet.sent.clear()
                with socket.create_connection((DEFAULT_HOST, self.port), timeout=5) as sock:
                    sock.sendall(
                        f"GET /big?offset=0&count={self.BIG_SIZE}&length={self.BIG_SIZE}{query} HTTP/1.1\r\n"
                        f"Host: {DEFAULT_HOST}\r\n\r\n".encode()
                    )
                    time.sleep(2.5)

                    # Only what the kernel buffered before the cut is left to read
                    received = 0
                    try:
                        while data := sock.recv(1024 * 1024):
                            received += len(data)
                    except ConnectionError:
                        pass
                self.assertLess(received, self.BIG_SIZE)
                self.assertEqual(self.big_servlet.sent, [])

    def test_short_file(self) -> None:
        """
        A file shorter than the announced length: the connection is closed, the
        client must not wait for the missing bytes
        """
        conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=5)
        try:
            conn.request("GET", f"/file?offset={len(self.DATA) - 5}&count=100&length=100")
            response = conn.getresponse()
            with self.assertRaises(httplib.IncompleteRead) as context:
                response.read()
            self.assertEqual(context.exception.partial, self.DATA[-5:])
        finally:
            conn.close()


class DefaultExecutorServlet:
    """
    Asynchronous servlet running a blocking call in the default executor of the loop
    """

    async def do_async_GET(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ) -> None:
        """
        Sleeps in the default executor, as the "mode" query parameter says
        """
        if request.get_query().get("mode") == ["to_thread"]:
            await asyncio.to_thread(time.sleep, 0)
        else:
            await asyncio.get_running_loop().run_in_executor(None, time.sleep, 0)
        await response.send_content(200, "ok", "text/plain")


class BlockingServlet:
    """
    Synchronous servlet which answers once released
    """

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def do_GET(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        """
        Waits to be released, then answers
        """
        self.entered.set()
        self.release.wait(10)
        response.send_content(200, "done", "text/plain")


class DefaultExecutorStopTest(unittest.TestCase):
    """
    Tests the stop of the async service once the default executor of its loop has been used
    """

    def test_stop(self) -> None:
        """
        Stopping the service must not log an error
        """
        framework = FrameworkFactory.get_framework()
        framework.start()
        self.addCleanup(FrameworkFactory.delete_framework)
        ipopo = install_ipopo(framework)
        framework.install_bundle("pelix.http.basic_async").start()
        framework.get_bundle_context().register_service(
            http.HTTP_SERVLET_ASYNC, DefaultExecutorServlet(), {http.HTTP_SERVLET_ASYNC_PATH: "/executor"}
        )

        # A numeric address: resolving a host name also uses the default executor
        for mode in ("run_in_executor", "to_thread"):
            with self.subTest(mode=mode):
                svc = instantiate_server(
                    ipopo, http.FACTORY_HTTP_ASYNC, "test-async-executor", "127.0.0.1", 0
                )
                conn = httplib.HTTPConnection("127.0.0.1", svc.get_access()[1], timeout=5)
                conn.request("GET", f"/executor?mode={mode}")
                self.assertEqual(conn.getresponse().status, 200)
                conn.close()

                with self.assertNoLogs(level="ERROR"):
                    kill_server(ipopo, "test-async-executor")

    def test_servlet_outlives_stop(self) -> None:
        """
        A synchronous servlet still running when the stop gives up waiting for
        the server thread ends its request, then that thread closes the loop
        """
        framework = FrameworkFactory.get_framework()
        framework.start()
        self.addCleanup(FrameworkFactory.delete_framework)
        ipopo = install_ipopo(framework)
        framework.install_bundle("pelix.http.basic_async").start()
        servlet = BlockingServlet()
        self.addCleanup(servlet.release.set)
        framework.get_bundle_context().register_service(
            http.HTTP_SERVLET, servlet, {http.HTTP_SERVLET_PATH: "/blocking"}
        )

        svc = cast(
            Any, instantiate_server(ipopo, http.FACTORY_HTTP_ASYNC, "test-async-blocked", "127.0.0.1", 0)
        )
        loop: asyncio.AbstractEventLoop = svc._loop
        thread: threading.Thread = svc._thread
        conn = httplib.HTTPConnection("127.0.0.1", svc.get_access()[1], timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", "/blocking")
        self.assertTrue(servlet.entered.wait(10))

        # Don't wait 5 seconds for a stop which can't end in time
        svc._stop_done_event.wait = lambda timeout=None: False
        with self.assertNoLogs(level="ERROR"):
            kill_server(ipopo, "test-async-blocked")
            self.assertTrue(loop.is_running())

            servlet.release.set()
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), b"done")

            thread.join(10)
            self.assertFalse(thread.is_alive())

        self.assertTrue(loop.is_closed())

    @unittest.skipIf(
        sys.platform == "win32",
        "SO_REUSEADDR lets a second socket bind a port in use on Windows: fixed by the switch to "
        "SO_EXCLUSIVEADDRUSE (tcalmant/ipopo#347)",
    )
    def test_failed_start(self) -> None:
        """
        The stop which follows a failed start doesn't wait for a loop which its
        thread closes without running it again
        """
        framework = FrameworkFactory.get_framework()
        framework.start()
        self.addCleanup(FrameworkFactory.delete_framework)
        ipopo = install_ipopo(framework)
        framework.install_bundle("pelix.http.basic_async").start()
        svc = instantiate_server(ipopo, http.FACTORY_HTTP_ASYNC, "test-async-first", "127.0.0.1", 0)
        port = svc.get_access()[1]

        new_event_loop = asyncio.new_event_loop
        requested = threading.Event()

        def late_close_loop() -> asyncio.AbstractEventLoop:
            # Closes the loop only once the stop sent its request
            loop = new_event_loop()
            call_soon_threadsafe = loop.call_soon_threadsafe
            close = loop.close

            def request(*args: Any, **kwargs: Any) -> Any:
                handle = call_soon_threadsafe(*args, **kwargs)
                requested.set()
                return handle

            def late_close() -> None:
                requested.wait(2)
                close()

            patched = cast(Any, loop)
            patched.call_soon_threadsafe = request
            patched.close = late_close
            return loop

        with mock.patch.object(asyncio, "new_event_loop", late_close_loop):
            start = time.monotonic()
            instantiate_server(ipopo, http.FACTORY_HTTP_ASYNC, "test-async-in-use", "127.0.0.1", port)
            self.assertLess(time.monotonic() - start, 4)

        self.assertTrue(requested.is_set())
        self.assertIsInstance(ipopo.get_instance_error("test-async-in-use"), OSError)

    def test_stop_after_accept(self) -> None:
        """
        A stop right after a connection was accepted lets the loop build its
        transport before closing the server: else the half-built transport
        fails when it is collected. It doesn't wait for this idle connection
        """
        framework = FrameworkFactory.get_framework()
        framework.start()
        self.addCleanup(FrameworkFactory.delete_framework)
        ipopo = install_ipopo(framework)
        framework.install_bundle("pelix.http.basic_async").start()

        unraisable: list[Any] = []
        with mock.patch.object(sys, "unraisablehook", unraisable.append):
            # The window is short: repeat to hit it
            for _ in range(20):
                svc = instantiate_server(ipopo, http.FACTORY_HTTP_ASYNC, "test-async-accept", "127.0.0.1", 0)
                client = socket.create_connection(("127.0.0.1", svc.get_access()[1]), timeout=5)
                start = time.monotonic()
                kill_server(ipopo, "test-async-accept")
                # The stop gives up waiting for the server thread after 5 seconds
                self.assertLess(time.monotonic() - start, 4)
                client.close()
                gc.collect()

        self.assertEqual([], [str(entry.exc_value) for entry in unraisable])


class ListeningSocketTest(unittest.TestCase):
    """
    Tests the listening sockets the async service creates itself
    """

    def tearDown(self) -> None:
        """
        Stops the framework
        """
        FrameworkFactory.delete_framework()

    def test_stop_signals(self) -> None:
        """
        Tests that the stop of the server sends the shutdown and cleanup signals of its
        application once each
        """
        # Imported here: the module is skipped without aiohttp
        import aiohttp.web

        sent: list[str] = []

        real_application = aiohttp.web.Application

        async def on_shutdown(app: aiohttp.web.Application) -> None:
            sent.append("shutdown")

        async def on_cleanup(app: aiohttp.web.Application) -> None:
            sent.append("cleanup")

        def application(*args: Any, **kwargs: Any) -> aiohttp.web.Application:
            # aiohttp warns against subclasses of its applications
            app = real_application(*args, **kwargs)
            app.on_shutdown.append(on_shutdown)
            app.on_cleanup.append(on_cleanup)
            return app

        framework = FrameworkFactory.get_framework()
        framework.start()
        ipopo = install_ipopo(framework)
        framework.install_bundle("pelix.http.basic_async").start()
        with mock.patch.object(aiohttp.web, "Application", application):
            instantiate_server(ipopo, http.FACTORY_HTTP_ASYNC, "test-async-signals", DEFAULT_HOST, 0)
        ipopo.kill("test-async-signals")

        self.assertEqual(sent, ["shutdown", "cleanup"])

    def test_retry_bind(self) -> None:
        """
        Tests that the service starts when the first bind fails with WSAEADDRINUSE
        """
        framework = FrameworkFactory.get_framework()
        framework.start()
        ipopo = install_ipopo(framework)
        framework.install_bundle("pelix.http.basic_async").start()

        calls: list[tuple[socket.socket, Any]] = []
        real_bind = socket.socket.bind

        def bind(sock: socket.socket, address: Any) -> None:
            if sys._getframe(1).f_globals.get("__name__") == "socket":
                # socket.socketpair() binds too on Windows, for the self-pipe of the loop
                real_bind(sock, address)
                return

            calls.append((sock, address))
            if len(calls) == 1:
                # As Windows does while a connection of the previous server is active
                raise OSError(10048, "WSAEADDRINUSE")
            real_bind(sock, address)

        with (
            mock.patch.object(socket.socket, "bind", bind),
            mock.patch.object(utilities, "BIND_RETRY_DELAY", 0),
        ):
            svc = instantiate_server(ipopo, http.FACTORY_HTTP_ASYNC, "test-async-retry", DEFAULT_HOST, 0)

        self.assertEqual(len(calls), 2)
        # Windows may refuse a new bind on the same socket
        self.assertIsNot(calls[0][0], calls[1][0])
        self.assertNotEqual(svc.get_access()[1], 0)

    def test_sockets(self) -> None:
        """
        Tests the options of the listening sockets: those of set_reuse_address(), which
        asyncio doesn't set on Windows, and one socket per address as aiohttp's TCPSite
        """
        framework = FrameworkFactory.get_framework()
        framework.start()
        ipopo = install_ipopo(framework)
        framework.install_bundle("pelix.http.basic_async").start()

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]

        for name, port in (("random port", 0), ("given port", free_port)):
            with (
                self.subTest(name),
                mock.patch.object(utilities, "set_reuse_address", wraps=utilities.set_reuse_address) as spy,
            ):
                svc = instantiate_server(
                    ipopo, http.FACTORY_HTTP_ASYNC, "test-async-sockets", DEFAULT_HOST, port
                )
                try:
                    sockets = [call.args[0] for call in spy.call_args_list]
                    resolved = socket.getaddrinfo(
                        DEFAULT_HOST, svc.get_access()[1], type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
                    )
                    # A random port is drawn for the first address only
                    expected = list(dict.fromkeys(info[4] for info in resolved))[: 1 if port == 0 else None]
                    self.assertEqual([sock.getsockname()[:2] for sock in sockets], [a[:2] for a in expected])
                    self.assertEqual(svc.get_access(), sockets[0].getsockname()[:2])
                    for sock in sockets:
                        if sock.family == socket.AF_INET6:
                            self.assertTrue(sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY))
                finally:
                    ipopo.kill("test-async-sockets")

                # The sockets are closed with the server
                self.assertTrue(all(sock.fileno() == -1 for sock in sockets))


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # Set logging level
    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
