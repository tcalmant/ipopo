#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests remote services transports based on HTTP

:author: Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0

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

import json
import queue
import threading
import time
import unittest
import xmlrpc.client
from collections.abc import Iterable
from typing import Any, cast

import pelix.constants
import pelix.http
import pelix.remote
import pelix.remote.transport.commons
from pelix.framework import Framework, FrameworkFactory, create_framework
from pelix.internals.registry import ServiceReference
from pelix.ipopo.constants import use_ipopo
from pelix.remote import security
from pelix.remote.transport.http_client import StdlibHttpClient
from pelix.security import AccessDenied, AuthenticationRequired
from tests.utilities import WrappedProcess

try:
    # Try to import modules
    import multiprocessing
    from multiprocessing import Process, Queue  # noqa: F401

    # IronPython fails when creating a queue
    Queue()

    # Trick to avoid pytest hanging
    multiprocessing.set_start_method("spawn", force=True)
except ImportError:
    # Some interpreters don't have support for multiprocessing
    raise unittest.SkipTest("Interpreter doesn't support multiprocessing")

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------

SVC_SPEC = "pelix.test.remote"


class RemoteService:
    """
    Exported service
    """

    def __init__(self, state_queue: Queue, event: threading.Event) -> None:
        """
        Sets up members

        ;param state_queue: Queue to store status
        :param event: Stop event
        """
        self.state_queue = state_queue
        self.event = event

    def dummy(self) -> None:
        """
        No argument, no result
        """
        self.state_queue.put("call-dummy")

    def echo(self, value: Any) -> Any:
        """
        Returns the given value
        """
        self.state_queue.put("call-echo")
        return value

    def keywords(self, text: str, to_lower: bool = False) -> str:
        """
        Return the string value in lower or upper case
        """
        self.state_queue.put("call-keyword")
        if to_lower:
            return text.lower()
        else:
            return text.upper()

    def error(self) -> None:
        """
        Raises an error
        """
        self.state_queue.put("call-error")
        raise ValueError("Some error")

    def stop(self) -> None:
        """
        Stops the peer
        """
        self.event.set()


# ------------------------------------------------------------------------------


def load_framework(transport: str, components: Iterable[tuple[str, str]]) -> Framework:
    """
    Starts a Pelix framework in the local process

    :param transport: Name of the transport bundle to install
    :param components: Tuples (factory, name) of instances to start
    """
    all_bundles = [
        "pelix.ipopo.core",
        "pelix.http.basic",
        "pelix.remote.dispatcher",
        "pelix.remote.registry",
        "pelix.remote.discovery.multicast",
        transport,
    ]

    # Start the framework
    framework = create_framework(all_bundles)
    framework.start()

    with use_ipopo(framework.get_bundle_context()) as ipopo:
        # Start a HTTP service on a random port
        ipopo.instantiate(
            pelix.http.FACTORY_HTTP_BASIC,
            "http-server",
            {pelix.http.HTTP_SERVICE_ADDRESS: "0.0.0.0", pelix.http.HTTP_SERVICE_PORT: 0},
        )

        # Peers discover each other anonymously
        ipopo.instantiate(
            pelix.remote.FACTORY_REGISTRY_SERVLET, "dispatcher-servlet", {security.PROP_PERMISSION: "*"}
        )

        # Start the multicast discovery
        ipopo.instantiate(pelix.remote.FACTORY_DISCOVERY_MULTICAST, "multicast-discovery")

        # Start other components
        for factory, name in components:
            ipopo.instantiate(factory, name)

    return framework


def export_framework(state_queue: Queue, transport: str, components: Iterable[tuple[str, str]]) -> None:
    """
    Starts a Pelix framework, on the export side

    :param state_queue: Queue to store status
    :param transport: Name of the transport bundle to install
    :param components: Tuples (factory, name) of instances to start
    """
    try:
        # Load the framework
        framework = load_framework(transport, components)
        context = framework.get_bundle_context()

        # Register the exported service
        event = threading.Event()
        context.register_service(
            SVC_SPEC,
            RemoteService(state_queue, event),
            # Bound to all interfaces, for the multicast discovery: callers need a permission
            {pelix.remote.PROP_EXPORTED_INTERFACES: "*", security.PROP_PERMISSION: "*"},
        )

        # Send the ready state
        state_queue.put("ready")

        # Loop until the end message
        event.wait()

        # Stopping
        state_queue.put("stopping")
        framework.stop()
        framework.delete()
    except Exception as ex:  # noqa: BLE001
        state_queue.put(f"Error: {ex}")


