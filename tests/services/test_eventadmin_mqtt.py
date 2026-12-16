#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the EventAdmin MQTT bridge service

:author: Thomas Calmant
"""

import json
import ntpath
import threading
import unittest
from typing import Any, ClassVar, cast
from unittest import mock
from unittest.mock import MagicMock

import pelix.constants
import pelix.framework
import pelix.services
from pelix.internals.registry import ServiceRegistration
from pelix.ipopo.constants import use_ipopo
from pelix.services.eventdelivery import EventProperties

try:
    from pelix.misc.mqtt_client import MqttClient, MqttMessage
    from pelix.services.eventadmin_mqtt import (
        EVENT_PROP_SOURCE_UID,
        EVENT_PROP_STARTING_SLASH,
        MqttEventAdminBridge,
    )
    from tests.mqtt_utilities import (
        MQTT_CERTS,
        MQTT_PASSWORD,
        MQTT_PORT_MTLS,
        MQTT_USERNAME,
        find_mqtt_server,
        has_mqtt_secure_listeners,
    )
except ImportError:
    raise unittest.SkipTest("MQTT client library not available")

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

MQTT_SERVER = find_mqtt_server()

# ------------------------------------------------------------------------------


class MQTTListener:
    """
    An MQTT message listener
    """

    def __init__(self, host: str, port: int, prefix: str):
        """
        :param host: MQTT Server host
        :param port: MQTT Server port
        :param prefix: Event Admin Bridge topic prefix
        """
        self.host = host
        self.port = port
        self.prefix = prefix

        # Prepare a Mqtt Client
        self._client = MqttClient()
        self._client.on_connect = self.on_connect
        self._client.on_disconnect = self.on_disconnect
        self._client.on_message = self.on_message

        # Received messages
        self.messages: list[MqttMessage] = []

        # Some control event
        self.connect_event = threading.Event()
        self.message_event = threading.Event()

    def start(self) -> None:
        """
        Connect the client
        """
        # Connect to server
        self._client.connect(self.host, self.port)

    def stop(self) -> None:
        """
        Disconnects the client
        """
        self._client.disconnect()

    def on_connect(self, client: MqttClient, result_code: int) -> None:
        """
        Connected to server
        """
        client.subscribe(f"{self.prefix}/#")
        self.connect_event.set()

    def on_disconnect(self, client: MqttClient, result_code: int) -> None:
        """
        Disconnected from server
        """
        self.connect_event.clear()

    def on_message(self, client: MqttClient, message: MqttMessage) -> None:
        """
        Got an MQTT message
        """
        self.messages.append(message)
        self.message_event.set()

    def publish(self, topic: str, payload: str | bytes) -> int | None:
        """
        Sends an MQTT message

        :param topic: Message topic
        :param payload: Message content
        """
        return self._client.publish(topic, payload, qos=1)


class DummyEventHandler:
    """
    Dummy event handler
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        # Topic of the last received event
        self.last_event: str | None = None
        self.last_props: dict[str, Any] = {}
        self.__event = threading.Event()

    def handle_event(self, topic: str, properties: dict[str, Any]) -> None:
        """
        Handles an event received from EventAdmin
        """
        # Keep received values
        self.last_event = topic
        self.last_props = properties
        self.__event.set()

    def pop_event(self) -> tuple[str | None, dict[str, Any]]:
        """
        Pops the list of events
        """
        # Clear the event for next try
        self.__event.clear()

        # Reset last event
        event, self.last_event = self.last_event, None
        props, self.last_props = self.last_props, {}
        return event, props

    def wait(self, timeout: float = 5) -> None:
        """
        Waits for the event to be received
        """
        self.__event.wait(timeout)


# ------------------------------------------------------------------------------


