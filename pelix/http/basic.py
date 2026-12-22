#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix basic HTTP service bundle.

Provides an implementation of the Pelix HTTP service based on the standard
Python library.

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

import io
import logging
import os
import re
import select
import socket
import ssl
import stat
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer, ThreadingMixIn
from typing import IO, TYPE_CHECKING, Any, ClassVar, cast

import pelix.ipv6utils
from pelix import http, utilities
from pelix.http._base import (
    _RESTART_FIELDS,
    DEFAULT_BIND_ADDRESS,
    DEFAULT_REQUEST_QUEUE_SIZE,
    HTTP_SERVICE_EXTRA,
    LOCALHOST_ADDRESS,
    SERVLET_PARAMETERS,
    AbstractHttpService,
    RequestRouting,
    SessionContext,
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
from pelix.misc import ssl_wrap
from pelix.security import AccessDenied, AuthenticationFailed, AuthenticationRequired, Subject, run_as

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
__all__ = ["DEFAULT_BIND_ADDRESS", "HTTP_SERVICE_EXTRA", "LOCALHOST_ADDRESS", "HttpServiceImpl"]

# Seconds given to the requests being handled to end when the server stops,
# before their connections are cut
_STOP_GRACE = 5.0

# Shutting a connection down does not wake a thread waiting for it to be
# readable on Windows: select() only reports what comes from the peer, see
# https://learn.microsoft.com/en-us/windows/win32/api/winsock2/nf-winsock2-select
# The handlers then also wait on a socket the stop of the server writes to
_WAKE_IDLE = sys.platform == "win32"

# socket.sendfile() only avoids the copy through Python with os.sendfile()
_HAS_SENDFILE = hasattr(os, "sendfile")

_SERVLET_METHOD = re.compile(r"do_[A-Z][A-Z-]*")
"""
Name of the servlet method handling a request: an HTTP method is case-sensitive
(RFC 9110, 9.1) and the registered ones are upper-case. The method is a token,
which could also name another do_* attribute of the servlet (do_async_GET)
"""

# ------------------------------------------------------------------------------


class _HTTPServletRequest(http.AbstractHTTPServletRequest):
    """
    HTTP Servlet request helper
    """

    def __init__(
        self,
        request_handler: BaseHTTPRequestHandler,
        full_path: str,
        prefix: str,
        max_body_size: int | None = None,
        remote: tuple[tuple[str, int], bool] | None = None,
        sessions: SessionContext | None = None,
    ) -> None:
        """
        Sets up the request helper

        :param request_handler: The basic request handler
        :param full_path: The normalized request path, including the prefix
        :param prefix: The path to the servlet root
        :param max_body_size: Maximum accepted size of the body, in bytes
        :param remote: The client and the security of its connection
        :param sessions: The sessions of the request
        """
        self.remote = remote
        self.sessions = sessions
        self._handler = request_handler
        self._full_path = full_path
        self._prefix = prefix
        self.max_body_size = max_body_size

        # Compute the sub path
        self._sub_path = compute_sub_path(full_path, prefix)

    def get_command(self) -> str:
        """
        Returns the HTTP verb (GET, POST, ...) used for the request
        """
        return self._handler.command

    def get_query(self) -> dict[str, list[str]]:
        """
        Returns the parameters of the query string, blank values included
        """
        return urllib.parse.parse_qs(urllib.parse.urlsplit(self._handler.path).query, keep_blank_values=True)

    def get_peer_address(self) -> tuple[str, int]:
        """
        Retrieves the address of the other end of the connection

        :return: A (host, port) tuple
        """
        return self._handler.client_address

    def get_header(self, name: str, default: Any | None = None) -> Any:
        """
        Retrieves the value of a header
        """
        return self._handler.headers.get(name, default)

    def get_headers(self) -> dict[str, Any]:
        """
        Retrieves all headers
        """
        return cast(dict[str, Any], self._handler.headers)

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
        return cast(IO[bytes], self._handler.rfile)


class _HTTPServletResponse(http.AbstractHTTPServletResponse):
    """
    HTTP Servlet response helper
    """

    def __init__(self, request_handler: BaseHTTPRequestHandler) -> None:
        """
        Sets up the response helper

        :param request_handler: The basic request handler
        """
        self._handler = request_handler
        self._headers: dict[str, list[str]] = {}
        self._sent = False
        # Set when writing to the client failed: it went away, the servlet did not fail
        self.client_gone = False

    @property
    def started(self) -> bool:
        """
        Flag indicating if the headers have been sent: an error page would be
        written in the body
        """
        return self._sent

    def set_response(self, code: int, message: str | None = None) -> None:
        """
        Sets the response line.
        This method should be the first called when sending an answer.

        :param code: HTTP result code
        :param message: Associated message
        :raise ValueError: The message holds a control character
        """
        if message is not None:
            http._check_header_value(message)
        self._handler.send_response(code, message)

    def set_header(self, name: str, value: Any) -> None:
        """
        Sets the value of a header.
        This method should not be called after ``end_headers()``.

        :param name: Header name
        :param value: Header value
        """
        http._check_header_name(name)
        text = None if value is None else http._check_header_value(value)
        if self._sent:
            # Too late: ignored, as it always was
            return
        if text is None:
            self._headers.pop(name.lower(), None)
        else:
            self._headers[name.lower()] = [text]

    def add_header(self, name: str, value: Any) -> None:
        """
        See :meth:`pelix.http.AbstractHTTPServletResponse.add_header`
        """
        http._check_header_name(name)
        text = http._check_header_value(value)
        if not self._sent:
            self._headers.setdefault(name.lower(), []).append(text)

    def is_header_set(self, name: str) -> bool:
        """
        Checks if the given header has already been set

        :param name: Header name
        :return: True if it has already been set
        """
        return name.lower() in self._headers

    def end_headers(self) -> None:
        """
        Ends the headers part
        """
        # Add the CORS headers of the request, unless the servlet set them itself
        cors_headers: dict[str, str] | None = getattr(self._handler, "cors_headers", None)
        if cors_headers:
            for name, value in cors_headers.items():
                self._headers.setdefault(name.lower(), [value])

        # The session cookie is set when the headers are sent, whatever the servlet did, once
        sessions: SessionContext | None = getattr(self._handler, "sessions", None)
        if sessions is not None and not sessions.sent:
            sessions.sent = True
            if sessions.cookie:
                self.add_header("Set-Cookie", sessions.cookie)

        # Send them all at once
        self._sent = True
        for name, values in self._headers.items():
            for value in values:
                self._handler.send_header(name, value)

        try:
            self._handler.end_headers()
        except OSError:
            self._connection_lost()
            raise

    def get_wfile(self) -> IO[bytes]:
        """
        Retrieves the output as a file stream.
        ``end_headers()`` should have been called before, except if you want
        to write your own headers.

        :return: The output file-like object
        """
        return cast(IO[bytes], self._handler.wfile)

    def write(self, data: bytes) -> None:
        """
        Writes the given data.
        ``end_headers()`` should have been called before, except if you want
        to write your own headers.

        :param data: Data to be written
        """
        if self._handler.command == "HEAD":
            # Same as the asynchronous server: no body in an answer to HEAD (RFC 9110, 9.3.2)
            return
        try:
            self._handler.wfile.write(data)
        except OSError:
            self._connection_lost()
            raise

    def _connection_lost(self) -> None:
        """
        Writing to the client failed (reset, timeout, TLS error): the servlet did
        not fail, and the connection can't be reused, part of the response is lost
        """
        self.client_gone = True
        self._handler.close_connection = True

    def send_file(self, file: IO[bytes], offset: int, count: int) -> int:
        """
        See :meth:`pelix.http.AbstractHTTPServletResponse.send_file`: sent with
        ``socket.sendfile()`` on a plain connection. Like ``write()``, it sends
        what is asked, even beyond the announced ``Content-Length``
        """
        if self._handler.command == "HEAD":
            # Same as write() and the asynchronous server: no body in an answer to HEAD (RFC 9110, 9.3.2)
            return 0

        connection = self._handler.connection
        # On TLS, Windows or a non-regular file, socket.sendfile() would copy by
        # blocks of 8 KiB: the default implementation copies bigger ones
        if count <= 0 or not _HAS_SENDFILE or isinstance(connection, ssl.SSLSocket) or not _is_regular(file):
            sent = super().send_file(file, offset, count)
        else:
            try:
                # A buffered writer must have sent the headers before
                self._handler.wfile.flush()
                sent = connection.sendfile(file, offset, count)
            except OSError:
                self._connection_lost()
                raise

        if sent < count and "content-length" in self._headers:
            # The file is shorter than announced: the client would wait for the rest
            self._handler.close_connection = True
        return sent


def _is_regular(file: IO[bytes]) -> bool:
    """
    Tells if a file object is backed by a regular file, which the kernel can send
    """
    try:
        return stat.S_ISREG(os.fstat(file.fileno()).st_mode)
    except (AttributeError, OSError):
        # No descriptor (io.UnsupportedOperation is an OSError)
        return False


# ------------------------------------------------------------------------------


class _RequestHandler(BaseHTTPRequestHandler):
    """
    Basic HTTP server request handler
    """

    # Override the default HTTP version
    default_request_version = "HTTP/1.0"

    # True while waiting for a request line: the stop of the server cuts such
    # a connection at once instead of waiting for the socket timeout
    idle = True

    def __init__(self, http_svc: AbstractHttpService, *args: Any, **kwargs: Any) -> None:
        """
        Sets up the request handler (called for each request)

        :param http_svc: The associated HTTP service
        """
        self._service = http_svc

        # CORS headers to add to the response of the current request, if any
        self.cors_headers: dict[str, str] | None = None
        self.remote: tuple[tuple[str, int], bool] = (("", 0), False)
        self.sessions: SessionContext | None = None

        # This calls setup() then the do_* methods
        BaseHTTPRequestHandler.__init__(self, *args, **kwargs)

    def setup(self) -> None:
        """
        Prepares the handling of the request: applies the timeout of the HTTP
        service to the connection, so that a slow client can't keep a handling
        thread busy forever.
        """
        super().setup()

        timeout = self._service.get_socket_timeout()
        if timeout is not None:
            self.connection.settimeout(timeout)

        if isinstance(self.server, _HttpServerFamily):
            self.server.track(self)

    def handle_one_request(self) -> None:
        """
        Waits for a request line, then handles the request
        """
        self.idle = True
        try:
            ready = self._wait_request()
        except TimeoutError as ex:
            # As the parent class does
            self.log_error("Request timed out: %r", ex)
            ready = False

        if not ready:
            self.close_connection = True
            return

        super().handle_one_request()
        if self.close_connection:
            # Not idle: cutting it would break its graceful close
            return

        # Idle again before the flag is read, so that the stop either cuts
        # this connection or is seen here, never neither
        self.idle = True
        if isinstance(self.server, _HttpServerFamily) and self.server.stopping:
            # No keep-alive while stopping, whatever the servlet asked for
            self.close_connection = True
            self.idle = False

    def parse_request(self) -> bool:
        """
        Parses the request line and headers, refusing a request which declares
        both a Transfer-Encoding and a Content-Length (RFC 9112, section 6.1).
        Called once the request line has been read: the connection is not idle
        any more, the stop of the server waits for its request

        :return: True if the request can be handled
        """
        self.idle = False
        if not super().parse_request():
            return False

        if "transfer-encoding" in self.headers and "content-length" in self.headers:
            # A front proxy might frame the body differently (request smuggling):
            # send_error() also closes the connection, as the RFC requires
            self.send_error(400, "Both Transfer-Encoding and Content-Length are set")
            return False

        return True

    def _wait_client(self) -> bool:
        """
        Waits for the client to send something, or for the server to stop,
        when the stop can't wake a thread waiting on the connection itself

        :return: False if the server stops
        :raise TimeoutError: Nothing came within the socket timeout
        """
        # Read on all platforms: the stop may have listed the connections to
        # cut before this one was tracked
        if getattr(self.server, "stopping", False):
            return False

        wake = getattr(self.server, "wake_socket", None)
        if wake is None:
            return True

        readable, _, _ = select.select([self.connection, wake], [], [], self.connection.gettimeout())
        if not readable:
            raise TimeoutError("timed out")

        return wake not in readable

    def _wait_request(self) -> bool:
        """
        Waits for the next request, unless it has already been received with
        the previous one

        :return: False if the server stops
        :raise TimeoutError: Nothing came within the socket timeout
        """
        # Look into the buffers without blocking: select() can't see them, and
        # a request received before the stop is answered on all platforms
        timeout = self.connection.gettimeout()
        self.connection.settimeout(0)
        try:
            # StreamRequestHandler buffers the reads: rbufsize is -1
            buffered = cast(io.BufferedReader, self.rfile).peek(1)
        except (BlockingIOError, ssl.SSLWantReadError):
            buffered = b""
        except OSError:
            # Let the read of the request line handle the error
            return True
        finally:
            self.connection.settimeout(timeout)

        return bool(buffered) or self._wait_client()

    def handle(self) -> None:
        """
        Does the TLS handshake, under the socket timeout, before handling the
        requests of the connection
        """
        if isinstance(self.connection, ssl.SSLSocket):
            try:
                if not self._wait_client():
                    return

                self.connection.do_handshake()
            except OSError as ex:
                self._service.log(
                    logging.WARNING, "TLS handshake failed with %s: %s", self.client_address, ex
                )
                return

        super().handle()

    def __getattr__(self, name: str) -> Any:
        """
        Retrieves the do_* in the servlet corresponding to the request path.
        If the name is not a "do_*", returns the normal result of __getattr__.

        :param name: Name of the attribute
        :return: The found attribute
        :raise AttributeError: Attribute not found
        """
        if not _SERVLET_METHOD.fullmatch(name):
            # Not a request handling, or not a method a client can call: answered 501
            # by BaseHTTPRequestHandler.handle_one_request(), as do_async_GET must not be
            return object.__getattribute__(self, name)

        # Keep-alive connections reuse the handler: forget the previous request
        self.cors_headers = None
        checks = self._service.check_request(self.command, self.path, self.headers, self.client_address)
        self.remote, self.sessions = checks.remote, checks.sessions
        if checks.refused:
            # A rebound host name or a page of another site: no servlet runs
            return self.send_forbidden_response

        routing, cors_decision = checks.routing, checks.cors_decision
        if cors_decision is not None:
            if cors_decision.preflight:
                # Preflight requests are answered by the server, not by the servlets
                return lambda: self.send_preflight_response(cors_decision.headers)

            self.cors_headers = cors_decision.headers

        if routing.error is not None:
            # The path itself has been refused: no servlet is looked for
            return self.send_bad_path_response

        servlet = routing.servlet
        if servlet is not None and hasattr(servlet, name):
            # Prepare the helpers
            request = _HTTPServletRequest(
                self,
                routing.path,
                routing.prefix,
                self._service.resolve_max_body_size(routing.parameters),
                self.remote,
                self.sessions,
            )
            response = _HTTPServletResponse(self)

            # Create a wrapper to pass the handler to the servlet
            def wrapper() -> None:
                """
                Wrapped servlet call
                """
                # Authenticated here, as the handler looks for the method twice
                subject = self._authenticate(routing)
                if subject is None:
                    return

                try:
                    try:
                        # Handle the request as the authenticated subject
                        with run_as(subject):
                            getattr(servlet, name)(request, response)
                    except Exception as ex:
                        if not response.started or response.client_gone:
                            # Answered with an error page below
                            raise
                        self._response_started(routing.path, ex)
                        return
                except http.BodyTooLargeError as ex:
                    # The client announced a body we refuse to read
                    self.send_too_large_response(response, ex)
                except http.MultipartError:
                    # A malformed upload form: same page as a refused path
                    self.send_bad_path_response()
                except OSError as ex:
                    if response.client_gone:
                        # Nobody to send an error page to, and the connection is closed. Not
                        # raised: the request handler logs a timeout as an error
                        self._service.log(logging.DEBUG, "Client %s went away: %s", self.client_address, ex)
                        return
                    if isinstance(ex, TimeoutError):
                        # The client didn't send the body it announced in time
                        self.send_timeout_response(response)
                    else:
                        self.send_exception(response)
                except (AuthenticationRequired, AuthenticationFailed):
                    # The servlet requires an identity: the client can retry with credentials
                    self.send_auth_error(response, 401, routing)
                except AccessDenied:
                    self.send_auth_error(response, 403, routing)
                except Exception:  # noqa: BLE001
                    # Send a 500 error page on error
                    self.send_exception(response)

            # Return it
            return wrapper

        def not_found() -> None:
            """
            No servlet for this request
            """
            # Don't tell an unauthenticated client which paths exist, not even
            # with the 503 of a stop
            if self._authenticate(routing) is None:
                return

            if servlet is None and isinstance(self.server, _HttpServerFamily) and self.server.stopping:
                # The servlet may be gone because the server stops: the client
                # must not take it for an unknown path. The flag is read after
                # the lookup, and set before the servlets are unregistered
                self.send_unavailable_response()
            else:
                self.send_no_servlet_response(routing.path)

        return not_found

    def _response_started(self, path: str, ex: Exception) -> None:
        """
        Handles a servlet failing after sending its headers: an error page
        would be written in its body, its connection is closed instead

        :param path: The request path
        :param ex: The error of the servlet
        """
        self.close_connection = True
        if isinstance(ex, ConnectionError):
            # Usually the client left: not an error of the servlet
            self._service.log(
                logging.DEBUG, "Connection lost answering %s request to %s: %s", self.command, path, ex
            )
        else:
            self._service.log(
                logging.ERROR,
                "Error handling %s request to %s after its response started",
                self.command,
                path,
                exc_info=ex,
            )

    def _authenticate(self, routing: RequestRouting) -> Subject | None:
        """
        Authenticates the current request, answering it with a 401 error if it
        is refused

        :param routing: The result of the routing of the request
        :return: The subject to handle the request as, or None if it has been refused
        """
        decision = self._service.resolve_authentication(
            routing, self.headers, self.remote[0][0], self.sessions, self.client_address[0]
        )
        if decision.refused:
            self.send_auth_error(_HTTPServletResponse(self), 401, routing)
            return None

        return decision.subject

    def send_auth_error(
        self, response: http.AbstractHTTPServletResponse, code: int, routing: RequestRouting
    ) -> None:
        """
        Sends a 401 (with the authentication challenges) or 403 error page

        :param response: The response handler
        :param code: The HTTP error code
        :param routing: The result of the routing of the request
        """
        if code == 401:
            challenge = self._service.get_auth_challenge(routing)
            if challenge:
                response.set_header("WWW-Authenticate", challenge)

        response.send_content(code, self._service.make_auth_error_page(code))

    def log_error(self, format: str, *args: Any, **kwargs: Any) -> None:
        """
        Log server error
        """
        self._service.log(logging.ERROR, format, *args, **kwargs)

    def log_request(self, code: str | int = "-", size: str | int = "-") -> None:
        """
        Logs a request to the server
        """
        self._service.log(logging.DEBUG, '"%s" %s', self.requestline, code)

    def send_no_servlet_response(self, path: str) -> None:
        """
        Default response sent when no servlet is found for the requested path

        :param path: The normalized path the servlet was looked for
        """
        # Use the helper to send the error page
        response = _HTTPServletResponse(self)
        response.send_content(404, self._service.make_not_found_page(path))

    def send_unavailable_response(self) -> None:
        """
        Response sent to a request which came too late, as the server stops:
        it has not been handled and can be sent again, after the restart
        """
        # The connection header also ends the connection
        response = _HTTPServletResponse(self)
        response.set_header("Connection", "close")
        response.send_content(503, "<html><body><h1>Service Unavailable</h1></body></html>")

    def send_preflight_response(self, headers: dict[str, str] | None) -> None:
        """
        Answers a CORS preflight request

        :param headers: The CORS headers to send, or None if the request is refused
        """
        response = _HTTPServletResponse(self)
        if headers is None:
            response.send_content(403, "<html><body><h1>Forbidden</h1></body></html>")
        else:
            # A 204 response has neither body nor content-length (RFC 9110)
            response.set_response(204)
            for name, value in headers.items():
                response.set_header(name, value)
            response.end_headers()

    def send_forbidden_response(self) -> None:
        """
        Response sent when the Host or the Origin of the request is refused,
        before any servlet has been looked for
        """
        _HTTPServletResponse(self).send_content(403, self._service.make_auth_error_page(403))

    def send_bad_path_response(self) -> None:
        """
        Response sent when the requested path has been refused, before any
        servlet has been looked for
        """
        response = _HTTPServletResponse(self)
        response.send_content(400, "<html><body><h1>Bad Request</h1></body></html>")

    def send_too_large_response(
        self, response: http.AbstractHTTPServletResponse, error: http.BodyTooLargeError
    ) -> None:
        """
        Sends a "request entity too large" page with a 413 error code.

        :param response: The response handler
        :param error: The error raised while reading the body of the request
        """
        self._service.log(
            logging.WARNING,
            "Refused a request body of %d bytes on %s (maximum is %d)",
            error.size,
            self.path,
            error.max_size,
        )

        # Don't echo the request path back to the client: only the sizes, which
        # the client already knows
        response.send_content(
            413,
            f"""<html>
<head>
<title>413 - Request entity too large</title>
</head>
<body>
<h1>Request entity too large</h1>
<p>The maximum accepted size of a request body is {error.max_size} bytes.</p>
</body>
</html>""",
        )

    def send_timeout_response(self, response: http.AbstractHTTPServletResponse) -> None:
        """
        Sends a "request timeout" page with a 408 error code, when the client
        took too long to send its request.

        :param response: The response handler
        """
        self._service.log(logging.WARNING, "Timeout while reading a request on %s", self.path)

        # The connection can't be reused after a timeout
        self.close_connection = True

        response.send_content(
            408,
            """<html>
<head>
<title>408 - Request timeout</title>
</head>
<body>
<h1>Request timeout</h1>
<p>The request took too long to be sent.</p>
</body>
</html>""",
        )

    def send_exception(self, response: http.AbstractHTTPServletResponse) -> None:
        """
        Sends an exception page with a 500 error code.
        Must be called from inside the exception handling block.

        :param response: The response handler
        """
        # Get a formatted stack trace.
        # The error is logged by the service, which also decides what can be
        # sent to the client
        stack = traceback.format_exc()

        # Send the page
        response.send_content(500, self._service.make_exception_page(self.path, stack))


# ------------------------------------------------------------------------------


class _HttpServerFamily(ThreadingMixIn, HTTPServer):
    """
    A small modification to have a threaded HTTP Server with a custom address
    family

    Inspired from:
    http://www.arcfn.com/2011/02/ipv6-web-serving-with-arc-or-python.html
    """

    daemon_threads = False
    # HTTPServer sets SO_REUSEADDR: on Windows, it lets another socket bind the port in use,
    # and which socket then gets the connections is undefined (see set_reuse_address())
    allow_reuse_address = False

    # Set when the server stops: until then, connections are closed as socketserver does
    graceful_deadline: float | None = None

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        request_queue_size: int = 5,
        logger: logging.Logger | None = None,
    ):
        """
        Proxy constructor

        :param server_address: The server address
        :param request_handler_class: The request handler class
        :param request_queue_size: The size of the request queue (clients waiting for treatment)
        :param logger: An optional logger, in case of ignored error
        """
        # Set when the server stops: a missing servlet is then a late request
        self.stopping = False

        # The connections being handled, by the thread of each
        self._handlers: dict[threading.Thread, BaseHTTPRequestHandler] = {}
        self._handlers_changed = threading.Condition()

        # The stop writes to the second socket to wake the idle handlers
        self.wake_socket: socket.socket | None = None
        self._wake_sender: socket.socket | None = None
        if _WAKE_IDLE:
            self.wake_socket, self._wake_sender = socket.socketpair()

        # Determine the address family
        addr_info = socket.getaddrinfo(server_address[0], server_address[1], 0, 0, socket.SOL_TCP)

        # Change the address family before the socket is created
        # Get the family of the first possibility
        self.address_family = addr_info[0][0]

        # Set the queue size
        self.request_queue_size = request_queue_size
        self._logger = logger or logging.getLogger(__name__)

        # Set up the server, socket, ... but do not bind immediately
        HTTPServer.__init__(self, server_address, request_handler_class, False)
        self.server_name = server_address[0]
        self.server_port = server_address[1]
        self._setup_socket()

        # Bind & accept, closing the socket on failure as TCPServer.__init__ does
        try:
            self.server_bind()
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def _setup_socket(self) -> None:
        """
        Sets the options of the server socket which must be set before its bind
        """
        utilities.set_reuse_address(self.socket)
        if self.address_family == socket.AF_INET6:
            # Explicitly ask to be accessible both by IPv4 and IPv6
            try:
                pelix.ipv6utils.set_double_stack(self.socket)
            except AttributeError:
                self._logger.exception("System misses IPv6 constant")
            except OSError:
                self._logger.exception("Error setting up IPv6 double stack")

    def _renew_socket(self) -> None:
        """
        Replaces the server socket which failed to bind by a new one
        """
        self.socket.close()
        self.socket = socket.socket(self.address_family, self.socket_type)
        self._setup_socket()

    def shutdown_request(self, request: Any) -> None:
        """
        While the server stops, lets the client end its connection before closing it,
        so that the port can be bound again on Windows (see utilities.close_gracefully())
        """
        if self.graceful_deadline is not None:
            utilities.close_gracefully(request, self.graceful_deadline - time.monotonic())
        super().shutdown_request(request)

    def server_bind(self) -> None:
        """
        Override server_bind to store the server name, even in IronPython.

        See https://ironpython.codeplex.com/workitem/29477
        """
        utilities.retry_bind(lambda: TCPServer.server_bind(self), self._renew_socket)
        host, port = self.socket.getsockname()[:2]
        self.server_port = port
        try:
            self.server_name = socket.getfqdn(host)
        except ValueError:
            # Use the local host name in case of error, like CPython does
            self.server_name = socket.gethostname()

    def server_close(self) -> None:
        """
        Closes the listening socket. Unlike ThreadingMixIn, it does not join
        the request threads: that has no limit, and the thread of a servlet
        which stops the server would join itself. See wait_handlers()
        """
        HTTPServer.server_close(self)
        for sock in (self.wake_socket, self._wake_sender):
            if sock is not None:
                sock.close()

    def track(self, handler: BaseHTTPRequestHandler) -> None:
        """
        Registers a connection, from the thread which handles it
        """
        with self._handlers_changed:
            self._handlers[threading.current_thread()] = handler

    def untrack(self) -> None:
        """
        Forgets the connection handled by the current thread, once it is closed:
        the stop also waits for its graceful close
        """
        with self._handlers_changed:
            self._handlers.pop(threading.current_thread(), None)
            self._handlers_changed.notify_all()

    def _other_handlers(self) -> list[BaseHTTPRequestHandler]:
        """
        Lists the connections handled by other threads than the current one: a
        servlet which stops the server must not wait for itself
        """
        with self._handlers_changed:
            me = threading.current_thread()
            return [handler for thread, handler in self._handlers.items() if thread is not me]

    @staticmethod
    def _cut(handler: BaseHTTPRequestHandler) -> None:
        """
        Shuts a connection down, which wakes up its thread
        """
        try:
            # Not SSLSocket.shutdown: it drops the TLS object, which a thread
            # still in its handshake would then fail on with an AttributeError
            socket.socket.shutdown(handler.connection, socket.SHUT_RDWR)
        except OSError:
            # Already closed by the client
            pass

    def cut_idle_connections(self) -> None:
        """
        Cuts the connections which have not sent a request line: they are not
        requests to wait for
        """
        for handler in self._other_handlers():
            if getattr(handler, "idle", False):
                self._cut(handler)

        if self._wake_sender is not None:
            # Never read: it stays readable for the handlers to come
            self._wake_sender.send(b"\0")

    def wait_handlers(self, timeout: float) -> int:
        """
        Waits for the requests being handled to end, then cuts the connections
        of those which are still running

        :param timeout: Seconds to wait
        :return: The number of connections which had to be cut
        """
        with self._handlers_changed:
            self._handlers_changed.wait_for(lambda: not self._other_handlers(), timeout)
            # Under the same lock: a connection tracked once the wait ended is
            # not running a request, it ends by itself as the server stops
            remaining = self._other_handlers()

        for handler in remaining:
            self._cut(handler)

        return len(remaining)

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: Any
    ) -> None:
        """
        Handles the request in its own thread, named after the client address.

        The thread itself is started by ``ThreadingMixIn.process_request()``.
        Overriding that method to name the thread would bypass this
        bookkeeping.
        """
        threading.current_thread().name = f"HttpService-{self.server_port}-Client-{client_address}"
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.untrack()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """
        Logs a client which went away with a single debug line, instead of the
        traceback ``BaseServer.handle_error()`` prints for any error
        """
        error = sys.exception()
        if isinstance(error, ConnectionError):
            self._logger.debug("Client %s went away: %s", client_address, error)
        else:
            super().handle_error(request, client_address)


