#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
iPOPO remote shell

Provides a remote interface for the Pelix shell that can be accessed using
telnet or netcat.

Authentication is based on :mod:`pelix.security`: a TLS client certificate the
security layer maps to a user, else a login and password prompt. Every command then
runs as the authenticated subject, if it holds the permission the command requires.

On a Unix socket, the user the system tells is trusted like the console: no login,
no permission check.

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

import argparse
import dataclasses
import errno
import importlib
import ipaddress
import logging
import os
import shlex
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
import traceback
import uuid
from select import select
from typing import TYPE_CHECKING, Any, cast

import pelix.framework
import pelix.ipv6utils
import pelix.shell
from pelix import utilities
from pelix.ipopo.constants import use_ipopo
from pelix.ipopo.decorators import (
    ComponentFactory,
    HiddenProperty,
    Invalidate,
    Property,
    Provides,
    Requires,
    Validate,
)
from pelix.ipopo.instance import StoredInstance
from pelix.security import (
    AuthenticationFailed,
    Authorization,
    ClientCertificate,
    Credentials,
    Secret,
    Subject,
    UsernamePassword,
)
from pelix.shell import PERMISSION_DEBUG, beans
from pelix.shell.console import handle_common_arguments, make_common_parser

if TYPE_CHECKING:
    # Type checkers must always see "ssl" as the module and never as None, so
    # that annotations like "ssl.SSLContext" stay valid. Whether SSL is really
    # available is a run-time question, answered by HAS_SSL.
    import ssl

    HAS_SSL: bool = True
else:
    try:
        # Some Python distributions don't support SSL
        import ssl

        HAS_SSL = True
    except ImportError:
        HAS_SSL = False
        ssl = None

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "CLIENT_AUTH_MODES",
    "DEFAULT_IDLE_TIMEOUT",
    "DEFAULT_LOGIN_TIMEOUT",
    "DEFAULT_MAX_CLIENTS",
    "DEFAULT_MAX_LINE_LENGTH",
    "MAX_LOGIN_ATTEMPTS",
    "METHOD_CERTIFICATE",
    "METHOD_PASSWORD",
    "POLL_INTERVAL",
    "PROP_CLIENT_AUTH",
    "PROP_IDLE_TIMEOUT",
    "PROP_LOGIN_TIMEOUT",
    "PROP_MAX_CLIENTS",
    "PROP_MAX_LINE_LENGTH",
    "PROP_UNIX_CHECK_PEER",
    "PROP_UNIX_PATH",
    "STOP_TIMEOUT",
    "TRANSPORT",
    "UNIX_SOCKET_MODE",
    "RemoteConsole",
    "SharedBoolean",
    "ThreadingTCPServerFamily",
    "ThreadingUnixServer",
    "main",
]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------

PROP_CLIENT_AUTH = "pelix.shell.ssl.client_auth"
"""
Component property: TLS client certificates. "required" (default): a certificate signed by
the CA is mandatory, "optional": verified against the CA if one is presented, "none": never
asked. A client authenticated by no certificate gets a login prompt
"""

CLIENT_AUTH_MODES = {"required": "CERT_REQUIRED", "optional": "CERT_OPTIONAL", "none": "CERT_NONE"}
""" TLS verification mode of each value of the client_auth property """

METHOD_CERTIFICATE = "certificate"
""" Authentication method of a session opened with a TLS client certificate """

METHOD_PASSWORD = "password"
""" Authentication method of a session opened with a login and a password """

TRANSPORT = "shell"
""" Transport name given to the security layer, telling shell logins from others in audits """

MAX_LOGIN_ATTEMPTS = 3
""" Password attempts a connection gets before it is closed """

PROP_MAX_LINE_LENGTH = "pelix.shell.max_line_length"
""" Component property: longest line, in bytes, a client can send. Default: 65536. 0: no limit """

PROP_IDLE_TIMEOUT = "pelix.shell.idle_timeout"
""" Component property: seconds without input before a session is closed. Default: 3600. 0: never """

PROP_LOGIN_TIMEOUT = "pelix.shell.login_timeout"
"""
Component property: seconds a client gets to finish the TLS handshake and to log in.
Default: 60. 0: no limit
"""

PROP_MAX_CLIENTS = "pelix.shell.max_clients"
""" Component property: maximum number of simultaneous clients. Default: 32. 0: no limit """

PROP_UNIX_PATH = "pelix.shell.unix.path"
"""
Component property: path of a Unix domain socket to listen on, instead of the TCP address and port.
Linux and macOS only. Incompatible with the TLS properties. Default: None (TCP)
"""

PROP_UNIX_CHECK_PEER = "pelix.shell.unix.check_peer"
"""
Component property: refuse the clients of a Unix socket which run as another user than the server
(root excepted), where the system tells the user of a client (Linux). Default: True
"""

UNIX_SOCKET_MODE = 0o600
""" File mode of the Unix socket: only its owner can connect """

DEFAULT_MAX_LINE_LENGTH = 64 * 1024
DEFAULT_IDLE_TIMEOUT = 3600.0
DEFAULT_LOGIN_TIMEOUT = 60.0
DEFAULT_MAX_CLIENTS = 32

POLL_INTERVAL = 0.5
""" Seconds between two checks of the server state while waiting for a client """

STOP_TIMEOUT = 2.0
""" Seconds the stop of the shell waits for the sessions to end """

# ------------------------------------------------------------------------------


def _to_limit(value: Any, default: float) -> float | None:
    """
    Normalizes a limit given as a component property

    :param value: The raw property value
    :param default: The value to use if the property is invalid
    :return: The limit, or None if it is disabled (lesser than or equal to 0)
    """
    try:
        limit = float(value)
    except (TypeError, ValueError):
        _logger.error("Invalid remote shell limit %r: using %s", value, default)
        limit = default

    return limit if limit > 0 else None


def _to_bool(value: Any) -> bool:
    """
    Reads a boolean component property, which a configuration file may give as a string

    :param value: The property value
    :return: The boolean it means
    """
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")

    return bool(value)


class SharedBoolean:
    """
    Shared boolean between objects / threads
    """

    def __init__(self, value: bool = False) -> None:
        """
        Set up members
        """
        self._lock = threading.Lock()
        self._value = value

    def get_value(self) -> bool:
        """
        Retrieves the boolean value
        """
        with self._lock:
            return self._value

    def set_value(self, value: bool) -> None:
        """
        Sets the boolean value
        """
        with self._lock:
            self._value = value


# ------------------------------------------------------------------------------


class _SessionClosed(Exception):
    """
    The session must be closed: the client broke one of the limits of the shell
    """

    def __init__(self, reason: str) -> None:
        """
        :param reason: The message sent to the client
        """
        super().__init__(reason)
        self.reason = reason


class _LineReader:
    """
    Reads lines from a client socket, enforcing the limits of the shell.

    The socket is read in chunks rather than through a buffered file: a file would
    block until the end of a line, so that a client sending half a line would keep a
    thread forever, whatever the timeouts.
    """

    def __init__(self, connection: socket.socket, active: SharedBoolean, max_line_length: int | None) -> None:
        """
        :param connection: The client socket (TLS handshake already done)
        :param active: The flag telling if the server is still running
        :param max_line_length: The longest accepted line, in bytes, or None
        """
        self._connection = connection
        self._active = active
        self._max_line_length = max_line_length
        self._buffer = bytearray()
        self._eof = False

        # Once a limit is broken, every read fails: a command reading its own input
        # (prompt) must not let the session go on
        self._failure: _SessionClosed | None = None

    def _wait_readable(self, deadline: float | None) -> bool:
        """
        Waits for data to read, for at most one poll interval

        :param deadline: Monotonic time after which to give up, or None
        :return: True if data can be read
        """
        if HAS_SSL and isinstance(self._connection, ssl.SSLSocket) and self._connection.pending():
            # Already decrypted by the TLS layer: the socket itself may have nothing left
            return True

        wait = POLL_INTERVAL
        if deadline is not None:
            wait = max(0.0, min(wait, deadline - time.monotonic()))

        return bool(select([self._connection], [], [], wait)[0])

    def readline(self, timeout: float | None) -> bytes | None:
        """
        Reads a line, with its end of line

        :param timeout: Seconds to wait for the complete line, or None
        :return: The line, or None if the client is gone or the server is stopping
        :raise _SessionClosed: The line is too long, or took too long to come
        """
        if self._failure is not None:
            raise self._failure

        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            end = self._buffer.find(b"\n")
            limit = self._max_line_length
            if end >= 0 and (limit is None or end <= limit):
                line = bytes(self._buffer[: end + 1])
                del self._buffer[: end + 1]
                return line

            if limit is not None and (end > limit or len(self._buffer) > limit):
                self._failure = _SessionClosed(f"Line too long: the limit is {limit} bytes.")
                raise self._failure

            if self._eof:
                if self._buffer:
                    # Last line, without its end of line
                    line = bytes(self._buffer)
                    self._buffer.clear()
                    return line
                return None

            if not self._active.get_value():
                return None

            if deadline is not None and time.monotonic() >= deadline:
                self._failure = _SessionClosed("Timeout: closing the session.")
                raise self._failure

            if not self._wait_readable(deadline):
                continue

            try:
                chunk = self._connection.recv(4096)
            except BlockingIOError:
                # Readable socket, but not a full TLS record yet
                continue
            except OSError:
                chunk = b""

            if chunk:
                self._buffer.extend(chunk)
            else:
                self._eof = True


class _ReaderInput:
    """
    File-like input given to the shell session, for the commands reading their own
    input: it shares the buffer and the limits of the session reader
    """

    def __init__(self, reader: _LineReader, timeout: float | None) -> None:
        """
        :param reader: The line reader of the session
        :param timeout: Seconds a command waits for its input, or None
        """
        self._reader = reader
        self._timeout = timeout

    def readline(self, size: int = -1) -> bytes:
        """
        Reads a line. Returns an empty line when the session is over: the reader then
        fails again on the next read of the session loop, which closes it.
        """
        try:
            return self._reader.readline(self._timeout) or b""
        except _SessionClosed:
            return b""


class RemoteConsole(socketserver.StreamRequestHandler):
    """
    Handles incoming connections and redirect network stream to the Pelix shell
    """

    # Unbuffered: the input is read by a _LineReader, directly on the socket
    rbufsize = 0

    def __init__(self, shell_svc: "IPopoRemoteShell", active_flag: SharedBoolean, *args: Any) -> None:
        """
        Sets up members

        :param shell_svc: The underlying Pelix shell service
        :param active_flag: Common flag for stopping the client communication
        """
        self._shell = shell_svc
        self._active = active_flag
        self._connected_at = time.monotonic()
        self._handshake_done = False
        self._reader: _LineReader | None = None
        socketserver.StreamRequestHandler.__init__(self, *args)

    def setup(self) -> None:
        """
        Prepares the connection, in the thread of the client.

        The TLS handshake happens here rather than when the connection is accepted: a
        client which never finishes it would otherwise block every other client.
        """
        super().setup()

        connection = self.connection
        if HAS_SSL and isinstance(connection, ssl.SSLSocket):
            try:
                connection.settimeout(self._shell.get_login_timeout())
                connection.do_handshake()
                connection.settimeout(None)
            except (OSError, ssl.SSLError) as ex:
                _logger.warning("TLS handshake failed with %s: %s", self.client_address, ex)
                return

        self._handshake_done = True
        self._reader = _LineReader(connection, self._active, self._shell.get_max_line_length())

    def _login_remaining(self) -> float | None:
        """
        Returns the seconds left to log in, or None if there is no limit
        """
        timeout = self._shell.get_login_timeout()
        if timeout is None:
            return None

        return max(0.0, self._connected_at + timeout - time.monotonic())

    def send(self, data: str) -> bool:
        """
        Tries to send data to the client.

        :param data: Data to be sent
        :return: True if the data was sent, False on error
        """
        if data is None:
            # Don't send None
            return False

        try:
            self.wfile.write(data.encode("UTF-8"))
            self.wfile.flush()
            return True
        except OSError:
            # An error occurred, mask it
            # -> This allows to handle the command even if the client has been
            # disconnect (i.e. "echo stop 0 | nc localhost 9000")
            return False

    def _is_tls(self) -> bool:
        """
        Tells whether the client is connected over TLS
        """
        return HAS_SSL and isinstance(self.connection, ssl.SSLSocket)

    def read_line(self, timeout: float | None = None) -> str | None:
        """
        Waits for a line from the client, as long as the server is active.

        :param timeout: Seconds to wait for the line; the idle timeout if None
        :return: The line, with its end of line, or None if the client is gone or the
                 server is stopping
        :raise _SessionClosed: The client broke a limit of the shell
        """
        assert self._reader is not None
        data = self._reader.readline(timeout if timeout is not None else self._shell.get_idle_timeout())
        if data is None:
            return None

        return data.decode(self._shell.get_encoding(), errors="replace")

    def _login(self, client_ip: str) -> tuple[Subject, bool] | None:
        """
        Authenticates the client: on a Unix socket, by the user the system tells;
        otherwise with its TLS certificate, then with a login and a password.

        :param client_ip: The address of the client
        :return: The subject of the session and whether the session is trusted, or None
                 to close the connection
        """
        if self._shell.is_unix() and self._shell.trusts_unix_peers():
            try:
                peer = _get_peer_uid(cast(socket.socket, self.connection))
            except OSError as ex:
                _logger.warning("Cannot get the user of a client of the shell socket: %s", ex)
                peer = None

            # Checked here too: the server filters with the setting it started with
            if peer is not None and peer[0] in (os.geteuid(), 0):
                # Same user as the process (or root): as trusted as the console
                return beans.make_local_subject(TRANSPORT, peer[0]), True

        if self._is_tls() and self._shell.is_security_active():
            certificate = ClientCertificate.from_socket(cast(ssl.SSLSocket, self.connection))
            if certificate is not None:
                try:
                    # Without the source: a certificate the TLS layer verified is no guess, and
                    # its rejection must not lock out the address where a password comes next
                    subject = self._shell.authenticate(certificate, None, METHOD_CERTIFICATE)
                except AuthenticationFailed:
                    # The TLS layer verified it: it is simply not mapped to any user
                    _logger.info(
                        "Client certificate %s (%s) from %s is not mapped to a user: asking a password",
                        certificate.fingerprint,
                        certificate.subject,
                        client_ip,
                    )
                else:
                    _logger.info("User %s from %s authenticated by certificate", subject.name, client_ip)
                    return subject, False

        for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
            self.send("Login: ")
            username = self.read_line(self._login_remaining())
            if username is None:
                return None

            self.send("Password: ")
            password = self.read_line(self._login_remaining())
            if password is None:
                return None

            try:
                # Only the end of line is removed: a password may start or end with a space
                subject = self._shell.authenticate(
                    UsernamePassword(username.strip(), password.rstrip("\r\n")), client_ip, METHOD_PASSWORD
                )
            except AuthenticationFailed:
                # The attempted name is not logged: it is sometimes a password typed too early
                _logger.warning("Failed login %d/%d from %s", attempt, MAX_LOGIN_ATTEMPTS, client_ip)
                self.send("Login incorrect\n")
            else:
                _logger.info("User %s from %s authenticated by password", subject.name, client_ip)
                return subject, False

        _logger.warning("Too many failed logins from %s: closing the connection", client_ip)
        self.send("Too many failed login attempts.\n")
        return None

    def _report_error(self, session: beans.ShellSession, client_ip: str, ex: Exception) -> None:
        """
        Reports an error which happened outside of a command.

        A stack trace describes the server and the data it handles, so it is only sent
        to a subject granted the debug permission. It is always logged, with the error ID
        the client gets instead.

        :param session: The session of the client
        :param client_ip: The address of the client
        :param ex: The error
        """
        error_id = uuid.uuid4().hex
        stack = traceback.format_exc()
        _logger.error(
            "Error %s in the session of %s from %s:\n%s", error_id, session.subject.name, client_ip, stack
        )

        if self._shell.is_debug_allowed(session.subject):
            self.send(f"\nError during last command: {ex}\n")
            self.send(stack)
        else:
            self.send(f"\nError during last command. Error ID: {error_id}\n")

    def _audit(self, session: beans.ShellSession, client_ip: str, line: str) -> None:
        """
        Logs a command line about to be executed.

        Only the command name goes to the INFO level: its arguments may be secrets, like
        the password of a configuration entry.

        :param session: The session of the client
        :param client_ip: The address of the client
        :param line: The command line
        """
        # Before the permission check, which logs its own denials
        _logger.info(
            "User %s from %s requested %s",
            session.subject.name,
            client_ip,
            self._shell.get_command_name(line) or "an unknown command",
        )
        _logger.debug("User %s from %s requested: %s", session.subject.name, client_ip, line)

    def handle(self) -> None:
        """
        Handles a TCP client
        """
        client_ip = self.client_address[0]
        if not self._handshake_done or self._reader is None:
            # Already logged by setup()
            return

        _logger.info("RemoteConsole client connected: [%s]:%d", client_ip, self.client_address[1])

        try:
            # Print the banner
            self.send(self._shell.get_banner())

            # No command at all, not even "help", before the client is authenticated
            login = self._login(client_ip)
            if login is None:
                return

            if not self._shell.is_unix():
                # No proxy in front of the shell: the peer is the client
                login = (
                    dataclasses.replace(login[0], peer_address=client_ip, client_address=client_ip),
                    login[1],
                )

            # Prepare the session: commands reading their own input share the reader
            # and its limits
            session = beans.ShellSession(
                beans.IOHandler(
                    cast(Any, _ReaderInput(self._reader, self._shell.get_idle_timeout())), self.wfile
                ),
                {"remote_client_ip": client_ip},
                *login,
            )

            def get_ps1() -> str:
                """
                Gets the prompt string from the session of the shell service

                :return: The prompt string
                """
                try:
                    ps1_var = session.get("PS1")
                    return str(ps1_var) if ps1_var else ""
                except KeyError:
                    return self._shell.get_ps1()

            self.send(get_ps1())

            while True:
                line = self.read_line()
                if line is None:
                    break

                # Strip the line
                line = line.strip()
                if line:
                    self._audit(session, client_ip, line)

                    # Execute it
                    try:
                        self._shell.handle_line(line, session)
                    except KeyboardInterrupt:
                        # The "exit" and "quit" commands: a signal never reaches the thread of a
                        # client, so this is the client asking to leave, not an interruption
                        _logger.debug("Client %s left the session", client_ip)
                        return
                    except OSError:
                        # I/O errors are fatal
                        _logger.exception("Error communicating with a client")
                        break
                    except Exception as ex:  # noqa: BLE001
                        # Other exceptions are not important
                        self._report_error(session, client_ip, ex)

                # Print the prompt
                self.send(get_ps1())
        except _SessionClosed as ex:
            _logger.warning("Closing the session of %s: %s", client_ip, ex.reason)
            self.send(f"\n{ex.reason}\n")
        finally:
            _logger.info("RemoteConsole client gone: [%s]:%d", client_ip, self.client_address[1])

            try:
                # Be polite
                self.send("\nSession closed. Good bye.\n")
                self.finish()
            except OSError as ex:
                _logger.warning("Error cleaning up connection: %s", ex)


# ------------------------------------------------------------------------------


