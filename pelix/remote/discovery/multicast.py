#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix remote services: Multicast discovery and event notification

A discovery packet contains the access to the dispatcher servlet, which
can be used to get the end points descriptions.
An event notification packet contain an end point UID, a kind of event and the
previous service properties (if the event is an update).

**WARNING:** Do not forget to open the UDP ports used for the multicast, even
when using remote services on the local host only.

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
import os
import select
import socket
import struct
import sys
import threading
from collections.abc import Iterable
from typing import Any

import pelix.constants
import pelix.remote
from pelix.framework import BundleContext
from pelix.ipopo.decorators import ComponentFactory, Invalidate, Property, Provides, Requires, Validate
from pelix.ipv6utils import ipproto_ipv6
from pelix.remote import security
from pelix.remote.beans import ExportEndpoint
from pelix.utilities import to_bytes, to_str

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["MulticastDiscovery", "close_multicast_socket", "create_multicast_socket", "make_mreq"]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

MAX_DATAGRAM_SIZE = 65535
""" Size of the reception buffer: the largest UDP datagram (16-bit length field, RFC 768) """

# ------------------------------------------------------------------------------

if os.name == "nt":
    # Windows Specific code
    def pton(family: Any, address: str) -> bytes:
        """
        Calls WSAStringToAddressA to mimic inet_pton

        :param family: Socket family
        :param address: A string address
        :return: The binary form of the given address
        """
        if family == socket.AF_INET:
            return socket.inet_aton(address)
        elif family == socket.AF_INET6:
            # Do it using WinSocks
            import ctypes

            winsock = ctypes.windll.ws2_32

            # Prepare structure
            class sockaddr_in6(ctypes.Structure):
                """
                Definition of the C structure 'sockaddr_in6'
                """

                _fields_ = [
                    ("sin6_family", ctypes.c_short),
                    ("sin6_port", ctypes.c_ushort),
                    ("sin6_flowinfo", ctypes.c_ulong),
                    ("sin6_addr", ctypes.c_ubyte * 16),
                    ("sin6_scope_id", ctypes.c_ulong),
                ]

            # Prepare pointers
            addr_ptr = ctypes.c_char_p(to_bytes(address))

            out_address = sockaddr_in6()
            size = ctypes.c_int(ctypes.sizeof(sockaddr_in6))

            # Second call
            winsock.WSAStringToAddressA(addr_ptr, family, 0, ctypes.byref(out_address), ctypes.byref(size))
            return bytearray(out_address.sin6_addr)
        else:
            raise ValueError(f"Unhandled socket family: {family}")

else:
    # Other systems
    def pton(family: Any, address: str) -> bytes:
        """
        Calls inet_pton

        :param family: Socket family
        :param address: A string address
        :return: The binary form of the given address
        """
        return socket.inet_pton(family, address)


# ------------------------------------------------------------------------------


def make_mreq(family: socket.AddressFamily, address: str) -> bytes:
    """
    Makes a mreq structure object for the given address and socket family.

    :param family: A socket family (AF_INET or AF_INET6)
    :param address: A multicast address (group)
    :raise ValueError: Invalid family or address
    """
    if not address:
        raise ValueError("Empty address")

    # Convert the address to a binary form
    group_bin = pton(family, address)

    if family == socket.AF_INET:
        # IPv4
        # struct ip_mreq
        # {
        #     struct in_addr imr_multiaddr; /* IP multicast address of group */
        #     struct in_addr imr_interface; /* local IP address of interface */
        # };
        # "=I" : Native order, standard size unsigned int
        return group_bin + struct.pack("=I", socket.INADDR_ANY)

    elif family == socket.AF_INET6:
        # IPv6
        # struct ipv6_mreq {
        #    struct in6_addr ipv6mr_multiaddr;
        #    unsigned int    ipv6mr_interface;
        # };
        # "@I" : Native order, native size unsigned int
        return group_bin + struct.pack("@I", 0)

    raise ValueError(f"Unknown family {family}")


# ------------------------------------------------------------------------------


