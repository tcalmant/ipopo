#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix remote services: Zeroconf (mDNS) discovery and event notification

This module depends on the zeroconf package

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

import json
import logging
import socket
import sys
from collections.abc import Callable
from typing import Any, Protocol, cast

import zeroconf

import pelix.constants
import pelix.remote
from pelix.framework import BundleContext
from pelix.ipopo.decorators import ComponentFactory, Invalidate, Property, Provides, Requires, Validate
from pelix.remote import beans
from pelix.utilities import is_bytes, is_string, str2bool, to_str

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["DEFAULT_ZEROCONF_TYPE", "PELIX_TYPE_PREFIX", "ZeroconfDiscovery"]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------

DEFAULT_ZEROCONF_TYPE = "_pelix-rs._tcp.local."

PELIX_TYPE_PREFIX = "pelix-type:"
"""
Prefix of the pseudo-serialization format used for property values that can't be
represented in JSON. Format: ``pelix-type:<type name>:<value>``
"""

_SAFE_TYPES: dict[str, Callable[[str], Any]] = {
    "bool": str2bool,
    "float": float,
    "int": int,
    "str": str,
}
"""
Allowed types of the ``pelix-type:`` pseudo-serialization, and their converter.

Values come from mDNS records, which anyone on the local link can send: only types
that can be parsed without executing the payload are accepted.
"""


class _ZeroConfServiceListener(Protocol):
    """
    Protocol of a Zeroconf service listener, as it is not defined in the zeroconf
    package package anymore
    """

    def add_service(self, zc: zeroconf.Zeroconf, type_: str, name: str) -> None:
        """
        Called by Zeroconf when a record is updated

        :param zc: The Zeroconf instance than notifies of the modification
        :param type_: Service type
        :param name: Service name
        """
        ...

    def remove_service(self, zc: zeroconf.Zeroconf, type_: str, name: str) -> None:
        """
        Called by Zeroconf when a record is removed

        :param zc: The Zeroconf instance than notifies of the modification
        :param type_: Service type
        :param name: Service name
        """
        ...


