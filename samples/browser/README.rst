iPOPO in a web browser
######################

A minimal page running Pelix and iPOPO under `Pyodide <https://pyodide.org>`_:

* ``greetings.py`` holds a provider whose ``@ComponentTask`` fetches
  ``greetings.json`` before its service is registered, and a consumer which
  shows the greetings in the page while the service is there;
* ``app.py`` starts the framework, from the event loop of the page;
* ``loader.js`` loads Pyodide and the iPOPO wheel, copies the Python files of
  the sample to the virtual file system and calls ``app.start()``.

Build the iPOPO wheel
=====================

From the root of the repository::

    uv build --wheel -o samples/browser/dist

The loader expects ``dist/ipopo-3.3.0-py3-none-any.whl`` next to the page
(``IPOPO_WHEEL`` in ``loader.js``, or the ``wheel`` query parameter).

Run
===

Any static HTTP server works. The one of Python 3.11+ gives the right content
types to the ``.mjs`` and ``.wasm`` files of Pyodide::

    python -m http.server 8000 --bind 127.0.0.1 --directory samples/browser

Then open http://127.0.0.1:8000/. The page loads Pyodide 314.0.8 from the
jsDelivr CDN, and shows the three greetings once the task has loaded them.

Query parameters of the page:

=================== ==========================================================
Parameter           Effect
=================== ==========================================================
``pyodide=<url>``   Folder of the Pyodide distribution, instead of the CDN
``wheel=<url>``     URL of the iPOPO wheel, instead of ``IPOPO_WHEEL``
``jspi=0``          Hides JavaScript Promise Integration before Pyodide loads,
                    as in a browser without it
=================== ==========================================================

To use a local copy of Pyodide, for example the ``pyodide`` npm package, put
it (or a symbolic link to it) in a ``pyodide`` folder next to the page, which
Git ignores, and open http://127.0.0.1:8000/?pyodide=pyodide/. The page must
load Pyodide from its own origin, or from a server sending CORS headers: the
loader imports ``pyodide.mjs`` as a module.

See the "iPOPO in a web browser" tutorial of the documentation for the
details.