# ------------------------------------------------------------------------------


class HttpTransportsTest(unittest.TestCase):
    """
    Tests Pelix built-in Remote Services transports
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._load_framework = load_framework
        self._export_framework = export_framework

    def _run_test(
        self, transport_bundle: str, exporter_factory: str, importer_factory: str, test_kwargs: bool = True
    ) -> None:
        """
        Runs a remote service call test

        :param transport_bundle: Transport implementation bundle to use
        :param exporter_factory: Name of the RS exporter factory
        :param importer_factory: Name of the RS importer factory
        :param test_kwargs: Test keyword arguments
        :raise queue.Empty: Peer took to long to answer
        :raise ValueError: Test failed
        """
        # Define components
        components = [(exporter_factory, "rs-exporter"), (importer_factory, "rs-importer")]

        # Start the remote framework
        status_queue = Queue()
        peer = WrappedProcess(
            target=self._export_framework, args=(status_queue, transport_bundle, components)
        )
        peer.start()

        try:
            # Wait for the ready state
            state = status_queue.get(True, 4)
            self.assertEqual(state, "ready")

            # Load the local framework (after the fork)
            framework = self._load_framework(transport_bundle, components)
            context = framework.get_bundle_context()

            # Look for the remote service
            for _ in range(10):
                svc_ref: ServiceReference[Any] | None = context.get_service_reference(SVC_SPEC)
                if svc_ref is not None:
                    break
                time.sleep(0.5)
            else:
                self.fail("Remote Service not found")

            # Get it
            svc = context.get_service(svc_ref)

            # Dummy call
            result = svc.dummy()
            state = status_queue.get(True, 2)
            self.assertEqual(state, "call-dummy")
            self.assertIsNone(result, f"Dummy didn't returned None: {result}")

            # Echo call
            for value in (None, "Test", 42, [1, 2, 3], {"a": "b"}):
                result = svc.echo(value)

                # Check state
                state = status_queue.get(True, 2)
                self.assertEqual(state, "call-echo")

                # Check result
                self.assertEqual(result, value)

            if test_kwargs:
                # Keyword arguments
                sample_text = "SomeSampleText"

                # Test as-is with default arguments
                result = svc.keywords(text=sample_text)
                state = status_queue.get(True, 2)
                self.assertEqual(state, "call-keyword")
                self.assertEqual(result, sample_text.upper())

                # Test with keywords in the same order as positional arguments
                result = svc.keywords(text=sample_text, to_lower=True)
                state = status_queue.get(True, 2)
                self.assertEqual(state, "call-keyword")
                self.assertEqual(result, sample_text.lower())

                result = svc.keywords(text=sample_text, to_lower=False)
                state = status_queue.get(True, 2)
                self.assertEqual(state, "call-keyword")
                self.assertEqual(result, sample_text.upper())

                # Test with keywords in a different order
                # than positional arguments
                result = svc.keywords(to_lower=True, text=sample_text)
                state = status_queue.get(True, 2)
                self.assertEqual(state, "call-keyword")
                self.assertEqual(result, sample_text.lower())

            # Exception handling
            try:
                svc.error()
            except:  # noqa: E722
                # The error has been propagated
                state = status_queue.get(True, 2)
                self.assertEqual(state, "call-error")
            else:
                self.fail("No exception raised calling 'error'")

            # Call undefined method
            with self.assertRaises(Exception):  # noqa: B017
                svc.undefined()

            # Stop the peer
            svc.stop()

            # Wait for the peer to stop
            state = status_queue.get(True, 2)
            self.assertEqual(state, "stopping")

            # Wait a bit more, to let coverage save its files
            time.sleep(0.1)
        finally:
            # Stop everything (and delete the framework in any case
            FrameworkFactory.delete_framework()
            try:
                peer.kill()
                peer.join(5)
                peer.close()
            finally:
                status_queue.close()

    def test_xmlrpc(self) -> None:
        """
        Tests the XML-RPC transport
        """
        try:
            self._run_test(
                "pelix.remote.xml_rpc",
                pelix.remote.FACTORY_TRANSPORT_XMLRPC_EXPORTER,
                pelix.remote.FACTORY_TRANSPORT_XMLRPC_IMPORTER,
                False,
            )
        except queue.Empty:
            # Process error
            self.fail("Remote framework took to long to reply")

    def test_jsonrpc(self) -> None:
        """
        Tests the JSON-RPC transport
        """
        try:
            self._run_test(
                "pelix.remote.json_rpc",
                pelix.remote.FACTORY_TRANSPORT_JSONRPC_EXPORTER,
                pelix.remote.FACTORY_TRANSPORT_JSONRPC_IMPORTER,
            )
        except queue.Empty:
            # Process error
            self.fail("Remote framework took to long to reply")

    def test_jabsorbrpc(self) -> None:
        """
        Tests the JABSORB-RPC transport
        """
        try:
            self._run_test(
                "pelix.remote.transport.jabsorb_rpc",
                pelix.remote.FACTORY_TRANSPORT_JABSORBRPC_EXPORTER,
                pelix.remote.FACTORY_TRANSPORT_JABSORBRPC_IMPORTER,
            )
        except queue.Empty:
            # Process error
            self.fail("Remote framework took to long to reply")


class FakeRequest:
    """
    The part of a servlet request the RPC servlets use
    """

    def __init__(self, body: str, content_type: str | None) -> None:
        self.body = body.encode()
        self.content_type = content_type

    def get_header(self, name: str, default: Any = None) -> Any:
        return self.content_type if name.lower() == "content-type" else default

    def read_data(self) -> bytes:
        return self.body


class FakeResponse:
    """
    Keeps what a servlet answers
    """

    code: int | None = None
    content: Any = None

    def send_content(self, code: int, content: Any, mime_type: str = "text/html") -> None:
        self.code, self.content = code, content


def make_rpc_servlets(calls: list[Any]) -> list[tuple[Any, str, str]]:
    """
    Returns the RPC servlets, recording their calls, with a valid request body and its content type
    """
    from pelix.remote.json_rpc import _JsonRpcServlet
    from pelix.remote.transport.jabsorb_rpc import _JabsorbRpcServlet
    from pelix.remote.xml_rpc import _XmlRpcServlet
    from pelix.rsa.providers.distribution.xmlrpc import ServerDispatcher

    json_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "svc.method", "params": [1]})
    xml_body = xmlrpc.client.dumps((1,), "svc.method")
    return [
        (_JsonRpcServlet(lambda *args: calls.append(args)), json_body, "application/json-rpc"),
        (_JabsorbRpcServlet(lambda *args: calls.append(args)), json_body, "application/json"),
        (_XmlRpcServlet(lambda *args: calls.append(args)), xml_body, "text/xml"),
        (ServerDispatcher(lambda *args: calls.append(args)), xml_body, "text/xml; charset=utf-8"),
    ]


class RpcServletsTest(unittest.TestCase):
    """
    Tests the RPC servlets against hostile requests, without network
    """

    def test_content_type(self) -> None:
        """
        The RPC servlets only accept the content type of their protocol, which a
        browser can't send cross-site without a CORS preflight
        """
        calls: list[Any] = []
        for servlet, body, content_type in make_rpc_servlets(calls):
            for bad_type in (
                None,
                "",
                "text/plain",
                "application/x-www-form-urlencoded",
                "multipart/form-data",
            ):
                with self.subTest(servlet=type(servlet).__name__, content_type=bad_type):
                    response = FakeResponse()
                    servlet.do_POST(FakeRequest(body, bad_type), response)
                    self.assertEqual(response.code, 415)
                    self.assertEqual(calls, [])

            with self.subTest(servlet=type(servlet).__name__, content_type=content_type):
                response = FakeResponse()
                servlet.do_POST(FakeRequest(body, content_type), response)
                self.assertEqual(response.code, 200)
                self.assertEqual(len(calls), 1)
                calls.clear()

    def test_jsonclass_refused(self) -> None:
        """
        A JSON-RPC class hint must not instantiate anything
        """
        from pelix.remote.json_rpc import _JsonRpcServlet

        calls: list[Any] = []
        servlet = _JsonRpcServlet(lambda name, params: calls.append(params))
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "svc.method",
                "params": [{"__jsonclass__": ["collections.OrderedDict", [[["a", 1]]]]}],
            }
        )
        result = json.loads(servlet._marshaled_dispatch(payload, servlet._simple_dispatch))
        self.assertIn("error", result)
        self.assertEqual(calls, [])

    def test_xml_doctype(self) -> None:
        """
        The XML-RPC servlets refuse a document type declaration, which can declare entities
        """
        calls: list[Any] = []
        for servlet, body, content_type in make_rpc_servlets(calls):
            if "xml" not in content_type:
                continue

            for doctype in ("<!DOCTYPE m [<!ENTITY a 'x'>]>", "<!-- c --><!DOCTYPE m>"):
                with self.subTest(servlet=type(servlet).__name__, doctype=doctype):
                    payload = body.replace("?>", "?>" + doctype, 1).replace(
                        "<int>1</int>", "<string>&a;</string>"
                    )
                    response = FakeResponse()
                    servlet.do_POST(FakeRequest(payload, content_type), response)
                    self.assertEqual(response.code, 400)
                    self.assertEqual(calls, [])

    def test_error_details(self) -> None:
        """
        The caller gets an error ID, not the message of the exception, which only goes to the log
        """

        def fail(*_: Any) -> None:
            raise ValueError("secret detail")

        servlets = make_rpc_servlets([])
        for servlet, _, _ in servlets:
            servlet._dispatch_method = servlet._dispatch_func = fail

        broken = FakeRequest("", "application/json")
        cast(Any, broken).read_data = fail
        for servlet, request in [*((s, FakeRequest(b, t)) for s, b, t in servlets), (servlets[0][0], broken)]:
            with self.subTest(servlet=type(servlet).__name__), self.assertLogs(level="ERROR") as logs:
                response = FakeResponse()
                servlet.do_POST(request, response)
                self.assertNotIn("secret detail", str(response.content))
                self.assertIn("secret detail", "\n".join(logs.output))

    def test_refusals(self) -> None:
        """
        A refused call gets a fixed message, without the permission it lacked
        """
        for error, message in (
            (AuthenticationRequired("Not permitted: secret.permission"), "Authentication required"),
            (AccessDenied("Not permitted: secret.permission"), "Access denied"),
        ):

            def refuse(*_: Any, error: Exception = error) -> None:
                raise error

            # The RSA servlet is not covered by the remote services authorization
            for servlet, body, content_type in make_rpc_servlets([])[:3]:
                with self.subTest(servlet=type(servlet).__name__, error=type(error).__name__):
                    servlet._dispatch_method = refuse
                    response = FakeResponse()
                    servlet.do_POST(FakeRequest(body, content_type), response)
                    self.assertEqual(response.code, 200)
                    self.assertIn(message, str(response.content))
                    self.assertNotIn("secret.permission", str(response.content))


# ------------------------------------------------------------------------------


# ------------------------------------------------------------------------------


class RecordingHttpClient(StdlibHttpClient):
    """
    An HTTP client service recording its requests: a subclass of the client of the standard
    library, which the importers must use as any other client
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.headers: list[dict[str, str]] = []

    def request(self, method: str, url: str, body: Any, headers: Any, limits: Any) -> Any:
        self.requests.append((method, url))
        self.headers.append(dict(headers))
        return super().request(method, url, body, headers, limits)


