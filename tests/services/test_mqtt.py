#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the MQTT service

:author: Thomas Calmant
"""

import random
import shutil
import string
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock

import pelix.framework
from pelix import services
from pelix.internals.registry import ServiceReference

try:
    from pelix.misc.mqtt_client import MqttClient
    from pelix.services.mqtt import MqttConnectionFactory
    from tests.mqtt_utilities import find_mqtt_server
except ImportError:
    raise unittest.SkipTest("MQTT client library not available")

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

MQTT_SERVER = find_mqtt_server()

# ------------------------------------------------------------------------------


class Listener:
    """
    Sample listener
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self.messages: list[tuple[str, str | bytes, int]] = []

    def handle_mqtt_message(self, topic: str, payload: str | bytes, qos: int) -> None:
        """
        Got a message
        """
        self.messages.append((topic, payload, qos))


class MqttServiceTest(unittest.TestCase):
    """
    Tests the MQTT utility service
    """

    HOST = MQTT_SERVER
    PORT = 1883

    framework: pelix.framework.Framework
    config_ref: ServiceReference[services.IConfigurationAdmin] | None
    config: services.IConfigurationAdmin

    @classmethod
    def setUpClass(cls) -> None:
        if not MQTT_SERVER:
            raise unittest.SkipTest("No valid MQTT server found")

    def setUp(self) -> None:
        """
        Prepares a framework and a registers a service to export
        """
        # Prepare a temporary configuration folder
        self.conf_dir = tempfile.mkdtemp()

        # Create the framework
        # The MQTT component is automatically started
        self.framework = pelix.framework.create_framework(
            ("pelix.ipopo.core", "pelix.services.configadmin", "pelix.services.mqtt"),
            {"configuration.folder": self.conf_dir},
        )
        self.addCleanup(self.framework.delete, True)
        self.framework.start()

        # Get the configuration admin service
        context = self.framework.get_bundle_context()
        self.config_ref = context.get_service_reference(services.IConfigurationAdmin)
        assert self.config_ref is not None
        self.config = context.get_service(self.config_ref)

    def tearDown(self) -> None:
        """
        Cleans up for next test
        """
        # Stop the framework
        pelix.framework.FrameworkFactory.delete_framework(self.framework)
        self.framework = None  # type: ignore

        # Clean up
        shutil.rmtree(self.conf_dir)

    def test_no_config(self) -> None:
        """
        Tests MQTT utility without configuration
        """
        svc_ref: ServiceReference[Any] | None

        # Wait a bit
        time.sleep(0.5)

        # Check if a service is active
        context = self.framework.get_bundle_context()
        svc_ref = context.get_service_reference(services.SERVICE_MQTT_CONNECTION)
        self.assertIsNone(svc_ref, "Found a MQTT connection")

    def _setup_mqtt(
        self, context: pelix.framework.BundleContext
    ) -> tuple[services.Configuration, ServiceReference[Any]]:
        """
        Common code for MQTT service creation
        """
        svc_ref: ServiceReference[Any] | None

        # Setup MQTT connection
        config = self.config.create_factory_configuration(services.MQTT_CONNECTOR_FACTORY_PID)
        config.update({"host": self.HOST, "port": self.PORT})

        # Wait for service
        for _ in range(10):
            svc_ref = context.get_service_reference(
                services.SERVICE_MQTT_CONNECTION, f"(id={config.get_pid()})"
            )
            if svc_ref is not None:
                break
            time.sleep(0.5)
        else:
            self.fail("Connection Service not found")
        return config, svc_ref

    def test_configuration(self) -> None:
        """
        Tests service configuration
        """
        svc_ref: ServiceReference[Any] | None

        # Prepare service
        context = self.framework.get_bundle_context()
        config, svc_ref = self._setup_mqtt(context)

        # Assert we have the same PID
        props = svc_ref.get_properties()
        self.assertEqual(props["host"], self.HOST)
        self.assertEqual(props["port"], self.PORT)
        self.assertEqual(props["id"], config.get_pid())

        # Delete configuration
        config.delete()

        # Wait for service to be unregistered
        context = self.framework.get_bundle_context()
        for _ in range(10):
            svc_ref = context.get_service_reference(
                services.SERVICE_MQTT_CONNECTION, f"(id={config.get_pid()})"
            )
            if svc_ref is None:
                break
            time.sleep(0.5)
        else:
            self.fail("Connection Service still there")

    def __send_message(self, client: MqttClient, topic: str, qos: int) -> bytes:
        """
        Sends a message using the given client (content is generated)

        :param client: MQTT client
        :param topic: Message topic
        :param qos: Requested quality of service
        :return: Payload of the message
        """
        payload = list(string.ascii_letters)
        random.shuffle(payload)
        raw_payload = "".join(payload).encode("utf-8")
        client.publish(topic, raw_payload, qos=qos)
        return raw_payload

    def test_messages(self) -> None:
        """
        Tests messages publication and reception
        """
        # Prepare service 1
        context = self.framework.get_bundle_context()
        config, svc_ref = self._setup_mqtt(context)
        mqtt_1 = context.get_service(svc_ref)

        # Prepare service 2
        config_2, svc_ref = self._setup_mqtt(context)
        mqtt_2 = context.get_service(svc_ref)

        # Assert that we have two different services
        self.assertIsNot(mqtt_1, mqtt_2, "Same services returned")

        # Register a publisher
        listener = Listener()
        lst_reg = context.register_service(
            services.SERVICE_MQTT_LISTENER, listener, {services.PROP_MQTT_TOPICS: "/pelix/test/#"}
        )

        # Check the initial test condition
        self.assertListEqual(listener.messages, [], "Invalid precondition")

        # Send a message
        topic = "/pelix/test/foobar"
        payload = self.__send_message(mqtt_1, topic, 1)

        # Wait for it
        for _ in range(10):
            try:
                msg_topic, msg_payload, _qos = listener.messages.pop()
                break
            except IndexError:
                time.sleep(0.5)
        else:
            self.fail("Got no message")

        # Check message
        self.assertEqual(msg_topic, topic)
        self.assertEqual(msg_payload, payload)

        # Test with a filtered out topic
        topic = "/pelix/foo/bar"
        self.__send_message(mqtt_1, topic, 1)

        # Wait for something
        for _ in range(6):
            try:
                msg_topic, msg_payload, _qos = listener.messages.pop()
            except IndexError:
                time.sleep(0.5)
            else:
                # It is possible we got a copy of the previous message
                # (QOS 1: at least one time)
                if msg_topic == topic:
                    self.fail(f"Got a message that should be filtered: {msg_topic}")

        # Change topic filter
        lst_reg.set_properties({services.PROP_MQTT_TOPICS: "/pelix/foo/#"})
        payload = self.__send_message(mqtt_1, topic, 1)

        # Wait for it
        for _ in range(10):
            try:
                msg_topic, msg_payload, _qos = listener.messages.pop()
                break
            except IndexError:
                time.sleep(0.5)
        else:
            self.fail("Got no message")

        # Check message
        self.assertEqual(msg_topic, topic)
        self.assertEqual(msg_payload, payload)

        # Unregister service
        lst_reg.unregister()

        # Clean up
        del listener.messages[:]

        # Send a message
        self.__send_message(mqtt_1, topic, 1)

        # Wait for something
        for _ in range(6):
            try:
                listener.messages.pop()
            except IndexError:
                time.sleep(0.5)
            else:
                self.fail("Got an unexpected message")

        # Clean up
        config.delete()
        config_2.delete()


