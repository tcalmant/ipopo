#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Defines some iPOPO constants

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

import contextlib
from collections.abc import Generator, Iterable
from typing import Any, Protocol, cast

from pelix.constants import BundleException, Specification
from pelix.framework import Bundle, BundleContext
from pelix.internals.registry import ServiceReference

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "ARG_BUNDLE_CONTEXT",
    "ARG_COMPONENT_CONTEXT",
    "ARG_PROPERTIES",
    "HANDLER_COMPONENT_TASK",
    "HANDLER_CONFIGADMIN",
    "HANDLER_PROPERTY",
    "HANDLER_PROVIDES",
    "HANDLER_REQUIRES",
    "HANDLER_REQUIRES_BEST",
    "HANDLER_REQUIRES_BROADCAST",
    "HANDLER_REQUIRES_MAP",
    "HANDLER_REQUIRES_VARIABLE_FILTER",
    "HANDLER_TEMPORAL",
    "IPOPO_AUTO_RESTART",
    "IPOPO_CALLBACK_BIND",
    "IPOPO_CALLBACK_BIND_FIELD",
    "IPOPO_CALLBACK_ERROR_HANDLER",
    "IPOPO_CALLBACK_INVALIDATE",
    "IPOPO_CALLBACK_MODIFIED",
    "IPOPO_CALLBACK_POST_REGISTRATION",
    "IPOPO_CALLBACK_POST_UNREGISTRATION",
    "IPOPO_CALLBACK_UNBIND",
    "IPOPO_CALLBACK_UNBIND_FIELD",
    "IPOPO_CALLBACK_UPDATE",
    "IPOPO_CALLBACK_UPDATE_FIELD",
    "IPOPO_CALLBACK_VALIDATE",
    "IPOPO_CONFIGADMIN_FACTORY_PID",
    "IPOPO_CONFIG_FACTORY_NAME",
    "IPOPO_CONFIG_UPDATE_POLICY",
    "IPOPO_CONTROLLER_PREFIX",
    "IPOPO_FACTORY_CONTEXT",
    "IPOPO_GETTER_SUFFIX",
    "IPOPO_HIDDEN_PROPERTY_PREFIX",
    "IPOPO_INSTANCE_NAME",
    "IPOPO_METHOD_CALLBACKS",
    "IPOPO_METHOD_FIELD_CALLBACKS",
    "IPOPO_METHOD_TASK",
    "IPOPO_PROPERTY_PREFIX",
    "IPOPO_REQUIRES_FILTERS",
    "IPOPO_SERVICE_SPECIFICATION",
    "IPOPO_SETTER_SUFFIX",
    "IPOPO_TASK_DEFAULT_GRACE",
    "IPOPO_TASK_GRACE",
    "IPOPO_TEMPORAL_TIMEOUTS",
    "IPOPO_VALIDATE_ARGS",
    "SERVICE_IPOPO",
    "SERVICE_IPOPO_WAITING_LIST",
    "UPDATE_POLICY_RECONFIGURE",
    "UPDATE_POLICY_RESTART",
    "IPopoEvent",
    "IPopoEventListener",
    "IPopoService",
    "IPopoWaitingList",
    "get_ipopo_svc_ref",
    "use_ipopo",
    "use_waiting_list",
]

# ------------------------------------------------------------------------------

SERVICE_IPOPO: str = "pelix.ipopo.core"
""" iPOPO service specification """

IPOPO_SERVICE_SPECIFICATION: str = SERVICE_IPOPO
""" Compatibility constant """

SERVICE_IPOPO_WAITING_LIST = "pelix.ipopo.waiting_list"
""" iPOPO waiting list service specification """

# ------------------------------------------------------------------------------

HANDLER_REQUIRES = "ipopo.requires"
""" The @Requires handler ID """

HANDLER_REQUIRES_BEST = "ipopo.requires.best"
""" The @RequiresBest handler ID """

HANDLER_REQUIRES_BROADCAST = "ipopo.requires.broadcast"
""" The @RequiresBroadcast handler ID """

HANDLER_REQUIRES_MAP = "ipopo.requires.map"
""" The @RequiresMap handler ID """

