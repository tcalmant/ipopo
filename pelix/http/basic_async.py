#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix basic asynchronous HTTP service bundle.

Provides an implementation of the Pelix HTTP service based on aiohttp.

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
import collections
import concurrent.futures
import contextvars
import errno
import functools
import io
import logging
import socket
import ssl
import threading
import time
import traceback
import urllib.parse
from collections.abc import Callable, Coroutine, Sequence
from typing import IO, TYPE_CHECKING, Any, ClassVar, NoReturn, TypeVar, cast

import aiohttp.client_exceptions
import aiohttp.hdrs
import aiohttp.web
from aiohttp.abc import AbstractStreamWriter
from multidict import CIMultiDict

import pelix.constants as fw_constants
import pelix.ipv6utils
from pelix import http, utilities
from pelix.http._base import (
    _RESTART_FIELDS,
    DEFAULT_BIND_ADDRESS,
    HTTP_SERVICE_EXTRA,
    LOCALHOST_ADDRESS,
    SERVLET_PARAMETERS,
    AbstractHttpService,
    RequestRouting,
    SessionContext,
    _LiveConfiguration,
    compute_sub_path,
)
from pelix.internals.registry import ServiceReference
from pelix.ipopo.decorators import (
    BindField,
    ComponentFactory,
    Invalidate,
    Property,
    Provides,
    Requires,
    UnbindField,
    UpdateField,
    Validate,
)
from pelix.security import AccessDenied, AuthenticationFailed, AuthenticationRequired, run_as

if TYPE_CHECKING:
    from pelix.framework import BundleContext


# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------

# Kept for backward compatibility: those constants are now defined in _base
__all__ = [
    "DEFAULT_BIND_ADDRESS",
    "HTTP_SERVICE_EXTRA",
    "LOCALHOST_ADDRESS",
    "AsyncHttpServiceImpl",
    "WSSession",
]

# aiohttp 3.14 recommends typed keys, which older versions don't provide
_CORS_HEADERS_KEY: Any = (
    aiohttp.web.RequestKey("pelix.http.cors.headers", dict)
    if hasattr(aiohttp.web, "RequestKey")
    else "pelix.http.cors.headers"
)
""" Key of the CORS headers to send in the storage of an aiohttp request """

_SESSIONS_KEY: Any = (
    aiohttp.web.RequestKey("pelix.http.sessions", SessionContext)
    if hasattr(aiohttp.web, "RequestKey")
    else "pelix.http.sessions"
)
""" Key of the sessions of a request in the storage of an aiohttp request """


_WS_CLOSE_TIMEOUT = 2.0
""" Seconds a peer has to answer the close of a WebSocket (aiohttp's is 10): the stop waits for it """

_DEFAULT_EXECUTOR_SIZE = 5
""" Threads running the synchronous servlets, by default """

_STREAM_RETRY_AFTER = "5"
"""
Seconds the client of a refused streamed response should wait (RFC 9110, 10.2.3):
a slot frees whenever another response ends, which can't be foreseen
"""

_SENDFILE_BLOCK_SIZE = 1024 * 1024
"""
Bytes sent by each sendfile call of an asynchronous servlet, which must leave
within the socket timeout: asyncio doesn't tell how much of a call is sent
"""

_T = TypeVar("_T")


def _bind_addresses(addresses: Sequence[tuple[int, int, int, Any]]) -> list[socket.socket]:
    """
    Binds a new server socket per address, as asyncio.loop.create_server() does,
    with the options of utilities.set_reuse_address()

    :param addresses: The (family, type, protocol, socket address) to bind
    :return: The bound sockets, in the order of the addresses
    :raise OSError: Error binding an address, all sockets are closed
    """
    sockets: list[socket.socket] = []
    try:
        for family, kind, proto, sockaddr in addresses:
            try:
                sock = socket.socket(family, kind, proto)
            except OSError:
                # A family the system doesn't support, skipped as asyncio does
                continue
            sockets.append(sock)
            utilities.set_reuse_address(sock)
            if family == socket.AF_INET6:
                # As asyncio: the IPv4 addresses get their own socket
                pelix.ipv6utils.set_double_stack(sock, False)
            try:
                sock.bind(sockaddr)
            except OSError as ex:
                if ex.errno != errno.EADDRNOTAVAIL:
                    raise
                # A family which isn't enabled, skipped as asyncio does (bpo-30945)
                sockets.pop().close()

        if not sockets:
            raise OSError(f"Could not bind any of {[address[3] for address in addresses]}")
        return sockets
    except BaseException:
        for sock in sockets:
            sock.close()
        raise


class _SyncHTTPServletRequest(http.AbstractHTTPServletRequest):
    """
    HTTP Servlet request helper
    """

    def __init__(
        self,
        request: aiohttp.web.Request,
        full_path: str,
        prefix: str,
        content: bytes,
        remote: tuple[tuple[str, int], bool] | None = None,
        sessions: SessionContext | None = None,
    ) -> None:
        """
        Sets up the request helper

        :param request: The aiohttp Request object
        :param full_path: The full request path, including the prefix
        :param prefix: The path to the servlet root
        :param content: The request content
        :param remote: The client and the security of its connection
        :param sessions: The sessions of the request
        """
        self.remote = remote
        self.sessions = sessions
        self._request = request
        self._full_path = full_path
        self._prefix = prefix
        self._content = content

        # Compute the sub path
        self._sub_path = compute_sub_path(full_path, prefix)

    def get_command(self) -> str:
        """
        Returns the HTTP verb (GET, POST, ...) used for the request
        """
        return self._request.method.upper()

    def get_query(self) -> dict[str, list[str]]:
        """
        Returns the parameters of the query string, blank values included
        """
        return urllib.parse.parse_qs(self._request.query_string, keep_blank_values=True)

    def get_peer_address(self) -> tuple[str, int]:
        """
        Retrieves the address of the other end of the connection

        :return: A (host, port) tuple
        """
        if self._request.transport is None:
            # No transport, no address
            raise OSError("No transport available for the request")

        peer_name = self._request.transport.get_extra_info("peername")
        if not peer_name:
            raise OSError("No peer name available for the request")
        return peer_name[:2]

    def get_header(self, name: str, default: Any | None = None) -> Any:
        """
        Retrieves the value of a header
        """
        return self._request.headers.get(name, default)

    def get_headers(self) -> dict[str, Any]:
        """
        Retrieves all headers
        """
        return cast(dict[str, Any], self._request.headers)

    def get_path(self) -> str:
        """
        Retrieves the request full path, normalized
        """
        return self._full_path

    def get_prefix_path(self) -> str:
        """
        Returns the path to the servlet root

        :return: A request path (string)
        """
        return self._prefix

    def get_sub_path(self) -> str:
        """
        Returns the servlet-relative path, i.e. after the prefix

        :return: A request path (string)
        """
        return self._sub_path

    def get_rfile(self) -> IO[bytes]:
        """
        Retrieves the input as a file stream
        """
        return io.BytesIO(self._content)


class _WriteWrapper(utilities.StreamBase[bytes]):
    """
    Write-only stream handing the writes of a synchronous servlet to its response
    """

    _MODE = "wb"
    _WRITABLE = True

    def __init__(self, response: "_SyncHTTPServletResponse") -> None:
        super().__init__()
        self._response = response

    def write(self, data: bytes) -> int:
        self._check_open()
        self._response.write(data)
        return len(data)

    def flush(self) -> None:
        self._check_open()
        self._response.flush()


class _ResponseStartedError(ConnectionError):
    """
    A synchronous servlet failed after its response started: aiohttp can only
    cut the connection, as it does when a handler fails after writing
    (``RequestHandler.handle_error()``)
    """


class _WriteTimeoutError(TimeoutError, ConnectionError):
    """
    The client did not read the response within ``pelix.http.socket_timeout``:
    its connection is cut. A connection error too, as the servlet did not fail
    """


class _StreamLimitError(OSError):
    """
    Each synchronous servlet streaming its response holds a thread until its
    client read it: the one too many is refused, so that the others get a thread
    """


