.. _refcard_http_async:

Asynchronous HTTP Service
=========================

The HTTP asynchronous service is an enhanced version of the :ref:`HTTP service <refcard_http>`,
based on `aiohttp <https://docs.aiohttp.org/en/stable/>`_.
It supports both synchronous and asynchronous servlets, keeping compatibility
with the existing HTTP service.

.. important:: The HTTP asynchronous service implementation requires the
   `aiohttp` package to be installed.

   For example, use: ``pip install aiohttp`` to install it.


The asynchronous HTTP service adds support for asynchronous servlets, allowing
the implementation of long-running operations like Server Sent Events and Websockets.


Configuration properties
------------------------

The asynchronous HTTP service supports the same properties as the basic HTTP
service, described in :ref:`its reference card <refcard_http>`:

=============================== ========= ========================================
Property                        Default   Description
=============================== ========= ========================================
pelix.http.address              127.0.0.1 The address the HTTP server is bound to
pelix.http.port                 8080      The port the HTTP server is bound to
pelix.http.debug                False     If set, error pages sent to the clients
                                          contain the stack trace of the error
pelix.http.max_body_size        1048576   Maximum size, in bytes, of the body of a
                                          request. A request with a bigger body is
                                          answered with a 413 error code. A value
                                          lesser than or equal to 0 removes the
                                          limit, an invalid one gives the default
                                          (the previous limit in an update)
pelix.http.socket_timeout       60        Seconds a client can stop reading the
                                          answer of a servlet before its
                                          connection is cut, freeing the thread of
                                          a synchronous servlet. A file sent by
                                          ``send_file()`` must be read by blocks
                                          of 1 MiB within that time. A value
                                          lesser than or equal to 0 removes the
                                          timeout. The other timeouts of the
                                          connections are left to ``aiohttp``
pelix.http.case_sensitive_paths True      If set, servlet paths are matched
                                          case-sensitively, as URI paths are
                                          defined to be. Unset it to restore the
                                          folding of earlier releases
pelix.http.executor_size        5         Number of threads running the
                                          synchronous servlets: it bounds the
                                          synchronous servlets handling a request
                                          at once, and one less of them can
                                          stream their response at once (one if
                                          there is a single thread). As many
                                          threads check the passwords, apart from
                                          them
pelix.http.write_queue_size     262144    Bytes a synchronous servlet streaming
                                          its response can write ahead of the
                                          event loop before waiting for it: it
                                          bounds the memory held for a slow
                                          client
=============================== ========= ========================================

.. versionadded:: 3.3.0
   ``pelix.http.executor_size``: the executor had 5 threads.
   ``pelix.http.write_queue_size``.

.. versionadded:: 3.2.3
   ``pelix.http.case_sensitive_paths``.

Request paths are normalized exactly as they are by the synchronous service:
see :ref:`its reference card <refcard_http>`.
Both services now give the router the same raw request target, so they agree on
the path a servlet is given.

.. versionchanged:: 3.2.3
   The asynchronous service used to route on the path ``aiohttp`` had already
   decoded, while the synchronous one routed on the raw target. The two could
   therefore resolve the same request differently.

Instantiation
-------------

The asynchronous HTTP service factory provided by the ``pelix.http.basic_async``
bundle is named ``pelix.http.service.async.factory``.

Here is a snippet that starts a HTTP server component, named ``http-server``,
which only accepts local clients on port 9000:

.. code-block:: python

    from pelix.framework import FrameworkFactory
    from pelix.ipopo.constants import use_ipopo

    # Start the framework
    framework = FrameworkFactory.get_framework()
    framework.start()
    context = framework.get_bundle_context()

    # Install & start iPOPO
    context.install_bundle('pelix.ipopo.core').start()

    # Install & start the basic HTTP service
    context.install_bundle('pelix.http.basic_async').start()

    # Instantiate a HTTP service component
    with use_ipopo(context) as ipopo:
       ipopo.instantiate(
           'pelix.http.service.async.factory', 'http-server',
           {'pelix.http.address': 'localhost',
            'pelix.http.port': 9000})

This code starts an HTTP server which will be listening on port 9000 and the
HTTP service will be ready to handle requests.
As no servlet service has been registered, the server will only return 404
errors.


API
---

Asynchronous HTTP service
^^^^^^^^^^^^^^^^^^^^^^^^^

The asynchronous HTTP service provides the same :ref:`http_service_api`
interface as the synchronous service.

Synchronous Servlet service
^^^^^^^^^^^^^^^^^^^^^^^^^^^

This service is compatible with the synchronous servlets of the HTTP service.
See :ref:`refcard_http` for more information on the synchronous servlets.

A synchronous servlet is handled in a thread pool, but it runs in a copy of the
context (see :mod:`contextvars`) of the request which triggered it: a context
variable set before the dispatch is visible to ``do_GET()`` and the like.
What the servlet sets stays in that copy: it reaches neither the event loop nor
the next request handled by the same thread.

.. versionchanged:: 3.2.3
   The context variables of the request used to be dropped, the servlet running
   in whatever context the worker thread of the pool happened to hold.

The body written by a synchronous servlet is buffered up to 64 KiB: a small
answer gets a computed ``Content-Length`` header, and an error page can still
replace it if the servlet fails. From that size, or as soon as the servlet calls
``get_wfile().flush()``, the headers and the body written so far are sent, then
the next writes are queued for the event loop, which sends them while the
servlet goes on. Once 256 KiB wait in that queue, a write waits for the client
to read: the memory held for a slow client stays bounded. While the queue isn't
empty, the client must read a whole queue within ``pelix.http.socket_timeout``,
or its connection is cut and the servlet gets a
``TimeoutError``: a client reading a few bytes at a time would otherwise hold a
thread of the executor. As a streamed response holds its thread until the client
read it, at most ``pelix.http.executor_size`` minus one responses are streamed at
once, which leaves a thread to the other requests: the write starting one more
raises an ``OSError`` and the client gets a 503 error code with a
``Retry-After: 5`` header, even if the servlet catches it. A write failing in the
event loop, because the client left, is reported (as a ``ConnectionAbortedError``)
by the next write, by
``flush()``, which waits for the queue to be sent, or when the servlet returns.
If the servlet fails after that point, the connection is closed: the client gets
an incomplete answer instead of an error page.

.. versionchanged:: 3.3.0
   The whole body of a synchronous servlet used to be kept in memory and sent
   once the servlet returned.

Asynchronous Servlet service
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

To use the whiteboard pattern, an asynchronous servlet can be registered as a
service providing the ``pelix.http.servlet.async`` specification.
It must also have a valid ``pelix.http.path.async`` property, or it will be ignored.

A service providing both the ``pelix.http.servlet`` and the
``pelix.http.servlet.async`` specifications is handled as an asynchronous
servlet on the paths of its ``pelix.http.path`` property too: its
``do_async_<VERB>`` coroutines answer in the event loop, and its ``do_<VERB>``
methods answer the verbs it only has in synchronous form. The synchronous HTTP
service only uses its ``do_<VERB>`` methods.

.. versionchanged:: 3.3.0
   A service providing both specifications was synchronous on the paths of
   ``pelix.http.path``.

Like for synchronous servlets, the binding methods described below have a
``parameters`` argument, which represents a set of properties of the server,
given as a dictionary.
Some parameters can also be given when using the
:meth:`~HTTPService.register_servlet` method, with the ``parameters`` argument.

In any case, the following entries must be set by all implementations of the
HTTP service and can't be overridden when register a servlet.
Note that their content and liability is implementation-dependent:

* ``http.address``: the binding address (*str*) of the HTTP server;
* ``http.port``: the real listening port (*int*) of the HTTP server;
* ``http.https``: a boolean flag indicating if the server is listening
  to HTTP (False) or HTTPS (True) requests;
* ``http.name``: the name (*str*) of the server. If the server is an iPOPO
  component, it should be the instance name;
* ``http.extra``: an implementation dependent set of properties.
* ``http.async``: a boolean flag indicating if the servlet is asynchronous
  (True) or synchronous (False). This is set automatically by the HTTP service
  when registering the servlet.

Like a synchronous one, an asynchronous servlet can override the
``pelix.http.max_body_size`` property of the HTTP service for the requests it
handles, either as a service property, next to ``pelix.http.path.async``, or in
the ``parameters`` argument of :meth:`~HTTPService.register_servlet`.
The limit applies to the
:meth:`~pelix.http.AbstractAsyncHTTPServletRequest.read_data` method: a servlet
reading the raw stream given by
:meth:`~pelix.http.AbstractAsyncHTTPServletRequest.get_rfile` has to bound what
it reads itself.

.. versionadded:: 3.2.2
   The ``pelix.http.max_body_size`` entry.

An asynchronous servlet for the Pelix HTTP service has the following methods:

.. py:class:: pelix.http.AsyncServlet
   :module:

   These are the methods that the HTTP service can call in a servlet. Note that
   it is not necessary to implement them all: the service has a default
   behaviour for missing methods.

   .. py:method:: accept_binding(path: str, parameters: dict[str, Any]) -> bool | None

      This method is called before trying to bind the servlet.
      If it returns False, the servlet won't be bound to the server.
      This allows a servlet service to be bound to a specific server.

      If this method doesn't exist or returns None or anything else but False,
      the calling HTTP service will consider that the servlet accepts to be
      bound to it.

      :param str path: The path of the servlet in the server
      :param dict parameters: The parameters of the server

   .. py:method:: bound_to(path: str, parameters: dict[str, Any]) -> bool | None

      This method is called when the servlet is bound to a path.
      If it returns False or raises an Exception, the registration is aborted.

      :param str path: The path of the servlet in the server
      :param dict parameters: The parameters of the server

   .. py:method:: unbound_from(path: str, parameters: dict[str, Any]) -> None

      This method is called when the servlet is bound to a path.
      The parameters are the ones given in :meth:`~HttpServlet.accept_binding`
      and :meth:`~HttpServlet.bound_to`.

      :param str path: The path of the servlet in the server
      :param dict parameters: The parameters of the server

   .. py:method:: do_async_XXX(request: ~pelix.http.AbstractAsyncHTTPServletRequest, response: ~pelix.http.AbstractAsyncHTTPServletResponse) -> None

      Each request is handled by the coroutine call ``do_async_XXX`` where ``XXX`` is
      the name of an HTTP method (``do_async_GET``, ``do_async_POST``, ``do_async_PUT``,
      ``do_async_HEAD``, ...).

      If it raises an exception, the server automatically sends an HTTP 500
      error page.
      In nominal behaviour, the method must use the ``response`` argument to
      send a reply to the client.

      :param request: A :class:`~pelix.http.AbstractAsyncHTTPServletRequest`
                        representation of the request
      :param response: The :class:`~pelix.http.AbstractAsyncHTTPServletResponse`
                        object to use to reply to the client

Asynchronous HTTP request
^^^^^^^^^^^^^^^^^^^^^^^^^

Each request method has a request helper argument, which implements the
:class:`~pelix.http.AbstractAsyncHTTPServletRequest` abstract class.

.. autoclass:: pelix.http.AbstractAsyncHTTPServletRequest
   :members: get_command, get_client_address, get_header, get_headers, get_path, get_query,
               get_prefix_path, get_sub_path, get_rfile, read_data

Asynchronous HTTP response
^^^^^^^^^^^^^^^^^^^^^^^^^^

Each request method also has a response helper argument, which implements the
:class:`~pelix.http.AbstractAsyncHTTPServletResponse` abstract class.

.. autoclass:: pelix.http.AbstractAsyncHTTPServletResponse
   :members: set_response, set_header, is_header_set, setup_sse, end_headers, get_wfile,
               write, send_sse, send_content

Write a servlet
---------------

This snippet shows how to write a component providing the servlet service:

.. code-block:: python

    from pelix.http import AsyncServlet, HTTP_SERVLET_ASYNC_PATH, \
         AbstractAsyncHTTPServletRequest, AbstractAsyncHTTPServletResponse
    from pelix.ipopo.decorators import ComponentFactory, Property, Provides, \
        Requires, Validate, Invalidate, Unbind, Bind, Instantiate

    @ComponentFactory(name='simple-async-servlet-factory')
    @Instantiate('simple-servlet')
    @Provides(AsyncServlet)
    @Property('_path', HTTP_SERVLET_ASYNC_PATH, "/servlet")
    class SimpleAsyncServletFactory:
      """
      Simple servlet factory
      """
      def __init__(self):
          self._path = None

      def bound_to(self, path, params):
          """
          Servlet bound to a path
          """
          print("Bound to", path)
          return True

      def unbound_from(self, path, params):
          """
          Servlet unbound from a path
          """
          print("Unbound from", path)
          return None

      async def do_async_GET(self,
            request: AbstractAsyncHTTPServletRequest,
            response: AbstractAsyncHTTPServletResponse):
          """
          Handle a GET
          """
          await response.send_content(200, "Hello, Async World!", mime_type="text/plain")


To test this snippet, install and start this bundle and the HTTP service bundle
in a framework, then open a browser to the servlet URL.
If you used the HTTP service instantiation sample, this URL should be
http://localhost:9000/servlet.

Server-Sent Events (SSE) Endpoint
---------------------------------

Server-Sent Events (SSE) allow servers to push updates to clients over HTTP and
are supported by the asynchronous HTTP service.

An SSE endpoint can be implemented by an asynchronous servlet in a
``do_async_XXX`` method (usually, ``do_async_GET``):

1. Call the :py:func:`~pelix.http.AbstractAsyncHTTPServletResponse.setup_sse` method to set up the response for SSE.
   By default, this method will fail if the client doesn't explicitly request SSE by setting the
   ``Accept: text/event-stream`` header.
   You can set the ``strict`` parameter to ``False`` to bypass this check.
2. Call the :py:func:`~pelix.http.AbstractAsyncHTTPServletResponse.end_headers` method to finalize the headers.
3. Use the :py:func:`~pelix.http.AbstractAsyncHTTPServletResponse.send_sse` method to send events to the client.

Here is an example of an SSE endpoint:

.. code-block:: python

    from pelix.http import AsyncServlet, HTTP_SERVLET_ASYNC_PATH, \
         AbstractAsyncHTTPServletRequest, AbstractAsyncHTTPServletResponse
    from pelix.ipopo.decorators import ComponentFactory, Provides, Property

    @ComponentFactory()
    @Provides(AsyncServlet)
    @Property("_path", HTTP_SERVLET_ASYNC_PATH, "/sse")
    class SSEServlet(AsyncServlet):
        async def do_async_GET(self, request: AbstractAsyncHTTPServletRequest, response: AbstractAsyncHTTPServletResponse):
            response.setup_sse()
            await response.end_headers()

            for i in range(5):
                await response.send_sse(f"Message {i}", event="update")
                await asyncio.sleep(1)


WebSocket Server Endpoints
--------------------------

Pelix also supports WebSocket server endpoints through the ``pelix.http.websocket.handler`` specification.
To create a WebSocket handler, inherit from the :py:class:`~pelix.http.AbstractWebSocketHandler` abstract class and implement the required methods.


.. autoclass:: pelix.http.AbstractWebSocketHandler
   :members: ws_accept, ws_open, ws_binary, ws_message, ws_close, ws_error

.. autoclass:: pelix.http.WebSocketSession
   :members: send_text, send_binary, close, get_client_address, submit_text, submit_binary, submit_close

Here is an example:

.. code-block:: python

    from pelix.http import AbstractWebSocketHandler, HTTP_WEBSOCKET_PATH, \
         AbstractAsyncHTTPServletRequest, WebSocketSession
    from pelix.ipopo.decorators import ComponentFactory, Provides, Property

    @ComponentFactory()
    @Provides(AbstractWebSocketHandler)
    @Property("_path", HTTP_WEBSOCKET_PATH, "/ws")
    class SampleWebSocketHandler(AbstractWebSocketHandler):
        async def ws_open(self, session: WebSocketSession, request: AbstractAsyncHTTPServletRequest):
            print("WebSocket connection opened")

        async def ws_message(self, session: WebSocketSession, message: str):
            print("Received message:", message)
            await session.send_text(f"Echo: {message}")

        async def ws_close(self, session: WebSocketSession, code: int, reason: str):
            print("WebSocket connection closed")

Checks on the upgrade request
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The upgrade request goes through the same checks as any request, before the handler is looked up:
``pelix.http.allowed_hosts`` (a refused ``Host`` gets a 403) and ``pelix.http.cors.enforce`` (a foreign ``Origin``
gets a 403). Browsers send ``Origin`` on a WebSocket upgrade, and aiohttp does not check it: without
``pelix.http.cors.enforce`` a page of any site can open the socket.

A session cookie, or any other proof of identity, is checked in ``ws_accept()``, which reads the headers of the
request (``await request.get_header("Cookie")``). Returning ``False`` refuses the upgrade with a 400.

Sending from another thread
^^^^^^^^^^^^^^^^^^^^^^^^^^^

``send_text()``, ``send_binary()`` and ``close()`` are coroutines of the event loop of the server. A component
running in another thread uses ``submit_text()``, ``submit_binary()`` or ``submit_close()`` instead: they hand
the coroutine to the loop with :py:func:`asyncio.run_coroutine_threadsafe` and return a
:py:class:`concurrent.futures.Future`. Keep the ``WebSocketSession`` given to ``ws_open()`` and forget it in
``ws_close()``. A closed session makes the future raise ``OSError``.

When the HTTP service stops, it closes the open sessions with the code 1001 (going away) and waits up to two
seconds for the answer of each peer.
