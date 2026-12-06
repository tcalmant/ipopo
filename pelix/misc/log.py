#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Implementation of the OSGi LogService, based on Python standard logging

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

import asyncio
import collections
import datetime
import logging
import sys
import threading
import time
import traceback
from collections.abc import AsyncIterator, Iterable, Iterator
from types import ModuleType
from typing import Any, Self, cast

from pelix.constants import ActivatorProto, BundleActivator
from pelix.framework import Bundle, BundleContext
from pelix.internals.registry import ServiceReference, ServiceRegistration
from pelix.internals.waiters import LoopWaiters
from pelix.misc import (
    LOG_SERVICE,
    PROPERTY_LOG_LEVEL,
    PROPERTY_LOG_MAX_ENTRIES,
    AsyncLogStream,
    LogEntry,
    LogListener,
    LogReader,
    LogService,
    LogStream,
    OptExcInfo,
)
from pelix.utilities import get_log_level

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "LEVEL_TO_OSGI",
    "LOG_DEBUG",
    "LOG_ERROR",
    "LOG_INFO",
    "LOG_WARNING",
    "OSGI_TO_LEVEL",
    "LogEntryImpl",
    "LogReaderImpl",
    "LogServiceFactory",
    "LogServiceInstance",
    "LogStreamImpl",
]

# Local logger
logger = logging.getLogger(__name__)

# Definition of the log levels (OSGi values)
LOG_ERROR = 1
LOG_WARNING = 2
LOG_INFO = 3
LOG_DEBUG = 4

# OSGi level => Python logging level
OSGI_TO_LEVEL = {
    LOG_DEBUG: logging.DEBUG,
    LOG_INFO: logging.INFO,
    LOG_WARNING: logging.WARNING,
    LOG_ERROR: logging.ERROR,
}

# Python logging level => OSGi level
LEVEL_TO_OSGI = {
    logging.DEBUG: LOG_DEBUG,
    logging.INFO: LOG_INFO,
    logging.WARNING: LOG_WARNING,
    logging.ERROR: LOG_ERROR,
    logging.CRITICAL: LOG_ERROR,
}

# ------------------------------------------------------------------------------