def _cut_connection(request: aiohttp.web.Request) -> None:
    """
    Closes the connection of a request at once, in the event loop

    :param request: The request whose client stopped reading
    """
    transport = request.transport
    if transport is not None:
        # close() would wait for the client to read what is buffered
        transport.abort()


class _SyncHTTPServletResponse(http.AbstractHTTPServletResponse):
    """
    HTTP Servlet response helper

    The body is buffered up to ``_STREAM_THRESHOLD`` bytes, so that small
    answers keep their computed Content-Length and an error page can still
    replace them. From that size, or on ``flush()``, the response is streamed from
    the servlet thread through the event loop: the next writes are queued for the
    loop, which sends them while the servlet goes on, up to the write queue
    size of the service (``pelix.http.write_queue_size``) waiting in the queue.
    """

    _STREAM_THRESHOLD = 64 * 1024
    """ Size of the buffered body before streaming it: the size aiohttp itself buffers before draining """

    _WAIT_STEP = 0.5
    """ Seconds between two checks of the end of the request while waiting for the event loop """

    def __init__(
        self,
        request: aiohttp.web.Request,
        loop: asyncio.AbstractEventLoop,
        queue_size: int = http.DEFAULT_WRITE_QUEUE_SIZE,
        timeout: float | None = None,
        streams: threading.BoundedSemaphore | None = None,
    ) -> None:
        """
        Sets up the response helper

        :param request: The aiohttp Request object
        :param loop: The asyncio event loop
        :param queue_size: Bytes the servlet can write ahead of the event loop
        :param timeout: Seconds the client can stop reading before its connection
                        is cut, None to wait forever
        :param streams: Slots of the responses streamed at once, None for no limit
        """
        self._request = request
        self._streams = streams
        self.refused = False
        self._queue_size = queue_size
        self._timeout = timeout
        self._loop = loop
        self._headers: CIMultiDict[str] = CIMultiDict()
        self._headers_set: bool = False
        self._code: int = 200
        self._message: str | None = None
        self._buffer = io.BytesIO()
        self._stream: aiohttp.web.StreamResponse | None = None
        self._ended = threading.Event()
        self._writer = _WriteWrapper(self)

        # Writes waiting for the event loop, guarded by the condition
        self._condition = threading.Condition()
        self._pending: collections.deque[bytes] = collections.deque()
        self._pending_size = 0
        self._draining = False
        self._drain_task: asyncio.Task[None] | None = None
        self._failure: BaseException | None = None
        # Bytes handed to aiohttp, and the deadline by which the client must have
        # read a whole queue from the given count while the queue isn't empty
        self._sent_size = 0
        self._window: tuple[float, int] | None = None

    @property
    def streamed(self) -> bool:
        """
        Flag indicating if the response started to be sent
        """
        return self._stream is not None

    def end(self) -> None:
        """
        Marks the end of the request handling: the servlet can't write anymore.
        Called in the event loop, which owns the drain task.
        """
        self._ended.set()
        if self._stream is not None and self._streams is not None:
            self._streams.release()
            self._streams = None
        if self._drain_task is not None and not self._drain_task.done():
            # The servlet failed with writes still queued: nobody waits for them
            self._drain_task.cancel()

    def to_aiohttp_response(self) -> aiohttp.web.StreamResponse:
        """
        Converts the response to an aiohttp StreamResponse object.
        This method should be called after all headers have been set.

        :return: The aiohttp StreamResponse object
        """
        if self._stream is not None:
            # aiohttp ends it (finish_response() calls write_eof())
            return self._stream

        return aiohttp.web.Response(
            body=self._buffer.getvalue(), status=self._code, reason=self._message, headers=self._headers
        )

    def set_response(self, code: int, message: str | None = None) -> None:
        """
        Sets the response line.
        This method should be the first called when sending an answer.

        :param code: HTTP result code
        :param message: Associated message
        """
        if self._headers_set:
            raise OSError("Headers have already been set, cannot change the response code")
        if message is not None:
            # Else refused by aiohttp once the servlet returned, dropping the connection
            http._check_header_value(message)

        self._code = code
        self._message = message

    def set_header(self, name: str, value: Any) -> None:
        """
        Sets the value of a header.
        This method should not be called after ``end_headers()``.

        :param name: Header name
        :param value: Header value
        """
        http._check_header_name(name)
        if self._headers_set:
            raise OSError("Headers have already been set, cannot change them")

        if value is None:
            self._headers.popall(name, None)
        else:
            self._headers[name] = http._check_header_value(value)

    def add_header(self, name: str, value: Any) -> None:
        """
        See :meth:`pelix.http.AbstractHTTPServletResponse.add_header`
        """
        http._check_header_name(name)
        if self._headers_set:
            raise OSError("Headers have already been set, cannot change them")

        self._headers.add(name, http._check_header_value(value))

    def is_header_set(self, name: str) -> bool:
        """
        Checks if the given header has already been set

        :param name: Header name
        :return: True if it has already been set
        """
        return name in self._headers

    def end_headers(self) -> None:
        """
        Ends the headers part
        """
        self._headers_set = True

    def get_wfile(self) -> IO[bytes]:
        """
        Retrieves the output as a file stream.
        ``end_headers()`` should have been called before, except if you want
        to write your own headers.

        :return: The output file-like object
        """
        if not self._headers_set:
            self.end_headers()

        return self._writer

    def write(self, data: bytes) -> None:
        """
        Writes the given data.
        ``end_headers()`` should have been called before, except if you want
        to write your own headers.

        :param data: Data to be written
        """
        if not self._headers_set:
            self.end_headers()

        if self._stream is None:
            self._buffer.write(data)
            if self._buffer.tell() >= self._STREAM_THRESHOLD:
                self.flush()
        elif not self._empty_body():
            # The transport keeps a view on the data it couldn't send yet (asyncio's
            # _SelectorSocketTransport.write()): the servlet could reuse a mutable buffer
            self._push(bytes(data))

    def flush(self) -> None:
        """
        Sends the headers and the buffered body, then streams the next writes.
        Once streaming, waits for the event loop to have handed the queued writes
        to aiohttp.
        """
        if not self._headers_set:
            self.end_headers()

        if self._stream is None:
            # Waiting for a slot would hold the very thread the limit keeps free
            if self.refused or (self._streams is not None and not self._streams.acquire(blocking=False)):
                self.refused = True
                raise _StreamLimitError("Too many responses are already streamed")
            self._stream = aiohttp.web.StreamResponse(
                status=self._code, reason=self._message, headers=self._headers
            )
            data = self._buffer.getvalue()
            self._buffer = io.BytesIO()
            self._run(self._start_stream(self._stream, b"" if self._empty_body() else data))
        else:
            self.wait_sent()

    def wait_sent(self) -> None:
        """
        Waits for the event loop to have handed the queued writes to aiohttp,
        if the response is streamed

        :raise OSError: A write failed, or the request handling has ended
        """
        with self._condition:
            self._wait(lambda: not self._draining)

    def _wait(self, ready: Callable[[], bool]) -> None:
        """
        Waits for a state of the queue of writes, with the condition held

        :param ready: Tells if the expected state is reached
        :raise OSError: A write failed, or the request handling has ended
        :raise TimeoutError: The client stopped reading for longer than the timeout
        """
        # aiohttp waits for the client to read without a deadline (StreamResponse.drain()):
        # a client which never reads would keep the executor thread forever, and one
        # reading a trickle nearly as long. It must read a whole queue per timeout.
        while True:
            if self._failure is not None:
                if isinstance(self._failure, (ConnectionError, asyncio.CancelledError)):
                    # The client left: not an error of the servlet (see __response_started)
                    raise ConnectionAbortedError("The response could not be sent") from self._failure
                raise OSError("The response could not be sent") from self._failure
            if ready():
                return
            if self._ended.is_set():
                # The loop thread waits for the executor threads when the server stops
                raise ConnectionAbortedError("The request handling has ended")
            if self._timeout is not None:
                now = time.monotonic()
                if self._window is None or self._sent_size - self._window[1] >= self._queue_size:
                    self._window = (now + self._timeout, self._sent_size)
                elif now >= self._window[0]:
                    self._time_out()
            self._condition.wait(self._WAIT_STEP)

    def _deadline(self) -> float | None:
        """
        Computes the time by which the client must have read, from now
        """
        return None if self._timeout is None else time.monotonic() + self._timeout

    def _time_out(self) -> NoReturn:
        """
        Fails the response of a client which stopped reading, and cuts its
        connection from the event loop, which owns it

        :raise TimeoutError: Always
        """
        error = _WriteTimeoutError(f"The client did not read the response for {self._timeout} seconds")
        with self._condition:
            self._failure = error
        try:
            self._loop.call_soon_threadsafe(self._abort)
        except RuntimeError:
            # The loop is closed, and the connection with it
            pass
        raise error

    def _abort(self) -> None:
        """
        Stops sending the queued writes and cuts the connection (in the event loop)
        """
        if self._drain_task is not None:
            self._drain_task.cancel()
        _cut_connection(self._request)

    def _push(self, data: bytes) -> None:
        """
        Queues a write for the event loop, waiting while the queue is full

        :param data: Data to write
        :raise OSError: A write failed, or the request handling has ended
        """
        if self._ended.is_set():
            raise OSError("The response has already been sent")

        with self._condition:
            self._wait(lambda: self._pending_size < self._queue_size)
            self._pending.append(data)
            self._pending_size += len(data)
            if self._draining:
                # The loop is already sending the queue
                return

            self._draining = True
            try:
                self._loop.call_soon_threadsafe(self._start_drain)
            except RuntimeError as ex:
                # The loop is closed
                self._failure = ex
                raise OSError("The HTTP server is stopped") from ex

    def _start_drain(self) -> None:
        """
        Starts sending the queued writes (in the event loop)
        """
        if self._ended.is_set():
            # Scheduled by a servlet which failed right after
            return
        # Keep a reference to the task: the loop only keeps a weak one
        self._drain_task = self._loop.create_task(self._drain())

    async def _drain(self) -> None:
        """
        Sends the queued writes, in order, until the queue is empty (in the event loop)
        """
        stream = self._stream
        assert stream is not None
        try:
            while True:
                with self._condition:
                    if not self._pending:
                        # The client read everything: the next wait gets a new deadline
                        self._window = None
                        self._draining = False
                        self._condition.notify_all()
                        return
                    data = self._pending[0]

                await stream.write(data)

                with self._condition:
                    self._pending.popleft()
                    self._sent_size += len(data)
                    before = self._pending_size
                    self._pending_size -= len(data)
                    if before >= self._queue_size // 2 > self._pending_size:
                        # Wake the servlet once half of the queue is sent, not on each write
                        self._condition.notify_all()
        except BaseException as ex:
            with self._condition:
                self._failure = ex
                self._pending.clear()
                self._pending_size = 0
                self._draining = False
                self._condition.notify_all()
            if not isinstance(ex, Exception):
                # Cancelled
                raise

    def _empty_body(self) -> bool:
        """
        Checks if the response must not have a body (RFC 9110, 6.4.1).
        aiohttp skips it for a Response, but StreamResponse.write() sends it anyway.
        """
        return self._request.method == "HEAD" or self._code < 200 or self._code in (204, 304)

    async def _start_stream(self, stream: aiohttp.web.StreamResponse, data: bytes) -> None:
        """
        Sends the headers then the body buffered so far

        :param stream: The response to start
        :param data: The buffered body
        """
        await stream.prepare(self._request)
        if data:
            await stream.write(data)

    def _run(self, coroutine: Coroutine[Any, Any, None]) -> None:
        """
        Runs a coroutine in the event loop, from the servlet thread, and waits
        for it: aiohttp objects aren't thread-safe, and StreamResponse.write()
        waits for the client to read once aiohttp buffered 64 KiB (backpressure)

        :param coroutine: The coroutine to run
        :raise OSError: The request has been handled or the server is stopped
        """
        if self._ended.is_set():
            coroutine.close()
            raise OSError("The response has already been sent")

        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        except RuntimeError as ex:
            # The loop is closed: the coroutine was never scheduled
            coroutine.close()
            raise OSError("The HTTP server is stopped") from ex

        # The loop thread waits for the executor threads when the server stops:
        # don't wait for a coroutine it would never run once the request is over
        deadline = self._deadline()
        while not concurrent.futures.wait((future,), self._WAIT_STEP).done:
            if self._ended.is_set():
                future.cancel()
                raise OSError("The request handling has ended")
            if deadline is not None and time.monotonic() >= deadline:
                # The first block is written as the headers are sent: the client
                # can stop reading there already
                future.cancel()
                self._time_out()

        try:
            future.result()
        except concurrent.futures.CancelledError as ex:
            raise OSError("The response has been cancelled") from ex


def _run_sync_servlet(
    handler: Callable[[_SyncHTTPServletRequest, _SyncHTTPServletResponse], Any],
    request: _SyncHTTPServletRequest,
    response: _SyncHTTPServletResponse,
) -> None:
    """
    Runs a synchronous servlet method, in an executor thread

    :param handler: The servlet method
    :param request: The request helper
    :param response: The response helper
    """
    handler(request, response)
    # aiohttp ends the response once the handler returns: the queued writes go first
    response.wait_sent()


# ------------------------------------------------------------------------------


class _AsyncHTTPServletRequest(http.AbstractAsyncHTTPServletRequest):
    """
    HTTP Servlet request helper
    """

    def __init__(
        self,
        request: aiohttp.web.Request,
        full_path: str,
        prefix: str,
        max_body_size: int | None = None,
        remote: tuple[tuple[str, int], bool] | None = None,
        sessions: SessionContext | None = None,
    ) -> None:
        """
        Sets up the request helper

        :param request: The aiohttp Request object
        :param full_path: The full request path, including the prefix
        :param prefix: The path to the servlet root
        :param max_body_size: Maximum accepted size of the body, in bytes
        :param remote: The client and the security of its connection
        :param sessions: The sessions of the request
        """
        self.remote = remote
        self.sessions = sessions
        self._request = request
        self._full_path = full_path
        self._prefix = prefix
        self.max_body_size = max_body_size

        # Compute the sub path
        self._sub_path = compute_sub_path(full_path, prefix)

    def get_command(self) -> str:
        """
        Returns the HTTP verb (GET, POST, ...) used for the request
        """
        return self._request.method.upper()

    def get_query(self) -> dict[str, list[str]]:
        """
        Returns the parameters of the query string, blank values included
        """
        return urllib.parse.parse_qs(self._request.query_string, keep_blank_values=True)

    def get_peer_address(self) -> tuple[str, int]:
        """
        Retrieves the address of the other end of the connection

        :return: A (host, port) tuple
        """
        if self._request.transport is None:
            # No transport, no address
            raise OSError("No transport available for the request")

        peer_name = self._request.transport.get_extra_info("peername")
        if not peer_name:
            raise OSError("No peer name available for the request")
        return peer_name[:2]

    async def get_header(self, name: str, default: Any | None = None) -> Any:
        """
        Retrieves the value of a header
        """
        return self._request.headers.get(name, default)

    async def get_headers(self) -> dict[str, Any]:
        """
        Retrieves all headers
        """
        return cast(dict[str, Any], self._request.headers)

    def get_path(self) -> str:
        """
        Retrieves the request full path, normalized
        """
        return self._full_path

    def get_prefix_path(self) -> str:
        """
        Returns the path to the servlet root

        :return: A request path (string)
        """
        return self._prefix

    def get_sub_path(self) -> str:
        """
        Returns the servlet-relative path, i.e. after the prefix

        :return: A request path (string)
        """
        return self._sub_path

    def get_rfile(self) -> asyncio.StreamReader:
        """
        Retrieves the input as a file stream
        """
        # aiohttp StreamReader is compatible with the asyncio one
        return cast(asyncio.StreamReader, self._request.content)


