#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Common parser for shell implementations

:author: Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0
:version: 3.3.0
:status: Alpha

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

import collections
import contextlib
import importlib
import inspect
import logging
import shlex
import string
import sys
import threading
import uuid
from collections.abc import Callable, Generator
from typing import TYPE_CHECKING, Any

from pelix.constants import BundleException
from pelix.security import Authorization, Permission, SecurityError, Subject, get_current_subject, run_as
from pelix.shell import (
    ATTR_PERMISSION,
    PERMISSION_ADMIN,
    PERMISSION_DEBUG,
    PERMISSION_READ,
    CommandPermission,
    ShellCommandMethod,
    beans,
)
from pelix.shell.completion import ATTR_COMPLETERS, CompletionInfo
from pelix.utilities import get_method_arguments, to_str

if TYPE_CHECKING:
    from pelix.framework import Framework

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["DEFAULT_NAMESPACE", "Shell"]

# ------------------------------------------------------------------------------

DEFAULT_NAMESPACE = "default"
""" Default command name space: default """

# ------------------------------------------------------------------------------


def _find_assignment(arg_token: str) -> int:
    """
    Find the first non-escaped assignment in the given argument token.
    Returns -1 if no assignment was found.

    :param arg_token: The argument token
    :return: The index of the first assignment, or -1
    """
    idx = arg_token.find("=")
    while idx != -1:
        if idx != 0 and arg_token[idx - 1] != "\\":
            # No escape character
            return idx

        idx = arg_token.find("=", idx + 1)

    # No assignment found
    return -1


class _ArgTemplate(string.Template):
    """
    Argument string template class
    """

    idpattern = r"[_a-z\?][_a-z0-9\.]*"


def _make_args(
    args_list: list[str], session: beans.ShellSession, fw_props: dict[str, Any]
) -> tuple[list[str], dict[str, str]]:
    """
    Converts the given list of arguments into a list (args) and a
    dictionary (kwargs).
    All arguments with an assignment are put into kwargs, others in args.

    :param args_list: The list of arguments to be treated
    :param session: The current shell session
    :return: The (arg_token, kwargs) tuple.
    """
    args = []
    kwargs = {}

    for arg_token in args_list:
        idx = _find_assignment(arg_token)
        if idx != -1:
            # Assignment
            key = arg_token[:idx]
            value = arg_token[idx + 1 :]
            kwargs[key] = value
        else:
            # Direct argument
            args.append(arg_token)

    # Prepare the dictionary of variables
    variables: dict[str, Any] = collections.defaultdict(str)
    variables.update(fw_props)
    variables.update(session.variables)

    # Replace variables
    args = [_ArgTemplate(arg).safe_substitute(variables) for arg in args]
    kwargs = {key: _ArgTemplate(value).safe_substitute(variables) for key, value in kwargs.items()}
    return args, kwargs


def _required_permission(method: ShellCommandMethod) -> Permission | None:
    """
    Returns the permission a command declared with ``CommandPermission``

    :param method: The command method
    :return: The permission, None for a command anyone can run
    """
    permission = getattr(method, ATTR_PERMISSION, PERMISSION_ADMIN)
    if permission is None or isinstance(permission, Permission):
        return permission

    # Not a declaration, e.g. a proxy answering any attribute: the safe default
    return PERMISSION_ADMIN


def _split_ns_command(cmd_token: str) -> tuple[str, str]:
    """
    Extracts the name space and the command name of the given command token.

    :param cmd_token: The command token
    :return: The extracted (name space, command) tuple
    """
    namespace = None
    cmd_split = cmd_token.split(".", 1)
    if len(cmd_split) == 1:
        # No name space given
        command = cmd_split[0]
    else:
        # Got a name space and a command
        namespace = cmd_split[0]
        command = cmd_split[1]

    if not namespace:
        # No name space given: given an empty one
        namespace = ""

    # Use lower case values only
    return namespace.lower(), command.lower()


# ------------------------------------------------------------------------------