# ------------------------------------------------------------------------------


@ComponentFactory(http.FACTORY_HTTP_BASIC)
@Provides(http.HTTP_SERVICE)
@Requires("_servlets_services", http.Servlet, True, True)
@Requires("_error_handler", http.ErrorHandler, optional=True)
@Requires("_cors_handler", http.CorsHandler, optional=True)
@Requires("_http_authenticators", http.HttpAuthenticator, aggregate=True, optional=True)
@Property("_request_queue_size", "pelix.http.request_queue_size", DEFAULT_REQUEST_QUEUE_SIZE)
class HttpServiceImpl(AbstractHttpService):
    """
    Basic HTTP service component
    """

    # The listen backlog is given to the socket when the server starts
    _restart_fields: ClassVar[dict[str, str]] = {
        **_RESTART_FIELDS,
        "pelix.http.request_queue_size": "_request_queue_size",
    }

    def __init__(self) -> None:
        super().__init__()

        # Property specific to this implementation
        self._request_queue_size = DEFAULT_REQUEST_QUEUE_SIZE

        # Field injected by iPOPO
        self._servlets_services: list[http.Servlet] = []

        # Server control
        self._server: _HttpServerFamily | None = None
        self._thread: threading.Thread | None = None
        # Kept at validation: the socket is closed before the servlets are told
        self._access: tuple[str, int] | None = None

    def _check_servlet_type(self, servlet_type: http.ServletType) -> None:
        """
        This implementation only supports synchronous servlets

        :param servlet_type: The type of servlet to register
        :raise ValueError: The kind of servlet is not supported
        """
        if servlet_type != http.ServletType.SYNC:
            raise ValueError("Asynchronous mode is not supported")

    def _register_servlet_service(
        self, service: http.Servlet, service_reference: ServiceReference[Any]
    ) -> None:
        """
        Registers a servlet according to its service properties

        :param service: A servlet service
        :param service_reference: The associated ServiceReference
        """
        # Servlet bound
        paths = service_reference.get_property(http.HTTP_SERVLET_PATH)
        if utilities.is_string(paths):
            # Register the servlet to a single path
            self.register_servlet(paths, service, self._get_servlet_parameters(service_reference))
        elif isinstance(paths, (list, tuple)):
            # Register the servlet to multiple paths.
            # Each registration must get its own parameters dictionary
            for path in paths:
                self.register_servlet(path, service, self._get_servlet_parameters(service_reference))

    @BindField("_servlets_services")
    def _bind(self, _: str, service: http.Servlet, service_reference: ServiceReference[http.Servlet]) -> None:
        """
        Called by iPOPO when a service is bound
        """
        self._on_bind(service, service_reference)

    @UpdateField("_servlets_services")
    def _update(
        self,
        _: str,
        service: http.Servlet,
        service_reference: ServiceReference[http.Servlet],
        old_properties: dict[str, Any],
    ) -> None:
        """
        Called by iPOPO when the properties of a service have been updated
        """
        self._on_update(
            service, service_reference, old_properties, (http.HTTP_SERVLET_PATH, *SERVLET_PARAMETERS)
        )

    @UnbindField("_servlets_services")
    def _unbind(
        self, _: str, service: http.Servlet, service_reference: ServiceReference[http.Servlet]
    ) -> None:
        """
        Called by iPOPO when a service is gone
        """
        self._on_unbind(service, service_reference)

    def get_access(self) -> tuple[str, int]:
        """
        Retrieves the (address, port) tuple to access the server
        """
        assert self._access is not None
        return self._access

    @Validate
    def validate(self, _: "BundleContext") -> None:
        """
        Component validation
        """
        self._normalize_configuration()
        self._setup_logger()

        # Normalize the request queue size
        try:
            self._request_queue_size = int(self._request_queue_size)
        except (ValueError, TypeError):
            self._request_queue_size = DEFAULT_REQUEST_QUEUE_SIZE

        if self._request_queue_size <= 0:
            self._request_queue_size = DEFAULT_REQUEST_QUEUE_SIZE

        self.log(
            logging.INFO,
            "Starting HTTP%s server: [%s]:%d ...",
            "S" if self._uses_ssl else "",
            self._address,
            self._port,
        )

        parent = self

        class LocalRequestHandler(_RequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(parent, *args, **kwargs)

        # Create the server
        self._server = _HttpServerFamily(
            (self._address, self._port),
            LocalRequestHandler,
            self._request_queue_size,
            self._logger,
        )

        if self._uses_ssl:
            if not self._cert_file or not self._key_file:
                raise ValueError("No certificate given to setup HTTPS")

            # Activate HTTPS if required
            self._server.socket = ssl_wrap.wrap_socket(
                self._server.socket,
                self._cert_file,
                self._key_file,
                self._key_password.reveal() if self._key_password else None,
            )

        # Property update (if port was 0)
        self._port = self._server.server_port
        # Only keep the address and the port information
        sock_info = self._server.socket.getsockname()
        self._access = (sock_info[0], sock_info[1])

        # Run it in a separate thread
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"HttpService-{self._port}-Server",
        )
        self._thread.daemon = True
        self._thread.start()

        # Register the servlets bound before the server was ready
        self._register_bound_servlets()

        self.log(
            logging.INFO,
            "HTTP%s server started: [%s]:%d",
            "S" if self._uses_ssl else "",
            self._address,
            self._port,
        )

    @Invalidate
    def invalidate(self, _: "BundleContext") -> None:
        """
        Component invalidation
        """
        server = self._server
        if server is not None:
            # From now on, a request which finds no servlet is a late request,
            # not an unknown path. Set before the servlets are unregistered
            server.stopping = True

        self.log(
            logging.INFO,
            "Shutting down HTTP server: [%s]:%d ...",
            self._address,
            self._port,
        )

        if server is not None:
            # The connections ending from now on are closed gracefully, all within this delay
            server.graceful_deadline = time.monotonic() + utilities.GRACEFUL_CLOSE_TIMEOUT

            # After a failed validation, serve_forever() never ran: shutdown()
            # would wait forever for it, and the socket would stay bound
            if self._thread is not None and self._thread.is_alive():
                # No more connection to accept
                server.shutdown()

                # Wait for the thread to stop...
                self.log(
                    logging.INFO,
                    "Waiting HTTP server ([%s]:%d) thread to stop...",
                    self._address,
                    self._port,
                )
                self._thread.join(2)

            # New clients are refused, instead of waiting in the queue
            server.socket.close()
            server.cut_idle_connections()

        try:
            # Refuse new registrations and notify the bound servlets, which
            # end their streams: waiting for the streams first would never end
            self._unregister_all_servlets()
        finally:
            if server is not None:
                # The requests being handled can end, up to a limit
                cut = server.wait_handlers(_STOP_GRACE)
                if cut:
                    self.log(logging.WARNING, "Cut %d connection(s) still running at the stop", cut)

                # Close the server
                server.server_close()

        self.log(
            logging.INFO,
            "HTTP server down: [%s]:%d ...",
            self._address,
            self._port,
        )

        # Clean up
        self._servlets.clear()
        self._thread = None
        self._server = None
        # Rename the logger, to detect late use after invalidation
        self._logger = logging.getLogger(f"{self._logger.name}--invalidated")