class LogEntryImpl(LogEntry):
    """
    Represents a log entry
    """

    __slots__ = (
        "__bundle",
        "__exception",
        "__level",
        "__logger_name",
        "__message",
        "__record",
        "__reference",
        "__time",
    )

    def __init__(
        self,
        level: int,
        message: str | None,
        exception: OptExcInfo,
        bundle: Bundle | None,
        reference: ServiceReference[Any] | None,
        logger_name: str | None = None,
    ) -> None:
        """
        :param level: The Python log level of the entry
        :param message: A human readable message
        :param exception: The exception associated to the entry
        :param bundle: The bundle that created the entry
        :param reference: The service reference associated to the entry
        :param logger_name: The name of the Python logger which emitted the entry
        """
        self.__bundle = bundle
        self.__logger_name = logger_name
        self.__exception = exception
        self.__level = level
        self.__message = message
        self.__reference = reference
        self.__time: float = time.time()
        self.__record: logging.LogRecord | None = None

    def __str__(self) -> str:
        """
        String representation
        """
        values = [
            # 7: length of "WARNING"
            f"{logging.getLevelName(self.__level): ^7} ::",
            # Date
            str(datetime.datetime.fromtimestamp(self.__time).astimezone()),
            "::",
        ]

        if self.__bundle:
            # Bundle name
            values.append(f"{self.__bundle.get_symbolic_name(): <20s} ::")

        # Message
        if self.__message:
            values.append(self.__message)

        if not self.__exception:
            # Print as is
            return " ".join(values)

        # Print the exception too
        return f"{' '.join(values)}\n{''.join(traceback.format_exception(*self.__exception)).rstrip()}"

    @property
    def bundle(self) -> Bundle | None:
        """
        The bundle that created this entry
        """
        return self.__bundle

    @property
    def message(self) -> str | None:
        """
        The message associated to this entry
        """
        return self.__message

    @property
    def logger_name(self) -> str | None:
        """
        The name of the Python logger which emitted this entry, None if it was given to the log service
        """
        return self.__logger_name

    @property
    def exception(self) -> OptExcInfo:
        """
        The exception associated to this entry
        """
        return self.__exception

    @property
    def level(self) -> int:
        """
        The log level of this entry (Python constant)
        """
        return self.__level

    @property
    def osgi_level(self) -> int:
        """
        The log level of this entry (OSGi constant)
        """
        return LEVEL_TO_OSGI.get(self.__level, LOG_INFO)

    @property
    def reference(self) -> ServiceReference[Any] | None:
        """
        The reference to the service associated to this entry
        """
        return self.__reference

    @property
    def time(self) -> float:
        """
        The timestamp of this entry
        """
        return self.__time

    def to_record(self) -> logging.LogRecord:
        """
        Returns this object as a ``logging.LogRecord``
        """
        if self.__record is None:
            # Construct the record on demand
            self.__record = self.__make_record()

        return self.__record

    def __make_record(self) -> logging.LogRecord:
        """
        Converts this object into a ``logging.LogRecord`` object
        """
        # Extract local details
        bundle = self.bundle
        name = self.__logger_name or (bundle.get_symbolic_name() if bundle is not None else "n/a")
        pathname = bundle.get_location() if bundle is not None else "n/a"
        lineno = 0

        level = self.level
        msg = self.message
        exc_info = self.exception

        # Construct the record
        record = logging.LogRecord(name, level, pathname, lineno, msg, None, exc_info, "n/a", None)

        # Fix the time related entries
        log_start_time = record.created - (record.relativeCreated / 1000)
        creation_time = self.__time

        record.created = creation_time
        record.msecs = (creation_time - int(creation_time)) * 1000
        record.relativeCreated = (creation_time - log_start_time) * 1000
        return record


class LogStreamImpl(LogStream, AsyncLogStream):
    """
    Thread-safe bounded buffer of log entries, filled by the log reader
    """

    def __init__(self, reader: "LogReaderImpl", max_size: int, history: Iterable[LogEntry] = ()) -> None:
        """
        :param reader: The log reader feeding this stream
        :param max_size: Maximum number of pending entries
        :param history: Entries to start with
        """
        self.__reader = reader
        self.__cond = threading.Condition()
        self.__queue = collections.deque[LogEntry](history, maxlen=max(1, max_size))
        self.__closed = False
        self.__waiters = LoopWaiters()

    def __iter__(self) -> Iterator[LogEntry]:
        return self

    def __next__(self) -> LogEntry:
        entry = self.get()
        if entry is None:
            raise StopIteration
        return entry

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _push(self, entry: LogEntry) -> None:
        """
        Called by the reader: the deque drops its oldest entry when full
        """
        with self.__cond:
            self.__queue.append(entry)
            self.__cond.notify()
        self.__waiters.notify_all()

    def get(self, timeout: float | None = None) -> LogEntry | None:
        """
        Returns the next entry, or None on timeout or when the stream is closed and drained
        """
        with self.__cond:
            self.__cond.wait_for(lambda: self.__queue or self.__closed, timeout)
            return self.__queue.popleft() if self.__queue else None

    def close(self) -> None:
        """
        Stops the stream: pending entries can still be read
        """
        self.__reader._remove_stream(self)
        with self.__cond:
            self.__closed = True
            self.__cond.notify_all()
        self.__waiters.notify_all()

    async def get_async(self, timeout: float | None = None) -> LogEntry | None:
        """
        Returns the next entry, or None on timeout or when the stream is closed and drained,
        without blocking the event loop of the caller
        """
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            remaining = None if deadline is None else max(deadline - loop.time(), 0)
            await self.__waiters.wait_for(lambda: bool(self.__queue) or self.__closed, remaining)
            with self.__cond:
                if self.__queue:
                    return self.__queue.popleft()
                if self.__closed or (deadline is not None and loop.time() >= deadline):
                    return None
            # Another consumer took the entry: wait for the next one

    async def __aiter__(self) -> AsyncIterator[LogEntry]:
        while (entry := await self.get_async()) is not None:
            yield entry


