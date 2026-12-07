.. _refcard_component:
.. module:: pelix.ipopo

iPOPO Components
================

A component is an object with a life-cycle, requiring services and providing
ones, and associated to properties.
The code of a component is reduced to its functional purpose:
its life-cycle, dependencies, etc. are handled by iPOPO.
In iPOPO, a component is an instance of component factory, *i.e.* a Python
class manipulated with the iPOPO decorators.

Life-cycle
----------

.. image:: ../_static/component_lifecycle.png
   :alt: iPOPO component life-cycle graph
   :width: 40%

The component life cycle is handled by an instance manager created by the
iPOPO service.
This instance manager will inject control methods, run-time dependencies,
and will register the component services.
All changes will be notified to the component using the callback methods it
decorated.

============ ==================================================================
State        Description
============ ==================================================================
INSTANTIATED The component has been instantiated. Its constructor has been called and the control methods have been injected
VALIDATED    All required dependencies have been injected. All services provided by the component will be registered right after this method returned
KILLED       The component has been invalidated and won't be usable again
ERRONEOUS    The component raised an error during its validation. It is not destroyed and a validation can be retried manually
============ ==================================================================

A state transition is never interrupted: if a callback or a handler changes a
dependency of the component during its validation, its invalidation or its
destruction (e.g. ``@Invalidate`` unregisters a service the component consumes,
or a lost dependency is replaced), the life cycle check it causes is delayed
until the end of the transition: ``@Validate`` never runs inside
``@Invalidate``, and a component being killed is never validated again.

A component killed during its own ``@Validate`` (by itself, or by a call it
makes in the same thread) is invalidated then killed at once: ``@Invalidate``
is called before ``@Validate`` returns, to clean up what it started, the
``INVALIDATED`` and ``KILLED`` events are sent, and the services of the
component are never registered. ``@Validate`` is not interrupted, and what it
starts after the kill is not cleaned up: it can check that
``is_registered_instance()`` of the iPOPO service still returns ``True`` for
the name of its component before going on.
A :class:`~pelix.constants.FrameworkException` raised by ``@Validate`` still
kills the component without calling ``@Invalidate``.

At the end of a validation, the delayed check can only invalidate the component,
if it lost a required dependency during ``@Validate`` (or
``@PostRegistration``) and is still ``VALID``. A component invalidated during
its validation, e.g. by a listener of its ``VALIDATED`` event or by a consumer
of its service, stays ``INVALID``, and the ``VALIDATED`` event is only sent if
the component is still valid once its services are registered.

When the service of a dependency goes away and a replacement is bound during
``@Invalidate``, the old service is unbound first (``@Unbind``), then the
component is validated again with the replacement.

In the other cases, the check delayed during an invalidation is replayed only
if iPOPO invalidated the component because its requirements were not all
satisfied, and they all are at the end of the invalidation (the dependency came
back). The component is then validated again right after ``@Invalidate``
returned. The check is never replayed after an explicit invalidation
(``ipopo.invalidate()``), which leaves the component ``INVALID`` whatever its
``@Invalidate`` changes, nor when the component is being killed or fails its
validation.

A replayed check is not replayed again: a component whose validation always
removes a required dependency that its ``@Invalidate`` brings back is validated
a second time at most, then stays ``INVALID`` with a warning until the next
event.

The callbacks run in the thread which caused the change, with the lock of the
component held: see :ref:`refcard_ipopo_threading` for what they can safely do
when several threads use the framework.

Why a component is not valid
****************************

``get_instance_details()`` explains the state of a component with plain data
(strings, lists and dictionaries, usable as JSON):

* ``unsatisfied``: the requirements which are not valid, each with its
  ``field``, ``specification``, ``specifications``, ``filter``, ``optional``
  and ``aggregate``. They are the reason why an ``INVALID`` component is not
  validated
* ``error``: for an ``ERRONEOUS`` component, the ``type`` and the ``message``
  of the exception raised by the validation callback (``None`` otherwise).
  ``error_trace`` still gives the formatted traceback
* ``dependencies[field]["valid"]``: the state of each requirement handler

``get_instance_error()`` returns the exception object itself, e.g. to read a
reason code carried by an attribute of the exception. It keeps the traceback
and its frames alive until the next validation attempt or the death of the
component.

``get_instances_providing(specification)`` lists, as plain data, the components
whose factory provides a specification with their state: a provider which is
``ERRONEOUS`` is not the same problem as no provider. An
``IPopoEvent.ERRONEOUS`` event is sent to the listeners when a component goes
to that state.

``get_factory_details()["services"]`` lists the specifications provided by the
components of a factory. The shell commands ``ipopo.instance`` and
``ipopo.factory`` print the same information.

Long waits on component locks
*****************************

