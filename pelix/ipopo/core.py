#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Core iPOPO implementation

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

import copy
import inspect
import logging
import math
import sys
import threading
from typing import Any, cast

import pelix.ipopo.handlers.constants as handlers_const
from pelix.constants import SERVICE_ID, ActivatorProto, BundleActivator, BundleException
from pelix.framework import Bundle, BundleContext
from pelix.internals.events import BundleEvent, ServiceEvent
from pelix.internals.registry import ServiceReference, ServiceRegistration
from pelix.ipopo import constants
from pelix.ipopo.constants import IPopoEventListener, IPopoService
from pelix.ipopo.contexts import ComponentContext, FactoryContext, Requirement
from pelix.ipopo.instance import StoredInstance
from pelix.security import to_secret
from pelix.utilities import add_listener, is_string, remove_listener

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["BUILTIN_HANDLERS"]

# ------------------------------------------------------------------------------

# Prepare the module logger
_logger = logging.getLogger("ipopo.core")

# Keys of a dependency description copied in the "unsatisfied" details
_UNSATISFIED_KEYS = ("specification", "specifications", "filter", "optional", "aggregate")

# Built-in handlers, automatically installed
BUILTIN_HANDLERS = (
    "pelix.ipopo.handlers.properties",
    "pelix.ipopo.handlers.provides",
    "pelix.ipopo.handlers.requires",
    "pelix.ipopo.handlers.requiresbest",
    "pelix.ipopo.handlers.requiresbroadcast",
    "pelix.ipopo.handlers.requiresmap",
    "pelix.ipopo.handlers.requiresvarfilter",
    "pelix.ipopo.handlers.temporal",
)

# ------------------------------------------------------------------------------


def _set_factory_context(
    factory_class: type[Any], bundle_context: BundleContext | None
) -> FactoryContext | None:
    """
    Transforms the context data dictionary into its FactoryContext object form.

    :param factory_class: A manipulated class
    :param bundle_context: The class bundle context
    :return: The factory context, None on error
    """
    try:
        # Try to get the factory context (built using decorators)
        context = cast(FactoryContext, getattr(factory_class, constants.IPOPO_FACTORY_CONTEXT))
    except AttributeError:
        # The class has not been manipulated, or too badly
        return None

    if not context.completed:
        # Partial context (class not manipulated)
        return None

    # Associate the factory to the bundle context
    context.set_bundle_context(bundle_context)
    return context


def _load_bundle_factories(bundle: Bundle) -> list[tuple[FactoryContext, type]]:
    """
    Retrieves a list of pairs (FactoryContext, factory class) with all
    readable manipulated classes found in the bundle.

    :param bundle: A Bundle object
    :return: The list of factories loaded from the bundle
    """
    result: list[tuple[FactoryContext, type]] = []

    # Get the Python module
    module_ = bundle.get_module()

    # Get the bundle context
    bundle_context = bundle.get_bundle_context()

    for name in dir(module_):
        try:
            # Get the module member
            factory_class = getattr(module_, name)
            if not inspect.isclass(factory_class):
                continue

            # Check if it is a class
            if sys.modules[factory_class.__module__] is not module_:
                # Only keep classes from this module
                continue
        except (AttributeError, KeyError):
            # getattr() didn't work or __module__ is not a member of the class,
            # or the module is not known by the interpreter
            continue

        context = _set_factory_context(factory_class, bundle_context)
        if context is None:
            # Error setting up the factory context
            continue

        result.append((context, factory_class))

    return result


# ------------------------------------------------------------------------------


def _parse_lock_wait_warning(value: Any) -> float:
    """
    Converts the value of the lock wait warning framework property

    :param value: Value of the framework property, None if absent
    :return: The threshold in seconds, 0 (disabled) if the value is absent or invalid
    """
    if value is None:
        return 0.0

    try:
        # A bool is a number for float(), not a duration
        threshold = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        threshold = math.nan

    if math.isnan(threshold):
        _logger.warning("Invalid %s: %r, diagnostic disabled", constants.IPOPO_LOCK_WAIT_WARNING, value)
        return 0.0

    # acquire() rejects larger timeouts, infinity included
    return min(threshold, threading.TIMEOUT_MAX)


