#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the remote shell

:author: Thomas Calmant
"""

import importlib.util
import pathlib
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from io import StringIO
from typing import Any
from unittest import mock

from pelix import utilities
from pelix.framework import BundleContext, Framework, FrameworkFactory, create_framework
from pelix.ipopo.constants import use_ipopo
from pelix.security import FACTORY_HTPASSWD, FACTORY_POLICY_FILE, PROP_HTPASSWD_FILE, PROP_POLICY_FILE
from pelix.shell import FACTORY_REMOTE_SHELL, RemoteShell, ShellService, beans
from pelix.utilities import to_bytes, to_str

if importlib.util.find_spec("subprocess") is None:
    raise unittest.SkipTest("subprocess module not available")

import subprocess

try:
    has_coverage = importlib.util.find_spec("coverage") is not None
except ImportError:
    has_coverage = False

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# "good", hashed with SHA-crypt over SHA-512
GOOD_SHA512 = (
    "$6$FGkY6bLp$FLRsAi6byimzKD0qdHddj.KT3zGYn0YAQb1fz92.0iRT7oOWSxlrqtRH5PsV2.O54EGWS.YTWcL/GI.oOsXnx."
)

ADMIN = ("admin", "good")
""" Login and password of the user start_security() grants every shell command """

SECURITY_BUNDLES = ("pelix.security.core", "pelix.security.htpasswd", "pelix.security.policy")
""" Bundles start_security() needs """

# ------------------------------------------------------------------------------


def start_security(context: BundleContext, folder: pathlib.Path) -> None:
    """
    Instantiates a password store with the ADMIN user, and a policy granting it every
    shell command, as a remote shell needs to accept a TCP client

    :param context: A bundle context of a framework with the SECURITY_BUNDLES
    :param folder: Where to write the password and policy files
    """
    (folder / ".htpasswd").write_text(f"{ADMIN[0]}:{GOOD_SHA512}\n")
    (folder / ".htpasswd").chmod(0o600)
    (folder / "policy.toml").write_text(
        f'[roles.admin]\nusers = ["{ADMIN[0]}"]\n\n[permissions]\nadmin = ["pelix.shell.admin"]\n'
    )
    with use_ipopo(context) as ipopo:
        ipopo.instantiate(FACTORY_HTPASSWD, "test-users", {PROP_HTPASSWD_FILE: str(folder / ".htpasswd")})
        ipopo.instantiate(FACTORY_POLICY_FILE, "test-policy", {PROP_POLICY_FILE: str(folder / "policy.toml")})


class ShellClient:
    """
    Simple client of the remote shell
    """

    def __init__(self, banner: str | None, ps1: str, fail: Callable[[str], None]) -> None:
        """
        Sets up the client
        """
        self._socket: socket.socket | None = None
        self._banner = banner
        self._ps1 = ps1
        self.fail = fail
        self.__wait_prompt = True

    def connect(self, access: tuple[str, int], login: tuple[str, str] | None = ADMIN) -> None:
        """
        Connects to the remote shell, and logs in if a login and a password are given
        """
        # Connect to the server
        self._socket = socket.create_connection(access)

        # Check the banner
        if self._banner:
            banner = to_str(self._socket.recv(len(self._banner)))
            if banner != self._banner:
                self.fail("Incorrect banner read from remote shell")

        if login is not None:
            for marker, answer in zip(("Login: ", "Password: "), login, strict=True):
                self.read_until(marker)
                self._socket.sendall(to_bytes(answer + "\n"))

    def read_until(self, marker: str) -> str:
        """
        Reads up to a marker the server writes before waiting for input

        :return: What was read, marker included
        """
        assert self._socket is not None
        data = ""
        while marker not in data:
            raw = self._socket.recv(4096)
            if not raw:
                self.fail(f"Connection closed before {marker!r}: {data!r}")
            data += to_str(raw)
        return data

    def close(self) -> None:
        """
        Close the connection
        """
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def wait_prompt(self, raise_error: bool = True) -> str:
        """
        Waits for the prompt to be read
        """
        assert self._socket is not None

        data = ""
        # Wait for the prompt
        for _ in range(1, 10):
            raw = self._socket.recv(4096)
            if not raw:
                self.fail("Connection closed by remote shell")

            spared = to_str(raw)
            if self._ps1 in spared:
                # Found it
                data += spared[: spared.index(self._ps1)]
                break
            else:
                # Prompt not yet found
                data += spared
        else:
            # Prompt not found
            if raise_error:
                self.fail("Didn't get the prompt")

        return data

    def run_command(self, command: str, disconnect: bool = False) -> str | None:
        """
        Runs a command on the remote shell
        """
        assert self._socket is not None

        # Wait for the first prompt
        if self.__wait_prompt:
            self.wait_prompt()
            self.__wait_prompt = False

        # Run the command
        self._socket.send(to_bytes(command + "\n"))

        # Disconnect if required
        if disconnect:
            self.close()
            return None

        # Get its result
        data = self.wait_prompt(False)
        return data.strip()


# ------------------------------------------------------------------------------


class RemoteShellStandaloneTest(unittest.TestCase):
    """
    Tests the remote shell when started as a script
    """

    def test_remote_main(self) -> None:
        """
        Tests the remote shell 'main' method
        """
        # Get shell PS1
        import pelix.shell.core

        ps1 = pelix.shell.core._ShellService.PS1

        # Start the remote shell process, on a random port
        args = [sys.executable, "-m"]
        if has_coverage:
            args += ["coverage", "run", "-m"]
        args += ["pelix.shell.remote", "-a", "127.0.0.1", "-p", "0"]
        process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert process.stderr is not None

        # Wait for the interactive console banner to report the bound port
        # (see pelix.shell.remote.main(): interact() writes it to stderr)
        # The trailing "\n" ensures the whole number was read, not just its first digit
        port_re = re.compile(r"Remote shell bound to: [^:\n]+:(\d+)\r?\n")
        port = None
        got = ""
        banner_timer = threading.Timer(10, process.terminate)
        banner_timer.start()
        while port is None:
            char = to_str(process.stderr.read(1))
            if not char:
                output = to_str(process.stderr.read())
                self.fail(f"Process exited before printing its port (rc={process.returncode})\n{output}")
            got += char
            match = port_re.search(got)
            if match:
                port = int(match.group(1))
        banner_timer.cancel()

        client = ShellClient(None, ps1, self.fail)
        try:
            # A TCP client must log in: no user is configured, so nobody can
            client.connect(("127.0.0.1", port), login=None)
            client.read_until("Login: ")

            # Good enough: stop there
            client.close()

            # Avoid being blocked...
            timer = threading.Timer(5, process.terminate)
            timer.start()

            # Stop the interpreter with a result code
            rc_code = 42
            stop_line = f"import sys; sys.exit({rc_code})"
            process.communicate(to_bytes(stop_line))

            # We should be good
            timer.cancel()

            # Check result code
            self.assertEqual(process.returncode, rc_code)

            # The ShellClient must fail a new connection
            self.assertRaises(IOError, client.connect, ("localhost", port))
        finally:
            # Close connection
            client.close()

            try:
                # Kill it in any case
                process.terminate()
                process.wait(1)
            except OSError:
                # Process was already stopped
                pass


# ------------------------------------------------------------------------------


class RemoteShellTest(unittest.TestCase):
    """
    Tests the remote shell by comparing local and remote outputs
    """

    framework: Framework
    shell: ShellService
    remote: RemoteShell

    def setUp(self) -> None:
        """
        Starts a framework and install the shell bundle
        """
        # Start the framework
        self.framework = create_framework(
            ("pelix.ipopo.core", "pelix.shell.core", "pelix.shell.remote", *SECURITY_BUNDLES)
        )
        self.framework.start()
        context = self.framework.get_bundle_context()
        folder = pathlib.Path(tempfile.mkdtemp(prefix="ipopo-tests-shell-remote"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        start_security(context, folder)
        # Get the core shell service
        svc_ref = context.get_service_reference(ShellService)
        assert svc_ref is not None
        self.shell = context.get_service(svc_ref)

        # Start the remote shell
        with use_ipopo(context) as ipopo:
            self.remote = ipopo.instantiate(
                FACTORY_REMOTE_SHELL,
                "remoteShell",
                {"pelix.shell.address": "127.0.0.1", "pelix.shell.port": 0},
            )

    def tearDown(self) -> None:
        """
        Cleans up the framework
        """
        self.framework.stop()
        FrameworkFactory.delete_framework()
        self.remote = None
        self.shell = None
        self.framework = None  # type: ignore

    def _run_local_command(self, command: str, *args: Any) -> str:
        """
        Runs the given command and returns the output stream
        """
        # String output
        str_output = StringIO()

        # Format command
        if args:
            command = command.format(*args)

        # Run command
        session = beans.ShellSession(beans.IOHandler(None, str_output), trusted=True)
        self.shell.execute(command, session)
        return str_output.getvalue().strip()

    def testClientThread(self) -> None:
        """
        The thread handling a client must be named after it and be a daemon,
        both being applied by ThreadingMixIn.process_request()
        """
        port = self.remote.get_access()[1]
        prefix = f"RemoteShell-{port}-Client-"

        client = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)
        try:
            client.connect(self.remote.get_access())

            # Run a command to be sure the client is being handled
            client.run_command("bl")

            threads = [thread for thread in threading.enumerate() if thread.name.startswith(prefix)]
            self.assertEqual(len(threads), 1, f"Expected one thread named {prefix}*, got {threads}")

            # The remote shell doesn't wait for its clients when it is stopped
            self.assertTrue(threads[0].daemon, "The client threads must be daemons")
        finally:
            # Close the client in any case
            client.close()

    def testCoreVsRemoteCommands(self) -> None:
        """
        Tests the output of commands, through the shell service and the remote
        shell
        """
        # Create a client
        client = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)
        try:
            client.connect(self.remote.get_access())
            for command in ("bl", "bd 0", "sl", "sd 1"):
                # Get local & remote outputs
                local_output = self._run_local_command(command)
                remote_output = client.run_command(command)

                # Compare them
                self.assertEqual(remote_output, local_output)
        finally:
            # Close the client in any case
            client.close()

    def testRemoteVsRemoteCommands(self) -> None:
        """
        Tests the output for two clients
        """
        # Create clients
        client_1 = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)
        client_2 = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)

        try:
            # Connect them to the remote shell
            client_1.connect(self.remote.get_access())
            client_2.connect(self.remote.get_access())

            for command in ("bl", "bd 0", "sl", "sd 1"):
                # Get clients outputs
                client_1_output = client_1.run_command(command)
                client_2_output = client_2.run_command(command)

                # Compare them
                self.assertEqual(client_1_output, client_2_output)
        finally:
            # Close the client in any case
            client_1.close()
            client_2.close()

    def testDualRemoteShell(self) -> None:
        """
        Tests with a second remote shell component
        """
        # Start the remote shell, on a random port
        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            remote_2 = ipopo.instantiate(
                FACTORY_REMOTE_SHELL,
                "remoteShell_2",
                {"pelix.shell.address": "127.0.0.1", "pelix.shell.port": 0},
            )

        # Accesses should be different
        self.assertNotEqual(self.remote.get_access(), remote_2.get_access())

        # Create clients
        client_1 = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)
        client_2 = ShellClient(remote_2.get_banner(), remote_2.get_ps1(), self.fail)

        try:
            # Connect them to the remote shell
            client_1.connect(self.remote.get_access())
            client_2.connect(remote_2.get_access())

            for command in ("bl", "bd 0", "sl", "sd 1"):
                # Get clients outputs
                client_1_output = client_1.run_command(command)
                client_2_output = client_2.run_command(command)

                # Compare them
                self.assertEqual(client_1_output, client_2_output)
        finally:
            # Close the client in any case
            client_1.close()
            client_2.close()

    def testInvalidConfiguration(self) -> None:
        """
        Tests the instantiation of the remote shell with invalid port
        """
        import logging

        logging.basicConfig(level=logging.DEBUG)

        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            # Check invalid ports
            for port in (-1, 100000, "-100", "65536", "Abc", None):
                remote = ipopo.instantiate(
                    FACTORY_REMOTE_SHELL, "remoteShell_test", {"pelix.shell.port": port}
                )

                # Check that the port is in a valid range
                self.assertGreater(remote.get_access()[1], 0)
                self.assertLess(remote.get_access()[1], 65536)
                ipopo.kill("remoteShell_test")

            # Check empty addresses
            for address in (None, ""):
                remote = ipopo.instantiate(
                    FACTORY_REMOTE_SHELL,
                    "remoteShell_test",
                    {"pelix.shell.address": address, "pelix.shell.port": 0},
                )

                # Check that the address has been selected anyway
                self.assertTrue(remote.get_access()[0])
                ipopo.kill("remoteShell_test")

    def testGracefulClose(self) -> None:
        """
        At the stop of the shell, the server reads until the client ends its session,
        instead of resetting the connection on what the client sends meanwhile. A
        session ended by the client is closed as before.
        """
        for stop in (False, True):
            with self.subTest(stop=stop):
                if stop:
                    # The previous sub-test killed the component
                    with use_ipopo(self.framework.get_bundle_context()) as ipopo:
                        self.remote = ipopo.instantiate(
                            FACTORY_REMOTE_SHELL,
                            "remoteShell",
                            {"pelix.shell.address": "127.0.0.1", "pelix.shell.port": 0},
                        )

                client = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)
                killer = threading.Thread(target=self._kill_remote)
                with mock.patch.object(
                    utilities, "close_gracefully", wraps=utilities.close_gracefully
                ) as spy:
                    try:
                        client.connect(self.remote.get_access())
                        client.wait_prompt()
                        sock = client._socket
                        assert sock is not None
                        if stop:
                            killer.start()
                        else:
                            sock.sendall(b"exit\n")

                        # Up to the end of the session
                        while sock.recv(4096):
                            pass

                        if stop:
                            # Closed at once, the server would answer this with a reset, failing
                            # the next send
                            sock.sendall(b"late\n")
                            time.sleep(0.2)
                            sock.sendall(b"more")
                            sock.shutdown(socket.SHUT_WR)
                            self.assertEqual(sock.recv(4096), b"")
                    finally:
                        client.close()
                        if stop:
                            killer.join(10)
                        else:
                            self._kill_remote()

                    self.assertEqual(spy.call_count, 1 if stop else 0)

    def _kill_remote(self) -> None:
        """
        Kills the remote shell component
        """
        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            ipopo.kill("remoteShell")

    def testClientDisconnect(self) -> None:
        """
        Tests the behavior of the server when a client disconnects before
        reading results
        """
        # Create clients
        client_1 = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)
        client_2 = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)

        try:
            # Connect them to the remote shell
            client_1.connect(self.remote.get_access())
            client_2.connect(self.remote.get_access())

            # Run commands
            client_1.run_command("bl")
            first_output = client_2.run_command("bl")

            # Disconnect when running command (this might print/log an error)
            client_1.run_command("bl", True)
            second_output = client_2.run_command("bl")

            # Ensure that the results are not modified by the error
            self.assertEqual(second_output, first_output)
        finally:
            # Close clients
            client_2.close()
            client_1.close()

    def testClientInactive(self) -> None:
        """
        Inactive client test: no packet sent during 1 second
        """
        # Create a client
        client = ShellClient(self.remote.get_banner(), self.remote.get_ps1(), self.fail)
        try:
            client.connect(self.remote.get_access())

            # Wait a little (server poll time is 0.5s)
            time.sleep(1)

            # Send a command
            local_output = self._run_local_command("bl")
            remote_output = client.run_command("bl")

            # Compare them
            self.assertEqual(remote_output, local_output)
        finally:
            # Close the client
            client.close()