class Shell:
    """
    A simple shell, based on shlex.

    Allows the use of name spaces.
    """

    PS1: str = "$ "
    """ Shell prompt """

    BANNER: str = "** Shell prompt **\n"
    """ Shell banner """

    def __init__(self, framework: "Framework", logname: str | None = None) -> None:
        """
        Sets up members

        :param framework: The Pelix Framework instance
        :param logname: Custom name for the shell logger
        """
        # Copied on write, under the lock: the sessions read it from their own threads,
        # while the providers come and go
        self._commands: dict[str, dict[str, ShellCommandMethod]] = {}
        self._commands_lock = threading.Lock()
        self._framework = framework
        self._logger = logging.getLogger(logname or __name__)

        # Register the help command
        self.register_command(None, "help", self.print_help)
        self.register_command(None, "?", self.print_help)

        # Basic commands
        self.register_command(None, "echo", self.echo)
        self.register_command(None, "quit", self.quit)
        self.register_command(None, "exit", self.quit)

        # Variable commands
        self.register_command(None, "set", self.var_set)
        self.register_command(None, "unset", self.var_unset)

        # File commands
        self.register_command(None, "run", self.run_file)

    def get_banner(self) -> str:
        """
        Returns the Shell banner
        """
        return self.BANNER

    def get_ps1(self) -> str:
        """
        Returns the PS1, the basic shell prompt
        """
        return self.PS1

    def register_command(self, namespace: str | None, command: str, method: ShellCommandMethod) -> bool:
        """
        Registers the given command to the shell.

        The namespace can be None, empty or "default"

        :param namespace: The command name space.
        :param command: The shell name of the command
        :param method: The method to call
        :return: True if the method has been registered, False if it was already known or invalid
        """
        if method is None:
            self._logger.error("No method given for %s.%s", namespace, command)
            return False

        # Store everything in lower case
        namespace = (namespace or "").strip().lower()
        command = (command or "").strip().lower()

        if not namespace:
            namespace = DEFAULT_NAMESPACE

        if not command:
            self._logger.error("No command name given")
            return False

        with self._commands_lock:
            space = self._commands.get(namespace, {})
            if command in space:
                self._logger.error("Command already registered: %s.%s", namespace, command)
                return False

            self._commands = {**self._commands, namespace: {**space, command: method}}
        return True

    def get_command_completers(self, namespace: str, command: str) -> CompletionInfo | None:
        """
        Returns the completer method associated to the given command, or None

        :param namespace: The command name space.
        :param command: The shell name of the command
        :return: A CompletionConfiguration object
        :raise KeyError: Unknown command or name space
        """
        # Find the method (can raise a KeyError)
        method = self._commands[namespace][command]

        # Return the completer, if any
        return getattr(method, ATTR_COMPLETERS, None)

    def unregister(self, namespace: str, command: str | None = None) -> bool:
        """
        Unregisters the given command. If command is None, the whole name space
        is unregistered.

        :param namespace: The command name space.
        :param command: The shell name of the command, or None
        :return: True if the command was known, else False
        """
        if not namespace:
            namespace = DEFAULT_NAMESPACE

        namespace = namespace.strip().lower()
        with self._commands_lock:
            commands = dict(self._commands)
            if namespace not in commands:
                self._logger.warning("Unknown name space: %s", namespace)
                return False

            if command is not None:
                # Remove the command
                command = command.strip().lower()
                space = dict(commands[namespace])
                if space.pop(command, None) is None:
                    self._logger.warning("Unknown command: %s.%s", namespace, command)
                    return False

                # Remove the name space if necessary
                if space:
                    commands[namespace] = space
                else:
                    del commands[namespace]
            else:
                # Remove the whole name space
                del commands[namespace]

            self._commands = commands
        return True

    def __find_command_ns(self, command: str) -> list[str]:
        """
        Returns the name spaces where the given command named is registered.
        If the command exists in the default name space, the returned list will
        only contain the default name space.
        Returns an empty list of the command is unknown

        :param command: A command name
        :return: A list of name spaces
        """
        # Look for the spaces where the command name appears
        namespaces: list[str] = []
        for namespace, commands in self._commands.items():
            if command in commands:
                namespaces.append(namespace)

        # Sort name spaces
        namespaces.sort()

        # Default name space must always come first
        try:
            namespaces.remove(DEFAULT_NAMESPACE)
            namespaces.insert(0, DEFAULT_NAMESPACE)
        except ValueError:
            # Default name space wasn't present
            pass

        return namespaces

    def get_namespaces(self) -> list[str]:
        """
        Retrieves the list of known name spaces (without the default one)

        :return: The list of known name spaces
        """
        namespaces = list(self._commands.keys())
        namespaces.remove(DEFAULT_NAMESPACE)
        namespaces.sort()
        return namespaces

    def get_commands(self, namespace: str | None) -> list[str]:
        """
        Retrieves the commands of the given name space. If *namespace* is None
        or empty, it retrieves the commands of the default name space

        :param namespace: The commands name space
        :return: A list of commands names
        """
        if not namespace:
            # Default name space:
            namespace = DEFAULT_NAMESPACE

        try:
            namespace.strip().lower()
            commands = list(self._commands[namespace].keys())
            commands.sort()
            return commands
        except KeyError:
            # Unknown name space
            return []

    def get_ns_commands(self, cmd_name: str) -> list[tuple[str, str]]:
        """
        Retrieves the possible name spaces and commands associated to the given
        command name.

        :param cmd_name: The given command name
        :return: A list of 2-tuples (name space, command)
        :raise ValueError: Unknown command name
        """
        namespace, command = _split_ns_command(cmd_name)
        if not namespace:
            # Name space not given, look for the commands
            spaces = self.__find_command_ns(command)
            if not spaces:
                # Unknown command
                raise ValueError(f"Unknown command {command}")

            # Return a sorted list of tuples
            return sorted((namespace, command) for namespace in spaces)

        # Single match
        return [(namespace, command)]

    def get_ns_command(self, cmd_name: str) -> tuple[str, str]:
        """
        Retrieves the name space and the command associated to the given
        command name.

        :param cmd_name: The given command name
        :return: A 2-tuple (name space, command)
        :raise ValueError: Unknown command name
        """
        namespace, command = _split_ns_command(cmd_name)
        if not namespace:
            # Name space not given, look for the command
            spaces = self.__find_command_ns(command)
            if not spaces:
                # Unknown command
                raise ValueError(f"Unknown command {command}")

            if len(spaces) > 1:
                # Multiple possibilities
                if spaces[0] == DEFAULT_NAMESPACE:
                    # Default name space has priority
                    namespace = DEFAULT_NAMESPACE
                else:
                    # Ambiguous name
                    raise ValueError(
                        f"Multiple name spaces for command '{command}': {', '.join(sorted(spaces))}"
                    )
            else:
                # Use the found name space
                namespace = spaces[0]

        # Command found
        return namespace, command

    def execute(self, cmdline: str, session: beans.ShellSession | None = None) -> bool:
        """
        Executes the command corresponding to the given line

        :param cmdline: Command line to parse
        :param session: Current shell session
        :return: True if command succeeded, else False
        """
        if session is None:
            # Default session: not trusted, as the line may come from anywhere
            session = beans.ShellSession(beans.IOHandler(sys.stdin, sys.stdout), {})

        assert isinstance(session, beans.ShellSession)

        # Split the command line
        if not cmdline:
            return False

        # Convert the line into a string
        cmdline = to_str(cmdline)

        try:
            line_split = shlex.split(cmdline, True, True)
        except ValueError as ex:
            session.write_line(f"Error reading line: {ex}")
            return False

        if not line_split:
            return False

        try:
            # Extract command information
            namespace, command = self.get_ns_command(line_split[0])
        except ValueError as ex:
            # Unknown command: a remote client doesn't learn which name spaces define it
            session.write_line(str(ex) if session.trusted else f"Unknown command {line_split[0]}")
            return False

        # Get the content of the name space
        space = self._commands.get(namespace, None)
        if not space:
            session.write_line(
                f"Unknown name space {namespace}" if session.trusted else f"Unknown command {line_split[0]}",
            )
            return False

        # Get the method object
        method = space.get(command, None)
        if method is None:
            session.write_line(
                f"Unknown command: {namespace}.{command}"
                if session.trusted
                else f"Unknown command {line_split[0]}"
            )
            return False

        subject = self.__authorize(session, method, f"{namespace}.{command}")
        if subject is None:
            # Same answer as an unknown command: the help doesn't list it either
            session.write_line(f"Unknown command {line_split[0]}")
            return False

        # Framework properties may hold secrets: only a local session can expand them
        args, kwargs = _make_args(
            line_split[1:], session, self._framework.get_properties() if session.trusted else {}
        )
        try:
            # Execute it, as the subject the security decorators and nested commands check
            with run_as(subject):
                result = method(session, *args, **kwargs)

            # Store the result as $?
            if result is not None:
                session.set(beans.RESULT_VAR_NAME, result)

            # 0, None are considered as success, so don't use not nor bool
            return result is not False
        except TypeError as ex:
            # Invalid arguments... or an error inside the command, whose message only
            # shows with the debug permission, like the others
            self._logger.error("Error calling %s.%s: %s", namespace, command, ex)
            if session.trusted or self.__is_permitted(PERMISSION_DEBUG, subject):
                session.write_line(f"Invalid method call: {ex}")
            else:
                session.write_line("Invalid method call")
            self.__print_namespace_help(session, namespace, space, command)
            return False
        except SecurityError as ex:
            # Refused by a security decorator: what the user needs to know, and no more
            self._logger.warning("%s.%s refused to %s: %s", namespace, command, subject.name, ex)
            session.write_line(f"{type(ex).__name__}: {ex}")
            return False
        except Exception as ex:
            # The message of an error may describe the server and the data it handles
            error_id = uuid.uuid4().hex
            self._logger.exception("Error %s calling %s.%s", error_id, namespace, command)
            if session.trusted or self.__is_permitted(PERMISSION_DEBUG, subject):
                session.write_line(f"{type(ex).__name__}: {ex}")
            else:
                session.write_line(f"Error running the command. Error ID: {error_id}")
            return False
        finally:
            # Try to flush in any case
            try:
                session.flush()
            except OSError:
                pass

    @contextlib.contextmanager
    def __use_authorization(self) -> Generator[Authorization | None, None, None]:
        """
        Looks up the authorization service for one decision.

        Never kept across commands: a session must not keep using a service whose
        bundle was stopped or updated.

        :return: The authorization service, or None if there is none
        """
        context = self._framework.get_bundle_context()
        reference = context.get_service_reference(Authorization)
        if reference is None:
            yield None
            return

        try:
            yield context.get_service(reference)
        finally:
            with contextlib.suppress(BundleException):
                context.unget_service(reference)

    def __is_permitted(self, permission: Permission, subject: Subject) -> bool:
        """
        Tells whether a subject holds a permission. Without an authorization service, or
        if it fails, nothing is permitted.

        :param permission: The requested permission
        :param subject: The subject to check
        :return: True if the permission is granted
        """
        with self.__use_authorization() as authorization:
            if authorization is None:
                return False

            try:
                return authorization.is_permitted(permission, subject)
            except Exception:
                self._logger.exception("Error checking the %s permission: denying", permission)
                return False

    def _can_run(self, session: beans.ShellSession, method: ShellCommandMethod) -> bool:
        """
        Tells whether the current subject may run a command in a session, without
        reporting a denial: for the listing of the help

        :param session: The shell session
        :param method: The command method
        :return: True if the command can be run
        """
        if session.trusted:
            return True

        permission = _required_permission(method)
        if permission is None:
            return True

        subject = get_current_subject()
        return self.__is_permitted(permission, subject) or (
            permission != PERMISSION_ADMIN and self.__is_permitted(PERMISSION_ADMIN, subject)
        )

    def __can_run_any(self, session: beans.ShellSession, space: dict[str, ShellCommandMethod]) -> bool:
        """
        Tells whether the session can run at least one command of a name space

        :param session: The shell session
        :param space: The commands of the name space
        :return: True if one of its commands can be run
        """
        return any(self._can_run(session, method) for method in space.values())

    def __authorize(
        self, session: beans.ShellSession, method: ShellCommandMethod, name: str
    ) -> Subject | None:
        """
        Decides whether a session may run a command.

        The subject of an authenticated session is rebuilt for each command, so that a
        removed group or role applies at once, without a new login.

        :param session: The shell session
        :param method: The command method
        :param name: The qualified name of the command, for the logs
        :return: The subject to run the command as, or None if it is refused
        """
        subject = session.subject
        if session.trusted:
            return subject

        permission = _required_permission(method)
        if permission is None:
            return subject

        if subject.authenticated:
            try:
                # Looked up at each call: when its bundle is reinstalled, the module is reloaded
                core = importlib.import_module("pelix.security.core")
                subject = core.restore_subject(
                    subject.name,
                    dict(subject.attributes),
                    method=subject.method,
                    transport=subject.transport,
                    peer_address=subject.peer_address,
                    client_address=subject.client_address,
                )
            except Exception:
                self._logger.exception("Error refreshing the subject %s: denying %s", subject.name, name)
                return None

        with run_as(subject):
            if self._can_run(session, method):
                return subject

        self._logger.warning(
            "Denied %s to %s (%s), which lacks the %s permission",
            name,
            subject.name,
            subject.transport or "unknown transport",
            permission,
        )
        with self.__use_authorization() as authorization, contextlib.suppress(Exception):
            if authorization is not None:
                # Only to post the audit event of the denial
                authorization.check_permitted(permission, subject)

        return None

    @staticmethod
    def __extract_help(method: Callable[..., Any]) -> tuple[str, str]:
        """
        Formats the help string for the given method

        :param method: The method to document
        :return: A tuple: (arguments list, documentation line)
        """
        if method is None:
            return "", "(No associated method)"

        # Get the arguments
        arg_spec = get_method_arguments(method)

        # Ignore the session argument
        start_arg = 1

        # Compute the number of arguments with default value
        if arg_spec.defaults is not None:
            nb_optional = len(arg_spec.defaults)

            # Let the mandatory arguments as they are
            args = [f"<{arg}>" for arg in arg_spec.args[start_arg:-nb_optional]]

            # Add the other arguments
            for name, value in zip(arg_spec.args[-nb_optional:], arg_spec.defaults[-nb_optional:]):
                if value is not None:
                    args.append(f"[<{name}>={value}]")
                else:
                    args.append(f"[<{name}>]")
        else:
            # All arguments are mandatory
            args = [f"<{arg}>" for arg in arg_spec.args[start_arg:]]

        # Extra arguments
        if arg_spec.keywords:
            args.append("[<property=value> ...]")

        if arg_spec.varargs:
            args.append(f"[<{arg_spec.varargs} ...>]")

        # Get the documentation string
        doc = inspect.getdoc(method) or "(Documentation missing)"
        return " ".join(args), " ".join(doc.split())

    def __print_command_help(
        self, session: beans.ShellSession, cmd_name: str, method: ShellCommandMethod
    ) -> None:
        """
        Prints the documentation of the given command

        :param session: Session handler
        :param cmd_name: Name of the command
        :param method: The command method
        """
        # Extract documentation
        args, doc = self.__extract_help(method)

        # Print the command name, and its arguments
        if args:
            session.write_line("- {0} {1}", cmd_name, args)
        else:
            session.write_line("- {0}", cmd_name)

        # Print the documentation line
        session.write_line("\t\t{0}", doc)

    def __print_namespace_help(
        self,
        session: beans.ShellSession,
        namespace: str,
        space: dict[str, ShellCommandMethod],
        cmd_name: str | None = None,
    ) -> None:
        """
        Prints the documentation of all the commands in the given name space,
        or only of the given command

        :param session: Session Handler
        :param namespace: Name space of the command
        :param space: The commands of the name space
        :param cmd_name: Name of the command to show, None to show them all
        """
        session.write_line(f"=== Name space '{namespace}' ===")

        # Get all commands in this name space
        if cmd_name is None:
            names = sorted(name for name, method in space.items() if self._can_run(session, method))
        else:
            names = [cmd_name]

        first_cmd = True
        for command in names:
            if not first_cmd:
                # Print an empty line
                session.write_line("\n")

            self.__print_command_help(session, command, space[command])
            first_cmd = False

    @CommandPermission(PERMISSION_READ)
    def print_help(self, session: beans.ShellSession, command: str | None = None) -> Any:
        """
        Prints the available methods and their documentation, or the
        documentation of the given command.
        """
        # A single state of the commands, whatever the providers do meanwhile
        commands = self._commands
        if command:
            # Single command mode
            if command in commands and self.__can_run_any(session, commands[command]):
                # Argument is a name space
                self.__print_namespace_help(session, command, commands[command])
                was_namespace = True
            else:
                was_namespace = False

            # Also print the name of matching commands, which the session can run
            try:
                # Extract command name space and name
                possibilities = [
                    (namespace, cmd_name)
                    for namespace, cmd_name in self.get_ns_commands(command)
                    if cmd_name in commands.get(namespace, {})
                    and self._can_run(session, commands[namespace][cmd_name])
                ]
                if not possibilities:
                    raise ValueError(f"Unknown command {command}")
            except ValueError as ex:
                # Unknown command
                if not was_namespace:
                    # ... and no name space were matching either -> error
                    session.write_line(str(ex))
                    return False
            else:
                # Print the help of the found command
                if was_namespace:
                    # Give some space
                    session.write_line("\n\n")

                for namespace, cmd_name in possibilities:
                    self.__print_namespace_help(session, namespace, commands[namespace], cmd_name)
        else:
            # Get all name spaces with a command the session can run
            namespaces = sorted(
                namespace
                for namespace in commands
                if namespace != DEFAULT_NAMESPACE and self.__can_run_any(session, commands[namespace])
            )
            namespaces.insert(0, DEFAULT_NAMESPACE)

            first_ns = True
            for namespace in namespaces:
                if not first_ns:
                    # Add empty lines
                    session.write_line("\n\n")

                # Print the help of all commands
                self.__print_namespace_help(session, namespace, commands.get(namespace, {}))
                first_ns = False

        return None

    @staticmethod
    @CommandPermission(PERMISSION_READ)
    def echo(session: beans.ShellSession, *words: str) -> None:
        """
        Echoes the given words
        """
        session.write_line(" ".join(words))

    @staticmethod
    @CommandPermission(None)
    def quit(session: beans.ShellSession) -> None:
        """
        Stops the current shell session (raises a KeyboardInterrupt exception)
        """
        # Ends the client session in the remote shell, the process in the console
        session.write_line("Closing the shell session")
        raise KeyboardInterrupt()

    @CommandPermission(PERMISSION_READ)
    def var_set(self, session: beans.ShellSession, **kwargs: Any) -> None:
        """
        Sets the given variables or prints the current ones. "set answer=42"
        """
        if not kwargs:
            for name, value in session.variables.items():
                session.write_line(f"{name}={value}")
        else:
            for name, value in kwargs.items():
                name = name.strip()
                session.set(name, value)
                session.write_line(f"{name}={value}")

    @staticmethod
    @CommandPermission(PERMISSION_READ)
    def var_unset(session: beans.ShellSession, name: str) -> Any:
        """
        Unsets the given variable
        """
        name = name.strip()
        try:
            session.unset(name)
            session.write_line(f"Variable {name} unset.")
        except KeyError:
            session.write_line(f"Unknown variable: {name}")
            return False

        return None

    def run_file(self, session: beans.ShellSession, filename: str) -> Any:
        """
        Runs the given "script" file
        """
        try:
            with open(filename, encoding="utf8") as filep:
                for lineno, line in enumerate(filep):
                    line = line.strip()
                    if not line or line.startswith("#"):
                        # Ignore comments and empty lines
                        continue

                    # Print out the executed line
                    session.write_line("[{0:02d}] >> {1}", lineno, line)

                    # Execute the line
                    if not self.execute(line, session):
                        session.write_line("Command at line {0} failed. Abandon.", lineno + 1)
                        return False

                session.write_line("Script execution succeeded")
        except OSError as ex:
            session.write_line("Error reading file {0}: {1}", filename, ex)
            return False

        return None
