#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix basic HTTP service test module.

:author: Thomas Calmant
"""

import http.client as httplib
import logging
import os
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import unittest
import unittest.mock
from typing import Any
from unittest import mock

from pelix import http
from pelix.framework import Framework, FrameworkFactory
from pelix.ipopo.constants import IPopoService
from tests.http.gen_cert import make_certs
from tests.http.utils import (
    get_file,
    get_tmp_dir,
    install_bundle,
    install_ipopo,
    instantiate_server,
    kill_server,
)

try:
    from ssl import SSLContext, create_default_context  # noqa: F401
except ImportError:
    raise unittest.SkipTest("SSLContext not supported")

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 8043

PASSWORD = "test_password"

# ------------------------------------------------------------------------------


def get_https_page(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    uri: str = "/",
    method: str = "GET",
    headers: dict[str, Any] | None = None,
    content: Any = None,
) -> tuple[int, bytes]:
    """
    Retrieves the result of an HTTP request

    :param host: Server host name
    :param port: Server port
    :param uri: Request URI
    :param method: Request HTTP method (GET, POST, ...)
    :param headers: Request headers
    :param content: POST request content
    :return: The status code and the body of the answer
    """
    # Setup the certificate authority
    ctx = create_default_context()
    ctx.load_verify_locations(get_file("ca.crt"), get_file("ca.key"))

    # Don't check the host name, as it depends on the test machine
    ctx.check_hostname = False

    conn = httplib.HTTPSConnection(host, port, context=ctx, timeout=10)
    conn.connect()
    conn.request(method, uri, content, headers or {})
    result = conn.getresponse()
    body = result.read()
    conn.close()
    return result.status, body


def get_https_code(*args: Any, **kwargs: Any) -> int:
    """
    Retrieves the status code of an HTTP request: see get_https_page()
    """
    return get_https_page(*args, **kwargs)[0]


# ------------------------------------------------------------------------------


class BasicHTTPSTest(unittest.TestCase):
    """
    Tests of the basic HTTPS service
    """

    framework: Framework
    ipopo: IPopoService

    http_bundle = "pelix.http.basic"
    http_factory: str = http.FACTORY_HTTP_BASIC
    instance_name: str = "test-https-service"

    @classmethod
    def setUpClass(cls) -> None:
        """
        Setup the certificates
        """
        make_certs(get_tmp_dir(), PASSWORD)

    @classmethod
    def tearDownClass(cls) -> None:
        """
        Clears the certificates
        """
        shutil.rmtree(get_tmp_dir())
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
        self.http_module = install_bundle(self.framework, self.http_bundle)

        # Install test bundle
        self.servlets = install_bundle(self.framework, "tests.http.servlets_bundle")

    def tearDown(self) -> None:
        """
        Cleans up the test environment
        """
        # Stop the framework
        FrameworkFactory.delete_framework()
        self.framework = None  # type: ignore

    def instantiate_server(
        self,
        cert_file: str | None = None,
        key_file: str | None = None,
        password: str | None = None,
        address: str | None = DEFAULT_HOST,
        port: int | None = 0,
    ) -> http.HTTPService:
        """
        Instantiates a basic server component
        """
        return instantiate_server(
            self.ipopo, self.http_factory, self.instance_name, address, port, cert_file, key_file, password
        )

    def kill_server(self) -> None:
        """
        Kills the server component
        """
        try:
            kill_server(self.ipopo, self.instance_name)
        except:
            print("Error while killing the server component", file=sys.stderr)
            raise

    def testSimpleCertificate(self) -> None:
        """
        Tests the use of a certificate without password
        """
        srv = self.instantiate_server(cert_file="server.crt", key_file="server.key")
        port = srv.get_access()[1]
        self.assertEqual(get_https_code(port=port), 404, "Received something other than a 404")

    def testPasswordCertificate(self) -> None:
        """
        Tests the use of a certificate with a password
        """
        srv = self.instantiate_server(
            cert_file="server_enc.crt", key_file="server_enc.key", password=PASSWORD
        )
        port = srv.get_access()[1]
        self.assertEqual(get_https_code(port=port), 404, "Received something other than a 404")

    def testIdleClient(self) -> None:
        """
        A client which never starts the TLS handshake must not block the others
        """
        srv = self.instantiate_server(cert_file="server.crt", key_file="server.key")
        port = srv.get_access()[1]
        with socket.create_connection((DEFAULT_HOST, port)):
            self.assertEqual(get_https_code(port=port), 404, "Received something other than a 404")

    def testIdleClientDoesNotDelayStop(self) -> None:
        """
        A client which never starts the TLS handshake does not delay the stop
        """
        if self.http_factory != http.FACTORY_HTTP_BASIC:
            self.skipTest("Only the basic HTTP service cuts the idle connections")

        # The wake-up socket used on Windows is also tested on the other platforms
        for wake in {self.http_module._WAKE_IDLE, True}:
            with self.subTest(wake=wake), mock.patch.object(self.http_module, "_WAKE_IDLE", wake):
                self.check_idle_client_stop()

    def check_idle_client_stop(self) -> None:
        """
        Stops the server while a client which never starts the TLS handshake
        is connected
        """
        srv = self.instantiate_server(cert_file="server.crt", key_file="server.key")
        port = srv.get_access()[1]
        stopper = threading.Thread(target=self.kill_server)
        with socket.create_connection((DEFAULT_HOST, port)) as idle:
            self.assertEqual(get_https_code(port=port), 404, "Received something other than a 404")
            # The cut must not go through SSLSocket.shutdown, which drops the
            # TLS object a handshaking thread would then fail on
            tls_shutdowns: list[int] = []
            original = ssl.SSLSocket.shutdown

            def spy(sock: ssl.SSLSocket, how: int) -> None:
                # The server also uses SHUT_WR itself, once a request is served
                if how == socket.SHUT_RDWR:
                    tls_shutdowns.append(how)

                original(sock, how)

            with (
                mock.patch.object(self.http_module, "_STOP_GRACE", 30, create=True),
                mock.patch.object(ssl.SSLSocket, "shutdown", spy),
            ):
                stopper.start()
                stopper.join(10)

            self.assertEqual([], tls_shutdowns)
            self.assertFalse(stopper.is_alive(), "The server did not stop")
            self.assertEqual(b"", idle.recv(1))

    def testMissingCertificate(self) -> None:
        """
        A validation failing after the bind must neither hang nor keep the port
        """
        with socket.create_server((DEFAULT_HOST, 0)) as probe:
            port = probe.getsockname()[1]

        # Run in a thread: before the fix, the invalidation blocked forever
        thread = threading.Thread(
            target=self.instantiate_server,
            kwargs={"cert_file": "missing.crt", "key_file": "missing.key", "port": port},
            daemon=True,
        )
        thread.start()
        thread.join(10)
        if thread.is_alive():
            # Run the serve loop shutdown() waits for, else the framework can't stop
            server = self.ipopo.get_instance(self.instance_name)._server
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.fail("The failed validation did not return")

        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection((DEFAULT_HOST, port), timeout=10).close()

    def testStaticFile(self) -> None:
        """
        Files are copied by blocks over TLS: the kernel can't encrypt them
        """
        srv = self.instantiate_server(cert_file="server.crt", key_file="server.key")
        port = srv.get_access()[1]
        install_bundle(self.framework, "pelix.http.static")
        data = os.urandom(200 * 1024 + 7)
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "big.bin"), "wb") as file:
                file.write(data)
            self.ipopo.instantiate(
                http.FACTORY_HTTP_STATIC,
                "test-https-static",
                {http.HTTP_SERVLET_PATH: "/static", http.HTTP_STATIC_ROOT: root},
            )

            cases = [(None, 200, data), ("bytes=65530-131080", 206, data[65530:131081])]
            with (
                unittest.mock.patch.object(socket.socket, "sendfile") as sendfile,
                unittest.mock.patch.object(ssl.SSLSocket, "sendfile") as ssl_sendfile,
            ):
                for range_header, status, content in cases:
                    with self.subTest(range=range_header):
                        headers = {"Range": range_header} if range_header else None
                        self.assertEqual(
                            get_https_page(port=port, uri="/static/big.bin", headers=headers),
                            (status, content),
                        )
            sendfile.assert_not_called()
            ssl_sendfile.assert_not_called()


# ------------------------------------------------------------------------------


if __name__ == "__main__":
    # Set logging level
    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