HANDLER_REQUIRES_VARIABLE_FILTER = "ipopo.requires.variable_filter"
""" The @RequiresVarFilter handler ID """

HANDLER_TEMPORAL = "ipopo.temporal"
""" The @Temporal handler ID """

HANDLER_PROVIDES = "ipopo.provides"
""" The @Provides handler ID """

HANDLER_PROPERTY = "ipopo.properties"
""" The @Property handler ID """

HANDLER_CONFIGADMIN = "ipopo.configadmin"
""" The @RequiresConfiguration handler ID """

HANDLER_COMPONENT_TASK = "ipopo.task"
""" The @ComponentTask handler ID """

# ------------------------------------------------------------------------------

# Injected class fields
IPOPO_METHOD_CALLBACKS = "__ipopo_callbacks__"
""" Contains the list of callback types this method is decorated for """

IPOPO_METHOD_TASK = "__ipopo_task__"
""" Flag of a method decorated with @ComponentTask """

IPOPO_METHOD_FIELD_CALLBACKS = "__ipopo_field_callbacks__"
""" Contains a list of tuples (field, callback type) """

IPOPO_FACTORY_CONTEXT = "__ipopo_factory_context__"
""" Storage of the FactoryContext object """

# Method called by the injected property (must be injected in the instance)
IPOPO_GETTER_SUFFIX = "_getter"
IPOPO_SETTER_SUFFIX = "_setter"
IPOPO_PROPERTY_PREFIX = "_ipopo_property"
IPOPO_HIDDEN_PROPERTY_PREFIX = "_ipopo_hidden_property"
IPOPO_CONTROLLER_PREFIX = "_ipopo_controller"

# Other injected information
IPOPO_VALIDATE_ARGS = "__ipopo_validate_args__"
""" Storage of the arguments for ``@ValidateComponent`` """

ARG_BUNDLE_CONTEXT = "bundle_context"
""" Represents the bundle context argument in ``@ValidateContext`` """

ARG_COMPONENT_CONTEXT = "component_context"
""" Represents the component context argument in ``@ValidateContext`` """

ARG_PROPERTIES = "properties"
""" Represents the component properties argument in ``@ValidateContext`` """

# ------------------------------------------------------------------------------

# Callbacks
IPOPO_CALLBACK_BIND = "BIND"
""" Bind: called when a dependency is injected """

IPOPO_CALLBACK_BIND_FIELD = "BIND_FIELD"
""" BindField: called when a dependency is injected in the given field """

IPOPO_CALLBACK_UPDATE = "UPDATE"
"""
Update: called when the properties of an injected dependency have been updated
"""

IPOPO_CALLBACK_UPDATE_FIELD = "UPDATE_FIELD"
"""
UpdateField: called when the properties of a dependency injected in the given
field have been updated
"""

IPOPO_CALLBACK_UNBIND = "UNBIND"
""" Unbind: called when a dependency is about to be removed """

IPOPO_CALLBACK_UNBIND_FIELD = "UNBIND_FIELD"
"""
UnbindField: called when a dependency is about to be removed from the given
field
"""

IPOPO_CALLBACK_VALIDATE = "VALIDATE"
"""
ValidateComponent: Called once all mandatory dependencies have been bound,
with component-specific parameters
"""

IPOPO_CALLBACK_INVALIDATE = "INVALIDATE"
"""
InvalidateComponent: Called when one the mandatory dependencies is unbound,
with component-specific parameters
"""

IPOPO_CALLBACK_ERROR_HANDLER = "ERROR_HANDLER"
"""
Error handler: called when a validation or invalidation callback of the
component raised an exception
"""

IPOPO_CALLBACK_MODIFIED = "MODIFIED"
"""
Modified: called when the properties of a valid component have been updated
from outside, e.g. by its configuration
"""

IPOPO_CALLBACK_POST_REGISTRATION = "POST_REGISTRATION"
"""
Post-Registration: called when a service of the component has been registered
"""

IPOPO_CALLBACK_POST_UNREGISTRATION = "POST_UNREGISTRATION"
"""
Post-Unregistration: called when a service of the component has been
unregistered.
"""


# Properties
IPOPO_INSTANCE_NAME = "instance.name"
""" Name of the component instance """