def create_multicast_socket(address: str, port: int) -> tuple[socket.socket, str, int]:
    """
    Creates a multicast socket according to the given address and port.
    Handles both IPv4 and IPv6 addresses.

    :param address: Multicast address/group
    :param port: Socket port
    :return: A tuple (socket, listening address, bound port)
    :raise ValueError: Invalid address or port
    """
    # Get the information about a datagram (UDP) socket, of any family
    try:
        addrs_info = socket.getaddrinfo(address, port, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    except socket.gaierror:
        raise ValueError(f"Error retrieving address information ({address}, {port})")

    if len(addrs_info) > 1:
        _logger.debug("More than one address information found. Using the first one.")

    # Get the first entry : (family, socktype, proto, canonname, sockaddr)
    addr_info = addrs_info[0]

    # Only accept IPv4/v6 addresses
    if addr_info[0] not in (socket.AF_INET, socket.AF_INET6):
        # Unhandled address family
        raise ValueError(f"Unhandled socket family : {addr_info[0]}")

    # Prepare the socket
    sock = socket.socket(addr_info[0], socket.SOCK_DGRAM, socket.IPPROTO_UDP)

    # Reuse address
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    SO_REUSEPORT = getattr(socket, "SO_REUSEPORT", None)
    if SO_REUSEPORT is not None:
        # Special for MacOS
        sock.setsockopt(socket.SOL_SOCKET, SO_REUSEPORT, 1)

    # Bind to the group, so that unicast packets aren't received (Windows can't)
    wildcard = ("0.0.0.0" if sock.family == socket.AF_INET else "::", port)
    if sys.platform == "win32":
        sock.bind(wildcard)
    else:
        try:
            sock.bind(addr_info[4])
        except OSError as ex:
            # An IPv6 link-local group without its scope ID (ff02::1%eth0) fails here
            _logger.warning("Can't bind to %s, receiving unicast packets too: %s", address, ex)
            sock.bind(wildcard)

    # Prepare the mreq structure to join the group
    # addrinfo[4] = (addr,port)
    mreq = make_mreq(sock.family, str(addr_info[4][0]))

    # Join the group
    if sock.family == socket.AF_INET:
        # IPv4
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)

        # Allow multicast packets to get back on this host
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)

    elif sock.family == socket.AF_INET6:
        # IPv6
        sock.setsockopt(ipproto_ipv6(), socket.IPV6_JOIN_GROUP, mreq)

        # Allow multicast packets to get back on this host
        sock.setsockopt(ipproto_ipv6(), socket.IPV6_MULTICAST_LOOP, 1)

    return sock, str(addr_info[4][0]), sock.getsockname()[1]


def close_multicast_socket(sock: socket.socket, address: str) -> None:
    """
    Cleans up the given multicast socket.
    Unregisters it of the multicast group.

    Parameters should be the result of create_multicast_socket

    :param sock: A multicast socket
    :param address: The multicast address used by the socket
    """
    if sock is None:
        return

    if address:
        # Prepare the mreq structure to join the group
        mreq = make_mreq(sock.family, address)

        # Quit group
        if sock.family == socket.AF_INET:
            # IPv4
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, mreq)
        elif sock.family == socket.AF_INET6:
            # IPv6
            sock.setsockopt(ipproto_ipv6(), socket.IPV6_LEAVE_GROUP, mreq)

    # Close the socket
    sock.close()


# ------------------------------------------------------------------------------


