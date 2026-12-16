#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix remote services: Abstract RPC implementation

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

**TODO:**
* "system" methods (list, help, ...)
"""

import abc
import http.client
import logging
import threading
import uuid
from abc import abstractmethod
from collections.abc import Iterable
from typing import Any, NamedTuple, TypeVar

import pelix.remote.beans
from pelix import constants
from pelix.framework import BundleContext
from pelix.internals.registry import ServiceReference, ServiceRegistration
from pelix.ipopo.decorators import Invalidate, Property, Provides, Validate
from pelix.remote import PROP_CLIENT_MAX_RESPONSE_SIZE, PROP_CLIENT_TIMEOUT, RemoteServiceError, security

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "AbstractRpcServiceExporter",
    "AbstractRpcServiceImporter",
    "ClientLimits",
    "get_client_limits",
    "read_response",
]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

DEFAULT_CLIENT_TIMEOUT = 30.0
""" Default value of the ``pelix.remote.client.timeout`` framework property """

DEFAULT_CLIENT_MAX_RESPONSE_SIZE = 16 * 1024 * 1024
""" Default value of the ``pelix.remote.client.max_response_size`` framework property """

# ------------------------------------------------------------------------------


class ClientLimits(NamedTuple):
    """
    Limits of the calls to other frameworks, which may be slow or hostile
    """

    timeout: float | None
    """ Timeout of the network operations, in seconds (None: no timeout) """

    max_size: int | None
    """ Maximum size of a response, in bytes (None: no limit) """


_T = TypeVar("_T", int, float)


def _read_limit(context: BundleContext, name: str, kind: type[_T], default: _T) -> _T | None:
    """
    Reads a positive limit from the framework properties

    :param context: A bundle context
    :param name: Name of the framework property
    :param kind: Type of the limit
    :param default: Value to use if the property is missing or invalid
    :return: The limit, or None if it is lesser than or equal to 0
    """
    value = context.get_property(name)
    if value is None:
        return default

    try:
        limit = kind(value)
    except (TypeError, ValueError):
        _logger.warning("Invalid %s: %r, using %s", name, value, default)
        return default

    return limit if limit > 0 else None


def get_client_limits(context: BundleContext) -> ClientLimits:
    """
    Reads the limits of the calls to other frameworks from the framework properties

    :param context: A bundle context
    :return: The client limits
    """
    return ClientLimits(
        _read_limit(context, PROP_CLIENT_TIMEOUT, float, DEFAULT_CLIENT_TIMEOUT),
        _read_limit(context, PROP_CLIENT_MAX_RESPONSE_SIZE, int, DEFAULT_CLIENT_MAX_RESPONSE_SIZE),
    )


def read_response(response: http.client.HTTPResponse, max_size: int | None) -> bytes:
    """
    Reads the body of an HTTP response, up to the given size

    :param response: An HTTP response
    :param max_size: Maximum size of the body (None: no limit)
    :return: The body of the response
    :raise RemoteServiceError: The body is bigger than the maximum size
    """
    if max_size is None:
        return response.read()

    data = response.read(max_size + 1)
    if len(data) > max_size:
        raise RemoteServiceError(f"Response bigger than {max_size} bytes")
    return data


# ------------------------------------------------------------------------------


@Provides(pelix.remote.RemoteServiceExportProvider)
@Property("_kinds", pelix.remote.PROP_REMOTE_CONFIGS_SUPPORTED)
@Property("_allowed_clients", security.PROP_ALLOWED_CLIENTS, None)
class AbstractRpcServiceExporter(pelix.remote.RemoteServiceExportProvider):
    """
    Abstract Remote Services exporter
    """

    def __init__(self) -> None:
        """
        Sets up the exporter
        """
        # Bundle context
        self._context: BundleContext | None = None

        # Framework UID
        self._framework_uid: str | None = None

        # Handled configurations
        self._kinds: list[str] = []

        # Clients allowed without permission: the property, then its parsed networks
        self._allowed_clients: Any = None
        self._allowed_networks: tuple[Any, ...] = ()

        # Exported services: Name -> ExportEndpoint
        self.__endpoints: dict[str, pelix.remote.beans.ExportEndpoint] = {}

        # Thread safety
        self.__lock = threading.Lock()

    def dispatch(self, method: str, params: Iterable[Any] | dict[str, Any]) -> Any:
        """
        Called by the servlet: calls the method of an exported service
        """
        # Get the best matching name, while no (un)export changes the endpoints (not during the call)
        matching = None
        len_found = 0
        with self.__lock:
            for name in self.__endpoints:
                if len(name) > len_found and method.startswith(name + "."):
                    # Better matching end point name (longer that previous one)
                    matching = name
                    len_found = len(matching)

            endpoint = self.__endpoints.get(matching) if matching is not None else None

        if matching is None or endpoint is None:
            # No end point name match
            raise RemoteServiceError(f"No end point found for: {method}")

        # Extract the method name. (+1 for the trailing dot)
        method_name = method[len_found + 1 :]

        assert self._context is not None
        reference = endpoint.reference
        security.check_call(
            self._context, reference.get_properties(), matching, self.is_local_only(), self._allowed_networks
        )

        # Get the method: only the public API of the exported specifications can be called remotely
        method_ref = security.get_remote_method(
            endpoint.instance, method_name, pelix.remote.beans.compute_exported_specifications(reference)
        )
        if method_ref is None:
            # Same error as an unknown method: a caller must not be able to tell
            # a refused method from a missing one
            _logger.warning("Refused remote call to %s on endpoint %s", method_name, matching)
            raise RemoteServiceError(f"Unknown method {method}")

        # Call it (let the errors be propagated)
        if isinstance(params, dict):
            return method_ref(**params)

        return method_ref(*params)

    def is_local_only(self) -> bool:
        """
        Tells if the transport can only be reached from the local host, in which case
        exported services which declare no permission can be called by anybody

        :return: True if only local callers can reach the transport
        """
        return False

    def handles(self, configs: None | str | Iterable[str]) -> bool:
        """
        Checks if this provider handles the given configuration types

        :param configs: Configuration types
        """
        if configs is None or configs == "*":
            # 'Matches all'
            return True

        return bool(set(configs).intersection(self._kinds))

    def export_service(
        self, svc_ref: ServiceReference[Any], name: str, fw_uid: str | None
    ) -> pelix.remote.beans.ExportEndpoint | None:
        """
        Prepares an export endpoint

        :param svc_ref: Service reference
        :param name: Endpoint name
        :param fw_uid: Framework UID
        :return: An ExportEndpoint bean
        :raise NameError: Already known name
        :raise BundleException: Error getting the service
        """
        with self.__lock:
            assert self._context is not None

            # Prepare extra properties
            extra_props = self.make_endpoint_properties(svc_ref, name, fw_uid)

            try:
                # Check if the name has been changed by the exporter
                name = extra_props[pelix.remote.PROP_ENDPOINT_NAME]
            except KeyError:
                # Name not updated
                pass

            if name in self.__endpoints:
                # Already known end point
                raise NameError(f"Already known end point {name} for kinds {','.join(self._kinds)}")

            # Get the service (let it raise a BundleException if any
            service = self._context.get_service(svc_ref)

            # Prepare the export endpoint
            try:
                endpoint = pelix.remote.beans.ExportEndpoint(
                    str(uuid.uuid4()),
                    fw_uid,
                    self._kinds,
                    name,
                    svc_ref,
                    service,
                    extra_props,
                )
            except ValueError:
                # No specification to export (specifications filtered, ...)
                return None

            # Store information
            self.__endpoints[name] = endpoint

            # Return the endpoint bean
            return endpoint

    def update_export(
        self,
        endpoint: pelix.remote.beans.ExportEndpoint,
        new_name: str,
        old_properties: dict[str, Any] | None,
    ) -> None:
        """
        Updates an export endpoint

        :param endpoint: An ExportEndpoint bean
        :param new_name: Future endpoint name
        :param old_properties: Previous properties
        :raise NameError: Rename refused
        """
        with self.__lock:
            try:
                if self.__endpoints[new_name] is not endpoint:
                    # Reject the new name, as an endpoint uses it
                    raise NameError(f"New name of {endpoint.name} already used: {new_name}")
                else:
                    # Name hasn't changed
                    pass
            except KeyError:
                # Update the name of the endpoint
                old_name = endpoint.name
                endpoint.rename(new_name)

                # No endpoint matches the new name: update the storage
                self.__endpoints[new_name] = self.__endpoints.pop(old_name)

    def unexport_service(self, endpoint: pelix.remote.beans.ExportEndpoint) -> None:
        """
        Deletes an export endpoint

        :param endpoint: An ExportEndpoint bean
        """
        with self.__lock:
            assert self._context is not None

            # Clean up storage
            del self.__endpoints[endpoint.name]

            # Release the service
            svc_ref = endpoint.reference
            self._context.unget_service(svc_ref)

    def make_endpoint_properties(
        self, svc_ref: ServiceReference[Any], name: str, fw_uid: str | None
    ) -> dict[str, Any]:
        """
        Prepare properties for the ExportEndpoint to be created

        :param svc_ref: Service reference
        :param name: Endpoint name
        :param fw_uid: Framework UID
        :return: A dictionary of extra endpoint properties
        """
        raise NotImplementedError(
            f"make_endpoint_properties() not implemented by class {type(self).__name__}"
        )

    @Validate
    def validate(self, context: BundleContext) -> None:
        """
        Component validated
        """
        # Refuse an invalid entry rather than ignore it: it was meant to restrict something
        self._allowed_networks = security.parse_networks(self._allowed_clients)

        # Store the context
        self._context = context

        # Store the framework UID
        self._framework_uid = context.get_property(constants.FRAMEWORK_UID)

    @Invalidate
    def invalidate(self, context: BundleContext) -> None:
        """
        Component invalidated
        """
        with self.__lock:
            # Release the services the dispatcher didn't unexport, then clean up the storage
            for endpoint in self.__endpoints.values():
                context.unget_service(endpoint.reference)
            self.__endpoints.clear()

        # Clean up members
        self._context = None
        self._framework_uid = None


# ------------------------------------------------------------------------------


@Provides(pelix.remote.RemoteServiceImportEndpointListener)
@Property("_kinds", pelix.remote.PROP_REMOTE_CONFIGS_SUPPORTED)
class AbstractRpcServiceImporter(abc.ABC, pelix.remote.RemoteServiceImportEndpointListener):
    """
    Abstract Remote Services importer
    """

    def __init__(self) -> None:
        """
        Sets up the exporter
        """
        # Bundle context
        self._context: BundleContext | None = None

        # Framework UID
        self._framework_uid: str | None = None

        # Component properties
        self._kinds: list[str] = []

        # Registered services (endpoint UID -> ServiceReference)
        self.__registrations: dict[str, ServiceRegistration[Any]] = {}
        self.__lock = threading.Lock()

    def endpoint_added(self, endpoint: pelix.remote.beans.ImportEndpoint) -> None:
        """
        An end point has been imported
        """
        configs = set(endpoint.configurations)
        if "*" not in configs and not configs.intersection(self._kinds):
            # Not for us
            return

        with self.__lock:
            assert self._context is not None

            if endpoint.uid in self.__registrations:
                # Already known endpoint
                return

            # Prepare a proxy
            svc = self.make_service_proxy(endpoint)
            if svc is None:
                return

            # Register it as a service
            # The peer must not be able to outrank the local services
            properties = security.cap_ranking(self._context, endpoint.properties)
            svc_reg = self._context.register_service(endpoint.specifications, svc, properties)

            # Store references
            self.__registrations[endpoint.uid] = svc_reg

    def endpoint_updated(
        self, endpoint: pelix.remote.beans.ImportEndpoint, old_properties: dict[str, Any] | None
    ) -> None:
        """
        An end point has been updated
        """
        with self.__lock:
            try:
                # Update service registration properties
                assert self._context is not None
                self.__registrations[endpoint.uid].set_properties(
                    security.cap_ranking(self._context, endpoint.properties)
                )
            except KeyError:
                # Unknown end point
                return

    def endpoint_removed(self, endpoint: pelix.remote.beans.ImportEndpoint) -> None:
        """
        An end point has been removed
        """
        with self.__lock:
            try:
                # Pop reference and unregister the service
                self.__registrations.pop(endpoint.uid).unregister()
            except KeyError:
                # Unknown end point
                return
            else:
                # Clear the proxy
                self.clear_service_proxy(endpoint)

    @abstractmethod
    def make_service_proxy(self, endpoint: pelix.remote.beans.ImportEndpoint) -> Any:
        """
        Creates the proxy for the given ImportEndpoint

        :param endpoint: An ImportEndpoint bean
        :return: A service proxy
        """
        ...

    @abstractmethod
    def clear_service_proxy(self, endpoint: pelix.remote.beans.ImportEndpoint) -> None:
        """
        Destroys the proxy made for the given ImportEndpoint

        :param endpoint: An ImportEndpoint bean
        """
        ...

    @Validate
    def validate(self, context: BundleContext) -> None:
        """
        Component validated
        """
        # Store the bundle context and the framework UID
        self._context = context
        self._framework_uid = context.get_property(constants.FRAMEWORK_UID)

    @Invalidate
    def invalidate(self, context: BundleContext) -> None:
        """
        Component invalidated
        """
        # Unregister all of our services
        for svc_reg in self.__registrations.values():
            svc_reg.unregister()

        # Clean up members
        self.__registrations.clear()
        self._context = None
        self._framework_uid = None
