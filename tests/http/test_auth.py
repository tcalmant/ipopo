#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the authentication support of the HTTP services

:author: Thomas Calmant
"""

import base64
import http.client as httplib
import importlib.util
import logging
import pathlib
import shutil
import tempfile
import threading
import time
import unittest
import urllib.parse
from email.message import Message
from typing import Any
from unittest import mock

from pelix import http
from pelix.framework import Framework, FrameworkFactory
from pelix.http import auth
from pelix.ipopo.constants import IPopoService
from pelix.security import (
    FACTORY_HTPASSWD,
    PROP_HTPASSWD_FILE,
    PROP_HTPASSWD_GROUPS,
    AuthenticationFailed,
    UsernamePassword,
    get_current_subject,
)
from pelix.security.decorators import AllowGroup
from tests.http.utils import DEFAULT_HOST, install_ipopo

# ------------------------------------------------------------------------------

# "abc", as htpasswd -s writes it
ABC_SHA1 = "{SHA}qZk+NkcGgWq6PiVxeFDCbJzQ2J0="

SERVER_NAME = "auth-test-server"

HAS_AIOHTTP = importlib.util.find_spec("aiohttp") is not None


def basic(username: str, password: str) -> dict[str, str]:
    """
    Returns the headers of a request with Basic credentials
    """
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


# ------------------------------------------------------------------------------


class BasicHttpAuthenticatorTest(unittest.TestCase):
    """
    Tests the extraction of Basic credentials, without any server
    """

    def setUp(self) -> None:
        self.authenticator = auth.BasicHttpAuthenticator()

    def test_extraction(self) -> None:
        """
        Valid credentials are extracted, whatever the case of the scheme
        """
        credentials = self.authenticator.extract_credentials(basic("alice", "p:a:ss"))
        self.assertEqual(credentials, UsernamePassword("alice", "p:a:ss"))

        headers = {"Authorization": "basic " + base64.b64encode("élodie:mot".encode()).decode()}
        credentials = self.authenticator.extract_credentials(headers)
        self.assertEqual(credentials, UsernamePassword("élodie", "mot"))

    def test_other_schemes(self) -> None:
        """
        Other schemes and missing headers are ignored
        """
        for headers in ({}, {"Authorization": ""}, {"Authorization": "Bearer abc"}):
            with self.subTest(headers=headers):
                self.assertIsNone(self.authenticator.extract_credentials(headers))

    def test_malformed(self) -> None:
        """
        Malformed credentials are refused
        """
        for token in (
            "not base64!",
            base64.b64encode(b"no-colon").decode(),
            base64.b64encode(b":pwd").decode(),
        ):
            with self.subTest(token=token), self.assertRaises(AuthenticationFailed):
                self.authenticator.extract_credentials({"Authorization": f"Basic {token}"})

    def test_challenge(self) -> None:
        """
        The realm is quoted in the challenge
        """
        self.assertEqual(
            self.authenticator.get_challenge('My "realm"'), 'Basic realm="My \\"realm\\"", charset="UTF-8"'
        )


# ------------------------------------------------------------------------------


class SyncServlet:
    """
    Synchronous servlet answering with the name of the current subject
    """

    def do_GET(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        subject = get_current_subject()
        response.send_content(200, f"{subject.name}|{subject.method}|{subject.transport}", "text/plain")

    def do_PUT(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        subject = get_current_subject()
        response.send_content(
            200, f"{subject.name}|{subject.peer_address}|{subject.client_address}", "text/plain"
        )

    @AllowGroup("ops")
    def do_POST(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        response.send_content(200, "posted", "text/plain")

    def do_PATCH(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        response.send_content(200, repr(request.get_query()), "text/plain")


class AsyncServlet:
    """
    Asynchronous servlet answering with the name of the current subject
    """

    async def do_async_GET(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        subject = get_current_subject()
        await response.send_content(200, f"{subject.name}|{subject.method}|{subject.transport}", "text/plain")

    async def do_async_PUT(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        subject = get_current_subject()
        await response.send_content(
            200, f"{subject.name}|{subject.peer_address}|{subject.client_address}", "text/plain"
        )

    @AllowGroup("ops")
    async def do_async_POST(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        await response.send_content(200, "posted", "text/plain")

    async def do_async_PATCH(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        await response.send_content(200, repr(request.get_query()), "text/plain")


class SyncSessionServlet:
    """
    Reports the subject and the session, logs in and out
    """

    @staticmethod
    def report(session: Any) -> str:
        subject = get_current_subject()
        return f"{subject.name}|{subject.method}|{subject.transport}|{session is not None}"

    @staticmethod
    def parse_form(body: bytes) -> tuple[str, str]:
        form = urllib.parse.parse_qs(body.decode())
        return form["user"][0], form["password"][0]

    def do_GET(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        response.send_content(200, self.report(request.get_session(False)), "text/plain")

    def do_PUT(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        # Starts a session without any user
        session = request.get_session(True)
        assert session is not None
        response.send_content(200, str(session.is_new()), "text/plain")

    def do_POST(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        user, password = self.parse_form(request.read_data())
        try:
            request.login(user, password)
        except AuthenticationFailed:
            response.send_content(401, "no", "text/plain")
        else:
            response.send_content(204, "", "text/plain")

    def do_DELETE(self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse):
        request.logout()
        response.send_content(204, "", "text/plain")


class AsyncSessionServlet(SyncSessionServlet):
    """
    The same, asynchronous
    """

    async def do_async_GET(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        await response.send_content(200, self.report(request.get_session(False)), "text/plain")

    async def do_async_PUT(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        session = request.get_session(True)
        assert session is not None
        await response.send_content(200, str(session.is_new()), "text/plain")

    async def do_async_POST(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        user, password = self.parse_form(await request.read_data())
        try:
            await request.login(user, password)
        except AuthenticationFailed:
            await response.send_content(401, "no", "text/plain")
        else:
            await response.send_content(204, "", "text/plain")

    async def do_async_DELETE(
        self, request: http.AbstractAsyncHTTPServletRequest, response: http.AbstractAsyncHTTPServletResponse
    ):
        request.logout()
        await response.send_content(204, "", "text/plain")


class _AuthServerTests:
    """
    Authentication tests against a live HTTP service, run for each kind of
    server and servlet
    """

    http_bundle = "pelix.http.basic"
    http_factory = http.FACTORY_HTTP_BASIC
    async_servlet = False

    framework: Framework
    ipopo: IPopoService
    port: int
    folder: pathlib.Path

    # Provided by unittest.TestCase
    addCleanup: Any
    assertEqual: Any
    assertIn: Any
    assertIsNone: Any
    assertLogs: Any
    assertRegex: Any
    assertNotEqual: Any
    assertNotIn: Any
    assertTrue: Any
    subTest: Any

    def setUp(self) -> None:
        self.folder = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        users = self.folder / ".htpasswd"
        users.write_text(f"alice:{ABC_SHA1}\nbob:{ABC_SHA1}\n")
        users.chmod(0o600)
        groups = self.folder / ".htgroup"
        groups.write_text("ops: alice\n")

        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.addCleanup(FrameworkFactory.delete_framework)
        self.ipopo = install_ipopo(self.framework)
        for bundle in (self.http_bundle, "pelix.http.auth", "pelix.security.core", "pelix.security.htpasswd"):
            self.framework.install_bundle(bundle).start()

        self.ipopo.instantiate(
            FACTORY_HTPASSWD, "htpasswd", {PROP_HTPASSWD_FILE: str(users), PROP_HTPASSWD_GROUPS: str(groups)}
        )

    def start_server(
        self,
        required: bool = False,
        with_authenticator: bool = True,
        properties: dict[str, Any] | None = None,
    ) -> None:
        """
        Starts the HTTP service and registers the test servlet on /test
        """
        if with_authenticator:
            self.ipopo.instantiate(http.FACTORY_HTTP_AUTH_BASIC, "basic-auth", {})

        svc = self.ipopo.instantiate(
            self.http_factory,
            SERVER_NAME,
            {
                http.HTTP_SERVICE_ADDRESS: DEFAULT_HOST,
                http.HTTP_SERVICE_PORT: 0,
                http.HTTP_AUTH_REQUIRED: required,
                **(properties or {}),
            },
        )
        self.port = svc.get_access()[1]
        self.register_servlet("/test")

    def register_servlet(self, path: str, properties: dict[str, Any] | None = None) -> None:
        """
        Registers a test servlet
        """
        context = self.framework.get_bundle_context()
        if self.async_servlet:
            context.register_service(
                http.HTTP_SERVLET_ASYNC,
                AsyncServlet(),
                {http.HTTP_SERVLET_ASYNC_PATH: path, **(properties or {})},
            )
        else:
            context.register_service(
                http.HTTP_SERVLET, SyncServlet(), {http.HTTP_SERVLET_PATH: path, **(properties or {})}
            )

    def request(
        self, method: str = "GET", uri: str = "/test", headers: dict[str, str] | None = None
    ) -> tuple[int, Message, str]:
        """
        Sends a request and returns the status, headers and body of the answer
        """
        conn = httplib.HTTPConnection(DEFAULT_HOST, self.port)
        try:
            conn.request(method, uri, None, headers or {})
            response = conn.getresponse()
            return response.status, response.msg, response.read().decode("utf-8")
        finally:
            conn.close()

    def register_session_servlet(self, path: str = "/s", properties: dict[str, Any] | None = None) -> None:
        """
        Registers the servlet using the sessions
        """
        context = self.framework.get_bundle_context()
        if self.async_servlet:
            context.register_service(
                http.HTTP_SERVLET_ASYNC,
                AsyncSessionServlet(),
                {http.HTTP_SERVLET_ASYNC_PATH: path, **(properties or {})},
            )
        else:
            context.register_service(
                http.HTTP_SERVLET, SyncSessionServlet(), {http.HTTP_SERVLET_PATH: path, **(properties or {})}
            )

    def start_sessions(self, **properties: Any) -> None:
        """
        Starts the HTTP service with its sessions, and the session servlet on /s
        """
        self.start_server(
            with_authenticator=False, properties={http.HTTP_SESSION_ENABLED: True, **properties}
        )
        self.register_session_servlet()

    def send(
        self,
        method: str,
        cookie: str | None = None,
        body: str | None = None,
        path: str = "/s",
        **headers: str,
    ) -> Any:
        """
        Sends a request to the session servlet

        :return: The status, the Set-Cookie headers and the body
        """
        if cookie:
            headers["Cookie"] = cookie
        conn = httplib.HTTPConnection(DEFAULT_HOST, self.port)
        try:
            conn.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
            response = conn.getresponse()
            data = response.read().decode()
            return response.status, response.msg.get_all("Set-Cookie") or [], data
        finally:
            conn.close()

    def login(
        self, user: str = "alice", password: str = "abc", cookie: str | None = None, **headers: str
    ) -> Any:
        return self.send("POST", cookie, f"user={user}&password={password}", **headers)

    @staticmethod
    def cookie_of(set_cookies: list[str]) -> str:
        return set_cookies[0].split(";")[0]

    def test_anonymous(self) -> None:
        """
        Without requirement, requests are handled as anonymous
        """
        self.start_server()

        status, headers, body = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(body, "anonymous|None|None")
        self.assertIsNone(headers["WWW-Authenticate"])

    def test_optional_credentials(self) -> None:
        """
        Credentials are checked even if they are not required
        """
        self.start_server()

        status, _, body = self.request(headers=basic("alice", "abc"))
        self.assertEqual(status, 200)
        self.assertEqual(body, "alice|basic|http")

        # Wrong credentials are refused, as the client expects to be authenticated
        with self.assertLogs("pelix.http.auth", logging.WARNING) as logs:
            status, headers, _ = self.request(headers=basic("alice", "wrong"))
        self.assertEqual(status, 401)
        # Logged as the shell does: with the client address, never the attempted name
        self.assertRegex(logs.output[0], r"Failed login from (127\.0\.0\.1|::1)$")
        self.assertIn('realm="Pelix"', headers["WWW-Authenticate"])

    def test_required(self) -> None:
        """
        Requests without valid credentials are refused when they are required
        """
        self.start_server(True, properties={http.HTTP_AUTH_REALM: "Secret"})

        for request_headers in (
            None,
            basic("alice", "wrong"),
            basic("nobody", "abc"),
            {"Authorization": "Basic !"},
        ):
            with self.subTest(headers=request_headers):
                status, headers, body = self.request(headers=request_headers)
                self.assertEqual(status, 401)
                self.assertEqual(headers["WWW-Authenticate"], 'Basic realm="Secret", charset="UTF-8"')
                self.assertNotIn("alice", body)

        status, _, body = self.request(headers=basic("alice", "abc"))
        self.assertEqual(status, 200)
        self.assertEqual(body, "alice|basic|http")

    def test_required_hides_paths(self) -> None:
        """
        An unauthenticated client can't tell which paths exist
        """
        self.start_server(True)

        status, _, _ = self.request(uri="/unknown")
        self.assertEqual(status, 401)

        status, _, _ = self.request(uri="/unknown", headers=basic("alice", "abc"))
        self.assertEqual(status, 404)

    def test_required_without_authenticator(self) -> None:
        """
        A protected resource stays protected when no authenticator is bound
        """
        with self.assertLogs(SERVER_NAME, logging.WARNING):
            self.start_server(True, False)
            status, headers, _ = self.request(headers=basic("alice", "abc"))

        self.assertEqual(status, 401)
        self.assertIsNone(headers["WWW-Authenticate"])

    def test_servlet_override(self) -> None:
        """
        A servlet can override the requirement of the HTTP service
        """
        self.start_server(True)
        self.register_servlet("/public", {http.HTTP_AUTH_REQUIRED: False})

        status, _, body = self.request(uri="/public")
        self.assertEqual(status, 200)
        self.assertEqual(body, "anonymous|None|None")

        # And the other way round
        self.ipopo.kill(SERVER_NAME)
        self.start_server(False, False)
        self.register_servlet("/private", {http.HTTP_AUTH_REQUIRED: "true", http.HTTP_AUTH_REALM: "Private"})

        status, headers, _ = self.request(uri="/private")
        self.assertEqual(status, 401)
        self.assertIn('realm="Private"', headers["WWW-Authenticate"])

        status, _, _ = self.request()
        self.assertEqual(status, 200)

    def test_servlet_guards(self) -> None:
        """
        The pelix.security decorators of the servlet methods are applied
        """
        self.start_server()

        # Anonymous: the client is asked for credentials
        status, headers, _ = self.request("POST")
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])

        # Authenticated, but not in the group
        status, headers, _ = self.request("POST", headers=basic("bob", "abc"))
        self.assertEqual(status, 403)
        self.assertIsNone(headers["WWW-Authenticate"])

        status, _, body = self.request("POST", headers=basic("alice", "abc"))
        self.assertEqual(status, 200)
        self.assertEqual(body, "posted")

    def test_throttling(self) -> None:
        """
        Repeated failures lock the account and the client address out, even for
        the right password
        """
        self.start_server(True)

        # The lockout is logged when it starts
        with self.assertLogs("pelix.security.core", logging.WARNING):
            for _ in range(5):
                status, _, _ = self.request(headers=basic("alice", "wrong"))
                self.assertEqual(status, 401)

        status, _, _ = self.request(headers=basic("alice", "abc"))
        self.assertEqual(status, 401)

        # The client address is locked too: another account is refused from it
        status, _, _ = self.request(headers=basic("bob", "abc"))
        self.assertEqual(status, 401)

    def test_no_leak_between_requests(self) -> None:
        """
        The subject of a request doesn't leak to the next one on the same connection
        """
        self.start_server()

        conn = httplib.HTTPConnection(DEFAULT_HOST, self.port)
        try:
            bodies = []
            for request_headers in (basic("alice", "abc"), {}):
                conn.request("GET", "/test", None, request_headers)
                bodies.append(conn.getresponse().read().decode("utf-8"))
        finally:
            conn.close()

        self.assertEqual(bodies, ["alice|basic|http", "anonymous|None|None"])

    def test_cors_preflight_is_not_challenged(self) -> None:
        """
        Browsers never send credentials in a preflight: it must not be refused
        """
        self.start_server(True)
        self.framework.install_bundle("pelix.http.cors").start()
        self.ipopo.instantiate(http.FACTORY_HTTP_CORS, "cors", {http.HTTP_CORS_ORIGINS: "*"})

        status, headers, _ = self.request(
            "OPTIONS", headers={"Origin": "https://app.example.com", "Access-Control-Request-Method": "GET"}
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

        # The 401 response is readable by the script
        status, headers, _ = self.request(headers={"Origin": "https://app.example.com"})
        self.assertEqual(status, 401)
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    def test_query(self) -> None:
        self.start_server()
        for uri, expected in (
            ("/test", {}),
            ("/test?a=1&a=2&b=&c=%20x%26", {"a": ["1", "2"], "b": [""], "c": [" x&"]}),
        ):
            with self.subTest(uri=uri):
                self.assertEqual(self.request("PATCH", uri, basic("alice", "abc"))[2], repr(expected))

    def test_sessions_disabled_by_default(self) -> None:
        self.start_server(with_authenticator=False)
        self.register_session_servlet()
        self.assertEqual(self.send("GET"), (200, [], "anonymous|None|None|False"))
        # Starting a session is a mistake of the servlet, not of the client
        self.assertEqual(self.login()[0], 500)

    def test_session_login(self) -> None:
        """
        Login, wrong password, session fixation, unknown cookie and logout
        """
        self.start_sessions()
        anonymous = "anonymous|None|None|False"
        self.assertEqual(self.login(password="wrong")[:2], (401, []))

        # A session started before the login is of no use after it
        status, cookies, body = self.send("PUT")
        self.assertEqual((status, body), (200, "True"))
        before = self.cookie_of(cookies)
        self.assertEqual(self.send("GET", before)[2], "anonymous|None|None|True")

        status, cookies, _ = self.login(cookie=before)
        self.assertEqual((status, len(cookies)), (204, 1))
        self.assertIn("HttpOnly", cookies[0])
        self.assertIn("SameSite=Lax", cookies[0])
        self.assertNotIn("Secure", cookies[0])
        after = self.cookie_of(cookies)
        self.assertNotEqual(before, after)
        self.assertEqual(self.send("GET", after), (200, [], "alice|form|http|True"))

        # An unknown cookie is anonymous, and isn't deleted: it may be a parallel request of before the login
        self.assertEqual(self.send("GET", before), (200, [], anonymous))
        self.assertEqual(self.send("GET"), (200, [], anonymous))

        status, cookies, _ = self.send("DELETE", after)
        self.assertEqual(status, 204)
        self.assertIn("Max-Age=0", cookies[0])
        self.assertEqual(self.send("GET", after)[2], anonymous)

    def test_session_same_site(self) -> None:
        # Case-insensitive, as in the browsers
        self.start_sessions(**{http.HTTP_SESSION_COOKIE_SAME_SITE: "strict"})
        self.assertIn("SameSite=Strict", self.login()[1][0])

    def test_session_required(self) -> None:
        self.start_server(
            with_authenticator=False, required=True, properties={http.HTTP_SESSION_ENABLED: True}
        )
        # The login can't need a login
        self.register_session_servlet("/s", {http.HTTP_AUTH_REQUIRED: False})
        self.register_session_servlet("/p")
        self.assertEqual(self.send("GET", path="/p")[0], 401)
        self.assertEqual(self.send("GET", "PELIXSESSIONID=garbage", path="/p")[0], 401)
        cookie = self.cookie_of(self.login()[1])
        self.assertEqual(self.send("GET", cookie, path="/p")[2], "alice|form|http|True")

    def test_subject_addresses(self) -> None:
        """
        The subject holds the peer address and the client one, resolved behind the trusted proxies only
        """
        # Trusted proxies, X-Forwarded-For, client address (None: the peer)
        for trusted, forwarded, expected in (
            (None, None, None),
            (None, "203.0.113.7", None),
            ("127.0.0.0/8, ::1", None, None),
            ("127.0.0.0/8, ::1", "203.0.113.7", "203.0.113.7"),
            ("127.0.0.0/8, ::1", "2001:db8::5", "2001:db8::5"),
            ("127.0.0.0/8, ::1", "198.51.100.1, 203.0.113.7", "203.0.113.7"),
        ):
            for user in (None, "alice"):
                with self.subTest(trusted=trusted, forwarded=forwarded, user=user):
                    self.start_server(properties={http.HTTP_PROXY_TRUSTED: trusted})
                    try:
                        headers = basic(user, "abc") if user else {}
                        if forwarded:
                            headers["X-Forwarded-For"] = forwarded
                        status, _, body = self.request("PUT", headers=headers)
                    finally:
                        self.ipopo.kill(SERVER_NAME)
                        self.ipopo.kill("basic-auth")

                    self.assertEqual(status, 200)
                    name, peer, client = body.split("|")
                    self.assertEqual(name, user or "anonymous")
                    self.assertIn(peer, ("127.0.0.1", "::1"))
                    self.assertEqual(client, expected or peer)

    def test_session_behind_proxy(self) -> None:
        """
        The cookie is Secure for an HTTPS client, and the throttle sees the client, not the proxy
        """
        self.start_sessions(
            **{http.HTTP_SESSION_COOKIE_NAME: "SID", http.HTTP_PROXY_TRUSTED: "127.0.0.0/8, ::1"}
        )
        cookies = self.login(X_Forwarded_Proto="https")[1]
        self.assertTrue(cookies[0].startswith("SID="))
        self.assertIn("Secure", cookies[0])

        with mock.patch("pelix.security.core.authenticate", side_effect=AuthenticationFailed()) as patched:
            self.login(password="x", X_Forwarded_For="203.0.113.7")
        self.assertEqual(patched.call_args.args[1], "203.0.113.7")


class BasicAuthTest(_AuthServerTests, unittest.TestCase):
    """
    Authentication on the basic HTTP service
    """


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp not installed")
class AsyncSyncServletAuthTest(_AuthServerTests, unittest.TestCase):
    """
    Authentication on the async HTTP service, with synchronous servlets
    """

    http_bundle = "pelix.http.basic_async"
    http_factory = http.FACTORY_HTTP_ASYNC


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp not installed")
class AsyncAuthTest(_AuthServerTests, unittest.TestCase):
    """
    Authentication on the async HTTP service, with asynchronous servlets
    """

    http_bundle = "pelix.http.basic_async"
    http_factory = http.FACTORY_HTTP_ASYNC
    async_servlet = True

    def test_busy_executor(self) -> None:
        """
        Passwords are still checked while the synchronous servlets take all the
        threads of the executor
        """
        self.start_server(properties={http.HTTP_EXECUTOR_SIZE: 1})
        release = threading.Event()

        class Blocking:
            def do_GET(
                self, request: http.AbstractHTTPServletRequest, response: http.AbstractHTTPServletResponse
            ) -> None:
                release.wait(10)
                response.send_content(200, "released", "text/plain")

        self.framework.get_bundle_context().register_service(
            http.HTTP_SERVLET, Blocking(), {http.HTTP_SERVLET_PATH: "/block"}
        )
        blocked = threading.Thread(target=self.request, args=("GET", "/block"))
        blocked.start()
        # Cleanups run in reverse order: release the servlet before waiting for it
        self.addCleanup(blocked.join)
        self.addCleanup(release.set)
        time.sleep(0.5)

        conn = httplib.HTTPConnection(DEFAULT_HOST, self.port, timeout=3)
        try:
            conn.request("GET", "/test", headers=basic("alice", "abc"))
            response = conn.getresponse()
            self.assertEqual((response.status, response.read()), (200, b"alice|basic|http"))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
