.. _refcard_ipopo_threading:

Threads and Component Callbacks
===============================

iPOPO runs the life cycle of a component in the thread which caused the
change: the caller of ``instantiate()`` or ``kill()``, or the thread which
registered, modified or unregistered a service the component requires.
The calls are synchronous: ``register_service()`` returns once the consumers
are bound, ``unregister()`` once they are unbound.
The exception is ``@Temporal``: when its service leaves without a replacement,
a ``threading.Timer`` thread invalidates the component and unbinds the service
once the timeout expired, under the lock of the component, and so unregisters
the services of the component from that thread.
A callback of a component calling the proxy of its ``@Temporal`` field while
the service is absent always waits until the timeout and raises a
``TemporalException``: a replacement is bound under the lock of the component,
which the callback holds, so the thread registering it waits for the end of
the callback. Do not call the proxy of an absent service from a callback.

Locks held during a callback
----------------------------

Each component has a lock, held while it changes state and while its callbacks
run (``@Validate``, ``@Invalidate``, ``@Bind``, ``@Update``, ``@Unbind``, the
field callbacks, ``@Modified``, ``@PostRegistration``, ``@PostUnregistration``,
``@ErrorHandler``), and while the iPOPO event listeners are notified of its
changes, except ``INSTANTIATED``. Only one thread at a time runs the callbacks
of a component.

A callback can run with more locks held by its thread:

* the lock of the iPOPO instances registry, when the change comes from
  ``instantiate()``, ``kill()``, ``invalidate()``, ``retry_erroneous()``, the
  departure of a factory, or the arrival or the departure of a handler
  factory;
* the lock of the factories registry, when the departure of a factory
  (``unregister_factory()`` or the stop of its bundle) kills its components
  (``instantiate()`` also holds it, with the previous one, while it calls the
  constructor of the component);
* the lock of the handler factories, when the arrival or the departure of a
  handler factory starts or kills the components waiting for it or using it;
* the locks of the components up the chain of events: a provider registers,
  modifies and unregisters its service with its own lock held, so the
  callbacks of its consumers run under the lock of the provider too;
* the lock of a ``@Property``, ``@HiddenProperty`` or ``@ServiceController``
  field, when the change comes from setting that field: its setter holds it
  while it takes the lock of the component (see below);
* the lock of a bundle, while it starts (its ``@Instantiate`` components are
  created and validated), stops (the components of its factories are killed)
  or is updated (both, then its auto-restart components are created again).

A callback calling the framework from its own thread is fine: those locks are
re-entrant. The deadlocks come from two threads which each hold a lock the
other one needs.

Known deadlocks
---------------

The following patterns can block two threads forever, without any error.
They have been reproduced, with the global interpreter lock (after a few
dozen to a few hundred cycles) and much faster on a free-threaded Python.

**An iPOPO call in a callback, while another thread mutates.**
A callback calls ``instantiate()``, ``kill()``, ``invalidate()``,
``retry_erroneous()`` or ``unregister_factory()`` (lock of the instances
registry), or ``register_factory()`` (lock of the factories registry), while
another thread holds that lock and waits for this component.
``register_factory()`` also instantiates the components the waiting list
holds for that factory: it can then deadlock with an ``instantiate()`` or an
``unregister_factory()`` called by a callback which already runs under the
lock of the instances registry (e.g. the ``@Validate`` of a component
started by ``instantiate()``).
For example, thread 1 calls ``kill("x")`` (or instantiates a provider whose
service reaches ``x``), and thread 2 handles a service event of ``x`` whose
``@Validate`` calls ``instantiate()``. Or thread 1 calls
``unregister_factory("F")``, which kills ``x``, and thread 2 handles a service
event of ``x`` whose ``@Bind`` calls ``register_factory()``.
iPOPO itself calls ``kill()`` from the callback which raised a
:class:`~pelix.constants.FrameworkException`.
The read methods only take a leaf lock: ``get_instances()``,
``get_instance_error()``, ``is_registered_instance()``,
``is_registered_factory()``, ``get_factories()``, ``get_factory_bundle()``,
``get_factory_details()``, ``get_instances_providing()`` and
``get_waiting_components()`` are safe. They can see the intermediate states
of a change made by another thread, e.g. a factory already unregistered while
its components are being killed; while a handler factory starts the components
which were waiting for it, the other threads still read them as waiting for
it. ``get_instance_details()`` and
``get_instance_properties()`` are safe too: they take the lock of the
component only when no other thread holds it, and read a busy component
without waiting for it, during its change. ``reconfigure()`` looks the
component up under that leaf lock, then waits for the lock of the component
(see below).

* Avoid creating or killing components from a callback: let iPOPO do it with
  ``@Instantiate`` and requirements.
* Otherwise, hand the call to another thread (a ``threading.Thread`` or a
  ``pelix.threadpool.ThreadPool``) and do not wait for it in the callback.

**A cycle in the dependency graph.**
The locks of two components are taken in the provider then consumer order.
As long as the graph of the requirements has no cycle and no callback sets a
field of a provider (see below), the components cannot block each other.
With a cycle, even through an optional requirement, two threads changing the
other dependencies of the components of the cycle can block each other:
e.g. ``A`` provides ``svc.a`` and requires ``svc.b``, ``B`` provides ``svc.b``
and requires ``svc.a``, and a dependency of ``A`` and one of ``B`` change at
the same time in two threads.
This includes a servlet requiring the HTTP service which binds the servlets.
A callback of ``A`` calling ``reconfigure("B")`` waits for the lock of ``B``
and adds the same kind of edge to the graph.

