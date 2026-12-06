#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Framework state store: in-memory values which survive the stop or the update
of the bundle which stored them.

The framework registers the store as a service factory: each bundle gets its
own view, kept under its symbolic name.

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

import logging
import threading
import time
from collections.abc import Container
from typing import TYPE_CHECKING, Any, Final, Generic, NamedTuple, Protocol, TypeVar

from pelix.constants import Specification
from pelix.internals.events import BundleEvent

if TYPE_CHECKING:
    from pelix.framework import Bundle
    from pelix.internals.registry import ServiceRegistration

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = [
    "DEFAULT_STATE_STORE_DELAY",
    "PROP_STATE_STORE_DELAY",
    "SERVICE_STATE_STORE",
    "StateStore",
    "StateStoreFactory",
    "Stored",
]

# ------------------------------------------------------------------------------

SERVICE_STATE_STORE: Final = "pelix.framework.state_store"
""" Specification of the framework state store """

PROP_STATE_STORE_DELAY: Final = "pelix.framework.state_store.delay"
""" Framework property: seconds a stopped bundle keeps its state (int, float or str) """

DEFAULT_STATE_STORE_DELAY: Final = 30.0
""" Default expiration delay of the state of a stopped bundle, in seconds """

T = TypeVar("T")

_logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------------


class Stored(NamedTuple, Generic[T]):
    """
    A value of the state store and the version of its format
    """

    version: int
    """ Version of the format of the value, chosen by the bundle """

    value: T
    """ The stored object, kept as is """


@Specification(SERVICE_STATE_STORE)
class StateStore(Protocol):
    """
    The view of the state store given to a bundle.

    Values are kept in memory as is (no copy, no serialization) while the
    framework runs. When the bundle stops, its values expire after a delay
    unless a bundle with the same symbolic name starts before.
    """

    def get(self, key: str, versions: int | Container[int]) -> Stored[Any] | None:
        """
        Returns the value stored under the given key, if its version is accepted

        :param key: Name of the value, specific to this bundle
        :param versions: The accepted version, or any container of accepted versions
        :return: The value and its version, or None (absent, expired or version not accepted)
        """
        ...

    def pop(self, key: str, versions: int | Container[int]) -> Stored[Any] | None:
        """
        Same as ``get()``, then removes the value if it was returned

        :param key: Name of the value, specific to this bundle
        :param versions: The accepted version, or any container of accepted versions
        :return: The value and its version, or None (absent, expired or version not accepted)
        """
        ...

    def put(self, key: str, value: Any, version: int) -> None:
        """
        Stores or replaces a value.

        A value stored once the values of a stopped bundle have expired, or
        by a bundle which never started, has no expiration delay: it stays
        until the framework stops, or until the bundle stops again.

        :param key: Name of the value, specific to this bundle
        :param value: The object to keep, as is
        :param version: Version of the format of the value
        """
        ...

    def remove(self, key: str) -> None:
        """
        Removes a value, whatever its version. Does nothing if it is absent

        :param key: Name of the value, specific to this bundle
        """
        ...


def _accepts(versions: int | Container[int], version: int) -> bool:
    """
    Checks if the given version is accepted (may call the code of the container)
    """
    if isinstance(versions, int):
        return versions == version
    return version in versions


def _read_delay(value: Any) -> float:
    """
    Converts the value of the delay framework property

    :param value: Value of the framework property, None if absent
    :return: The delay in seconds, the default one if the value is absent or invalid
    """
    if value is None:
        return DEFAULT_STATE_STORE_DELAY

    try:
        delay = float(value)
    except (TypeError, ValueError):
        delay = -1.0

    # "not >=" also rejects NaN
    if not delay >= 0:
        _logger.warning(
            "Invalid %s: %r, using %s s", PROP_STATE_STORE_DELAY, value, DEFAULT_STATE_STORE_DELAY
        )
        return DEFAULT_STATE_STORE_DELAY
    return delay


class _BundleView:
    """
    The StateStore given to a bundle
    """

    __slots__ = ("__name", "__store")

    def __init__(self, store: "StateStoreFactory", name: str) -> None:
        self.__store = store
        self.__name = name

    def get(self, key: str, versions: int | Container[int]) -> Stored[Any] | None:
        return self.__store._take(self.__name, key, versions, False)

    def pop(self, key: str, versions: int | Container[int]) -> Stored[Any] | None:
        return self.__store._take(self.__name, key, versions, True)

    def put(self, key: str, value: Any, version: int) -> None:
        self.__store._put(self.__name, key, Stored(version, value))

    def remove(self, key: str) -> None:
        self.__store._remove(self.__name, key)


