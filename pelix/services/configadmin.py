#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
ConfigurationAdmin implementation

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
import fnmatch
import json
import logging
import os
import stat
import threading
import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Protocol, cast

import pelix.constants
import pelix.threadpool
from pelix import ldapfilter, services
from pelix.ipopo.decorators import (
    BindField,
    ComponentFactory,
    Instantiate,
    Invalidate,
    Property,
    Provides,
    Requires,
    UnbindField,
    Validate,
)
from pelix.security import DEFAULT_SECRET_KEYS, PROP_SECRET_KEYS, Secret

if TYPE_CHECKING:
    from pelix.framework import BundleContext
    from pelix.internals.registry import ServiceReference

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "PID_FORBIDDEN_CHARACTERS",
    "SERVICE_CONFIGADMIN_DIRECTORY",
    "SERVICE_CONFIGURATION_ADMIN_PRIVATE",
    "Configuration",
    "ConfigurationDirectory",
    "IConfigurationAdminDirectory",
    "JsonPersistence",
    "MemoryPersistence",
]

# ------------------------------------------------------------------------------

_logger = logging.getLogger(__name__)

# Maximum time (in seconds) a thread waits for another one to give a service
# the configuration it has updated or deleted
NOTIFICATION_WAIT = 1.0

SERVICE_CONFIGADMIN_DIRECTORY = "pelix.services.configadmin.directory"
""" Configurations directory service specification """

SERVICE_CONFIGURATION_ADMIN_PRIVATE = "pelix.services.configadmin.private"
"""
Private version of ConfigAdmin, to handle loop-requirements ("that will do")
"""

_SHARED_MODE_BITS = 0o077
""" Permission bits giving access to a group or to the other users """

# Key of the JSON object which stores a secret in a configuration file
_JSON_SECRET = "$secret"

PID_FORBIDDEN_CHARACTERS = ("/", "\\", "\0")
"""
Characters a PID can't contain when it is used as a file name.

Both separators are rejected on every platform, so that a configuration folder
can be shared between systems.
"""


@pelix.constants.Specification(SERVICE_CONFIGADMIN_DIRECTORY)
class IConfigurationAdminDirectory(Protocol):
    """
    Specification of a configuration admin directory service
    """

    def list_configurations(
        self, ldap_filter: None | str | ldapfilter.LdapFilterOrCriteria = None
    ) -> Iterable[services.Configuration]:
        """
        Lists known configuration
        """
        ...

    def get_configuration(self, pid: str) -> services.Configuration:
        """
        Returns an existing configuration
        """
        ...

    def get_factory_configurations(self, factory_pid: str) -> Iterable[services.Configuration] | None:
        """
        List available configurations for the given factory
        """
        ...

    def add(
        self,
        pid: str,
        properties: dict[str, Any] | None,
        persistence: services.IConfigurationAdminPersistence,
        factory_pid: str | None = None,
    ) -> services.Configuration:
        """
        Add a configuration to the directory
        """
        ...

    def update(self, pid: str, properties: dict[str, Any]) -> None:
        """
        Update a configuration
        """
        ...

    def delete(self, pid: str) -> None:
        """
        Deletes the given configuration
        """
        ...

    def delete_configuration(self, configuration: services.Configuration) -> None:
        """
        Forgets the given configuration object, only if it is still the one
        known for its PID
        """
        ...


# ------------------------------------------------------------------------------


