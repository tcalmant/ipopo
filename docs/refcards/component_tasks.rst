.. _refcard_component_tasks:

Component tasks
###############

Description
===========

A component can depend on an asynchronous preparation before it is validated:
open a session, sign in, read a remote resource... The ``@ComponentTask``
decorator declares the ``async def`` method run as the *task* of the
component, on the event loop of a *runner* service.

The task starts once the dependencies of the component are injected, and the
component stays *INVALID* until the task says it is ready. The task can go on
after that, for example to read a stream: it is cancelled when the component
is invalidated or killed, and iPOPO doesn't wait for its end.

This works the same way under CPython, with or without the GIL, and under
Pyodide, where the page has a single thread and its own event loop.

Usage
=====

The task method takes a ``ready`` function. Calling it tells the component
can be validated; its result can be awaited to go on only once the validation
is over, and gives ``True`` if the component is then valid. A task which
returns without calling ``ready()`` was a preparation: the component is
validated at its end.

.. code-block:: python

    from pelix.ipopo.decorators import ComponentFactory, ComponentTask, Provides, Requires


    @ComponentFactory("session-factory")
    @Provides("sample.session")
    @Requires("_config", "sample.config")
    class Session:
        @ComponentTask
        async def _run(self, ready):
            session = await open_session(self._config)
            try:
                # The service is registered once the validation is over
                await ready()
                await session.read_forever()
            finally:
                # Runs after the invalidation, without the dependencies
                await session.close()

A task which raises an exception, or which is cancelled by something else than
iPOPO, makes its component *ERRONEOUS*.

A class declares one task at most: decorating two of its methods raises a
``FactoryManipulationError``. A task declared by a child class replaces the
task of its parent, whatever the names of the methods. The task method is
looked up by its name on the component: an override of the task method of the
parent, decorated or not, is the one which runs. A child factory given
``excluded=["ipopo.task"]`` doesn't inherit the task of its parent, nor do its
own children, unless they declare one.

Installation
============

Two bundles are needed besides iPOPO:

* ``pelix.ipopo.handlers.task``, the handler of the decorator. Without it, the
  components of a factory with a task stay in the waiting list.
* a runner, chosen by the host:

  * ``pelix.ipopo.runners.loop`` runs the tasks on the event loop running in
    the thread which starts the bundle: a Pyodide page, or an application
    started from a coroutine. It must be started from that loop.
  * ``pelix.ipopo.runners.threaded`` runs an event loop in its own thread, for
    the applications which don't have one. The transitions asked by the tasks
    are applied by a pool of four threads, never on the loop thread.

When the runner service goes away, the tasks are cancelled and their
components invalidated, then started again on another runner if there is one.

Serialization
=============

The next task of a component name starts only once the previous one has
ended, clean up included, whatever the runners of both tasks: a component
killed then instantiated again under the same name never has two tasks at
once. The waiting reasons of the component say when its task waits for the end
of a previous one.

Grace delay
===========

A cancelled task has a *grace delay* to end. Past this delay, the runner logs
where the task is stuck and cancels it again, with a delay twice as long, and
so on: its successors keep waiting for it.

The delay is 5 seconds by default. The component property ``task.grace``
(:py:const:`~pelix.ipopo.constants.IPOPO_TASK_GRACE`) sets it for a component,
the framework property ``pelix.ipopo.task.grace``
(:py:const:`~pelix.ipopo.constants.IPOPO_TASK_DEFAULT_GRACE`) sets the default
one. The value is a number of seconds, as an integer, a float or a string;
``inf`` never complains. An invalid, negative or NaN value is replaced by the
default one, with a warning.

The threaded runner gives its tasks the grace delay to end when it stops, then
abandons them: their successors, on another runner, are then released.

Waiting reasons
===============

The ``waiting`` entry of
:meth:`~pelix.ipopo.constants.IPopoService.get_instance_details`, also printed
by the ``instance`` shell command, tells why a component with a task is not
valid yet:

======================================== ==========================================================
Reason                                   Meaning
======================================== ==========================================================
``no runner service``                    No runner bundle is started
``task not submitted: ...``              The component is erroneous, another handler is invalid,
                                         or nothing happened since its invalidation
``task not started: ...``                The previous task of the component name may still be
                                         running, e.g. its clean up
``task not ready``                       The task runs and hasn't called ``ready()`` yet
======================================== ==========================================================

Limits
======

* The clean up of a task is detached: it runs after the invalidation of its
  component, whose dependencies may already be gone.
* ``ready()`` must be called from the task, on the loop of its runner.
* The tasks still cleaning up are known to the handler through the framework
  state store (see :ref:`refcard_state_store`): a handler bundle stopped
  longer than the expiration delay of the store loses them, and the next task
  of a component name may then overlap with its predecessor.
* The serializer kept in the state store is used by the next versions of the
  handler bundle after an update. Its version, ``SERIALIZER_VERSION`` in
  ``pelix.ipopo.handlers.task``, must change whenever the signature or the
  meaning of its ``submit()`` method, or of the ``cancel()`` method of its
  handles, changes.
* Under Pyodide with JSPI, a synchronous callback which calls
  ``time.sleep()`` lets the other tasks of the page run meanwhile: the lock of
  the component doesn't exclude them anymore, and a task can kill the
  component in the middle of its validation. Don't sleep in a synchronous
  callback of a component with a task.

API
===

.. autofunction:: pelix.ipopo.decorators.ComponentTask
   :no-index:

.. autoclass:: pelix.ipopo.runners.AsyncRunner
   :members: submit, call_sync, drain

.. autoclass:: pelix.ipopo.runners.TaskHandle
   :members: cancel