class MqttConnectionFactoryTest(unittest.TestCase):
    """
    Tests the MQTT connection factory without broker
    """

    def test_message_while_binding(self) -> None:
        """
        Tests messages received while listeners are bound and unbound, or once invalidated
        """
        factory = MqttConnectionFactory()
        factory._pool = mock.MagicMock()
        on_message = factory._MqttConnectionFactory__on_message  # type: ignore
        msg = mock.MagicMock(topic="a/b", payload=b"", qos=0)

        stop = threading.Event()

        def churn() -> None:
            i = 0
            while not stop.is_set():
                ref = mock.MagicMock()
                ref.get_property.return_value = [f"t/{i % 50}/{j}" for j in range(20)]
                listener = mock.MagicMock()
                factory._bind_listener("_listeners", listener, ref)
                factory._unbind_listener("_listeners", listener, ref)
                i += 1

        thread = threading.Thread(target=churn, daemon=True)
        thread.start()
        try:
            with self.assertNoLogs("pelix.services.mqtt", "ERROR"):
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    on_message(None, None, msg)

                # Component invalidated
                factory._pool = None
                on_message(None, None, msg)
        finally:
            stop.set()
            thread.join()

    def test_update_listener(self) -> None:
        """
        Tests the update of the topics of a listener
        """
        for old_topics, new_topics, expected in (
            ("a/b", "c/d", {"c/d"}),
            (["a/b"], ["c/d"], {"c/d"}),
            ("a/b", ["a/b", "c/d"], {"a/b", "c/d"}),
            (None, "c/d", {"c/d"}),
            (..., "c/d", {"c/d"}),
        ):
            with self.subTest(old_topics=old_topics, new_topics=new_topics):
                factory = MqttConnectionFactory()
                listener = mock.MagicMock()
                ref = mock.MagicMock()
                ref.get_property.return_value = old_topics if old_topics is not ... else None
                factory._bind_listener("_listeners", listener, ref)

                # Ellipsis: old properties without the topics
                old_props = {"other": 1} if old_topics is ... else {services.PROP_MQTT_TOPICS: old_topics}
                ref.get_property.return_value = new_topics
                factory._update_listener("_listeners", listener, ref, old_props)
                self.assertEqual(set(factory._topics), expected)

    def test_loop_errors(self) -> None:
        """
        Tests that an error in a client loop keeps the other connections serviced
        """
        factory = MqttConnectionFactory()
        failing = mock.MagicMock()
        failing.loop.side_effect = RuntimeError("Error in a callback")
        working = mock.MagicMock()
        working.loop.return_value = 0
        factory._clients = {"failing": failing, "working": working}

        thread = threading.Thread(target=factory._MqttConnectionFactory__clients_loop, daemon=True)  # type: ignore
        with self.assertLogs("pelix.services.mqtt", "ERROR"):
            thread.start()
            try:
                deadline = time.monotonic() + 5
                while failing.loop.call_count < 3 and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertGreaterEqual(failing.loop.call_count, 3)
                self.assertTrue(thread.is_alive())
                self.assertGreaterEqual(working.loop.call_count, 3)
            finally:
                factory._MqttConnectionFactory__stop_event.set()  # type: ignore
                thread.join()

    def test_disconnect_after_delete(self) -> None:
        """
        Tests a disconnection notified after the deletion of the configuration
        """
        factory = MqttConnectionFactory()
        factory._context = mock.MagicMock()
        with mock.patch("pelix.services.mqtt.paho.Client") as client_class:
            client = client_class.return_value
            client.connect.return_value = 0
            factory.updated("pid", {"host": "localhost"})

        client.on_connect(client, None, None, mock.MagicMock(is_failure=False), None)
        self.assertIs(factory._clients["pid"], client)

        factory.deleted("pid")
        client.disconnect.assert_called_once()
        self.assertNotIn("pid", factory._clients)

        # Paho notifies the disconnection afterwards
        client.on_disconnect(client, None, None, mock.MagicMock(), None)

    def test_bind_while_deleting(self) -> None:
        """
        Tests a listener bound while the connection service is unregistered
        """
        factory = MqttConnectionFactory()
        reg = mock.MagicMock()
        factory._clients = {"pid": mock.MagicMock()}
        factory._services = {"pid": reg}

        ref = mock.MagicMock()
        ref.get_property.return_value = "a/b"
        bound = []

        def unregister() -> None:
            # iPOPO can bind a listener from another thread while the service is being unregistered
            thread = threading.Thread(
                target=lambda: bound.append(factory._bind_listener("_listeners", mock.MagicMock(), ref)),
                daemon=True,
            )
            thread.start()
            thread.join(5)

        reg.unregister.side_effect = unregister
        factory.deleted("pid")
        self.assertEqual(len(bound), 1)