IPOPO_REQUIRES_FILTERS = "requires.filters"
""" Dictionary (field → filter) to override @Requires filters """

IPOPO_TEMPORAL_TIMEOUTS = "temporal.timeouts"
""" Dictionary (field → timeout) to override @Temporal timeouts """

IPOPO_TASK_GRACE = "task.grace"
"""
Component property: seconds left to the @ComponentTask task of the component
to end once it has been cancelled, before the runner complains and cancels it
again (a number >= 0, ``inf`` to never complain)
"""

IPOPO_TASK_DEFAULT_GRACE = "pelix.ipopo.task.grace"
""" Framework property: default value of :py:const:`IPOPO_TASK_GRACE` """

IPOPO_AUTO_RESTART = "pelix.ipopo.auto_restart"
"""
If True, the component will be re-instantiated after its bundle has been
updated
"""

# ------------------------------------------------------------------------------

IPOPO_CONFIGADMIN_FACTORY_PID = "pelix.ipopo.component"
"""
Factory PID handled by the iPOPO ConfigurationAdmin bridge: each factory
configuration created with this PID describes a component instance
"""

IPOPO_CONFIG_FACTORY_NAME = "ipopo.factory.name"
""" Configuration property: name of the iPOPO factory to instantiate """

IPOPO_CONFIG_UPDATE_POLICY = "ipopo.update.policy"
"""
Configuration property: how a component reacts to the update of its
configuration, either ``reconfigure`` (default) or ``restart``
"""

UPDATE_POLICY_RECONFIGURE = "reconfigure"
""" Update policy: the properties of the live component are updated in place """

UPDATE_POLICY_RESTART = "restart"
"""
Update policy: the component created from a factory configuration is killed
then instantiated again. A component using ``@RequiresConfiguration`` is only
invalidated then validated again, so that its ``@Validate`` callback sees the
new properties
"""

# ------------------------------------------------------------------------------


class IPopoEvent:
    """
    An iPOPO event descriptor.
    """

    REGISTERED = 1
    """ A component factory has been registered """

    INSTANTIATED = 2
    """ A component has been instantiated, but not yet validated """

    VALIDATED = 3
    """ A component has been validated """

    INVALIDATED = 4
    """ A component has been invalidated """

    BOUND = 5
    """ A service has been injected in a field of the component (see :meth:`get_field`) """

    UNBOUND = 6
    """ A service has been removed from a field of the component (see :meth:`get_field`) """

    ERRONEOUS = 7
    """ A component went to the ERRONEOUS state: see ``IPopoService.get_instance_error()`` """

    KILLED = 9
    """ A component has been killed (removed from the list of instances) """

    UNREGISTERED = 10
    """ A component factory has been unregistered """

    def __init__(
        self, kind: int, factory_name: str, component_name: str | None, field: str | None = None
    ) -> None:
        """
        Sets up the iPOPO event

        :param kind: Kind of event
        :param factory_name: Name of the factory associated to the event
        :param component_name: Name of the component instance associated to the event
        :param field: Name of the injected field, for ``BOUND`` and ``UNBOUND`` events
        """
        self.__field = field
        self.__kind = kind
        self.__factory_name = factory_name
        self.__component_name = component_name

    def get_component_name(self) -> str | None:
        """
        Retrieves the name of the component associated to the event

        :return: the name of the component
        """
        return self.__component_name

    def get_field(self) -> str | None:
        """
        Retrieves the name of the field concerned by a ``BOUND`` or ``UNBOUND``
        event

        :return: The field name, None for other kinds of event
        """
        return self.__field

    def get_factory_name(self) -> str:
        """
        Retrieves the name of the factory associated to the event

        :return: the name of the component factory
        """
        return self.__factory_name

    def get_kind(self) -> int:
        """
        Retrieves the kind of event

        :return: the kind of event
        """
        return self.__kind


class IPopoEventListener(Protocol):
    """
    Interface of iPOPO events listeners
    """

    def handle_ipopo_event(self, event: IPopoEvent) -> None:
        """
        Handles an iPOPO event

        :param event: Event to handle
        """
        ...