class Configuration(services.Configuration):
    """
    Configuration object
    """

    def __init__(
        self,
        pid: str,
        properties: dict[str, Any] | None,
        config_admin: services.IConfigurationAdmin,
        persistence: services.IConfigurationAdminPersistence,
        factory_pid: str | None = None,
    ) -> None:
        """
        :param pid: The configuration PID
        :param properties: The initial properties of the configuration
        :param config_admin: The parent ConfigurationAdmin service
        :param persistence: The configuration persistence handler
        :param factory_pid: An optional factory PID
        """
        # Configuration PID
        self.__pid = pid

        # Factory PID
        self.__factory_pid = factory_pid

        # Properties
        self.__properties: dict[str, Any] | None = None
        self.__lock = threading.RLock()

        # Associated services
        self.__config_admin = config_admin
        self.__persistence = persistence

        # Configuration state
        self.__updated: bool = False
        self.__deleted: bool = False
        self.__change_count = 0

        # Set once the persistence holds a file of this configuration: a new
        # configuration has none, even if a deleted one had the same PID
        self.__stored = persistence.exists(pid)

        # Tells this object from another one which took the same PID later
        self.__id = str(uuid.uuid4())

        # A configuration loaded from the persistence gets its location back
        self.__location: str | None = (properties or {}).get(services.CONFIG_PROP_BUNDLE_LOCATION)

        # Update using given properties, if any
        self.__properties_update(properties)

    def __str__(self) -> str:
        """
        String representation
        """
        if self.__factory_pid:
            kind = f"FactoryConfiguration({self.__factory_pid}, "
        else:
            kind = "Configuration("

        return f"{kind}pid={self.__pid}, updated={self.__updated}, deleted={self.__deleted})"

    def get_bundle_location(self) -> str | None:
        """
        Get the bundle location.
        Returns the bundle location to which this configuration is bound,
        or None if it is not yet bound to a bundle location.

        :return: The location associated to the configuration
        """
        return self.__location

    def set_bundle_location(self, location: str | None) -> None:
        """
        Bind this Configuration object to the specified bundle location.
        If the location parameter is None then the Configuration object
        will not be bound to a location.
        It will be set to the bundle's location before the first time a
        Managed Service/Managed Service Factory receives this Configuration
        object via the updated method and before any plugins are called.
        The bundle location will be set persistently.
        The listeners are notified with a CM_LOCATION_CHANGED event.

        :param location: A bundle location
        """
        with self.__lock:
            if self.__deleted or location == self.__location:
                return

            self.__location = location
            self.__change_count += 1
            if self.__properties is not None:
                # Persist it with the other properties, which are already stored
                if location:
                    self.__properties[services.CONFIG_PROP_BUNDLE_LOCATION] = location
                else:
                    self.__properties.pop(services.CONFIG_PROP_BUNDLE_LOCATION, None)

                self.__persistence.store(self.__pid, self.__properties)
                self.__stored = True

        cast(ConfigurationAdmin, self.__config_admin)._send_event(services.CM_LOCATION_CHANGED, self)

    def get_change_count(self) -> int:
        """
        Returns the number of changes of this configuration since it has been
        created or loaded

        :return: The change count
        """
        return self.__change_count

    def get_id(self) -> str:
        """
        Returns the identifier of this configuration object, which is not
        persisted

        :return: A UUID string
        """
        return self.__id

    def get_factory_pid(self) -> str | None:
        """
        For a factory configuration returns the PID of the corresponding
        Managed Service Factory, else returns None.

        :return: The factory PID or None
        """
        return self.__factory_pid

    def get_pid(self) -> str:
        """
        Returns the PID of this configuration

        :return: The configuration PID
        """
        return self.__pid

    def get_properties(self) -> dict[str, Any] | None:
        """
        Return the properties of this Configuration object.
        The Dictionary object returned is a private copy for the caller and may
        be changed without influencing the stored configuration.

        If called just after the configuration is created and before update has
        been called, this method returns None.

        :return: A private copy of the properties for the caller or null.
                 These properties must not contain the "service.bundleLocation"
                 property. The value of this property may be obtained from the
                 get_bundle_location() method. The values of the keys matching
                 the ``pelix.security.secret_keys`` framework property are
                 :class:`~pelix.security.Secret` objects, whoever the caller is.
        """
        with self.__lock:
            if self.__deleted:
                raise ValueError(f"{self.__pid} has been deleted")
            elif not self.__updated:
                # Fresh configuration
                return None

            if self.__properties is None:
                # No properties set
                return None

            # Filter a copy of the properties
            props = self.__properties.copy()

            try:
                del props[services.CONFIG_PROP_BUNDLE_LOCATION]
            except KeyError:
                # Ignore
                pass

            return props

    def is_valid(self) -> bool:
        """
        Checks if this configuration has been updated at least once and has not
        been deleted.

        :return: True if the configuration has properties and has not been deleted
        """
        return self.__updated and not self.__deleted

    def is_deleted(self) -> bool:
        """
        Checks if this configuration has been deleted

        :return: True if the deletion of this configuration has been started
        """
        return self.__deleted

    def __properties_update(self, properties: dict[str, Any] | None) -> bool:
        """
        Internal update of configuration properties. Does not notifies the
        ConfigurationAdmin of this modification.

        :param properties: the new set of properties for this configuration
        :return: True if the properties have been updated, else False
        """
        if not properties:
            # Nothing to do
            return False

        with self.__lock:
            # Make a copy of the properties
            properties = properties.copy()

            # Non-text values can't be secrets: an int under a matching key is kept as is
            patterns = getattr(self.__config_admin, "secret_keys", DEFAULT_SECRET_KEYS)
            for key, value in properties.items():
                if isinstance(value, (str, bytes)) and any(
                    fnmatch.fnmatchcase(key.lower(), pattern) for pattern in patterns
                ):
                    properties[key] = Secret(value, self.__pid)

            # Override properties
            properties[services.CONFIG_PROP_PID] = self.__pid

            # Only set_bundle_location() can change the location
            properties.pop(services.CONFIG_PROP_BUNDLE_LOCATION, None)
            if self.__location:
                properties[services.CONFIG_PROP_BUNDLE_LOCATION] = self.__location

            if self.__factory_pid:
                properties[services.CONFIG_PROP_FACTORY_PID] = self.__factory_pid

            # See if new properties are different
            if properties == self.__properties:
                return False

            # Store the copy (before storing data)
            self.__properties = properties
            self.__updated = True
            self.__change_count += 1

            # Store the data
            # it will cause FileInstall to update this configuration again, but
            # this will ignored because self.__properties has already been
            # saved
            if self.__persistence is not None:
                self.__persistence.store(self.__pid, properties)
                self.__stored = True
            return True

    def reload(self) -> None:
        """
        Reloads the configuration file using the persistence service

        :raise IOError: File not found/readable
        :raise ValueError: Invalid file content
        """
        if self.__persistence is not None:
            self.update(self.__persistence.load(self.__pid))

    def update(self, properties: dict[str, Any] | None = None) -> None:
        """
        Update the properties of this Configuration object.
        Stores the properties in persistent storage after adding or overwriting
        the following properties:

        * "service.pid" : is set to be the PID of this configuration.
        * "service.factoryPid" : if this is a factory configuration it is set
          to the factory PID else it is not set.

        These system properties are all of type String.

        If the corresponding Managed Service/Managed Service Factory is
        registered, its updated method is called synchronously, from the
        calling thread (unlike the spec's asynchronous delivery: this avoids
        deadlocks when the caller already holds a lock the handler needs).
        If another thread is notifying that service, that thread gives it the
        new properties once its current notification is over: this method
        waits for it at most NOTIFICATION_WAIT seconds, then returns anyway, as
        waiting longer could deadlock.
        Else, this callback is delayed until aforementioned registration
        occurs.

        Unlike the Configuration Admin Service spec (104.4), nothing happens if
        the properties are the same as the current ones: no notification and
        no event (File Install would loop on its own writes otherwise).
        Calling it without properties does nothing either.

        The IConfigurationListener services are notified with a CM_UPDATED
        event once the managed services have been.

        :param properties: the new set of properties for this configuration
        :raise IOError: Error storing the configuration
        """
        self.update_if_different(properties or {})

    def update_if_different(self, properties: dict[str, Any]) -> bool:
        """
        Same as update(), returning whether the configuration has changed

        :param properties: the new set of properties for this configuration
        :return: True if the configuration has been updated
        :raise IOError: Error storing the configuration
        """
        with self.__lock:
            if self.__deleted:
                # The configuration has been deleted while the caller was
                # working on it: don't store its properties again
                return False

            # Update properties
            changed = self.__properties_update(properties)

        # Notify outside of the lock: it is synchronous and the callback can
        # call back into this or another Configuration object
        if changed:
            try:
                cast(ConfigurationAdmin, self.__config_admin)._update(self)
            except ValueError:
                # Deleted concurrently while we were about to notify:
                # nothing left to update
                pass

        return changed

    def delete(self, directory_updated: bool = False, file_removed: bool = False) -> None:
        """
        Delete this configuration

        :param directory_updated: If True, tell ConfigurationAdmin to not
        recall the directory of this deletion (internal use only)
        :param file_removed: If True, delete this configuration only if its
        stored file is missing (internal use only)
        """
        with self.__lock:
            if self.__deleted:
                # Nothing to do
                return

            if file_removed and (not self.__stored or self.__persistence.exists(self.__pid)):
                # The removed file isn't the one of this configuration: it has
                # never been stored or it has been stored again since. Checked
                # under the lock to wait for a running store()
                return

            updated = self.__updated
            pid = self.__pid

            error: Exception | None = None
            try:
                # Remove the file while still holding the lock and before
                # flagging this configuration as deleted: as long as the file
                # is there, a lookup must find this object, else it would
                # reload the file and give back a duplicate configuration
                self.__persistence.delete(pid)
            except Exception as ex:  # noqa: BLE001
                # The deletion goes on: the notification and the clean up below
                # must happen anyway, else the services would keep working with
                # a deleted configuration. The error is given back to the
                # caller once everything else is done
                error = ex

            # Update status: this configuration is now hidden from its users
            # and its PID can be taken by a new one
            self.__deleted = True

        # Notify ConfigurationAdmin outside of the lock: notification is
        # synchronous and services only if the configuration had been
        # updated before; the callback can call back into this or another
        # Configuration object
        cast(ConfigurationAdmin, self.__config_admin)._delete(self, updated, directory_updated)

        with self.__lock:
            # Clean up
            if self.__properties:
                self.__properties.clear()

            self.__pid = ""

        if error is not None:
            # Tell the caller that the persisted configuration is still there
            raise error

    def matches(self, ldap_filter: ldapfilter.LdapFilterOrCriteria | None) -> bool:
        """
        Tests if this configuration matches the given filter.

        :param ldap_filter: A parsed LDAP filter object
        :return: True if the properties of this configuration matches the filter
        """
        if not self.is_valid():
            # Do not test invalid configurations
            return False

        return ldap_filter is None or ldap_filter.matches(self.__properties or {})


# ------------------------------------------------------------------------------


@ComponentFactory()
@Provides(IConfigurationAdminDirectory)
@Requires("_admin", SERVICE_CONFIGURATION_ADMIN_PRIVATE)
@Instantiate("pelix-services-configuration-directory")
class ConfigurationDirectory(IConfigurationAdminDirectory):
    """
    A configuration directory
    """

    _admin: services.IConfigurationAdmin

    def __init__(self) -> None:
        """
        Sets up members
        """
        # PID -> services.Configuration
        self.__configurations: dict[str, Configuration] = {}

        # Factory PIDs -> set(Configuration)
        self.__factories: dict[str, set[Configuration]] = {}

        # Lock
        self.__lock = threading.Lock()

    def exists(self, pid: str) -> bool:
        """
        Checks if the given PID exists in the directory

        :param pid: A configuration PID
        :return: True if the PID already exists
        """
        with self.__lock:
            return pid in self.__configurations or pid in self.__factories

    def get_configuration(self, pid: str) -> services.Configuration:
        """
        Retrieves the configuration with the given PID

        :param pid: PID of the configuration
        :return: The configuration with the given PID
        :raise KeyError: Unknown or deleted PID
        """
        return self.__get_alive(pid)

    def __get_alive(self, pid: str) -> Configuration:
        """
        Retrieves the configuration with the given PID, ignoring the ones which
        are being deleted: their PID is still reserved, as their file is being
        removed, but they are already gone for their users

        :param pid: PID of the configuration
        :return: The configuration with the given PID
        :raise KeyError: Unknown or deleted PID
        """
        configuration = self.__configurations[pid]
        if configuration.is_deleted():
            raise KeyError(f"Deleted configuration: {pid}")

        return configuration

    def get_factory_configurations(self, factory_pid: str) -> set[Configuration]:
        """
        Retrieves the configurations with the given factory PID

        :param factory_pid: A factory PID
        :return: The set of matching configuration
        """
        with self.__lock:
            return set(self.__factories.get(factory_pid, []))

    def list_configurations(
        self, ldap_filter: None | str | ldapfilter.LdapFilterOrCriteria = None
    ) -> Iterable[services.Configuration]:
        """
        Returns the list of stored configurations

        :param ldap_filter: Optional LDAP filter
        :return: The set of matching configurations
        :raise ValueError: Invalid LDAP filter
        """
        # Iterate over a snapshot: add() and delete() can change the dictionary
        # from another thread. Filter outside the lock, as each configuration
        # takes its own lock to read its properties
        with self.__lock:
            configurations = list(self.__configurations.values())

        if not ldap_filter:
            # matches() already ignores the deleted configurations
            return {config for config in configurations if not config.is_deleted()}

        # Using an LDAP filter
        parsed_filter = ldapfilter.get_ldap_filter(ldap_filter)
        return {config for config in configurations if config.matches(parsed_filter)}

    def add(
        self,
        pid: str,
        properties: dict[str, Any] | None,
        persistence: services.IConfigurationAdminPersistence,
        factory_pid: str | None = None,
    ) -> services.Configuration:
        """
        Creates a new configuration bean

        :param pid: PID of the configuration
        :param properties: Initial properties (can be None)
        :param persistence: Persistence service associated to the configuration
        :param factory_pid: Set if the configuration is a factory (not used)
        :return: The new configuration bean
        :raise KeyError: PID already used
        :raise ValueError: Invalid PID or persistence
        """
        with self.__lock:
            known = self.__configurations.get(pid)
            if known is not None and not known.is_deleted():
                raise KeyError(f"Already known configuration: {pid}")
            elif not pid:
                raise ValueError("Configuration with an empty PID")
            elif pid in self.__factories:
                raise KeyError(f"PID already used as a factory PID: {pid}")
            elif persistence is None:
                raise ValueError(f"No persistence service associated to {pid}")

            # Make the configuration bean
            configuration = Configuration(pid, properties, self._admin, persistence, factory_pid)

            # Store the factory according to the PID
            self.__configurations[pid] = configuration

            # Store the factory PID too
            if factory_pid is not None:
                self.__factories.setdefault(factory_pid, set()).add(configuration)

            return configuration

    def update(self, pid: str, properties: dict[str, Any] | None) -> None:
        """
        Updates the properties of an existing configuration

        :param pid: PID of a configuration
        :param properties: New properties (replace old dictionary)
        :raise KeyError: Unknown configuration
        :raise IOError: Error writing down the configuration
        """
        with self.__lock:
            # Look for the configuration (raises KeyError if unknown)
            configuration = self.__get_alive(pid)

        # Update outside of the lock: the managed services are notified in this
        # thread and can call back into the directory, which uses a
        # non-reentrant lock
        configuration.update(properties)

    def delete(self, pid: str) -> None:
        """
        Deletes the configuration with the given PID

        :param pid: PID of a configuration
        :raise KeyError: Unknown configuration
        :raise IOError: Error deleting the configuration file
        """
        with self.__lock:
            # Look up the configuration (raises KeyError if unknown); do not
            # remove it from the dictionary yet. A configuration which is
            # already being deleted must be found here: this method is called
            # back by Configuration.delete() itself
            config = self.__configurations[pid]

        try:
            # Delete the configuration object outside of the lock (see
            # update()): notification is synchronous and can call back into the
            # directory
            config.delete(True)
        finally:
            # Clean up even if the persistence service failed to remove the
            # stored configuration: the configuration object is deleted anyway
            with self.__lock:
                self.__forget(pid, config)

    def delete_configuration(self, configuration: services.Configuration) -> None:
        """
        Forgets the given configuration, which is being deleted. A new
        configuration which took its PID meanwhile is kept

        :param configuration: The configuration being deleted, with its PID
        """
        with self.__lock:
            self.__forget(configuration.get_pid(), configuration)

    def __forget(self, pid: str, config: services.Configuration) -> None:
        """
        Removes the given configuration from the directory, with the lock held

        :param pid: PID of the configuration (cleared at the end of its deletion)
        :param config: The configuration being deleted
        """
        # Now that teardown (including the persisted file removal) is
        # complete, forget about this configuration. Removing it
        # earlier would let a lookup treat the PID as "unknown to the
        # directory but still persisted" and recreate a duplicate
        # configuration. A new configuration can have taken this PID in
        # the meantime: it must be kept
        if self.__configurations.get(pid) is config:
            del self.__configurations[pid]

        # Remove from the factory PIDs set
        factory_pid = config.get_factory_pid()
        if factory_pid:
            try:
                factory_configs = self.__factories[factory_pid]
                factory_configs.discard(cast(Configuration, config))
                if not factory_configs:
                    del self.__factories[factory_pid]
            except KeyError:
                # Wasn't a known factory configuration
                _logger.warning("Trying to delete configuration from unknown factory %s", factory_pid)


# ------------------------------------------------------------------------------


class _Deliveries:
    """
    Notifications to be given to a managed service (factory)
    """

    __slots__ = ("busy", "current", "owner", "pending")

    def __init__(self) -> None:
        # True while a thread is notifying the service
        self.busy = False

        # Identifier of the thread notifying the service
        self.owner: int | None = None

        # PID of the configuration being given to the service
        self.current: str | None = None

        # PID -> (latest configuration, deletion requested)
        self.pending: dict[str, tuple[services.Configuration, bool]] = {}