class StateStoreFactory:
    """
    Holds the views of all bundles: service factory of the StateStore and
    bundle listener which starts and cancels the expiration delays.

    Expired views are removed lazily, at the next access or bundle event,
    without a timer thread (the store must work under Pyodide). The lock is
    never held while calling code from outside this module.
    """

    def __init__(self, delay: Any) -> None:
        """
        :param delay: Value of the delay framework property (seconds), None for the default
        """
        self.__delay = _read_delay(delay)
        self.__lock = threading.Lock()

        # Symbolic name -> key -> stored value
        self.__views: dict[str, dict[str, Stored[Any]]] = {}

        # Symbolic name -> time.monotonic() deadline
        self.__deadlines: dict[str, float] = {}

    def get_service(self, bundle: "Bundle", registration: "ServiceRegistration[Any]") -> StateStore:
        """
        Service factory: returns the view of the requesting bundle
        """
        return _BundleView(self, bundle.get_symbolic_name())

    def unget_service(self, bundle: "Bundle", registration: "ServiceRegistration[Any]") -> None:
        """
        Service factory: the view holds nothing to release
        """

    def bundle_changed(self, event: BundleEvent) -> None:
        """
        Bundle listener: starts the expiration delay when a bundle stops, or
        is uninstalled, and cancels it once a bundle with that name has started.

        The delay runs on while the activator starts: a failed start fires no
        STOPPED event (``Bundle.start()``), the delay set by the previous stop
        must still apply. The state stays readable during the start, unless
        the activator outlasts the end of the delay.
        """
        kind = event.get_kind()
        name = event.get_bundle().get_symbolic_name()
        with self.__lock:
            # Purge first: a bundle starting after the delay must not get its old state
            self.__purge()
            if kind == BundleEvent.STARTED:
                self.__deadlines.pop(name, None)
            elif kind == BundleEvent.STOPPED:
                self.__deadlines[name] = time.monotonic() + self.__delay
            elif kind == BundleEvent.UNINSTALLED:
                # Keep the deadline set when it stopped, if any
                self.__deadlines.setdefault(name, time.monotonic() + self.__delay)

    def clear(self) -> None:
        """
        Forgets all the values (the framework stops)
        """
        with self.__lock:
            self.__views.clear()
            self.__deadlines.clear()

    def __purge(self) -> None:
        """
        Removes the expired views (lock must be held)
        """
        if not self.__deadlines:
            return

        now = time.monotonic()
        for name, deadline in list(self.__deadlines.items()):
            if deadline <= now:
                del self.__deadlines[name]
                self.__views.pop(name, None)

    def __pop_entry(self, name: str, key: str, entry: Stored[Any]) -> bool:
        """
        Removes the given entry if it is still the current one (lock must be held)

        :return: True if the entry has been removed
        """
        view = self.__views.get(name)
        if view is None or view.get(key) is not entry:
            return False

        del view[key]
        if not view:
            del self.__views[name]
        return True

    def _take(self, name: str, key: str, versions: int | Container[int], remove: bool) -> Stored[Any] | None:
        """
        Implements get() and pop()
        """
        while True:
            with self.__lock:
                self.__purge()
                view = self.__views.get(name)
                entry = view.get(key) if view is not None else None

            # Outside the lock: the container is code of the caller
            if entry is None or not _accepts(versions, entry.version):
                return None

            if not remove:
                return entry

            with self.__lock:
                if self.__pop_entry(name, key, entry):
                    return entry
            # Replaced or removed meanwhile: check the new entry

    def _put(self, name: str, key: str, entry: Stored[Any]) -> None:
        """
        Implements put()
        """
        with self.__lock:
            self.__purge()
            self.__views.setdefault(name, {})[key] = entry

    def _remove(self, name: str, key: str) -> None:
        """
        Implements remove()
        """
        with self.__lock:
            self.__purge()
            view = self.__views.get(name)
            if view is not None and view.pop(key, None) is not None and not view:
                del self.__views[name]