@Specification(SERVICE_IPOPO)
class IPopoService(Protocol):
    """
    Interface of the iPOPO core service
    """

    def instantiate(self, factory_name: str, name: str, properties: dict[str, Any] | None = None) -> Any:
        """
        Instantiates a component from the given factory, with the given name

        :param factory_name: Name of the component factory
        :param name: Name of the instance to be started
        :param properties: Initial properties of the component instance
        :return: The component instance
        :raise TypeError: The given factory is unknown
        :raise ValueError: The given name or factory name is invalid, or an
                           instance with the given name already exists
        :raise Exception: Something wrong occurred in the factory
        """
        ...

    def reconfigure(self, name: str, properties: dict[str, Any]) -> None:
        """
        Updates the properties of a running component. The given properties are
        merged into the current ones: entries that are not given are left
        unchanged. The name of the instance can't be modified. A property
        declared with ``@HiddenProperty`` is ignored unless its name is given
        prefixed with a dot (e.g. ``.password`` to update the property
        declared as ``password``), in which case its value is updated without
        ever becoming public. A component which stays valid is notified of the
        changes by its ``@Modified`` callback.

        :param name: Name of the component to reconfigure
        :param properties: The properties to update
        :raise ValueError: Invalid component name
        """
        ...

    def retry_erroneous(self, name: str, properties_update: dict[str, Any] | None = None) -> int:
        """
        Removes the ERRONEOUS state of the given component, and retries a validation

        :param name: Name of the component to retry
        :param properties_update: A dictionary to update the initial properties of the component
        :return: The new state of the component
        :raise ValueError: Invalid component name
        """
        ...

    def invalidate(self, name: str) -> None:
        """
        Invalidates the given component

        :param name: Name of the component to invalidate
        :raise ValueError: Invalid component name
        """
        ...

    def is_registered_factory(self, name: str) -> bool:
        """
        Tests if the given name is in the factory registry

        :param name: A factory name to be tested
        """
        ...

    def is_registered_instance(self, name: str) -> bool:
        """
        Tests if the given name is in the instance registry or in the waiting
        queue

        :param name: A component name to be tested
        """
        ...

    def kill(self, name: str) -> None:
        """
        Kills the given component

        :param name: Name of the component to kill
        :raise ValueError: Invalid component name
        """
        ...

    def register_factory(self, bundle_context: "BundleContext", factory: type[Any]) -> bool:
        """
        Registers a manually created factory, using decorators programmatically

        :param bundle_context: The factory bundle context
        :param factory: A manipulated class
        :return: True if the factory has been registered
        :raise ValueError: Invalid parameter, or factory already registered
        :raise TypeError: Invalid factory type (not a manipulated class)
        """
        ...

    def unregister_factory(self, factory_name: str) -> bool:
        """
        Unregisters the given component factory

        :param factory_name: Name of the factory to unregister
        :return: True the factory has been removed, False if the factory is unknown
        """
        ...

    def add_listener(self, listener: IPopoEventListener) -> bool:
        """
        Register an iPOPO event listener.

        The event listener must have a method with the following prototype::

           def handle_ipopo_event(self, event):
               '''
               event: A IPopoEvent object
               '''
               # ...

        :param listener: The listener to register
        :return: True if the listener has been added to the registry
        """
        ...

    def remove_listener(self, listener: IPopoEventListener) -> bool:
        """
        Unregister an iPOPO event listener.

        :param listener: The listener to register
        :return: True if the listener has been removed from the registry
        """
        ...

    def get_instances(self) -> list[tuple[str, str, int]]:
        """
        Retrieves the list of the currently registered component instances

        :return: A list of (name, factory name, state) tuples.
        """
        ...

    def get_instances_providing(self, specification: str) -> list[dict[str, Any]]:
        """
        Retrieves the component instances whose factory provides the given
        specification, whatever their state: it tells a provider which is not
        valid (e.g. ``ERRONEOUS``) from the absence of any provider.

        :param specification: A service specification name
        :return: A list, sorted by name, of dictionaries with the keys ``name``,
                 ``factory`` and ``state``
        """
        ...

    def get_instance(self, name: str) -> Any:
        """
        Returns the instance of the component with the given name

        :param name: A component name
        :return: The component instance
        :raise KeyError: Unknown instance
        """
        ...

    def get_waiting_components(self) -> list[tuple[str, str, set[str]]]:
        """
        Returns the list of the instances waiting for their handlers

        :return: A list of (name, factory name, missing handlers) tuples
        """
        ...

    def get_instance_properties(self, name: str) -> dict[str, Any]:
        """
        Returns a copy of the properties of the given component instance, with
        their real value: contrary to ``get_instance_details()``, the values
        are not converted to their string representation. The properties
        declared with ``@HiddenProperty`` are not returned.

        :param name: The name of a component instance
        :return: A dictionary: property name -> value
        :raise ValueError: Invalid component name
        """
        ...

    def get_instance_details(self, name: str) -> dict[str, Any]:
        """
        Retrieves a snapshot of the given component instance.
        The result dictionary has the following keys:

        * ``name``: The component name
        * ``factory``: The name of the component factory
        * ``bundle_id``: The ID of the bundle providing the component factory
        * ``state``: The current component state
        * ``services``: A ``{Service ID → Service reference}`` dictionary, with
          all services provided by the component
        * ``dependencies``: A dictionary associating field names with the
          following dictionary:

          * ``handler``: The name of the type of the dependency handler
          * ``specification``: Specification of the required service (the
            first one if the requirement has several specifications)
          * ``specifications``: List of the specifications of the required service
          * ``match_any``: If True, the required service must provide at least
            one of the specifications, else all of them
          * ``filter`` (optional): The requirement LDAP filter
          * ``optional``: A flag indicating whether the requirement is optional
            or not
          * ``aggregate``: A flag indicating whether the requirement is a set
            of services or not
          * ``valid``: A flag indicating whether the handler is valid (its
            requirement is satisfied or optional)
          * ``binding``: A list of the ServiceReference the component is bound
            to

        * ``properties``: A dictionary key → value, with all properties of the
          component. The value is converted to its string representation, to
          avoid unexpected behaviours.

        * ``unsatisfied``: List of the dependencies which are not valid, i.e.
          the reason why the component is not validated. Each entry is a
          dictionary with the keys ``field``, ``specification``,
          ``specifications``, ``filter``, ``optional`` and ``aggregate``, as in
          ``dependencies``
        * ``error``: ``None``, or for a component whose last validation failed
          with an exception, a dictionary with the strings ``type`` (module
          qualified exception class) and ``message``. The exception itself is
          returned by ``get_instance_error()``
        * ``error_trace``: Formatted traceback of the last validation error, or ``None``

        :param name: The name of a component instance
        :return: A dictionary of details
        :raise ValueError: Invalid component name
        """
        ...

    def get_instance_error(self, name: str) -> BaseException | None:
        """
        Returns the exception which made the last validation of the given
        component fail, or None.

        :param name: The name of a component instance
        :return: The last validation exception, or None
        :raise ValueError: Invalid component name
        """
        ...

    def get_factories(self) -> list[str]:
        """
        Retrieves the names of the registered factories

        :return: A list of factories. Can be empty.
        """
        ...

    def get_factory_bundle(self, name: str) -> "Bundle":
        """
        Retrieves the Pelix Bundle object that registered the given factory

        :param name: The name of a factory
        :return: The Bundle that registered the given factory
        :raise ValueError: Invalid factory
        """
        ...

    def get_factory_details(self, name: str) -> dict[str, Any]:
        """
        Retrieves a dictionary with details about the given factory

        * ``name``: The factory name
        * ``bundle``: The Bundle object of the bundle providing the factory
        * ``properties``: Copy of the components properties defined by the factory
        * ``hidden_properties``: Copy of the declared default values, as
          :class:`~pelix.security.Secret` owned by the factory, of the
          properties declared with ``@HiddenProperty`` (never their current,
          possibly confidential, runtime value)
        * ``requirements``: List of the requirements defined by the factory

          * ``id``: Requirement ID (field where it is injected)
          * ``specification``: Specification of the required service (the
            first one if the requirement has several specifications)
          * ``specifications``: List of the specifications of the required service
          * ``match_any``: If True, the required service must provide at least
            one of the specifications, else all of them
          * ``aggregate``: If True, multiple services will be injected
          * ``optional``: If True, the requirement is optional

        * ``services``: List of the specifications of the services provided by components of this factory
        * ``handlers``: Dictionary of the non-built-in handlers required by this factory.
          The dictionary keys are handler IDs, and it contains a tuple with:

          * A copy of the configuration of the handler (0)
          * A flag indicating if the handler is present or not

        :param name: The name of a factory
        :return: A dictionary describing the factory
        :raise ValueError: Invalid factory
        """
        ...