class _IPopoService(IPopoService):
    """
    The iPOPO registry and service.

    This service is registered automatically and **must not** be started
    manually.
    """

    def __init__(self, bundle_context: BundleContext) -> None:
        """
        :param bundle_context: The iPOPO bundle context
        """
        # Store the bundle context
        self.__context = bundle_context

        # Factories registry : name -> factory class
        self.__factories: dict[str, type[Any]] = {}

        # Instances registry : name -> StoredInstance object
        self.__instances: dict[str, StoredInstance] = {}

        # Event listeners
        self.__listeners: list[IPopoEventListener] = []

        # Auto-restarted components (Bundle -> [(factory, name, properties)]
        self.__auto_restart: dict[Bundle, list[tuple[str, str, dict[str, Any]]]] = {}

        # Service state
        self.running = False

        # Seconds of wait for a component lock before logging the stacks
        self._lock_wait_warning = _parse_lock_wait_warning(
            bundle_context.get_property(constants.IPOPO_LOCK_WAIT_WARNING)
        )

        # Registries locks
        # Serializes the changes of the factories registry, and holds a factory in it while a component
        # is created from it. The REGISTERED event is sent under it, and its listeners instantiate
        # components: never wait for it while holding the instances lock, see
        # __lock_instances_then_factories(). Known limits: unregister_factory() holds it while killing
        # components, so a callback calling register_factory() or unregister_factory() can deadlock with
        # it, and a callback run under the instances lock cannot release that lock to wait for this one
        self.__factories_lock = threading.RLock()
        # Serializes the operations which change the instances registry: they call components (taking
        # their locks) while holding it. reconfigure() does not take it. Known limit: a callback
        # calling such an operation (e.g. instantiate() from @Validate) still deadlocks with another
        # thread holding this lock and waiting for that component (e.g. kill() or invalidate() of it)
        self.__instances_lock = threading.RLock()
        # Guards only the instances, factories and handlers dictionaries: never held while calling out, so
        # that the readers can be called from component callbacks (which hold their component lock). Readers
        # can then see the intermediate states of an ongoing change: a name briefly absent while a handler
        # factory is removed, or a component INVALID before its start. Reentrant: a finalizer or a signal
        # handler can read the registry in the thread holding it (e.g. when deleting a waiting component
        # drops the last reference to it)
        self.__registry_lock = threading.RLock()
        self.__listeners_lock = threading.RLock()
        self.__handlers_lock = threading.RLock()

        # Handlers factories
        self._handlers_refs: set[ServiceReference[handlers_const.HandlerFactory]] = set()
        self._handlers: dict[str, handlers_const.HandlerFactory] = {}
        # Handler factory being added -> Thread adding it: the waiting list read by the other threads
        # ignores it until its waiting components are started
        self.__arriving_handlers: dict[str, int] = {}

        # Instances waiting for a handler: Name -> (ComponentContext, instance)
        self.__waiting_handlers: dict[str, tuple[ComponentContext, Any]] = {}

        # Register the service listener
        bundle_context.add_service_listener(self, None, handlers_const.HandlerFactory)
        self.__find_handler_factories()

    def __find_handler_factories(self) -> None:
        """
        Finds all registered handler factories and stores them
        """
        # Get the references
        svc_refs = self.__context.get_all_service_references(handlers_const.HandlerFactory)
        if svc_refs:
            for svc_ref in svc_refs:
                # Store each handler factory
                self.__add_handler_factory(svc_ref)

    def __add_handler_factory(self, svc_ref: ServiceReference[handlers_const.HandlerFactory]) -> None:
        """
        Stores a new handler factory

        :param svc_ref: ServiceReference of the new handler factory
        """
        with self.__handlers_lock:
            # Get the handler ID
            handler_id = svc_ref.get_property(handlers_const.PROP_HANDLER_ID)
            if handler_id in self._handlers:
                # Duplicated ID
                _logger.warning("Already registered handler ID: %s", handler_id)
            else:
                # Store the service
                self._handlers_refs.add(svc_ref)
                handler_factory = self.__context.get_service(svc_ref)
                with self.__registry_lock:
                    self._handlers[handler_id] = handler_factory
                    self.__arriving_handlers[handler_id] = threading.get_ident()

                try:
                    # Try to instantiate waiting components. A copy: a component can instantiate or kill
                    # other ones while it starts
                    with self.__registry_lock:
                        waiting = list(self.__waiting_handlers.values())

                    for context, instance in waiting:
                        self.__try_instantiate(context, instance, True)
                finally:
                    # Show the handler factory to the other threads. Already shown if a component brought
                    # it back (departure then arrival) during its start
                    with self.__registry_lock:
                        self.__arriving_handlers.pop(handler_id, None)

    def __remove_handler_factory(self, svc_ref: ServiceReference[handlers_const.HandlerFactory]) -> None:
        """
        Removes an handler factory

        :param svc_ref: ServiceReference of the handler factory to remove
        """
        with self.__handlers_lock:
            # Get the handler ID
            handler_id = svc_ref.get_property(handlers_const.PROP_HANDLER_ID)

            # Check if this is the handler we use
            if svc_ref not in self._handlers_refs:
                return

            # Clean up
            self.__context.unget_service(svc_ref)
            self._handlers_refs.remove(svc_ref)
            with self.__registry_lock:
                del self._handlers[handler_id]

            # List the components using this handler
            to_stop: set[StoredInstance] = set()
            with self.__registry_lock:
                # A copy: register_factory() doesn't take the instances lock held here
                factories = list(self.__factories)

            for factory_name in factories:
                _, factory_context = self.__get_factory_with_context(factory_name)
                if handler_id in factory_context.get_handlers_ids():
                    to_stop.update(self.__get_stored_instances(factory_name))

            with self.__instances_lock:
                for stored_instance in to_stop:
                    # Extract information
                    context = stored_instance.context
                    if context is None:
                        raise ValueError("Component instance has no context")

                    name = context.name
                    instance: Any = stored_instance.instance

                    # Clean up the stored instance (iPOPO side)
                    with self.__registry_lock:
                        del self.__instances[name]
                    stored_instance.kill()

                    # Add the component to the waiting queue
                    with self.__registry_lock:
                        self.__waiting_handlers[name] = (context, instance)

            # Try to find a new handler factory
            new_ref = self.__context.get_service_reference(
                handlers_const.HandlerFactory,
                f"({handlers_const.PROP_HANDLER_ID}={handler_id})",
            )
            if new_ref is not None:
                self.__add_handler_factory(new_ref)

    def __get_factory_with_context(self, factory_name: str) -> tuple[type[Any], FactoryContext]:
        """
        Retrieves the factory registered with the given and its factory context

        :param factory_name: The name of the factory
        :return: A (factory, context) tuple
        :raise TypeError: Unknown factory, or factory not manipulated
        """
        factory = self.__factories.get(factory_name)
        if factory is None:
            raise TypeError(f"Unknown factory '{factory_name}'")

        # Get the factory context
        factory_context = getattr(factory, constants.IPOPO_FACTORY_CONTEXT, None)
        if factory_context is None:
            raise TypeError(f"Factory context missing in '{factory_name}'")

        return factory, factory_context

    def __get_handler_factories(self, handlers_ids: list[str]) -> set[handlers_const.HandlerFactory]:
        """
        Returns the list of Handler Factories for the given Handlers IDs.
        Raises a KeyError exception is a handler factory is missing.

        :param handlers_ids: List of handlers IDs
        :raise KeyError: A handler is missing
        """
        # Look for the required handlers
        return {self._handlers[handler_id] for handler_id in handlers_ids}

    def __get_stored_instances(self, factory_name: str) -> list[StoredInstance]:
        """
        Retrieves the list of all stored instances objects corresponding to
        the given factory name

        :param factory_name: A factory name
        :return: All components instantiated from the given factory
        """
        with self.__instances_lock:
            return [
                stored_instance
                for stored_instance in self.__instances.values()
                if stored_instance.factory_name == factory_name
            ]

    def __try_instantiate(
        self, component_context: ComponentContext, instance: Any, queued: bool = False
    ) -> bool:
        """
        Instantiates a component, if all of its handlers are there. Returns
        False if a handler is missing.

        :param component_context: A ComponentContext bean
        :param instance: The component instance
        :param queued: The component comes from the waiting list: it must still be there
        :return: True if the component has started, False if a handler is missing or if it left the list
        """
        with self.__instances_lock:
            # Extract information about the component
            factory_context = component_context.factory_context
            handlers_ids = factory_context.get_handlers_ids()
            name = component_context.name
            factory_name = factory_context.name
            if not factory_name:
                raise ValueError("Factory name not set")

            if queued:
                waiting = self.__waiting_handlers.get(name)
                if waiting is None or waiting[0] is not component_context:
                    # Started, killed or replaced since the list was read
                    return False

            try:
                # Get handlers
                handler_factories = self.__get_handler_factories(handlers_ids)
            except KeyError:
                # A handler is missing, stop here
                return False

            # Instantiate the handlers
            all_handlers: set[handlers_const.Handler] = set()
            for handler_factory in handler_factories:
                handlers = handler_factory.get_handlers(component_context, instance)
                if handlers:  # ty: ignore[truthiness-test-of-iterable]
                    all_handlers.update(handlers)

            # Prepare the stored instance
            stored_instance = StoredInstance(self, component_context, instance, all_handlers)

            # Manipulate the properties
            for handler in all_handlers:
                handler.manipulate(stored_instance, instance)

            # Store the instance, which doesn't wait for a handler anymore
            with self.__registry_lock:
                self.__instances[name] = stored_instance
                self.__waiting_handlers.pop(name, None)

        # Start the manager
        stored_instance.start()

        # Notify listeners now that every thing is ready to run
        self._fire_ipopo_event(constants.IPopoEvent.INSTANTIATED, factory_name, name)

        # Try to validate it
        stored_instance.update_bindings()
        stored_instance.check_lifecycle()
        return True

    def _autorestart_store_components(self, bundle: Bundle) -> None:
        """
        Stores the components of the given bundle with the auto-restart
        property

        :param bundle: A Bundle object
        """
        with self.__instances_lock:
            # Prepare the list of components
            store = self.__auto_restart.setdefault(bundle, [])
            for stored_instance in self.__instances.values():
                # Get the factory name
                factory = stored_instance.factory_name
                if stored_instance.context is None:
                    _logger.warning("Found a factory with no context in %s: %s", bundle, factory)
                    continue

                if self.get_factory_bundle(factory) is bundle:
                    # Factory from this bundle
                    # Test component properties
                    properties = stored_instance.context.properties
                    if properties.get(constants.IPOPO_AUTO_RESTART):
                        # Auto-restart property found
                        store.append((factory, stored_instance.name, properties))

    def _autorestart_components(self, bundle: Bundle) -> None:
        """
        Restart the components of the given bundle

        :param bundle: A Bundle object
        """
        with self.__instances_lock:
            instances = self.__auto_restart.get(bundle)
            if not instances:
                # Nothing to do
                return

            for factory, name, properties in instances:
                try:
                    # Instantiate the given component
                    self.instantiate(factory, name, properties)
                except Exception:
                    # Log error, but continue to work
                    _logger.exception(
                        "Error restarting component '%s' ('%s') from bundle %s (%d)",
                        name,
                        factory,
                        bundle.get_symbolic_name(),
                        bundle.get_bundle_id(),
                    )

    def _autorestart_clear_components(self, bundle: Bundle) -> None:
        """
        Clear the list of auto-restart components of the given bundle

        :param bundle: A Bundle object
        """
        with self.__instances_lock:
            # Simply delete the entry, if any
            try:
                del self.__auto_restart[bundle]
            except KeyError:
                pass

    def _fire_ipopo_event(
        self, kind: int, factory_name: str, instance_name: str | None = None, field: str | None = None
    ) -> None:
        """
        Triggers an iPOPO event

        :param kind: Kind of event
        :param factory_name: Name of the factory associated to the event
        :param instance_name: Name of the component instance associated to the event
        :param field: Name of the injected field (BOUND and UNBOUND events)
        """
        with self.__listeners_lock:
            # Use a copy of the list of listeners
            listeners = self.__listeners[:]

        for listener in listeners:
            try:
                listener.handle_ipopo_event(constants.IPopoEvent(kind, factory_name, instance_name, field))
            except:  # noqa: E722
                _logger.exception("Error calling an iPOPO event handler")

    def _prepare_instance_properties(
        self, properties: dict[str, Any] | None, factory_properties: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Prepares the properties of a component instance, based on its
        configuration, factory and framework properties

        :param properties: Component instance properties
        :param factory_properties: Component factory "default" properties
        :return: The merged properties
        """
        # Normalize given properties
        if properties is None or not isinstance(properties, dict):
            properties = {}

        # Use framework properties to fill missing ones
        framework = self.__context.get_framework()
        for property_name in factory_properties:
            if property_name not in properties:
                # Missing property
                value = framework.get_property(property_name)
                if value is not None:
                    # Set the property value
                    properties[property_name] = value

        return properties

    def _register_bundle_factories(self, bundle: Bundle) -> None:
        """
        Registers all factories found in the given bundle

        :param bundle: A bundle
        """
        # Load the bundle factories
        factories = _load_bundle_factories(bundle)

        for context, factory_class in factories:
            try:
                # Register each found valid factory
                if not context.name:
                    raise ValueError("Found a factory with no name")

                self._register_factory(context.name, factory_class, False)
            except ValueError as ex:
                # Already known factory
                _logger.error(
                    "Cannot register factory '%s' of bundle %d (%s): %s",
                    context.name,
                    bundle.get_bundle_id(),
                    bundle.get_symbolic_name(),
                    ex,
                )
                _logger.error(
                    "class: %s -- module: %s",
                    factory_class,
                    factory_class.__module__,
                )
            else:
                # Instantiate components
                for name, properties in context.get_instances().items():
                    try:
                        self.instantiate(context.name, name, properties)
                    except Exception:
                        # One bad component must not drop the next factories
                        _logger.exception(
                            "Error instantiating component '%s' of factory '%s' (bundle %d)",
                            name,
                            context.name,
                            bundle.get_bundle_id(),
                        )

    def _register_factory(self, factory_name: str, factory: type[Any], override: bool) -> None:
        """
        Registers a component factory

        :param factory_name: The name of the factory
        :param factory: The factory class object
        :param override: If true, previous factory is overridden, else an
                         exception is risen if a previous factory with that
                         name already exists
        :raise ValueError: The factory name already exists or is invalid
        :raise TypeError: Invalid factory type
        """
        if not factory_name or not is_string(factory_name):
            raise ValueError("A factory name must be a non-empty string")

        if not inspect.isclass(factory):
            raise TypeError(f"Invalid factory class '{type(factory).__name__}'")

        with self.__factories_lock:
            if factory_name in self.__factories:
                if override:
                    _logger.info("Overriding factory '%s'", factory_name)
                else:
                    raise ValueError(f"'{factory_name}' factory already exist")

            with self.__registry_lock:
                self.__factories[factory_name] = factory

            # Trigger an event
            self._fire_ipopo_event(constants.IPopoEvent.REGISTERED, factory_name)

    def __lock_instances_then_factories(self) -> None:
        """
        Takes the instances lock then the factories lock, without waiting for the second one while
        holding the first one: the listeners of the REGISTERED event, sent under the factories lock,
        instantiate components (the waiting list does). The caller releases both locks.

        A thread which already holds the instances lock (a callback of a component started or killed
        under it) cannot release it: it waits while holding it, as it always did.
        """
        while True:
            self.__instances_lock.acquire()
            if self.__factories_lock.acquire(blocking=False):
                return

            self.__instances_lock.release()
            with self.__factories_lock:
                # Wait for the registration in progress
                pass

    def _unregister_all_factories(self) -> None:
        """
        Unregisters all factories. This method should be called only after the
        iPOPO service has been unregistered (that's why it's not locked)
        """
        factories = list(self.__factories.keys())
        for factory_name in factories:
            self.unregister_factory(factory_name)

    def _unregister_bundle_factories(self, bundle: Bundle) -> None:
        """
        Unregisters all factories of the given bundle

        :param bundle: A bundle
        """
        self.__lock_instances_then_factories()
        try:
            # Find out which factories must be removed
            to_remove = [
                factory_name
                for factory_name in self.__factories
                if self.get_factory_bundle(factory_name) is bundle
            ]

            # Remove all of them
            for factory_name in to_remove:
                try:
                    self.unregister_factory(factory_name)
                except ValueError as ex:
                    _logger.warning("Error unregistering factory '%s': %s", factory_name, ex)
        finally:
            self.__factories_lock.release()
            self.__instances_lock.release()

    def _stop(self) -> None:
        """
        iPOPO is stopping: clean everything up
        """
        # Running flag down
        self.running = False

        # Unregister the service listener
        self.__context.remove_service_listener(self)

        # Clean up handler factories usages
        with self.__instances_lock:
            for svc_ref in self._handlers_refs:
                self.__context.unget_service(svc_ref)

            with self.__registry_lock:
                self._handlers.clear()
            self._handlers_refs.clear()

    def framework_stopping(self) -> None:
        """
        Called by the framework when it is about to stop
        """
        self._stop()

    def bundle_changed(self, event: BundleEvent) -> None:
        """
        A bundle event has been triggered

        :param event: The bundle event
        """
        kind = event.get_kind()
        bundle = event.get_bundle()

        if kind == BundleEvent.STOPPING_PRECLEAN:
            # A bundle is gone, remove its factories after the deactivator has
            # been called. That way, the deactivator can kill manually started
            # components.
            self._unregister_bundle_factories(bundle)

        elif kind == BundleEvent.STARTED:
            # The bundle is ACTIVE: its activator has already returned, so it
            # cannot use its own factories in start(). Register them now.
            self._register_bundle_factories(bundle)

        elif kind == BundleEvent.UPDATE_BEGIN:
            # A bundle will be updated, store its auto-restart component
            self._autorestart_store_components(bundle)

        elif kind == BundleEvent.UPDATED:
            # Update has finished, restart stored components
            self._autorestart_components(bundle)
            self._autorestart_clear_components(bundle)

        elif kind == BundleEvent.UPDATE_FAILED:
            # Update failed: the previous code is back, restart its components
            # if the bundle runs again, else just clean the stored components
            if bundle.get_state() == Bundle.ACTIVE:
                self._autorestart_components(bundle)
            self._autorestart_clear_components(bundle)

    def service_changed(self, event: ServiceEvent[Any]) -> None:
        """
        Called when a handler factory service is un/registered
        """
        # Call sub-methods
        kind = event.get_kind()
        svc_ref = event.get_service_reference()

        if kind == ServiceEvent.REGISTERED:
            # Service coming
            with self.__instances_lock:
                self.__add_handler_factory(svc_ref)

        elif kind == ServiceEvent.UNREGISTERING:
            # Service gone
            with self.__instances_lock:
                self.__remove_handler_factory(svc_ref)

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
        # Test parameters
        if not factory_name or not is_string(factory_name):
            raise ValueError("Invalid factory name")

        if not name or not is_string(name):
            raise ValueError("Invalid component name")

        if not self.running:
            # Stop working if the framework is stopping
            raise ValueError("Framework is stopping")

        self.__lock_instances_then_factories()
        try:
            try:
                if name in self.__instances or name in self.__waiting_handlers:
                    raise ValueError(f"'{name}' is an already running instance name")

                # Can raise a TypeError exception
                factory, factory_context = self.__get_factory_with_context(factory_name)

                # Check if the factory is singleton and if a component is
                # already started
                if factory_context.is_singleton and factory_context.is_singleton_active:
                    raise ValueError(f"{factory_name} is a singleton: {name} can't be instantiated.")

                # Create component instance
                try:
                    instance = factory()
                except Exception:
                    _logger.exception(
                        "Error creating the instance '%s' from factory '%s'",
                        name,
                        factory_name,
                    )
                    raise TypeError(f"Factory '{factory_name}' failed to create '{name}'")

                # Instantiation succeeded: update singleton status
                if factory_context.is_singleton:
                    factory_context.is_singleton_active = True
            finally:
                self.__factories_lock.release()

            # Normalize the given properties
            properties = self._prepare_instance_properties(properties, factory_context.properties)

            # Set up the component instance context
            component_context = ComponentContext(factory_context, name, properties)

            # Try to instantiate the component immediately
            if not self.__try_instantiate(component_context, instance):
                # A handler is missing, put the component in the queue
                with self.__registry_lock:
                    self.__waiting_handlers[name] = (component_context, instance)
        finally:
            self.__instances_lock.release()

        return instance

    def reconfigure(self, name: str, properties: dict[str, Any]) -> None:
        """
        Updates the properties of a running component. The given properties are
        merged into the current ones: entries that are not given are left
        unchanged. The name of the instance can't be modified, and a hidden
        property only with its name prefixed with a dot.

        :param name: Name of the component to reconfigure
        :param properties: The properties to update
        :raise ValueError: Invalid component name
        """
        # Look up under the leaf lock only, like the readers: a callback can reconfigure a component while
        # another thread kills or invalidates it
        with self.__registry_lock:
            try:
                stored_instance = self.__instances[name]
            except KeyError:
                raise ValueError(f"Unknown component instance '{name}'")

        # Reconfigure outside of the registry lock: the callbacks it triggers
        # can call back into the iPOPO service, which would take that lock.
        # A component killed meanwhile is ignored
        stored_instance.reconfigure(properties)

    def retry_erroneous(self, name: str, properties_update: dict[str, Any] | None = None) -> int:
        """
        Removes the ERRONEOUS state of the given component, and retries a validation

        :param name: Name of the component to retry
        :param properties_update: A dictionary to update the initial properties of the component
        :return: The new state of the component
        :raise ValueError: Invalid component name
        """
        with self.__instances_lock:
            try:
                stored_instance = self.__instances[name]
            except KeyError:
                raise ValueError(f"Unknown component instance '{name}'")
            else:
                return stored_instance.retry_erroneous(properties_update)

    def invalidate(self, name: str) -> None:
        """
        Invalidates the given component

        :param name: Name of the component to invalidate
        :raise ValueError: Invalid component name
        """
        with self.__instances_lock:
            try:
                stored_instance = self.__instances[name]
            except KeyError:
                raise ValueError(f"Unknown component instance '{name}'")
            else:
                # Call back the component during the invalidation
                stored_instance.invalidate(True)

    def is_registered_factory(self, name: str) -> bool:
        """
        Tests if the given name is in the factory registry

        :param name: A factory name to be tested
        """
        with self.__registry_lock:
            return name in self.__factories

    def is_registered_instance(self, name: str) -> bool:
        """
        Tests if the given name is in the instance registry. The components
        waiting for their handlers are not tested

        :param name: A component name to be tested
        """
        with self.__registry_lock:
            return name in self.__instances

    def kill(self, name: str) -> None:
        """
        Kills the given component

        :param name: Name of the component to kill
        :raise ValueError: Invalid component name
        """
        if not name:
            raise ValueError("Name can't be None or empty")

        with self.__instances_lock:
            with self.__registry_lock:
                # Running instance, else queued instance
                stored_instance = self.__instances.pop(name, None)
                waiting = self.__waiting_handlers.pop(name, None) if stored_instance is None else None

            if stored_instance is not None:
                if stored_instance.context is None:
                    raise ValueError(f"Component {name} has no context")

                # Store the reference to the factory context
                factory_context = stored_instance.context.factory_context

                # Kill it
                stored_instance.kill()

                # Update the singleton state flag
                factory_context.is_singleton_active = False
            elif waiting is not None:
                # Update the singleton state flag
                waiting[0].factory_context.is_singleton_active = False
            else:
                raise ValueError(f"Unknown component instance '{name}'")

    def register_factory(self, bundle_context: BundleContext, factory: type[Any]) -> bool:
        """
        Registers a manually created factory, using decorators programmatically

        :param bundle_context: The factory bundle context
        :param factory: A manipulated class
        :return: True if the factory has been registered
        :raise ValueError: Invalid parameter, or factory already registered
        :raise TypeError: Invalid factory type (not a manipulated class)
        """
        if factory is None or bundle_context is None:
            # Invalid parameter, to nothing
            raise ValueError("Invalid parameter")

        context = _set_factory_context(factory, bundle_context)
        if not context or not context.name:
            raise TypeError("Not a manipulated class (no context found)")

        self._register_factory(context.name, factory, False)
        return True

    def unregister_factory(self, factory_name: str) -> bool:
        """
        Unregisters the given component factory

        :param factory_name: Name of the factory to unregister
        :return: True the factory has been removed, False if the factory is unknown
        """
        if not factory_name or not is_string(factory_name):
            # Invalid name
            return False

        # Same lock order as instantiate(): instances, then factories
        self.__lock_instances_then_factories()
        try:
            try:
                # Remove the factory from the registry
                with self.__registry_lock:
                    factory_class = self.__factories.pop(factory_name)
            except KeyError:
                # Unknown factory
                return False

            # Trigger an event
            self._fire_ipopo_event(constants.IPopoEvent.UNREGISTERED, factory_name)

            # Invalidate and delete all components of this factory
            with self.__instances_lock:
                # Compute the list of __instances to remove
                to_remove = self.__get_stored_instances(factory_name)

                # Remove instances from the registry: avoids dependencies \
                # update to link against a component from this factory again.
                for instance in to_remove:
                    try:
                        # Kill the instance
                        self.kill(instance.name)
                    except ValueError:
                        # Unknown instance: already killed by the invalidation
                        # callback of a component killed in this loop
                        # => ignore
                        pass

                # Remove waiting component
                names = [
                    name
                    for name, (context, _) in self.__waiting_handlers.items()
                    if context.factory_context.name == factory_name
                ]
                with self.__registry_lock:
                    for name in names:
                        del self.__waiting_handlers[name]

            # Clear the bundle context of the factory
            _set_factory_context(factory_class, None)
        finally:
            self.__factories_lock.release()
            self.__instances_lock.release()

        return True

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
        with self.__listeners_lock:
            return add_listener(self.__listeners, listener)

    def remove_listener(self, listener: IPopoEventListener) -> bool:
        """
        Unregister an iPOPO event listener.

        :param listener: The listener to register
        :return: True if the listener has been removed from the registry
        """
        with self.__listeners_lock:
            return remove_listener(self.__listeners, listener)

    def get_instances(self) -> list[tuple[str, str, int]]:
        """
        Retrieves the list of the currently registered component instances

        :return: A list of (name, factory name, state) tuples.
        """
        with self.__registry_lock:
            return sorted(
                (name, stored_instance.factory_name, stored_instance.state)
                for name, stored_instance in self.__instances.items()
            )

    def get_instances_providing(self, specification: str) -> list[dict[str, Any]]:
        """
        Retrieves the component instances whose factory provides the given
        specification, whatever their state: it tells a provider which is not
        valid (e.g. ``ERRONEOUS``) from the absence of any provider.

        :param specification: A service specification name
        :return: A list, sorted by name, of dictionaries with the keys ``name``,
                 ``factory`` and ``state``
        """
        with self.__registry_lock:
            result: list[dict[str, Any]] = []
            for name, stored_instance in sorted(self.__instances.items()):
                factory = self.__factories.get(stored_instance.factory_name)
                provides = (
                    cast(
                        list[tuple[list[str], str | None, bool, bool]] | None,
                        getattr(factory, constants.IPOPO_FACTORY_CONTEXT).get_handler(
                            constants.HANDLER_PROVIDES
                        ),
                    )
                    if factory is not None
                    else None
                )
                if any(specification in specs_controller[0] for specs_controller in provides or ()):
                    result.append(
                        {
                            "name": name,
                            "factory": stored_instance.factory_name,
                            "state": stored_instance.state,
                        }
                    )

            return result

    def get_instance(self, name: str) -> Any:
        """
        Returns the instance of the component with the given name

        :param name: A component name
        :return: The component instance
        :raise KeyError: Unknown instance
        """
        return self.__instances[name].instance

    def get_waiting_components(self) -> list[tuple[str, str, set[str]]]:
        """
        Returns the list of the instances waiting for their handlers

        :return: A list of (name, factory name, missing handlers) tuples
        """
        result = []
        unnamed = []
        with self.__registry_lock:
            # The components waiting for a handler factory being added by another thread are listed as
            # before its arrival until all of them are started
            handlers_ids = set(self._handlers)
            if self.__arriving_handlers:
                thread_id = threading.get_ident()
                handlers_ids.difference_update(
                    handler_id for handler_id, adder in self.__arriving_handlers.items() if adder != thread_id
                )
            for name, (context, _) in self.__waiting_handlers.items():
                # Compute missing handlers
                missing = set(context.factory_context.get_handlers_ids())
                missing.difference_update(handlers_ids)

                if context.factory_context.name is None:
                    unnamed.append(name)
                else:
                    result.append((name, context.factory_context.name, missing))

        # Log out of the leaf lock, which never calls out
        for name in unnamed:
            _logger.warning("Found a component without factory name in waiting list (%s)", name)

        result.sort()
        return result

    def get_instance_properties(self, name: str) -> dict[str, Any]:
        """
        Returns a copy of the properties of the given component instance, with
        their real value: contrary to ``get_instance_details()``, the values
        are not converted to their string representation. The hidden
        properties are not returned.

        :param name: The name of a component instance
        :return: A dictionary: property name -> value
        :raise ValueError: Invalid component name
        """
        if not is_string(name):
            raise ValueError("Component name must be a string")

        with self.__registry_lock:
            try:
                stored_instance = self.__instances[name]
            except KeyError:
                raise ValueError(f"Unknown component: {name}")

        # Lock the component out of the registry lock: a callback holding its own component lock can read
        # the registry. Without waiting for it: a callback holding its own component lock must not wait for
        # a component which waits for that lock. A busy component is read during its change. Written in
        # both readers: a generator based context manager costs about 1 us per call
        lock = stored_instance._lock
        locked = lock.acquire(False)
        try:
            context = stored_instance.context
            if context is None:
                # Component has been killed
                raise ValueError(f"Unknown component: {name}")

            properties = context.properties.copy()
        except Exception:
            if self.__is_current(name, stored_instance):
                raise
            # kill() cleared what was read
            raise ValueError(f"Unknown component: {name}") from None
        finally:
            if locked:
                lock.release()

        if not locked and not self.__is_current(name, stored_instance):
            # Killed meanwhile: it left the registry before kill() takes its lock
            raise ValueError(f"Unknown component: {name}")

        return properties

    def __is_current(self, name: str, stored_instance: StoredInstance) -> bool:
        """
        Checks if the registry still associates the given name to the given component
        """
        with self.__registry_lock:
            return self.__instances.get(name) is stored_instance

    def get_instance_details(self, name: str) -> dict[str, Any]:
        """
        Retrieves a snapshot of the given component instance. A component
        busy in another thread (e.g. running a callback) is not waited for:
        its details are then read during its change, as its own callbacks
        would see them.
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
        * ``hidden_properties``: A dictionary name -> :class:`~pelix.security.Secret` (or ``None``
          when unset) of the properties declared with ``@HiddenProperty``

        :param name: The name of a component instance
        :return: A dictionary of details
        :raise ValueError: Invalid component name
        """
        if not is_string(name):
            raise ValueError("Component name must be a string")

        with self.__registry_lock:
            if name not in self.__instances:
                raise ValueError(f"Unknown component: {name}")

            stored_instance = self.__instances[name]

        # Lock the component out of the registry lock if it is free, as in get_instance_properties()
        lock = stored_instance._lock
        locked = lock.acquire(False)
        try:
            if stored_instance.state == StoredInstance.KILLED:
                # Killed since the registry lookup
                raise ValueError(f"Unknown component: {name}")

            result: dict[str, Any] = {}
            result["name"] = stored_instance.name

            # Factory name
            result["factory"] = stored_instance.factory_name

            # Factory bundle
            result["bundle_id"] = stored_instance.bundle_context.get_bundle().get_bundle_id()

            # Component state
            result["state"] = stored_instance.state

            # Error details
            result["error_trace"] = stored_instance.error_trace
            result["error"] = (
                {
                    "type": f"{type(error).__module__}.{type(error).__qualname__}",
                    "message": str(error),
                }
                if (error := stored_instance.error) is not None
                else None
            )

            # Provided service
            result["services"] = {}
            for handler in cast(
                list[handlers_const.ServiceProviderHandler],
                stored_instance.get_handlers(handlers_const.KIND_SERVICE_PROVIDER),
            ):
                svc_ref = handler.get_service_reference()
                if svc_ref is not None:
                    svc_id = svc_ref.get_property(SERVICE_ID)
                    result["services"][svc_id] = svc_ref

            # Dependencies
            result["dependencies"] = {}
            for dependency in cast(
                list[handlers_const.DependencyHandler],
                stored_instance.get_handlers(handlers_const.KIND_DEPENDENCY),
            ):
                # Dependency
                info = result["dependencies"][dependency.get_field()] = cast(dict[str, Any], {})
                info["handler"] = type(dependency).__name__
                info["valid"] = dependency.is_valid()

                # Requirement
                req = dependency.requirement
                if req is not None:
                    info["specification"] = req.specification
                    info["specifications"] = list(req.specifications)
                    info["match_any"] = req.match_any
                    info["filter"] = str(req.filter) if req.filter else None
                    info["optional"] = req.optional
                    info["aggregate"] = req.aggregate

                # Bindings
                info["bindings"] = dependency.get_bindings()

            # Requirements preventing the validation
            result["unsatisfied"] = [
                {"field": field, **{key: info.get(key) for key in _UNSATISFIED_KEYS}}
                for field, info in result["dependencies"].items()
                if not info["valid"]
            ]

            # Properties
            if stored_instance.context is not None:
                # A copy: a busy component can set a property meanwhile
                properties = stored_instance.context.properties.copy().items()
                result["properties"] = {str(key): str(value) for key, value in properties}
            else:
                result["properties"] = {"ERROR": "No component context found"}

            # Hidden properties, as the secrets the component holds: tools can tell
            # which ones are set without revealing them
            getter = getattr(
                stored_instance.instance,
                f"{constants.IPOPO_HIDDEN_PROPERTY_PREFIX}{constants.IPOPO_GETTER_SUFFIX}",
                None,
            )
            result["hidden_properties"] = (
                {
                    key: getter(stored_instance.instance, key) if getter is not None else None
                    for key in stored_instance.context.factory_context.hidden_properties
                }
                if stored_instance.context is not None
                else {}
            )
        except Exception:
            if self.__is_current(name, stored_instance):
                raise
            # kill() cleared what was read
            raise ValueError(f"Unknown component: {name}") from None
        finally:
            if locked:
                lock.release()

        if not locked and not self.__is_current(name, stored_instance):
            # Killed meanwhile: it left the registry before kill() takes its lock
            raise ValueError(f"Unknown component: {name}")

        return result

    def get_instance_error(self, name: str) -> BaseException | None:
        """
        Returns the exception which made the last validation of the given
        component fail, or None. The exception keeps its traceback alive until
        the next validation attempt or the death of the component.

        :param name: The name of a component instance
        :return: The last validation exception, or None
        :raise ValueError: Invalid component name
        """
        with self.__registry_lock:
            try:
                return self.__instances[name].error
            except KeyError:
                raise ValueError(f"Unknown component: {name}") from None

    def get_factories(self) -> list[str]:
        """
        Retrieves the names of the registered factories

        :return: A list of factories. Can be empty.
        """
        with self.__registry_lock:
            return sorted(self.__factories.keys())

    def get_factory_bundle(self, name: str) -> Bundle:
        """
        Retrieves the Pelix Bundle object that registered the given factory

        :param name: The name of a factory
        :return: The Bundle that registered the given factory
        :raise ValueError: Invalid factory
        """
        with self.__registry_lock:
            try:
                factory = self.__factories[name]
            except KeyError:
                raise ValueError(f"Unknown factory '{name}'")
            else:
                # Bundle Context is stored in the Factory Context
                factory_context = cast(FactoryContext, getattr(factory, constants.IPOPO_FACTORY_CONTEXT))
                assert factory_context.bundle_context is not None
                return factory_context.bundle_context.get_bundle()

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
        with self.__registry_lock:
            try:
                factory = self.__factories[name]
            except KeyError:
                raise ValueError(f"Unknown factory '{name}'")

            context = getattr(factory, constants.IPOPO_FACTORY_CONTEXT)
            assert isinstance(context, FactoryContext)

            result: dict[str, Any] = {}
            # Factory name & bundle
            result["name"] = context.name
            result["bundle"] = (
                context.bundle_context.get_bundle() if context.bundle_context is not None else None
            )

            # Configurable properties
            # Name -> Default value
            result["properties"] = {
                prop_name: context.properties.get(prop_name)
                for prop_name in context.properties_fields.values()
            }

            # Declared default values of the properties declared with
            # @HiddenProperty (never their current, possibly confidential,
            # runtime value)
            result["hidden_properties"] = {
                key: to_secret(value, context.name) for key, value in context.hidden_properties.items()
            }

            # Requirements (list of dictionaries)
            handler_requires = cast(
                dict[str, Requirement] | None, context.get_handler(constants.HANDLER_REQUIRES)
            )
            reqs: list[dict[str, Any]] = []
            if handler_requires is not None:
                for field, requirement in handler_requires.items():
                    reqs.append(
                        {
                            "id": field,
                            "specification": requirement.specification,
                            "specifications": list(requirement.specifications),
                            "match_any": requirement.match_any,
                            "aggregate": requirement.aggregate,
                            "optional": requirement.optional,
                            "filter": requirement.original_filter,
                        }
                    )
            result["requirements"] = reqs

            # Provided services (list of list of specifications)
            handler_provides = cast(
                list[tuple[list[str], str | None, bool, bool]] | None,
                context.get_handler(constants.HANDLER_PROVIDES),
            )
            if handler_provides is not None:
                result["services"] = [specs_controller[0] for specs_controller in handler_provides]
            else:
                result["services"] = []

            # Other handlers
            handlers = set(context.get_handlers_ids())
            handlers.difference_update(
                (
                    constants.HANDLER_PROPERTY,
                    constants.HANDLER_PROVIDES,
                    constants.HANDLER_REQUIRES,
                )
            )
            result["handlers"] = {
                handler: copy.deepcopy(context.get_handler(handler)) for handler in handlers
            }

            return result


# ------------------------------------------------------------------------------


@BundleActivator
class IPopoActivator(ActivatorProto):
    """
    The iPOPO bundle activator for Pelix
    """

    def __init__(self) -> None:
        """
        Sets up the activator
        """
        self._registration: ServiceRegistration[_IPopoService] | None = None
        self._service: _IPopoService | None = None
        self._bundles: list[Bundle] = []

    def start(self, context: BundleContext) -> None:
        """
        The bundle has started

        :param context: The bundle context
        """
        # Automatically install handlers bundles
        for handler in BUILTIN_HANDLERS:
            try:
                bundle = context.install_bundle(handler)
                bundle.start()
                self._bundles.append(bundle)
            except BundleException as ex:
                _logger.error("Error installing handler %s: %s", handler, ex)

        # Register the iPOPO service
        self._service = _IPopoService(context)
        self._registration = context.register_service(constants.SERVICE_IPOPO, self._service, {})

        # Register as a bundle listener
        context.add_bundle_listener(self._service)

        # Register the service as a framework stop listener
        context.add_framework_stop_listener(self._service)

        # Service enters in "run" mode
        self._service.running = True

        # Get all factories
        for bundle in context.get_bundles():
            if bundle.get_state() == Bundle.ACTIVE:
                # Bundle is active, register its factories
                self._service._register_bundle_factories(bundle)

    def stop(self, context: BundleContext) -> None:
        """
        The bundle has stopped

        :param context: The bundle context
        """
        if self._service is not None:
            # The service is not in the "run" mode anymore
            self._service._stop()

            # Unregister the listener
            context.remove_bundle_listener(self._service)

            # Unregister the framework stop listener
            context.remove_framework_stop_listener(self._service)

        if self._registration is not None:
            # Unregister the iPOPO service
            self._registration.unregister()

        if self._service is not None:
            # Clean up the service
            self._service._unregister_all_factories()

        # Remove handler bundles
        for bundle in self._bundles:
            bundle.uninstall()
        del self._bundles[:]

        # Clean up references
        self._registration = None
        self._service = None
