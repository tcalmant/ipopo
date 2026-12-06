(tutorial_pyodide)=

# iPOPO in a web browser

:::{admonition} Authors
Thomas Calmant
:::

## Introduction

[Pyodide](https://pyodide.org) is CPython compiled to WebAssembly: it runs
Python code in a web page. Pelix and iPOPO are pure Python, so they run there
too: a page can install bundles, instantiate components, bind services and
show them in the page.

A page is not a process like the others, though: it has a single thread, the
event loop of the page drives everything, and the browser gives no socket.
This tutorial shows how to load iPOPO in a page, how to prepare components
asynchronously with the *component tasks*, and what works or not there.

The runnable sample of this tutorial is in the `samples/browser` folder of the
repository: see its `README.rst` to build and serve it.

## What works

- The framework: bundles, their updates, the service registry and its
  filters, the [framework state store](../refcards/state_store.rst).
- iPOPO and its handlers, including the
  [component tasks](../refcards/component_tasks.rst).
- The shell core and its commands, given streams by the page.
- ConfigAdmin (in memory, or JSON files on the virtual file system),
  EventAdmin, the typed events and the log service.
- The security layer (htpasswd files, TOML policies, decorators).
- The import of remote services from an HTTP server (see below).

The services which use threads elsewhere (thread pools, `@Temporal` timers)
run on the event loop of the page instead (see below).

## Loading iPOPO

iPOPO is given to Pyodide as a wheel, built from the repository with:

```bash
uv build --wheel
```

Pyodide loads wheels by URL, either while it starts (the `packages` option of
`loadPyodide()`) or later (`pyodide.loadPackage()`), without `micropip` nor a
package index. Both take the same list of names or URLs (the `packages`
option and `loadPackage()` in the `pyodide.d.ts` file of Pyodide 314.0.8):

```javascript
import { loadPyodide } from "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/pyodide.mjs";

const pyodide = await loadPyodide({
  indexURL: "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/",
  packages: [new URL("dist/ipopo-3.3.0-py3-none-any.whl", location.href).href],
});
```

Pyodide doesn't resolve the dependencies of a wheel given by URL: the page
lists all the wheels it needs. iPOPO only needs `jsonrpclib-pelix` for the
JSON-RPC transport of the remote services: add its wheel to the list in that
case. The optional dependencies with native code, such as `bcrypt`, are only
available if the Pyodide distribution provides them.

The page must load `pyodide.mjs` from its own origin, or from a server
sending CORS headers: a JavaScript module is always fetched in CORS mode (HTML
Standard, "fetch a single module script").

## Starting the framework

The framework must be started from the event loop of the page, that is from
code run by `pyodide.runPythonAsync()`, or from a coroutine: the runner of the
component tasks and the thread pools without threads bind themselves to the
loop running when they start.

```python
from pelix.framework import create_framework


async def start():
    framework = create_framework(
        (
            "pelix.ipopo.core",
            # The @ComponentTask handler and the runner of the tasks
            "pelix.ipopo.handlers.task",
            "pelix.ipopo.runners.loop",
            # The bundles of the application
            "greetings",
        )
    )
    framework.start()
    return framework
```

The bundles of the application can be packaged as a wheel too, or written to
the virtual file system of Pyodide (`pyodide.FS.writeFile()`) in a folder
added to `sys.path`, as the sample does.

## Component tasks

A component often needs an asynchronous preparation before it can provide its
service: fetch a resource, open a session... In a page, nothing may block the
event loop while waiting for it. The `@ComponentTask` decorator declares the
`async def` method run as the task of the component, on the event loop: the
component stays invalid until the task calls `ready()`, or returns.

```python
from pyodide.http import pyfetch

from pelix.ipopo.decorators import ComponentFactory, ComponentTask, Instantiate, Provides


@ComponentFactory("greetings-provider-factory")
@Provides("sample.browser.greetings")
@Instantiate("greetings-provider")
class GreetingsProvider:
    def __init__(self):
        self._greetings = []

    @ComponentTask
    async def _load(self, ready):
        response = await pyfetch("greetings.json")
        response.raise_for_status()
        self._greetings = await response.json()

        # The component can now be validated: wait for its service to be registered
        await ready()

    def get_greetings(self):
        return list(self._greetings)
```

If the fetch fails, the task raises an exception and the component becomes
erroneous. If the component is invalidated or killed meanwhile, the task is
cancelled. The consumers of the service are bound as usual, once the service
is registered.

The details (inheritance, serialization of the tasks of a component name,
grace delay, waiting reasons) are in the
[component tasks reference card](../refcards/component_tasks.rst).

## The event loop instead of threads

Pyodide can't start threads: `Thread.start()` raises a `RuntimeError` on an
Emscripten build without pthreads. The framework property
`pelix.threads.available` tells the services whether they can use threads:

- not set, it is detected (no threads under Pyodide);
- `false` forces the event loop, even where threads could start;
- `true` forces threads.

Without threads, the thread pools of ConfigAdmin, EventAdmin, the typed events
and MQTT run their tasks on the event loop of the page, one after the other,
on its next turns; the timer of `@Temporal` is a callback of the loop; the RSA
XML-RPC provider runs the calls it receives in place.

A wait which only another thread could end never ends early in a page: it
freezes it until its timeout. A coroutine uses the asynchronous variants
instead:

| Blocking                         | Asynchronous                                                     |
| -------------------------------- | ---------------------------------------------------------------- |
| `FutureResult.result(timeout)`   | `await future.wait(timeout)`                                     |
| `LogStream.get(timeout)`         | `await stream.get_async(timeout)`, or `async for`                |
| any use of a `@Temporal` proxy   | `await proxy.__pelix_wait__(timeout)`                            |

With JavaScript Promise Integration (JSPI), Pyodide replaces `time.sleep()`
by a sleep which lets the other callbacks of the page run, but only when the
call stack has been entered through an asynchronous call: elsewhere, it blocks
the page. Don't count on it, and don't sleep in a callback of a component.

## Remote services from the page

A page can import remote services (XML-RPC, JSON-RPC, Jabsorb, RSA XML-RPC)
exported by a Pelix framework running on a server. The importers send their
requests through the `HttpClient` service with the best ranking, or through
the default client of the platform: under Pyodide, `XhrHttpClient`, a
synchronous `XMLHttpRequest`, so that the proxies keep their synchronous
methods. A host can register its own client (extra headers, a gateway...).

The browser applies its own rules to those requests:

- the server must be on the origin of the page, or allow it with CORS;
- with CORS, the `text/xml` and `application/json-rpc` content types are not
  "CORS-safelisted": each call is preceded by an `OPTIONS` preflight request,
  which the server (or a reverse proxy in front of it) must answer (Fetch
  Standard, sections 2.2.2, 4.1 and 4.8);
- a synchronous request has no timeout on the main thread of the page.

Serving the page from the HTTP service of the framework which exports the
services avoids CORS altogether.

## Limits

- No server: the HTTP services, the remote shell and the exporters of remote
  services need a socket server.
- No discovery: multicast, mDNS, Redis, ZooKeeper and etcd3 need sockets.
- MQTT: `paho-mqtt` opens its WebSocket over a socket and runs its loop in a
  thread.
- FileInstall watches folders from threads.
- A long synchronous callback freezes the page: move long work to a task.

## See also

- The [Pelix in a web browser](../refcards/browser.rst) reference card
- The [component tasks](../refcards/component_tasks.rst) reference card
- The [framework state store](../refcards/state_store.rst) reference card
- The [remote services](../refcards/remote_services.rst) reference card
