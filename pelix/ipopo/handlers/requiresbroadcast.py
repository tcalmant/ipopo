#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
RequiresBroadcast handler implementation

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

import logging
import threading
from collections.abc import Iterable
from typing import Any, cast

import pelix.ipopo.constants as ipopo_constants
from pelix.constants import ActivatorProto, BundleActivator, BundleException
from pelix.framework import BundleContext
from pelix.internals.events import ServiceEvent
from pelix.internals.registry import ServiceListener, ServiceReference, ServiceRegistration
from pelix.ipopo.contexts import ComponentContext, Requirement
from pelix.ipopo.handlers import constants, requires
from pelix.ipopo.instance import StoredInstance

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["BroadcastDependency"]

# ------------------------------------------------------------------------------


class _HandlerFactory(requires._HandlerFactory):
    """
    Factory service for service registration handlers
    """

    def get_handlers(self, component_context: ComponentContext, instance: Any) -> Iterable[constants.Handler]:
        """
        Sets up service providers for the given component

        :param component_context: The ComponentContext bean
        :param instance: The component instance
        :return: The list of handlers associated to the given component
        """
        # Extract information from the context
        requirements = component_context.get_handler(ipopo_constants.HANDLER_REQUIRES_BROADCAST)
        requires_filters = component_context.properties.get(ipopo_constants.IPOPO_REQUIRES_FILTERS, None)

        # Prepare requirements (cast them as stored by decorator)
        requirements = cast(
            dict[str, tuple[Requirement, bool, bool]],
            self._prepare_requirements(requirements, requires_filters),
        )

        # Set up the runtime dependency handlers
        handlers = []
        for field, config in requirements.items():
            # Extract values from tuple
            requirement, muffle_ex, trace_ex = config

            # Construct the handler
            handlers.append(BroadcastDependency(field, requirement, muffle_ex, trace_ex))

        return handlers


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
        properties = {constants.PROP_HANDLER_ID: ipopo_constants.HANDLER_REQUIRES_BROADCAST}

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


class _ProxyDummy:
    """
    Dummy "Yes Man" object
    """

    def __init__(self, handler: "BroadcastDependency", name: str | None) -> None:
        """
        :param handler: The parent BroadcastHandler
        :param name: Name of this field
        """
        self.__handler = handler
        self.__name = name

    def __bool__(self) -> bool:
        """
        Returns True if at least one service is bound
        """
        return self.__handler.has_services()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """
        We have to handle a call
        """
        return self.__handler.handle_call(self.__name, args, kwargs)

    def __getattr__(self, member: str) -> Any:
        """
        Recursive proxy
        """
        if self.__name is not None:
            member = f"{self.__name}.{member}"

        return _ProxyDummy(self.__handler, member)


# ------------------------------------------------------------------------------


