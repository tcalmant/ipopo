#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix basic HTTP service test module.

:author: Thomas Calmant
"""

import gc
import http.client as httplib
import logging
import socket
import sys
import threading
import unittest
import warnings
from collections.abc import Callable
from typing import Any, cast
from unittest import mock

from pelix import http
from pelix.framework import Framework, FrameworkFactory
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
        # Given a valid address and a port free right now: a fixed port fails
        # when another process (or a parallel test run) holds it
        address = "127.0.0.1"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((address, 0))
            port = probe.getsockname()[1]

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

    @unittest.skipIf(
        sys.platform == "win32",
        "SO_REUSEADDR lets a second socket bind a port in use on Windows: fixed by the switch to "
        "SO_EXCLUSIVEADDRUSE (tcalmant/ipopo#347)",
    )
    def testPortInUse(self) -> None:
        """
        A server failing to bind must close its socket
        """
        name = "test-http-port-in-use"
        port = self.http_svc.get_access()[1]
        instantiate_server(self.ipopo, self.http_factory, name, DEFAULT_HOST, port)
        self.assertIsInstance(self.ipopo.get_instance_error(name), OSError)

        # Flush the garbage of the previous steps, then free the stored error
        gc.collect()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            kill_server(self.ipopo, name)
            gc.collect()

        leaks = [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(leaks, [], "The socket of the failed server was not closed")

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


class StopServlet(TestServlet):
    """
    Servlet whose requests and unbinding are held by the tests, so that no
    test needs to sleep
    """

    def __init__(self) -> None:
        super().__init__()
        self.service: http.HTTPService | None = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.unbinding = threading.Event()
        self.probed = threading.Event()
        self.ended_by_unbind: bool | None = None
        self.stop_error: BaseException | None = None
        self.stopper: Callable[[], None] | None = None
        self.access: tuple[str, int] | BaseException | None = None

    def unbound_from(self, path: str, params: dict[str, Any]) -> None:
        """
        Servlet unbound from a path: releases the streams
        """
        try:
            assert self.service is not None
            self.access = self.service.get_access()
        except BaseException as ex:  # noqa: BLE001
            self.access = ex

        self.unbinding.set()
        super().unbound_from(path, params)

    def do_GET(
        self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
    ) -> None:
        """
        Handles the request as the "mode" query parameter says
        """
        query = request.get_query()
        mode = query.get("mode", ["plain"])[0]
        if "keep" in query:
            # The server speaks HTTP/1.0: only this header keeps the connection
            response.set_header("Connection", "keep-alive")

        if mode == "stream":
            # Like a server-sent events stream: it only ends when unbound
            response.set_response(200)
            response.set_header("Content-Type", "text/event-stream")
            response.end_headers()
            response.write(b"data: 1\n\n")
            response.get_wfile().flush()
            self.entered.set()
            self.ended_by_unbind = self.unbinding.wait(30)
            return

        if mode == "stop":
            # A servlet which stops the server it is served by
            try:
                assert self.stopper is not None
                self.stopper()
            except BaseException as ex:  # noqa: BLE001
                self.stop_error = ex
        elif mode in ("slow", "stuck"):
            self.entered.set()
            if not self.release.wait(30):
                raise TimeoutError("Not released")

            if mode == "slow":
                # The locks of the service must be free, whereas it stops
                assert self.service is not None
                self.service.get_servlet("/probe")
                self.service.register_servlet("/probe", object())
                self.probed.set()

        response.send_content(200, "done")


class BasicHTTPServiceStopTest(unittest.TestCase):
    """
    Tests of the stop of the basic HTTP service: the requests which are late or
    running, the streams and the connections which wait
    """

    framework: Framework
    ipopo: IPopoService

    instance_name: str = "test-http-stop"

    def setUp(self) -> None:
        """
        Sets up the test environment
        """
        # Cleanups run in reverse order: the framework goes last, after the
        # servlets and the sockets which could hold the stop
        self.addCleanup(FrameworkFactory.delete_framework)
        self.framework = FrameworkFactory.get_framework()
        self.addCleanup(self.framework.delete, True)
        self.framework.start()

        self.ipopo = install_ipopo(self.framework)
        # The module of this framework: a previous test may have loaded another
        self.basic = install_bundle(self.framework, "pelix.http.basic")
        self.port = 0
        self.errors: list[BaseException] = []

    def serve(self, port: int = 0, **properties: Any) -> http.HTTPService:
        """
        Starts the server
        """
        svc = cast(
            http.HTTPService,
            self.ipopo.instantiate(
                http.FACTORY_HTTP_BASIC,
                self.instance_name,
                {http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST, http.HTTP_SERVICE_PORT: port, **properties},
            ),
        )
        self.port = svc.get_access()[1]
        return svc

    def start(self, **properties: Any) -> tuple[http.HTTPService, StopServlet]:
        """
        Starts the server, with a servlet service on "/test": only the servlets
        bound as services are told that they are unbound when the server stops
        """
        svc = self.serve(**properties)
        servlet = StopServlet()
        servlet.service = svc
        servlet.stopper = lambda: kill_server(self.ipopo, self.instance_name)
        self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET, servlet, {http.HTTP_SERVLET_PATH: "/test"}
        )
        self.assertEqual(["/test"], servlet.bound)
        # A cleanup which can't hang the tests, whatever they found
        self.addCleanup(servlet.release.set)
        self.addCleanup(servlet.unbinding.set)
        return svc, servlet

    def stop_in_thread(self) -> threading.Thread:
        """
        Stops the server in another thread
        """

        def stop() -> None:
            try:
                kill_server(self.ipopo, self.instance_name)
            except BaseException as ex:  # noqa: BLE001
                self.errors.append(ex)

        thread = threading.Thread(target=stop, name="test-stop")
        thread.start()
        self.addCleanup(thread.join, 10)
        return thread

    def connect(self) -> socket.socket:
        """
        Opens a connection to the server, which is closed at the end of the test
        """
        sock = socket.create_connection((DEFAULT_HOST, self.port), timeout=10)
        self.addCleanup(sock.close)
        return sock

    def send(self, uri: str) -> socket.socket:
        """
        Opens a connection and sends a request
        """
        sock = self.connect()
        sock.sendall(f"GET {uri} HTTP/1.0\r\nHost: {DEFAULT_HOST}\r\n\r\n".encode())
        return sock

    @staticmethod
    def read_response(sock: socket.socket) -> tuple[httplib.HTTPResponse, bytes]:
        """
        Reads the response of a request, complete
        """
        response = httplib.HTTPResponse(sock)
        response.begin()
        return response, response.read()

    def check_stopped(self, thread: threading.Thread) -> None:
        """
        Waits for the stop to end, with a limit which only fails the test
        """
        thread.join(10)
        self.assertFalse(thread.is_alive(), "The server did not stop")
        self.assertEqual([], self.errors, "The stop raised an error")

    def test_unknown_path_before_stop(self) -> None:
        """
        An unknown path is a 404, and the servlets still running are served
        after one has been unregistered
        """
        svc, _ = self.start()
        other = StopServlet()
        self.assertTrue(svc.register_servlet("/other", other))
        self.assertEqual(404, get_http_code(self.port, DEFAULT_HOST, "/nothing"))
        self.assertEqual(200, get_http_code(self.port, DEFAULT_HOST, "/test"))
        self.assertEqual(200, get_http_code(self.port, DEFAULT_HOST, "/other"))

        self.assertTrue(svc.unregister("/other"))
        self.assertEqual(404, get_http_code(self.port, DEFAULT_HOST, "/other"))
        self.assertEqual(200, get_http_code(self.port, DEFAULT_HOST, "/test"))

    def late_request(self, **properties: Any) -> tuple[httplib.HTTPResponse, bytes]:
        """
        Sends a request which is accepted before the stop, but whose servlet is
        looked for after the servlets are unregistered
        """
        svc, servlet = self.start(**properties)
        reached, go = threading.Event(), threading.Event()
        original = svc.check_request

        def hold(*args: Any, **kwargs: Any) -> Any:
            reached.set()
            go.wait(10)
            return original(*args, **kwargs)

        self.addCleanup(go.set)
        with mock.patch.object(svc, "check_request", hold):
            sock = self.send("/test")
            self.assertTrue(reached.wait(10))

            stopper = self.stop_in_thread()
            self.assertTrue(servlet.unbinding.wait(10))
            go.set()

            response, body = self.read_response(sock)
            self.check_stopped(stopper)

        return response, body

    def test_late_request_is_not_a_404(self) -> None:
        """
        A late request gets a 503 and not a 404
        """
        response, body = self.late_request()
        self.assertEqual(503, response.status)
        self.assertEqual("close", response.getheader("Connection"))
        self.assertNotIn("test", body.decode())

    def test_late_request_is_authenticated_first(self) -> None:
        """
        The 503 must not tell an unauthenticated client which paths exist: it
        gets a 401, like for any unknown path
        """
        response, _ = self.late_request(**{http.HTTP_AUTH_REQUIRED: True})
        self.assertEqual(401, response.status)

    def test_running_request_ends(self) -> None:
        """
        A request being handled is not cut: it ends normally, and the stop
        waits for it without holding the locks of the service
        """
        _, servlet = self.start()
        with mock.patch.object(self.basic, "_STOP_GRACE", 30, create=True):
            sock = self.send("/test?mode=slow")
            self.assertTrue(servlet.entered.wait(10))

            stopper = self.stop_in_thread()
            self.assertTrue(servlet.unbinding.wait(10))
            self.assertTrue(stopper.is_alive(), "The stop did not wait for the request")
            with self.assertRaises(ConnectionRefusedError):
                socket.create_connection((DEFAULT_HOST, self.port), timeout=10)

            servlet.release.set()
            self.assertTrue(servlet.probed.wait(10), "The request was blocked by the stop")
            self.assertEqual(200, self.read_response(sock)[0].status)
            self.check_stopped(stopper)

    def test_stream_is_closed_by_unbinding(self) -> None:
        """
        A stream which only ends when its servlet is unbound does not block the
        stop, and the server can start again on the same port
        """
        _, servlet = self.start()
        port = self.port
        with mock.patch.object(self.basic, "_STOP_GRACE", 30, create=True):
            conn = httplib.HTTPConnection(DEFAULT_HOST, port, timeout=10)
            self.addCleanup(conn.close)
            conn.request("GET", "/test?mode=stream")
            response = conn.getresponse()
            self.assertEqual(b"data: 1\n", response.readline())
            self.assertTrue(servlet.entered.wait(10))

            self.check_stopped(self.stop_in_thread())

        self.assertTrue(servlet.ended_by_unbind, "The stream ended before the servlet was unbound")
        self.assertEqual(b"\n", response.readline())
        self.assertEqual(b"", response.read())

        # The port is free
        self.serve(port)
        self.assertEqual(self.port, port)
        self.assertEqual(200, get_http_code(port, DEFAULT_HOST, "/test"))

    def test_idle_connections_do_not_delay_the_stop(self) -> None:
        """
        A client which sent nothing, or which keeps its connection after its
        response, does not delay the stop
        """
        self.start()
        ready = threading.Event()
        original = self.basic._RequestHandler.setup

        def setup(handler: Any) -> None:
            original(handler)
            ready.set()

        with mock.patch.object(self.basic._RequestHandler, "setup", setup):
            idle = self.connect()
            self.assertTrue(ready.wait(10))

        kept = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=10)
        self.addCleanup(kept.close)
        kept.request("GET", "/test?keep=1")
        response = kept.getresponse()
        response.read()
        self.assertFalse(response.will_close, "The connection is not a keep-alive one")

        # The grace period must not be what ends the wait
        with mock.patch.object(self.basic, "_STOP_GRACE", 30, create=True):
            self.check_stopped(self.stop_in_thread())

        self.assertEqual(b"", idle.recv(1))

    def test_late_tracked_connection_is_closed(self) -> None:
        """
        A connection accepted just before the stop, whose thread is tracked
        after the idle connections were cut or once the stop waited for the
        handlers, is closed at once: it neither holds the stop for the grace
        period nor waits for the socket timeout. The request it already
        received is answered with a 503
        """
        cut_original = self.basic._HttpServerFamily.cut_idle_connections
        track_original = self.basic._HttpServerFamily.track
        for name, sent in (
            ("after_cut", False),
            ("during_wait", False),
            ("after_stop", False),
            ("after_cut", True),
            ("after_stop", True),
        ):
            with self.subTest(name, sent=sent):
                svc = cast(Any, self.serve())
                tracking = threading.Event()
                release = threading.Event()
                tracked = threading.Event()
                # Keeps the connection tracked until the stop ended
                hold = threading.Event()
                if name != "during_wait":
                    hold.set()
                self.addCleanup(hold.set)
                self.addCleanup(release.set)

                def track(
                    server: Any,
                    handler: Any,
                    tracking: threading.Event = tracking,
                    release: threading.Event = release,
                    tracked: threading.Event = tracked,
                    hold: threading.Event = hold,
                ) -> None:
                    tracking.set()
                    release.wait(10)
                    track_original(server, handler)
                    tracked.set()
                    hold.wait(10)

                def cut_idle_connections(
                    server: Any, name: str = name, release: threading.Event = release
                ) -> None:
                    cut_original(server)
                    if name == "after_cut":
                        release.set()

                if name == "during_wait":

                    class TrackOnWaitEnd(threading.Condition):
                        """
                        Lets the connection be tracked once the stop released the
                        lock it held to wait for the handlers
                        """

                        waited = False
                        depth = threading.local()
                        # Bound now: the events of this subtest
                        released = release
                        tracking_done = tracked

                        def __enter__(self) -> bool:
                            self.depth.count = getattr(self.depth, "count", 0) + 1
                            return super().__enter__()

                        def __exit__(self, *args: object) -> None:
                            super().__exit__(*args)
                            self.depth.count -= 1
                            if self.waited and not self.depth.count:
                                self.waited = False
                                self.released.set()
                                self.tracking_done.wait(5)

                        def wait_for(self, predicate: Any, timeout: float | None = None) -> Any:
                            self.waited = True
                            return super().wait_for(predicate, timeout)

                    svc._server._handlers_changed = TrackOnWaitEnd()

                with (
                    mock.patch.object(self.basic._HttpServerFamily, "track", track),
                    mock.patch.object(
                        self.basic._HttpServerFamily, "cut_idle_connections", cut_idle_connections
                    ),
                    mock.patch.object(self.basic, "_STOP_GRACE", 30, create=True),
                ):
                    late = self.connect()
                    if sent:
                        late.sendall(f"GET /test HTTP/1.1\r\nHost: {DEFAULT_HOST}\r\n\r\n".encode())
                    self.assertTrue(tracking.wait(10))
                    with self.assertNoLogs(level=logging.WARNING):
                        self.check_stopped(self.stop_in_thread())

                    release.set()
                    hold.set()
                    # Far below the socket timeout of the server
                    late.settimeout(5)
                    data = b""
                    while chunk := late.recv(4096):
                        data += chunk

                    if sent:
                        self.assertTrue(data.startswith(b"HTTP/1.0 503 "), data)
                    else:
                        self.assertEqual(b"", data)

    def test_pipelined_request_is_served(self) -> None:
        """
        A request received with the previous one is served at once: waiting
        for the connection would not see it
        """
        self.start()
        request = f"GET /test?keep=1 HTTP/1.1\r\nHost: {DEFAULT_HOST}\r\n\r\n".encode()
        sock = self.connect()
        sock.sendall(request * 2)

        data = b""
        while data.count(b"done") < 2:
            chunk = sock.recv(4096)
            self.assertTrue(chunk, "The connection was closed before the second response")
            data += chunk

        self.assertEqual(2, data.count(b"HTTP/1.0 200"))

    def test_keep_alive_does_not_delay_the_stop(self) -> None:
        """
        A request running when the idle connections are cut, which answers in
        keep-alive, does not hold the stop for the grace period: its
        connection is closed after the response
        """
        _, servlet = self.start()
        with mock.patch.object(self.basic, "_STOP_GRACE", 30, create=True):
            sock = self.send("/test?mode=slow&keep=1")
            self.assertTrue(servlet.entered.wait(10))

            stopper = self.stop_in_thread()
            # The idle connections are cut before the servlets are told
            self.assertTrue(servlet.unbinding.wait(10))
            servlet.release.set()

            response, _ = self.read_response(sock)
            self.assertEqual(200, response.status)
            self.check_stopped(stopper)

        self.assertEqual(b"", sock.recv(1))

    def test_get_access_while_stopping(self) -> None:
        """
        The address of the server is still known to the servlets which are told
        that they are unbound, after the listening socket is closed
        """
        svc, servlet = self.start()
        access = svc.get_access()
        self.assertEqual(self.port, access[1])
        self.check_stopped(self.stop_in_thread())
        self.assertEqual(access, servlet.access)

    def test_stop_from_a_servlet(self) -> None:
        """
        A servlet can stop the server which runs it: the stop does not wait
        for the request which asks for it
        """
        _, servlet = self.start()
        sock = self.send("/test?mode=stop")

        # iPOPO only logs the error of a component which fails to stop
        with self.assertNoLogs(level=logging.ERROR):
            response, _ = self.read_response(sock)

        self.assertIsNone(servlet.stop_error, "The servlet could not stop the server")
        self.assertEqual(200, response.status)
        with self.assertRaises(OSError):
            socket.create_connection((DEFAULT_HOST, self.port), timeout=10)

    def test_stuck_request_is_cut(self) -> None:
        """
        A request which does not end is cut after the grace period, the stop
        does not wait for it forever
        """
        _, servlet = self.start()
        with mock.patch.object(self.basic, "_STOP_GRACE", 0.2, create=True):
            sock = self.send("/test?mode=stuck")
            self.assertTrue(servlet.entered.wait(10))
            self.check_stopped(self.stop_in_thread())

        self.assertEqual(b"", sock.recv(1))

    def test_unbinding_error_does_not_hide_the_others(self) -> None:
        """
        Each servlet is told that it is unbound, even if another one fails,
        and the server can start again on the same port
        """
        ctx = self.framework.get_bundle_context()
        self.start()
        port = self.port
        failing, other = StopServlet(), StopServlet()
        for path, servlet in (("/failing", failing), ("/other", other)):
            ctx.register_service(http.HTTP_SERVLET, servlet, {http.HTTP_SERVLET_PATH: path})

        self.assertEqual(["/failing"], failing.bound)
        failing.raiser = True

        log_off()
        try:
            self.check_stopped(self.stop_in_thread())
        finally:
            log_on()

        self.assertEqual(["/failing"], failing.unbound)
        self.assertEqual(["/other"], other.unbound)

        self.serve(port)
        self.assertEqual(self.port, port)
        self.assertEqual(200, get_http_code(port, DEFAULT_HOST, "/other"))


class BasicHTTPServiceWakeStopTest(BasicHTTPServiceStopTest):
    """
    The stop tests, with the wake-up socket the handlers also wait on under
    Windows
    """

    def setUp(self) -> None:
        """
        Forces the wake-up socket
        """
        super().setUp()
        patcher = mock.patch.object(self.basic, "_WAKE_IDLE", True)
        patcher.start()
        self.addCleanup(patcher.stop)


# ------------------------------------------------------------------------------


if __name__ == "__main__":
    # Set logging level
    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