class _ClientLimitMixin(socketserver.ThreadingMixIn):
    """
    Refuses the connections past a maximum number of simultaneous clients, and names
    the thread of each client. To be put before the ``socketserver`` class.
    """

    # Provided by the socketserver classes this is mixed with
    server_address: Any

    # Set when the server stops: until then, connections are closed as socketserver does
    graceful_deadline: float | None = None

    def _init_limits(self, max_clients: int | None) -> None:
        """
        Prepares the client counter

        :param max_clients: Maximum number of simultaneous clients, or None
        """
        # Clients being handled, to refuse new ones past the limit
        self.max_clients = max_clients
        self._clients = 0
        self._clients_lock = threading.Lock()

        # Threads of the clients: daemon threads, which socketserver doesn't track,
        # waited for at stop so that a session ends before the process does
        self._client_threads: set[threading.Thread] = set()

    def _get_server_tag(self) -> str:
        """
        Returns what tells this server from the others in the names of its threads
        """
        return str(self.server_address[1])

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: tuple[str, int]
    ) -> None:
        """
        Handles the request in its own thread, named after the client address.

        The thread itself is started by ``ThreadingMixIn.process_request()``.
        Overriding that method to name the thread would bypass this
        bookkeeping.
        """
        thread = threading.current_thread()
        thread.name = f"RemoteShell-{self._get_server_tag()}-Client-{client_address[:2]}"
        with self._clients_lock:
            self._client_threads.add(thread)

        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._clients_lock:
                self._client_threads.discard(thread)

            self._release_client()

    def wait_for_clients(self, timeout: float | None = None) -> int:
        """
        Waits for the threads of the clients to end.

        Call it after the clients were told to stop: a client which is waiting for
        input notices it within :data:`POLL_INTERVAL`, but a client running a command
        only ends when the command does.

        :param timeout: Seconds to wait for all of them, or None to wait forever
        :return: The number of clients still running when the wait ended
        """
        deadline = time.monotonic() + timeout if timeout is not None else None
        with self._clients_lock:
            threads = list(self._client_threads)

        for thread in threads:
            if thread is threading.current_thread():
                # A command of this client is stopping the shell: it can't wait for itself
                continue

            thread.join(max(0.0, deadline - time.monotonic()) if deadline is not None else None)

        with self._clients_lock:
            return sum(
                1
                for thread in self._client_threads
                if thread.is_alive() and thread is not threading.current_thread()
            )

    def verify_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: Any
    ) -> bool:
        """
        Refuses a new client when the maximum number of clients is reached.

        The slot is reserved here, in the thread accepting the connections, and
        released when the thread of the client ends.
        """
        with self._clients_lock:
            if self.max_clients is not None and self._clients >= self.max_clients:
                _logger.warning(
                    "Refusing the connection of %s: already %d clients", client_address, self._clients
                )
                return False

            self._clients += 1
            return True

    def process_request(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: Any
    ) -> None:
        """
        Starts the thread of a client, releasing its slot if that fails
        """
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release_client()
            raise

    def shutdown_request(self, request: Any) -> None:
        """
        While the server stops, lets the client end its session before closing it, so
        that the port can be bound again on Windows (see utilities.close_gracefully())
        """
        if self.graceful_deadline is not None:
            utilities.close_gracefully(request, self.graceful_deadline - time.monotonic())
        # The socketserver class this is mixed with does the actual close
        cast(socketserver.BaseServer, super()).shutdown_request(request)

    def _release_client(self) -> None:
        """
        Frees the slot of a client which is gone
        """
        with self._clients_lock:
            self._clients = max(0, self._clients - 1)


class ThreadingTCPServerFamily(_ClientLimitMixin, socketserver.ThreadingTCPServer):
    """
    Threaded TCP Server handling different address families
    """

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[socketserver.BaseRequestHandler],
        cert_file: str | None = None,
        key_file: str | None = None,
        key_password: str | None = None,
        ca_file: str | None = None,
        max_clients: int | None = None,
        client_auth: str = "required",
    ):
        """
        Sets up the TCP server. Doesn't bind nor activate it.

        :param server_address: Server binding address
        :param request_handler_class: Class to instantiate for each client
        :param cert_file: Path to the server certificate
        :param key_file: Path to the server private key
        :param key_password: Password for the key file
        :param ca_file: Path to Certificate Authority to authenticate clients
        :param max_clients: Maximum number of simultaneous clients, or None
        :param client_auth: Client certificates: "required", "optional" or "none"
        """
        self._init_limits(max_clients)

        # Determine the address family
        addr_info = socket.getaddrinfo(server_address[0], server_address[1], 0, 0, socket.SOL_TCP)

        # Change the address family before the socket is created
        # Get the family of the first possibility
        self.address_family = addr_info[0][0]

        # Keep track of SSL arguments
        self.cert_file = cert_file
        self.key_file = key_file
        self.key_password = key_password
        self.ca_file = ca_file
        self.client_auth = client_auth

        # Prepare the SSL context once: the certificate and key files must not
        # be re-read and re-parsed for each incoming connection
        self.ssl_context: ssl.SSLContext | None = self.__make_ssl_context()

        # Call the super constructor
        socketserver.ThreadingTCPServer.__init__(self, server_address, request_handler_class, False)
        self._setup_socket()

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
                _logger.exception("System lacks IPv6 constant")
            except OSError:
                _logger.exception("Error setting up IPv6 double stack")

    def _renew_socket(self) -> None:
        """
        Replaces the server socket which failed to bind by a new one
        """
        self.socket.close()
        self.socket = socket.socket(self.address_family, self.socket_type)
        self._setup_socket()

    def server_bind(self) -> None:
        """
        Binds the server socket, on a new socket for each try (see utilities.retry_bind())
        """
        utilities.retry_bind(super().server_bind, self._renew_socket)

    def __make_ssl_context(self) -> "ssl.SSLContext | None":
        """
        Prepares the SSL context. Depending on the client_auth mode, a client certificate
        is required or optional, and then must be signed by the given authority chain, or
        is never asked.

        :return: The SSL context, or None if TLS is not configured
        """
        if not HAS_SSL or not self.cert_file:
            # Nothing to do
            return None

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            context.verify_mode = getattr(ssl, CLIENT_AUTH_MODES[self.client_auth])

            # Load the server certificate
            context.load_cert_chain(
                certfile=self.cert_file,
                keyfile=self.key_file,
                password=self.key_password,
            )

            if self.ca_file:
                # Load the given authority chain. Never the system trust store: any of its
                # authorities could then issue a certificate opening the shell
                context.load_verify_locations(self.ca_file)
        except Exception as ex:
            # Explicitly log the error as the default behaviour hides it
            _logger.error("Error setting up the SSL context: %s", ex)
            raise

        return context

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        """
        Accepts a new client. Sets up SSL wrapping if necessary.

        :return: A tuple: (client socket, client address tuple)
        """
        # Accept the client
        client_socket, client_address = self.socket.accept()

        if self.ssl_context is not None:
            try:
                # The handshake is done by the thread of the client (see RemoteConsole.setup):
                # done here, a client which never finishes it would block the whole server
                client_stream = cast(
                    socket.socket,
                    self.ssl_context.wrap_socket(
                        client_socket, server_side=True, do_handshake_on_connect=False
                    ),
                )
            except ssl.SSLError as ex:
                # Explicitly log the exception before re-raising it
                _logger.warning("Error during SSL handshake with %s: %s", client_address, ex)
                client_socket.close()
                raise
        else:
            # Nothing to do, use the raw socket
            client_stream = client_socket

        return client_stream, client_address