class _AioHttpWriter(http.AbstractAsyncWriter):
    """
    Wrapper for aiohttp StreamResponse
    """

    def __init__(self, response: "_AsyncHTTPServletResponse") -> None:
        self._response = response

    async def write(self, raw: bytes) -> int:
        await self._response.write(raw)
        return len(raw)

    async def flush(self) -> None:
        await self._response.drain()


class _AsyncHTTPServletResponse(http.AbstractAsyncHTTPServletResponse):
    """
    HTTP Servlet response helper
    """

    def __init__(self, request: aiohttp.web.Request, timeout: float | None = None) -> None:
        """
        Sets up the response helper

        :param request: The aiohttp Request object
        :param timeout: Seconds a write can wait for the client to read before
                        its connection is cut, None to wait forever
        """
        self._request = request
        self._timeout = timeout
        self._headers_set: bool = False
        self._sse_set: bool = False
        self._response = aiohttp.web.StreamResponse()
        self._writer: AbstractStreamWriter | None = None

    def to_aiohttp_response(self) -> aiohttp.web.StreamResponse:
        """
        Converts the response to an aiohttp StreamResponse object.
        This method should be called after all headers have been set.

        :return: The aiohttp StreamResponse object
        """
        return self._response

    def set_response(self, code: int, message: str | None = None) -> None:
        """
        Sets the response line.
        This method should be the first called when sending an answer.

        :param code: HTTP result code
        :param message: Associated message
        """
        if self._headers_set:
            raise OSError("Headers have already been set, cannot change the response code")
        if message is not None:
            # Else refused by aiohttp once the servlet returned, dropping the connection
            http._check_header_value(message)

        self._response.set_status(code, message)

    def set_header(self, name: str, value: Any) -> None:
        """
        Sets the value of a header.
        This method should not be called after ``end_headers()``.

        :param name: Header name
        :param value: Header value
        """
        http._check_header_name(name)
        if self._headers_set:
            raise OSError("Headers have already been set, cannot change them")

        if value is None:
            self._response.headers.popall(name, None)
        else:
            self._response.headers[name] = http._check_header_value(value)

    def add_header(self, name: str, value: Any) -> None:
        """
        See :meth:`pelix.http.AbstractHTTPServletResponse.add_header`
        """
        http._check_header_name(name)
        if self._headers_set:
            raise OSError("Headers have already been set, cannot change them")

        self._response.headers.add(name, http._check_header_value(value))

    def is_header_set(self, name: str) -> bool:
        """
        Checks if the given header has already been set

        :param name: Header name
        :return: True if it has already been set
        """
        return self._response.headers.get(name.lower(), None) is not None

    def setup_sse(self, strict: bool = True) -> None:
        """
        Sets up the response for Server-Sent Events (SSE)

        :param strict: If True, raises an error if the request is not for SSE
        """
        if self._sse_set:
            # Already set up for SSE
            return

        if strict and not any(
            "text/event-stream" in accepted for accepted in self._request.headers.getall("accept", "")
        ):
            raise ValueError("Cannot set up SSE for a non-SSE request")

        if self._headers_set:
            raise OSError("Headers have already been set, cannot change them")

        self._response.headers["Content-Type"] = "text/event-stream"
        self._response.headers["Cache-Control"] = "no-cache"
        self._response.headers["Connection"] = "keep-alive"
        self._sse_set = True

    async def end_headers(self) -> None:
        """
        Ends the headers part
        """
        self._headers_set = True
        self._writer = await self._response.prepare(self._request)

    def get_wfile(self) -> http.AbstractAsyncWriter:
        """
        Retrieves the output as a writer.
        ``end_headers()`` should have been called before.

        :return: A writer for the output stream
        """
        return _AioHttpWriter(self)

    async def write(self, data: bytes) -> None:
        """
        Writes the given data.
        ``end_headers()`` should have been called before, except if you want
        to write your own headers.

        :param data: Data to be written
        """
        await self._send(self._response.write(data))

    async def drain(self) -> None:
        """
        Waits for the client to have read enough of the written data
        """
        await self._send(self._response.drain())

    async def _send(self, write: Coroutine[Any, Any, _T]) -> _T:
        """
        Awaits a write under the socket timeout: aiohttp waits for the client to
        read without a deadline (StreamResponse.drain())

        :param write: The write coroutine
        :return: Its result
        :raise TimeoutError: The client did not read in time, its connection is cut
        """
        deadline = asyncio.timeout(self._timeout)
        try:
            async with deadline:
                return await write
        except TimeoutError:
            if not deadline.expired():
                # Raised by the write itself
                raise
            _cut_connection(self._request)
            raise _WriteTimeoutError(
                f"The client did not read the response for {self._timeout} seconds"
            ) from None

    async def send_file(self, file: IO[bytes], offset: int, count: int) -> int:
        """
        Sends a part of a file with the sendfile system call, when the
        connection allows it: see
        :meth:`pelix.http.AbstractAsyncHTTPServletResponse.send_file`
        """
        if not self._headers_set:
            await self.end_headers()

        status = self._response.status
        writer = self._writer
        if writer is None or self._request.method == "HEAD" or status < 200 or status in (204, 304):
            # Ended response, or a response without a body (RFC 9110, 6.4.1)
            return 0

        if self._response.compression or aiohttp.hdrs.TRANSFER_ENCODING in self._response.headers:
            # The body must go through aiohttp, which encodes it
            return await super().send_file(file, offset, count)

        if writer.length is not None:
            # As aiohttp does for writes: nothing beyond the announced length
            count = min(count, writer.length)
        if count <= 0:
            # sendfile() refuses to send nothing
            return 0

        sent = 0
        try:
            while sent < count:
                transport = self._request.transport
                if transport is None or transport.is_closing():
                    raise ConnectionResetError("Connection lost")

                # Like FileResponse: asyncio waits for the headers to be sent first,
                # and falls back to writes from an executor when the transport
                # can't use sendfile (TLS)
                size = min(count - sent, _SENDFILE_BLOCK_SIZE)
                part = await self._send(
                    asyncio.get_running_loop().sendfile(transport, file, offset + sent, size)
                )
                sent += part
                if writer.length is not None:
                    writer.length -= part
                if part < size:
                    # End of the file
                    break
        except NotImplementedError:
            # Event loop without sendfile (uvloop): the writes count down the length
            sent += await super().send_file(file, offset + sent, count - sent)

        if sent < count and writer.length:
            # The file is shorter than announced: the client would wait for the
            # rest on the kept-alive connection, aiohttp closes it after this response
            self._response.force_close()
        return sent

    async def send_sse(
        self, event: str | None = None, data: str | None = None, id: str | None = None
    ) -> None:
        """
        Sends a Server-Sent Event (SSE) message.

        :param event: Optional event type (e.g., "message", "update")
        :param data: The event data (without newline characters)
        :param id: Optional event ID (set to "" to reset the ID)
        """
        if not self._sse_set:
            raise OSError("SSE not set up, call setup_sse() first")

        # Prepare the SSE message
        parts: list[str] = []
        if id:
            parts.append(f"id: {id}")
        elif id is not None:
            # Reset ID
            parts.append("id")

        if event:
            parts.append(f"event: {event}")
        elif event is not None:
            parts.append("event")

        if data:
            # Split the data into lines and prefix each line with "data: "
            for line in data.splitlines() or [""]:
                parts.append(f"data: {line}")
        else:
            # Empty data line
            parts.append("data")

        # End of the event
        parts.append("")
        parts.append("")

        try:
            await self.write("\n".join(parts).encode("utf-8"))
        except aiohttp.client_exceptions.ClientConnectionResetError:
            raise OSError("Client connection reset during SSE send") from None


