#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Temporal dependency handler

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
import logging
import math
import threading
from collections.abc import Callable, Iterable
from typing import Any, Generic, TypeVar, cast

import pelix.ipopo.constants as ipopo_constants
from pelix import utilities
from pelix.constants import PROP_THREADS_AVAILABLE, ActivatorProto, BundleActivator
from pelix.framework import BundleContext
from pelix.internals.registry import ServiceReference, ServiceRegistration
from pelix.internals.waiters import LoopWaiters
from pelix.ipopo.contexts import ComponentContext, Requirement
from pelix.ipopo.handlers import constants, requires
from pelix.threadpool import threads_available

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["TemporalDependency", "TemporalException"]

_logger = logging.getLogger(__name__)

T = TypeVar("T")

# ------------------------------------------------------------------------------


class _HandlerFactory(constants.HandlerFactory):
    """
    Factory service for service registration handlers
    """

    @staticmethod
    def _prepare_configs(
        configs: dict[str, Any], requires_filters: dict[str, str], temporal_timeouts: dict[str, float]
    ) -> dict[str, Any]:
        """
        Overrides the filters specified in the decorator with the given ones

        :param configs: Field → (Requirement, key, allow_none) dictionary
        :param requires_filters: Content of the 'requires.filter' component property (field → string)
        :param temporal_timeouts: Content of the 'temporal.timeouts' component property (field → float)
        :return: The new configuration dictionary
        """
        if not isinstance(requires_filters, dict):
            requires_filters = {}

        if not isinstance(temporal_timeouts, dict):
            temporal_timeouts = {}

        if not requires_filters and not temporal_timeouts:
            # No explicit configuration given
            return configs

        # We need to change a part of the requirements
        new_configs: dict[str, Any] = {}
        for field, config in configs.items():
            # Extract values from tuple
            requirement, timeout = config
            explicit_filter = requires_filters.get(field)
            explicit_timeout = temporal_timeouts.get(field, timeout)

            # Convert the timeout value
            if explicit_timeout is None:
                explicit_timeout = timeout
            else:
                try:
                    # Sub-second timeouts are valid, as in @Temporal. NaN and
                    # infinity would break the wait for a service
                    explicit_timeout = float(explicit_timeout)
                    if not math.isfinite(explicit_timeout) or explicit_timeout <= 0:
                        explicit_timeout = timeout
                except (ValueError, TypeError):
                    _logger.warning("Invalid temporal timeout for field '%s': %s", field, explicit_timeout)
                    explicit_timeout = timeout

            if not explicit_filter and not explicit_timeout:
                # Nothing to do
                new_configs[field] = config
            else:
                try:
                    # Store an updated copy of the requirement
                    requirement_copy = requirement.copy()
                    if explicit_filter:
                        requirement_copy.set_filter(explicit_filter)
                    new_configs[field] = (requirement_copy, explicit_timeout)
                except (TypeError, ValueError):
                    # No information for this one, or invalid filter:
                    # keep the factory requirement
                    new_configs[field] = config

        return new_configs

    def get_handlers(self, component_context: ComponentContext, instance: Any) -> Iterable[constants.Handler]:
        """
        Sets up service providers for the given component

        :param component_context: The ComponentContext bean
        :param instance: The component instance
        :return: The list of handlers associated to the given component
        """
        # Extract information from the context
        configs = component_context.get_handler(ipopo_constants.HANDLER_TEMPORAL)
        if not isinstance(configs, dict):
            if configs is not None:
                _logger.warning("Invalid temporal configuration: %s", configs)
            configs = {}

        requires_filters = component_context.properties.get(ipopo_constants.IPOPO_REQUIRES_FILTERS, None)
        if not isinstance(requires_filters, dict):
            if requires_filters is not None:
                _logger.warning("Invalid requires.filter configuration: %s", requires_filters)
            requires_filters = {}

        temporal_timeouts = component_context.properties.get(ipopo_constants.IPOPO_TEMPORAL_TIMEOUTS, None)
        if not isinstance(temporal_timeouts, dict):
            if temporal_timeouts is not None:
                _logger.warning("Invalid temporal.timeouts configuration: %s", temporal_timeouts)
            temporal_timeouts = {}

        # Prepare requirements
        new_configs = self._prepare_configs(configs, requires_filters, temporal_timeouts)

        # Return handlers
        return [
            TemporalDependency(field, requirement, timeout)
            for field, (requirement, timeout) in new_configs.items()
        ]