class FakeHttpClient:
    """
    An HTTP client answering XML-RPC or JSON-RPC requests with "ok", or with an error status
    """

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.calls: list[tuple[str, dict[str, str]]] = []

    def request(self, method: str, url: str, body: Any, headers: Any, limits: Any) -> Any:
        from pelix.remote.transport.http_client import HttpReply

        self.calls.append((url, dict(headers)))
        if "json" in headers.get("Content-Type", ""):
            data = json.dumps({"jsonrpc": "2.0", "result": "ok", "id": json.loads(body)["id"]}).encode()
        else:
            data = xmlrpc.client.dumps(("ok",), methodresponse=True).encode()
        return HttpReply(self.status, {}, data)


class HttpClientAdaptersTest(unittest.TestCase):
    """
    Tests the transports of xmlrpc.client and jsonrpclib over an HTTP client service
    """

    @staticmethod
    def _proxy(kind: str, url: str, client: Any) -> Any:
        import jsonrpclib

        from pelix.remote import json_rpc
        from pelix.remote.transport import xmlrpc_client
        from pelix.remote.transport.commons import ClientLimits

        limits = ClientLimits(1, 1000)
        if kind == "xml":
            return xmlrpc.client.ServerProxy(
                url, transport=xmlrpc_client.make_client_transport(url, limits, {}, client)
            )
        return jsonrpclib.ServerProxy(url, transport=json_rpc.make_client_transport(url, limits, {}, client))

    def test_credentials_in_url(self) -> None:
        """
        Credentials in the URL become a Basic Authorization header, as with the standard transports
        """
        import base64

        for kind in ("xml", "json"):
            for url, auth in (
                (
                    "http://user:p%40ss@example.test:8080/RPC",
                    "Basic " + base64.b64encode(b"user:p@ss").decode(),
                ),
                ("http://example.test:8080/RPC", None),
            ):
                with self.subTest(kind=kind, url=url):
                    client = FakeHttpClient()
                    self.assertEqual(self._proxy(kind, url, client).method(), "ok")
                    called_url, headers = client.calls[0]
                    self.assertEqual(called_url, "http://example.test:8080/RPC")
                    # jsonrpclib sends its additional headers in lower case
                    lower = {name.lower(): value for name, value in headers.items()}
                    self.assertEqual(lower.get("authorization"), auth)

    def test_json_headers_stack(self) -> None:
        """
        The JSON-RPC adapter keeps the header stack of jsonrpclib: a header redefined by an
        inner push is restored when it is popped
        """
        from pelix.remote import json_rpc
        from pelix.remote.transport.commons import ClientLimits

        client = FakeHttpClient()
        url = "http://example.test/RPC"
        transport = json_rpc.make_client_transport(url, ClientLimits(1, 1000), {"X-Base": "base"}, client)
        body = json.dumps({"id": 1})
        outer, inner = {"X-Value": "outer"}, {"x-value": "inner", "Content-Type": "text/plain"}

        def sent() -> dict[str, str]:
            transport.request("example.test", "/RPC", body)
            return client.calls[-1][1]

        transport.push_headers(outer)
        transport.push_headers(inner)
        headers = sent()
        self.assertEqual((headers["x-value"], headers["x-base"]), ("inner", "base"))
        self.assertEqual(headers["Content-Type"], "application/json-rpc")
        with self.assertRaises(AssertionError):
            transport.pop_headers(outer)
        transport.pop_headers(inner)
        self.assertEqual(sent()["x-value"], "outer")
        transport.pop_headers(outer)
        self.assertNotIn("x-value", sent())

    def test_error_status(self) -> None:
        """
        A status other than 200 raises a ProtocolError, as with the standard transports
        """
        for kind in ("xml", "json"):
            with self.subTest(kind=kind), self.assertRaises(xmlrpc.client.ProtocolError) as ctx:
                self._proxy(kind, "http://example.test/RPC", FakeHttpClient(500)).method()
            self.assertEqual(ctx.exception.errcode, 500)