class BroadcastDependency(constants.DependencyHandler, ServiceListener):
    """
    Manages a required dependency field when a component is running
    """

    def __init__(
        self, field: str, requirement: Requirement, muffle_exceptions: bool, trace_exceptions: bool
    ) -> None:
        """
        Sets up the dependency

        :param field: The injected field name
        :param requirement: The Requirement describing this dependency
        :param muffle_exceptions: Flag to not propagate exceptions
        :param proxy_class: Class to use to emulate the missing requirement
        """
        # The lock of the component, given by manipulate()
        self._lock: threading.RLock

        # The iPOPO StoredInstance object (given during manipulation)
        self._ipopo_instance: StoredInstance | None = None

        # The bundle context
        self._context: BundleContext | None = None

        # The associated field
        self._field: str = field

        # The underlying requirement
        self.requirement: Requirement = requirement

        # Exception handling flags
        self._muffle_ex = muffle_exceptions
        self._trace_ex = trace_exceptions

        # Injected proxy
        self._proxy = _ProxyDummy(self, None)

        # The logger
        self._logger = logging.getLogger(f"<n/a>-RequiresBroadcast-{field}")

        # Reference -> Service
        self._services: dict[ServiceReference[Any], Any] = {}

        # Length of the future injected list
        self._future_len = 0

    def manipulate(self, stored_instance: StoredInstance, component_instance: Any) -> None:
        """
        Stores the given StoredInstance bean.

        :param stored_instance: The iPOPO component StoredInstance
        :param component_instance: The component instance
        """
        # Store the stored instance...
        self._ipopo_instance = stored_instance

        # Share the component lock: an injection is then atomic for check_lifecycle(), and the
        # handler and the component can't take their locks in opposite orders. The reference is
        # kept here, not read from _ipopo_instance, as clear() resets the latter while late
        # service events (after kill()) still need the lock
        self._lock = stored_instance.lock

        # ... and the bundle context
        self._context = stored_instance.bundle_context

        # Reset the logger
        self._logger = logging.getLogger(f"{stored_instance.name}-RequiresBroadcast-{self._field}")

        # Set the default value for the field if it is optional: the proxy
        if self.requirement.optional:
            setattr(component_instance, self._field, self._proxy)

    def clear(self) -> None:
        """
        Cleans up the manager. The manager can't be used after this method has
        been called
        """
        self._services.clear()
        self._future_len = 0
        self._ipopo_instance = None
        self._context = None
        self._muffle_ex = False
        self._trace_ex = False

    def get_bindings(self) -> list[ServiceReference[Any]]:
        """
        Retrieves the list of the references to the bound services

        :return: A list of ServiceReferences objects
        """
        # No lock: get_instance_details() reads a busy component without its lock
        return list(self._services.copy())

    def get_field(self) -> str:
        """
        Returns the name of the field handled by this handler
        """
        return self._field

    def get_kinds(self) -> tuple[str]:
        """
        Retrieves the kinds of this handler: 'dependency'

        :return: the kinds of this handler
        """
        return (constants.KIND_DEPENDENCY,)

    def get_value(self) -> Any:
        """
        Retrieves the value to inject in the component

        :return: The value to inject
        """
        if self._future_len > 0 or (self.requirement is not None and self.requirement.optional):
            # We got something to work on
            return self._proxy

        # Invalid state
        return None

    def is_valid(self) -> bool:
        """
        Tests if the dependency is in a valid state
        """
        return (self.requirement is not None and self.requirement.optional) or self._future_len > 0

    def has_services(self) -> bool:
        """
        Indicates if at least one service is bound (used by the proxy)
        """
        return self._future_len > 0

    def on_service_arrival(self, svc_ref: ServiceReference[Any]) -> bool:
        """
        Called when a service has been registered in the framework

        :param svc_ref: A service reference
        """
        with self._lock:
            if svc_ref in self._services:
                # We already know this service
                return False

            if self._context is None or self._ipopo_instance is None:
                raise ValueError("Requirement not set up")

            # Keep track of the service
            svc = self._services[svc_ref] = requires._get_service(self._context, svc_ref)
            self._future_len += 1

            # Bind it
            if not self._ipopo_instance.bind(self, svc, svc_ref):
                # Refused by the component (error logged): forget the service, never received
                del self._services[svc_ref]
                self._future_len -= 1
                self._context.unget_service(svc_ref)
                return False
            return True

    def on_service_departure(self, svc_ref: ServiceReference[Any]) -> bool:
        """
        Called when a service has been unregistered from the framework

        :param svc_ref: A service reference
        """
        with self._lock:
            try:
                svc = self._services[svc_ref]
            except KeyError:
                # Unknown reference
                return False

            # Future length decreases
            self._future_len -= 1

            if self._ipopo_instance is None:
                raise ValueError("Requirement not set up")

            # Unbind the service first (to keep access during invalidate)
            self._ipopo_instance.unbind(self, svc, svc_ref)

            try:
                # Clean up
                del self._services[svc_ref]
            except KeyError:
                # Ignore, as it might be a side effect
                pass

            return True

    def service_changed(self, event: ServiceEvent[Any]) -> None:
        """
        Called by the framework when a service event occurs
        """
        # kill() clears the handler under the component lock: test and handle the event under it too
        with self._lock:
            if self._ipopo_instance is None or not self._ipopo_instance.check_event(event):
                # stop() and clean() may have been called after we have been put
                # inside a listener list copy...
                # or we've been told to ignore this event
                return

            # Call sub-methods
            kind = event.get_kind()
            svc_ref = event.get_service_reference()

            if kind in (
                ServiceEvent.UNREGISTERING,
                ServiceEvent.MODIFIED_ENDMATCH,
            ):
                # Service gone or not matching anymore
                self.on_service_departure(svc_ref)
                return

            try:
                if kind == ServiceEvent.REGISTERED:
                    # Service coming
                    self.on_service_arrival(svc_ref)
            except constants._ServiceGone as ex:
                # Late event: the service has been unregistered since. Other errors, from
                # the injection itself, are left to the dispatcher, which logs them
                self._logger.debug("Ignoring the event of a service already gone: %s", ex)

    def start(self) -> None:
        """
        Starts the dependency manager
        """
        if self._context is None:
            raise ValueError("Requirement not set up")

        self._context.add_service_listener(
            self, self.requirement.lookup_filter, self.requirement.lookup_specification
        )

    def stop(self) -> list[tuple[Any, ServiceReference[Any]]] | None:
        """
        Stops the dependency manager (must be called before clear())

        :return: The removed bindings (list) or None
        """
        if self._context is None:
            raise ValueError("Requirement not set up")

        self._context.remove_service_listener(self)
        if self._services:
            return [(service, reference) for reference, service in self._services.items()]

        return None

    def try_binding(self) -> None:
        """
        Searches for the required service if needed

        :raise BundleException: Invalid ServiceReference found
        """
        with self._lock:
            if self._services:
                # We already are alive (not our first call)
                # => we are updated through service events
                return

            if self._context is None:
                raise ValueError("Requirement not set up")

            # Get all matching services
            refs: list[ServiceReference[Any]] | None = self._context.get_all_service_references(
                self.requirement.lookup_specification, self.requirement.lookup_filter
            )
            if not refs:
                # No match found
                return

            results = []
            try:
                # Bind all new reference
                for reference in refs:
                    added = self.on_service_arrival(reference)
                    if added:
                        results.append(reference)
            except constants._ServiceGone as ex:
                self._logger.debug("Error binding multiple references: %s", ex)

                # Undo what has just been done, ignoring errors
                for reference in results:
                    try:
                        self.on_service_departure(reference)
                    except BundleException as ex2:
                        self._logger.debug("Error cleaning up: %s", ex2)

                del results[:]
                raise

    def handle_call(self, members_str: str | None, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
        """
        Handles a call to the proxy
        """
        if members_str:
            all_members = members_str.split(".")
        else:
            all_members = []

        # The services are called outside of the component lock: one of them may wait for a
        # thread which needs that lock (e.g. to inject a service in this component)
        with self._lock:
            services = list(self._services.values())

        if not services:
            # Nothing we can do: return False
            return False

        any_success = False
        for svc in services:
            try:
                # Find the element to call
                to_call = svc
                for member in all_members:
                    to_call = getattr(to_call, member)
            except AttributeError:
                self._logger.warning("%s as no %s member", svc, members_str)
            else:
                try:
                    # Call it
                    to_call(*args, **kwargs)
                except Exception:
                    if not self._muffle_ex:
                        # Propagate if requested
                        raise

                    if self._trace_ex:
                        # Log it
                        self._logger.exception("Exception occurred")
                else:
                    any_success = True

        # True only if at least one underlying call actually succeeded
        return any_success