def _check_socket_directory(directory: str) -> None:
    """
    Checks that only the user of the server (or root) can add, remove or replace the
    files of the folder of the socket: another user could otherwise swap the socket
    for its own between our checks and the use of the path.

    :param directory: The folder of the socket
    :raise FileNotFoundError: The folder doesn't exist
    :raise NotADirectoryError: The path is not a folder
    :raise PermissionError: The folder is not controlled by the user of the server
    """
    info = os.stat(directory)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, "Not a folder", directory)

    if info.st_uid not in (os.geteuid(), 0):
        raise PermissionError(
            f"Refusing to create the shell socket in {directory}: the folder belongs to another user"
        )

    # Writable by others is fine with the sticky bit (like /tmp): they can't touch our files
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not info.st_mode & stat.S_ISVTX:
        raise PermissionError(
            f"Refusing to create the shell socket in {directory}: the folder is writable by other users"
        )


def _remove_stale_socket(path: str) -> None:
    """
    Removes the socket file left by a server which was not stopped properly.

    Only a socket owned by the user of the server, which nobody listens on, is removed:
    anything else (regular file, symbolic link, socket of a running server) is refused.

    :param path: Path of the socket
    :raise FileExistsError: The path is not a socket
    :raise PermissionError: The socket belongs to another user
    :raise OSError: A server is already listening on the socket
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return

    if not stat.S_ISSOCK(info.st_mode):
        raise FileExistsError(errno.EEXIST, "Not a socket: refusing to remove it", path)

    if info.st_uid != os.geteuid():
        raise PermissionError(f"Refusing to remove {path}: the socket belongs to another user")

    # A refused connection tells that nobody listens: the file is stale
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(2)
        probe.connect(path)
    except (ConnectionRefusedError, FileNotFoundError):
        pass
    except OSError as ex:
        raise OSError(errno.EADDRINUSE, f"Cannot tell if the socket is stale ({ex})", path) from ex
    else:
        raise OSError(errno.EADDRINUSE, "A server is already listening on this socket", path)
    finally:
        probe.close()

    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _get_peer_uid(connection: socket.socket) -> tuple[int, int] | None:
    """
    Asks the system who runs the other end of a Unix socket

    :param connection: A connected Unix socket
    :return: A (user ID, process ID) tuple, or None if the system can't tell
    :raise OSError: The system could tell but failed to
    """
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return None

    size = struct.calcsize("3i")
    pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, option, size))
    return uid, pid


# Missing on Windows, where the server refuses to be created
_UnixStreamServer: Any = getattr(socketserver, "ThreadingUnixStreamServer", object)


class ThreadingUnixServer(_ClientLimitMixin, _UnixStreamServer):
    """
    Threaded server on a Unix domain socket, usable only by the user running it
    """

    def __init__(
        self,
        path: str,
        request_handler_class: type[socketserver.BaseRequestHandler],
        max_clients: int | None = None,
        check_peer: bool = True,
    ):
        """
        Sets up the server. Doesn't bind nor activate it.

        :param path: Path of the socket
        :param request_handler_class: Class to instantiate for each client
        :param max_clients: Maximum number of simultaneous clients, or None
        :param check_peer: Refuse the clients of another user (root excepted), if the system tells
                           who they are
        :raise OSError: Unix sockets are not supported on this platform
        """
        if sys.platform == "win32" or not hasattr(socket, "AF_UNIX"):
            raise OSError(
                errno.EAFNOSUPPORT, f"Unix sockets are only supported on Linux and macOS, not {sys.platform}"
            )

        self._init_limits(max_clients)
        self.socket_path = path
        self.check_peer = check_peer
        self._socket_id: tuple[int, int] | None = None
        _UnixStreamServer.__init__(self, path, request_handler_class, False)

    def _get_server_tag(self) -> str:
        return os.path.basename(self.socket_path)

    def server_bind(self) -> None:
        """
        Creates the socket file, for its owner only.

        The mode is set with the umask at creation, so that there is no moment where
        another user could connect, then fixed explicitly.
        """
        _check_socket_directory(os.path.dirname(self.socket_path) or ".")
        _remove_stale_socket(self.socket_path)

        old_umask = os.umask(0o777 & ~UNIX_SOCKET_MODE)
        try:
            self.socket.bind(self.socket_path)
        finally:
            os.umask(old_umask)

        # Identified first, so that the file is removed at close even if chmod fails
        info = os.lstat(self.socket_path)
        self._socket_id = (info.st_dev, info.st_ino)
        os.chmod(self.socket_path, UNIX_SOCKET_MODE)
        self.server_address = self.socket.getsockname()

    def server_close(self) -> None:
        """
        Closes the socket and removes its file, unless another server replaced it
        """
        super().server_close()

        if self._socket_id is None:
            return

        try:
            info = os.lstat(self.socket_path)
            if (info.st_dev, info.st_ino) == self._socket_id:
                os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        except OSError as ex:
            _logger.warning("Cannot remove the socket file %s: %s", self.socket_path, ex)
        finally:
            self._socket_id = None

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        """
        Accepts a new client, after checking who it is

        :return: A tuple: (client socket, ("unix:uid=<user ID>", process ID))
        :raise OSError: The client is refused
        """
        client_socket, _ = self.socket.accept()
        uid: int | None = None
        pid = 0
        if self.check_peer:
            try:
                peer = _get_peer_uid(client_socket)
                if peer is not None:
                    uid, pid = peer
            except OSError as ex:
                # Unable to tell who this is: deny, like any doubt
                _logger.warning("Refusing a client of the shell socket: cannot get its user (%s)", ex)
                client_socket.close()
                raise

            if uid is not None and uid not in (os.geteuid(), 0):
                _logger.warning("Refusing a client of the shell socket run by user %d (process %d)", uid, pid)
                client_socket.close()
                raise PermissionError(errno.EACCES, "Client of another user", uid)

        return client_socket, (f"unix:uid={uid}" if uid is not None else "unix", pid)


def _is_loopback(address: str) -> bool:
    """
    Tells whether a bound address is a loopback one

    :param address: An IPv4 or IPv6 address, with an optional scope
    :return: True for a loopback address, including an IPv4 one mapped in IPv6
    """
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _create_server(
    shell: "IPopoRemoteShell",
    server_address: str,
    port: int,
    cert_file: str | None = None,
    key_file: str | None = None,
    key_password: str | None = None,
    ca_file: str | None = None,
    max_clients: int | None = None,
    unix_path: str | None = None,
    check_peer: bool = True,
    client_auth: str = "required",
) -> tuple[threading.Thread, socketserver.TCPServer, SharedBoolean]:
    """
    Creates the console on the given address and port, or on a Unix socket

    :param shell: The remote shell handler
    :param server_address: Server bound address
    :param port: Server port
    :param cert_file: Path to the server certificate
    :param key_file: Path to the server private key
    :param key_password: Password for the key file
    :param ca_file: Path to Certificate Authority to authenticate clients
    :param max_clients: Maximum number of simultaneous clients, or None
    :param unix_path: Path of a Unix socket to use instead of the address and port
    :param check_peer: Refuse the clients of another user on a Unix socket
    :param client_auth: Client certificates: "required", "optional" or "none"
    :return: A tuple: Server thread, server object, Server active flag
    :raise ValueError: A clear-text TCP server is not bound to a loopback address
    """
    # Set up the request handler creator
    active_flag = SharedBoolean(True)

    def request_handler(*rh_args: Any) -> RemoteConsole:
        """
        Constructs a RemoteConsole as TCP request handler
        """
        return RemoteConsole(shell, active_flag, *rh_args)

    server: socketserver.TCPServer
    if unix_path:
        server = ThreadingUnixServer(
            unix_path,
            cast(type[socketserver.BaseRequestHandler], request_handler),
            max_clients,
            check_peer,
        )
        name = f"RemoteShell-{os.path.basename(unix_path)}"
    else:
        server = ThreadingTCPServerFamily(
            (server_address, port),
            cast(type[socketserver.BaseRequestHandler], request_handler),
            cert_file,
            key_file,
            key_password,
            ca_file,
            max_clients,
            client_auth,
        )
        name = f"RemoteShell-{port}"

    server.daemon_threads = True

    # Activate the server
    try:
        server.server_bind()
        if not unix_path and not cert_file and not _is_loopback(server.socket.getsockname()[0]):
            # Checked on the bound socket: a name like "localhost" may resolve to anything
            raise ValueError(
                f"The remote shell is bound to {server.socket.getsockname()[0]} without TLS: passwords "
                "would cross the network in clear text. Set pelix.shell.ssl.cert, or bind to a "
                "loopback address"
            )
        server.server_activate()
    except BaseException:
        # Don't leak the socket (nor the socket file) of a server which can't start
        server.server_close()
        raise

    # Serve clients
    server_thread = threading.Thread(target=server.serve_forever, name=name)
    server_thread.daemon = True
    server_thread.start()

    return server_thread, server, active_flag


# ------------------------------------------------------------------------------


@ComponentFactory(pelix.shell.FACTORY_REMOTE_SHELL)
@Provides(pelix.shell.RemoteShell)
@Requires("_shell", pelix.shell.ShellService)
@Requires("_authorization", Authorization, optional=True)
@Property("_client_auth", PROP_CLIENT_AUTH, "required")
@Property("_max_line_length", PROP_MAX_LINE_LENGTH, DEFAULT_MAX_LINE_LENGTH)
@Property("_idle_timeout", PROP_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT)
@Property("_login_timeout", PROP_LOGIN_TIMEOUT, DEFAULT_LOGIN_TIMEOUT)
@Property("_max_clients", PROP_MAX_CLIENTS, DEFAULT_MAX_CLIENTS)
@Property("_address", "pelix.shell.address", "localhost")
@Property("_port", "pelix.shell.port", 9000)
@Property("_encoding", "pelix.shell.encoding", "utf-8")
@Property("_unix_path", PROP_UNIX_PATH, None)
@Property("_unix_check_peer", PROP_UNIX_CHECK_PEER, True)
@Property("_ca_file", "pelix.shell.ssl.ca", None)
@Property("_cert_file", "pelix.shell.ssl.cert", None)
@Property("_key_file", "pelix.shell.ssl.key", None)
@HiddenProperty("_key_password", "pelix.shell.ssl.key_password", None)
class IPopoRemoteShell(pelix.shell.RemoteShell):
    """
    The iPOPO Remote Shell, based on the Pelix Shell
    """

    _shell: pelix.shell.ShellService
    _authorization: Authorization | None

    def __init__(self) -> None:
        """
        Sets up the component
        """
        # Security configuration
        self._client_auth: str = "required"
        self._authorization = None

        # Limits (None: no limit)
        self._max_line_length: Any = DEFAULT_MAX_LINE_LENGTH
        self._idle_timeout: Any = DEFAULT_IDLE_TIMEOUT
        self._login_timeout: Any = DEFAULT_LOGIN_TIMEOUT
        self._max_clients: Any = DEFAULT_MAX_CLIENTS
        self.__max_line_length: int | None = DEFAULT_MAX_LINE_LENGTH
        self.__idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT
        self.__login_timeout: float | None = DEFAULT_LOGIN_TIMEOUT
        self.__max_clients: int | None = DEFAULT_MAX_CLIENTS

        # Server configuration
        self._address: str | None = None
        self._port: int | None = 0
        self._encoding: str = "utf-8"

        # Unix socket configuration
        self._unix_path: str | None = None
        self._unix_check_peer: Any = True

        # SSL configuration
        self._ca_file: str | None = None
        self._cert_file: str | None = None
        self._key_file: str | None = None
        self._key_password: Secret[str] | None = None

        # Internals
        self._thread: threading.Thread | None = None
        self._server: socketserver.TCPServer | None = None
        self._server_flag: SharedBoolean = SharedBoolean()

    def get_access(self) -> tuple[str | None, int | None]:
        """
        Returns the access to this remote shell

        :return: A (host, port) tuple, or (socket path, None) if the shell listens on a Unix socket
        """
        if self._unix_path:
            return self._unix_path, None

        return self._address, self._port

    def is_unix(self) -> bool:
        """
        Tells whether the shell listens on a Unix socket rather than on TCP
        """
        return bool(self._unix_path)

    def get_encoding(self) -> str:
        """
        Returns the stream encoding
        """
        return self._encoding

    def get_banner(self) -> str:
        """
        Retrieves the shell banner

        :return: The shell banner
        """
        line = "-" * 72
        shell_banner = self._shell.get_banner()
        return f"{line}\n{shell_banner}\niPOPO Remote Shell\n{line}\n"

    def get_ps1(self) -> str:
        """
        Returns the shell prompt

        :return: The shell prompt
        """
        return self._shell.get_ps1()

    def get_max_line_length(self) -> int | None:
        """
        Returns the longest line, in bytes, a client can send, or None
        """
        return self.__max_line_length

    def get_idle_timeout(self) -> float | None:
        """
        Returns the seconds without input before a session is closed, or None
        """
        return self.__idle_timeout

    def get_login_timeout(self) -> float | None:
        """
        Returns the seconds a client gets to finish the TLS handshake and log in, or None
        """
        return self.__login_timeout

    def trusts_unix_peers(self) -> bool:
        """
        Tells whether the clients of the Unix socket are trusted as the user the system tells
        """
        return _to_bool(self._unix_check_peer)

    def is_security_active(self) -> bool:
        """
        Tells whether the security core is active, which its authorization service shows
        """
        return self._authorization is not None

    def authenticate(self, credentials: Credentials, client_ip: str | None, method: str) -> Subject:
        """
        Authenticates a client through the security layer.

        :param credentials: What the client presented
        :param client_ip: The address of the client, for the brute-force throttle, if it applies
        :param method: Name of the authentication mechanism
        :return: The authenticated subject
        :raise AuthenticationFailed: The credentials are wrong, unknown, or locked out
        """
        if not self.is_security_active():
            _logger.error(
                "Cannot authenticate a remote shell client: the pelix.security.core bundle is not active"
            )
            raise AuthenticationFailed("No security core")

        # Looked up at each call: when its bundle is reinstalled, the module is reloaded,
        # and a reference taken at import time would point to a stopped copy
        core = importlib.import_module("pelix.security.core")
        return core.authenticate(credentials, client_ip, method=method, transport=TRANSPORT)

    def is_debug_allowed(self, subject: Subject) -> bool:
        """
        Tells whether a subject may see the stack trace of an error

        :param subject: The subject of a session
        :return: True if it is granted the debug permission
        """
        authorization = self._authorization
        if authorization is None:
            return False

        try:
            return authorization.is_permitted(PERMISSION_DEBUG, subject)
        except Exception:
            # Denying is the only safe answer of a policy which cannot answer
            _logger.exception("Error checking the %s permission", PERMISSION_DEBUG)
            return False

    def get_command_name(self, line: str) -> str | None:
        """
        Resolves the command a line would run, without its arguments.

        :param line: A command line
        :return: The command, as ``namespace.command``, or None if it is unknown
        """
        try:
            tokens = shlex.split(line, True, True)
            if not tokens:
                return None

            namespace, command = self._shell.get_ns_command(tokens[0])
        except ValueError:
            return None

        return f"{namespace}.{command}"

    def handle_line(self, line: str, session: beans.ShellSession) -> bool:
        """
        Handles the command line.

        **Does not catch exceptions !**

        :param line: The command line
        :param session: The current shell session
        :return: The execution result (True on success, else False)
        """
        return self._shell.execute(line, session)

    def _check_unix_configuration(self) -> str:
        """
        Checks the properties of a shell listening on a Unix socket

        :return: The absolute path of the socket
        :raise ValueError: A TLS property is set: it can't apply to a Unix socket
        """
        # Refused rather than ignored: the owner would believe the connection is
        # encrypted and the clients authenticated by certificate
        if self._ca_file or self._cert_file or self._key_file or self._key_password:
            raise ValueError(f"The TLS properties cannot be used with {PROP_UNIX_PATH}")

        return os.path.abspath(os.fspath(cast(Any, self._unix_path)))

    @Validate
    def validate(self, _: pelix.framework.BundleContext) -> None:
        """
        Component validation
        """
        if self._unix_path:
            self._unix_path = self._check_unix_configuration()
            # Not used: the address and port properties keep what was configured
        elif not self._address:
            # Local host by default
            self._address = "localhost"

        try:
            self._port = int(self._port or 0)
            if self._port < 0 or self._port > 65535:
                # Invalid port value
                self._port = 0
        except (ValueError, TypeError):
            # Invalid port string: use a random port
            self._port = 0

        if not self._encoding:
            self._encoding = "utf-8"

        # Normalized into private copies: the property fields keep what was configured
        max_line_length = _to_limit(self._max_line_length, DEFAULT_MAX_LINE_LENGTH)
        self.__max_line_length = int(max_line_length) if max_line_length is not None else None
        self.__idle_timeout = _to_limit(self._idle_timeout, DEFAULT_IDLE_TIMEOUT)
        self.__login_timeout = _to_limit(self._login_timeout, DEFAULT_LOGIN_TIMEOUT)
        max_clients = _to_limit(self._max_clients, DEFAULT_MAX_CLIENTS)
        self.__max_clients = int(max_clients) if max_clients is not None else None

        if self._client_auth not in CLIENT_AUTH_MODES:
            raise ValueError(
                f"Invalid {PROP_CLIENT_AUTH}: {self._client_auth!r}. Use one of {', '.join(CLIENT_AUTH_MODES)}"
            )

        if self._cert_file and not self._unix_path:
            if self._client_auth == "none":
                if self._ca_file:
                    # Refused rather than ignored: the owner would believe certificates are checked
                    raise ValueError(f"pelix.shell.ssl.ca is set but {PROP_CLIENT_AUTH} is none")
            elif not self._ca_file:
                # Without an explicit authority chain, the certificates would be verified against
                # the system trust store, of which any authority could issue one
                raise ValueError(
                    "pelix.shell.ssl.cert is set without pelix.shell.ssl.ca: client certificates "
                    "can't be verified. Set pelix.shell.ssl.ca, or set "
                    f"{PROP_CLIENT_AUTH} to none to log in with passwords only."
                )

        # Start the server
        self._thread, self._server, self._server_flag = _create_server(
            self,
            self._address or "localhost",
            self._port or 0,
            self._cert_file,
            self._key_file,
            self._key_password.reveal() if self._key_password else None,
            self._ca_file,
            self.__max_clients,
            self._unix_path,
            _to_bool(self._unix_check_peer),
            self._client_auth,
        )

        if self._unix_path:
            _logger.info("RemoteShell validated on Unix socket: %s", self._unix_path)
        else:
            # Property update (if port was 0)
            self._port = self._server.socket.getsockname()[1]
            _logger.info("RemoteShell validated on port: %d", self._port)

    @Invalidate
    def invalidate(self, _: pelix.framework.BundleContext) -> None:
        """
        Component invalidation
        """
        # Stop the clients loops
        if self._server is not None:
            # The sessions ending from now on are closed gracefully, all within this delay
            cast(_ClientLimitMixin, self._server).graceful_deadline = (
                time.monotonic() + utilities.GRACEFUL_CLOSE_TIMEOUT
            )
            self._server_flag.set_value(False)

            # Shutdown the server
            self._server.shutdown()

            if self._thread is not None:
                self._thread.join(2)

            # Let the sessions say good bye and log their end, rather than being cut by
            # the end of the process
            remaining = cast(_ClientLimitMixin, self._server).wait_for_clients(STOP_TIMEOUT)
            if remaining:
                _logger.warning("RemoteShell stopped with %d session(s) still running a command", remaining)

            # Close the server socket (ignore errors)
            self._server.server_close()
            if self._unix_path:
                _logger.info("RemoteShell gone from Unix socket: %s", self._unix_path)
            else:
                _logger.info("RemoteShell gone from port: %d", self._port)

        # Clean up
        self._thread = None
        self._server = None


# ------------------------------------------------------------------------------


def _run_interpreter(variables: dict[str, Any], banner: str) -> None:
    """
    Runs a Python interpreter console and blocks until the user exits it.

    :param variables: Interpreters variables (locals)
    :param banner: Start-up banners
    """
    # Script-only imports
    import code

    try:
        import readline
        import rlcompleter

        readline.set_completer(rlcompleter.Completer(variables).complete)
        readline.parse_and_bind("tab: complete")
    except ImportError:
        # readline is not available: ignore
        pass

    # Start the console
    shell = code.InteractiveConsole(variables)
    shell.interact(banner)


def main(argv: list[str] | None = None) -> int:
    """
    Script entry point

    :param argv: Script arguments (None for sys.argv)
    :return: An exit code or None
    """
    # Prepare arguments
    parser = argparse.ArgumentParser(
        prog="pelix.shell.remote",
        parents=[make_common_parser()],
        description=f"Pelix Remote Shell ({'with' if HAS_SSL else 'without'} SSL support)",
    )

    # Remote shell options
    group = parser.add_argument_group("Remote Shell options")
    group.add_argument(
        "-a",
        "--address",
        default="localhost",
        help="The remote shell binding address",
    )
    group.add_argument(
        "-p",
        "--port",
        type=int,
        default=9000,
        help="The remote shell binding port",
    )
    group.add_argument(
        "--unix",
        metavar="PATH",
        help="Listen on this Unix socket (Linux and macOS) instead of an address and port: "
        "usable by the current user only, incompatible with the TLS options",
    )

    if HAS_SSL:
        # Remote Shell TLS options
        group = parser.add_argument_group("TLS Options")
        group.add_argument("--cert", help="Path to the server certificate file")
        group.add_argument(
            "--key",
            help="Path to the server key file (can be omitted if the key is in the certificate)",
        )
        group.add_argument(
            "--key-password",
            help="Password of the server key. Set to '-' for a password request.",
        )
        group.add_argument(
            "--ca-chain",
            help="Path to the CA chain file to authenticate clients (required with --cert, "
            "unless --client-auth is none)",
        )
        group.add_argument(
            "--client-auth",
            choices=tuple(CLIENT_AUTH_MODES),
            default="required",
            help="Client certificates: required, optional (else a password login) or none "
            "(password logins only). Default: required",
        )

    # Local options
    group = parser.add_argument_group("Local options")
    group.add_argument(
        "--no-input",
        action="store_true",
        help="Run without input (for daemon mode)",
    )

    # Parse them
    args = parser.parse_args(argv)
    if args.unix and HAS_SSL and any((args.cert, args.key, args.key_password, args.ca_chain)):
        parser.error("--unix cannot be used with the TLS options: TLS is not available on a Unix socket")

    # Handle arguments
    init = handle_common_arguments(args)

    # Set the initial bundles
    bundles = [
        "pelix.ipopo.core",
        "pelix.security.core",
        "pelix.shell.core",
        "pelix.shell.ipopo",
        "pelix.shell.remote",
    ]
    bundles.extend(init.bundles)

    # Start a Pelix framework
    framework = pelix.framework.create_framework(utilities.remove_duplicates(bundles), init.properties)
    framework.start()
    context = framework.get_bundle_context()

    # Instantiate configured components
    init.instantiate_components(framework.get_bundle_context())

    # Instantiate a Remote Shell, if necessary
    with use_ipopo(context) as ipopo:
        rshell_name = "remote-shell"
        try:
            ipopo.get_instance_details(rshell_name)
        except ValueError:
            # Component doesn't exist, we can instantiate it.
            if HAS_SSL:
                # Copy parsed arguments
                ca_chain = args.ca_chain
                cert = args.cert
                key = args.key
                client_auth = args.client_auth

                # Normalize the TLS key file password argument
                if args.key_password == "-":
                    import getpass

                    key_password = getpass.getpass(f"Password for {args.key or args.cert}: ")
                else:
                    key_password = args.key_password
            else:
                # SSL support is missing:
                # Ensure the SSL arguments are defined but set to None
                ca_chain = None
                cert = None
                key = None
                key_password = None
                client_auth = "required"

            # Setup the component
            rshell = cast(
                IPopoRemoteShell,
                ipopo.instantiate(
                    pelix.shell.FACTORY_REMOTE_SHELL,
                    rshell_name,
                    {
                        "pelix.shell.address": args.address,
                        "pelix.shell.port": args.port,
                        PROP_UNIX_PATH: args.unix,
                        "pelix.shell.ssl.ca": ca_chain,
                        "pelix.shell.ssl.cert": cert,
                        "pelix.shell.ssl.key": key,
                        "pelix.shell.ssl.key_password": key_password,
                        PROP_CLIENT_AUTH: client_auth,
                    },
                ),
            )

            # Avoid loose reference to the password
            del key_password

            # A refused configuration leaves the component erroneous, with nothing listening
            if ipopo.get_instance_details(rshell_name)["state"] == StoredInstance.ERRONEOUS:
                _logger.error("The remote shell could not start. Abandon.")
                framework.stop()
                return 1
        else:
            _logger.error(
                "A remote shell component (%s) is already configured. Abandon.",
                rshell_name,
            )
            framework.stop()
            return 1

    # Prepare a banner
    host, port = rshell.get_access()
    where = f"Unix socket {host}" if port is None else f"{host}:{port}"
    try:
        if args.no_input:
            # No input required: just print the access to the shell
            if port is None:
                print("Remote shell bound to:", where, file=sys.stderr)
            else:
                print("Remote shell bound to:", host, "- port:", port, file=sys.stderr)

            try:
                while not framework.wait_for_stop(1):
                    # Awake from wait every second to let KeyboardInterrupt
                    # exception to raise
                    pass
            except KeyboardInterrupt:
                print("Got Ctrl+C: exiting.", file=sys.stderr)
                return 127
        else:
            # Prepare interpreter variables
            variables = {
                "__name__": "__console__",
                "__doc__": None,
                "__package__": None,
                "framework": framework,
                "context": context,
                "use_ipopo": use_ipopo,
            }

            lines = "-" * 80
            banner = (
                f"{lines}\nPython interpreter with Pelix Remote Shell\n"
                f"Remote shell bound to: {where}\n{lines}\n"
                f"Python version: {sys.version}\n"
            )

            # Run an interpreter
            _run_interpreter(variables, banner)
    finally:
        # Stop the framework
        framework.stop()

    return 0


if __name__ == "__main__":
    # Run the entry point
    sys.exit(main())