class FakePyodide:
    """
    Simulated ``js`` and ``pyodide.ffi`` modules, with a simulated synchronous XMLHttpRequest
    decoding its response as a browser does (XHR 3.6.6, Encoding 6.1)
    """

    def __init__(
        self, body: bytes = b"", window: bool = True, with_xhr: bool = True, status: int = 200
    ) -> None:
        import types

        fake = self

        class JsException(Exception):
            pass

        class Buffer:
            def __init__(self, data: bytes) -> None:
                self.data = data

            def to_bytes(self) -> bytes:
                return self.data

        class XMLHttpRequest:
            @classmethod
            def new(cls) -> "XMLHttpRequest":
                xhr = cls()
                fake.requests.append(xhr)
                return xhr

            def __init__(self) -> None:
                self.responseType = ""
                self.timeout = 0
                self.headers: dict[str, str] = {}
                self.status = status

            def open(self, method: str, url: str, is_async: bool) -> None:
                self.method, self.url, self.is_async = method, url, is_async

            def overrideMimeType(self, mime: str) -> None:
                self.mime = mime

            def setRequestHeader(self, name: str, value: str) -> None:
                self.headers[name] = value

            def send(self, data: Any) -> None:
                if fake.network_error:
                    raise JsException("NetworkError")
                self.sent = data

            def getAllResponseHeaders(self) -> str:
                return f"content-length: {len(body)}\r\ncontent-type: application/octet-stream\r\n"

            def getResponseHeader(self, name: str) -> str | None:
                return str(len(body)) if name.lower() == "content-length" else None

            @property
            def response(self) -> Any:
                return Buffer(body) if self.responseType == "arraybuffer" else self.responseText

            @property
            def responseText(self) -> str:
                for bom, encoding in (
                    (b"\xef\xbb\xbf", "utf-8"),
                    (b"\xfe\xff", "utf-16-be"),
                    (b"\xff\xfe", "utf-16-le"),
                ):
                    if body.startswith(bom):
                        return body[len(bom) :].decode(encoding, "replace")
                # x-user-defined: ASCII as is, the other bytes in U+F780..U+F7FF
                return "".join(chr(b) if b < 0x80 else chr(0xF700 + b) for b in body)

        self.requests: list[Any] = []
        self.network_error = False
        self.js = types.ModuleType("js")
        if with_xhr:
            self.js.XMLHttpRequest = XMLHttpRequest
        if window:
            self.js.window = object()
        ffi = types.ModuleType("pyodide.ffi")
        ffi.JsException = JsException
        ffi.to_js = lambda value: value
        self.modules = {"js": self.js, "pyodide": types.ModuleType("pyodide"), "pyodide.ffi": ffi}

    def patch(self) -> Any:
        from unittest import mock

        return mock.patch.dict("sys.modules", self.modules)