class WSSession(http.WebSocketSession):
    def __init__(
        self,
        ws_handler: http.WebSocketHandler,
        servlet_request: _AsyncHTTPServletRequest,
        ws_response: aiohttp.web.WebSocketResponse,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """
        Initializes the WebSocket session

        :param ws_handler: The WebSocket handler
        :param servlet_request: The servlet request
        :param ws_response: The WebSocket response
        :param loop: The event loop of the server (default: the running one)
        """
        self._handler = ws_handler
        self._request = servlet_request
        self._response = ws_response
        # Kept for the submit_* methods, called from other threads
        self._loop = loop or asyncio.get_running_loop()

    def get_client_address(self) -> tuple[str, int]:
        """
        Returns the address of the client

        :return: A (host, port) tuple
        """
        return self._request.get_client_address()

    async def send_binary(self, message: bytes) -> None:
        """
        Sends a binary message to the client

        :param message: Binary message to send
        """
        if self._response.closed:
            raise OSError("WebSocket session is closed")

        await self._response.send_bytes(message)

    async def send_text(self, message: str) -> None:
        """
        Sends a message to the client

        :param message: Message to send
        """
        if self._response.closed:
            raise OSError("WebSocket session is closed")

        await self._response.send_str(message)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        """
        Closes the WebSocket session

        :param code: Close code (default is 1000, normal closure)
        :param reason: Optional reason for the closure
        """
        if not self._response.closed:
            await self._response.close(code=code, message=(reason or "").encode("utf-8"))

    def _submit(self, coroutine: Coroutine[Any, Any, None]) -> concurrent.futures.Future[None]:
        """
        Hands a coroutine to the event loop of the server, from any thread

        :param coroutine: The coroutine to run in the loop
        :return: A future set when the coroutine is done (it holds its error)
        :raise OSError: The server is stopped
        """
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        except RuntimeError as ex:
            # The loop is closed: the coroutine was never scheduled, close it
            # to avoid a "never awaited" warning
            coroutine.close()
            raise OSError("The HTTP server is stopped") from ex

    def submit_text(self, message: str) -> concurrent.futures.Future[None]:
        """
        See :meth:`pelix.http.WebSocketSession.submit_text`
        """
        return self._submit(self.send_text(message))

    def submit_binary(self, message: bytes) -> concurrent.futures.Future[None]:
        """
        See :meth:`pelix.http.WebSocketSession.submit_binary`
        """
        return self._submit(self.send_binary(message))

    def submit_close(self, code: int = 1000, reason: str | None = None) -> concurrent.futures.Future[None]:
        """
        See :meth:`pelix.http.WebSocketSession.submit_close`
        """
        return self._submit(self.close(code, reason))


# ------------------------------------------------------------------------------


@ComponentFactory(http.FACTORY_HTTP_ASYNC)
@Provides(http.HTTP_SERVICE)
@Requires("_servlets_services", http.Servlet, True, True)
@Requires("_servlets_async_services", http.AsyncServlet, True, True)
@Requires("_websocket_handler_services", http.WebSocketHandler, True, True)
@Requires("_error_handler", http.ErrorHandler, optional=True)
@Requires("_cors_handler", http.CorsHandler, optional=True)
@Requires("_http_authenticators", http.HttpAuthenticator, aggregate=True, optional=True)
@Property("_executor_size", http.HTTP_EXECUTOR_SIZE, _DEFAULT_EXECUTOR_SIZE)
@Property("_write_queue_size", http.HTTP_WRITE_QUEUE_SIZE, http.DEFAULT_WRITE_QUEUE_SIZE)
class AsyncHttpServiceImpl(AbstractHttpService):
    """
    Asynchronous HTTP service component
    """

    # The executor is created when the server starts
    _restart_fields: ClassVar[dict[str, str]] = {**_RESTART_FIELDS, http.HTTP_EXECUTOR_SIZE: "_executor_size"}

    def __init__(self) -> None:
        super().__init__()

        # This implementation always has a logger
        self._logger = logging.getLogger(f"{__name__}#init")

        # Fields injected by iPOPO
        self._servlets_services: list[http.Servlet] = []
        self._servlets_async_services: list[http.AsyncServlet] = []
        self._websocket_handler_services: list[http.WebSocketHandler] = []

        # Server control
        self._bound_address: tuple[str, int] | None = None
        self._app: aiohttp.web.Application | None = None
        self._thread: threading.Thread | None = None
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        # Its own threads: servlets waiting for slow clients mustn't hold the logins back
        self._auth_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._executor_size: int = _DEFAULT_EXECUTOR_SIZE
        # Streamed synchronous responses, see validate()
        self._streams = threading.BoundedSemaphore(_DEFAULT_EXECUTOR_SIZE - 1)
        self._write_queue_size: int = http.DEFAULT_WRITE_QUEUE_SIZE
        # Normalized size read by the requests, see _normalize_live_configuration
        self._live_write_queue_size: int = http.DEFAULT_WRITE_QUEUE_SIZE
        # Open WebSockets, closed at stop: aiohttp waits for the end of a handler
        # which never ends by itself
        self._ws_responses: set[aiohttp.web.WebSocketResponse] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._start_done_event: utilities.EventData[tuple[str, int]] = utilities.EventData()
        self._stop_event: asyncio.Event = asyncio.Event()
        self._stop_done_event: threading.Event = threading.Event()

    def _normalize_live_configuration(self, previous: _LiveConfiguration | None = None) -> None:
        """
        Also normalizes the size of the write queue, read by each synchronous servlet
        """
        super()._normalize_live_configuration(previous)
        try:
            size = int(self._write_queue_size)
        except (TypeError, ValueError, OverflowError):
            size = 0
        if size <= 0:
            self.log(
                logging.WARNING, "Invalid write queue size: using %d bytes", http.DEFAULT_WRITE_QUEUE_SIZE
            )
            size = http.DEFAULT_WRITE_QUEUE_SIZE
        self._write_queue_size = self._live_write_queue_size = size

    @Validate
    def validate(self, context: "BundleContext") -> None:
        """
        Component validated
        """
        self._normalize_configuration()
        self._setup_logger()

        try:
            self._executor_size = int(self._executor_size)
        except (TypeError, ValueError):
            self._executor_size = 0
        if self._executor_size <= 0:
            self.log(logging.WARNING, "Invalid executor size: using %d threads", _DEFAULT_EXECUTOR_SIZE)
            self._executor_size = _DEFAULT_EXECUTOR_SIZE
        # A streamed response holds its thread as long as its client reads:
        # keep one for the other requests, unless there is only one
        self._streams = threading.BoundedSemaphore(max(1, self._executor_size - 1))

        self.log(
            logging.INFO,
            "Starting HTTP%s server: [%s]:%d ...",
            "S" if self._uses_ssl else "",
            self._address,
            self._port,
        )

        # Create the server
        app = aiohttp.web.Application(logger=self._logger)
        app.add_routes([aiohttp.web.route("*", "/{tail:.*}", self.__global_handler)])
        app.on_response_prepare.append(self.__prepare_response)
        self._app = app

        # Start the server in a separate thread
        self._stop_event.clear()
        self._stop_done_event.clear()
        self._start_done_event.clear()
        self._thread = threading.Thread(target=self._run_server_thread, name="Pelix Async HTTP Server Thread")
        self._thread.daemon = True
        self._thread.start()

        # Wait for the server to be ready
        if not self._start_done_event.wait(10):
            self._logger.error("HTTP server did not start in time")
            raise OSError("HTTP server did not start in time")

        if self._start_done_event.data is None:
            self._logger.error("HTTP server did not bind to an address")
            raise OSError("HTTP server did not bind to an address")

        host, port = self._start_done_event.data
        self._bound_address = (host, port)
        self._port = port

        # Register the servlets bound before the server was ready
        self._register_bound_servlets()

        self._logger.info(
            "HTTP%s server bound to: [%s]:%d ...",
            "S" if self._uses_ssl else "",
            self._address,
            self._port,
        )

    @Invalidate
    def invalidate(self, context: "BundleContext") -> None:
        """
        Component invalidated
        """
        # Clear the validation flag
        self._validated = False

        self.log(
            logging.INFO,
            "Stopping HTTP%s server: [%s]:%d ...",
            "S" if self._uses_ssl else "",
            self._address,
            self._port,
        )

        if self._loop is not None:
            try:
                # Not waited for: a server thread which is ending closes its loop
                # without running it, the stop done event tells the end anyway
                self._loop.call_soon_threadsafe(self._stop_event.set)
            except RuntimeError:
                # The server thread ended and closed its loop
                pass

        # Wait for the stop done event to be set
        self._logger.debug("Waiting for the stop done event to be set...")
        if not self._stop_done_event.wait(timeout=5):
            self.log(
                logging.WARNING,
                "The stop done event was not set in time, the server may not have stopped properly",
            )

        # Wait for the server thread to stop
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
            if self._thread.is_alive():
                self.log(logging.WARNING, "HTTP server thread did not stop in time")

        self._thread = None

        if self._loop is not None and self._loop.is_running():
            # A servlet outlives the stop: the loop belongs to its thread, which
            # closes it once done (asyncio objects are not thread-safe)
            self.log(logging.WARNING, "The event loop is still running: leaving it to its own thread")

        # Clear references
        self._loop = None
        self._app = None

    def _run_server_thread(self) -> None:
        """
        Runs the HTTP server in a separate thread.
        """
        # Local: invalidate() drops its reference if it can't wait for the loop
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            asyncio.set_event_loop(loop)

            # Setup the server
            loop.run_until_complete(self._run_server())
        except Exception:
            self._logger.exception("Error running async HTTP server")
        finally:
            # No loop.stop() here: the loop isn't running anymore, and a stop request
            # would break the next run_until_complete()
            try:
                pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
                for task in pending:
                    task.cancel()

                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.run_until_complete(loop.shutdown_default_executor())
            except Exception:
                self._logger.exception("Error closing the event loop")
            finally:
                loop.close()
                self._stop_done_event.set()

    async def _run_server(self) -> None:
        # Local: invalidate() drops its reference if it can't wait for the end
        app = self._app
        try:
            assert app is not None, "Application must be initialized before running the server"

            # Create the server
            runner = aiohttp.web.AppRunner(app)
            await runner.setup()

            # Prepare SSL context if needed
            ssl_context: ssl.SSLContext | None = None
            if self._uses_ssl:
                assert self._cert_file is not None, "Certificate file must be set for HTTPS"

                # Create the SSL context
                ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
                ssl_context.load_cert_chain(
                    certfile=self._cert_file,
                    keyfile=self._key_file,
                    password=self._key_password.reveal() if self._key_password else None,
                )

            with (
                concurrent.futures.ThreadPoolExecutor(max_workers=self._executor_size) as executor,
                concurrent.futures.ThreadPoolExecutor(max_workers=self._executor_size) as auth_executor,
            ):
                self._executor, self._auth_executor = executor, auth_executor

                # Start the sites, which take over the sockets
                sockets = await self._bind_sockets()
                sites = [aiohttp.web.SockSite(runner, sock, ssl_context=ssl_context) for sock in sockets]
                try:
                    for site in sites:
                        await site.start()
                except BaseException:
                    # Closes the sockets of the started sites
                    await runner.cleanup()
                    for sock in sockets:
                        sock.close()
                    raise

                # Get bound address and port
                host, port = sockets[0].getsockname()[:2]

                # We're ready
                self._start_done_event.set((host, port))

                # Keep the thread alive until the server is stopped
                await self._stop_event.wait()

                # Let the accept tasks already created build their transport:
                # it requires the server to be open (asyncio Server._attach())
                await asyncio.sleep(0)

                # Clean up the server: no new connection, then end the sessions
                for site in sites:
                    await site.stop()

                # Before Python 3.12, aiohttp starts the handler of a new connection in the
                # next turn of the loop, and only closes the idle connections already started
                await asyncio.sleep(0)
                await self._close_websockets()
                # Sends the shutdown and cleanup signals of the application
                await runner.cleanup()
        except Exception as ex:  # noqa: BLE001
            # Anything went wrong, log the error
            self._logger.error("Error running the HTTP server: %s", ex)
            self._start_done_event.raise_exception(ex)

    async def _bind_sockets(self) -> list[socket.socket]:
        """
        Binds a socket per address of the configured host name, as
        asyncio.loop.create_server() does for aiohttp's TCPSite, with the options of
        utilities.set_reuse_address(), which asyncio doesn't set on Windows. A bind
        refused by Windows is tried again with new sockets, see utilities.retry_bind().

        :return: The bound sockets, the first one holding the announced address
        :raise OSError: The last bind error
        """
        infos = await asyncio.get_running_loop().getaddrinfo(
            self._address, self._port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
        # Unlike create_server(), keep the order of the resolution: clients try it too
        addresses = list(
            dict.fromkeys((family, kind, proto, sockaddr) for family, kind, proto, _, sockaddr in infos)
        )
        if not self._port:
            # A random port is drawn per bound address: bind the first address of
            # the name only, as the synchronous server and the clients' first try do
            del addresses[1:]

        for _ in range(utilities.BIND_ATTEMPTS - 1):
            try:
                return _bind_addresses(addresses)
            except OSError as ex:
                if not utilities.is_bind_retryable(ex):
                    raise

            await asyncio.sleep(utilities.BIND_RETRY_DELAY)

        return _bind_addresses(addresses)

    async def _close_websockets(self) -> None:
        """
        Closes the open WebSockets with "going away", as the server stops
        """
        sessions = list(self._ws_responses)
        if sessions:
            await asyncio.gather(
                *(
                    ws.close(code=aiohttp.WSCloseCode.GOING_AWAY, message=b"Server stopping")
                    for ws in sessions
                ),
                return_exceptions=True,
            )

    async def __global_handler(self, request: aiohttp.web.Request) -> aiohttp.web.StreamResponse:
        """
        Global handler for the Pelix async HTTP service.

        :param request: The incoming request
        :return: The response to send
        """
        assert self._loop is not None, "EventLoop must be initialized before handling requests"

        if self._executor is None:
            # No executor available, cannot handle the request
            return aiohttp.web.Response(status=503, text="Service unavailable")

        if (
            aiohttp.hdrs.TRANSFER_ENCODING in request.headers
            and aiohttp.hdrs.CONTENT_LENGTH in request.headers
        ):
            # Refused by the parser of aiohttp, except by llhttp for an empty
            # Transfer-Encoding: the connection must be closed (RFC 9112, section 6.1)
            refusal = aiohttp.web.Response(
                status=400, text="<html><body><h1>Bad Request</h1></body></html>", content_type="text/html"
            )
            refusal.force_close()
            return refusal

        # Use the raw path: aiohttp already decoded request.path, normalizing it again would double-decode
        peer = request.transport.get_extra_info("peername") if request.transport else None
        peer_address = peer[0] if isinstance(peer, tuple) else None
        checks = self.check_request(
            request.method, request.raw_path, request.headers, peer if isinstance(peer, tuple) else ("", 0)
        )
        if checks.refused:
            # A rebound host name or a page of another site: no servlet runs
            return aiohttp.web.Response(
                status=403, text=self.make_auth_error_page(403), content_type="text/html"
            )

        routing, cors_decision, remote, sessions = (
            checks.routing,
            checks.cors_decision,
            checks.remote,
            checks.sessions,
        )
        if sessions is not None:
            request[_SESSIONS_KEY] = sessions
        if cors_decision is not None:
            if cors_decision.preflight:
                # Preflight requests are answered by the server, not by the servlets
                if cors_decision.headers is None:
                    return aiohttp.web.Response(
                        status=403,
                        text="<html><body><h1>Forbidden</h1></body></html>",
                        content_type="text/html",
                    )
                return aiohttp.web.Response(status=204, headers=cors_decision.headers)

            if cors_decision.headers:
                # Added when the response is prepared, whatever the way it is built
                request[_CORS_HEADERS_KEY] = cors_decision.headers

        if routing.error is not None:
            # The path itself has been refused: no servlet is looked for
            return aiohttp.web.Response(
                status=400, text="<html><body><h1>Bad Request</h1></body></html>", content_type="text/html"
            )

        # Authenticate before looking at the servlet: an unauthenticated client
        # mustn't learn which paths exist
        if self.needs_authentication(routing) or (sessions is not None and sessions.cookie_value):
            # Checking a password is slow by design: keep it out of the event loop
            auth_decision = await self._loop.run_in_executor(
                self._auth_executor,
                self.resolve_authentication,
                routing,
                request.headers,
                remote[0][0],
                sessions,
                peer_address,
            )
        else:
            auth_decision = self.resolve_authentication(
                routing, request.headers, remote[0][0], sessions, peer_address
            )

        if auth_decision.refused:
            return self.__auth_error_response(401, routing)
        subject = auth_decision.subject

        path = routing.path
        servlet = routing.servlet
        if servlet is not None:
            prefix = routing.prefix
            servlet_type = routing.servlet_type

            async_name = f"do_async_{request.method.upper()}"
            sync_name = f"do_{request.method.upper()}"

            # The servlet can accept bodies of a different size than the others
            max_body_size = self.resolve_max_body_size(routing.parameters)

            try:
                # Handle the request as the authenticated subject: the context is
                # copied for the synchronous servlets, so they see it too
                with run_as(subject):
                    match servlet_type:
                        case http.ServletType.ASYNC if hasattr(servlet, async_name):
                            # Prepare the helpers
                            servlet_request = _AsyncHTTPServletRequest(
                                request, path, prefix, max_body_size, remote, sessions
                            )
                            servlet_response = _AsyncHTTPServletResponse(request, self.get_socket_timeout())

                            # Handle the request
                            handler_method = getattr(servlet, async_name)
                            try:
                                await handler_method(servlet_request, servlet_response)
                            except Exception as ex:
                                if not servlet_response.to_aiohttp_response().prepared:
                                    raise
                                self.__response_started(request, path, ex)
                            return servlet_response.to_aiohttp_response()

                        # Also the methods an asynchronous servlet only has in synchronous form
                        case http.ServletType.SYNC | http.ServletType.ASYNC if hasattr(servlet, sync_name):
                            # Read the request content
                            # FIXME: find a better way to handle the content, wrapping the request
                            #        in a file-like object
                            content = await http.read_body(
                                # aiohttp StreamReader is compatible with the asyncio one
                                cast(asyncio.StreamReader, request.content),
                                request.content_length,
                                max_body_size,
                            )

                            # Prepare the helpers
                            servlet_request = _SyncHTTPServletRequest(
                                request, path, prefix, content, remote, sessions
                            )
                            servlet_response = _SyncHTTPServletResponse(
                                request,
                                self._loop,
                                self._live_write_queue_size,
                                self.get_socket_timeout(),
                                self._streams,
                            )

                            # Copy the context here: unlike asyncio.to_thread, run_in_executor does not carry it
                            handler_method = getattr(servlet, sync_name)
                            context = contextvars.copy_context()
                            try:
                                await self._loop.run_in_executor(
                                    self._executor,
                                    functools.partial(
                                        context.run,
                                        _run_sync_servlet,
                                        handler_method,
                                        servlet_request,
                                        servlet_response,
                                    ),
                                )
                            except Exception as ex:
                                if servlet_response.refused:
                                    # Answered below, even if the servlet caught the refusal
                                    pass
                                elif not servlet_response.streamed:
                                    raise
                                else:
                                    self.__response_started(request, path, ex)
                            finally:
                                servlet_response.end()
                            if servlet_response.refused:
                                self.log(
                                    logging.WARNING,
                                    "Refused a streamed response on %s: too many are already streamed",
                                    path,
                                )
                                return aiohttp.web.Response(
                                    status=503,
                                    text="<html><body><h1>Service Unavailable</h1></body></html>",
                                    content_type="text/html",
                                    headers={aiohttp.hdrs.RETRY_AFTER: _STREAM_RETRY_AFTER},
                                )
                            return servlet_response.to_aiohttp_response()

                        case http.ServletType.WEBSOCKET if isinstance(servlet, http.WebSocketHandler):
                            # Prepare the WebSocket handler
                            ws_handler = cast(http.WebSocketHandler, servlet)
                            servlet_request = _AsyncHTTPServletRequest(
                                request, path, prefix, remote=remote, sessions=sessions
                            )

                            # Prepare the WebSocket response
                            # A servlet can override the size limit of the messages (aiohttp: 4 MiB,
                            # 0 for no limit), with the same property as for the bodies of requests
                            ws_options: dict[str, Any] = {}
                            if http.HTTP_MAX_BODY_SIZE in routing.parameters:
                                ws_options["max_msg_size"] = max_body_size or 0

                            ws_response = aiohttp.web.WebSocketResponse(
                                timeout=_WS_CLOSE_TIMEOUT, **ws_options
                            )

                            # Prepare a session
                            ws_session = WSSession(ws_handler, servlet_request, ws_response, self._loop)

                            # Early check
                            if not await ws_handler.ws_accept(servlet_request):
                                # The handler does not accept the WebSocket connection
                                return aiohttp.web.Response(status=400, text="WebSocket connection refused")

                            # Prepare the WebSocket response
                            await ws_response.prepare(request)
                            self._ws_responses.add(ws_response)

                            try:
                                # Notify the WebSocket handler of the new connection
                                await ws_handler.ws_open(ws_session, servlet_request)

                                async for msg in ws_response:
                                    # Handle incoming messages
                                    match msg.type:
                                        case aiohttp.WSMsgType.ERROR:
                                            # Error message received
                                            self._logger.error("WebSocket error: %s", ws_response.exception())
                                            await ws_handler.ws_error(ws_session, msg.data)

                                        case aiohttp.WSMsgType.PING:
                                            # Ping message received
                                            await ws_response.pong(msg.data)

                                        case aiohttp.WSMsgType.BINARY:
                                            # Binary message received
                                            await ws_handler.ws_binary(ws_session, msg.data)

                                        case aiohttp.WSMsgType.TEXT:
                                            # Text message received
                                            await ws_handler.ws_message(ws_session, msg.data)

                                # End of loop: the WebSocket connection is closed
                                code = ws_response.close_code or aiohttp.WSCloseCode.GOING_AWAY
                                await ws_handler.ws_close(ws_session, code, "Session closed")
                            except Exception as ex:
                                self._logger.exception("Error handling WebSocket connection")
                                await ws_handler.ws_error(ws_session, str(ex))
                            finally:
                                self._ws_responses.discard(ws_response)
                                if not ws_response.closed:
                                    await ws_response.close()

                            return ws_response
            except (aiohttp.web.HTTPException, _ResponseStartedError):
                # Let aiohttp answer the errors it detects itself, or cut the
                # connection of a response already started
                raise
            except (AuthenticationRequired, AuthenticationFailed):
                # The servlet requires an identity: the client can retry with credentials
                return self.__auth_error_response(401, routing)
            except AccessDenied:
                return self.__auth_error_response(403, routing)
            except http.MultipartError:
                return aiohttp.web.Response(
                    status=400,
                    text="<html><body><h1>Bad Request</h1></body></html>",
                    content_type="text/html",
                )
            except http.BodyTooLargeError as ex:
                # An asynchronous servlet refused to read the body of the
                # request: aiohttp only checks the size of the bodies it reads
                # itself, i.e. those given to synchronous servlets
                self.log(
                    logging.WARNING,
                    "Refused a request body of %d bytes on %s (maximum is %d)",
                    ex.size,
                    path,
                    ex.max_size,
                )
                # Note: the body has not been read. aiohttp will keep the
                # connection alive for a while, reading and discarding the rest
                # of the body the client announced ("lingering close"), so that
                # the client can finish sending it and read this answer
                raise aiohttp.web.HTTPRequestEntityTooLarge(ex.max_size, ex.size) from ex
            except Exception:  # noqa: BLE001
                # Send a 500 error page on error.
                # The details are logged by make_exception_page()
                self._logger.error("Error handling %s request to %s", request.method, path)
                return self.send_exception(path)

        # Return the super implementation if needed
        return aiohttp.web.Response(status=404, text=self.make_not_found_page(path), content_type="text/html")

    def __response_started(self, request: aiohttp.web.Request, path: str, ex: Exception) -> None:
        """
        Handles a servlet failing after its response started: a second response
        would be written in its body, its connection is cut instead

        :param request: The request being answered
        :param path: The request path
        :param ex: The error of the servlet
        :raise _ResponseStartedError: The servlet failed
        """
        if not isinstance(ex, ConnectionError):
            raise _ResponseStartedError(
                f"Error handling {request.method} request to {path} after its response started"
            ) from ex

        # Usually the client left: not an error of the servlet. aiohttp then
        # ignores the end of the response, as for a client leaving by itself
        self._logger.debug("Connection lost answering %s request to %s: %s", request.method, path, ex)
        request.protocol.force_close()

    @staticmethod
    async def __prepare_response(request: aiohttp.web.Request, response: aiohttp.web.StreamResponse) -> None:
        """
        Adds the CORS headers computed for a request, and the session cookie it
        changed, to its response, just before its headers are sent.

        Doing it here covers the responses built by the servlets, the error
        pages, the exceptions answered by aiohttp and the WebSocket handshakes.

        :param request: The request being answered
        :param response: The response about to be sent
        """
        cors_headers: dict[str, str] | None = request.get(_CORS_HEADERS_KEY)
        if cors_headers:
            for name, value in cors_headers.items():
                # Keep the headers the servlet set itself
                response.headers.setdefault(name, value)

        sessions: SessionContext | None = request.get(_SESSIONS_KEY)
        if sessions is not None and not sessions.sent:
            # Once, as the basic service does
            sessions.sent = True
            if sessions.cookie:
                response.headers.add("Set-Cookie", sessions.cookie)

    def __auth_error_response(self, code: int, routing: RequestRouting) -> aiohttp.web.Response:
        """
        Prepares a 401 (with the authentication challenges) or 403 response

        :param code: The HTTP error code
        :param routing: The result of the routing of the request
        :return: The aiohttp response
        """
        headers: dict[str, str] = {}
        if code == 401:
            challenge = self.get_auth_challenge(routing)
            if challenge:
                headers["WWW-Authenticate"] = challenge

        return aiohttp.web.Response(
            status=code, text=self.make_auth_error_page(code), content_type="text/html", headers=headers
        )

    def send_exception(self, path: str) -> aiohttp.web.Response:
        """
        Sends an exception page with a 500 error code.
        Must be called from inside the exception handling block.

        :param path: Erroneous request path
        :return: The aiohttp Response to send
        """
        # Get a formatted stack trace.
        # The error is logged by make_exception_page(), which also decides what
        # can be sent to the client
        stack = traceback.format_exc()

        # Send the page
        return aiohttp.web.Response(status=500, text=self.make_exception_page(path, stack))

    def _set_extra_parameters(self, parameters: dict[str, Any], servlet_type: http.ServletType) -> None:
        """
        Tells the servlet if it is registered in asynchronous mode

        :param parameters: The parameters given to the servlet
        :param servlet_type: The type of the servlet being registered
        """
        parameters[http.PARAM_ASYNC] = servlet_type != http.ServletType.SYNC

    def _register_servlet_service(
        self,
        service: http.Servlet | http.AsyncServlet | http.WebSocketHandler,
        service_reference: ServiceReference[Any],
    ) -> None:
        """
        Registers a servlet according to its service properties

        :param service: A servlet service
        :param service_reference: The associated ServiceReference
        """
        spec = cast(list[str], service_reference.get_property(fw_constants.OBJECTCLASS))
        if http.HTTP_SERVLET in spec:
            # Servlet bound: when it also provides the asynchronous specification,
            # its coroutines run in the event loop, sparing a thread per request
            sync_servlet = service
            sync_type = http.ServletType.ASYNC if http.HTTP_SERVLET_ASYNC in spec else http.ServletType.SYNC
            paths = service_reference.get_property(http.HTTP_SERVLET_PATH)
            if utilities.is_string(paths):
                # Register the servlet to a single path
                self.register_servlet(
                    paths,
                    sync_servlet,
                    self._get_servlet_parameters(service_reference),
                    sync_type,
                )
            elif isinstance(paths, (list, tuple)):
                # Register the servlet to multiple paths
                for path in paths:
                    self.register_servlet(
                        path,
                        sync_servlet,
                        self._get_servlet_parameters(service_reference),
                        sync_type,
                    )

        # No else here: a service could implement both specifications
        if http.HTTP_SERVLET_ASYNC in spec:
            # Asynchronous servlet bound
            async_servlet = service
            paths = service_reference.get_property(http.HTTP_SERVLET_ASYNC_PATH)
            if utilities.is_string(paths):
                # Register the servlet to a single path
                self.register_servlet(
                    paths,
                    async_servlet,
                    self._get_servlet_parameters(service_reference),
                    http.ServletType.ASYNC,
                )
            elif isinstance(paths, (list, tuple)):
                # Register the servlet to multiple paths
                for path in paths:
                    self.register_servlet(
                        path,
                        async_servlet,
                        self._get_servlet_parameters(service_reference),
                        http.ServletType.ASYNC,
                    )

        # No else here: a service could implement both specifications
        if http.HTTP_WEBSOCKET_HANDLER in spec:
            # WebSocket handler bound
            websocket_handler = cast(http.WebSocketHandler, service)
            paths = service_reference.get_property(http.HTTP_WEBSOCKET_PATH)
            if utilities.is_string(paths):
                # Register the WebSocket handler to a single path
                self.register_servlet(
                    paths,
                    websocket_handler,
                    self._get_servlet_parameters(service_reference),
                    http.ServletType.WEBSOCKET,
                )
            elif isinstance(paths, (list, tuple)):
                # Register the WebSocket handler to multiple paths
                for path in paths:
                    self.register_servlet(
                        path,
                        websocket_handler,
                        self._get_servlet_parameters(service_reference),
                        http.ServletType.WEBSOCKET,
                    )

    @BindField("_servlets_services")
    @BindField("_servlets_async_services")
    @BindField("_websocket_handler_services")
    def _bind_servlet(
        self,
        _: str,
        service: http.Servlet | http.AsyncServlet | http.WebSocketHandler,
        service_reference: ServiceReference[http.Servlet | http.AsyncServlet | http.WebSocketHandler],
    ) -> None:
        """
        Called by iPOPO when a service is bound
        """
        self._on_bind(service, service_reference)

    @UpdateField("_servlets_services")
    @UpdateField("_servlets_async_services")
    @UpdateField("_websocket_handler_services")
    def _update_servlet(
        self,
        _: str,
        service: http.Servlet | http.AsyncServlet | http.WebSocketHandler,
        service_reference: ServiceReference[http.Servlet | http.AsyncServlet | http.WebSocketHandler],
        old_properties: dict[str, Any],
    ) -> None:
        """
        Called by iPOPO when the properties of a service have been updated
        """
        self._on_update(
            service,
            service_reference,
            old_properties,
            (
                http.HTTP_SERVLET_PATH,
                http.HTTP_SERVLET_ASYNC_PATH,
                http.HTTP_WEBSOCKET_PATH,
                *SERVLET_PARAMETERS,
            ),
        )

    @UnbindField("_servlets_services")
    @UnbindField("_servlets_async_services")
    @UnbindField("_websocket_handler_services")
    def _unbind_servlet(
        self,
        _: str,
        service: http.Servlet | http.AsyncServlet | http.WebSocketHandler,
        service_reference: ServiceReference[http.Servlet | http.AsyncServlet | http.WebSocketHandler],
    ) -> None:
        """
        Called by iPOPO when a service is gone
        """
        self._on_unbind(service, service_reference)

    def get_access(self) -> tuple[str, int]:
        """
        Retrieves the (address, port) tuple to access the server
        """
        assert self._bound_address is not None, "Server must be started before accessing its address"
        return self._bound_address
