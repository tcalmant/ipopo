#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix basic HTTP service test module.

:author: Thomas Calmant
"""

import errno
import http.client as httplib
import io
import logging
import os
import socket
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock
from typing import IO, Any

from pelix import http
from pelix.framework import Framework, FrameworkFactory
from pelix.http import basic
from pelix.ipopo.constants import IPopoService
from tests import log_off, log_on
from tests.http.utils import (
    DEFAULT_HOST,
    SIMPLE_SERVLET_FACTORY,
    TestServlet,
    ensure_get_servlet,
    get_http_code,
    install_bundle,
    install_ipopo,
    instantiate_server,
    kill_server,
)

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------


class BasicHTTPServiceServletsTest(unittest.TestCase):
    """
    Tests of the basic HTTP service servlets handling
    """

    framework: Framework
    ipopo: IPopoService

    http_bundle = "pelix.http.basic"
    http_factory: str = http.FACTORY_HTTP_BASIC
    instance_name: str = "test-http-service"
    test_servlet_factory: str = SIMPLE_SERVLET_FACTORY
    test_servlet_path_prop: str = http.HTTP_SERVLET_PATH
    test_servlet_class_name: str = "SimpleServlet"
    test_servlet_type: http.ServletType = http.ServletType.SYNC

    @classmethod
    def tearDownClass(cls):
        FrameworkFactory.delete_framework()

    def setUp(self) -> None:
        """
        Sets up the test environment
        """
        # Start a framework
        self.framework = FrameworkFactory.get_framework()
        self.addCleanup(self.framework.delete, True)
        self.framework.start()

        # Install iPOPO
        self.ipopo = install_ipopo(self.framework)

        # Install HTTP service
        install_bundle(self.framework, self.http_bundle)

        # Install test bundle
        self.servlets = install_bundle(self.framework, "tests.http.servlets_bundle")
        self._port: int = 0

    def tearDown(self) -> None:
        """
        Cleans up the test environment
        """
        # Kill the server component
        self.kill_server()

        # Stop the framework
        FrameworkFactory.delete_framework()
        self.framework = None  # type: ignore

    def instantiate_server(self) -> http.HTTPService:
        """
        Instantiates a server component
        """
        srv = instantiate_server(self.ipopo, self.http_factory, self.instance_name, DEFAULT_HOST, 0)
        self._port = srv.get_access()[1]
        return srv

    def kill_server(self) -> None:
        """
        Kills the server component
        """
        try:
            self._port = 0
            kill_server(self.ipopo, self.instance_name)
        except:
            print("Error while killing the server component", file=sys.stderr)
            raise

    def get_http_code(
        self, uri: str = "/", method: str = "GET", headers: dict[str, Any] | None = None, content: Any = None
    ) -> int:
        """
        Retrieves the status code of an HTTP request
        :param uri: Request URI
        :param method: Request HTTP method (GET, POST, ...)
        :param headers: Request headers
        :return: The HTTP status code
        """
        if self._port == 0:
            self.fail("Server not instantiated")

        return get_http_code(self._port, DEFAULT_HOST, uri, method, headers, content)

    def make_servlet(self, raiser: bool = False) -> tuple[TestServlet, http.ServletType]:
        """
        Creates a simple servlet instance
        """
        return getattr(self.servlets, self.test_servlet_class_name)(raiser), self.test_servlet_type

    def testBlank(self) -> None:
        """
        Tests the server when no servlet is active
        """
        self.instantiate_server()
        self.assertEqual(self.get_http_code(), 404, "Received something other than a 404")

    def testRegisteredServlet(self) -> None:
        """
        Tests the registration of a servlet object
        """
        http_svc = self.instantiate_server()

        # Register the servlet
        servlet, servlet_type = self.make_servlet()
        self.assertTrue(
            http_svc.register_servlet("/test", servlet, servlet_type=servlet_type), "Servlet not registered"
        )

        # Test the call back
        self.assertEqual(["/test"], servlet.bound, "bound_to not called")
        self.assertEqual([], servlet.unbound, "unbound_from called")
        servlet.reset()

        # Test information
        self.assertIs(
            ensure_get_servlet(http_svc, "/test")[0], servlet, "get_servlet() didn't return the servlet"
        )
        self.assertIs(
            ensure_get_servlet(http_svc, "/test/Toto")[0], servlet, "get_servlet() didn't return the servlet"
        )
        self.assertIsNone(http_svc.get_servlet("/"), "Root is associated to a servlet")
        self.assertIsNone(http_svc.get_servlet("/tes"), "Incomplete path is associated to a servlet")

        # Test access to /
        self.assertEqual(self.get_http_code(uri="/"), 404, "Received something other than a 404")

        # Test access to /test
        self.assertEqual(self.get_http_code(uri="/test", method="GET"), 200, "Servlet not registered ?")
        self.assertEqual(self.get_http_code(uri="/test", method="POST"), 201, "Servlet not registered ?")
        self.assertEqual(self.get_http_code(uri="/test", method="PUT"), 404, "Unwanted answer")

        # Sub path
        self.assertEqual(self.get_http_code(uri="/test/toto", method="GET"), 200, "Servlet not registered ?")

        # Unregister the servlet
        http_svc.unregister("/test")

        # Test the call back
        self.assertEqual(["/test"], servlet.unbound, "unbound_from not called")
        self.assertEqual([], servlet.bound, "bound_to called")
        servlet.reset()

        # Test access to /
        self.assertEqual(self.get_http_code(uri="/"), 404, "Received something other than a 404")

        # Test access to /test
        self.assertEqual(self.get_http_code(uri="/test", method="POST"), 404, "Servlet still registered")

        # Sub path
        self.assertEqual(self.get_http_code(uri="/test/toto", method="GET"), 404, "Servlet still registered")

    def testBindingRaiser(self) -> None:
        """
        Tests the behavior of the HTTP service when a bound_to() method raises
        an exception
        """
        http_svc = self.instantiate_server()

        # Make the servlet raise an exception
        servlet, servlet_type = self.make_servlet(True)

        # Register the servlet
        log_off()
        self.assertFalse(
            http_svc.register_servlet("/test", servlet, servlet_type=servlet_type),
            "Servlet registered even raising an exception",
        )
        log_on()

        self.assertEqual(self.get_http_code(uri="/test"), 404, "Servlet registered even raising an exception")

    def testUnbindingRaiser(self) -> None:
        """
        Tests the behavior of the HTTP service when a bound_to() method raises
        an exception
        """
        http_svc = self.instantiate_server()

        # Make the servlet to not raise an exception
        servlet, servlet_type = self.make_servlet()

        # Register the servlet
        self.assertTrue(
            http_svc.register_servlet("/test", servlet, servlet_type=servlet_type), "Servlet not registered"
        )
        self.assertEqual(self.get_http_code(uri="/test"), 200, "Servlet not registered ?")

        # Make it raise an exception
        servlet.raiser = True

        # Unregister it (no exception should be propagated)
        log_off()
        http_svc.unregister("/test")
        log_on()

        # The servlet must have been unregistered
        self.assertEqual(self.get_http_code(uri="/test"), 404, "Servlet still registered")

    def testAcceptBinding(self) -> None:
        """
        Tests the behavior of the HTTP service when a bound_to() method raises
        an exception
        """
        http_svc = self.instantiate_server()

        # Make the first servlet
        servlet, servlet_type = self.make_servlet(False)

        # Make the second servlet
        servlet_2, servlet_type_2 = self.make_servlet(False)

        # Register the first servlet
        self.assertTrue(
            http_svc.register_servlet("/test", servlet, servlet_type=servlet_type), "Servlet not registered"
        )
        self.assertEqual(self.get_http_code(uri="/test"), 200, "Servlet not registered ?")

        # Second registration must work
        self.assertTrue(
            http_svc.register_servlet("/test", servlet, servlet_type=servlet_type), "Servlet not registered"
        )

        # Try to register the second servlet, accepting the server
        servlet_2.accept = True
        self.assertRaises(
            ValueError, http_svc.register_servlet, "/test", servlet_2, servlet_type=servlet_type_2
        )

        # Ensure that our first servlet is still there
        self.assertEqual(self.get_http_code(uri="/test"), 200, "Servlet not registered ?")

        # Try to register the second servlet, rejecting the server
        servlet_2.accept = False
        self.assertFalse(
            http_svc.register_servlet("/test", servlet_2, servlet_type=servlet_type_2),
            "Non-accepted server -> must return False",
        )

        # Ensure that our first servlet is still there
        self.assertEqual(self.get_http_code(uri="/test"), 200, "Servlet not registered ?")

        # Unregister it (no exception should be propagated)
        log_off()
        http_svc.unregister("/test")
        log_on()

        # The servlet must have been unregistered
        self.assertEqual(self.get_http_code(uri="/test"), 404, "Servlet still registered")

    def testWhiteboardPatternSimple(self) -> None:
        """
        Tests the whiteboard pattern with a simple path
        """
        http_svc = self.instantiate_server()

        # Instantiate the servlet component
        servlet_name = "test-whiteboard-simple"
        servlet = self.ipopo.instantiate(
            self.test_servlet_factory,
            servlet_name,
            {self.test_servlet_path_prop: "/test", "raiser": False},
        )

        # Test the call back
        self.assertEqual(["/test"], servlet.bound, "bound_to not called")
        self.assertEqual([], servlet.unbound, "unbound_from called")
        servlet.reset()

        # Test information
        self.assertIs(
            ensure_get_servlet(http_svc, "/test")[0], servlet, "get_servlet() didn't return the servlet"
        )
        self.assertEqual(
            ensure_get_servlet(http_svc, "/test")[2],
            "/test",
            "get_servlet() didn't return the prefix correctly",
        )

        # Test access to /test
        self.assertEqual(self.get_http_code(uri="/test", method="GET"), 200, "Servlet not registered ?")
        self.assertEqual(self.get_http_code(uri="/test", method="POST"), 201, "Servlet not registered ?")
        self.assertEqual(self.get_http_code(uri="/test", method="PUT"), 404, "Unwanted answer")

        # Kill the component
        self.ipopo.kill(servlet_name)

        # Test the call back
        self.assertEqual(["/test"], servlet.unbound, "unbound_from not called")
        self.assertEqual([], servlet.bound, "bound_to called")
        servlet.reset()

        # Test access to /test
        self.assertEqual(self.get_http_code(uri="/test", method="POST"), 404, "Servlet still registered")

    def testWhiteboardPatternMultiple(self) -> None:
        """
        Tests the whiteboard pattern with a multiple paths
        """
        http_svc = self.instantiate_server()

        # Instantiate the servlet component
        servlet_name = "test-whiteboard-multiple"
        paths = ["/test1", "/test2", "/test/1"]

        servlet = self.ipopo.instantiate(
            self.test_servlet_factory,
            servlet_name,
            {self.test_servlet_path_prop: paths, "raiser": False},
        )

        # Test the call back
        for path in paths:
            self.assertIn(path, servlet.bound, f"bound_to not called for {path}")
        self.assertEqual([], servlet.unbound, "unbound_from called")
        servlet.reset()

        # Test information
        for path in paths:
            self.assertIs(
                ensure_get_servlet(http_svc, path)[0], servlet, "get_servlet() didn't return the servlet"
            )

        # Test access to /test
        for path in paths:
            self.assertEqual(self.get_http_code(uri=path), 200, "Servlet not registered ?")

        # Kill the component
        self.ipopo.kill(servlet_name)

        # Test the call back
        for path in paths:
            self.assertIn(path, servlet.unbound, f"unbound_from not called for {path}")
        self.assertEqual([], servlet.bound, "bound_to called")
        servlet.reset()

        # Test access to paths
        for path in paths:
            self.assertEqual(self.get_http_code(uri=path), 404, "Servlet still registered")

    def testWhiteboardPatternUpdate(self) -> None:
        """
        Tests the whiteboard pattern with a simple path, which path property
        is updated
        """
        http_svc = self.instantiate_server()

        # Instantiate the servlet component
        servlet_name = "test-whiteboard-simple"
        servlet = self.ipopo.instantiate(
            self.test_servlet_factory,
            servlet_name,
            {self.test_servlet_path_prop: "/test", "raiser": False},
        )

        # Test the call back
        self.assertEqual(["/test"], servlet.bound, "bound_to not called")
        self.assertEqual([], servlet.unbound, "unbound_from called")
        servlet.reset()

        # Test information
        self.assertIs(
            ensure_get_servlet(http_svc, "/test")[0], servlet, "get_servlet() didn't return the servlet"
        )

        # Test access to /test
        self.assertEqual(self.get_http_code(uri="/test", method="GET"), 200, "Servlet not registered ?")
        self.assertEqual(self.get_http_code(uri="/test-updated", method="GET"), 404, "Unwanted success")

        # Update the service property
        servlet.change("/test-updated")

        # Test the call back
        self.assertEqual(["/test-updated"], servlet.bound, "bound_to not called")
        self.assertEqual(["/test"], servlet.unbound, "unbound_from not called")
        servlet.reset()

        # Test information
        self.assertIs(
            ensure_get_servlet(http_svc, "/test-updated")[0],
            servlet,
            "get_servlet() didn't return the servlet",
        )

        # Test access to /test-updated
        self.assertEqual(
            self.get_http_code(uri="/test-updated", method="GET"), 200, "Servlet not registered ?"
        )
        self.assertEqual(self.get_http_code(uri="/test", method="GET"), 404, "Unwanted answer after update")

        # Kill the component
        self.ipopo.kill(servlet_name)

        # Test the call back
        self.assertEqual(["/test-updated"], servlet.unbound, "unbound_from not called")
        self.assertEqual([], servlet.bound, "bound_to called")
        servlet.reset()

        # Test access to /test-updated
        self.assertEqual(
            self.get_http_code(uri="/test-updated", method="GET"), 404, "Servlet still registered"
        )


# ------------------------------------------------------------------------------


class BasicHTTPServiceMethodsTest(unittest.TestCase):
    """
    Tests of the basic HTTP service methods
    """

    framework: Framework
    ipopo: IPopoService

    http_bundle = "pelix.http.basic"
    http_factory: str = http.FACTORY_HTTP_BASIC
    instance_name: str = "test-http-service"

    # Code of the requests with a method unknown to the server itself, None if it has none
    unknown_method_code: int | None = None

    def setUp(self) -> None:
        """
        Sets up the test environment
        """
        # Start a framework
        self.framework = FrameworkFactory.get_framework()
        self.addCleanup(self.framework.delete, True)
        self.framework.start()

        # Install iPOPO
        self.ipopo = install_ipopo(self.framework)

        # Install HTTP service
        install_bundle(self.framework, self.http_bundle)
        self.http_svc = self.instantiate_server()

        # Install test bundle
        self.servlets = install_bundle(self.framework, "tests.http.servlets_bundle")
        self._port: int = 0

    def tearDown(self) -> None:
        """
        Cleans up the test environment
        """
        # Stop the framework
        FrameworkFactory.delete_framework()
        self.framework = None  # type: ignore

    def instantiate_server(
        self, address: str | None = DEFAULT_HOST, port: int | None = None
    ) -> http.HTTPService:
        """
        Instantiates a basic server component
        """
        srv = instantiate_server(self.ipopo, self.http_factory, self.instance_name, address, port)
        self._port = srv.get_access()[1]
        return srv

    def kill_server(self) -> None:
        """
        Kills the server component
        """
        try:
            kill_server(self.ipopo, self.instance_name)
        except:
            print("Error while killing the server component", file=sys.stderr)
            raise

    def get_http_code(
        self, uri: str = "/", method: str = "GET", headers: dict[str, Any] | None = None, content: Any = None
    ) -> int:
        """
        Retrieves the status code of an HTTP request
        :param uri: Request URI
        :param method: Request HTTP method (GET, POST, ...)
        :param headers: Request headers
        :return: The HTTP status code
        """
        if self._port == 0:
            self.fail("Server not instantiated")

        return get_http_code(self._port, DEFAULT_HOST, uri, method, headers, content)

    def test_random_port_first_address(self) -> None:
        """
        With a random port, the first address of the host name listens on the announced port
        """
        # Clients connect to the addresses in this order: a refused connection to
        # the first one costs seconds on Windows, as the connection is retried
        family, socktype, proto, _, sockaddr = socket.getaddrinfo(
            DEFAULT_HOST, self.http_svc.get_access()[1], type=socket.SOCK_STREAM
        )[0]
        with socket.socket(family, socktype, proto) as sock:
            sock.connect(sockaddr)

    def testGetServerInfo(self) -> None:
        """
        Test server information methods
        """
        # Given a valid address
        address = "127.0.0.1"
        port = 8090

        self.kill_server()
        http_svc = self.instantiate_server(address, port)

        self.assertEqual(http_svc.get_hostname(), socket.gethostname(), "Different host names found")

        self.assertEqual(http_svc.get_access(), (address, port), "Different accesses found")

        # Given no address -> must be in a standard localhost representation
        # (depends on test system)
        localhost_names = ("localhost", "127.0.0.1", "127.0.1.1", "::1")
        self.kill_server()
        http_svc = self.instantiate_server(None, port)

        access = http_svc.get_access()
        self.assertIn(access[0], localhost_names, "Address is not localhost")
        self.assertEqual(access[1], port, "Different ports found")

        # Given no port -> random port
        self.kill_server()
        http_svc = self.instantiate_server(None, None)

        address, port = http_svc.get_access()
        self.assertEqual(get_http_code(port, address), 404, "HTTP Service not stated with a random port")

    def testRequestQueueSize(self) -> None:
        """
        The listen backlog of the basic HTTP service is a component property
        """
        if self.http_factory != http.FACTORY_HTTP_BASIC:
            self.skipTest("Only the basic HTTP service has a request queue size")

        self.kill_server()
        for value, expected in ((None, 5), (128, 128), ("64", 64), (0, 5), ("invalid", 5)):
            with self.subTest(value=value):
                properties = {} if value is None else {"pelix.http.request_queue_size": value}
                srv = self.ipopo.instantiate(
                    self.http_factory,
                    self.instance_name,
                    {http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST, http.HTTP_SERVICE_PORT: 0, **properties},
                )
                try:
                    self.assertEqual(srv._server.request_queue_size, expected)  # type: ignore[attr-defined]
                finally:
                    self.kill_server()

        # The listen backlog can't change while the server runs
        srv = self.instantiate_server(DEFAULT_HOST, 0)
        with self.assertLogs(self.instance_name, "WARNING"):
            self.ipopo.reconfigure(self.instance_name, {"pelix.http.request_queue_size": "invalid"})
        self.assertEqual(srv._request_queue_size, 5)  # type: ignore[attr-defined]

    def test_restart_warning(self) -> None:
        """
        ConfigAdmin gives the whole configuration on each update: a value only
        applied at the next start is reported once, until it changes
        """
        logger = logging.getLogger(self.instance_name)
        bound_port = self.http_svc.get_access()[1]
        for port, debug, warned in ((1234, True, True), (1234, False, False), (1235, True, True)):
            with self.subTest(port=port, debug=debug):
                with self.assertLogs(logger, "WARNING") as logs:
                    self.ipopo.reconfigure(
                        self.instance_name, {http.HTTP_SERVICE_PORT: port, http.HTTP_DEBUG_ERRORS: debug}
                    )
                    # assertLogs() needs a line
                    logger.warning("End of the update")
                self.assertEqual(any("only applied" in line for line in logs.output), warned)
                self.assertEqual(self.http_svc.get_access()[1], bound_port)

    def test_method_names(self) -> None:
        """
        Only an upper-case method reaches the servlet method of its name: the
        others are not implemented, whatever do_* attribute they would name
        """
        called: list[str] = []

        class Servlet:
            def do_GET(self, request: http.AbstractHTTPServletRequest, response: Any) -> None:
                called.append("GET")
                response.send_content(200, "ok", "text/plain")

            def do_async_GET(self, request: Any, response: Any) -> None:
                called.append("async_GET")

            def do_helper(self, request: Any, response: Any) -> None:
                called.append("helper")

            do_get = do_helper

        self.http_svc.register_servlet("/methods", Servlet())
        self._port = self.http_svc.get_access()[1]
        for method, code in (("GET", 200), ("async_GET", 501), ("helper", 501), ("get", 501), ("FOO", 404)):
            with self.subTest(method=method):
                called.clear()
                if code != 200 and self.unknown_method_code is not None:
                    code = self.unknown_method_code
                self.assertEqual(self.get_http_code("/methods", method), code)
                self.assertEqual(called, ["GET"] if code == 200 else [])

    def testGetServlet(self) -> None:
        """
        Tests the get_servlet() method
        """
        self.assertIsNone(self.http_svc.get_servlet(None), "None servlet may not exist")

        self.assertIsNone(self.http_svc.get_servlet(""), "Empty path may not be handled")

        self.assertIsNone(self.http_svc.get_servlet("test"), "Invalid path may not be handled")

        self.assertIsNone(self.http_svc.get_servlet("/"), "Empty servlet service may return None")

        # Dummy objects
        servlet_1: http.Servlet = object()
        servlet_2: http.Servlet = object()

        # Register'em
        path_1 = "/test"
        path_2 = "/test/sub"

        self.assertTrue(self.http_svc.register_servlet(path_1, servlet_1))
        self.assertTrue(self.http_svc.register_servlet(path_2, servlet_2))

        # Test the get_servlet method
        for path in ("/test", "/test/", "/test/1"):
            self.assertIs(
                ensure_get_servlet(self.http_svc, path)[0],
                servlet_1,
                f"Servlet 1 should handle {path}",
            )
            self.assertEqual(ensure_get_servlet(self.http_svc, path)[2], path_1, "Servlet 1 path is not kept")

        for path in ("/test/sub", "/test/sub/", "/test/sub/1"):
            self.assertIs(
                ensure_get_servlet(self.http_svc, path)[0],
                servlet_2,
                f"Servlet 2 should handle {path}",
            )
            self.assertEqual(ensure_get_servlet(self.http_svc, path)[2], path_2, "Servlet 2 path is not kept")

    def testRegisterServlet(self) -> None:
        """
        Tests the behavior of register_servlet with dummy objects
        """
        # Dummy objects
        servlet_1: http.Servlet = object()
        servlet_2: http.Servlet = object()

        # Refuse None servlets
        self.assertRaises(ValueError, self.http_svc.register_servlet, "/test", None)

        # Refuse empty paths
        for invalid in (None, "", "test"):
            self.assertRaises(ValueError, self.http_svc.register_servlet, invalid, servlet_1)

        # Registration must succeed, even without calls to bound_to
        self.assertTrue(self.http_svc.register_servlet("/test", servlet_1))
        # Allow re-registration of the same object
        self.assertTrue(self.http_svc.register_servlet("/test", servlet_1))

        # Refuse overrides
        self.assertRaises(ValueError, self.http_svc.register_servlet, "/test", servlet_2)
        self.assertTrue(self.http_svc.register_servlet("/test/sub", servlet_2))

    def testUnregisterServlet(self) -> None:
        """
        Tests the behavior of register_servlet with dummy objects
        """
        # Dummy object
        servlet_1: http.Servlet = object()

        self.http_svc.register_servlet("/test", servlet_1)

        # Try to unregister invalid/unknown paths
        for invalid in (None, "", "test", "/test/sub", "/"):
            self.assertFalse(
                self.http_svc.unregister(invalid), f"An invalid path was unregistered: {invalid}"
            )

        # Try to unregister a None servlet
        self.assertFalse(self.http_svc.unregister(None), "None can't be unregistered.")

        # Try to unregister an unknown servlet
        self.assertFalse(
            self.http_svc.unregister(None, object()),
            "An unknown servlet can't be unregistered.",
        )


# ------------------------------------------------------------------------------


class _BrokenFile(io.BytesIO):
    """
    A file whose reads fail, as on a disk error
    """

    def read(self, size: int | None = -1) -> bytes:
        raise OSError(errno.EIO, "Input/output error", "/secret/path")


class FailingServlet:
    """
    Servlet failing after sending its headers and the start of its body
    """

    def do_GET(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        error = request.get_query()["error"][0]
        response.set_response(200)
        response.set_header("content-length", 100)
        response.end_headers()
        response.write(b"start")
        if error == "file":
            response.send_file(_BrokenFile(b"x" * 100), 0, 95)
        raise {"value": ValueError, "connection": ConnectionResetError}[error]("After headers")


class ResponseStartedTest(unittest.TestCase):
    """
    Tests the servlets failing after their response started
    """

    def setUp(self) -> None:
        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        ipopo = install_ipopo(self.framework)
        self.framework.install_bundle("pelix.http.basic").start()
        # The stack traces would be sent in the error pages
        svc = ipopo.instantiate(
            http.FACTORY_HTTP_BASIC,
            "test-started",
            {
                http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST,
                http.HTTP_SERVICE_PORT: 0,
                http.HTTP_DEBUG_ERRORS: True,
            },
        )
        self.port = svc.get_access()[1]
        self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET, FailingServlet(), {http.HTTP_SERVLET_PATH: "/fail"}
        )

    def tearDown(self) -> None:
        FrameworkFactory.delete_framework()

    def test_error_after_headers(self) -> None:
        """
        A servlet failing after its headers were sent gets its connection
        closed, instead of a second status line and an error page in its body;
        a lost connection is not an error
        """
        for error, logged in (("value", True), ("file", True), ("connection", False)):
            with self.subTest(error=error):
                conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=5)
                try:
                    with self.assertLogs("test-started", level="DEBUG") as logs:
                        conn.request("GET", f"/fail?error={error}")
                        response = conn.getresponse()
                        with self.assertRaises(httplib.IncompleteRead) as context:
                            response.read()
                    self.assertEqual(context.exception.partial, b"start")
                    self.assertEqual(any(record.levelno >= logging.ERROR for record in logs.records), logged)
                finally:
                    conn.close()


class HeaderNamesTest(unittest.TestCase):
    """
    Tests the checks of the headers set on the responses of the basic HTTP service
    """

    def responses(self) -> list[http.AbstractHTTPServletResponse | http.AbstractAsyncHTTPServletResponse]:
        """
        :return: The responses to test, not tied to a client
        """
        return [basic._HTTPServletResponse(types.SimpleNamespace())]

    def test_invalid_headers(self) -> None:
        """
        A name which is not a token, or a value with a control character, would
        add a header, hide one from the checks of the server or drop the connection
        """
        cases = [
            ("X-A\r\nSet-Cookie: evil=1\r\nX-B", "value"),
            ("Content-Length ", "5"),
            ("Content-Length\t", "5"),
            ("Content Length", "5"),
            ("Name:", "value"),
            ("", "value"),
            ("X-Value", "a\r\nSet-Cookie: evil=1"),
            ("X-Value", "a\nb"),
            ("X-Value", "a\x00b"),
            ("X-Value", "a\x1fb"),
            ("X-Value", "a\x7fb"),
        ]
        for response in self.responses():
            for name, value in cases:
                for method in (response.set_header, response.add_header):
                    with (
                        self.subTest(
                            response=type(response).__name__, name=name, value=value, method=method.__name__
                        ),
                        self.assertRaises(ValueError),
                    ):
                        method(name, value)

            # Valid headers are kept
            response.set_header("X-Custom.Name_1", "value\tafter tab")
            response.add_header("Set-Cookie", "a=1")
            self.assertTrue(response.is_header_set("x-custom.name_1"))
            self.assertTrue(response.is_header_set("Set-Cookie"))

    def test_invalid_response_message(self) -> None:
        """
        A response message with a control character would add a header or
        drop the connection
        """
        for response in self.responses():
            for message in ("OK\r\nX-C: 1", "OK\nX-C: 1", "O\x00K", "O\x7fK"):
                with (
                    self.subTest(response=type(response).__name__, message=message),
                    self.assertRaises(ValueError),
                ):
                    response.set_response(200, message)


class SendFileTest(unittest.TestCase):
    """
    Tests the send_file() method of the responses of the basic HTTP service
    """

    def send(
        self, file: IO[bytes], offset: int, count: int, length: int | None = None, command: str = "GET"
    ) -> tuple[int, bytes, bool]:
        """
        Sends a part of a file through a response on a pair of sockets, after
        the given ``Content-Length`` (sets ``self.close_connection``)

        :return: The result of send_file(), the received data and whether socket.sendfile() was used
        """
        sender, receiver = socket.socketpair()
        received = bytearray()

        def read() -> None:
            while data := receiver.recv(65536):
                received.extend(data)

        reader = threading.Thread(target=read)
        reader.start()
        handler = types.SimpleNamespace(
            command=command,
            connection=sender,
            wfile=sender.makefile("wb", buffering=0),
            close_connection=False,
        )
        response = basic._HTTPServletResponse(handler)
        if length is not None:
            # Announced without sending the headers
            response._headers["content-length"] = [str(length)]
        try:
            with unittest.mock.patch.object(
                socket.socket, "sendfile", autospec=True, side_effect=socket.socket.sendfile
            ) as sendfile:
                result = response.send_file(file, offset, count)
        finally:
            handler.wfile.close()
            sender.close()
            reader.join(5)
            receiver.close()
        self.close_connection = handler.close_connection
        return result, bytes(received), sendfile.called

    def test_send_file(self) -> None:
        """
        Parts of a regular file are sent by the kernel, other files are copied
        """
        data = os.urandom(200 * 1024 + 7)
        size = len(data)
        with tempfile.TemporaryFile() as regular:
            regular.write(data)
            regular.flush()
            cases = [
                (regular, 0, size, size, data, True),
                (regular, 70000, 5, 5, data[70000:70005], True),
                (regular, 65530, 65551, 65551, data[65530:131081], True),
                # The file ends before the count
                (regular, size - 3, 10, 3, data[-3:], True),
                (regular, size, 10, 0, b"", True),
                (regular, 3, 0, 0, b"", False),
                (io.BytesIO(data), 0, size, size, data, False),
                (io.BytesIO(data), 65530, 65551, 65551, data[65530:131081], False),
                (io.BytesIO(data), size - 3, 10, 3, data[-3:], False),
            ]
            for file, offset, count, result, content, by_kernel in cases:
                with self.subTest(file=type(file).__name__, offset=offset, count=count):
                    self.assertEqual(
                        self.send(file, offset, count),
                        (result, content, by_kernel and hasattr(os, "sendfile")),
                    )

            # Without os.sendfile(), as on Windows, the file is copied
            with unittest.mock.patch.object(basic, "_HAS_SENDFILE", False):
                self.assertEqual(self.send(regular, 1, size - 1), (size - 1, data[1:], False))

            # No body in an answer to HEAD, whatever the file
            for file in (regular, io.BytesIO(data)):
                with self.subTest(file=type(file).__name__, command="HEAD"):
                    self.assertEqual(self.send(file, 0, size, size, "HEAD"), (0, b"", False))
                    self.assertFalse(self.close_connection)

            # A file shorter than the announced length: the client must not wait for the rest
            for file, length, closed in (
                (regular, 10, True),
                (io.BytesIO(data), 10, True),
                (regular, 3, False),
                (regular, None, False),
            ):
                with self.subTest(file=type(file).__name__, length=length):
                    self.assertEqual(self.send(file, size - 3, 10 if closed else 3, length)[0], 3)
                    self.assertEqual(self.close_connection, closed)


# ------------------------------------------------------------------------------


if __name__ == "__main__":
    # Set logging level
    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
