#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Instance manager class definition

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
import logging
import sys
import threading
import time
import traceback
from _thread import get_ident
from collections.abc import Callable, Iterable
from typing import (
    TYPE_CHECKING,
    Any,
    Concatenate,
    ParamSpec,
    TypeVar,
    cast,
)

import pelix.ipopo.handlers.constants as handlers_const
from pelix.constants import FrameworkException
from pelix.framework import BundleContext
from pelix.internals.events import ServiceEvent
from pelix.internals.registry import ServiceReference
from pelix.ipopo import constants
from pelix.ipopo.contexts import ComponentContext
from pelix.security import to_secret

if TYPE_CHECKING:
    from pelix.ipopo.core import _IPopoService

P = ParamSpec("P")
T = TypeVar("T")

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

__all__ = ["StoredInstance"]

# ------------------------------------------------------------------------------


# Set while a thread logs a lock wait diagnostic
_diagnosing = threading.local()


class _WatchedLock:
    """
    A reentrant lock which logs the stacks of the waiting thread and of the
    holder when a wait lasts longer than a threshold, then keeps waiting.
    A free lock is taken by a plain non-blocking acquire.
    The holder is the last thread which took the lock (best effort).
    """

    __slots__ = ("_lock", "_logger", "_name", "_owner", "_threshold")

    def __init__(self, name: str, logger: logging.Logger, threshold: float) -> None:
        """
        :param name: Name of the component, for the log
        :param logger: Logger of the component
        :param threshold: Seconds of wait before logging the stacks (strictly positive)
        """
        self._lock = threading.RLock()
        self._name = name
        self._logger = logger
        self._threshold = threshold
        # Ident of the last thread which took the lock: after the threshold,
        # it is the holder unless the lock was released in the meantime
        self._owner = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        """
        Same as ``RLock.acquire()``: only a blocking wait without timeout is watched
        """
        # Not watched while this thread logs a diagnostic: a handler taking the lock would recurse
        if blocking and timeout == -1 and not getattr(_diagnosing, "active", False):
            if not self._lock.acquire(False):
                self._wait()
        elif not self._lock.acquire(blocking, timeout):
            return False
        self._owner = get_ident()
        return True

    def release(self) -> None:
        self._lock.release()

    def __getattr__(self, name: str) -> Any:
        # Other RLock methods (locked, _is_owned, _release_save...), used by threading.Condition
        if name in _WatchedLock.__slots__:
            # Unset slot (instance made without __init__): reading self._lock would recurse
            raise AttributeError(name)
        return getattr(self._lock, name)

    def __reduce_ex__(self, protocol: Any) -> Any:
        # Same as an RLock: a copy would share the inner lock
        raise TypeError(f"cannot pickle {type(self).__name__!r} object")

    def _acquire_restore(self, state: Any) -> None:
        # Condition.wait() takes the lock back
        self._lock._acquire_restore(state)  # ty: ignore[missing-attribute]
        self._owner = get_ident()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type: object, exc_value: object, exc_tb: object) -> None:
        self._lock.release()

    def _wait(self) -> None:
        """
        Waits for the lock, logging the stacks once if it takes too long
        """
        start = time.monotonic()
        if self._lock.acquire(timeout=self._threshold):
            return

        self._diagnose(self._log_wait, start)

        # Diagnostic only: abandoning the wait would lose the operation
        self._lock.acquire()
        try:
            self._diagnose(self._log_acquired, start)
        except BaseException:
            # e.g. KeyboardInterrupt in a handler: the caller will not release the lock
            self._lock.release()
            raise

    @staticmethod
    def _diagnose(log: Callable[[float], None], start: float) -> None:
        """
        Calls a diagnostic log method: its errors must not change the outcome of the acquire
        """
        _diagnosing.active = True
        try:
            with contextlib.suppress(Exception):
                log(start)
        finally:
            _diagnosing.active = False

    def _log_wait(self, start: float) -> None:
        holder, holder_stack = self._describe_holder()
        self._logger.warning(
            "Thread %s (%d) has been waiting for the lock of component '%s' for %.1f s, held by %s. "
            "Waiting thread stack:\n%s\nHolder stack:\n%s",
            threading.current_thread().name,
            get_ident(),
            self._name,
            time.monotonic() - start,
            holder,
            "".join(traceback.format_stack()),
            holder_stack,
        )

    def _log_acquired(self, start: float) -> None:
        self._logger.info(
            "Thread %s got the lock of component '%s' after %.1f s",
            threading.current_thread().name,
            self._name,
            time.monotonic() - start,
        )

    def _describe_holder(self) -> tuple[str, str]:
        """
        Returns the name and stack of the holder, as strings so that the frames
        of all threads are not kept alive during the final wait
        """
        owner = self._owner
        frames = sys._current_frames()
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        if owner in frames:
            return f"{names.get(owner, '?')} ({owner})", "".join(traceback.format_stack(frames[owner]))

        # Holder unknown: give every other thread
        return "unknown", "".join(
            f"Thread {names.get(ident, '?')} ({ident}):\n{''.join(traceback.format_stack(frame))}"
            for ident, frame in frames.items()
            if ident != get_ident()
        )


class StoredInstance:
    """
    Represents a component instance
    """

    # Try to reduce memory footprint (stored instances)
    __slots__ = (
        "__all_handlers",
        "__pending_check",
        "__replaying",
        "__warned_hidden",
        "_controllers_state",
        "_handlers",
        "_ipopo_service",
        "_lock",
        "_logger",
        "bundle_context",
        "context",
        "error",
        "error_trace",
        "factory_name",
        "instance",
        "name",
        "state",
    )

    INVALID = 0
    """ This component has been invalidated """

    VALID = 1
    """ This component has been validated """

    KILLED = 2
    """ This component has been killed """

    VALIDATING = 3
    """ This component is currently validating """

    ERRONEOUS = 4
    """ This component has failed while validating """

    def __init__(
        self,
        ipopo_service: "_IPopoService",
        context: ComponentContext,
        instance: Any,
        handlers: Iterable[handlers_const.Handler],
    ) -> None:
        """
        Sets up the instance object

        :param ipopo_service: The iPOPO service that instantiated this component
        :param context: The component context
        :param instance: The component instance
        :param handlers: The list of handlers associated to this component
        """
        # The logger
        self._logger = logging.getLogger(f"InstanceManager-{context.name}")

        # The lock, watched for long waits unless disabled
        self._lock: _WatchedLock | threading.RLock
        if ipopo_service._lock_wait_warning > 0:
            self._lock = _WatchedLock(context.name, self._logger, ipopo_service._lock_wait_warning)
        else:
            self._lock = threading.RLock()

        # The iPOPO service
        self._ipopo_service: _IPopoService | None = ipopo_service

        # Component context
        self.context: ComponentContext | None = context

        # The instance name
        self.name: str = self.context.name

        # Factory name
        self.factory_name = self.context.get_factory_name()

        # Component instance
        self.instance: Any = instance

        # Set the instance state
        self.state = StoredInstance.INVALID

        # Stack track of validation error
        self.error_trace: str | None = None

        # Last validation exception (keeps its traceback alive until cleared)
        self.error: BaseException | None = None

        # Hidden properties an update has already been refused for: the
        # configuration of a component is resent as a whole on every update
        self.__warned_hidden: set[str] = set()

        # Life cycle checks requested during a transition (validation,
        # invalidation, kill): None outside of one, True if a check was
        # requested, to be run (or dropped) once it is over
        self.__pending_check: bool | None = None
        self.__replaying = False

        # Store the bundle context
        self.bundle_context: BundleContext = self.context.get_bundle_context()

        # The controllers state dictionary
        self._controllers_state: dict[str, bool] = {}

        # Handlers: kind -> [handlers]
        self._handlers: dict[str, list[handlers_const.Handler]] = {}
        self.__all_handlers: set[handlers_const.Handler] = set(handlers)
        for handler in handlers:
            for kind in handler.get_kinds():
                self._handlers.setdefault(kind, []).append(handler)

    def __repr__(self) -> str:
        """
        String representation
        """
        return self.__str__()

    def __str__(self) -> str:
        """
        String representation
        """
        return f"StoredInstance(Name={self.name}, State={self.state})"

    @property
    def lock(self) -> threading.RLock:
        """
        The re-entrant lock of the component, held by every life cycle method. The dependency
        handlers of the component must use it as their own lock (see
        :class:`~pelix.ipopo.handlers.constants.DependencyHandler`)

        Provisional: the locking model of the components may change in a later
        version, and this property with it
        """
        # The watched lock offers the same methods as an RLock
        return cast(threading.RLock, self._lock)

    def check_event(self, event: ServiceEvent[Any]) -> bool:
        """
        Tests if the given service event must be handled or ignored, based
        on the state of the iPOPO service and on the content of the event.

        :param event: A service event
        :return: True if the event can be handled, False if it must be ignored
        """
        with self._lock:
            if self.state == StoredInstance.KILLED:
                # This call may have been blocked by the internal state lock,
                # ignore it
                return False

            return self.__safe_handlers_callback(handlers_const.Handler.check_event, event)

    def bind(
        self, dependency: handlers_const.DependencyHandler, svc: T, svc_ref: ServiceReference[T]
    ) -> bool:
        """
        Called by a dependency manager to inject a new service and update the
        component life cycle.

        :return: False if the component refused the injection (error logged): the
                 handler must then forget the service, as the component never
                 received it nor was called back
        """
        with self._lock:
            if not self.__set_binding(dependency, svc, svc_ref):
                return False
            self.check_lifecycle()
            return True

    def update(
        self,
        dependency: handlers_const.DependencyHandler,
        svc: T,
        svc_ref: ServiceReference[T],
        old_properties: dict[str, Any],
        new_value: bool = False,
    ) -> bool:
        """
        Called by a dependency manager when the properties of an injected
        dependency have been updated.

        :param dependency: The dependency handler
        :param svc: The injected service
        :param svc_ref: The reference of the injected service
        :param old_properties: Previous properties of the dependency
        :param new_value: If True, inject the new value of the handler
        :return: False if the component refused the new value (error logged):
                 the handler must then restore its previous value
        """
        with self._lock:
            if not self.__update_binding(dependency, svc, svc_ref, old_properties, new_value):
                return False
            self.check_lifecycle()
            return True

    def unbind(
        self, dependency: handlers_const.DependencyHandler, svc: T, svc_ref: ServiceReference[T]
    ) -> None:
        """
        Called by a dependency manager to remove an injected service and to
        update the component life cycle.
        """
        with self._lock:
            # Invalidate first (if needed), without replaying the checks
            # requested by @Invalidate: a replacement bound meanwhile must not
            # validate the component before the @Unbind of the old service,
            # the check below does it once the binding is cleaned up
            self.check_lifecycle(replay=False)
            if self._ipopo_service is None:
                # Killed by its invalidation callback
                return

            # Call unbind() and remove the injection
            self.__unset_binding(dependency, svc, svc_ref)

            # Try a new configuration
            if self.update_bindings():
                self.check_lifecycle()

    def get_controller_state(self, name: str) -> bool:
        """
        Retrieves the state of the controller with the given name

        :param name: The name of the controller
        :return: The value of the controller
        :raise KeyError: No value associated to this controller
        """
        return self._controllers_state[name]

    def set_controller_state(self, name: str, value: bool) -> None:
        """
        Sets the state of the controller with the given name

        :param name: The name of the controller
        :param value: The new value of the controller
        """
        with self._lock:
            self._controllers_state[name] = value
            self.__safe_handlers_callback(handlers_const.Handler.on_controller_change, name, value)

    def update_property(self, name: str, old_value: Any, new_value: Any) -> None:
        """
        Handles a property changed event

        :param name: The changed property name
        :param old_value: The previous property value
        :param new_value: The new property value
        """
        with self._lock:
            self.__safe_handlers_callback(
                handlers_const.Handler.on_property_change, name, old_value, new_value
            )

    def reconfigure(self, properties: dict[str, Any], restart: bool = False) -> None:
        """
        Updates the properties of this component. The given properties are
        merged into the current ones: entries that are not given are left
        unchanged. The name of the instance can't be modified.

        The properties declared with ``@HiddenProperty`` are ignored: they are
        given to the component once, when it is created, and are kept out of
        the reach of the other handlers and of the component details. To
        update a hidden property's value confidentially, prefix its name with
        a dot, e.g. ``.password`` to update the property declared as
        ``password``: the value is applied but still never becomes public.

        A component which stays valid is notified of the changes by its
        ``@Modified`` callback.

        :param properties: The properties to update
        :param restart: If True, invalidate the component before applying the
                        properties: it is validated again once they are set
        """
        with self._lock:
            if self.context is None:
                # Component has been killed
                return

            if restart:
                # Invalidate in the same lock acquisition as the update:
                # another thread must not validate the component again with
                # its previous properties
                self.invalidate(True)

            # @Modified only concerns a component which stays valid: the
            # others get the new values with @Validate
            was_valid = self.state == StoredInstance.VALID
            hidden = self.context.factory_context.hidden_properties
            current = self.context.properties
            # Changed properties, given to the @Modified callback
            changed: dict[str, Any] = {}
            previous: dict[str, Any] = {}
            for name, new_value in properties.items():
                if name == constants.IPOPO_INSTANCE_NAME:
                    # The instance name is read-only
                    continue

                if name.startswith(".") and name[1:] in hidden:
                    # Explicit, confidential update of a hidden property:
                    # apply it through the same path the component itself
                    # would use, so it still never becomes a public property
                    hidden_name = name[1:]
                    new_value = to_secret(new_value, self.name)
                    prefix = constants.IPOPO_HIDDEN_PROPERTY_PREFIX
                    getter = getattr(self.instance, f"{prefix}{constants.IPOPO_GETTER_SUFFIX}", None)
                    setter = getattr(self.instance, f"{prefix}{constants.IPOPO_SETTER_SUFFIX}", None)
                    if getter is not None and setter is not None:
                        old_value = getter(self.instance, hidden_name)
                        if new_value != old_value:
                            setter(self.instance, hidden_name, new_value)
                            changed[hidden_name] = new_value
                            previous[hidden_name] = old_value
                    continue

                if name in hidden:
                    # Never make a hidden property public. Warn only once:
                    # the whole configuration of a component is given back on
                    # each of its updates
                    if name not in self.__warned_hidden:
                        self.__warned_hidden.add(name)
                        self._logger.warning(
                            "%s: ignoring the update of the hidden property %s",
                            self.name,
                            name,
                        )
                    continue

                old_value = current.get(name)
                if name not in current or new_value != old_value:
                    if name in current:
                        previous[name] = old_value
                    current[name] = new_value
                    changed[name] = new_value
                    self.update_property(name, old_value, new_value)

            self.check_lifecycle()
            if changed and was_valid and self.state == StoredInstance.VALID:
                self.safe_callback(constants.IPOPO_CALLBACK_MODIFIED, changed, previous)

    def update_hidden_property(self, name: str, old_value: Any, new_value: Any) -> None:
        """
        Handles an hidden property changed event

        :param name: The changed property name
        :param old_value: The previous property value
        :param new_value: The new property value
        """
        with self._lock:
            self.__safe_handlers_callback(
                handlers_const.Handler.on_hidden_property_change, name, old_value, new_value
            )

    def get_handlers(self, kind: str | None = None) -> list[handlers_const.Handler]:
        """
        Retrieves the handlers of the given kind. If kind is None, all handlers
        are returned.

        :param kind: The kind of the handlers to return
        :return: A list of handlers, or an empty list
        """
        # No lock: get_instance_details() reads a busy component without its lock
        if kind is not None:
            try:
                return self._handlers[kind][:]
            except KeyError:
                return []

        return list(self.__all_handlers.copy())

    def check_lifecycle(self, replay: bool = True) -> None:
        """
        Tests if the state of the component must be updated, based on its own
        state and on the state of its dependencies

        :param replay: If False, an invalidation done here drops the checks
                       requested during it (see ``invalidate()``)
        """
        with self._lock:
            if self._ipopo_service is None:
                raise ValueError("iPOPO service missing")

            if self.__pending_check is not None:
                # Re-entered from a transition (e.g. @Invalidate changed a
                # dependency): acting now would run @Validate inside
                # @Invalidate, or validate a dying component. The transition
                # decides once it is over
                self.__pending_check = True
                return

            # Validation flags
            was_valid = self.state == StoredInstance.VALID
            can_validate = self.state not in (
                StoredInstance.VALIDATING,
                StoredInstance.VALID,
            )

            # Test the validity of all handlers, stop on first invalid one
            handlers_valid = all(handler.is_valid() for handler in self.__all_handlers)

            if was_valid and not handlers_valid:
                # A dependency is missing
                self.invalidate(True, replay=replay)
            elif can_validate and handlers_valid and self._ipopo_service.running:
                # We're all good
                self.validate(True)

    def update_bindings(self) -> bool:
        """
        Updates the bindings of the given component

        :return: True if the component can be validated
        """
        with self._lock:
            all_valid = True
            for handler in cast(
                list[handlers_const.DependencyHandler], self.get_handlers(handlers_const.KIND_DEPENDENCY)
            ):
                # Try to bind
                try:
                    handler.try_binding()
                except handlers_const._ServiceGone as ex:
                    # Unregistered while scanning: the handler gets its event
                    self._logger.debug("Error calling try_binding() on %s: %s", handler, ex)
                except Exception:
                    self._logger.exception("Error calling try_binding() on %s", handler)

                # Update the validity flag
                try:
                    handler_valid = handler.is_valid()
                except Exception as ex:  # noqa: BLE001
                    # Don't update the validity flag
                    self._logger.debug("Error calling is_valid() on %s: %s", handler, ex)
                else:
                    # Consider None as True
                    all_valid &= handler_valid or handler_valid is None

            return all_valid

    def start(self) -> None:
        """
        Starts the handlers
        """
        with self._lock:
            self.__safe_handlers_callback(handlers_const.Handler.start)

    def retry_erroneous(self, properties_update: dict[str, Any] | None) -> int:
        """
        Removes the ERRONEOUS state from a component and retries a validation

        :param properties_update: A dictionary to update component properties
        :return: The new state of the component
        """
        with self._lock:
            if self.context is None:
                raise ValueError("Component context not set")

            if self.state != StoredInstance.ERRONEOUS:
                # Not in erroneous state: ignore
                return self.state

            # Update properties
            if properties_update:
                self.context.properties.update(properties_update)

            # Reset state
            self.state = StoredInstance.INVALID
            self.error_trace = None
            self.error = None

            # Retry
            self.check_lifecycle()

            # Check if the component is still erroneous
            return self.state

    def invalidate(self, callback: bool = True, replay: bool = False) -> bool:
        """
        Applies the component invalidation.

        The life cycle checks requested while the component is invalidated
        (by its handlers or by its ``@Invalidate`` callback) are delayed until
        the end of the invalidation, like the state changes requested during a
        transition in iPOJO. The delayed check is replayed only if ``replay``
        is True and the handlers are all valid at the end of the invalidation.

        :param callback: If True, call back the component before the invalidation
        :param replay: True only when the handlers were invalid when the
                       invalidation started (``check_lifecycle()`` found a
                       requirement unsatisfied): the delayed check then
                       validates the component again if the dependency came
                       back. The other callers (explicit invalidation,
                       ``kill()``, failed validation...) decide of the next
                       state and must not be undone by what ``@Invalidate``
                       changes
        :return: False if the component wasn't valid
        """
        with self._lock:
            if self._ipopo_service is None:
                raise ValueError("iPOPO service not available")

            if self.state != StoredInstance.VALID:
                # Instance is not running...
                return False

            # Change the state. The invalidation can be nested in a validation
            # (explicit or failed): restore its pending flag afterwards
            self.state = StoredInstance.INVALID
            outer, self.__pending_check = self.__pending_check, False
            try:
                # Call the handlers
                self.__safe_handlers_callback(handlers_const.Handler.pre_invalidate)

                # Call the component
                if callback:
                    self.__safe_validation_callback(constants.IPOPO_CALLBACK_INVALIDATE)

                    # Trigger an "Invalidated" event
                    self._ipopo_service._fire_ipopo_event(
                        constants.IPopoEvent.INVALIDATED,
                        self.factory_name,
                        self.name,
                    )

                # Call the handlers
                self.__safe_handlers_callback(handlers_const.Handler.post_invalidate)
            finally:
                pending, self.__pending_check = self.__pending_check, outer

            # The component may have been killed by its callback
            if (
                pending
                and replay
                and self._ipopo_service is not None
                and all(handler.is_valid() for handler in self.__all_handlers)
            ):
                if self.__replaying:
                    # Checks are deferred during a transition, so a validation
                    # comes either from a check outside of any (once per
                    # external event or call) or from a replay. The deferred
                    # check after validate() runs on a VALID component, so it
                    # can only invalidate: one replay per external trigger
                    # bounds the loop of a component removing in its
                    # validation what its @Invalidate brings back
                    self._logger.warning("%s: invalidated while revalidating, not validated again", self.name)
                else:
                    self.__replaying = True
                    try:
                        self.check_lifecycle()
                    finally:
                        self.__replaying = False
            return True

    def kill(self) -> bool:
        """
        This instance is killed : invalidate it if needed, clean up all members

        When this method is called, this StoredInstance object must have
        been removed from the registry

        :return: True if the component has been killed, False if it already was
        """
        with self._lock:
            if self._ipopo_service is None:
                raise ValueError("iPOPO service not available")

            # Already dead...
            if self.state == StoredInstance.KILLED:
                return False

            if self.state == StoredInstance.VALIDATING:
                # Killed by its own @Validate, which holds the lock: @Invalidate cleans up what it started
                self.state = StoredInstance.VALID

            try:
                self.invalidate(True)
            except:  # noqa: E722
                self._logger.exception("%s: Error invalidating the instance", self.name)

            # Stopping the handlers can unbind or bind services: never
            # validate the dying component again
            self.__pending_check = False

            # Now that we are nearly clean, be sure we were in a good registry
            # state
            assert not self._ipopo_service.is_registered_instance(self.name)

            # Stop all handlers (can tell to unset a binding)
            for handler in self.get_handlers():
                try:
                    results = handler.stop()
                except Exception as ex:  # noqa: BLE001
                    self._logger.debug("Error calling stop() on %s: %s", handler, ex)
                else:
                    if results and isinstance(handler, handlers_const.DependencyHandler):
                        for binding in results:
                            try:
                                self.__unset_binding(handler, binding[0], binding[1])
                            except Exception:
                                self._logger.exception("Error removing binding in handler '%s'", handler)

            # Call the handlers
            self.__safe_handlers_callback(handlers_const.Handler.clear)

            # Change the state
            self.state = StoredInstance.KILLED

            # Trigger the event
            self._ipopo_service._fire_ipopo_event(constants.IPopoEvent.KILLED, self.factory_name, self.name)

            # Clean up members
            self._handlers.clear()
            self.__all_handlers.clear()
            self.context = None
            self.instance = None
            self._ipopo_service = None
            return True

    def validate(self, safe_callback: bool = True) -> bool:
        """
        Ends the component validation, registering services

        :param safe_callback: If True, calls the component validation callback
        :return: True if the component has been validated, else False
        :raise RuntimeError: You try to awake a dead component
        """
        with self._lock:
            if self.state in (
                StoredInstance.VALID,
                StoredInstance.VALIDATING,
                StoredInstance.ERRONEOUS,
            ):
                # No work to do (yet)
                return False

            if self.state == StoredInstance.KILLED:
                raise RuntimeError(f"{self.name}: Zombies !")

            # Clear the error trace
            self.error_trace = None
            self.error = None

            # Checks requested by the callbacks are run once the validation is
            # over: only a check outside of any transition validates
            self.__pending_check = False
            try:
                if not self.__validate_steps(safe_callback):
                    return False
            finally:
                pending, self.__pending_check = self.__pending_check, None

            # A dependency lost during the validation was ignored. Only while
            # still VALID: a listener or a consumer may have invalidated (or
            # killed) the component meanwhile, which must not be undone here
            if pending and self.state == StoredInstance.VALID:
                self.check_lifecycle()
        return True

    def __validate_steps(self, safe_callback: bool) -> bool:
        """
        Calls the handlers and the component during the validation

        :param safe_callback: If True, calls the component validation callback
        :return: False if the validation failed
        """
        assert self._ipopo_service is not None

        # Call the handlers
        self.__safe_handlers_callback(handlers_const.Handler.pre_validate)

        if safe_callback:
            # Safe call back needed and not yet passed
            self.state = StoredInstance.VALIDATING

            # Call @ValidateComponent first, then @Validate
            validated = self.__safe_validation_callback(constants.IPOPO_CALLBACK_VALIDATE)
            if self._ipopo_service is None:
                # Killed by a FrameworkException or by the callback itself: nothing left to validate
                # nor to invalidate
                return False

            if not validated:
                # Stop there if the callback failed
                self.state = StoredInstance.VALID
                self.invalidate(True)

                # Consider the component has erroneous
                self.state = StoredInstance.ERRONEOUS
                self._ipopo_service._fire_ipopo_event(
                    constants.IPopoEvent.ERRONEOUS, self.factory_name, self.name
                )
                return False

        # All good
        self.state = StoredInstance.VALID

        # Call the handlers
        self.__safe_handlers_callback(handlers_const.Handler.post_validate)

        # We may have caused a framework error, so check if iPOPO is active,
        # and the component may have been invalidated during post_validate
        if self._ipopo_service is not None and self.state == StoredInstance.VALID:
            # Trigger the iPOPO event (after the service _registration)
            self._ipopo_service._fire_ipopo_event(
                constants.IPopoEvent.VALIDATED, self.factory_name, self.name
            )
        return True

    def __callback(self, event: str, *args: Any, **kwargs: Any) -> Any:
        """
        Calls the registered method in the component for the given event

        :param event: An event (IPOPO_CALLBACK_VALIDATE, ...)
        :return: The callback result, or None
        :raise Exception: Something went wrong
        """
        if self.context is None:
            raise ValueError("Component context is missing")

        comp_callback = self.context.get_callback(event)
        if not comp_callback:
            # No registered callback
            return True

        # Call it
        result = comp_callback(self.instance, *args, **kwargs)
        if result is None:
            # Special case, if the call back returns nothing
            return True

        return result

    def __validation_callback(self, event: str) -> Any:
        """
        Specific handling for the ``@ValidateComponent`` and
        ``@InvalidateComponent`` callback, as it requires checking arguments
        count and order

        :param event: The kind of life-cycle callback (in/validation)
        :return: The callback result, or None
        :raise Exception: Something went wrong
        """
        if self.context is None:
            raise ValueError("Component context is missing")

        comp_callback = self.context.get_callback(event)
        if not comp_callback:
            # No registered callback
            return True

        # Get the list of arguments
        try:
            args = getattr(comp_callback, constants.IPOPO_VALIDATE_ARGS)
        except AttributeError:
            raise TypeError("@ValidateComponent callback is missing internal description")

        # Associate values to arguments
        mapping = {
            constants.ARG_BUNDLE_CONTEXT: self.bundle_context,
            constants.ARG_COMPONENT_CONTEXT: self.context,
            constants.ARG_PROPERTIES: self.context.properties.copy(),
        }
        mapped_args = [mapping[arg] for arg in args]

        # Call it
        result = comp_callback(self.instance, *mapped_args)
        if result is None:
            # Special case, if the call back returns nothing
            return True

        return result

    def __field_callback(self, field: str, event: str, *args: Any, **kwargs: Any) -> Any:
        """
        Calls the registered method in the component for the given field event

        :param field: A field name
        :param event: An event (IPOPO_CALLBACK_VALIDATE, ...)
        :return: The callback result, or None
        :raise Exception: Something went wrong
        """
        if self.context is None:
            raise ValueError("Component context is missing")

        # Get the field callback info
        cb_info = self.context.get_field_callback(field, event)
        if not cb_info:
            # No registered callback
            return True

        # Extract information
        callback, if_valid = cb_info

        if if_valid and self.state != StoredInstance.VALID:
            # Don't call the method if the component state isn't satisfying
            return True

        # Call it
        result = callback(self.instance, field, *args, **kwargs)
        if result is None:
            # Special case, if the call back returns nothing
            return True

        return result

    def safe_callback(self, event: str, *args: Any, **kwargs: Any) -> Any:
        """
        Calls the registered method in the component for the given event,
        ignoring raised exceptions

        :param event: An event (IPOPO_CALLBACK_VALIDATE, ...)
        :return: The callback result, or None
        """
        if self.state == StoredInstance.KILLED:
            # Invalid state
            return None

        if self._ipopo_service is None:
            raise ValueError("iPOPO service is missing")

        try:
            return self.__callback(event, *args, **kwargs)
        except FrameworkException as ex:
            # Important error
            self._logger.exception("Critical error calling back %s", self.name)

            # Kill the component
            self._ipopo_service.kill(self.name)

            if ex.needs_stop:
                # Framework must be stopped...
                self._logger.error("%s said that the Framework must be stopped.", self.name)
                self.bundle_context.get_framework().stop()
            return False
        except:  # noqa: E722
            self._logger.exception(
                "Component '%s': error calling callback method for event %s",
                self.name,
                event,
            )
            return False

    def __error_handled(self, error: BaseException, event: str) -> bool:
        """
        Calls the ``@ErrorHandler`` callback of the component, if any

        :param error: The exception raised by the validation callback
        :param event: The kind of life-cycle callback which failed
        :return: True if the handler said that the error is handled
        """
        if self.context is None:
            return False

        handler = self.context.get_callback(constants.IPOPO_CALLBACK_ERROR_HANDLER)
        if not handler:
            return False

        try:
            # safe_callback() can't be used: it turns None into True
            return handler(self.instance, error, event) is True
        except Exception:
            self._logger.exception("Component '%s': error in the @ErrorHandler callback", self.name)
            return False

    def __safe_validation_callback(self, event: str) -> Any:
        """
        Calls the ``@ValidateComponent`` or ``@InvalidateComponent`` callback,
        ignoring raised exceptions

        :param event: The kind of life-cycle callback (in/validation)
        :return: The callback result, or None
        """
        if self.state == StoredInstance.KILLED:
            # Invalid state
            return None

        if self._ipopo_service is None:
            raise ValueError("iPOPO service is missing")

        try:
            return self.__validation_callback(event)
        except FrameworkException as ex:
            # Important error
            self._logger.exception("Critical error calling back %s", self.name)

            # Kill the component, without calling @Invalidate after a failed @Validate
            if self.state == StoredInstance.VALIDATING:
                self.state = StoredInstance.INVALID
            self._ipopo_service.kill(self.name)

            # Store the exception as it is a validation error
            self.error_trace = traceback.format_exc()
            self.error = ex

            if ex.needs_stop:
                # Framework must be stopped...
                self._logger.error("%s said that the Framework must be stopped.", self.name)
                self.bundle_context.get_framework().stop()
            return False
        except BaseException as ex:
            # Keep the trace now: the handler might raise and replace it
            trace = traceback.format_exc()
            if self.__error_handled(ex, event):
                self._logger.debug(
                    "Component '%s': @ErrorHandler handled the error of %s: %r", self.name, event, ex
                )
            else:
                self._logger.error(
                    "Component '%s': error calling @ValidateComponent callback", self.name, exc_info=ex
                )

            # Store the exception as it is a validation error
            self.error_trace = trace
            self.error = ex

            return False

    def __safe_field_callback(self, field: str, event: str, *args: Any, **kwargs: Any) -> Any:
        """
        Calls the registered method in the component for the given event,
        ignoring raised exceptions

        :param field: Name of the modified field
        :param event: A field event (IPOPO_CALLBACK_BIND_FIELD, ...)
        :return: The callback result, or None
        """
        if self.state == StoredInstance.KILLED:
            # Invalid state
            return None

        assert self._ipopo_service is not None

        try:
            return self.__field_callback(field, event, *args, **kwargs)
        except FrameworkException as ex:
            # Important error
            self._logger.exception("Critical error calling back %s", self.name)

            # Kill the component
            self._ipopo_service.kill(self.name)

            if ex.needs_stop:
                # Framework must be stopped...
                self._logger.error("%s said that the Framework must be stopped.", self.name)
                self.bundle_context.get_framework().stop()
            return False
        except:  # noqa: E722
            self._logger.exception(
                "Component '%s' : error calling callback method for event %s",
                self.name,
                event,
            )
            return False

    def __safe_handlers_callback(
        self,
        method: Callable[Concatenate[handlers_const.Handler, P], bool | None],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> bool:
        """
        Calls the given method with the given arguments in all handlers.
        Logs exceptions, but doesn't propagate them.
        Methods called in handlers must return None, True or False.

        :param method_name: Name of the method to call
        :param args: List of arguments for the method to call
        :param kwargs: Dictionary of arguments for the method to call and the behavior of the call
        :return: True if all handlers returned True (or None), else False
        """
        if self.state == StoredInstance.KILLED:
            # Nothing to do
            return False

        method_name = getattr(method, "__name__", None)
        if method_name is None:
            self._logger.error("Invalid method to call in handlers: %s", method)
            return False

        result = True
        for handler in self.get_handlers():
            # Get the method for each handler
            try:
                # Get the bound method
                handler_method = cast(Callable[P, bool | None], getattr(handler, method_name))
                # Call it
                res = handler_method(*args, **kwargs)
                if res is not None and not res:
                    # Ignore 'None' results
                    result = False
            except Exception:
                self._logger.exception("Error calling handler '%s'", handler)

        return result

    def __fire_binding_event(self, kind: int, field: str) -> None:
        """
        Triggers a BOUND or UNBOUND iPOPO event

        :param kind: Kind of event
        :param field: The injected field
        """
        if self._ipopo_service is not None:
            self._ipopo_service._fire_ipopo_event(kind, self.factory_name, self.name, field)

    def __set_binding(
        self, dependency: handlers_const.DependencyHandler, service: T, reference: ServiceReference[T]
    ) -> bool:
        """
        Injects a service in the component

        :param dependency: The dependency handler
        :param service: The injected service
        :param reference: The reference of the injected service
        :return: False if the component refused the injection
        """
        field = dependency.get_field()
        if not field:
            raise ValueError("Trying to bind a field with no name")

        if not self.__inject(field, dependency):
            return False

        # Call the component back
        self.safe_callback(constants.IPOPO_CALLBACK_BIND, service, reference)

        self.__safe_field_callback(
            field,
            constants.IPOPO_CALLBACK_BIND_FIELD,
            service,
            reference,
        )

        self.__fire_binding_event(constants.IPopoEvent.BOUND, field)
        return True

    def __inject(self, field: str, dependency: handlers_const.DependencyHandler) -> bool:
        """
        Sets the value of an injected field: before any call back when binding,
        after them when unbinding

        :return: False if the component refused the value (error logged)
        """
        try:
            setattr(self.instance, field, dependency.get_value())
        except Exception:
            self._logger.exception("Component '%s': error injecting field %s", self.name, field)
            return False
        return True

    def __update_binding(
        self,
        dependency: handlers_const.DependencyHandler,
        service: T,
        reference: ServiceReference[T],
        old_properties: dict[str, Any],
        new_value: bool,
    ) -> bool:
        """
        Calls back component binding and field binding methods when the
        properties of an injected dependency have been updated.

        :param dependency: The dependency handler
        :param service: The injected service
        :param reference: The reference of the injected service
        :param old_properties: Previous properties of the dependency
        :param new_value: If True, inject the new value of the handler
        :return: False if the component refused the new value
        """
        field = dependency.get_field()
        if not field:
            raise ValueError("Trying to update a field with no name")

        if new_value and not self.__inject(field, dependency):
            return False

        # Call the component back
        self.__safe_field_callback(
            field,
            constants.IPOPO_CALLBACK_UPDATE_FIELD,
            service,
            reference,
            old_properties,
        )

        self.safe_callback(constants.IPOPO_CALLBACK_UPDATE, service, reference, old_properties)
        return True

    def __unset_binding(
        self, dependency: handlers_const.DependencyHandler, service: T, reference: ServiceReference[T]
    ) -> None:
        """
        Removes a service from the component

        :param dependency: The dependency handler
        :param service: The injected service
        :param reference: The reference of the injected service
        """
        field = dependency.get_field()
        if not field:
            raise ValueError("Trying to unbind a field with not name")

        # Call the component back
        self.__safe_field_callback(
            field,
            constants.IPOPO_CALLBACK_UNBIND_FIELD,
            service,
            reference,
        )

        self.safe_callback(constants.IPOPO_CALLBACK_UNBIND, service, reference)

        # Update the injected field. If the component refuses the new value, the
        # handler has forgotten the service anyway: release it
        self.__inject(field, dependency)

        self.__fire_binding_event(constants.IPopoEvent.UNBOUND, field)

        # Unget the service
        self.bundle_context.unget_service(reference)