@ComponentFactory(pelix.remote.FACTORY_DISCOVERY_ZEROCONF)
@Provides(pelix.remote.RemoteServiceExportEndpointListener)
@Property("_rs_type", pelix.remote.PROP_ZEROCONF_TYPE, DEFAULT_ZEROCONF_TYPE)
@Property("_ttl", "zeroconf.ttl", 60)
@Requires("_access", pelix.remote.SERVICE_DISPATCHER_SERVLET)
@Requires("_registry", pelix.remote.RemoteServiceRegistry)
class ZeroconfDiscovery(pelix.remote.RemoteServiceExportEndpointListener, _ZeroConfServiceListener):
    """
    Remote services discovery and notification using the module zeroconf
    """

    # Imported endpoints registry
    _registry: pelix.remote.RemoteServiceRegistry

    # Dispatcher access
    _access: pelix.remote.RemoteServiceDispatcherServlet

    # Service type for the Pelix dispatcher servlet
    DNS_DISPATCHER_TYPE = "_rs-dispatcher._tcp.local."

    def __init__(self) -> None:
        """
        Sets up the component
        """
        # Remote Service type
        self._rs_type: str = DEFAULT_ZEROCONF_TYPE

        # Zeroconf TTL
        self._ttl = 60

        # Framework UID
        self._fw_uid: str | None = None

        # Address of this framework
        self._address: bytes | None = None

        # Zeroconf
        self._zeroconf: zeroconf.Zeroconf | None = None
        self._browsers: list[zeroconf.ServiceBrowser] = []

        # Endpoint UID -> ServiceInfo
        self._export_infos: dict[str, zeroconf.ServiceInfo] = {}

        # mDNS name -> Endpoint UID
        self._imported_endpoints: dict[str, str] = {}

    @Validate
    def validate(self, context: BundleContext) -> None:
        """
        Component validated
        """
        # Get the framework UID
        self._fw_uid = context.get_property(pelix.constants.FRAMEWORK_UID)

        # Get the host address
        self._address = socket.inet_aton(socket.gethostbyname(socket.gethostname()))

        # Prepare Zeroconf
        self._zeroconf = zeroconf.Zeroconf()

        # Browse before registering the dispatcher, whose probing takes more
        # than a second: peers that announced themselves earlier, and could
        # be gone by then, are only found by browsing
        # Our Protocol is structurally a zeroconf listener, not a subclass of it
        listener = cast(zeroconf.ServiceListener, self)
        # Windows gives a unicast answer to a single one of the sockets sharing
        # the mDNS port: ask for multicast answers so that all frameworks of the
        # host get them
        question_type = zeroconf.DNSQuestionType.QM if sys.platform == "win32" else None
        self._rs_type = self._rs_type or DEFAULT_ZEROCONF_TYPE
        for svc_type in (ZeroconfDiscovery.DNS_DISPATCHER_TYPE, self._rs_type):
            self._browsers.append(
                zeroconf.ServiceBrowser(self._zeroconf, svc_type, listener, question_type=question_type)
            )

        # Register the dispatcher servlet as a service
        self.__register_servlet()

        _logger.debug("Zeroconf discovery validated")

    @Invalidate
    def invalidate(self, _: BundleContext) -> None:
        """
        Component invalidated
        """
        # Stop listeners
        for browser in self._browsers:
            browser.cancel()
        self._browsers.clear()

        # Close Zeroconf
        if self._zeroconf is not None:
            self._zeroconf.unregister_all_services()
            self._zeroconf.close()

        # Clean up
        self._export_infos.clear()
        self._zeroconf = None
        self._fw_uid = None

        _logger.debug("Zeroconf discovery invalidated")

    @staticmethod
    def _serialize_properties(props: dict[str, Any]) -> dict[str, Any]:
        """
        Converts properties values into strings
        """
        new_props: dict[str, Any] = {}

        for key, value in props.items():
            if is_string(value):
                new_props[key] = value
            else:
                try:
                    new_props[key] = json.dumps(value)
                except (TypeError, ValueError):
                    # Not JSON-serializable: fall back to the pseudo-serialization.
                    # Values of a type the reader doesn't accept are sent as plain
                    # strings rather than aborting the whole export.
                    type_name = type(value).__name__
                    if type_name not in _SAFE_TYPES:
                        _logger.warning(
                            "Property %s of type %s can't be serialized reliably: sending it as a string",
                            key,
                            type_name,
                        )

                    new_props[key] = f"{PELIX_TYPE_PREFIX}{type_name}:{value}"

        # FIXME: to simplify the usage with ECF, send single strings instead of
        # arrays
        for key in (
            pelix.constants.OBJECTCLASS,
            pelix.remote.PROP_IMPORTED_CONFIGS,
        ):
            try:
                new_props[key] = props[key][0]
            except KeyError:
                pass

        return new_props

    @staticmethod
    def _parse_pelix_type(key: str, value: str) -> Any:
        """
        Parses a ``pelix-type:<type name>:<value>`` pseudo-serialized value.

        The value comes from an mDNS record, i.e. from any host on the local link,
        so only the types listed in :const:`_SAFE_TYPES` are converted. Anything
        else is kept as a string: an unknown type is never interpreted.

        :param key: Name of the property being read (for logging)
        :param value: The raw ``pelix-type:`` string
        :return: The converted value, or the raw string if it can't be converted
        """
        parts = value.split(":", 2)
        if len(parts) != 3:
            _logger.warning("Malformed pseudo-serialized value for %s: %s", key, value)
            return value

        type_name, raw_value = parts[1:]
        converter = _SAFE_TYPES.get(type_name)
        if converter is None:
            _logger.warning(
                "Unsupported type %s for property %s: keeping its string value",
                type_name,
                key,
            )
            return raw_value

        try:
            return converter(raw_value)
        except (TypeError, ValueError) as ex:
            _logger.warning("Invalid %s value for property %s (%s): %s", type_name, key, raw_value, ex)
            return raw_value

    @staticmethod
    def _deserialize_properties(props: dict[bytes, bytes | None]) -> dict[str, Any]:
        """
        Converts properties values into their type
        """
        new_props: dict[str, Any] = {}
        for key, raw_value in props.items():
            key = to_str(key)
            if raw_value is None:
                new_props[key] = None
                continue

            value: str = to_str(raw_value) if is_bytes(raw_value) else cast(str, raw_value)

            try:
                try:
                    new_props[key] = json.loads(value)
                except (TypeError, ValueError):
                    if value.startswith(PELIX_TYPE_PREFIX):
                        # Pseudo-serialized
                        new_props[key] = ZeroconfDiscovery._parse_pelix_type(key, value)
                    else:
                        # String
                        new_props[key] = value
            except Exception as ex:  # noqa: BLE001
                _logger.error("Can't deserialize %s: %s", value, ex)

        return new_props

    def __register_servlet(self) -> None:
        """
        Registers the Pelix Remote Services dispatcher servlet as a service via mDNS
        """
        assert self._zeroconf is not None

        # Get the dispatcher servlet access
        access = self._access.get_access()
        if access is None:
            raise ValueError("No dispatcher servlet access to broadcast")

        # Convert properties to be stored as strings
        properties = {
            "pelix.version": pelix.__version__,
            pelix.remote.PROP_ENDPOINT_FRAMEWORK_UUID: self._fw_uid,
            "pelix.access.port": access[0],
            "pelix.access.path": access[1],
        }
        properties = self._serialize_properties(properties)

        # Prepare the service type
        svc_name = f"{self._fw_uid}.{ZeroconfDiscovery.DNS_DISPATCHER_TYPE}"

        # Prepare the mDNS entry
        info = zeroconf.ServiceInfo(
            ZeroconfDiscovery.DNS_DISPATCHER_TYPE,  # Type
            svc_name,  # Name
            addresses=[self._address] if self._address else None,  # Access address
            port=access[0],  # Access port
            properties=properties,
        )

        # Register the service
        self._zeroconf.register_service(info, self._ttl)

    def endpoints_added(self, endpoints: list[beans.ExportEndpoint]) -> None:
        """
        Multiple endpoints have been added

        :param endpoints: A list of ExportEndpoint beans
        """
        if self._zeroconf is None:
            _logger.error("Zeroconf is not ready")
            return

        # Get the dispatcher servlet port
        access = self._access.get_access()
        if access is None:
            _logger.error("Dispatcher servlet is not ready")
            return

        access_port = access[0]

        # Handle each one separately
        for endpoint in endpoints:
            self._endpoint_added(endpoint, access_port)

    def _endpoint_added(self, exp_endpoint: beans.ExportEndpoint, access_port: int) -> None:
        """
        A new service is exported

        :param exp_endpoint: An ExportEndpoint bean
        :param access_port: The dispatcher access port
        """
        if self._zeroconf is None:
            _logger.error("Zeroconf is not ready")
            return

        # Convert the export endpoint into an EndpointDescription bean
        endpoint = beans.EndpointDescription.from_export(exp_endpoint)

        # Get its properties
        properties = endpoint.get_properties()

        # Convert properties to be stored as strings
        properties = self._serialize_properties(properties)

        # Prepare the service name
        svc_name = f"{endpoint.get_id().replace('-', '')}.{self._rs_type}"

        # Prepare the mDNS entry
        info = zeroconf.ServiceInfo(
            self._rs_type,  # Type
            svc_name,  # Name
            addresses=[self._address] if self._address else None,  # Access address
            port=access_port,  # Access port
            properties=properties,
        )

        self._export_infos[exp_endpoint.uid] = info

        # Register the service, without probing (more than a second): the name
        # comes from a UUID, unlike the dispatcher's which can be configured
        self._zeroconf.register_service(info, self._ttl, cooperating_responders=True)

    def endpoint_updated(self, endpoint: beans.ExportEndpoint, old_properties: dict[str, Any] | None) -> None:
        """
        An end point is updated

        :param endpoint: The updated endpoint
        :param old_properties: Previous properties of the endpoint
        """
        # Not available...
        # TODO: register a temporary service while the update is performed ?
        return

    def endpoint_removed(self, endpoint: beans.ExportEndpoint) -> None:
        """
        An end point is removed

        :param endpoint: Endpoint being removed
        """
        if self._zeroconf is None:
            _logger.error("Zeroconf is not ready")
            return

        try:
            # Get the associated service info
            info = self._export_infos.pop(endpoint.uid)
        except KeyError:
            # Unknown service
            _logger.debug("Unknown removed endpoint: %s", endpoint)
        else:
            # Unregister the service
            self._zeroconf.unregister_service(info)

    def _get_service_info(
        self, svc_type: str, name: str, max_retries: int = 10
    ) -> zeroconf.ServiceInfo | None:
        """
        Tries to get information about the given mDNS service

        :param svc_type: Service type
        :param name: Service name
        :param max_retries: Number of retries before timeout
        :return: A ServiceInfo bean
        """
        info = None
        retries = 0
        while self._zeroconf is not None and info is None and retries < max_retries:
            # Try to get information about the service...
            info = self._zeroconf.get_service_info(svc_type, name)
            retries += 1

        return info

    def add_service(self, zc: zeroconf.Zeroconf, type_: str, name: str) -> None:
        """
        Called by Zeroconf when a record is updated

        :param zc: The Zeroconf instance than notifies of the modification
        :param type_: Service type
        :param name: Service name
        """
        # Get information about the service
        info = self._get_service_info(type_, name)
        if info is None:
            _logger.warning("Timeout reading service information: %s - %s", type_, name)
            return

        # Read properties
        properties = self._deserialize_properties(info.properties)

        try:
            sender_uid = properties[pelix.remote.PROP_ENDPOINT_FRAMEWORK_UUID]
            if sender_uid == self._fw_uid:
                # We sent this message
                return
        except KeyError:
            # Not a Pelix message
            _logger.warning("Not a Pelix record: %s", properties)
            return

        addresses: list[str] | None = None
        if info.addresses:
            addresses = [socket.inet_ntoa(addr) for addr in info.addresses]
        elif info.server:
            addresses = [info.server]

        if type_ == ZeroconfDiscovery.DNS_DISPATCHER_TYPE:
            # Dispatcher servlet found, get source info
            if info.port is None:
                _logger.warning("Ignore discovered service with no port information: %s", info)
                return

            if not addresses:
                _logger.warning("Ignore discovered service with no server information: %s", info)
                return

            self._access.send_discovered(addresses[0], info.port, properties["pelix.access.path"])
        elif type_ == self._rs_type:
            # Remote service: records come from the network, a malformed one
            # must be ignored instead of raising an error in the Zeroconf thread
            try:
                # Get the first available configuration
                configuration = properties[pelix.remote.PROP_IMPORTED_CONFIGS]
                if not isinstance(configuration, str):
                    configuration = configuration[0]

                # Ensure we have a list of specifications
                specs = properties[pelix.constants.OBJECTCLASS]
                if isinstance(specs, str):
                    specs = [specs]

                # Make an import bean
                endpoint = beans.ImportEndpoint(
                    properties[pelix.remote.PROP_ENDPOINT_ID],
                    properties[pelix.remote.PROP_ENDPOINT_FRAMEWORK_UUID],
                    [configuration],
                    properties.get(pelix.remote.PROP_ENDPOINT_NAME),
                    specs,
                    properties,
                )
                # As the dispatcher servlet does for the endpoints it receives
                endpoint.server = addresses[0] if addresses else None
            except KeyError as ex:
                # Log a warning on incomplete endpoints
                _logger.warning(
                    "Incomplete endpoint description, missing %s: %s",
                    ex,
                    properties,
                )
                return
            else:
                # Register the endpoint
                if self._registry.add(endpoint):
                    # Associate the mDNS name to the endpoint on success
                    self._imported_endpoints[name] = endpoint.uid

    def remove_service(self, zc: zeroconf.Zeroconf, type_: str, name: str) -> None:
        """
        Called by Zeroconf when a record is removed

        :param zc: The Zeroconf instance than notifies of the modification
        :param type_: Service type
        :param name: Service name
        """
        if type_ == self._rs_type:
            # Get information about the service
            try:
                # Get the stored endpoint UID
                uid = self._imported_endpoints.pop(name)
            except KeyError:
                # Unknown service
                return
            else:
                # Remove it
                self._registry.remove(uid)
        elif type_ == ZeroconfDiscovery.DNS_DISPATCHER_TYPE:
            # A dispatcher servlet is gone
            fw_uid = name.split(".", 1)[0]
            if fw_uid == self._fw_uid:
                # Local message: ignore
                return

            # Remote framework is lost
            self._registry.lost_framework(fw_uid)

    def update_service(self, zc: zeroconf.Zeroconf, type_: str, name: str) -> None:
        """
        Called by Zeroconf when a record is removed

        :param zc: The Zeroconf instance than notifies of the modification
        :param type_: Service type
        :param name: Service name
        """
        if type_ == ZeroconfDiscovery.DNS_DISPATCHER_TYPE:
            fw_uid = name.split(".", 1)[0]
            if fw_uid == self._fw_uid:
                # Local message: ignore
                return

            # Framework updates should not happen: consider a removal/addition
            self.remove_service(zc, type_, name)
            self.add_service(zc, type_, name)
        elif type_ == self._rs_type:
            # Remote service update: get the stored endpoint UID, kept for the future removal
            uid = self._imported_endpoints.get(name)
            if uid is None or not self._registry.contains(uid):
                # Unknown service, or removed by the import filter on a previous update:
                # try to add it
                self._imported_endpoints.pop(name, None)
                self.add_service(zc, type_, name)
            else:
                # Get information about the known service
                info = self._get_service_info(type_, name)
                if info is None:
                    _logger.warning("Timeout reading service information: %s - %s", type_, name)
                    return

                # Update local endpoint
                properties = self._deserialize_properties(info.properties)
                self._registry.update(uid, properties)