class EventAdminMqttBridgeTest(unittest.TestCase):
    """
    Tests the EventAdmin MQTT bridge service
    """

    HOST = MQTT_SERVER
    PORT = 1883

    # Connection of the bridge, the test clients use HOST and PORT
    BRIDGE_MQTT: ClassVar[dict[str, Any]] = {"mqtt.host": MQTT_SERVER, "mqtt.port": PORT}

    framework: pelix.framework.Framework

    @classmethod
    def setUpClass(cls) -> None:
        if not MQTT_SERVER:
            raise unittest.SkipTest("No valid MQTT server found")

    def assertDictContains(self, subset: dict[Any, Any], container: dict[Any, Any]) -> None:
        """
        Ensures that the given subset exists in the container

        :param subset: A subset dictionary
        :param container: The dictionary that should container the other one
        """
        try:
            for key, value in subset.items():
                container_value = container[key]
                self.assertEqual(
                    value,
                    container_value,
                    f"Different values for {key}: {value} != {container_value}",
                )
        except KeyError as ex:
            self.fail(f"{ex} misses from container")

    def setUp(self) -> None:
        """
        Prepares a framework and a registers a service to export
        """
        # Create the framework
        self.framework = pelix.framework.create_framework(("pelix.ipopo.core", "pelix.services.eventadmin"))
        self.framework.start()

        # Instantiate the EventAdmin component
        context = self.framework.get_bundle_context()
        with use_ipopo(context) as ipopo:
            self.event_admin = ipopo.instantiate(pelix.services.FACTORY_EVENT_ADMIN, "event-admin", {})

    def tearDown(self) -> None:
        """
        Cleans up for next test
        """
        # Stop the framework
        pelix.framework.FrameworkFactory.delete_framework(self.framework)
        self.framework = None  # type: ignore

    def _setup_bridge(self, event_filter: str, mqtt_prefix: str) -> None:
        """
        Instantiates the MQTT Event Admin bridge

        :param event_filter: Filter on EventAdmin topics
        :param mqtt_prefix: Prefix to use in MQTT topics
        """
        context = self.framework.get_bundle_context()
        context.install_bundle("pelix.services.eventadmin_mqtt").start()

        name = "mqtt-bridge"
        with use_ipopo(context) as ipopo:
            ipopo.instantiate(
                pelix.services.FACTORY_EVENT_ADMIN_MQTT,
                "mqtt-bridge",
                {
                    pelix.services.PROP_EVENT_TOPICS: event_filter,
                    **self.BRIDGE_MQTT,
                    "mqtt.topic.prefix": mqtt_prefix,
                },
            )

        # Wait for it
        svc_ref = None
        while svc_ref is None:
            svc_ref = context.get_service_reference(
                pelix.services.ServiceEventHandler, f"(instance.name={name})"
            )

    def _register_handler(
        self, topics: str | list[str], evt_filter: str | None = None
    ) -> tuple[DummyEventHandler, ServiceRegistration[pelix.services.ServiceEventHandler]]:
        """
        Registers an event handler

        :param topics: Event topics
        :param evt_filter: Event filter
        """
        svc = DummyEventHandler()
        context = self.framework.get_bundle_context()
        svc_reg = context.register_service(
            pelix.services.ServiceEventHandler,
            cast(pelix.services.ServiceEventHandler, svc),
            {pelix.services.PROP_EVENT_TOPICS: topics, pelix.services.PROP_EVENT_FILTER: evt_filter},
        )
        return svc, svc_reg

    def test_bridge_emit(self) -> None:
        """
        Tests the MQTT bridge emission behaviour
        """
        # Prepare a handler
        handler, _ = self._register_handler("/mqtt/*")

        # Configuration
        bridge_prefix = "pelix/test/emit"
        bridge_event_filter = "/mqtt/propagate/*"

        # Setup a client
        client = MQTTListener(self.HOST, self.PORT, bridge_prefix)
        client.start()
        if not client.connect_event.wait(10):
            self.fail("Couldn't connect to MQTT server")

        try:
            # Instantiate the MQTT Event Admin bridge
            self._setup_bridge(bridge_event_filter, bridge_prefix)

            # Send an event in the filter and that can be propagate
            topic = "/mqtt/propagate/foobar"
            props = {
                "answer": 42,
                "foo": "bar",
                "list": list(range(5)),
                pelix.services.EVENT_PROP_PROPAGATE: True,
            }
            self.event_admin.send(topic, props)

            # Check if it has been received by the handler
            handler.wait()
            last_topic, last_props = handler.pop_event()
            self.assertEqual(last_topic, topic, "Bad topic")
            self.assertDictContains(props, last_props)

            # Wait for it in the MQTT client
            if not client.message_event.wait(10):
                self.fail("No message received from MQTT")

            # Ensure we find the properties in the payload
            message = client.messages.pop()
            self.assertIn(topic, message.topic)
            self.assertDictContains(props, json.loads(message.payload.decode("utf-8")))
        finally:
            client.stop()

    def test_bridge_filter(self) -> None:
        """
        Tests the MQTT bridge emission behaviour
        """
        # Prepare a handler
        handler, _ = self._register_handler("/mqtt/*")

        # Configuration
        bridge_prefix = "pelix/test/filter"
        bridge_event_filter = "/mqtt/propagate/*"

        # Setup a client
        client = MQTTListener(self.HOST, self.PORT, bridge_prefix)
        client.start()
        if not client.connect_event.wait(10):
            self.fail("Couldn't connect to MQTT server")

        try:
            # Instantiate the MQTT Event Admin bridge
            self._setup_bridge(bridge_event_filter, bridge_prefix)

            # Send an event in the filter without propagation flag
            topic = "/mqtt/propagate/foobar"
            props = {"test_id": 1}
            self.event_admin.send(topic, props)

            # Check if it has been received by the handler
            handler.wait()
            last_topic, _last_props = handler.pop_event()
            self.assertEqual(last_topic, topic, "Bad topic")

            # Wait for it in the MQTT client
            if client.message_event.wait(5):
                self.fail("Message received from MQTT while it shouldn't")

            # -------------------------------------------------
            # Send an event in the filter with propagation flag
            # (to ensure this works)
            topic = "/mqtt/propagate/another"
            props = {"test_id": 2, pelix.services.EVENT_PROP_PROPAGATE: True}
            self.event_admin.send(topic, props)

            # Check if it has been received by the handler
            handler.wait()
            last_topic, _last_props = handler.pop_event()
            self.assertEqual(last_topic, topic, "Bad topic")

            # Wait for it in the MQTT client
            if not client.message_event.wait(5):
                self.fail("Message not received from MQTT")

            # Ensure we find the properties in the payload
            message = client.messages.pop()
            self.assertIn(topic, message.topic)
            self.assertDictContains(props, json.loads(message.payload.decode("utf-8")))

            # -------------------------------------------------
            # Send an event in the filter with propagation flag
            # (to ensure this works)
            client.message_event.clear()
            topic = "/mqtt/no-propagate/another"
            props = {"test_id": 3}
            self.event_admin.send(topic, props)

            # Check if it has been received by the handler
            handler.wait()
            last_topic, _last_props = handler.pop_event()
            self.assertEqual(last_topic, topic, "Bad topic")

            # Wait for it in the MQTT client
            for _ in range(5):
                if client.message_event.wait(1):
                    while True:
                        try:
                            msg = client.messages.pop()
                            if msg.topic == topic:
                                self.fail("Got an unexpected message")
                        except IndexError:
                            # No message in queue
                            client.message_event.clear()
        finally:
            client.stop()

    def test_from_mqtt(self) -> None:
        """
        Tests the events received from MQTT
        """
        # Prepare a handler
        handler, _ = self._register_handler("from-mqtt/*")

        # Configuration
        bridge_prefix = "pelix/test/filter"
        bridge_event_filter = "from-mqtt/*"

        # Instantiate the MQTT Event Admin bridge
        self._setup_bridge(bridge_event_filter, bridge_prefix)

        # Setup a client
        client = MQTTListener(self.HOST, self.PORT, bridge_prefix)
        client.start()
        if not client.connect_event.wait(10):
            self.fail("Couldn't connect to MQTT server")

        try:
            # Send a forged message
            topic = "from-mqtt/foobar"
            props = {
                pelix.services.EVENT_PROP_FRAMEWORK_UID: "custom-client",
                "test": "from mqtt",
                "some": "answer",
            }

            payload = json.dumps(props).encode("utf-8")
            client.publish(f"{bridge_prefix}/{topic}", payload)

            # Wait for the message
            handler.wait(10)
            last_topic, last_props = handler.pop_event()
            if not last_topic:
                self.fail("Message not received by local handler")

            # Check topic
            self.assertEqual(last_topic, topic, "Bad topic")

            # The bridge changes the properties a bit
            client_id = props.pop(pelix.services.EVENT_PROP_FRAMEWORK_UID)
            fw_uid = self.framework.get_property(pelix.constants.FRAMEWORK_UID)

            # Check untouched properties
            self.assertDictContains(props, last_props)

            # Check the source UID (changed to avoid loops)
            self.assertEqual(last_props[pelix.services.EVENT_PROP_FRAMEWORK_UID], fw_uid)

            # Check that we still can be find the real source UID
            self.assertIn(client_id, last_props.values())
            self.assertDictContains(props, last_props)
        finally:
            client.stop()