@BundleActivator
class Activator(ActivatorProto):
    """
    The bundle activator
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self._registration: ServiceRegistration[constants.HandlerFactory] | None = None

    def start(self, context: BundleContext) -> None:
        """
        Bundle started
        """
        # Set up properties
        properties = {constants.PROP_HANDLER_ID: ipopo_constants.HANDLER_TEMPORAL}

        # Register the handler factory service
        self._registration = context.register_service(
            constants.HandlerFactory,
            _HandlerFactory(),
            properties,
        )

    def stop(self, context: BundleContext) -> None:
        """
        Bundle stopped
        """
        if self._registration is not None:
            # Unregister the service
            self._registration.unregister()
            self._registration = None


# ------------------------------------------------------------------------------


class TemporalException(constants.HandlerException):
    """
    Temporal exception
    """


class _TemporalProxy(Generic[T]):
    """
    The injected proxy.

    Its own attributes hide those of the service: ``set_service``, ``unset_service``
    and ``__pelix_wait__``. The dunder name of the latter can't hide a normal
    attribute of a service, and isn't forwarded by ``__getattr__``, which Python
    only calls for the names the proxy doesn't have.
    """

    def __init__(self, timeout: float) -> None:
        """
        The temporal proxy
        """
        self.__event = utilities.EventData[T]()
        self.__timeout = timeout
        self.__waiters = LoopWaiters()

    def set_service(self, service: T) -> None:
        """
        Sets the injected service

        :param service: The injected service, or None
        """
        self.__event.set(service)
        self.__waiters.notify_all()

    async def __pelix_wait__(self, timeout: float | None = None) -> T:
        """
        Waits for the service without blocking the event loop: the asynchronous
        variant of the wait done by the attributes of the proxy, for a caller on an
        event loop, as in a Pyodide page

        :param timeout: Maximum time to wait, in seconds; None for the timeout of the
                        ``@Temporal`` dependency
        :return: The service
        :raise TemporalException: No service before the timeout
        """
        found: list[T] = []

        def ready() -> bool:
            # Taken with the check: the service may go away before the coroutine resumes
            if self.__event.is_set():
                found[:] = [cast(T, self.__event.data)]
                return True
            return False

        if not await self.__waiters.wait_for(ready, self.__timeout if timeout is None else timeout):
            raise TemporalException("No service found before timeout")
        return found[0]

    def unset_service(self) -> None:
        """
        The injected service has gone away
        """
        self.__event.clear()

    def __getattr__(self, item: str) -> Any:
        """
        Returns the attribute from the "real" service

        :return: The attribute
        """
        if self.__event.wait(self.__timeout):
            return getattr(self.__event.data, item)
        else:
            raise TemporalException("No service found before timeout")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """
        Call the underlying object. Lets exception propagate
        """
        if self.__event.wait(self.__timeout):
            # We have a service: call it
            return cast(Callable[..., Any], self.__event.data)(*args, **kwargs)
        else:
            raise TemporalException("No service found before timeout")

    def __bool__(self) -> bool:
        """
        Boolean value of the proxy
        """
        return self.__event.is_set() and bool(self.__event.data)


class _LoopTimer:
    """
    A timer of an event loop, armed and cancelled from any thread: the handles of a
    loop must be created and cancelled in its own thread
    """

    def __init__(
        self, loop: asyncio.AbstractEventLoop, delay: float, callback: Callable[..., Any], *args: Any
    ):
        """
        :raise RuntimeError: The loop is closed
        """
        self._loop = loop
        self._lock = threading.Lock()
        self._handle: asyncio.TimerHandle | None = None
        self._cancelled = False
        self._in_loop(self._arm, delay, callback, args)

    def _in_loop(self, method: Callable[..., Any], *args: Any) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            method(*args)
        else:
            self._loop.call_soon_threadsafe(method, *args)

    def _arm(self, delay: float, callback: Callable[..., Any], args: tuple[Any, ...]) -> None:
        with self._lock:
            if not self._cancelled:
                self._handle = self._loop.call_later(delay, callback, *args)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            handle = self._handle
        if handle is not None:
            try:
                self._in_loop(handle.cancel)
            except RuntimeError:
                # Closed loop: the timer won't fire anyway
                pass


class TemporalDependency(requires.SimpleDependency):
    """
    Manages a temporal dependency field
    """

    def __init__(self, field: str, requirement: Requirement, timeout: float) -> None:
        """
        Sets up the dependency

        :param field: Field where to inject the proxy
        :param requirement: Description of the required dependency
        :param timeout: Time to wait for a service (greater than 0, in seconds)
        """
        super().__init__(field, requirement)

        # Internal timeout
        self.__timeout = timeout

        # The delayed unbind timer
        self.__timer: threading.Timer | _LoopTimer | None = None
        self.__timer_args: tuple[Any, ...] | None = None
        self.__still_valid = False

        # Without threads, the loop which runs the timers, captured at start
        self.__loop: asyncio.AbstractEventLoop | None = None

        # The injected value is the proxy
        self._value = _TemporalProxy(self.__timeout)

    def clear(self) -> None:
        """
        Cleans up the manager. The manager can't be used after this method has
        been called
        """
        # Cancel timer
        self.__cancel_timer()
        self.__timer = None
        self.__timer_args = None

        self.__still_valid = False
        self._value = None
        super().clear()

    def start(self) -> None:
        """
        Starts the dependency. Without threads, it must be started from the event loop
        which will run its timers.

        :raise RuntimeError: No thread and no running event loop
        """
        assert self._context is not None
        self.__loop = None
        if not threads_available(self._context.get_property(PROP_THREADS_AVAILABLE)):
            try:
                self.__loop = asyncio.get_running_loop()
            except RuntimeError:
                raise RuntimeError(
                    "A @Temporal dependency without threads must be started from its event loop "
                    "(no running loop here)"
                ) from None
        super().start()

    def __start_timer(self) -> threading.Timer | _LoopTimer:
        """
        Starts the delayed unbind timer

        :raise RuntimeError: The timer can't start
        """
        if self.__loop is not None:
            return _LoopTimer(self.__loop, self.__timeout, self.__unbind_call, False)

        timer = threading.Timer(self.__timeout, self.__unbind_call, (False,))
        timer.start()
        return timer

    def on_service_arrival(self, svc_ref: ServiceReference[Any]) -> None:
        """
        Called when a service has been registered in the framework

        :param svc_ref: A service reference
        """
        with self._lock:
            if self.reference is None:
                assert self._context is not None and self._ipopo_instance is not None

                # Inject the service
                service = self._context.get_service(svc_ref)
                self.reference = svc_ref
                self._value.set_service(service)
                self.__still_valid = True

                # Cancel timer
                self.__cancel_timer()

                # Bind the service
                self._ipopo_instance.bind(self, self._value, self.reference)

    def on_service_departure(self, svc_ref: ServiceReference[Any]) -> None:
        """
        Called when a service has been unregistered from the framework

        :param svc_ref: A service reference
        """
        with self._lock:
            if svc_ref is self.reference:
                # Look for a replacement
                assert self._context is not None and self._ipopo_instance is not None
                pending_ref = self._context.get_service_reference(
                    self.requirement.lookup_specification, self.requirement.lookup_filter
                )

                # Started before any change: if it fails, the dependency is left as it was.
                # The timer can't call back before the end of this block: it takes the lock
                timer = self.__start_timer() if pending_ref is None else None

                # Forget about the service
                self._value.unset_service()
                self.reference = None
                self._pending_ref = pending_ref

                if timer is not None:
                    # No replacement found yet, wait a little
                    self.__still_valid = True
                    self.__timer_args = (self._value, svc_ref)
                    self.__timer = timer
                else:
                    # Notify iPOPO immediately
                    self._ipopo_instance.unbind(self, self._value, svc_ref)

    def __cancel_timer(self) -> None:
        """
        Cancels the timer, and calls its target method immediately
        """
        if self.__timer is not None:
            self.__timer.cancel()
            self.__unbind_call(True)

        self.__timer_args = None
        self.__timer = None

    def __unbind_call(self, still_valid: bool) -> None:
        """
        Calls the iPOPO unbind method
        """
        with self._lock:
            if self.__timer is not None and self.__timer_args is not None:
                # Timeout expired, we're not valid anymore
                self.__timer = None
                self.__still_valid = still_valid
                assert self._ipopo_instance is not None
                self._ipopo_instance.unbind(self, self.__timer_args[0], self.__timer_args[1])

    def is_valid(self) -> bool:
        """
        Tests if the dependency is in a valid state
        """
        # Don't use the parent method: it will return true as the "_value"
        # member is not None
        return self.__still_valid or self._pending_ref is not None or self.requirement.optional
