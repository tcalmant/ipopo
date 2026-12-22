#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the static files servlet of the HTTP services

:author: Thomas Calmant
"""

import email.utils
import http.client as httplib
import importlib.util
import os
import pathlib
import shutil
import socket
import ssl
import tempfile
import threading
import time
import unittest
import unittest.mock
import zlib
from email.message import Message
from typing import Any, ClassVar

from pelix import http
from pelix.framework import Framework, FrameworkFactory
from pelix.http import static
from pelix.http.static import StaticFilesServlet
from pelix.ipopo.constants import IPopoService
from tests.http.gen_cert import make_certs
from tests.http.utils import DEFAULT_HOST, get_tmp_dir, install_ipopo

# ------------------------------------------------------------------------------

SERVER_NAME = "static-test-server"
STATIC_NAME = "static-test-files"
HAS_AIOHTTP = importlib.util.find_spec("aiohttp") is not None
STYLE = b"p { color: red; }"
# Spans several blocks, with a partial one at the end
BIG = os.urandom(200 * 1024 + 7)

# ------------------------------------------------------------------------------


class StaticFilesServletTest(unittest.TestCase):
    """
    Tests of the servlet without a server
    """

    def test_root_must_be_a_folder(self) -> None:
        """
        A missing folder or a file is refused
        """
        with tempfile.TemporaryDirectory() as tmp:
            some_file = pathlib.Path(tmp) / "file.txt"
            some_file.write_text("content")
            for root in (pathlib.Path(tmp) / "missing", some_file):
                with self.subTest(root=root), self.assertRaises(ValueError):
                    StaticFilesServlet(root)

    def test_invalid_configuration(self) -> None:
        """
        Index names which are not a public file name and links leading out of
        a folder whose links are not followed are refused
        """
        with tempfile.TemporaryDirectory() as tmp:
            cases: list[dict[str, Any]] = [
                {"index": ".index.html"},
                {"index": "sub/index.html"},
                {"links_outside": True},
                {"precompressed": ["deflate"]},
            ]
            for kwargs in cases:
                with self.subTest(**kwargs), self.assertRaises(ValueError):
                    StaticFilesServlet(tmp, **kwargs)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "No FIFO on this platform")
    def test_fifo_not_opened(self) -> None:
        """
        A FIFO is refused without being opened: it would unblock the process
        waiting to write in it
        """
        cases = [(False, True), (True, True), (False, False)] if static._WALK_WITH_FD else [(False, False)]
        for follow_links, walk in cases:
            with (
                self.subTest(follow_links=follow_links, walk=walk),
                tempfile.TemporaryDirectory() as tmp,
                unittest.mock.patch.object(static, "_WALK_WITH_FD", walk),
            ):
                fifo = pathlib.Path(tmp, "pipe")
                os.mkfifo(fifo)
                opened = threading.Event()

                def write(fifo: pathlib.Path = fifo, opened: threading.Event = opened) -> None:
                    # A local process, blocked until a reader opens the FIFO
                    os.close(os.open(fifo, os.O_WRONLY))
                    opened.set()

                writer = threading.Thread(target=write)
                writer.start()
                try:
                    answer = StaticFilesServlet(tmp, follow_links=follow_links)._resolve(
                        "/pipe", "/pipe", lambda _: None, True
                    )
                    self.assertEqual(answer.code, 404)
                    self.assertFalse(opened.wait(0.3))
                finally:
                    # Release the writer
                    os.close(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK))
                    writer.join(5)

    @unittest.skipUnless(static._WALK_WITH_FD, "Needs to open files relatively to a folder")
    def test_link_swapped_after_resolution(self) -> None:
        """
        A folder swapped for a link between the resolution of a followed path
        and its opening is refused, as it could lead anywhere
        """
        resolve = pathlib.Path.resolve
        for links_outside in (False, True):
            with self.subTest(links_outside=links_outside), tempfile.TemporaryDirectory() as tmp:
                root, outside = pathlib.Path(tmp, "root"), pathlib.Path(tmp, "outside")
                (root / "folder").mkdir(parents=True)
                (root / "folder" / "file.txt").write_text("public")
                outside.mkdir()
                (outside / "file.txt").write_text("private")
                servlet = StaticFilesServlet(root, follow_links=True, links_outside=links_outside)

                def racing(
                    path: pathlib.Path,
                    strict: bool = False,
                    root: pathlib.Path = root,
                    outside: pathlib.Path = outside,
                ) -> pathlib.Path:
                    resolved = resolve(path, strict)
                    if resolved.name == "file.txt" and not (root / "folder").is_symlink():
                        # A local process swaps the folder right after the resolution
                        (root / "folder").rename(root / "old")
                        (root / "folder").symlink_to(outside)
                    return resolved

                with unittest.mock.patch.object(pathlib.Path, "resolve", racing):
                    answer = servlet._resolve("/folder/file.txt", "/folder/file.txt", lambda _: None, True)
                self.assertEqual(answer.code, 404)
                if answer.file is not None:
                    answer.file.close()


class _StaticServerTests:
    """
    Static files tests against a live HTTP service, run for each kind of server
    """

    http_bundle = "pelix.http.basic"
    http_factory = http.FACTORY_HTTP_BASIC
    # The files are sent with socket.sendfile()
    uses_sendfile = True
    # Property of the servlet path: it chooses the synchronous or asynchronous servlet
    path_property = http.HTTP_SERVLET_PATH
    server_properties: ClassVar[dict[str, Any]] = {}

    framework: Framework
    ipopo: IPopoService
    port: int
    root: pathlib.Path
    outside: pathlib.Path
    has_links: bool

    # Provided by unittest.TestCase
    assertEqual: Any
    assertIn: Any
    assertIsNone: Any
    assertIsNotNone: Any
    assertNotEqual: Any
    assertNotIn: Any
    assertTrue: Any
    skipTest: Any
    subTest: Any

    def setUp(self) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="pelix-static-"))
        self.outside = pathlib.Path(tempfile.mkdtemp(prefix="pelix-static-outside-"))
        (self.root / "index.html").write_text("<p>index</p>", encoding="utf-8")
        (self.root / "style.css").write_bytes(STYLE)
        (self.root / "style.css.gz").write_bytes(zlib.compress(STYLE))
        (self.root / "big.bin").write_bytes(BIG)
        (self.root / "empty.txt").write_bytes(b"")
        (self.root / "data.unknownext").write_bytes(b"\x00\x01\x02")
        (self.root / ".secret").write_text("hidden", encoding="utf-8")
        (self.root / "empty").mkdir()
        (self.root / "noindex").mkdir()
        (self.root / "noindex" / "file.txt").write_bytes(b"no index")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "index.html").write_text("<p>sub</p>", encoding="utf-8")
        (self.outside / "private.txt").write_text("private", encoding="utf-8")
        (self.root / "leak").mkdir()
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("hidden", encoding="utf-8")
        (self.root / "a b été").mkdir()
        try:
            os.symlink(self.outside / "private.txt", self.root / "escape.txt")
            os.symlink(self.outside / "private.txt", self.root / "leak" / "index.html")
            os.symlink(self.root / ".git" / "config", self.root / "public.txt")
            os.symlink(self.root / ".git", self.root / "gitdir")
            os.symlink(self.root / "loop", self.root / "loop")
            os.symlink(self.root / "style.css", self.root / "alias.css")
            os.symlink(self.root / "sub", self.root / "linkdir")
            self.has_links = True
        except OSError:
            # Windows without the privilege to create symbolic links
            self.has_links = False

        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.ipopo = install_ipopo(self.framework)
        self.framework.install_bundle(self.http_bundle).start()
        self.framework.install_bundle("pelix.http.static").start()
        svc = self.ipopo.instantiate(
            self.http_factory,
            SERVER_NAME,
            {http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST, http.HTTP_SERVICE_PORT: 0, **self.server_properties},
        )
        self.port = svc.get_access()[1]

    def tearDown(self) -> None:
        FrameworkFactory.delete_framework()
        shutil.rmtree(self.root)
        shutil.rmtree(self.outside)

    def serve(self, **properties: Any) -> None:
        """
        Instantiates the static files component on /static
        """
        self.ipopo.instantiate(
            http.FACTORY_HTTP_STATIC,
            STATIC_NAME,
            {self.path_property: "/static", http.HTTP_STATIC_ROOT: str(self.root), **properties},
        )

    def connect(self) -> httplib.HTTPConnection:
        """
        Prepares a connection to the server
        """
        return httplib.HTTPConnection(DEFAULT_HOST, self.port)

    def request(
        self, uri: str, method: str = "GET", headers: dict[str, str] | None = None
    ) -> tuple[int, Message, bytes]:
        """
        Sends a request and returns the status, headers and body of the answer
        """
        conn = self.connect()
        try:
            conn.request(method, uri, None, headers or {})
            response = conn.getresponse()
            return response.status, response.msg, response.read()
        finally:
            conn.close()

    def test_served_files(self) -> None:
        """
        Status, type and content of the served files
        """
        self.serve()
        cases = [
            ("/static/index.html", 200, "text/html; charset=utf-8", b"<p>index</p>"),
            ("/static/", 200, "text/html; charset=utf-8", b"<p>index</p>"),
            ("/static/style.css", 200, "text/css; charset=utf-8", STYLE),
            ("/static/data.unknownext", 200, "application/octet-stream", b"\x00\x01\x02"),
            ("/static/sub/", 200, "text/html; charset=utf-8", b"<p>sub</p>"),
            ("/static/big.bin", 200, "application/octet-stream", BIG),
            ("/static/empty.txt", 200, "text/plain; charset=utf-8", b""),
            ("/static/missing.txt", 404, None, None),
            ("/static/.secret", 404, None, None),
            ("/static/escape.txt", 404, None, None),
            ("/static/empty/", 404, None, None),
            # The files of a folder without index are still served
            ("/static/noindex/", 404, None, None),
            ("/static/noindex/file.txt", 200, "text/plain; charset=utf-8", b"no index"),
            ("/static/leak/", 404, None, None),
            ("/static/.git/config", 404, None, None),
            ("/static/public.txt", 404, None, None),
            ("/static/gitdir/config", 404, None, None),
            ("/static/loop", 404, None, None),
            ("/static/alias.css", 404, None, None),
            ("/static/linkdir/", 404, None, None),
            ("/static/style.css/", 404, None, None),
        ]
        for uri, status, mime_type, content in cases:
            with self.subTest(uri=uri):
                code, headers, body = self.request(uri)
                self.assertEqual(code, status)
                if mime_type is not None:
                    self.assertEqual(headers["Content-Type"], mime_type)
                    self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(body, content)

    def test_folder_redirect(self) -> None:
        """
        A folder without its trailing slash is redirected, so that relative links work
        """
        self.serve()
        cases = [
            ("/static/sub", "/static/sub/"),
            ("/static", "/static/"),
            ("/static/a%20b%20%C3%A9t%C3%A9", "/static/a%20b%20%C3%A9t%C3%A9/"),
        ]
        for uri, location in cases:
            with self.subTest(uri=uri):
                code, headers, _ = self.request(uri)
                self.assertEqual(code, 301)
                self.assertEqual(headers["Location"], location)

    def test_no_index(self) -> None:
        """
        An empty index refuses the requests on folders, without telling they exist
        """
        self.serve(**{http.HTTP_STATIC_INDEX: ""})
        for uri in ("/static/", "/static", "/static/sub", "/static/missing"):
            with self.subTest(uri=uri):
                self.assertEqual(self.request(uri)[0], 404)
        self.assertEqual(self.request("/static/index.html")[0], 200)

    def test_head(self) -> None:
        """
        HEAD sends the headers of GET, without the content
        """
        self.serve()
        for range_header in ({}, {"Range": "bytes=0-1"}):
            with self.subTest(range=range_header):
                # Range is only defined for GET
                code, headers, body = self.request("/static/style.css", "HEAD", range_header)
                self.assertEqual(code, 200)
                self.assertEqual(headers["Content-Length"], str(len(STYLE)))
                self.assertEqual(headers["Accept-Ranges"], "bytes")
                self.assertEqual(body, b"")

    def test_content_encoding(self) -> None:
        """
        A compressed file is sent with the type of its content and its encoding
        """
        self.serve()
        code, headers, body = self.request("/static/style.css.gz")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(zlib.decompress(body), STYLE)

    def test_types(self) -> None:
        """
        Charset of the text files, types files and types table
        """
        mime_types = self.outside / "mime.types"
        mime_types.write_text("# Comment\napplication/x-custom unknownext\n", encoding="utf-8")
        cases: list[tuple[dict[str, Any], str, str]] = [
            ({http.HTTP_STATIC_CHARSET: "iso-8859-1"}, "style.css", "text/css; charset=iso-8859-1"),
            ({http.HTTP_STATIC_CHARSET: ""}, "style.css", "text/css"),
            ({http.HTTP_STATIC_MIME_TYPES: str(mime_types)}, "data.unknownext", "application/x-custom"),
            ({http.HTTP_STATIC_MIME_TYPES: [str(mime_types)]}, "data.unknownext", "application/x-custom"),
            ({http.HTTP_STATIC_TYPES: {"unknownext": "image/x-a"}}, "data.unknownext", "image/x-a"),
            ({http.HTTP_STATIC_TYPES: {".css": "text/x-b"}}, "style.css", "text/x-b; charset=utf-8"),
        ]
        for properties, name, mime_type in cases:
            with self.subTest(properties=properties):
                self.serve(**properties)
                try:
                    code, headers, _ = self.request(f"/static/{name}")
                    self.assertEqual(code, 200)
                    self.assertEqual(headers["Content-Type"], mime_type)
                finally:
                    self.ipopo.kill(STATIC_NAME)

    def test_range(self) -> None:
        """
        A single range is sent with a 206 code, others ranges are ignored
        """
        self.serve()
        size = len(STYLE)
        cases = [
            ("bytes=0-0", 206, f"bytes 0-0/{size}", STYLE[:1]),
            ("bytes=2-", 206, f"bytes 2-{size - 1}/{size}", STYLE[2:]),
            ("bytes=-3", 206, f"bytes {size - 3}-{size - 1}/{size}", STYLE[-3:]),
            ("bytes=-100", 206, f"bytes 0-{size - 1}/{size}", STYLE),
            ("bytes=5-100", 206, f"bytes 5-{size - 1}/{size}", STYLE[5:]),
            ("BYTES=1-2", 206, f"bytes 1-2/{size}", STYLE[1:3]),
            (f"bytes={size}-", 416, f"bytes */{size}", b""),
            ("bytes=-0", 416, f"bytes */{size}", b""),
            ("bytes=3-1", 200, None, STYLE),
            ("bytes=0-1,3-4", 200, None, STYLE),
            ("items=0-1", 200, None, STYLE),
            ("bytes=-", 200, None, STYLE),
            ("bytes=" + "9" * 5000 + "-", 200, None, STYLE),
        ]
        for range_header, status, content_range, content in cases:
            with self.subTest(range=range_header[:20]):
                code, headers, body = self.request("/static/style.css", headers={"Range": range_header})
                self.assertEqual(code, status)
                self.assertEqual(headers["Content-Range"], content_range)
                self.assertEqual(body, content)

        # Across blocks of a big file
        code, _, body = self.request("/static/big.bin", headers={"Range": "bytes=65530-131080"})
        self.assertEqual(code, 206)
        self.assertEqual(body, BIG[65530:131081])

        # The range of an empty file could only be empty
        self.assertEqual(self.request("/static/empty.txt", headers={"Range": "bytes=-1"})[0], 200)

    def test_send_file(self) -> None:
        """
        Ranges of a file spanning several blocks, sent by the kernel where the server can
        """
        self.serve()
        size = len(BIG)
        cases = [
            (None, BIG),
            ("bytes=0-", BIG),
            ("bytes=1-", BIG[1:]),
            ("bytes=65530-131080", BIG[65530:131081]),
            ("bytes=-70000", BIG[-70000:]),
            (f"bytes={size - 1}-", BIG[-1:]),
        ]
        with unittest.mock.patch.object(
            socket.socket, "sendfile", autospec=True, side_effect=socket.socket.sendfile
        ) as sendfile:
            for range_header, content in cases:
                with self.subTest(range=range_header):
                    code, headers, body = self.request(
                        "/static/big.bin", headers={"Range": range_header} if range_header else None
                    )
                    self.assertEqual(code, 206 if range_header else 200)
                    self.assertEqual(int(headers["Content-Length"]), len(content))
                    self.assertEqual(body, content)
        # Windows has no os.sendfile()
        by_kernel = self.uses_sendfile and hasattr(os, "sendfile")
        self.assertEqual(sendfile.call_count, len(cases) if by_kernel else 0)

    def test_if_range(self) -> None:
        """
        If-Range only accepts the current entity tag: a date is a weak validator
        """
        self.serve()
        _, headers, _ = self.request("/static/style.css")
        cases = [
            (headers["ETag"], 206),
            ('"other"', 200),
            ("W/" + headers["ETag"], 200),
            (headers["Last-Modified"], 200),
        ]
        for if_range, status in cases:
            with self.subTest(if_range=if_range):
                code, _, _ = self.request(
                    "/static/style.css", headers={"Range": "bytes=0-1", "If-Range": if_range}
                )
                self.assertEqual(code, status)

    def test_preconditions(self) -> None:
        """
        Conditional requests, evaluated in the order of RFC 9110
        """
        self.serve()
        _, headers, _ = self.request("/static/style.css")
        etag = headers["ETag"]
        last_modified = headers["Last-Modified"]
        older = email.utils.formatdate(0, usegmt=True)
        cases: list[tuple[dict[str, str], int]] = [
            ({"If-None-Match": etag}, 304),
            ({"If-None-Match": f'"a", W/{etag}'}, 304),
            ({"If-None-Match": "*"}, 304),
            ({"If-None-Match": '"other"'}, 200),
            # If-Modified-Since is ignored along If-None-Match
            ({"If-None-Match": '"other"', "If-Modified-Since": last_modified}, 200),
            ({"If-Match": etag}, 200),
            ({"If-Match": "*"}, 200),
            ({"If-Match": '"other"'}, 412),
            # If-Match uses the strong comparison
            ({"If-Match": f"W/{etag}"}, 412),
            ({"If-Unmodified-Since": older}, 412),
            ({"If-Unmodified-Since": last_modified}, 200),
            # If-Unmodified-Since is ignored along If-Match
            ({"If-Match": etag, "If-Unmodified-Since": older}, 200),
            # A failed precondition wins over the range
            ({"If-None-Match": etag, "Range": "bytes=0-1"}, 304),
        ]
        for request_headers, status in cases:
            with self.subTest(headers=request_headers):
                self.assertEqual(self.request("/static/style.css", headers=request_headers)[0], status)

    def test_changed_file(self) -> None:
        """
        The entity tag changes with the file, even within the same second
        """
        self.serve()
        _, headers, _ = self.request("/static/style.css")
        stats = (self.root / "style.css").stat()
        os.utime(self.root / "style.css", ns=(stats.st_atime_ns, stats.st_mtime_ns + 1000))
        _, new_headers, _ = self.request("/static/style.css")
        self.assertNotEqual(headers["ETag"], new_headers["ETag"])
        self.assertEqual(
            self.request("/static/style.css", headers={"If-None-Match": headers["ETag"]})[0], 200
        )

    def test_follow_links(self) -> None:
        """
        Followed links stay in the folder, unless allowed to lead out of it
        """
        if not self.has_links:
            self.skipTest("Symbolic links can't be created")

        cases: list[tuple[dict[str, Any], str, int]] = []
        follow = {http.HTTP_STATIC_FOLLOW_LINKS: True}
        outside = {**follow, http.HTTP_STATIC_LINKS_OUTSIDE: True}
        for properties in (follow, outside):
            cases.extend(
                [
                    (properties, "/static/alias.css", 200),
                    (properties, "/static/linkdir/", 200),
                    (properties, "/static/public.txt", 404),
                    (properties, "/static/gitdir/config", 404),
                    (properties, "/static/loop", 404),
                ]
            )
        cases.extend(
            [
                (follow, "/static/escape.txt", 404),
                (follow, "/static/leak/", 404),
                (outside, "/static/escape.txt", 200),
                (outside, "/static/leak/", 200),
                # Links leading out require the links to be followed
                ({http.HTTP_STATIC_LINKS_OUTSIDE: True}, "/static/index.html", 404),
            ]
        )
        for properties, uri, status in cases:
            with self.subTest(properties=properties, uri=uri):
                self.serve(**properties)
                try:
                    self.assertEqual(self.request(uri)[0], status)
                finally:
                    self.ipopo.kill(STATIC_NAME)

    def test_if_modified_since(self) -> None:
        """
        A conditional request is answered with 304 until the file changes
        """
        self.serve()
        _, headers, _ = self.request("/static/style.css")
        last_modified = headers["Last-Modified"]
        older = email.utils.formatdate(0, usegmt=True)
        cases = [
            (last_modified, 304),
            (older, 200),
            ("not a date", 200),
        ]
        for since, status in cases:
            with self.subTest(since=since):
                self.assertEqual(
                    self.request("/static/style.css", headers={"If-Modified-Since": since})[0], status
                )

    @unittest.skipUnless(hasattr(time, "tzset"), "Time zones can't be changed")
    def test_if_modified_since_asctime(self) -> None:
        """
        A date in the obsolete asctime format is in GMT, whatever the local time zone
        """
        self.serve()
        now = time.time()
        os.utime(self.root / "style.css", (now - 3600, now - 3600))
        since = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(now - 7200))
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        try:
            self.assertEqual(self.request("/static/style.css", headers={"If-Modified-Since": since})[0], 200)
        finally:
            if old_tz is None:
                del os.environ["TZ"]
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_extra_headers(self) -> None:
        """
        Configured headers are added to the served files
        """
        self.serve(**{http.HTTP_STATIC_HEADERS: {"Content-Security-Policy": "sandbox"}})
        _, headers, _ = self.request("/static/style.css")
        self.assertEqual(headers["Content-Security-Policy"], "sandbox")

        # Also on a 304, which holds no other representation metadata (RFC 9110, 15.4.5)
        code, headers, _ = self.request("/static/style.css", headers={"If-None-Match": headers["ETag"]})
        self.assertEqual(code, 304)
        self.assertEqual(headers["Content-Security-Policy"], "sandbox")
        self.assertIsNotNone(headers["ETag"])
        self.assertIsNotNone(headers["Last-Modified"])
        self.assertIsNone(headers["Content-Type"])

    def test_precompressed(self) -> None:
        """
        The precompressed variant of a file is sent when the client accepts it
        and it is not older than the file
        """
        (self.root / "style.css.br").write_bytes(b"brotli")
        (self.root / "sub" / "index.html.gz").write_bytes(b"gzip index")
        (self.root / "big.bin.gz").write_bytes(b"stale")
        # Variant of a compressed file: never sent
        (self.root / "style.css.gz.br").write_bytes(b"twice")
        old = time.time() - 3600
        os.utime(self.root / "big.bin.gz", (old, old))
        self.serve(**{http.HTTP_STATIC_PRECOMPRESSED: ["br", "gzip"]})

        for uri, accept, coding, body in (
            ("/static/style.css", "gzip, br", "br", b"brotli"),
            ("/static/style.css", "gzip, br;q=0.5", "gzip", zlib.compress(STYLE)),
            ("/static/style.css", "*", "br", b"brotli"),
            ("/static/style.css", "br;q=0, *", "gzip", zlib.compress(STYLE)),
            ("/static/style.css", "x-gzip", "gzip", zlib.compress(STYLE)),
            ("/static/style.css.gz", "br", "gzip", zlib.compress(STYLE)),
            ("/static/style.css", "deflate", None, STYLE),
            ("/static/style.css", "", None, STYLE),
            ("/static/sub/", "gzip", "gzip", b"gzip index"),
            # Stale variant
            ("/static/big.bin", "gzip", None, BIG),
            # No variant
            ("/static/index.html", "gzip, br", None, b"<p>index</p>"),
        ):
            with self.subTest(uri=uri, accept=accept):
                code, headers, content = self.request(uri, headers={"Accept-Encoding": accept})
                self.assertEqual(code, 200)
                self.assertEqual(headers["Content-Encoding"], coding)
                self.assertEqual(headers["Vary"], "Accept-Encoding")
                self.assertEqual(content, body)

        # One entity tag per representation, even with the same time and size,
        # and the Vary header on a 304 answer
        (self.root / "style.css.br").write_bytes(bytes(len(STYLE)))
        info = (self.root / "style.css").stat()
        os.utime(self.root / "style.css.br", ns=(info.st_atime_ns, info.st_mtime_ns))
        _, plain, _ = self.request("/static/style.css")
        _, compressed, _ = self.request("/static/style.css", headers={"Accept-Encoding": "br"})
        self.assertNotEqual(plain["ETag"], compressed["ETag"])
        self.assertEqual(compressed["Content-Type"], "text/css; charset=utf-8")
        code, headers, _ = self.request(
            "/static/style.css", headers={"Accept-Encoding": "br", "If-None-Match": compressed["ETag"]}
        )
        self.assertEqual(code, 304)
        self.assertEqual(headers["Vary"], "Accept-Encoding")

    def test_missing_root(self) -> None:
        """
        The component is not valid without a root folder
        """
        self.ipopo.instantiate(http.FACTORY_HTTP_STATIC, STATIC_NAME, {self.path_property: "/static"})
        self.assertEqual(self.request("/static/index.html")[0], 404)


class BasicStaticTest(_StaticServerTests, unittest.TestCase):
    """
    Static files on the basic HTTP service
    """


class CopiedFileStaticTest(_StaticServerTests, unittest.TestCase):
    """
    Static files copied by blocks, as on Windows which has no os.sendfile()
    """

    uses_sendfile = False

    def setUp(self) -> None:
        patcher = unittest.mock.patch("pelix.http.basic._HAS_SENDFILE", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()


class CheckedPathStaticTest(_StaticServerTests, unittest.TestCase):
    """
    Static files opened by checking their path, as on Windows which can't
    open a file relatively to a folder
    """

    def setUp(self) -> None:
        patcher = unittest.mock.patch("pelix.http.static._WALK_WITH_FD", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp not installed")
class AsyncStaticTest(_StaticServerTests, unittest.TestCase):
    """
    Static files on the async HTTP service
    """

    http_bundle = "pelix.http.basic_async"
    http_factory = http.FACTORY_HTTP_ASYNC
    # Its responses to the synchronous servlets copy the files by blocks
    uses_sendfile = False

    def test_servlet_type(self) -> None:
        """
        The component provides both servlet specifications: the async service
        runs it as an asynchronous servlet, whichever path property is used
        """
        self.serve()
        context = self.framework.get_bundle_context()
        reference = context.get_service_reference(http.HTTPService)
        assert reference is not None
        servlet = context.get_service(reference).get_servlet("/static/index.html")
        assert servlet is not None
        self.assertEqual(servlet[3], http.ServletType.ASYNC)


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp not installed")
class NativeAsyncStaticTest(AsyncStaticTest):
    """
    Static files on the async HTTP service, with the asynchronous servlet
    """

    path_property = http.HTTP_SERVLET_ASYNC_PATH


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp not installed")
class NativeAsyncTlsStaticTest(NativeAsyncStaticTest):
    """
    Static files on the async HTTPS service, with the asynchronous servlet:
    asyncio can't use sendfile over TLS and falls back to writes
    """

    @classmethod
    def setUpClass(cls) -> None:
        tmp = get_tmp_dir()
        make_certs(tmp, "password")
        cls.addClassCleanup(shutil.rmtree, tmp, True)
        cls.server_properties = {
            http.HTTPS_CERT_FILE: str(tmp / "server.crt"),
            http.HTTPS_KEY_FILE: str(tmp / "server.key"),
        }

    def connect(self) -> httplib.HTTPConnection:
        context = ssl.create_default_context(cafile=str(get_tmp_dir() / "ca.crt"))
        # The certificate doesn't name the test host
        context.check_hostname = False
        return httplib.HTTPSConnection(DEFAULT_HOST, self.port, context=context)