@ComponentFactory()
@Provides(services.IConfigurationAdmin, controller="_controller")
@Provides(SERVICE_CONFIGURATION_ADMIN_PRIVATE)
@Requires("_directory", IConfigurationAdminDirectory, optional=True)
@Requires(
    "_persistences",
    services.IConfigurationAdminPersistence,
    aggregate=True,
    optional=True,
)
@Requires(
    "_managed",
    services.IManagedService,
    aggregate=True,
    optional=True,
)
@Requires(
    "_managed_factories",
    services.IManagedServiceFactory,
    aggregate=True,
    optional=True,
)
@Requires(
    "_listeners",
    services.IConfigurationListener,
    aggregate=True,
    optional=True,
)
@Instantiate("pelix-services-configuration-admin")
class ConfigurationAdmin(services.IConfigurationAdmin):
    """
    ConfigurationAdmin basic implementation
    """

    # Configurations directory
    _directory: IConfigurationAdminDirectory

    # Persistence providers
    _persistences: list[services.IConfigurationAdminPersistence]

    # Managed services
    _managed: list[services.IManagedService]

    # Managed services factories
    _managed_factories: list[services.IManagedServiceFactory]

    # Configuration events listeners
    _listeners: list[services.IConfigurationListener]

    def __init__(self) -> None:
        # Service controller
        self._controller = False

        # Patterns of the keys whose values are secrets, read by the configurations
        self.secret_keys: tuple[str, ...] = DEFAULT_SECRET_KEYS

        # Service reference -> Managed Service
        self._managed_refs: dict[ServiceReference[services.IManagedService], services.IManagedService] = {}
        self._factories_refs: dict[
            ServiceReference[services.IManagedServiceFactory], services.IManagedServiceFactory
        ] = {}

        # Some safety
        self.__lock = threading.RLock()

        # Update thread pool
        self._pool: pelix.threadpool.ThreadPool | None = None

        # Validation flag
        self.__validated: bool = False

        # (id(service), PID) -> last properties given to the service
        self.__delivered: dict[tuple[int, str], dict[str, Any] | None] = {}

        # id(service) -> notifications to be given to that service
        self.__deliveries: dict[int, _Deliveries] = {}

        # Signals the progress of the notifications
        self.__delivery_progress = threading.Condition(self.__lock)

    def __set_up(self) -> None:
        """
        Set up the configuration administration service.
        To be called only when the component has been validated and the service
        controller is set to True.
        """
        # Get existing PIDs
        pids: set[str] = set()
        for persistence in self._persistences:
            pids.update(persistence.get_pids())

        # Notify services from the pool: this method is called by iPOPO
        # callbacks, holding the lock of this component. A managed service
        # changing its service properties in updated() makes iPOPO notify this
        # component, which would wait for that lock while another thread could
        # be waiting for the lock of that service (issue #114)
        assert self._pool is not None
        self._pool.enqueue(self.__notify_pids, pids)

    @Validate
    def _validate(self, context: "BundleContext") -> None:
        """
        Component validated
        """
        patterns = context.get_property(PROP_SECRET_KEYS)
        if patterns is not None:
            if isinstance(patterns, str):
                patterns = patterns.split(",")
            self.secret_keys = tuple(pattern.strip().lower() for pattern in patterns if pattern.strip())

        with self.__lock:
            # Create the notification pool. A single thread keeps the
            # notifications ordered: with more, a managed service could be
            # given two configurations at the same time, and keep the oldest.
            # The trade-off is that a slow updated() delays the notifications
            # of the other services. No task waits for another one, so this
            # single thread can't deadlock by itself
            self._pool = pelix.threadpool.ThreadPool(1, logname="ConfigAdmin")
            self._pool.start()

            # Validation flag
            self.__validated = True
            set_up = self._controller

        # If the controller is on, set up the main service
        if set_up:
            self.__set_up()

    @Invalidate
    def _invalidate(self, _: "BundleContext") -> None:
        """
        Component invalidated
        """
        with self.__lock:
            # Validation flag
            self.__validated = False
            pool, self._pool = self._pool, None

            # Give the configurations again after a new validation
            self.__delivered.clear()

        if pool is not None:
            # Don't wait for the pool here: a notification being delivered can
            # wait for the iPOPO lock of this component, held while invalidating
            threading.Thread(target=pool.stop, name="ConfigAdmin-stop", daemon=True).start()

    @BindField("_directory")
    def _bind_directory(
        self,
        field: str,
        svc: IConfigurationAdminDirectory,
        svc_ref: "ServiceReference[IConfigurationAdminDirectory]",
    ) -> None:
        """
        The configurations directory has been bound
        """
        # Provide the ConfigurationAdmin service, if a controller is there
        self._controller = bool(self._persistences)
        if self.__validated and self._controller:
            # Set up the service
            self.__set_up()

    @BindField("_persistences")
    def _bind_persistence(
        self,
        field: str,
        svc: services.IConfigurationAdminPersistence,
        svc_ref: "ServiceReference[services.IConfigurationAdminPersistence]",
    ) -> None:
        """
        A persistence came in
        """
        self._controller = self._directory is not None
        if self.__validated and self._controller:
            # Set up the service
            self.__set_up()

    @UnbindField("_persistences")
    @UnbindField("_directory")
    def _unbind_directory(self, field: str, svc: Any, svc_ref: "ServiceReference[Any]") -> None:
        """
        The configurations directory has gone
        """
        # Remove the ConfigurationAdmin service
        self._controller = False

    @BindField("_managed")
    def _bind_managed(
        self, field: str, svc: services.IManagedService, svc_ref: "ServiceReference[services.IManagedService]"
    ) -> None:
        """
        A managed service has been bound
        """
        with self.__lock:
            # Store the service reference
            self._managed_refs[svc_ref] = svc

            if self.__validated and self._controller:
                # Update with the associated configuration, if active
                pid = svc_ref.get_property(pelix.constants.SERVICE_PID)
                try:
                    self.__notify_single(pid, svc)
                except KeyError as ex:
                    _logger.error("Error configuring a service: %s", ex)

    @UnbindField("_managed")
    def _unbind_managed(
        self, field: str, svc: services.IManagedService, svc_ref: "ServiceReference[services.IManagedService]"
    ) -> None:
        """
        A managed service has gone
        """
        with self.__lock:
            # Forget the reference
            del self._managed_refs[svc_ref]
            self.__forget_delivered(svc)

    @BindField("_managed_factories")
    def _bind_managed_factory(
        self,
        field: str,
        svc: services.IManagedServiceFactory,
        svc_ref: "ServiceReference[services.IManagedServiceFactory]",
    ) -> None:
        """
        A managed service factory has been bound
        """
        with self.__lock:
            # Store the reference
            self._factories_refs[svc_ref] = svc

            if self.__validated and self._controller:
                # Update with associated configurations
                factory_pid = svc_ref.get_property(pelix.constants.SERVICE_PID)
                self.__notify_factory(factory_pid, svc)

    @UnbindField("_managed_factories")
    def _unbind_managed_factories(
        self,
        field: str,
        svc: services.IManagedServiceFactory,
        svc_ref: "ServiceReference[services.IManagedServiceFactory]",
    ) -> None:
        """
        A managed service has gone
        """
        with self.__lock:
            # Forget the reference
            del self._factories_refs[svc_ref]
            self.__forget_delivered(svc)

    def __notify_pids(self, pids: Iterable[str]) -> None:
        """
        Updates the managed services for the given PIDs.

        :param pids: List of PIDs of configurations to load & update
        """
        for pid in pids:
            if not (self.__validated and self._controller):
                # Invalidated or lost the directory while notifying
                return

            try:
                # Load the configuration
                config = self.get_configuration(pid)
                if config.is_valid():
                    # Notify corresponding service
                    # Nobody waits for the pool
                    self._update(config, wait=False)
            except (OSError, ValueError) as ex:
                _logger.error("Error loading configuration %s: %s", pid, ex)

    def __get_matching_factories(self, factory_pid: str) -> list[services.IManagedServiceFactory]:
        """
        Returns the list of managed service factories that matches the given
        factory PID

        :param factory_pid: A managed service factory PID
        :return: The list of matching factories
        """
        # Best ranked first, as in the spec
        return [
            svc
            for svc_ref, svc in sorted(self._factories_refs.items(), key=lambda item: item[0])
            if svc_ref.get_property(pelix.constants.SERVICE_PID) == factory_pid
        ]

    def __get_matching_services(self, pid: str) -> list[services.IManagedService]:
        """
        Returns the list of managed services that matches the given PID

        :param pid: A configuration PID
        :return: The list of services matching the PID
        """
        # Make the list of managed services
        return [
            svc
            for svc_ref, svc in sorted(self._managed_refs.items(), key=lambda item: item[0])
            if svc_ref.get_property(pelix.constants.SERVICE_PID) == pid
        ]

    def __notify_single(self, pid: str, svc: services.IManagedService) -> None:
        """
        Adds a call to the updated() method of the given managed service in the
        pool, if a valid configuration has been found for it.

        :param pid: Service Persistent ID
        :param svc: Managed service
        """
        # Look for the configuration when notifying, not now: a configuration
        # update in between would be overridden by stale properties
        assert self._pool is not None
        self._pool.enqueue(self.__deliver_single, pid, svc)

    def __deliver_single(self, pid: str, svc: services.IManagedService) -> None:
        """
        Calls the updated() method of the given managed service, if a valid
        configuration has been found for it. Called from the pool.

        :param pid: Service Persistent ID
        :param svc: Managed service
        """
        with self.__lock:
            if not (self.__validated and self._controller) or svc not in self._managed_refs.values():
                # Not active anymore or service gone before being notified
                return

        try:
            # Don't use get_configuration(): it would create an empty
            # configuration for a service which has never been configured
            configuration = self.__find_configuration(pid)
        except (OSError, ValueError) as ex:
            _logger.error("Error loading configuration %s: %s", pid, ex)
            return

        if configuration is not None:
            self.__deliver(svc, pid, configuration, wait=False)

    def __notify_factory(self, factory_pid: str, svc: services.IManagedServiceFactory) -> None:
        """
        Adds a call to the updated() method of the given managed service
        factory in the pool, if valid configurations have been found for it.

        :param factory_pid: Factory Persistent ID
        :param svc: Managed service factory
        """
        # Look for the configurations when notifying (see __notify_single())
        assert self._pool is not None
        self._pool.enqueue(self.__deliver_factory, factory_pid, svc)

    def __deliver_factory(self, factory_pid: str, svc: services.IManagedServiceFactory) -> None:
        """
        Calls the updated() method of the given managed service factory for
        each of its valid configurations. Called from the pool.

        :param factory_pid: Factory Persistent ID
        :param svc: Managed service factory
        """
        with self.__lock:
            if not (self.__validated and self._controller) or svc not in self._factories_refs.values():
                # Not active anymore or service gone before being notified
                return

        configurations = self._directory.get_factory_configurations(factory_pid)
        if configurations:
            for configuration in configurations:
                if configuration.is_valid():
                    self.__deliver(svc, configuration.get_pid(), configuration, factory=True, wait=False)

    def __must_deliver(self, svc: Any, pid: str, properties: dict[str, Any] | None) -> bool:
        """
        Checks if the given properties have not been given yet to a service,
        and stores them as the last ones given to it.

        A service can be notified both from the pool and from the thread
        updating a configuration: it must not get the same properties twice
        (the "restart" update policy of iPOPO would restart the component).

        :param svc: A managed service or managed service factory
        :param pid: PID of the configuration
        :param properties: Properties about to be given
        :return: True if the service must be notified
        """
        key = (id(svc), pid)
        with self.__lock:
            if key in self.__delivered and self.__delivered[key] == properties:
                return False

            self.__delivered[key] = properties
            return True

    def __forget_delivered(self, svc: Any) -> None:
        """
        Forgets about the properties given to a service which is gone

        :param svc: A managed service or managed service factory
        """
        svc_id = id(svc)
        with self.__lock:
            for key in [key for key in self.__delivered if key[0] == svc_id]:
                del self.__delivered[key]

            # The ID can be reused by another object. If a thread is notifying
            # the service, it does this clean up once done
            deliveries = self.__deliveries.get(svc_id)
            if deliveries is not None and not deliveries.busy:
                del self.__deliveries[svc_id]

    def __current_properties(
        self, pid: str, configuration: services.Configuration
    ) -> tuple[bool, dict[str, Any] | None]:
        """
        Reads the latest state of a configuration, to be called just before
        giving it to a service

        :param pid: PID of the configuration
        :param configuration: The configuration
        :return: A (valid, properties) tuple, valid being False if the
                 configuration has been deleted or never updated
        """
        try:
            if cast(Configuration, configuration).is_deleted():
                # Another configuration can have taken this PID in the meantime
                configuration = self._directory.get_configuration(pid)

            if configuration.is_valid():
                return True, configuration.get_properties()
        except (KeyError, ValueError):
            # Deleted without replacement, or while reading it
            pass

        return False, None

    def __deliver(
        self,
        svc: Any,
        pid: str,
        configuration: services.Configuration,
        deleting: bool = False,
        factory: bool = False,
        wait: bool = True,
    ) -> None:
        """
        Notifies a managed service (factory) of the latest state of a
        configuration.

        A service is never notified by two threads at the same time: if
        another thread is notifying it, that thread is given this request,
        which it handles before returning. This method waits for it at most
        NOTIFICATION_WAIT seconds: waiting longer could deadlock, as the caller
        can hold a lock the service needs, e.g. the iPOPO instances lock held
        while validating a component. If the current thread is the one
        notifying the service, it returns immediately and the request is
        handled once the current notification is over.

        :param svc: The managed service (factory) to notify
        :param pid: PID of the configuration
        :param configuration: The updated or deleted configuration
        :param deleting: If True, the configuration is being deleted
        :param factory: If True, the service is a managed service factory
        :param wait: If False, don't wait for the thread notifying the service
        """
        svc_id = id(svc)
        with self.__lock:
            deliveries = self.__deliveries.setdefault(svc_id, _Deliveries())

            # Keep a pending deletion: the service must be told about it if
            # the latest configuration isn't valid
            _, was_deleting = deliveries.pending.get(pid, (None, False))
            deliveries.pending[pid] = (configuration, deleting or was_deleting)
            if deliveries.busy:
                if (
                    wait
                    and deliveries.owner != threading.get_ident()
                    and not self.__delivery_progress.wait_for(
                        lambda: pid not in deliveries.pending and deliveries.current != pid,
                        NOTIFICATION_WAIT,
                    )
                ):
                    # Likely a lock cycle with the notifying thread: each call
                    # stalls, which must be visible
                    _logger.warning(
                        "Stopped waiting for another thread to notify %s of %s after %.1fs",
                        svc,
                        pid,
                        NOTIFICATION_WAIT,
                    )
                return

            deliveries.busy = True
            deliveries.owner = threading.get_ident()

        try:
            while True:
                with self.__lock:
                    refs = self._factories_refs if factory else self._managed_refs
                    bound = svc in refs.values()
                    if not bound or not deliveries.pending:
                        deliveries.pending.clear()
                        self.__end_deliveries(deliveries)
                        if not bound and self.__deliveries.get(svc_id) is deliveries:
                            # Service gone
                            del self.__deliveries[svc_id]
                        return

                    # Oldest request first
                    pid = next(iter(deliveries.pending))
                    configuration, deleting = deliveries.pending.pop(pid)
                    deliveries.current = pid

                if factory:
                    self.__update_factory(svc, pid, configuration, deleting)
                else:
                    self.__update_service(svc, pid, configuration, deleting)

                with self.__lock:
                    deliveries.current = None
                    self.__delivery_progress.notify_all()
        except BaseException:
            # Let the next request handle the pending ones
            with self.__lock:
                self.__end_deliveries(deliveries)
            raise

    def __end_deliveries(self, deliveries: _Deliveries) -> None:
        """
        Marks the end of the notifications of a service. To be called while
        holding the lock.

        :param deliveries: Notifications state of the service
        """
        deliveries.busy = False
        deliveries.owner = None
        deliveries.current = None
        self.__delivery_progress.notify_all()

    def __update_service(
        self,
        svc: services.IManagedService,
        pid: str,
        configuration: services.Configuration,
        deleting: bool,
    ) -> None:
        """
        Calls the updated(properties) method of a managed service with the
        latest state of the given configuration. Logs errors if necessary.

        :param svc: The managed service to notify
        :param pid: PID of the configuration
        :param configuration: The updated or deleted configuration
        :param deleting: If True, the configuration is being deleted
        """
        valid, properties = self.__current_properties(pid, configuration)
        if not valid and not deleting:
            # Only the deleting thread tells the service about a deletion
            return

        if not self.__must_deliver(svc, pid, properties):
            return

        try:
            # Each service gets its own copy: it can modify it
            svc.updated(None if properties is None else properties.copy())
        except Exception:
            _logger.exception("Error updating service")

    def __update_factory(
        self,
        svc: services.IManagedServiceFactory,
        pid: str,
        configuration: services.Configuration,
        deleting: bool,
    ) -> None:
        """
        Calls the updated(pid, properties) or deleted(pid) method of a managed
        service factory, according to the latest state of the given
        configuration. Logs errors if necessary.

        :param svc: The managed service factory to notify
        :param pid: PID of the configuration
        :param configuration: The updated or deleted configuration
        :param deleting: If True, the configuration is being deleted
        """
        valid, properties = self.__current_properties(pid, configuration)
        if valid:
            if not self.__must_deliver(svc, pid, properties):
                return

            try:
                # Each service gets its own copy: it can modify it
                svc.updated(pid, None if properties is None else properties.copy())
            except Exception:
                _logger.exception("Error updating factory")
        elif deleting:
            with self.__lock:
                # A new configuration can reuse this PID
                self.__delivered.pop((id(svc), pid), None)

            try:
                svc.deleted(pid)
            except Exception:
                _logger.exception("Error notifying a factory")

    def _update(self, configuration: services.Configuration, wait: bool = True) -> None:
        """
        A configuration has been updated.

        Returns once managed services have been notified, unless another
        thread is notifying them (see __deliver()).

        :param configuration: The updated configuration
        :param wait: If False, don't wait for the threads notifying the services
        """
        with self.__lock:
            # Get configuration data
            factory_pid = configuration.get_factory_pid()
            pid = configuration.get_pid()

            factories: list[services.IManagedServiceFactory] = []
            managed: list[services.IManagedService] = []
            if factory_pid:
                # Get the associated factories
                factories = self.__get_matching_factories(factory_pid)
            else:
                # Get the corresponding managed services
                managed = self.__get_matching_services(pid)

        # Notify the services in the calling thread, outside the lock: giving
        # the notification to the pool and waiting for its result would block
        # forever if the caller holds a lock the notified service needs, e.g.
        # the iPOPO instances registry
        for factory in factories:
            self.__deliver(factory, pid, configuration, factory=True, wait=wait)

        for svc in managed:
            self.__deliver(svc, pid, configuration, wait=wait)

        self._send_event(services.CM_UPDATED, configuration)

    def _delete(self, configuration: Configuration, notify_services: bool, directory_updated: bool) -> None:
        """
        A configuration is about to be deleted.

        Returns once managed services have been notified, unless another
        thread is notifying them (see __deliver()).

        :param configuration: The deleted configuration
        :param notify_services: If True, notify services of the deletion
        :param directory_updated: If True, do not update the directory
        """
        factory_pid = configuration.get_factory_pid()
        pid = configuration.get_pid()

        # Remove this object only, outside of the lock: a new configuration
        # can have taken the PID meanwhile and must be kept. A directory
        # update can lead to a nested deletion and its notifications, while
        # the kill of a component takes this lock under the component's one
        if not directory_updated:
            self._directory.delete_configuration(configuration)

        with self.__lock:
            factories: list[services.IManagedServiceFactory] = []
            managed: list[services.IManagedService] = []
            if notify_services:
                if factory_pid:
                    # Get the associated factories
                    factories = self.__get_matching_factories(factory_pid)
                else:
                    # Get the corresponding managed services
                    managed = self.__get_matching_services(pid)

        # Notify the services in the calling thread, outside the lock (see
        # _update() for the reason)
        for factory in factories:
            self.__deliver(factory, pid, configuration, deleting=True, factory=True)

        for svc in managed:
            self.__deliver(svc, pid, configuration, deleting=True)

        self._send_event(services.CM_DELETED, configuration)

    def _send_event(self, event_type: int, configuration: services.Configuration) -> None:
        """
        Notifies the configuration listeners, in the calling thread

        :param event_type: One of the CM_* event types
        :param configuration: The configuration the event is about
        """
        with self.__lock:
            if not (self.__validated and self._controller):
                return

            listeners = list(self._listeners or [])

        if not listeners:
            return

        event = services.ConfigurationEvent(
            event_type, configuration.get_pid(), configuration.get_factory_pid(), configuration.get_id()
        )
        for listener in listeners:
            try:
                listener.configuration_event(event)
            except Exception:
                _logger.exception("Error notifying a configuration listener")

    def create_factory_configuration(self, factory_pid: str) -> services.Configuration:
        """
        Create a new factory Configuration object with a new PID.
        The properties of the new Configuration object are null until the
        first time that its update() method is called.

        :param factory_pid: PID of the factory
        :raise ValueError: Invalid PID
        """
        with self.__lock:
            factory_pid = self.__clean_factory_pid(factory_pid)

            # Generate a configuration PID
            pid = f"{factory_pid}-{uuid.uuid4()}"

            # Create the new factory configuration
            return self._directory.add(pid, None, self._persistences[0], factory_pid)

    @staticmethod
    def __clean_factory_pid(factory_pid: str) -> str:
        """
        Checks and cleans up a factory PID

        :param factory_pid: A factory PID
        :return: The factory PID without leading and trailing spaces
        :raise ValueError: Invalid PID
        """
        if factory_pid is None:
            raise ValueError("No factory PID given")

        try:
            # Remove leading-trailing spaces
            factory_pid = factory_pid.strip()
        except AttributeError:
            # .strip() doesn't exist
            raise ValueError(f"Invalid type of PID: {type(factory_pid).__name__}")

        if not factory_pid:
            raise ValueError("Empty factory PID")

        return factory_pid

    def get_factory_configuration(self, factory_pid: str, name: str) -> services.Configuration:
        """
        Gets or creates, atomically, the factory configuration with the PID
        ``<factory_pid>~<name>``

        :param factory_pid: PID of the factory
        :param name: Name of the configuration in the factory
        :raise ValueError: Invalid factory PID or name, or the PID is used by
                           a configuration of another factory
        :raise IOError: File not found/readable
        """
        factory_pid = self.__clean_factory_pid(factory_pid)
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Invalid factory configuration name: {name!r}")

        pid = f"{factory_pid}~{name.strip()}"
        with self.__lock:
            configuration = self.__find_configuration(pid)
            if configuration is None:
                return self._directory.add(pid, None, self._persistences[0], factory_pid)

            if configuration.get_factory_pid() != factory_pid:
                raise ValueError(f"{pid} is not a configuration of the factory {factory_pid}")

            return configuration

    def __find_configuration(self, pid: str) -> services.Configuration | None:
        """
        Looks for an existing configuration, in the directory then in the
        persistence services, without creating one

        :param pid: PID of a configuration
        :return: The configuration with that PID, None if there is none
        :raise IOError: File not found/readable
        """
        with self.__lock:
            try:
                return self._directory.get_configuration(pid)
            except KeyError:
                # Unknown configuration, look for it
                # (outside the exception block)
                pass

            for persistence in self._persistences[:]:
                if persistence.exists(pid):
                    # Load the first existing one
                    properties = persistence.load(pid)

                    # Take care of stored factory PID
                    factory_pid = properties.get(services.CONFIG_PROP_FACTORY_PID)
                    return self._directory.add(pid, properties, persistence, factory_pid)

            return None

    def get_configuration(self, pid: str) -> services.Configuration:
        """
        Get an existing Configuration object from the persistent store, or
        create a new Configuration object.

        :param pid: PID of the factory
        :raise IOError: File not found/readable
        """
        with self.__lock:
            configuration = self.__find_configuration(pid)
            if configuration is not None:
                return configuration

            # New configuration, with the best ranked persistence
            return self._directory.add(pid, {}, self._persistences[0])

    def list_configurations(
        self, ldap_filter: None | str | ldapfilter.LdapFilterOrCriteria = None
    ) -> Iterable[services.Configuration]:
        """
        List the current Configuration objects which match the filter.

        Only Configuration objects with non-null properties are considered
        current.
        That is, Configuration.get_properties() is guaranteed not to return
        null for each of the returned Configuration objects.

        The syntax of the filter string is as defined in the Filter class.
        The filter can test any configuration properties including the
        following:

        * service.pid (str): the PID under which this is registered
        * service.factoryPid (str): the factory if applicable
        * service.bundleLocation(str): the bundle location

        The filter can also be null, meaning that all Configuration objects
        should be returned.
        """
        with self.__lock:
            return self._directory.list_configurations(ldap_filter)


