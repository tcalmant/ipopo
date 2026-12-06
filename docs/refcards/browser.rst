.. _refcard_browser:

Pelix in a web browser
######################

Description
===========

Pelix and iPOPO run in a web page under `Pyodide <https://pyodide.org>`_, the
CPython interpreter compiled to WebAssembly. The page has a single thread and
its own event loop, provided by Pyodide: there is no socket server, no UDP and
no thread.

What works there: the framework (bundles, their updates, the service registry,
the filters), iPOPO and its handlers, the component tasks (see
:ref:`refcard_component_tasks`), the shell core and its commands (given streams
by the page), ConfigAdmin (in memory, or as JSON files on the virtual file
system), EventAdmin, the typed events, the log service and the security layer
(htpasswd, TOML policies, decorators).

Loading iPOPO
=============

iPOPO and its pure Python dependencies are given to Pyodide as wheels, served
by the application itself next to the Pyodide distribution. They are loaded
while Pyodide starts, without ``micropip`` nor a package index:

.. code-block:: javascript

    import { loadPyodide } from "/pyodide/pyodide.mjs";

    const wheels = [
      "/wheels/ipopo-3.3.0-py3-none-any.whl",
      // Only for the JSON-RPC transport of the remote services
      "/wheels/jsonrpclib_pelix-1.2.1-py2.py3-none-any.whl",
    ];
    const pyodide = await loadPyodide({
      indexURL: "/pyodide/",
      packages: wheels.map((path) => new URL(path, location.href).href),
    });
    await pyodide.runPythonAsync(`
    import pelix.framework
    framework = pelix.framework.create_framework(["pelix.ipopo.core"])
    framework.start()
    `);

``pyodide.loadPackage()`` takes the same URLs once Pyodide is loaded. Pyodide
doesn't check the dependencies of a wheel given by URL: the application lists
all of them. Nor does it check its compatibility: a wheel must be pure Python
(``none-any``), or built for the same Python and Emscripten versions
(``cp<pyversion>_emscripten_<em_version>_wasm32``), else it fails when imported
(``loadPackage()`` in the ``pyodide.d.ts`` of Pyodide 314.0.8).

The wheel of iPOPO is built with ``uv build --wheel``. The optional
dependencies with native code, such as ``bcrypt``, are not available unless
the Pyodide distribution provides them: an htpasswd file must then use the
``$5$``, ``$6$``, ``$apr1$`` or ``{SHA}`` schemes.

Threads and the event loop
==========================

The services which notify their listeners from a
:class:`~pelix.threadpool.ThreadPool` (ConfigAdmin, ``post()`` of EventAdmin,
the typed events, MQTT), the timer of ``@Temporal`` and the calls received by
the RSA XML-RPC provider use threads when they can start some. Without threads,
the pools run their tasks on the asyncio event loop instead, and the timers are
callbacks of that loop.

The framework property ``pelix.threads.available``
(:py:const:`~pelix.constants.PROP_THREADS_AVAILABLE`) chooses:

============= =================================================================
Value         Behavior
============= =================================================================
not set       Detected: no threads on an Emscripten build without pthreads,
              as Pyodide (:py:data:`pelix.threadpool.CAN_START_THREADS`)
``false``,    Event loop, even where threads could start
``0``,
``False``
``true``,     Threads, even where the detection says there are none
``1``,
``True``
============= =================================================================

The strings are read whatever their case and surrounding spaces. Any other
value is ignored, with a warning.

A pool without threads is bound to the event loop running when it starts: its
``start()`` raises a ``RuntimeError`` outside of a running loop. Tasks can then
be queued from any thread: they run on that loop. The same goes for the
``@Temporal`` dependencies, bound to the loop running when their component
starts. On the event loop, a pool:

* runs its tasks one after the other, in the order they were queued, on the
  next turns of the loop: never in the call which queues them;
* runs, at each turn, the tasks queued before that turn: those they queue wait
  for the next turn, so that the page stays responsive;
* runs the pending tasks itself when ``join()`` is called, without waiting:
  its timeout is ignored;
* drops the tasks still queued when it stops.

A task which takes long freezes the page and delays the next ones.

Limits
======

* **Blocking waits**: a wait for something only another thread or a later turn
  of the loop could bring never ends early. With a timeout, the page freezes
  until it expires; without one, it freezes for good. Coroutines use the
  asynchronous variants instead:

  ================================== ==========================================
  Blocking                           Asynchronous
  ================================== ==========================================
  ``FutureResult.result(timeout)``   ``await future.wait(timeout)``
  ``LogStream.get(timeout)``         ``await stream.get_async(timeout)``, or
                                     ``async for`` (:class:`~pelix.misc.AsyncLogStream`)
  any use of a ``@Temporal`` proxy   ``await proxy.__pelix_wait__(timeout)``
  ================================== ==========================================
* **JSPI and** ``time.sleep()``: Pyodide replaces ``time.sleep()`` by
  ``run_sync(asyncio.sleep())`` when ``can_run_sync()`` holds (``webloop.py`` of
  Pyodide), that is with JavaScript Promise Integration and a call stack entered
  through ``runPythonAsync()``, an ``async`` Python function or
  ``callPromising()`` (``pyodide.ffi.run_sync``). There, the other callbacks of
  the page run during the sleep: a synchronous callback which sleeps doesn't
  exclude them anymore, even while it holds a lock of the component. Elsewhere,
  as in a callback called by JavaScript, the sleep blocks the page.
* **No server**: the HTTP services (``pelix.http.basic``, ``pelix.http.basic_async``),
  the remote shell and the exporters of the remote services need a socket server.
* **No discovery**: multicast, mDNS, Redis, ZooKeeper and etcd3 need UDP or TCP
  sockets, which no browser API provides.
* **Remote services**: a page imports services (XML-RPC, JSON-RPC with the
  ``jsonrpclib-pelix`` wheel, Jabsorb, RSA XML-RPC) through a synchronous
  ``XMLHttpRequest``, the default HTTP client under Pyodide (see the HTTP client
  section of :ref:`refcard_remote_services`). The browser applies its own
  rules: same origin or CORS, no timeout on the main thread of the page. With
  CORS, the ``text/xml`` and ``application/json-rpc`` content types are not
  "CORS-safelisted" (Fetch Standard, 2.2.2): each call is preceded by an
  ``OPTIONS`` preflight request (Fetch Standard, 4.1 and 4.8), which the server
  must accept. A page can't export services: it has no HTTP server.
* **MQTT**: the ``paho-mqtt`` wheel can be loaded, but it opens its WebSocket
  over a socket, and runs its loop in a thread.
* **FileInstall** watches folders from threads: it is not available.

API
===

.. autofunction:: pelix.threadpool.threads_available
   :no-index:
