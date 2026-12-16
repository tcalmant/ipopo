#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Utility methods and decorators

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

import collections
import contextlib
import functools
import inspect
import io
import logging
import socket
import sys
import threading
import time
import traceback
from collections.abc import Callable, Generator, Iterable, Iterator
from types import TracebackType
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    AnyStr,
    Concatenate,
    Generic,
    ParamSpec,
    Self,
    TypeVar,
    cast,
)

import pelix.constants

if TYPE_CHECKING:
    from pelix.framework import BundleContext
    from pelix.internals.registry import ServiceReference

T = TypeVar("T")
P = ParamSpec("P")

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "ArgSpec",
    "CountdownEvent",
    "Deprecated",
    "EventData",
    "StreamBase",
    "Synchronized",
    "SynchronizedClassMethod",
    "add_listener",
    "check_xml_no_doctype",
    "close_gracefully",
    "get_log_level",
    "get_method_arguments",
    "get_remote_method",
    "is_bind_retryable",
    "is_bytes",
    "is_lock",
    "is_string",
    "read_only_property",
    "remove_all_occurrences",
    "remove_duplicates",
    "remove_listener",
    "retry_bind",
    "set_reuse_address",
    "str2bool",
    "to_bytes",
    "to_iterable",
    "to_str",
    "use_service",
]

# ------------------------------------------------------------------------------


@contextlib.contextmanager
def use_service(
    bundle_context: "BundleContext", svc_reference: "ServiceReference[T]"
) -> Generator[T, None, None]:
    """
    Utility context to safely use a service in a "with" block.
    It looks after the the given service and releases its reference when
    exiting the context.

    :param bundle_context: The calling bundle context
    :param svc_reference: The reference of the service to use
    :return: The requested service
    :raise BundleException: Service not found
    :raise TypeError: Invalid service reference
    """
    if svc_reference is None:
        raise TypeError("Invalid ServiceReference")

    try:
        # Give the service
        yield bundle_context.get_service(svc_reference)
    finally:
        try:
            # Release it
            bundle_context.unget_service(svc_reference)
        except pelix.constants.BundleException:
            # Service might have already been unregistered
            pass


# ------------------------------------------------------------------------------


# Mimic ArgSpec from getargspec()
ArgSpec = collections.namedtuple("ArgSpec", "args varargs keywords defaults")


def get_method_arguments(method: Callable[..., Any]) -> ArgSpec:
    """
    inspect.signature()-based way to get the arguments of a method.

    :param method: The method to extract the signature from
    :return: The arguments specification, without self
    """
    # Use the recommended signature method
    signature = inspect.signature(method)

    args = []
    varargs = None
    keywords = None
    defaults = []

    for param in signature.parameters.values():
        kind = param.kind
        if kind == inspect.Parameter.VAR_POSITIONAL:
            varargs = param.name
        elif kind == inspect.Parameter.VAR_KEYWORD:
            keywords = param.name
        else:
            args.append(param.name)

        if param.default is not param.empty:
            defaults.append(param.default)

    return ArgSpec(args, varargs, keywords, defaults or None)


def get_remote_method(service: Any, method_name: str) -> Callable[..., Any] | None:
    """
    Looks for a method a remote caller is allowed to call on an exported service.

    Private and special methods (leading underscore), dotted names and non-callable
    attributes are rejected: a remote caller must only be able to reach the public
    API of the service, not its internals.

    :param service: The exported service instance
    :param method_name: Name of the method given by the caller
    :return: The method to call, or None if it can't be called remotely
    """
    if not method_name or method_name.startswith("_") or "." in method_name:
        return None

    method_ref = getattr(service, method_name, None)
    if method_ref is None or not callable(method_ref):
        return None

    return method_ref


def check_xml_no_doctype(xml_str: str | bytes | bytearray) -> None:
    """
    Ensures that an XML document doesn't declare a document type (DTD).

    Entities can only be declared in a DTD, so refusing document type
    declarations prevents entity expansion attacks ("billion laughs"), which
    make a parser allocate a huge amount of memory from a small document.
    Recent versions of ``expat`` limit that expansion, but Pelix also supports
    systems where it is not the case.

    Only the prolog of the document is checked, as a document type declaration
    can't be given after the root element.

    :param xml_str: The XML document to check
    :raise ValueError: The document declares a document type
    """
    if isinstance(xml_str, (bytes, bytearray)):
        if xml_str[:2] in (b"\xff\xfe", b"\xfe\xff"):
            # UTF-16 document: its BOM is removed by the decoder
            text = bytes(xml_str).decode("utf-16", errors="replace")
        else:
            # "utf-8-sig" removes the UTF-8 BOM, if any
            text = bytes(xml_str).decode("utf-8-sig", errors="replace")
    else:
        # Remove the BOM, if any
        text = xml_str.lstrip("\ufeff")

    idx = 0
    length = len(text)
    while idx < length:
        if text[idx].isspace():
            idx += 1
        elif text.startswith("<!--", idx):
            # Comment
            end = text.find("-->", idx + 4)
            if end == -1:
                # Malformed document: let the XML parser complain about it
                return
            idx = end + 3
        elif text.startswith("<?", idx):
            # XML declaration or processing instruction
            end = text.find("?>", idx + 2)
            if end == -1:
                return
            idx = end + 2
        elif text.startswith("<!DOCTYPE", idx):
            raise ValueError("XML document type declarations are not allowed")
        else:
            # Start of the root element, or invalid content
            return


# ------------------------------------------------------------------------------


class Deprecated:
    """
    Prints a warning when using the decorated method
    """

    def __init__(self, message: str | None = None, logger: str | None = None) -> None:
        """
        Sets the deprecation message, e.g. to indicate which method to call
        instead.
        If a logger is given, its 'warning' method will be called to print the
        message; else the standard 'print' method will be used.

        :param message: Message to be printed
        :param logger: The name of the logger to use, or None.
        """
        self.__message = message or "Deprecated method"
        self.__logger = logger or None
        self.__already_logged = False

    def __log(self, method_name: str) -> None:
        """
        Logs the deprecation message on first call, does nothing after

        :param method_name: Name of the deprecated method
        """
        if not self.__already_logged:
            # Print only if not already done
            stack = "\n\t".join(traceback.format_stack())

            logging.getLogger(self.__logger).warning("%s: %s\n%s", method_name, self.__message, stack)
            self.__already_logged = True

    def __call__(self, method: Callable[P, T]) -> Callable[P, T]:
        """
        Applies the modifications

        :param method: The decorated method
        :return: The wrapped method
        """
        method_name = getattr(method, "__name__", repr(method))

        # Prepare the wrapped call
        @functools.wraps(method)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
            """
            Wrapped deprecated method
            """
            self.__log(method_name)
            return method(*args, **kwargs)

        return cast(Callable[P, T], wrapped)


# ------------------------------------------------------------------------------


class Synchronized:
    """
    A synchronizer for global methods
    """

    def __init__(self, lock: "threading.Lock | None" = None) -> None:
        """
        Sets up the decorator. If 'lock' is None, an RLock() is created for
        this decorator.

        :param lock: The lock to be used for synchronization (can be None)
        """
        if lock is None or not is_lock(lock):
            self.__lock: threading.Lock | threading.RLock = threading.RLock()
        else:
            self.__lock = lock

    def __call__(self, method: Callable[P, T]) -> Callable[P, T]:
        """
        Sets up the decorated method

        :param method: The decorated method
        :return: The wrapped method
        """

        @functools.wraps(method)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
            """
            The wrapping method
            """
            with self.__lock:
                return method(*args, **kwargs)

        return cast(Callable[P, T], wrapped)


def SynchronizedClassMethod(*locks_attr_names: str, **kwargs: Any) -> Callable[..., Any]:
    """
    A synchronizer decorator for class methods. An AttributeError can be raised
    at runtime if the given lock attribute doesn't exist or if it is None.

    If a parameter ``sorted`` is found in ``kwargs`` and its value is True,
    then the list of locks names will be sorted before locking.

    :param locks_attr_names: A list of the lock(s) attribute(s) name(s) to be used for synchronization
    :return: The decorator method, surrounded with the lock
    """
    # Filter the names (remove empty ones)
    locks_names = [lock_name for lock_name in locks_attr_names if lock_name]

    if not locks_names:
        raise ValueError("The lock names list can't be empty")

    if "sorted" not in kwargs or kwargs["sorted"]:
        # Sort the lock names if requested
        # (locking always in the same order reduces the risk of dead lock)
        locks_names = list(locks_names)
        locks_names.sort()

    def wrapped(method: Callable[Concatenate[Any, P], T]) -> Callable[P, T]:
        """
        The wrapping method

        :param method: The wrapped method
        :return: The wrapped method
        :raise AttributeError: The given attribute name doesn't exist
        """

        @functools.wraps(method)
        def synchronized(self: Any, *args: P.args, **kwargs: P.kwargs) -> T:
            """
            Calls the wrapped method with a lock
            """
            # Raises an AttributeError if needed
            locks = [getattr(self, attr_name) for attr_name in locks_names]
            locked = collections.deque[threading.Lock]()
            i = 0

            try:
                # Lock
                for lock in locks:
                    if lock is None:
                        # No lock...
                        raise AttributeError(
                            f"Lock '{locks_names[i]}' can't be None in class {type(self).__name__}"
                        )

                    # Get the lock
                    i += 1
                    lock.acquire()
                    locked.appendleft(lock)

                # Use the method
                return method(self, *args, **kwargs)

            finally:
                # Unlock what has been locked in all cases
                for lock in locked:
                    lock.release()

                locked.clear()
                del locks[:]

        return cast(Callable[P, T], synchronized)

    # Return the wrapped method
    return wrapped


def is_lock(lock: Any) -> bool:
    """
    Tests if the given lock is an instance of a lock class
    """
    if lock is None:
        # Don't do useless tests
        return False

    for attr in "acquire", "release", "__enter__", "__exit__":
        if not hasattr(lock, attr):
            # Missing something
            return False

    # Same API as a lock
    return True


# ------------------------------------------------------------------------------


def read_only_property(value: Any) -> property:
    """
    Makes a read-only property that always returns the given value
    """
    return property(lambda cls: value)


# ------------------------------------------------------------------------------


def remove_all_occurrences(sequence: list[Any], item: Any) -> None:
    """
    Removes all occurrences of item in the given sequence

    :param sequence: The items list
    :param item: The item to be removed
    """
    if sequence is None:
        return

    while item in sequence:
        sequence.remove(item)


def remove_duplicates(items: Iterable[T]) -> list[T]:
    """
    Returns a list without duplicates, keeping elements order

    :param items: A list of items
    :return: The list without duplicates, in the same order
    """
    if items is None:
        return items

    new_list: list[T] = []
    for item in items:
        if item not in new_list:
            new_list.append(item)
    return new_list


# ------------------------------------------------------------------------------


def add_listener(registry: list[T], listener: T) -> bool:
    """
    Adds a listener in the registry, if it is not yet in

    :param registry: A registry (a list)
    :param listener: The listener to register
    :return: True if the listener has been added
    """
    if listener is None or listener in registry:
        return False

    registry.append(listener)
    return True


def remove_listener(registry: list[T], listener: T) -> bool:
    """
    Removes a listener from the registry

    :param registry: A registry (a list)
    :param listener: The listener to remove
    :return: True if the listener was in the list
    """
    if listener is not None and listener in registry:
        registry.remove(listener)
        return True

    return False


# ------------------------------------------------------------------------------


def is_bytes(string: Any) -> bool:
    """
    Utility method to test if the given parameter is a string
    (Python 2.x) or a bytes (Python 3.x) object

    :param string: A potential string object
    :return: True if the given object is a bytes string
    """
    # str in Python 2 is bytes in Python 3
    return isinstance(string, (bytes, bytearray))


def is_string(string: Any) -> bool:
    """
    Utility method to test if the given parameter is a string
    (Python 2.x, 3.x) or a unicode (Python 2.x) object

    :param string: A potential string object
    :return: True if the given object is a string object or a Python 2.x
                unicode object
    """
    # Python 3 only have the str string type
    return isinstance(string, str)


def to_bytes(data: bytes | bytearray | str, encoding: str = "UTF-8") -> bytes:
    """
    Converts the given string to an array of bytes.
    Returns the first parameter if it is already an array of bytes.

    :param data: A unicode string
    :param encoding: The encoding of data
    :return: The corresponding array of bytes
    """
    if isinstance(data, (bytes, bytearray)):
        # No copy for bytes
        return bytes(data)

    return data.encode(encoding)


def to_str(data: bytes | bytearray | str, encoding: str = "UTF-8") -> str:
    """
    Converts the given parameter to a string.
    Returns the first parameter if it is already an instance of ``str``.

    :param data: A string
    :param encoding: The encoding of data
    :return: The corresponding string
    """
    if isinstance(data, str):
        # Nothing to do
        return data

    return str(data, encoding)


# ------------------------------------------------------------------------------


def to_iterable(value: Any, allow_none: bool = True) -> Iterable[Any] | None:
    """
    Tries to convert the given value to an iterable, if necessary.
    If the given value is a list, a list is returned; if it is a string, a list
    containing one string is returned, ...

    :param value: Any object
    :param allow_none: If True, the method returns None if value is None, else it returns an empty list
    :return: A list containing the given string, or the given value
    """
    if value is None:
        # None given
        if allow_none:
            return None

        return []

    elif isinstance(value, (list, tuple, set, frozenset)):
        # Iterable given, return it as-is
        return value

    # Return a one-value list
    return [value]


# ------------------------------------------------------------------------------


class EventData(Generic[T]):
    """
    A threading event with some associated data
    """

    __slots__ = ("__data", "__event", "__exception")

    def __init__(self) -> None:
        """
        Sets up the event
        """
        self.__event = threading.Event()
        self.__data: T | None = None
        self.__exception: BaseException | None = None

    @property
    def data(self) -> T | None:
        """
        Returns the associated value
        """
        return self.__data

    @property
    def exception(self) -> BaseException | None:
        """
        Returns the exception used to stop the wait() method
        """
        return self.__exception

    def clear(self) -> None:
        """
        Clears the event
        """
        self.__event.clear()
        self.__data = None
        self.__exception = None

    def is_set(self) -> bool:
        """
        Checks if the event is set
        """
        return self.__event.is_set()

    def set(self, data: T | None = None) -> None:
        """
        Sets the event
        """
        self.__data = data
        self.__exception = None
        self.__event.set()

    def raise_exception(self, exception: BaseException) -> None:
        """
        Raises an exception in wait()

        :param exception: An Exception object
        """
        self.__data = None
        self.__exception = exception
        self.__event.set()

    def wait(self, timeout: float | None = None) -> bool:
        """
        Waits for the event or for the timeout

        :param timeout: Wait timeout (in seconds)
        :return: True if the event as been set, else False
        """
        result = self.__event.wait(timeout)
        if self.__exception is None:
            return result
        else:
            raise self.__exception


class CountdownEvent:
    """
    Sets up an Event once the internal integer reaches 0
    (kind of the opposite of a semaphore)
    """

    def __init__(self, value: int) -> None:
        """
        Sets up the counter

        :param value: The initial value of the counter, which must be greater than 0.
        :raise ValueError: The value is not greater than 0
        """
        if value <= 0:
            raise ValueError("Initial value is not greater than 0")

        self.__lock = threading.Lock()
        self.__value = value
        self.__event = threading.Event()

    def is_set(self) -> bool:
        """
        Checks if the event is set
        """
        return self.__event.is_set()

    def step(self) -> bool:
        """
        Decreases the internal counter. Raises an error if the counter goes
        below 0

        :return: True if this step was the final one, else False
        :raise ValueError: The counter has gone below 0
        """
        with self.__lock:
            self.__value -= 1
            if self.__value == 0:
                # All done
                self.__event.set()
                return True
            elif self.__value < 0:
                # Gone too far
                raise ValueError("The counter has gone below 0")

        return False

    def wait(self, timeout: float | None = None) -> bool:
        """
        Waits for the event or for the timeout

        :param timeout: Wait timeout (in seconds)
        :return: True if the event as been set, else False
        """
        return self.__event.wait(timeout)


# ------------------------------------------------------------------------------


class StreamBase(IO[AnyStr]):
    """
    Base class for the file-like objects implemented by Pelix.

    Implements the parts of the ``IO`` interface that can be derived from
    ``read()``, ``readline()`` and ``write()``, which subclasses override
    according to the direction(s) they support. Operations that can't make
    sense on such streams raise ``io.UnsupportedOperation``, like the
    standard library does on non-seekable streams.
    """

    _MODE: str = ""
    """ Stream mode, as given to ``open()`` """

    _READABLE: bool = False
    """ Flag indicating if the stream can be read """

    _WRITABLE: bool = False
    """ Flag indicating if the stream can be written """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self._closed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def __iter__(self) -> Iterator[AnyStr]:
        return self

    def __next__(self) -> AnyStr:
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def _check_open(self) -> None:
        """
        Raises a ValueError if the stream has been closed, as the standard
        library does

        :raise ValueError: Stream is closed
        """
        if self._closed:
            raise ValueError("I/O operation on closed file.")

    @property
    def closed(self) -> bool:
        """
        Flag indicating if the stream has been closed
        """
        return self._closed

    @property
    def mode(self) -> str:
        """
        Mode of the stream
        """
        return self._MODE

    @property
    def name(self) -> str:
        """
        A descriptive name for the stream
        """
        return f"<{type(self).__name__}>"

    def close(self) -> None:
        """
        Closes the stream. Can be called multiple times.
        """
        self._closed = True

    def fileno(self) -> int:
        raise io.UnsupportedOperation("fileno")

    def flush(self) -> None:
        self._check_open()

    def isatty(self) -> bool:
        self._check_open()
        return False

    def readable(self) -> bool:
        return self._READABLE

    def writable(self) -> bool:
        return self._WRITABLE

    def seekable(self) -> bool:
        return False

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        raise io.UnsupportedOperation("seek")

    def tell(self) -> int:
        raise io.UnsupportedOperation("tell")

    def truncate(self, size: int | None = None) -> int:
        raise io.UnsupportedOperation("truncate")

    def read(self, size: int = -1) -> AnyStr:
        raise io.UnsupportedOperation("read")

    def readline(self, limit: int = -1) -> AnyStr:
        raise io.UnsupportedOperation("readline")

    def readlines(self, hint: int = -1) -> list[AnyStr]:
        """
        Reads lines until the end of the stream, or until the total size of
        the lines read exceeds ``hint``

        :param hint: Size limit (no limit if negative or zero)
        :return: The lines read
        """
        lines: list[AnyStr] = []
        total = 0
        for line in self:
            lines.append(line)
            total += len(line)
            if 0 < hint <= total:
                break
        return lines

    def write(self, data: AnyStr) -> int:
        raise io.UnsupportedOperation("write")

    def writelines(self, lines: Iterable[AnyStr]) -> None:
        for line in lines:
            self.write(line)


# ------------------------------------------------------------------------------


def str2bool(value: str | None) -> bool:
    """
    Translates a string to a boolean.

    Inspired from distutils.strtobool, removed from Python 3.12

    True values are "true", "yes", "y", "on" and "1".
    All other values are false.
    """
    if not value:
        return False

    return value.lower().strip() in ("true", "yes", "y", "on", "1")


def get_log_level(level: str | int) -> int | None:
    """
    Converts a string log level to an integer log level.
    If the given level is already an integer, it is returned as-is.

    :param level: A log level name or an integer
    :return: The corresponding log level, None if unknown
    """
    if isinstance(level, int):
        return level

    return logging.getLevelNamesMapping().get(level.upper())


def set_reuse_address(sock: socket.socket) -> None:
    """
    Lets a server socket bind the address of a server just stopped, without letting
    another socket bind it while in use.

    On POSIX, that is ``SO_REUSEADDR``, which binds over the connections of the
    previous server left in TIME_WAIT. On Windows, ``SO_REUSEADDR`` lets any other
    socket bind the port in use, with undefined delivery: the port is reserved with
    ``SO_EXCLUSIVEADDRUSE`` instead. There, a new server can't bind the port while a
    connection accepted by the previous one is still active (being closed, with data
    not yet acknowledged by its peer): binding it again right after a stop can then
    fail with ``WSAEADDRINUSE``, which retry_bind() tries again for a short while, and
    which close_gracefully() avoids. See
    "SO_EXCLUSIVEADDRUSE socket option",
    https://learn.microsoft.com/windows/win32/winsock/so-exclusiveaddruse

    :param sock: A socket, not yet bound
    """
    if sys.platform == "win32":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


BIND_ATTEMPTS = 5
""" Number of tries of a server bind refused with ``WSAEADDRINUSE``, see retry_bind() """

BIND_RETRY_DELAY = 0.5
""" Seconds between two tries of a server bind """

# CPython keeps the Winsock error codes as errno values (PC/errmap.h) and no POSIX
# errno has this value: other platforms never retry
_WSAEADDRINUSE = 10048


def is_bind_retryable(error: OSError) -> bool:
    """
    Tells if a server bind can be tried again after the given error: only
    ``WSAEADDRINUSE`` on Windows, which refuses the port of a server just stopped
    while its connections are still active (see set_reuse_address())

    :param error: The error raised by the bind
    :return: True if the bind can be tried again
    """
    return error.errno == _WSAEADDRINUSE


def retry_bind(bind: Callable[[], Any], renew: Callable[[], Any]) -> None:
    """
    Calls the given bind method, up to ``BIND_ATTEMPTS`` times while it fails with
    ``WSAEADDRINUSE``, waiting ``BIND_RETRY_DELAY`` seconds between two tries. Each
    new try binds a new socket, given by the renew method: no documentation says
    that a socket can be bound again after a failed bind.

    This lets a server restart on the port it just released on Windows, once the
    connections it accepted end their close. It doesn't cover a peer which never
    acknowledges the close. On other platforms, the error never happens and the
    bind is done once.

    :param bind: The method binding the server socket
    :param renew: The method closing the server socket and replacing it by a new
        one, with the same options
    :raise OSError: The last bind error
    """
    for _ in range(BIND_ATTEMPTS - 1):
        try:
            bind()
            return
        except OSError as ex:
            if not is_bind_retryable(ex):
                raise

        renew()
        time.sleep(BIND_RETRY_DELAY)

    bind()


GRACEFUL_CLOSE_TIMEOUT = 1.0
""" Seconds a stopping server waits for its peers to end their connections, see close_gracefully() """


def close_gracefully(sock: socket.socket, timeout: float = GRACEFUL_CLOSE_TIMEOUT) -> None:
    """
    Ends the sending side of an accepted connection, then reads and drops what the
    peer still sends, until it ends its own side or the timeout expires. The caller
    closes the socket afterwards.

    On Windows, the port of a server with ``SO_EXCLUSIVEADDRUSE`` can't be bound
    again while one of its connections is still active: Microsoft recommends this
    sequence, ``shutdown(SD_SEND)`` then ``recv`` until zero bytes, to avoid it. See
    "SO_EXCLUSIVEADDRUSE socket option",
    https://learn.microsoft.com/windows/win32/winsock/so-exclusiveaddruse

    :param sock: A connected socket
    :param timeout: Maximum time to wait for the peer, in seconds
    """
    deadline = time.monotonic() + timeout
    try:
        sock.shutdown(socket.SHUT_WR)
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            if not sock.recv(4096):
                break
    except OSError:
        # Reset, already gone or too slow (TimeoutError is an OSError): it gets closed anyway
        pass