* Break the cycle: one side looks the service up when it needs it
  (``get_service_reference()`` then ``get_service()``) instead of requiring it,
  or both talk through a third component.
* Otherwise, change the dependencies of the components of the cycle from a
  single thread.

**Setting a property field from another thread.**
Each ``@Property``, ``@HiddenProperty`` and ``@ServiceController`` field has a
lock, created with the factory class and shared by all its components.
Setting it to a new value takes that lock, then the lock of the component;
reading it takes that lock too. A thread setting the field (e.g. in a
service method called by a server thread) and a callback of the component
reading it block each other. As the lock is shared, the two threads can also
work on two components of the factory: e.g. a thread sets the field of ``x1``,
which notifies a consumer, while a callback of that consumer reads the field
of ``x2``.

* Change a ``@Property`` or ``@HiddenProperty`` from such a thread with
  ``reconfigure()`` (with a dot before the name of a hidden one): it updates
  the value without taking the lock of the field.
* Otherwise, set the field only from the callbacks of its component, and let
  the callbacks of other components read a copy kept in a plain attribute.

Risky patterns
--------------

The following patterns hold a lock iPOPO does not know of, take a lock out of
its order, or wait outside of any lock: iPOPO cannot detect them, and they
block as soon as the other thread needs one of the locks held by the callback
(see above).

**Waiting for another thread in a callback.**
For example ``Thread.join()``, ``Event.wait()``, ``Future.result()`` or
``BundleContext.wait_registered()``.
The callback holds the lock of its component, and maybe the others listed
above: the awaited thread must not need any of them, i.e. it must not cause a
change of this component, of its providers or, when the callback comes from
``instantiate()`` or ``kill()``, of any component.
Start the work in another thread and return; get its result through a service
or an event.

**Setting a field of a provider in a callback.**
A callback calling a method of a provider which sets one of its ``@Property``,
``@HiddenProperty`` or ``@ServiceController`` fields takes the lock of the
provider after the one of the consumer, the reverse of the usual order.
Another thread changing a dependency of the provider at the same time blocks
with it, even without a cycle in the requirements.
Hand the call to another thread and do not wait for it in the callback.

**Holding your own lock while calling the framework.**
A listener (service, bundle or iPOPO listener) or any code called by a callback
which takes its own lock, while another thread holds that lock and calls the
framework (registers a service, sets a ``@Property`` field, instantiates a
component...). Service and iPOPO events are delivered in the thread which
caused them, under the locks of the components involved; the iPOPO
``REGISTERED`` events under the lock of the factories registry (and under the
lock of the bundle when it starts), ``UNREGISTERED`` under the ones of the
instances and factories registries, and ``INSTANTIATED`` under the one of the
instances registry when it comes from ``instantiate()`` or from the arrival of
a handler factory (then under the lock of the handler factories too).
Copy what is needed under your lock, release it, then call the framework.

**A service factory which takes a lock.**
``ServiceFactory.get_service()`` and ``unget_service()`` run with the lock of
the service registry held, which every service registration, unregistration
and lookup needs, and which a component takes under its own lock to register
or unregister its services and to get the ones it requires.
The factory must not wait for another thread which uses the service registry,
nor take the lock of a component: a factory which is a component must not set
one of its ``@Property``, ``@HiddenProperty`` or ``@ServiceController``
fields to a new value there, nor register, modify or unregister a service
a component requires.

**Starting or stopping a bundle or the framework in a callback.**
``Bundle.start()``, ``Bundle.stop()`` and ``Bundle.update()`` hold the lock of
the bundle while its activator runs, while the bundle listeners are notified
and while its components are created, validated or killed: calling them from a
callback adds that lock to the ones held by the callback.
``Framework.start()`` and ``Framework.stop()`` hold the lock of the framework
while all the bundles start or stop: a callback stopping the framework, or
raising a :class:`~pelix.constants.FrameworkException` asking for it, blocks
with a stop already running in another thread and waiting for its component.
Stop the framework from another thread and do not wait for it in the callback.

**Logging with the log service bundle.**
The ``pelix.misc.log`` bundle adds a handler to the root logger, which looks
for the bundle of each record with the lock of the bundles registry, under the
lock of that handler. ``install_bundle()`` imports the module of the bundle
with the lock of the bundles registry held: a module logging while it is
imported blocks with another thread logging at the same time.
The log listeners are called under the lock of the handler too.
Do not log at the module level of a bundle installed while that bundle runs.

**Updating its own configuration in a callback.**
The ``@RequiresConfiguration`` handler and the ConfigAdmin bridge reconfigure
a component with their own lock held, to apply the updates in order: a
callback of that component updating its own configuration
(``Configuration.update()``) blocks with an update running in another thread.

Checking the lock order in tests
--------------------------------

The iPOPO test suite has a lock order recorder, ``tests/lock_order.py``.
Started before the framework is created, it wraps the locks created by Pelix,
records the order in which each thread acquires them, and reports any cycle
with the creation sites of the locks and the first stack of each edge, even
when no deadlock happened during the test.
It does not track the locks created before it started, including the locks of
the ``@Property``, ``@HiddenProperty`` and ``@ServiceController`` fields,
created when the factory class is decorated (usually when its module is
imported): start it before importing the factory modules, or define the
factories after starting it, as the tests do.
Nor does it track the locks created outside of Pelix (the lock of a logging
handler, the import lock of Python).
``tests/ipopo/test_lock_order.py`` shows it catching the first two known
deadlocks above.
