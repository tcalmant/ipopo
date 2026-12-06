#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix remote services: the HTTP client of the importers, replaceable by a service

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

import http.client
import io
import re
import sys
import xmlrpc.client as xmlrpclib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from pelix.constants import Specification
from pelix.remote import RemoteServiceError
from pelix.remote.transport.commons import ClientLimits, read_response

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "SERVICE_HTTP_CLIENT",
    "ClientGetter",
    "HttpClient",
    "HttpClientTransport",
    "HttpClientUser",
    "HttpReply",
    "StdlibHttpClient",
    "XhrHttpClient",
    "default_http_client",
    "make_url",
    "split_credentials",
]

SERVICE_HTTP_CLIENT = "pelix.remote.http_client"
""" Specification of the HTTP client of the remote services importers """

# ------------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpReply:
    """
    The response to an HTTP request
    """

    status: int
    """ HTTP status code """

    headers: Mapping[str, str]
    """ Response headers, with lower case names """

    body: bytes
    """ Response body, at most ``limits.max_size`` bytes """


@Specification(SERVICE_HTTP_CLIENT)
class HttpClient(Protocol):
    """
    The HTTP client used by the importers of the remote services (XML-RPC, JSON-RPC,
    Jabsorb, RSA XML-RPC) and by the client of the dispatcher servlet. The service
    with the best ranking is used; without any, the default client of the platform
    (see :func:`default_http_client`).
    """

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: Mapping[str, str],
        limits: ClientLimits,
    ) -> HttpReply:
        """
        Sends a request and waits for its response

        :param method: HTTP method ("GET" or "POST")
        :param url: Absolute URL, or URL relative to the page under Pyodide
        :param body: Request body, None for none
        :param headers: Request headers
        :param limits: Timeout and maximum size of the response
        :return: The response, whatever its status
        :raise OSError: Connection or transport error
        :raise RemoteServiceError: Response bigger than ``limits.max_size``
        """
        ...


class StdlibHttpClient(HttpClient):
    """
    The client of the standard library (``http.client``), the default one where
    sockets are available. The RPC transports keep their own code path with it,
    unchanged: the ``make_client_transport()`` functions don't wrap this client.
    """

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: Mapping[str, str],
        limits: ClientLimits,
    ) -> HttpReply:
        parts = urlsplit(url)
        connection_class = (
            http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        )
        conn = connection_class(parts.hostname or "localhost", parts.port, timeout=limits.timeout)
        try:
            path = parts.path or "/"
            conn.request(method, f"{path}?{parts.query}" if parts.query else path, body, dict(headers))
            response = conn.getresponse()
            data = read_response(response, limits.max_size)
            return HttpReply(response.status, {k.lower(): v for k, v in response.getheaders()}, data)
        finally:
            conn.close()


class XhrHttpClient(HttpClient):
    """
    A synchronous ``XMLHttpRequest``, the default client under Pyodide: the proxies of
    the imported services keep their synchronous signature.

    From the WHATWG XMLHttpRequest standard (https://xhr.spec.whatwg.org/): in a page
    (a ``Window``), a synchronous request can set neither a timeout nor a response type
    (``InvalidAccessError``, sections 3.5.1, 3.5.3 and 3.6.8), and "synchronous
    XMLHttpRequest outside of workers is in the process of being removed from the web
    platform" (3.5.1); in a worker, both are allowed. A network error is thrown by
    ``send()`` (3.5.6). The response is downloaded completely before its size can be checked.

    In a worker, the body is read as an ``arraybuffer``. In a page, it is read as text,
    with ``overrideMimeType()`` (allowed, 3.6.7) setting the ``x-user-defined`` charset,
    which maps each byte to one character. Unless the body starts with a byte order mark:
    the text is decoded with "decode" (XHR 3.6.6), which follows the BOM rather than the
    charset, and drops it (Encoding Standard, 6.1). The bytes are then rebuilt from the
    text and the BOM: a decoder gives back the same text, but bytes which were invalid in
    that encoding are lost, and between UTF-16LE and UTF-16BE, which give bodies of the same
    length, the original order can't be known (little endian is used).
    """

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: Mapping[str, str],
        limits: ClientLimits,
    ) -> HttpReply:
        import js  # ty: ignore[import-not-found]
        from pyodide.ffi import JsException, to_js  # ty: ignore[import-not-found]

        xhr_class = getattr(js, "XMLHttpRequest", None)
        if xhr_class is None:
            # Pyodide under Node.js has no XMLHttpRequest
            raise OSError(
                f"{method} {url}: no XMLHttpRequest in this JavaScript runtime: register an HttpClient service"
            )

        xhr = xhr_class.new()
        xhr.open(method, url, False)
        in_worker = getattr(js, "window", None) is None
        if in_worker:
            # Only a worker accepts a timeout and a response type on a synchronous request
            if limits.timeout:
                xhr.timeout = int(limits.timeout * 1000)
            xhr.responseType = "arraybuffer"
        else:
            xhr.overrideMimeType("text/plain; charset=x-user-defined")
        for name, value in headers.items():
            # The browser ignores the headers it sets itself (Host, Content-Length...)
            xhr.setRequestHeader(name, value)
        try:
            xhr.send(None if body is None else to_js(body))
        except JsException as ex:
            raise OSError(f"{method} {url}: {ex}") from ex

        reply_headers = {}
        for line in str(xhr.getAllResponseHeaders()).split("\r\n"):
            name, sep, value = line.partition(":")
            if sep:
                reply_headers[name.strip().lower()] = value.strip()

        if in_worker:
            data = xhr.response.to_bytes() if xhr.response is not None else b""
        else:
            data = _user_defined_bytes(str(xhr.responseText), reply_headers.get("content-length"))
        if limits.max_size is not None and len(data) > limits.max_size:
            raise RemoteServiceError(f"Response bigger than {limits.max_size} bytes")
        return HttpReply(int(xhr.status), reply_headers, data)


# Characters of a text decoded as x-user-defined: ASCII, and U+F780..U+F7FF for 0x80..0xFF
_NOT_USER_DEFINED = re.compile("[^\x00-\x7f\uf780-\uf7ff]")

# Byte order marks and their encodings (Encoding Standard, "BOM sniff"), in the order used
# to rebuild a body whose length doesn't tell its encoding
_BOMS = ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))


def _user_defined_bytes(text: str, content_length: str | None) -> bytes:
    """
    Gives back the bytes of a body read as x-user-defined text (see :class:`XhrHttpClient`)

    :param text: The response text
    :param content_length: The Content-Length header of the response, if any
    :return: The body
    """
    length = int(content_length) if content_length is not None and content_length.isdigit() else None
    raw = None
    if _NOT_USER_DEFINED.search(text) is None:
        # Each byte is the low half of a UTF-16 unit
        raw = text.encode("utf-16-le")[::2]
        if length is None or len(raw) == length:
            return raw

    # Decoded with the encoding of a byte order mark, which was dropped (an ASCII text can
    # come from both: only the length tells)
    candidates = [bom + text.encode(encoding, "surrogatepass") for bom, encoding in _BOMS]
    for candidate in candidates:
        if len(candidate) == length:
            return candidate
    return raw if raw is not None else candidates[0]


_DEFAULT_CLIENT: HttpClient | None = None


def default_http_client() -> HttpClient:
    """
    The client used when no :class:`HttpClient` service is registered:
    :class:`XhrHttpClient` under Emscripten (Pyodide), :class:`StdlibHttpClient` elsewhere
    """
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = XhrHttpClient() if sys.platform == "emscripten" else StdlibHttpClient()
    return _DEFAULT_CLIENT


class HttpClientUser:
    """
    Mixin of the components injecting the HTTP client service with
    ``@RequiresBest("_http_client", HttpClient, optional=True)``
    """

    _http_client: HttpClient | None = None

    def _get_http_client(self) -> HttpClient:
        """
        :return: The injected client, or the default one of the platform
        """
        return self._http_client or default_http_client()


def split_credentials(host: str) -> tuple[str, dict[str, str]]:
    """
    Turns the credentials of the host part of a URL (``user:password@host``) into a Basic
    ``Authorization`` header, as the transports of ``xmlrpc.client`` and ``jsonrpclib`` always
    did (``xmlrpc.client.Transport.get_host_info()``, client.py:1197-1215 in CPython 3.14)

    :param host: The host part of a URL, with or without credentials
    :return: The host without the credentials, and the headers to add
    """
    stripped, extra_headers, _ = xmlrpclib.Transport().get_host_info(host)
    return stripped, dict(extra_headers)


def make_url(host: str, port: int, path: str, scheme: str = "http") -> str:
    """
    Builds the URL of a path on a server, IPv6 addresses included
    """
    return f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}{path}"


# ------------------------------------------------------------------------------


class HttpClientTransport(xmlrpclib.Transport):
    """
    A transport of ``xmlrpc.client`` sending its requests through an :class:`HttpClient`
    """

    def __init__(
        self, url: str, client: HttpClient, limits: ClientLimits, headers: Mapping[str, str] | None = None
    ) -> None:
        super().__init__()
        self._scheme = urlsplit(url).scheme or "http"
        self._client = client
        self._limits = limits
        self._pelix_headers = dict(headers or {})

    def request(self, host: Any, handler: str, request_body: Any, verbose: bool = False) -> Any:
        self.verbose = verbose
        host, auth_headers = split_credentials(host)
        url = f"{self._scheme}://{host}{handler}"
        body = request_body.encode("utf-8") if isinstance(request_body, str) else request_body
        headers = {"Content-Type": "text/xml", **auth_headers, **self._pelix_headers}
        reply = self._client.request("POST", url, body, headers, self._limits)
        if reply.status != 200:
            raise xmlrpclib.ProtocolError(url, reply.status, f"HTTP {reply.status}", dict(reply.headers))
        return self.parse_response(io.BytesIO(reply.body))  # ty: ignore[invalid-argument-type]


ClientGetter = Callable[[], HttpClient]
""" Gives the client to use at the time of a call: the best service, or the default one """