@ComponentFactory(pelix.remote.FACTORY_DISCOVERY_MULTICAST)
@Provides(pelix.remote.RemoteServiceExportEndpointListener)
@Requires("_access", pelix.remote.SERVICE_DISPATCHER_SERVLET)
@Requires("_registry", pelix.remote.RemoteServiceRegistry)
@Property("_group", "multicast.group", "239.0.0.1")
@Property("_port", "multicast.port", 42000)
@Property("_key_file", security.PROP_DISCOVERY_KEY_FILE, None)
class MulticastDiscovery:
    """
    Remote services discovery and notification using multicast packets
    """

    # End points registry
    _access: pelix.remote.RemoteServiceDispatcherServlet

    # Dispatcher access
    _registry: pelix.remote.RemoteServiceRegistry

    def __init__(self) -> None:
        """
        Sets up the component
        """
        # Framework UID
        self._fw_uid: str | None = None

        # Socket
        self._group = "239.0.0.1"
        self._port = 42000
        self._socket: socket.socket | None = None
        self._target: tuple[str, int] | None = None

        # Signature of the packets, if a group key is given
        self._key_file: str | None = None
        self._signer: security.DiscoverySigner | None = None

        # Reception loop
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def __make_basic_dict(self, event: str) -> dict[str, Any]:
        """
        Prepares basic common information contained into an event packet
        (access, framework UID, event type)

        :param event: The kind of event
        :return: A dictionary
        """
        # Get the dispatcher servlet access
        access = self._access.get_access()
        if not access:
            raise ValueError("No remote dispatcher servlet address found")

        # Make the event packet content
        return {
            "sender": self._fw_uid,
            "event": event,  # Kind of event
            "access": {"port": access[0], "path": access[1]},  # Access to the dispatcher servlet
        }

    def _make_endpoint_dict(self, event: str, endpoint: ExportEndpoint) -> dict[str, Any]:
        """
        Prepares an event packet containing a single endpoint

        :param event: The kind of event (update, remove)
        :param endpoint: An ExportEndpoint bean
        :return: A dictionary
        """
        # Basic packet information
        packet = self.__make_basic_dict(event)

        # Add endpoint information
        packet["uid"] = endpoint.uid
        if event == "update":
            # Give the new end point properties
            packet["new_properties"] = endpoint.make_import_properties()

        return packet

    def _make_endpoints_dict(self, event: str, endpoints: Iterable[ExportEndpoint]) -> dict[str, Any]:
        """
        Prepares an event packet containing multiple endpoints

        :param event: The kind of event (add)
        :param endpoints: A list of ExportEndpoint beans
        :return: A dictionary
        """
        # Basic packet information
        packet = self.__make_basic_dict(event)

        # Add endpoints information
        packet["uids"] = [endpoint.uid for endpoint in endpoints]

        return packet

    def __send_packet(self, data: str | bytes, target: tuple[str, int] | None = None) -> None:
        """
        Sends a UDP datagram to the given target, if given, or to the multicast group.

        :param data: The content of the datagram
        :param target: The packet target (can be None)
        """
        assert self._socket is not None

        if target is None:
            # Use the multicast target by default
            target = self._target
            if target is None:
                _logger.error("No multicast target to send the packet to.")
                return

        # Converts data to bytes
        data = to_bytes(data)

        # Send the data
        self._socket.sendto(data, 0, target)

    def __send_event(self, packet: dict[str, Any]) -> None:
        """
        Sends an event to the multicast group, signed if a group key is given

        :param packet: The event packet
        """
        if self._signer is not None:
            packet = self._signer.sign(packet)
        self.__send_packet(json.dumps(packet))

    def _send_discovery(self) -> None:
        """
        Sends a discovery packet, requesting others to indicate their services
        """
        self.__send_event(self.__make_basic_dict("discovery"))

    def endpoints_added(self, endpoints: list[ExportEndpoint]) -> None:
        """
        Multiple endpoints have been created
        """
        self.__send_event(self._make_endpoints_dict("add", endpoints))

    def endpoint_updated(self, endpoint: ExportEndpoint, old_properties: dict[str, Any] | None) -> None:
        """
        An end point is updated
        """
        self.__send_event(self._make_endpoint_dict("update", endpoint))

    def endpoint_removed(self, endpoint: ExportEndpoint) -> None:
        """
        An end point is removed
        """
        self.__send_event(self._make_endpoint_dict("remove", endpoint))

    def _handle_packet(self, sender: tuple[str, int], raw_data: str) -> None:
        """
        Calls the method associated to the kind of event indicated in the given
        packet.

        :param sender: The (address, port) tuple of the client
        :param raw_data: Raw packet content
        """
        # Decode content
        data = json.loads(raw_data)
        if self._signer is not None:
            data = self._signer.verify(data)
            if data is None:
                _logger.debug("Ignoring a packet without a valid signature from %s", sender)
                return

        # Avoid handling our own packets
        sender_uid = data["sender"]
        if sender_uid == self._fw_uid:
            return

        # Dispatch the event
        event = data["event"]
        if event == "discovery":
            # Discovery request
            access = data["access"]
            self._access.send_discovered(sender[0], access["port"], access["path"])
        elif event in ("add", "update", "remove"):
            # End point event
            self._handle_event_packet(sender, data)
        else:
            _logger.warning("Unknown event '%s' from %s", event, sender)

    def _handle_event_packet(self, sender: tuple[str, int], data: dict[str, Any]) -> None:
        """
        Handles an end point event packet

        :param sender: The (address, port) tuple of the client
        :param data: Decoded packet content
        """
        # Get the event
        event = data["event"]

        if event == "add":
            # Store it
            port = data["access"]["port"]
            path = data["access"]["path"]

            for uid in data["uids"]:
                # Get the description of the endpoint
                endpoint = self._access.grab_endpoint(sender[0], port, path, uid)
                if endpoint is not None:
                    # Register the endpoint
                    self._registry.add(endpoint)

        elif event == "remove":
            # Remove it
            self._registry.remove(data["uid"])

        elif event == "update":
            # Update it
            endpoint_uid = data["uid"]
            new_properties = data["new_properties"]
            self._registry.update(endpoint_uid, new_properties)

    def _read_loop(self) -> None:
        """
        Reads packets from the socket
        """
        while not self._stop_event.is_set():
            if self._socket is None:
                _logger.warning("Socket was closed.")
                break

            # Watch for content
            ready = select.select([self._socket], [], [], 1)
            if not ready[0]:
                continue

            try:
                # A smaller buffer truncates (Linux) or refuses (Winsock WSAEMSGSIZE) larger datagrams
                data, sender = self._socket.recvfrom(MAX_DATAGRAM_SIZE)
            except OSError as ex:
                # Only lose this datagram, not the reading thread
                _logger.error("Error reading the multicast socket: %s", ex)
                continue

            try:
                str_data = to_str(data)
                self._handle_packet(sender, str_data)
            except Exception:
                _logger.exception("Error handling the packet")

    @Validate
    def validate(self, context: BundleContext) -> None:
        """
        Component validated
        """
        # Ensure we have a valid port
        self._port = int(self._port)

        # Get the framework UID
        self._fw_uid = context.get_property(pelix.constants.FRAMEWORK_UID)

        # Fail here rather than run unsigned when a key was asked for
        self._signer = security.DiscoverySigner.from_file(self._key_file) if self._key_file else None
        if self._signer is None:
            _logger.warning(
                "Multicast discovery packets are not signed: any host of the network can announce endpoints. "
                "Set %s to share a group key",
                security.PROP_DISCOVERY_KEY_FILE,
            )

        # Create the socket
        self._socket, address, self._port = create_multicast_socket(self._group, self._port)

        # Store group access information
        self._target = (address, self._port)

        # Start the listening thread
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._read_loop)
        self._thread.start()

        # Send a discovery request
        self._send_discovery()

        _logger.debug(
            "Multicast discovery validated: group=%s port=%d",
            self._group,
            self._port,
        )

    @Invalidate
    def invalidate(self, _: BundleContext) -> None:
        """
        Component invalidated
        """
        # Stop the loop
        self._stop_event.set()

        if self._thread is not None:
            # Join the thread
            self._thread.join()

        if self._socket is not None and self._target:
            # Close the socket
            close_multicast_socket(self._socket, self._target[0])

        # Clean up
        self._thread = None
        self._socket = None
        self._target = None
        self._fw_uid = None

        _logger.debug("Multicast discovery invalidated")