class EventAdminMqttBridgeTlsTest(EventAdminMqttBridgeTest):
    """
    Runs the bridge tests with a bridge connected over TLS, with a client
    certificate and a password
    """

    BRIDGE_MQTT: ClassVar[dict[str, Any]] = {
        "mqtt.host": MQTT_SERVER,
        "mqtt.port": MQTT_PORT_MTLS,
        "mqtt.tls.ca_file": str(MQTT_CERTS / "ca.crt"),
        "mqtt.tls.cert_file": str(MQTT_CERTS / "client.crt"),
        "mqtt.tls.key_file": str(MQTT_CERTS / "client.key"),
        "mqtt.username": MQTT_USERNAME,
        "mqtt.password": MQTT_PASSWORD,
    }

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if not has_mqtt_secure_listeners():
            raise unittest.SkipTest("The MQTT broker has no TLS nor password listener")


class EventAdminMqttBridgeUnitTest(unittest.TestCase):
    """
    Tests the EventAdmin MQTT bridge without broker
    """

    PREFIX = "pelix/test/shared"

    def _make_bridge(self, event_topics: None | str | list[str]) -> MqttEventAdminBridge:
        """
        Prepares a bridge with mocked MQTT client and EventAdmin
        """
        bridge = MqttEventAdminBridge()
        bridge._event_topics = event_topics
        bridge._mqtt_topic = self.PREFIX
        bridge._framework_uid = "local"
        bridge._mqtt = MagicMock()
        bridge._event = MagicMock()
        return bridge

    def test_shared_topics(self) -> None:
        """
        Tests the topics the bridge accepts to send to and receive from MQTT
        """
        prefix = self.PREFIX
        for event_topics, topic, shared in (
            # Nothing is shared by default
            (None, "some/topic", False),
            ([], "some/topic", False),
            ("some/*", "some/topic", True),
            ("some/*", "/some/topic", False),
            (["other", "/some/*"], "/some/topic", True),
            ("*", "unrelated", True),
            # Security events are never shared
            ("*", "pelix/security/AUTH_SUCCESS", False),
            ("pelix/security/*", "pelix/security/AUTH_FAILURE", False),
            ("*", "/pelix/security/ACCESS_DENIED", False),
            # Topics aren't file names: case and backslashes count, even on Windows
            ("pelix/*", "PELIX/Security/AUTH_SUCCESS", False),
            ("pelix/*", "pelix\\security\\AUTH_SUCCESS", False),
        ):
            with (
                self.subTest(event_topics=event_topics, topic=topic),
                mock.patch("os.path.normcase", ntpath.normcase),
            ):
                bridge = self._make_bridge(event_topics)
                mqtt = cast(MagicMock, bridge._mqtt)
                event = cast(MagicMock, bridge._event)

                # Local event to MQTT
                bridge.handle_event(topic, {pelix.services.EVENT_PROP_PROPAGATE: True})
                self.assertEqual(mqtt.publish.called, shared)

                # MQTT message to a local event
                props: dict[str, Any] = {pelix.services.EVENT_PROP_FRAMEWORK_UID: "remote"}
                if topic.startswith("/"):
                    props[EVENT_PROP_STARTING_SLASH] = True
                bridge.handle_mqtt_message(f"{prefix}/{topic.lstrip('/')}", json.dumps(props).encode())
                self.assertEqual(event.post.called, shared)
                if shared:
                    self.assertEqual(event.post.call_args[0][0], topic)

    def test_event_properties(self) -> None:
        """
        Tests the bridge with the read-only properties given by EventAdmin with copy=False
        """
        for props_type in (dict, EventProperties):
            for topic in ("/with/slash", "no/slash"):
                with self.subTest(props_type=props_type.__name__, topic=topic):
                    bridge = self._make_bridge("*")
                    props = props_type({pelix.services.EVENT_PROP_PROPAGATE: True, "a": 1})

                    bridge.handle_event(topic, cast(dict[str, Any], props))

                    mqtt = cast(MagicMock, bridge._mqtt)
                    mqtt_topic, payload = mqtt.publish.call_args[0]
                    self.assertEqual(mqtt_topic, f"{self.PREFIX}/{topic.lstrip('/')}")
                    self.assertEqual(
                        json.loads(payload),
                        {
                            pelix.services.EVENT_PROP_PROPAGATE: True,
                            "a": 1,
                            **({EVENT_PROP_STARTING_SLASH: True} if topic.startswith("/") else {}),
                        },
                    )
                    # The properties given to the other handlers are untouched
                    self.assertNotIn(EVENT_PROP_STARTING_SLASH, props)

    def test_mqtt_payloads(self) -> None:
        """
        Tests the payloads received from MQTT
        """
        uid_key = pelix.services.EVENT_PROP_FRAMEWORK_UID
        propagate = {pelix.services.EVENT_PROP_PROPAGATE: True}
        for payload, source in (
            # Not a JSON object: ignored
            (b"[1]", ...),
            (b"null", ...),
            (b"3", ...),
            (b'"text"', ...),
            (b"{", ...),
            (b"[" * 200000, ...),
            # Loop back
            (json.dumps({uid_key: "local", **propagate}).encode(), ...),
            # Posted with the source UID, even unknown, to never be sent back
            (json.dumps({uid_key: "remote", **propagate}).encode(), "remote"),
            (json.dumps(propagate).encode(), None),
            (json.dumps({uid_key: 42, **propagate}).encode(), None),
        ):
            with self.subTest(payload=payload):
                bridge = self._make_bridge("*")
                event = cast(MagicMock, bridge._event)

                bridge.handle_mqtt_message(f"{self.PREFIX}/some/topic", payload)

                if source is ...:
                    event.post.assert_not_called()
                    continue

                topic, props = event.post.call_args[0]
                self.assertEqual(topic, "some/topic")
                self.assertEqual(props[EVENT_PROP_SOURCE_UID], source)

                # The posted event comes back to the bridge, which must not publish it
                bridge.handle_event(topic, props)
                cast(MagicMock, bridge._mqtt).publish.assert_not_called()