class LogReaderImpl(LogReader):
    """
    The LogReader service
    """

    def __init__(self, context: BundleContext, max_entries: int) -> None:
        """
        :param context: The bundle context
        :param max_entries: Maximum stored entries
        """
        self._context = context
        self.__logs = collections.deque[LogEntry](maxlen=max_entries)
        self.__listeners: set[LogListener] = set()
        self.__streams: set[LogStreamImpl] = set()
        self.__streams_lock = threading.Lock()

    def add_log_listener(self, listener: LogListener) -> None:
        """
        Subscribes a listener to log events.

        A log listener is an object providing with a ``logged`` method, with
        the following signature:

        .. code-block:: python

            def logged(self, log_entry):
                '''
                A log entry (LogEntry) has been added to the log service
                '''
                # ...

        :param listener: A new listener
        """
        if listener is not None:
            self.__listeners.add(listener)

    def remove_log_listener(self, listener: LogListener) -> None:
        """
        Unsubscribes a listener from log events.

        :param listener: The listener to remove
        """
        self.__listeners.discard(listener)

    def get_log(self) -> tuple[LogEntry, ...]:
        """
        Returns the logs events kept by the service

        :return: A tuple of log entries
        """
        return tuple(self.__logs)

    def stream(self, history: bool = False, max_size: int = 1000) -> LogStream:
        """
        Opens a bounded stream following the log live

        :param history: If True, the stream starts with the entries kept by the service
        :param max_size: Maximum number of pending entries (the oldest ones are discarded)
        :return: A log stream, to be closed by the caller
        """
        # The lock makes the history and the registration atomic: no gap nor duplicate
        with self.__streams_lock:
            stream = LogStreamImpl(self, max_size, self.get_log() if history else ())
            self.__streams.add(stream)
        return stream

    def _remove_stream(self, stream: LogStreamImpl) -> None:
        """
        Unregisters a closed stream
        """
        with self.__streams_lock:
            self.__streams.discard(stream)

    def _store_entry(self, entry: LogEntry) -> None:
        """
        Stores a new log entry and notifies listeners

        :param entry: A LogEntry object
        """
        with self.__streams_lock:
            self.__logs.append(entry)
            streams = tuple(self.__streams)

        for stream in streams:
            stream._push(entry)

        # Notify listeners
        for listener in self.__listeners.copy():
            try:
                listener.logged(entry)
            except Exception as ex:  # noqa: BLE001
                # Create a new log entry, without using logging nor notifying
                # listener (to avoid a recursion)
                err_entry = LogEntryImpl(
                    logging.WARNING,
                    f"Error notifying logging listener {listener}: {ex}",
                    sys.exc_info(),
                    self._context.get_bundle(),
                    None,
                )

                # Insert the new entry before the real one
                self.__logs.pop()
                self.__logs.append(err_entry)
                self.__logs.append(entry)


class LogServiceInstance(LogService):
    """
    Instance of the log service given to a bundle by the factory
    """

    __slots__ = ("__bundle", "__reader")

    def __init__(self, reader: LogReaderImpl, bundle: Bundle) -> None:
        """
        :param reader: The Log Reader service
        :param bundle: Bundle associated to this instance
        """
        self.__reader = reader
        self.__bundle = bundle

    def log(
        self,
        level: int,
        message: str | None,
        exc_info: OptExcInfo = None,
        reference: ServiceReference[Any] | None = None,
    ) -> None:
        """
        Logs a message, possibly with an exception

        :param level: Severity of the message (Python logging level)
        :param message: Human readable message
        :param exc_info: The exception context (sys.exc_info()), if any
        :param reference: The ServiceReference associated to the log
        """
        if not isinstance(reference, ServiceReference):
            # Ensure we have a clean Service Reference
            reference = None

        # Store the LogEntry
        entry = LogEntryImpl(level, message, exc_info, self.__bundle, reference)
        self.__reader._store_entry(entry)


class LogServiceFactory(logging.Handler):
    """
    Log Service Factory: provides a logger per bundle
    """

    def __init__(self, context: BundleContext, reader: LogReaderImpl, level: int) -> None:
        """
        :param context: The bundle context
        :param reader: The Log Reader service
        :param level: The minimal log level of this handler
        """
        logging.Handler.__init__(self, level)
        self._framework = context.get_framework()
        self._reader = reader

    def _bundle_from_module(self, module_object: str | ModuleType) -> Bundle | None:
        """
        Find the bundle associated to a module

        :param module_object: A Python module object
        :return: The Bundle object associated to the module, or None
        """
        # Get the module name
        module_name = getattr(module_object, "__name__", str(module_object))
        return self._framework.get_bundle_by_name(module_name)

    def emit(self, record: logging.LogRecord) -> None:
        """
        Handle a message logged with the logger

        :param record: A log record
        """
        # Get the bundle
        bundle = self._bundle_from_module(record.module)

        # Convert to a LogEntry
        entry = LogEntryImpl(
            record.levelno, record.getMessage(), cast(OptExcInfo, record.exc_info), bundle, None, record.name
        )
        self._reader._store_entry(entry)

    def get_service(self, bundle: Bundle, registration: ServiceRegistration[LogService]) -> LogService:
        """
        Returns an instance of the log service for the given bundle

        :param bundle: Bundle consuming the service
        :param registration: Service registration bean
        :return: An instance of the logger
        """
        return LogServiceInstance(self._reader, bundle)

    @staticmethod
    def unget_service(bundle: Bundle, registration: ServiceRegistration[LogService]) -> None:
        """
        Releases the service associated to the given bundle

        :param bundle: Consuming bundle
        :param registration: Service registration bean
        """


@BundleActivator
class Activator(ActivatorProto):
    """
    The bundle activator
    """

    def __init__(self) -> None:
        self.__reader_reg: ServiceRegistration[LogReader] | None = None
        self.__factory_reg: ServiceRegistration[Any] | None = None
        self.__factory: LogServiceFactory | None = None

    @staticmethod
    def get_level(context: BundleContext) -> int:
        """
        Get the log level from the bundle context (framework properties)

        :param context: A bundle context
        :return: A log level (int)
        """
        # Get the log level
        level_value = context.get_property(PROPERTY_LOG_LEVEL)

        if level_value:
            try:
                return int(level_value)
            except (ValueError, TypeError):
                pass

            parsed_level = get_log_level(str(level_value))
            if parsed_level is not None:
                return parsed_level

        # By default, use the INFO level
        return logging.INFO

    def start(self, context: BundleContext) -> None:
        """
        Bundle starting

        :param context: The bundle context
        """
        # Get the maximum number of entries authorized
        max_entries = context.get_property(PROPERTY_LOG_MAX_ENTRIES)
        try:
            # Normalize the value
            max_entries = int(max_entries)
        except (ValueError, TypeError):
            max_entries = 100

        # Register the LogReader service
        reader = LogReaderImpl(context, max_entries)
        self.__reader_reg = context.register_service(LogReader, reader, {})

        # Register the LogService factory
        self.__factory = LogServiceFactory(context, reader, self.get_level(context))
        self.__factory_reg = context.register_service(LOG_SERVICE, self.__factory, {}, factory=True)

        # Register the log service as a log handler
        logging.getLogger().addHandler(self.__factory)
        # ... but not for our own logs
        logger.removeHandler(self.__factory)

    def stop(self, context: BundleContext) -> None:
        """
        Bundle stopping
        """
        # Unregister the service
        if self.__factory_reg is not None:
            self.__factory_reg.unregister()
            self.__factory_reg = None

        if self.__reader_reg is not None:
            self.__reader_reg.unregister()
            self.__reader_reg = None

        # Unregister the handler
        if self.__factory is not None:
            logging.getLogger().removeHandler(self.__factory)
            self.__factory = None