@Specification(SERVICE_IPOPO_WAITING_LIST)
class IPopoWaitingList(Protocol):
    """
    iPOPO instantiation waiting list
    """

    def add(self, factory: str, component: str, properties: dict[str, Any] | None = None) -> None:
        """
        Enqueues the instantiation of the given component

        :param factory: Factory name
        :param component: Component name
        :param properties: Component properties
        :raise ValueError: Component name already reserved in the queue
        :raise Exception: Error instantiating the component
        """
        ...

    def update(
        self, component: str, properties: dict[str, Any], removed: Iterable[str] | None = None
    ) -> None:
        """
        Updates the properties of a queued component. The given properties are
        merged into the current ones: entries that are not given are left
        unchanged. If the component is already instantiated, its properties are
        updated in place.

        The names given in ``removed`` are dropped from the queued properties,
        so that the next instantiation of the component uses the value declared
        by its factory. A value given for them in ``properties`` is still
        applied to the running component, which lets the caller give back their
        declared value right away.

        :param component: A component name
        :param properties: The properties to update
        :param removed: Names of the properties to drop from the queue
        :raise KeyError: Unknown component
        :raise ValueError: The waiting list has no bundle context
        """
        ...

    def remove(self, component: str) -> None:
        """
        Kills/Removes the component with the given name

        :param component: A component name
        :raise KeyError: Unknown component
        """
        ...