The transitions and callbacks of a component run under a lock of their own.
Two threads can block each other on those locks (for example two components
which require each other's services, while their other dependencies change in
two threads), or a callback can wait for a thread which waits for the
component: the threads then hang without any error.

The ``pelix.ipopo.lock_wait_warning`` framework property makes such a case
visible. It is disabled by default: set it to a number of seconds, e.g. ``5``
(the default lock timeout of Apache Felix SCR). A thread which then waits for
the lock of a component longer than that logs a single warning on the logger
of the component (``InstanceManager-<name>``): the waiting thread, the
component name, the thread holding the lock and the stacks of both threads
(of all the other threads if the holder is unknown). The thread then keeps
waiting: nothing is abandoned, and an info message tells when it finally got
the lock. While the diagnostic is on, logging handlers must neither take
component locks nor call iPOPO: the waiting thread holds the lock of the handler
while logging, so a holder logging through it would never release the component.

The property is read when the iPOPO service starts: a number of seconds, as an
integer, a float or a string. An absent, ``0`` or negative value disables the
diagnostic. A non-numeric value (a boolean included), ``NaN`` or an integer
too large for a float is ignored with a warning, and the diagnostic stays
disabled. When enabled, a free lock is still taken without any timeout: the
diagnostic adds a few tenths of a microsecond each time the lock is taken
(about twice the cost of the plain lock), and nothing when it is disabled.

API
---

iPOPO components are handled through the iPOPO core service, which can itself
be accessed through the Pelix API or the utility context manager
:meth:`~pelix.ipopo.constants.use_ipopo`.
The core service provides the ``pelix.ipopo.core`` specification.

.. autofunction:: pelix.ipopo.constants.use_ipopo

   The following snippet shows how to use this method::

      from pelix.ipopo.constants import use_ipopo

      # ... considering "context" being a BundleContext object
      with use_ipopo(context) as ipopo:
          # use the iPOPO core service with the "ipopo" variable
          ipopo.instantiate("my.factory", "my.component",
                            {"some.property": [1, 2, 3], "answer": 42})

      # ... out of the "with" context, the iPOPO service has been released
      # and shouldn't be used


Here are the most commonly used methods from the iPOPO core service to handle
components and factories:

.. autoclass:: pelix.ipopo.constants.IPopoService
   :members: get_instances, get_instance_details, get_factories,
             get_instance_error, get_instances_providing, get_factory_details, instantiate, kill, retry_erroneous

Listening to components events
******************************

The iPOPO service can be used to register to component events, using the
following methods:

.. autoclass:: pelix.ipopo.constants.IPopoService
   :noindex:
   :members: add_listener, remove_listener

A component listener must implement the following interface:

.. autoclass:: pelix.ipopo.constants.IPopoEventListener
   :members:

The ``IPopoEvent.BOUND`` and ``IPopoEvent.UNBOUND`` events are sent each time a
service is injected in, or removed from, a field of a component. The field is
given by ``IPopoEvent.get_field()``. With 40 chained components, the cost of
these events is not measurable (about 2.8 ms for the whole cascade, with or
without them).


A word on Data classes
----------------------

These indications have to be taken into account when using iPOPO decorators on
`data classes <https://peps.python.org/pep-0557/>`_.

Important notes
***************

* **All** fields of the Data Class **must** have a default value.
  This will let the ``@dataclass`` decorator generate an ``__init__`` method
  without explicit arguments, which is a requirement for iPOPO.

* If the ``init=False`` argument is given to ``@dataclass``, it is necessary to
  implement your own ``__init__``, defining all fields, otherwise generated
  methods like ``__repr__`` won't work.

Good to know
************

* Injected fields (``@Property``, ``@Requires``, ...) will lose the default
  value given in the class definition, in favor to the ones given to the iPOPO
  decorators. This is due to the redefinition of the fields by those decorators.
  Other fields are not touched at all.
* The ``@dataclass`` decorator can be used before or after the iPOPO decorators


iPOPO Waiting List
------------------

iPOPO provides a utility service to register components to a waiting list, which
will try to instantiate them when a new iPOPO component factory or a new iPOPO
handler is available.
This is useful for software using a composition described in a configuration
file: add an instant to the list and let iPOPO instantiate it when possible.

This feature is provided by the ``pelix.ipopo.waiting`` bundle, which must be
installed and active. Note that the ``pelix.ipopo.core`` bundle can be installed
and started later: the waiting list will try to instantiate components as
soon as the iPOPO service is found.

To use the iPOPO waiting list, get the :class:`pelix.ipopo.constants.IPopoWaitingList`
service (or by its name: ``pelix.ipopo.waiting_list``) which provides the
following methods:

.. autoclass:: pelix.ipopo.constants.IPopoWaitingList
   :members:
