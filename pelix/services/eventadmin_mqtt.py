#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
A bridge to publish and subscribe to EventAdmin events over the network using
MQTT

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

import fnmatch
import json
import logging
from typing import TYPE_CHECKING, Any, cast

from pelix import constants, services
from pelix.ipopo import constants as ipopo_constants
from pelix.ipopo.decorators import (
    ComponentFactory,
    HiddenProperty,
    Invalidate,
    Property,
    Provides,
    Requires,
    ValidateComponent,
)
from pelix.misc.mqtt_client import PROP_MQTT_PASSWORD, MqttClient, MqttConnectionConfig, MqttMessage
from pelix.security import Secret
from pelix.utilities import to_iterable

if TYPE_CHECKING:
    from pelix.framework import BundleContext

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["DEFAULT_MQTT_TOPIC", "EVENT_PROP_SOURCE_UID", "EVENT_PROP_STARTING_SLASH"]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

DEFAULT_MQTT_TOPIC = "pelix/eventadmin"
""" Default MQTT topic to use to propagate events """

EVENT_PROP_SOURCE_UID = "pelix.eventadmin.mqtt.source"
""" UID of the framework that sent the event """

EVENT_PROP_STARTING_SLASH = "pelix.eventadmin.mqtt.start_slash"
""" Flag to indicate that the EventAdmin topic starts with a '/' """

# Security audit events must not leak to the broker nor be forged by its clients
_PRIVATE_TOPIC_PREFIX = "pelix/security/"

# ------------------------------------------------------------------------------


@ComponentFactory(services.FACTORY_EVENT_ADMIN_MQTT)
@Provides(services.ServiceEventHandler, "_controller")
@Requires("_event", services.EventAdmin)
@Property("_event_topics", services.PROP_EVENT_TOPICS, None)
@HiddenProperty("_mqtt_password", PROP_MQTT_PASSWORD, None)
@Property("_mqtt_topic", "mqtt.topic.prefix", DEFAULT_MQTT_TOPIC)
class MqttEventAdminBridge(services.ServiceEventHandler):
    """
    The EventAdmin MQTT bridge
    """

    _event: services.EventAdmin

    def __init__(self) -> None:
        """
        Sets up the members
        """
        # MQTT configuration
        self._mqtt_password: Secret[str] | None = None
        self._mqtt_topic: str = DEFAULT_MQTT_TOPIC

        # MQTT Client
        self._mqtt: MqttClient | None = None

        # EventAdmin
        self._event_topics: None | str | list[str] = None

        # EventHandler service controller
        self._controller: bool = False

        # Framework UID
        self._framework_uid: str | None = None

    @ValidateComponent(ipopo_constants.ARG_BUNDLE_CONTEXT, ipopo_constants.ARG_PROPERTIES)
    def _validate(self, context: "BundleContext", properties: dict[str, Any]) -> None:
        """
        Component validated
        """
        # Store the framework UID
        self._framework_uid = cast(str | None, context.get_property(constants.FRAMEWORK_UID))

        if not self._mqtt_topic:
            # No topic given, use the default one
            self._mqtt_topic = DEFAULT_MQTT_TOPIC

        if self._mqtt_topic[-1] == "/":
            # Remove trailing slash
            self._mqtt_topic = self._mqtt_topic[:-1]

        # Create the MQTT client
        config = MqttConnectionConfig.from_properties(properties, self._mqtt_password)
        self._mqtt = config.make_client()

        # Customize callbacks
        self._mqtt.on_connect = self.__on_connect
        self._mqtt.on_disconnect = self.__on_disconnect
        self._mqtt.on_message = self.__on_message

        # Do not provide the EventHandler service before being connected
        self._controller = False

        # Prepare the connection
        config.connect(self._mqtt)

    @Invalidate
    def _invalidate(self, context: "BundleContext") -> None:
        """
        Component invalidated
        """
        # Disconnect from the server (this stops the loop)
        if self._mqtt is not None:
            self._mqtt.disconnect()
            self._mqtt = None

        # Clean up
        self._framework_uid = None

    def _make_topic(self, suffix: str) -> str:
        """
        Prepares a MQTT topic with the given suffix

        :param suffix: Suffix to the MQTT bridge topic
        :return: A MQTT topic
        """
        return f"{self._mqtt_topic}/{suffix}"

    def _is_shared(self, topic: str) -> bool:
        """
        Checks if the given EventAdmin topic can go through the bridge

        :param topic: An EventAdmin topic
        :return: True if the topic matches the configured ones and isn't private
        """
        if topic.lstrip("/").startswith(_PRIVATE_TOPIC_PREFIX):
            return False

        return any(
            fnmatch.fnmatchcase(topic, shared) for shared in to_iterable(self._event_topics, False) or ()
        )

    def __on_connect(self, client: MqttClient, result_code: int) -> None:
        """
        Client connected to the server
        """
        if not result_code:
            # Connection is OK, subscribe to the topic
            client.subscribe(self._make_topic("#"))

            # Provide the service only if some topics are shared, as EventAdmin
            # considers a handler without topics as accepting all of them
            self._controller = bool(to_iterable(self._event_topics, False))

    def __on_disconnect(self, client: MqttClient, result_code: int) -> None:
        """
        Client has been disconnected from the server
        """
        # Disconnected: stop providing the service
        self._controller = False

    def __on_message(self, client: MqttClient, message: MqttMessage) -> None:
        """
        A message has been received from a server

        :param client: Client that received the message
        :param msg: A MqttMessage bean
        """
        try:
            self.handle_mqtt_message(message.topic, message.payload)
        except Exception:
            _logger.exception("Error handling an MQTT EventAdmin message")

    def handle_event(self, topic: str, properties: dict[str, Any]) -> None:
        """
        An EventAdmin event has been received
        """
        # Check that the event wasn't sent by us
        if EVENT_PROP_SOURCE_UID in properties:
            # A bridge posted this event, ignore it
            return
        elif services.EVENT_PROP_PROPAGATE not in properties:
            # Propagation flag is not set, ignore
            _logger.warning("No propagate")
            return
        elif not self._is_shared(topic):
            # Not a topic to share
            return

        # Work on a dict: the properties can be a read-only EventProperties (copy=False)
        props = dict(properties)

        # Remove starting '/' in the event, and set up the flag
        if topic[0] == "/":
            topic = topic[1:]
            props[EVENT_PROP_STARTING_SLASH] = True

        # Prepare MQTT data
        mqtt_topic = self._make_topic(topic)
        payload = json.dumps(props).encode("utf-8")

        # Publish the event to everybody, with QOS 2
        if self._mqtt is not None:
            self._mqtt.publish(mqtt_topic, payload, qos=2)
        else:
            _logger.error("MQTT client not available")

    def handle_mqtt_message(self, mqtt_topic: str, payload: bytes | bytearray) -> None:
        """
        An MQTT message has been received

        :param mqtt_topic: MQTT message topic
        :param payload: Payload of the message
        """
        # +1 to ignore the joining slash (prefix => prefix/)
        evt_topic = mqtt_topic[len(self._mqtt_topic) + 1 :]
        if not evt_topic:
            # Empty EventAdmin topic
            _logger.debug("Empty EventAdmin topic: %s", mqtt_topic)
            return

        try:
            # Parse the event payload
            properties = json.loads(payload)
        except (ValueError, RecursionError) as ex:
            # Invalid or too deeply nested JSON
            _logger.error("Error parsing the payload of %s: %s", evt_topic, ex)
            return

        if not isinstance(properties, dict):
            _logger.debug("Ignored MQTT payload which is not a JSON object on %s", evt_topic)
            return

        # Check framework UID of the sender
        sender_uid = properties.get(services.EVENT_PROP_FRAMEWORK_UID)
        if not isinstance(sender_uid, str):
            sender_uid = None
        elif sender_uid == self._framework_uid:
            # Loop back
            return

        # Always set up the source UID, even unknown, so that no bridge sends the event back
        properties[EVENT_PROP_SOURCE_UID] = sender_uid

        # Update the topic if necessary
        if properties.pop(EVENT_PROP_STARTING_SLASH, False):
            # Topic has a starting '/'
            evt_topic = f"/{evt_topic}"

        if not self._is_shared(evt_topic):
            _logger.debug("Ignored event from MQTT on a topic not shared: %s", evt_topic)
            return

        # Post the event
        self._event.post(evt_topic, properties)