# ------------------------------------------------------------------------------


def get_ipopo_svc_ref(
    bundle_context: "BundleContext",
) -> tuple["ServiceReference[IPopoService]", "IPopoService"] | None:
    """
    Retrieves a tuple containing the service reference to iPOPO and the service
    itself

    :param bundle_context: The calling bundle context
    :return: The reference to the iPOPO service and the service itself, None if not available
    """
    # Look after the service
    ref = cast("ServiceReference[IPopoService]", bundle_context.get_service_reference(SERVICE_IPOPO))
    if ref is None:
        return None

    try:
        # Get it
        svc = bundle_context.get_service(ref)
    except BundleException:
        # Service reference has been invalidated
        return None

    # Return both the reference (to call unget_service()) and the service
    return ref, svc


@contextlib.contextmanager
def use_ipopo(bundle_context: "BundleContext") -> Generator["IPopoService", None, None]:
    """
    Utility context to use the iPOPO service safely in a "with" block.
    It looks after the the iPOPO service and releases its reference when
    exiting the context.

    :param bundle_context: The calling bundle context
    :return: The iPOPO service
    :raise BundleException: Service not found
    """
    # Get the service and its reference
    ref_svc = get_ipopo_svc_ref(bundle_context)
    if ref_svc is None:
        raise BundleException("No iPOPO service available")

    try:
        # Give the service
        yield ref_svc[1]
    finally:
        try:
            # Release it
            bundle_context.unget_service(ref_svc[0])
        except BundleException:
            # Service might have already been unregistered
            pass


@contextlib.contextmanager
def use_waiting_list(bundle_context: "BundleContext") -> Generator["IPopoWaitingList", None, None]:
    """
    Utility context to use the iPOPO waiting list safely in a "with" block.
    It looks after the the iPOPO waiting list service and releases its
    reference when exiting the context.

    :param bundle_context: The calling bundle context
    :return: The iPOPO waiting list service
    :raise BundleException: Service not found
    """
    # Get the service and its reference
    ref = bundle_context.get_service_reference(IPopoWaitingList)
    if ref is None:
        raise BundleException("No iPOPO waiting list service available")

    try:
        # Give the service
        yield bundle_context.get_service(ref)
    finally:
        try:
            # Release it
            bundle_context.unget_service(ref)
        except BundleException:
            # Service might have already been unregistered
            pass