class XhrHttpClientTest(unittest.TestCase):
    """
    Tests the XMLHttpRequest client with a simulated JavaScript runtime
    """

    def test_no_xmlhttprequest(self) -> None:
        """
        Without XMLHttpRequest (Pyodide under Node.js): a clear OSError
        """
        from pelix.remote.transport.commons import ClientLimits
        from pelix.remote.transport.http_client import XhrHttpClient

        with FakePyodide(with_xhr=False).patch(), self.assertRaises(OSError) as ctx:
            XhrHttpClient().request("GET", "/x", None, {}, ClientLimits(1, None))
        self.assertIn("no XMLHttpRequest", str(ctx.exception))

    def test_bodies(self) -> None:
        """
        Bodies with and without byte order mark, in a page (text) and in a worker (arraybuffer)
        """
        from pelix.remote.transport.commons import ClientLimits
        from pelix.remote.transport.http_client import XhrHttpClient

        text = "h\u00e9llo \u20ac <xml/>"
        utf16_le = b"\xff\xfe" + text.encode("utf-16-le")
        for name, body, page_bytes in (
            ("binary", bytes(range(256)), None),
            ("ascii", b"<xml/>", None),
            ("utf-8 bom", b"\xef\xbb\xbf" + text.encode(), None),
            ("utf-8 bom, ascii", b"\xef\xbb\xbf<xml/>", None),
            ("utf-16le bom", utf16_le, None),
            # Same length as UTF-16LE: rebuilt as little endian, the same text for a decoder
            ("utf-16be bom", b"\xfe\xff" + text.encode("utf-16-be"), utf16_le),
        ):
            for window in (True, False):
                with self.subTest(body=name, page=window):
                    fake = FakePyodide(body, window)
                    with fake.patch():
                        reply = XhrHttpClient().request(
                            "POST", "/rpc", b"data", {"X-A": "b"}, ClientLimits(2, None)
                        )
                    xhr = fake.requests[0]
                    self.assertEqual(
                        (xhr.method, xhr.url, xhr.is_async, xhr.headers),
                        ("POST", "/rpc", False, {"X-A": "b"}),
                    )
                    self.assertEqual(reply.headers["content-type"], "application/octet-stream")
                    if window:
                        self.assertEqual((xhr.responseType, xhr.timeout), ("", 0))
                        self.assertEqual(reply.body, page_bytes or body)
                    else:
                        self.assertEqual((xhr.responseType, xhr.timeout), ("arraybuffer", 2000))
                        self.assertEqual(reply.body, body)

    def test_errors(self) -> None:
        """
        Size limit, network error, error status
        """
        from pelix.remote import RemoteServiceError
        from pelix.remote.transport.commons import ClientLimits
        from pelix.remote.transport.http_client import XhrHttpClient

        for window in (True, False):
            with self.subTest(page=window):
                with FakePyodide(b"x" * 11, window).patch(), self.assertRaises(RemoteServiceError):
                    XhrHttpClient().request("GET", "/x", None, {}, ClientLimits(1, 10))

                fake = FakePyodide(b"", window)
                fake.network_error = True
                with fake.patch(), self.assertRaises(OSError):
                    XhrHttpClient().request("GET", "/x", None, {}, ClientLimits(1, None))

                with FakePyodide(b"oops", window, status=500).patch():
                    reply = XhrHttpClient().request("GET", "/x", None, {}, ClientLimits(1, None))
                self.assertEqual((reply.status, reply.body), (500, b"oops"))


class HttpClientServiceTest(unittest.TestCase):
    """
    Tests the HTTP client service of the importers and of the dispatcher servlet client
    """

    def setUp(self) -> None:
        self.framework = create_framework(
            (
                "pelix.ipopo.core",
                "pelix.http.basic",
                "pelix.remote.dispatcher",
                "pelix.remote.registry",
                "pelix.remote.xml_rpc",
                "pelix.remote.json_rpc",
                "pelix.remote.transport.jabsorb_rpc",
            )
        )
        self.addCleanup(FrameworkFactory.delete_framework)
        self.framework.start()
        self.context = self.framework.get_bundle_context()
        with use_ipopo(self.context) as ipopo:
            self.http = ipopo.instantiate(
                pelix.http.FACTORY_HTTP_BASIC,
                "http-server",
                {pelix.http.HTTP_SERVICE_ADDRESS: "127.0.0.1", pelix.http.HTTP_SERVICE_PORT: 0},
            )
            self.servlet = ipopo.instantiate(
                pelix.remote.FACTORY_REGISTRY_SERVLET, "dispatcher-servlet", {security.PROP_PERMISSION: "*"}
            )
            for factory in (
                pelix.remote.FACTORY_TRANSPORT_XMLRPC_EXPORTER,
                pelix.remote.FACTORY_TRANSPORT_JSONRPC_EXPORTER,
                pelix.remote.FACTORY_TRANSPORT_JABSORBRPC_EXPORTER,
                pelix.remote.FACTORY_TRANSPORT_XMLRPC_IMPORTER,
                pelix.remote.FACTORY_TRANSPORT_JSONRPC_IMPORTER,
                pelix.remote.FACTORY_TRANSPORT_JABSORBRPC_IMPORTER,
            ):
                ipopo.instantiate(factory, factory + "-instance")

        self.context.register_service(
            SVC_SPEC,
            RemoteService(cast(Queue, queue.Queue()), threading.Event()),
            {pelix.remote.PROP_EXPORTED_INTERFACES: "*", security.PROP_PERMISSION: "*"},
        )
        dispatcher = self.context.get_service(
            cast(
                ServiceReference[Any],
                self.context.get_service_reference(pelix.remote.RemoteServiceDispatcher),
            )
        )
        self.endpoints = dispatcher.get_endpoints()

    def _import(self, config: str) -> Any:
        """
        Imports the endpoint of the given configuration, as if another framework exported it
        """
        from pelix.remote.beans import ImportEndpoint

        endpoint = next(e for e in self.endpoints if config in e.configurations)
        registry = self.context.get_service(
            cast(
                ServiceReference[Any], self.context.get_service_reference(pelix.remote.RemoteServiceRegistry)
            )
        )
        registry.add(
            ImportEndpoint(
                endpoint.uid,
                "another-framework",
                endpoint.configurations,
                endpoint.name,
                endpoint.specifications,
                endpoint.make_import_properties(),
            )
        )
        ref = self.context.get_service_reference(SVC_SPEC, f"({pelix.remote.PROP_IMPORTED}=*)")
        assert ref is not None
        return self.context.get_service(ref), ref

    def test_rpc_transports(self) -> None:
        """
        The importers send their calls through the best HTTP client service, if any
        """
        client = RecordingHttpClient()
        for config, path in (
            ("xmlrpc", "/XML-RPC"),
            ("jsonrpc", "/JSON-RPC"),
            ("jabsorb-rpc", "/JABSORB-RPC"),
        ):
            for with_service in (False, True):
                with self.subTest(config=config, service=with_service):
                    client.requests.clear()
                    registration = (
                        self.context.register_service(
                            "pelix.remote.http_client", client, {pelix.constants.SERVICE_RANKING: 100}
                        )
                        if with_service
                        else None
                    )
                    try:
                        proxy, ref = self._import(config)
                        self.assertEqual(proxy.echo("value"), "value")
                        self.context.unget_service(ref)
                        # No server given with the endpoint: the importer uses localhost
                        expected = [("POST", f"http://localhost:{self.http.get_access()[1]}{path}")]
                        self.assertEqual(client.requests, expected if with_service else [])
                    finally:
                        if registration is not None:
                            registration.unregister()
                        registry = self.context.get_service(
                            cast(
                                ServiceReference[Any],
                                self.context.get_service_reference(pelix.remote.RemoteServiceRegistry),
                            )
                        )
                        for endpoint in self.endpoints:
                            registry.remove(endpoint.uid)

    def test_make_client_transport(self) -> None:
        """
        The transports of the standard library are kept without a client or with its own one
        """
        from pelix.remote import json_rpc
        from pelix.remote.transport import http_client, xmlrpc_client

        limits = pelix.remote.transport.commons.ClientLimits(1, 1000)
        for module, legacy in (
            (xmlrpc_client, xmlrpc_client._XmlRpcTransport),
            (json_rpc, json_rpc._JsonRpcTransport),
        ):
            for client, expected in (
                (None, legacy),
                (http_client.StdlibHttpClient(), legacy),
                (RecordingHttpClient(), None),
            ):
                with self.subTest(module=module.__name__, client=type(client).__name__):
                    transport = module.make_client_transport("http://localhost:1/", limits, {}, client)
                    if expected is None:
                        self.assertNotIsInstance(transport, legacy)
                    else:
                        self.assertIs(type(transport), expected)

    def test_dispatcher_client(self) -> None:
        """
        The client of the dispatcher servlet uses the best HTTP client service, if any
        """
        client = RecordingHttpClient()
        self.context.register_service("pelix.remote.http_client", client, {})
        port = self.http.get_access()[1]
        endpoint = self.servlet.grab_endpoint("127.0.0.1", port, "/pelix-dispatcher", self.endpoints[0].uid)
        self.assertIsNotNone(endpoint)
        self.assertEqual(
            client.requests,
            [("GET", f"http://127.0.0.1:{port}/pelix-dispatcher/endpoint/{self.endpoints[0].uid}")],
        )

    def test_stdlib_client(self) -> None:
        """
        The client of the standard library: status, lower case headers, size limit
        """
        from pelix.remote import RemoteServiceError
        from pelix.remote.transport.commons import ClientLimits
        from pelix.remote.transport.http_client import StdlibHttpClient

        url = f"http://127.0.0.1:{self.http.get_access()[1]}/pelix-dispatcher/endpoints"
        reply = StdlibHttpClient().request("GET", url, None, {}, ClientLimits(5, None))
        self.assertEqual(reply.status, 200)
        self.assertIn("content-type", reply.headers)
        self.assertEqual(json.loads(reply.body)[0]["uid"] in {e.uid for e in self.endpoints}, True)
        with self.assertRaises(RemoteServiceError):
            StdlibHttpClient().request("GET", url, None, {}, ClientLimits(5, 10))

    def test_default_client(self) -> None:
        """
        The default client depends on the platform
        """
        from unittest import mock

        from pelix.remote.transport import http_client

        for platform, expected in (
            ("linux", http_client.StdlibHttpClient),
            ("emscripten", http_client.XhrHttpClient),
        ):
            with (
                self.subTest(platform=platform),
                mock.patch.object(http_client, "_DEFAULT_CLIENT", None),
                mock.patch.object(http_client.sys, "platform", platform),
            ):
                self.assertIsInstance(http_client.default_http_client(), expected)


if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
