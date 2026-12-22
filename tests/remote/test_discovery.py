#!/usr/bin/python
# -- Content-Encoding: UTF-8 --
"""
Tests remote services discovery using the JSON-RPC transport

:author: Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0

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

import importlib.util
import json
import os
import queue
import sys
import tempfile
import threading
import time
import traceback
import unittest
from collections.abc import Iterable
from typing import Any
from unittest import mock

import pelix.http
import pelix.remote
from pelix.framework import Bundle, Framework, FrameworkFactory, create_framework
from pelix.internals.registry import ServiceReference
from pelix.ipopo.constants import use_ipopo
from pelix.remote import security
from tests.utilities import WrappedProcess, is_server_reachable

try:
    # Try to import modules
    import multiprocessing
    from multiprocessing import Process, Queue  # noqa: F401

    # IronPython fails when creating a queue
    Queue()

    # Trick to avoid pytest hanging
    multiprocessing.set_start_method("spawn", force=True)
except ImportError:
    # Some interpreters don't have support for multiprocessing
    raise unittest.SkipTest("Interpreter doesn't support multiprocessing")

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------

SVC_SPEC = "pelix.test.remote"


class RemoteService:
    """
    Exported service
    """

    def __init__(self, state_queue: Queue, event: threading.Event) -> None:
        """
        Sets up members

        ;param state_queue: Queue to store status
        :param event: Stop event
        """
        self.state_queue = state_queue
        self.event = event

    def echo(self, value: Any) -> Any:
        """
        Returns the given value
        """
        self.state_queue.put("call-echo")
        return value

    def stop(self) -> None:
        """
        Stops the peer
        """
        self.event.set()


# ------------------------------------------------------------------------------


def load_framework(
    transport: str,
    discovery: str,
    components: Iterable[tuple[str, str] | tuple[str, str, dict[str, Any] | None]],
) -> Framework:
    """
    Starts a Pelix framework in the local process

    :param transport: Name of the transport bundle to install
    :param discovery: Name of the discovery bundle to install
    :param components: Tuples (factory, name, props) of instances to start
    """
    if discovery == "pelix.remote.discovery.mdns":
        # This test runs two Zeroconf() instances (this process and the spawned
        # one) on the same host, both binding UDP 5353 with SO_REUSEPORT (set
        # by the zeroconf package). It seems that in some conditions, one of the
        # two processes doesn't receive the goodbye packet of the other one,
        # keeping the service registered.
        mock.patch("zeroconf._utils.net.set_so_reuseport_if_available", lambda sock: None).start()

    all_bundles = [
        "pelix.ipopo.core",
        "pelix.http.basic",
        "pelix.remote.dispatcher",
        "pelix.remote.registry",
        discovery,
        transport,
    ]

    # Start the framework
    framework = create_framework(all_bundles)
    framework.start()

    with use_ipopo(framework.get_bundle_context()) as ipopo:
        # Start a HTTP service on a random port
        ipopo.instantiate(
            pelix.http.FACTORY_HTTP_BASIC,
            "http-server",
            {pelix.http.HTTP_SERVICE_ADDRESS: "0.0.0.0", pelix.http.HTTP_SERVICE_PORT: 0},
        )

        # Peers discover each other anonymously
        ipopo.instantiate(
            pelix.remote.FACTORY_REGISTRY_SERVLET, "dispatcher-servlet", {security.PROP_PERMISSION: "*"}
        )

        # Start other components
        for component in components:
            factory = component[0]
            name = component[1]
            opts = component[2] if len(component) == 3 else {}
            ipopo.instantiate(factory, name, opts)

    return framework


def export_framework(
    state_queue: Queue,
    transport: str,
    discovery: str,
    components: Iterable[tuple[str, str] | tuple[str, str, dict[str, Any]]],
) -> None:
    """
    Starts a Pelix framework, on the export side

    :param state_queue: Queue to store status
    :param transport: Name of the transport bundle to install
    :param discovery: Name of the discovery bundle to install
    :param components: Tuples (factory, name) of instances to start
    """
    try:
        # Load the framework
        framework = load_framework(transport, discovery, components)
        context = framework.get_bundle_context()

        # Ensure everything is there
        bundles = {b.get_symbolic_name(): b for b in context.get_bundles()}
        assert bundles[transport].get_state() == Bundle.ACTIVE
        assert bundles[discovery].get_state() == Bundle.ACTIVE

        # Register the exported service
        event = threading.Event()
        context.register_service(
            SVC_SPEC,
            RemoteService(state_queue, event),
            # Bound to all interfaces, for the multicast discovery: callers need a permission
            {pelix.remote.PROP_EXPORTED_INTERFACES: "*", security.PROP_PERMISSION: "*"},
        )

        # Send the ready state
        state_queue.put("ready")

        # Loop until the end message
        event.wait()

        # Stopping
        state_queue.put("stopping")
        framework.stop()
        framework.delete()
    except Exception as ex:  # noqa: BLE001
        state_queue.put(f"Error: {ex}\n{traceback.format_exc()}")


# ------------------------------------------------------------------------------


class HttpTransportsTest(unittest.TestCase):
    """
    Tests Pelix built-in Remote Services transports
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._load_framework = load_framework
        self._export_framework = export_framework

    def _run_test(
        self, discovery_bundle: str, discovery_factory: str, discovery_opts: dict[str, Any] | None = None
    ) -> None:
        """
        Runs a remote service call test

        :param discovery_bundle: Discovery implementation bundle to use
        :param discovery_factory: Name of the discovery factory
        :param discovery_opts: Initial parameters of the discovery component
        :raise queue.Empty: Peer took to long to answer
        :raise ValueError: Test failed
        """
        transport_bundle = "pelix.remote.json_rpc"

        # Define components
        components: list[tuple[str, str] | tuple[str, str, dict[str, Any] | None]] = [
            (pelix.remote.FACTORY_TRANSPORT_JSONRPC_EXPORTER, "rs-exporter"),
            (pelix.remote.FACTORY_TRANSPORT_JSONRPC_IMPORTER, "rs-importer"),
            (discovery_factory, "discovery", discovery_opts),
        ]

        # Start the remote framework
        status_queue = Queue()
        peer = WrappedProcess(
            target=self._export_framework, args=(status_queue, transport_bundle, discovery_bundle, components)
        )
        peer.start()

        try:
            # Wait for the ready state
            state = status_queue.get(True, 4)
            self.assertEqual(state, "ready")

            # Load the local framework (after the fork)
            framework = self._load_framework(transport_bundle, discovery_bundle, components)
            context = framework.get_bundle_context()

            # Look for the remote service
            for _ in range(10):
                svc_ref: ServiceReference[Any] | None = context.get_service_reference(SVC_SPEC)
                if svc_ref is not None:
                    break
                time.sleep(0.5)
            else:
                self.fail("Remote Service not found")

            # Get it
            svc = context.get_service(svc_ref)

            # Echo call
            for value in (None, "Test", 42, [1, 2, 3], {"a": "b"}):
                result = svc.echo(value)
                # Check state
                state = status_queue.get(True, 2)
                self.assertEqual(state, "call-echo")
                # Check result
                self.assertEqual(result, value)

            # Stop the peer
            svc.stop()

            # Wait for the peer to stop
            state = status_queue.get(True, 2)
            self.assertEqual(state, "stopping")

            # Wait a bit more, to let coverage save its files
            peer.join(1)

            # Look for the remote service (give it some time to unregister)
            for _ in range(15):
                svc_ref = context.get_service_reference(SVC_SPEC)
                if svc_ref is None:
                    break
                time.sleep(2)
            else:
                self.fail("Remote Service still registered")
        finally:
            # Stop everything (and delete the framework in any case
            try:
                FrameworkFactory.delete_framework()
            except:  # noqa: E722
                print("Error while deleting the framework", file=sys.stderr)

            try:
                peer.kill()
                peer.join(5)
                peer.close()
            finally:
                status_queue.close()

    def test_multicast(self) -> None:
        """
        Tests the Multicast discovery
        """
        try:
            self._run_test("pelix.remote.discovery.multicast", pelix.remote.FACTORY_DISCOVERY_MULTICAST)
        except queue.Empty:
            # Process error
            self.fail("Remote framework took to long to reply")

    def test_mdns(self) -> None:
        """
        Tests the mDNS/Zeroconf discovery
        """
        if importlib.util.find_spec("zeroconf") is None:
            self.skipTest("zeroconf is missing: can't test mDNS discovery")

        try:
            self._run_test(
                "pelix.remote.discovery.mdns", pelix.remote.FACTORY_DISCOVERY_ZEROCONF, {"zeroconf.ttl": 10}
            )
        except queue.Empty:
            # Process error
            self.fail("Remote framework took to long to reply")

    def test_mqtt(self) -> None:
        """
        Tests the MQTT discovery
        """
        if importlib.util.find_spec("paho") is None:
            self.skipTest("paho is missing: can't test MQTT discovery")

        if not is_server_reachable("localhost", 1883):
            self.skipTest("No MQTT broker on localhost:1883: can't test MQTT discovery")

        with tempfile.TemporaryDirectory() as folder:
            key_file = os.path.join(folder, "group.key")
            with open(key_file, "wb") as file:
                file.write(b"k" * 32)
            os.chmod(key_file, 0o600)

            for opts in ({}, {security.PROP_DISCOVERY_KEY_FILE: key_file}):
                with self.subTest(opts=opts):
                    try:
                        self._run_test(
                            "pelix.remote.discovery.mqtt", pelix.remote.FACTORY_DISCOVERY_MQTT, opts
                        )
                    except queue.Empty:
                        # Process error
                        self.fail("Remote framework took to long to reply")

    def test_mqtt_signed_messages(self) -> None:
        """
        With a group key, the MQTT discovery only handles the messages signed with it
        """
        if importlib.util.find_spec("paho") is None:
            self.skipTest("paho is missing: can't test MQTT discovery")

        from pelix.remote.discovery.mqtt import MqttDiscovery

        key = b"k" * 32
        discovery = MqttDiscovery()
        discovery._framework_uid = "local-fw"
        discovery.__dict__["_MqttDiscovery__signer"] = security.DiscoverySigner(key)
        discovery._registry = registry = mock.MagicMock()
        handle = vars(MqttDiscovery)["_MqttDiscovery__on_message"].__get__(discovery)

        signed = json.dumps(security.DiscoverySigner(key).sign({"event": "lost", "payload": "fw-2"}))
        for name, payload in (
            ("unsigned", b"fw-2"),
            (
                "other key",
                json.dumps(security.DiscoverySigner(b"o" * 32).sign({"event": "lost", "payload": "fw-3"})),
            ),
            (
                "other event",
                json.dumps(security.DiscoverySigner(key).sign({"event": "discover", "payload": "fw-4"})),
            ),
            ("signed", signed),
            ("replayed", signed),
        ):
            with self.subTest(name=name):
                handle(None, mock.Mock(topic="pelix/app/remote-services/lost", payload=payload))
        registry.lost_framework.assert_called_once_with("fw-2")

    def test_mqtt_update_unknown_endpoint(self) -> None:
        """
        The MQTT discovery adds an updated endpoint it doesn't know, for example
        one removed by the import filter on a previous update
        """
        if importlib.util.find_spec("paho") is None:
            self.skipTest("paho is missing: can't test MQTT discovery")

        from pelix.remote.discovery.mqtt import MqttDiscovery

        endpoint = mock.Mock(uid="uid-1", properties={"a": 1})
        for known in (True, False):
            with self.subTest(known=known):
                discovery = MqttDiscovery()
                discovery._registry = registry = mock.MagicMock()
                registry.contains.return_value = known
                discovery._handle_update([endpoint])
                if known:
                    registry.update.assert_called_once_with("uid-1", {"a": 1})
                    registry.add.assert_not_called()
                else:
                    registry.add.assert_called_once_with(endpoint)
                    registry.update.assert_not_called()

    def test_redis(self) -> None:
        """
        Tests the Redis discovery
        """
        if importlib.util.find_spec("redis") is None:
            self.skipTest("redis is missing: can't test Redis discovery")

        if not is_server_reachable("localhost", 6379):
            self.skipTest("No Redis server on localhost:6379: can't test Redis discovery")

        try:
            self._run_test("pelix.remote.discovery.redis", pelix.remote.FACTORY_DISCOVERY_REDIS)
        except queue.Empty:
            # Process error
            self.fail("Remote framework took to long to reply")

    def test_zookeeper(self) -> None:
        """
        Tests the ZooKeeper discovery
        """
        if importlib.util.find_spec("kazoo") is None:
            self.skipTest("Kazoo is missing: can't test ZooKeeper discovery")

        if not is_server_reachable("localhost", 2181):
            self.skipTest("No ZooKeeper server on localhost:2181: can't test ZooKeeper discovery")

        try:
            self._run_test(
                "pelix.remote.discovery.zookeeper",
                pelix.remote.FACTORY_DISCOVERY_ZOOKEEPER,
                {"zookeeper.hosts": "localhost:2181"},
            )
        except queue.Empty:
            # Process error
            self.fail("Remote framework took to long to reply")


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
