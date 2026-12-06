.. _refcard_state_store:

Framework state store
#####################

Description
===========

The state store keeps in memory the values a bundle wants to find again after
it has been stopped and restarted, or updated (its module reloaded): a queue of
pending tasks, a cache, a counter...

The framework registers it itself, before starting the bundles, as a service
factory providing the ``pelix.framework.state_store`` specification
(:class:`~pelix.internals.statestore.StateStore`). Each bundle gets its own
view, kept under its symbolic name: the keys of a bundle never collide with the
ones of another bundle, and a bundle finds its values again after a restart or
an update, as its symbolic name doesn't change.

The values are only kept in memory, as long as the framework runs: nothing is
written to disk, and all the values are lost when the framework stops.

Usage
=====

A value is stored with a *version*, an integer chosen by the bundle, which
describes the format of the value. The reader gives the versions it accepts,
either as a single integer or as any container answering ``in`` (``range``,
``set``, ``list``...): a value of another version is ignored, as if it was
absent.

.. code-block:: python

    from typing import Any

    from pelix.constants import ActivatorProto, BundleActivator
    from pelix.framework import BundleContext
    from pelix.internals.statestore import StateStore, Stored

    # Version of the format of the stored tasks
    TASKS_VERSION = 2


    @BundleActivator
    class Activator(ActivatorProto):
        def __init__(self) -> None:
            self.tasks: list[Any] = []

        def start(self, context: BundleContext) -> None:
            ref = context.get_service_reference(StateStore)
            store = context.get_service(ref)

            # Formats 1 and 2 can be read by this version of the bundle
            stored: Stored[list[Any]] | None = store.pop("tasks", range(1, 3))
            if stored is not None:
                self.tasks = stored.value

        def stop(self, context: BundleContext) -> None:
            ref = context.get_service_reference(StateStore)
            context.get_service(ref).put("tasks", self.tasks, TASKS_VERSION)

The view provides four methods:

=================================== ===================================================
Method                              Description
=================================== ===================================================
``get(key, versions)``              Returns the value and its version (a ``Stored``),
                                    or ``None`` if it is absent, expired or of a
                                    version which is not accepted
``pop(key, versions)``              Same as ``get()``, then removes the value if it was
                                    returned
``put(key, value, version)``        Stores or replaces the value
``remove(key)``                     Removes the value, whatever its version
=================================== ===================================================

Expiration
==========

When a bundle stops, or is uninstalled, its values expire after a delay,
unless a bundle with the same symbolic name has started before the end of that
delay. The delay is only cancelled once the start succeeded: the activator can
read the state while it starts, but a start which fails leaves the delay
running, and an activator slower than what remains of the delay loses the
state.

The delay starts with the ``STOPPED`` bundle event, which the framework fires
once the activator ``stop()`` method has returned (even if it raised an
error) and the services of the bundle have been unregistered: the values
stored by ``stop()``, or by its components while they are invalidated, are
covered by the delay. An update stops then starts the bundle again, as in
:meth:`Bundle.update() <pelix.framework.Bundle.update>`, so the bundle finds
its state if the new module starts in time.

The delay is 30 seconds by default, and can be changed with the
``pelix.framework.state_store.delay`` framework property, read when the
framework starts: a number of seconds, as an integer, a float or a string.
``0`` keeps no state across a stop. A negative, non-numeric or ``NaN`` value
is ignored with a warning, and the default delay applies.

There is no timer: the expired values are removed at the next access to the
store or at the next bundle event. This keeps the store usable without
threads, for example under Pyodide.

Limits
======

* A bundle stopped longer than the delay loses its state.
* The values are kept as is, without copy nor serialization. After an update,
  an instance of a class defined by the bundle is still an instance of the
  class of the *old* module, not of the reloaded one. The version tells the
  reader whether it can use the value: change it whenever the format or the
  class of the value changes in a way the new code can't handle.
* A ``put()`` made by a bundle which is stopped, after its values have
  expired, creates a new set of values without expiration delay: they stay
  in memory until the framework stops, unless the bundle starts and stops
  again. The same goes for the values stored by a bundle whose first start
  failed. Store values from a running bundle only.
* The store is keyed by symbolic name: a bundle uninstalled then installed
  again with the same name, before the end of the delay, finds the values of
  the previous one.

API
===

.. autoclass:: pelix.internals.statestore.StateStore
   :members: get, pop, put, remove

.. autoclass:: pelix.internals.statestore.Stored
   :members: version, value