# ------------------------------------------------------------------------------


@ComponentFactory(services.FACTORY_CONFIGADMIN_JSON)
@Provides(
    [
        services.IConfigurationAdminPersistence,
        services.SERVICE_FILEINSTALL_LISTENERS,
    ]
)
@Requires("_directory", IConfigurationAdminDirectory)
@Property("_conf_folder", "configuration.folder")
@Property("_watched_folder", services.PROP_FILEINSTALL_FOLDER)
class JsonPersistence(services.IConfigurationAdminPersistence):
    """
    JSON configuration persistence
    """

    # Configurations directory
    _directory: IConfigurationAdminDirectory

    def __init__(self) -> None:
        """
        Sets up members
        """
        # Configuration folder
        self._conf_folder: str = ""
        self._watched_folder: str = ""

    def _get_file(self, pid: str) -> str:
        """
        Returns the path to the configuration file for the given PID

        The PID is used as a file name: it must not be able to point outside of
        the configuration folder.

        :param pid: A configuration PID
        :return: The name of the configuration file
        :raise ValueError: The PID can't be used as a file name
        """
        if not pid or any(char in pid for char in PID_FORBIDDEN_CHARACTERS):
            raise ValueError(f"Invalid configuration PID: {pid!r}")

        folder = os.path.abspath(self._conf_folder)
        path = os.path.abspath(os.path.join(folder, f"{pid}.config.js"))
        if os.path.dirname(path) != folder:
            # Double check: the file must be directly in the configuration folder
            raise ValueError(f"Configuration PID points outside of the configuration folder: {pid!r}")

        return path

    @staticmethod
    def _get_pid(filename: str) -> str | None:
        """
        Extract the PID from the given file name

        :param filename: A file name
        :return: The corresponding PID or None
        """
        # Get the base name
        name = os.path.basename(filename)

        if not name.endswith(".config.js"):
            # Other files (README, editor backups, ...) can live in the folder
            return None

        # Remove the extension
        return name[: -len(".config.js")] or None

    @Validate
    def validate(self, _: "BundleContext") -> None:
        """
        Component validated
        """
        if not self._conf_folder:
            # No default folder: it would depend on the working directory of
            # whoever started the framework
            raise ValueError("No configuration folder: set the configuration.folder property")

        # Make the folder if necessary: configurations can hold secrets
        os.makedirs(self._conf_folder, mode=0o700, exist_ok=True)
        self._warn_if_shared(self._conf_folder)

        # Set the folder watcher property
        self._watched_folder = self._conf_folder

    @Invalidate
    def invalidate(self, _: "BundleContext") -> None:
        """
        Component invalidated
        """
        # Clear the cache
        self._watched_folder = ""
        self._conf_folder = ""

    @staticmethod
    def _warn_if_shared(path: str) -> None:
        """
        Warns when a folder or a file is accessible to other users, like the
        htpasswd store does

        :param path: Path of a folder or file
        """
        if os.name != "posix":
            return

        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            return

        if mode & _SHARED_MODE_BITS:
            _logger.warning("%s is accessible to other users (mode %o): run chmod on it", path, mode)

    def __load_file(self, filename: str) -> tuple[str, dict[str, Any]] | None:
        """
        Loads the configuration file with the given name

        :param filename: A simple file name
        :return: A tuple (PID, properties) or None
        """
        pid = self._get_pid(filename)
        if not pid:
            # Not a configuration file
            return None

        try:
            # Load the properties
            properties = self.load(pid)
        except OSError as ex:
            # Can't read file
            _logger.error("Error reading %s: %s", filename, ex)
            return None
        except ValueError as ex:
            # Bad JSON file
            _logger.error("Error parsing %s: %s", filename, ex)
            return None

        return pid, properties

    def exists(self, pid: str) -> bool:
        """
        Returns True if a configuration with the given PID exists

        :param pid: PID of a configuration
        :return: True if a readable configuration exists
        """
        try:
            return os.path.isfile(self._get_file(pid))
        except ValueError as ex:
            # A PID we can't store can't exist
            _logger.warning("Refused configuration PID: %s", ex)
            return False

    def load(self, pid: str) -> dict[str, Any]:
        """
        Loads the configuration file for the given PID

        :param pid: A configuration PID
        :return: The properties in the configuration file
        :raise IOError: File not found/readable
        :raise ValueError: Invalid PID or invalid file content
        """
        path = self._get_file(pid)
        with open(path) as filep:
            data = filep.read()

        self._warn_if_shared(path)

        # Store the configuration
        # A "$secret" object is read back as a secret of its configuration
        def load_secret(obj: dict[str, Any]) -> Any:
            value = obj.get(_JSON_SECRET)
            return Secret(value, pid) if len(obj) == 1 and isinstance(value, str) else obj

        return cast(dict[str, Any], json.loads(data, object_hook=load_secret))

    def store(self, pid: str, properties: dict[str, Any]) -> None:
        """
        Stores the configuration with the given PID. Overwrites existing
        configuration.

        :param pid: A configuration PID
        :param properties: Configuration values
        :raise IOError: File not writable
        :raise ValueError: Invalid PID
        """
        path = self._get_file(pid)

        # Serialize first: a non-serializable value must not touch the file.
        # Be nice, add a line feed
        data = json.dumps(properties, sort_keys=True, indent=4, default=_store_secret) + "\n"

        try:
            # Keep the permissions of an existing file
            mode: int | None = stat.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            mode = None

        # Write a temporary file then replace the configuration file with it,
        # so that FileInstall or a crash never see a partial file. Its name
        # doesn't end with ".config.js": it isn't taken as a configuration
        tmp_path = os.path.join(os.path.dirname(path), f".{pid}.config.js.{uuid.uuid4().hex[:8]}.tmp")
        try:
            # Created readable by the owner only, whatever the umask
            with open(os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as filep:
                filep.write(data)
                filep.flush()
                os.fsync(filep.fileno())

            if mode is not None:
                os.chmod(tmp_path, mode)

            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.remove(tmp_path)
            except OSError:
                # Failed to create it
                pass
            raise

    def delete(self, pid: str) -> bool:
        """
        Removes the configuration for the given PID. Does nothing if the
        configuration does not exist.

        :param pid: A configuration PID
        :return: True if the file has been successfully removed, else False
        """
        try:
            os.remove(self._get_file(pid))
            return True
        except ValueError as ex:
            # A PID we can't store has nothing to delete
            _logger.warning("Refused configuration PID: %s", ex)
            return False
        except OSError:
            return False

    def get_pids(self) -> Iterable[str]:
        """
        Returns the list of PIDs this storage could read
        """
        pids: set[str] = set()
        for filename in os.listdir(self._conf_folder):
            if os.path.isfile(os.path.join(self._conf_folder, filename)):
                pid = self._get_pid(filename)
                if pid:
                    pids.add(pid)
        return pids

    def folder_change(self, folder: str, added: list[str], updated: list[str], deleted: list[str]) -> None:
        """
        The configuration folder has been modified

        :param folder: Modified folder
        :param added: List of added files
        :param updated: List of modified files
        :param deleted: List of deleted files
        """
        # Check that the folder is really ours
        if folder != self._conf_folder:
            return

        # Handle deleted configurations first
        for filename in deleted:
            pid = self._get_pid(filename)
            if pid:
                try:
                    config = self._directory.get_configuration(pid)
                except KeyError:
                    # Ignore unknown configuration
                    continue

                # The file can be the one of a deleted configuration whose PID
                # has been taken since: the new configuration is kept if it
                # hasn't been stored yet or if it has stored its own file
                cast(Configuration, config).delete(file_removed=True)

        # Handle updated configurations
        for filenames in added, updated:
            for filename in filenames:
                pid_props = self.__load_file(filename)
                if pid_props is None:
                    # File not readable
                    continue

                pid, properties = pid_props
                try:
                    try:
                        # Update the configuration
                        self._directory.update(pid, properties)
                    except KeyError:
                        # Configuration does not exist yet: create it empty,
                        # then update it, as the creation alone doesn't notify
                        # the managed services. The factory PID must be given
                        # at creation, else the configuration would never
                        # reach the managed service factories
                        factory_pid = properties.get(services.CONFIG_PROP_FACTORY_PID)
                        self._directory.add(pid, None, self, factory_pid).update(properties)
                except (OSError, KeyError, ValueError) as ex:
                    # Log other errors
                    _logger.error("Error updating %s: %s", pid, ex)


def _store_secret(value: Any) -> Any:
    """
    Gives the JSON form of a secret, the only value revealed to be stored

    :raise TypeError: Not a secret
    """
    if isinstance(value, Secret):
        return {_JSON_SECRET: value.reveal()}
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


@ComponentFactory(services.FACTORY_CONFIGADMIN_MEMORY)
@Provides(services.IConfigurationAdminPersistence)
class MemoryPersistence(services.IConfigurationAdminPersistence):
    """
    Configuration persistence keeping everything in memory: nothing survives
    the framework, nothing is written on the disk
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self.__configurations: dict[str, dict[str, Any]] = {}
        self.__lock = threading.Lock()

    def get_pids(self) -> Iterable[str]:
        """
        Returns the list of known PIDs
        """
        with self.__lock:
            return set(self.__configurations)

    def exists(self, pid: str) -> bool:
        """
        Returns True if a configuration with the given PID exists
        """
        with self.__lock:
            return pid in self.__configurations

    def load(self, pid: str) -> dict[str, Any]:
        """
        Loads the configuration with the given PID

        :raise FileNotFoundError: Unknown PID
        """
        with self.__lock:
            try:
                return copy.deepcopy(self.__configurations[pid])
            except KeyError:
                raise FileNotFoundError(pid) from None

    def store(self, pid: str, properties: dict[str, Any]) -> None:
        """
        Stores the configuration with the given PID
        """
        with self.__lock:
            self.__configurations[pid] = copy.deepcopy(properties)

    def delete(self, pid: str) -> bool:
        """
        Removes the configuration with the given PID

        :return: True if the configuration existed
        """
        with self.__lock:
            return self.__configurations.pop(pid, None) is not None


@pelix.constants.BundleActivator
class Activator(pelix.constants.ActivatorProto):
    """
    Instantiates the default JSON configuration provider
    """

    def start(self, context: "BundleContext") -> None:
        """
        Bundle started
        """
        if context.get_property(services.FRAMEWORK_PROP_CONFIGADMIN_DISABLE_DEFAULT_PERSISTENCE):
            # No need to run the default provider
            return

        # Small trick to add a late Instantiate decoration
        # to the component factory. Without a configuration folder, nothing is
        # written on the disk
        try:
            if context.get_property("configuration.folder"):
                Instantiate("pelix-services-configuration-json-default")(JsonPersistence)
            else:
                Instantiate("pelix-services-configuration-memory-default")(MemoryPersistence)
        except NameError:
            # Restarting the bundle doesn't reload its module: the instance
            # declared by the previous start is still there
            pass

    def stop(self, context: "BundleContext") -> None:
        """
        Bundle stopped
        """
