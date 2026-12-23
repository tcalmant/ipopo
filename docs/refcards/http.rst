.. _refcard_http:
.. module:: pelix.http

HTTP Service
============

The HTTP service is a basic servlet container, dispatching HTTP requests to the
handler registered for the given path.
A servlet can be a simple class or a component, registered programmatically to
the HTTP service, or a service registered in the Pelix framework and
automatically registered by the HTTP service.

.. note:: Even if it borrows the concept of *servlets* from Java, the Pelix
   HTTP service doesn't follow the OSGi specification.
   The latter inherits a lot from the existing Java APIs, while this is an
   uncommon way to work in Python.

The basic implementation of the HTTP service is defined in ``pelix.http.basic``.
It is based on the HTTP server available in the standard Python library
(see `http.server <https://docs.python.org/3/library/http.server.html>`_).
Future implementations might appear in the future Pelix implementations, based
on more robust requests handlers.


Configuration properties
------------------------

All implementations of the HTTP service must support the following properties:

=============================== ========= ========================================
Property                        Default   Description
=============================== ========= ========================================
pelix.http.address              127.0.0.1 The address the HTTP server is bound to
pelix.http.port                 8080      The port the HTTP server is bound to
pelix.http.debug                False     If set, error pages sent to the clients
                                          contain the stack trace of the error,
                                          and the 404 page lists the registered
                                          servlet paths
pelix.http.max_body_size        1048576   Maximum size, in bytes, of the body of a
                                          request. A request with a bigger body is
                                          answered with a 413 error code. A value
                                          lesser than or equal to 0 removes the
                                          limit, an invalid one gives the default
                                          (the previous limit in an update)
pelix.http.socket_timeout       60        Timeout, in seconds, of the sockets
                                          handling the requests. A client which
                                          takes longer to send its request gets a
                                          408 error code. A value lesser than or
                                          equal to 0 removes the timeout, an
                                          invalid one gives the default
pelix.http.case_sensitive_paths True      If set, servlet paths are matched
                                          case-sensitively, as URI paths are
                                          defined to be. Unset it to restore the
                                          folding of earlier releases
pelix.http.allowed_hosts        (auto)    Host names accepted in the ``Host``
                                          header, as a list or a comma-separated
                                          string. Other requests, or requests
                                          without ``Host``, get a 403 error code.
                                          An entry without port matches any port.
                                          If not set, a server bound to a
                                          loopback address accepts ``localhost``,
                                          ``127.0.0.1`` and ``[::1]``, and another
                                          server checks nothing. If empty, the
                                          header is not checked
pelix.http.proxy.trusted        (none)    Addresses or networks (CIDR) of the
                                          reverse proxies believed when they
                                          send ``X-Forwarded-For`` and
                                          ``X-Forwarded-Proto``. They give the
                                          client address, and tell if it used
                                          HTTPS (the ``Origin`` check needs it).
                                          The proxy must keep the ``Host``
                                          header. Ignored for other peers
pelix.http.cors.enforce         True      If set, a request with an ``Origin``
                                          header which is neither the server's
                                          own origin nor allowed by the CORS
                                          policy gets a 403 error code, and no
                                          servlet is called (see :ref:`http_cors`)
pelix.http.auth.required        False     If set, requests must carry valid
                                          credentials (see :ref:`http_auth`)
pelix.http.auth.realm           Pelix     Protection space given in the
                                          authentication challenges
=============================== ========= ========================================

.. versionadded:: 3.2.2
   ``pelix.http.max_body_size`` and ``pelix.http.socket_timeout``.

   Before that release, the body of a request was read without any size limit,
   and a request without a ``Content-Length`` header blocked its handling
   thread until the client closed the connection.

.. versionadded:: 3.2.3
   ``pelix.http.case_sensitive_paths``.

.. versionadded:: 3.3.0
   ``pelix.http.allowed_hosts`` and ``pelix.http.cors.enforce``.

   A page of another site can post a form to a server it can reach (for
   example one listening on ``127.0.0.1``), and a hostile name can be rebound
   to the address of the server: without those two properties, the servlets
   handle such requests, the browser only hiding the response from the page.
   ``pelix.http.cors.enforce`` is on by default, whatever the address of the
   server. ``pelix.http.allowed_hosts`` only has a default for a server bound
   to a loopback address: a server bound to another address should list its
   names in it.

   Behind a reverse proxy which gives its own ``Host`` header (the public
   name), add that name to ``pelix.http.allowed_hosts``. The pages of other
   origins calling the server need a CORS policy (see :ref:`http_cors`), or
   ``pelix.http.cors.enforce`` set to ``False``.

.. note:: ``pelix.http.socket_timeout`` is only applied by the synchronous HTTP
   service.

   The asynchronous service accepts the property, as it is common to all the
   implementations, but leaves the timeouts of the connections to ``aiohttp``.

.. note:: The two services don't listen on the same addresses for a host name
   resolving to several ones, like ``localhost`` (``127.0.0.1`` and ``::1``).

   The synchronous service listens on the first address of
   ``pelix.http.address`` only. An IPv6 socket also accepts IPv4 there (dual
   stack): bound to ``::``, it serves both families.

   The asynchronous service listens on each address of the name, as
   ``aiohttp``'s ``TCPSite`` does, each IPv6 socket accepting IPv6 only
   (``IPV6_V6ONLY``): bound to ``::``, it doesn't serve IPv4. With a random
   port (``0``), it listens on the first address only, as a port is drawn per
   socket. ``get_access()`` gives the address of the first socket.

.. _http_host_checks:

Host checks and configuration updates
-------------------------------------

Since 3.3.0, a server bound to a loopback address (the default) refuses the
requests whose ``Host`` header is not ``localhost``, ``127.0.0.1`` or
``[::1]``, and a server bound to another address (``0.0.0.0``, a LAN address)
logs a warning at start if ``pelix.http.allowed_hosts`` is not set: it is open
to DNS rebinding. Set the property to the names the clients use, or to an empty
string to accept any ``Host`` without the warning.

Steps to migrate from 3.2:

* behind a reverse proxy which keeps the public ``Host`` header (as required
  with ``pelix.http.proxy.trusted``), add the public name to
  ``pelix.http.allowed_hosts``, e.g. ``app.example.com, localhost``: the server
  answers 403 to the requests forwarded by the proxy otherwise;
* list the names of a server bound to another address, e.g. its host name and
  the names the remote services peers use;
* give a CORS policy to the pages of other origins which call the server (see
  :ref:`http_cors`), or set ``pelix.http.cors.enforce`` to ``False``.

``pelix.http.allowed_hosts``, ``pelix.http.cors.enforce``,
``pelix.http.proxy.trusted``, ``pelix.http.max_body_size``,
``pelix.http.socket_timeout`` and the ``pelix.http.auth.*`` properties apply to
the running server when the component is reconfigured, for example by
:ref:`ipopo_configadmin` with the default ``reconfigure`` update policy: the
next requests use them, without restarting the server. An invalid host or proxy
list or body size in such an update keeps the previous one, with a warning: the
other properties of the update still apply. The address, the port,
the TLS and the session properties are only read when the server starts: the
running server keeps its previous values, with a warning, unless the
configuration uses the ``restart`` update policy. The warning is given once per
new value, and the properties of the component show the values in use, not the
configured ones.

Here is an HTTP service managed by ConfigurationAdmin (with the
``pelix.services.configadmin`` and ``pelix.ipopo.configadmin`` bundles), whose
allowed names are then updated live:

.. code-block:: python

   from pelix.ipopo.constants import (
       IPOPO_CONFIG_FACTORY_NAME,
       IPOPO_CONFIGADMIN_FACTORY_PID,
       IPOPO_INSTANCE_NAME,
   )

   config = config_admin.create_factory_configuration(IPOPO_CONFIGADMIN_FACTORY_PID)
   properties = {
       IPOPO_CONFIG_FACTORY_NAME: pelix.http.FACTORY_HTTP_BASIC,
       IPOPO_INSTANCE_NAME: "http-server",
       pelix.http.HTTP_SERVICE_ADDRESS: "0.0.0.0",
       pelix.http.HTTP_SERVICE_PORT: 8080,
   }
   config.update(properties)

   # Later: only accept the names of the machine
   config.update({**properties, pelix.http.HTTP_ALLOWED_HOSTS: "server.example.com, localhost"})

The same update from the Pelix shell (``pelix.shell.configadmin`` bundle):

.. code-block:: text

   $ config.update pelix.ipopo.component-3d5b0f6e-... pelix.http.allowed_hosts=server.example.com,localhost

.. _http_windows_rebind:

Restart on the same port, on Windows
------------------------------------

On Windows, both implementations reserve their port with
``SO_EXCLUSIVEADDRUSE``, instead of the ``SO_REUSEADDR`` used elsewhere, which
would let another socket bind the port in use. The async implementation
creates its listening sockets itself for that, as ``asyncio`` sets no option on
them on Windows. Microsoft documents the cost of
that option for a server (`SO_EXCLUSIVEADDRUSE socket option`_): once its
listening socket is closed, another exclusive socket can't bind the port
(``WSAEADDRINUSE``) until the connections it accepted are no longer active.
Closing a connection socket isn't enough: the system still sends the buffered
data and the closing message, then waits for the closing message of the peer.
Microsoft gives no duration: the connection stays active as long as its data is
not acknowledged, and a peer announcing a zero-size window can keep it forever.

Microsoft's advice is a graceful shutdown of each connection: ``shutdown`` of
the sending side, then ``recv`` until zero bytes, which "avoids the problem
associated with port reuse". The basic implementation does so when it stops
(``pelix.utilities.close_gracefully()``), for the connections it closes from
then on: all of them within 1 second from the start of the stop
(``pelix.utilities.GRACEFUL_CLOSE_TIMEOUT``), after which a connection is
closed anyway. While the server runs, its connections are closed as before,
without waiting for the peer.

For a connection still closing at the restart, the server tries its bind
(``pelix.utilities.retry_bind()``) up to 5 times, 0.5 second apart
(``pelix.utilities.BIND_ATTEMPTS`` and ``pelix.utilities.BIND_RETRY_DELAY``):
it starts if the port is released within 2 seconds, otherwise it fails with the
last error. Each try closes the socket which failed and binds a new one, with
the same options: neither Microsoft nor Python documents a new bind of a socket
after a failed one. Against a peer which never ends its side, only another
port or a later restart help. The async implementation retries its bind the
same way, but its connections are closed by ``aiohttp``, without the graceful
shutdown.

Microsoft doesn't list TIME_WAIT among the causes. ``TcpTimedWaitDelay`` (120
seconds by default) is the time a socket *pair* can't be reused after its close
(`TcpTimedWaitDelay`_), which goes for the side closing first, and the graceful
shutdown it recommends has the server close first. On other platforms, the bind
is done once, and ``SO_REUSEADDR`` binds over the connections in TIME_WAIT.

.. note:: On Windows, before Python 3.14.11 and 3.15.3, the event loop of
   ``asyncio`` (the proactor) closes the listening socket of a server when a
   client resets a connection the server has not accepted yet
   (`CPython issue gh-93821`_): the asynchronous HTTP service then stops
   accepting connections until it is restarted. The only trace is the
   "Accept failed on a socket" error on the ``asyncio`` logger. Python 3.14.11
   and 3.15.3 fix it; 3.11 to 3.13 don't get the fix, as they only receive
   security updates. On Windows, run the asynchronous service with one of the
   fixed versions. The synchronous service doesn't use ``asyncio`` and isn't
   concerned.

.. _SO_EXCLUSIVEADDRUSE socket option: https://learn.microsoft.com/windows/win32/winsock/so-exclusiveaddruse
.. _TcpTimedWaitDelay: https://learn.microsoft.com/biztalk/technical-guides/settings-that-can-be-modified-to-improve-network-performance
.. _CPython issue gh-93821: https://github.com/python/cpython/issues/93821

Request paths
-------------

Before a servlet is looked for, the path of a request is normalized: its query
string is removed, it is percent-decoded, its repeated slashes are collapsed
and its ``.`` and ``..`` segments are resolved.
A request whose path holds a control character, or resolves above the root, is
answered with a 400 error code and never reaches a servlet.

The same normalized path is used to find the servlet and to compute what
:meth:`~pelix.http.AbstractHTTPServletRequest.get_path` and
:meth:`~pelix.http.AbstractHTTPServletRequest.get_sub_path` return, so the
router and the servlet can never disagree about what was requested.

Servlet paths are matched **case-sensitively**: ``/admin`` and ``/Admin`` are
two different resources, as RFC 3986 defines them to be.

.. versionchanged:: 3.2.3
   Paths used to be matched after being lowered, and were neither decoded nor
   resolved. A servlet was given the original path while the server routed on
   the folded one, so a check made on the path a servlet received could be
   evaded by changing its case.

.. warning:: A decoded path segment never holds a separator, but it can hold
   anything else the client encoded.

   A servlet mapping a segment onto a file system, a database key or another
   name space still has to validate it. The server normalizes the structure of
   the path; it cannot know what a segment means to the servlet.

.. warning:: ``pelix.http.debug`` must be kept unset in production.

   A stack trace describes the server: the paths of its files, the packages it
   uses and the data it was handling. By default, the error page only gives an
   error ID, which allows to find the details of the error in the logs of the
   server.

   The same goes for the paths of the registered servlets: by default, the 404
   page doesn't list them, as they would tell any client what the server
   exposes.

Instantiation
-------------

The HTTP bundle defines a component factory which name is
implementation-dependent.
The HTTP service factory provided by Pelix/iPOPO is
``pelix.http.service.basic.factory``.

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
    context.install_bundle('pelix.http.basic').start()

    # Instantiate a HTTP service component
    with use_ipopo(context) as ipopo:
       ipopo.instantiate(
           'pelix.http.service.basic.factory', 'http-server',
           {'pelix.http.address': 'localhost',
            'pelix.http.port': 9000})

This code starts an HTTP server which will be listening on port 9000 and the
HTTP service will be ready to handle requests.
As no servlet service has been registered, the server will only return 404
errors.


.. _http_cors:

Cross-Origin Resource Sharing (CORS)
------------------------------------

A browser only lets a script read the response to a request sent to another
origin (scheme, host and port) if the server allows it, with the
``Access-Control-*`` headers defined by the
`CORS protocol <https://fetch.spec.whatwg.org/#http-cors-protocol>`_.

By default, the HTTP services don't send any of those headers: a script loaded
from another origin can't read their responses. Both the basic and the
asynchronous HTTP services apply a CORS policy when one is given, either for
the whole server or per servlet:

* **for the whole server**, with a :class:`CorsHandler` service. The
  ``pelix.http.cors`` bundle provides the ``pelix.http.cors.factory`` component
  factory (:data:`FACTORY_HTTP_CORS`), configured with the properties below.
  The HTTP services bind the best ranked CORS handler service, if any;
* **per servlet**, with the same properties set on the servlet service, or in
  the parameters of :meth:`~HTTPService.register_servlet`. A servlet declares
  its own policy by setting ``pelix.http.cors.origins``: its policy then
  replaces the one of the CORS handler service for the requests it handles.

=============================== ======= ========================================
Property                        Default Description
=============================== ======= ========================================
pelix.http.cors.origins         (none)  Origins allowed to read the responses.
                                        ``*`` allows any origin, an empty list
                                        none
pelix.http.cors.methods         (all)   Methods allowed in cross-origin
                                        requests. If not set, the method
                                        announced by a preflight is allowed
pelix.http.cors.headers         (all)   Request headers allowed in cross-origin
                                        requests. If not set, the headers
                                        announced by a preflight are allowed
pelix.http.cors.expose_headers  (none)  Response headers a script can read, in
                                        addition to the CORS-safelisted ones
pelix.http.cors.credentials     False   If set, requests can carry credentials
                                        (cookies, ``Authorization``, ...)
pelix.http.cors.max_age         (none)  Time, in seconds, a browser can cache
                                        the result of a preflight
=============================== ======= ========================================

List properties accept a list of strings or a comma-separated string.

The HTTP services then behave as follows, for requests carrying an ``Origin``
header on a path covered by a policy:

* a **preflight request** (an ``OPTIONS`` request with an
  ``Access-Control-Request-Method`` header) is answered by the HTTP service
  itself, even if no servlet is registered on its path: ``204`` with the
  ``Access-Control-Allow-*`` headers if the policy accepts it, else ``403``.
  The ``do_OPTIONS`` method of the servlet is not called;
* the response to **any other request** gets the ``Access-Control-Allow-Origin``
  header (and the other ones of the policy) if the policy accepts its origin,
  including the error pages (400, 404, 413, 500, ...) and the WebSocket
  handshakes. A header the servlet set itself is kept as is.

With ``pelix.http.cors.enforce`` (the default), a request whose origin is
neither the one of the server nor accepted by the policy gets a 403 error code,
and the servlet is not called. Without it, a refused origin doesn't prevent the
request from being handled: CORS is enforced by the browser, which won't let
the script read the response. In both cases, it doesn't protect the server
against a client which ignores it, as only browsers send ``Origin``.

The remote services servlets (dispatcher, JSON-RPC, Jabsorb-RPC, XML-RPC) only
accept a JSON or XML ``Content-Type`` (``pelix.http.check_content_type()``): a browser
asks the CORS policy with a preflight request before sending them anything.

When credentials are allowed, the origin of the request is always sent back
instead of ``*``, as browsers refuse credentials with a wildcard. A
``Vary: Origin`` header is then added so that caches don't mix the responses
sent to different origins.

.. warning:: Allowing credentials lets the allowed origins send requests on
   behalf of the users of the server, with their cookies. Only allow the origins
   you trust.

For example, to allow a web application served from another host to call the
servlets of an HTTP service:

.. code-block:: python

    context.install_bundle("pelix.http.cors").start()

    with use_ipopo(context) as ipopo:
        ipopo.instantiate(
            "pelix.http.cors.factory",
            "cors-policy",
            {
                "pelix.http.cors.origins": ["https://app.example.com"],
                "pelix.http.cors.headers": ["Content-Type", "Authorization"],
                "pelix.http.cors.credentials": True,
                "pelix.http.cors.max_age": 600,
            },
        )

A :class:`CorsHandler` service can also be written to give a different policy
to different paths, as each of its methods is given the path of the request:

.. autoclass:: CorsHandler
   :members:

.. versionadded:: 3.2.3

.. _http_static:

Static files
------------

The ``pelix.http.static`` bundle provides the ``pelix.http.static.factory``
component factory (:data:`FACTORY_HTTP_STATIC`): a servlet serving the files
of a folder, like the assets of a web interface. It answers the ``GET`` and
``HEAD`` methods and is configured with the properties below, read when the
component is validated.

=============================== ========== ======================================
Property                        Default    Description
=============================== ========== ======================================
pelix.http.path                 (none)     Path of the servlet
pelix.http.path.async           (none)     Path of the servlet as an asynchronous
                                           servlet only: the synchronous HTTP
                                           service ignores it
pelix.http.static.root          (none)     Folder to serve. The component is not
                                           valid without it
pelix.http.static.index         index.html File served for a request on a folder.
                                           An empty value answers those requests
                                           with a 404 error code
pelix.http.static.headers       (none)     Headers added to the responses of the
                                           served files (dictionary), e.g. a
                                           ``Content-Security-Policy`` for files
                                           written by third parties
pelix.http.static.charset       utf-8      Charset declared for the ``text/*``
                                           files. An empty value declares none
pelix.http.static.follow_links  False      Follow the symbolic links and Windows
                                           junctions instead of hiding them
pelix.http.static.links_outside False      Followed links can lead out of the
                                           folder, e.g. to a disk mounted
                                           elsewhere
pelix.http.static.mime_types    (none)     Files mapping extensions to MIME
                                           types, in the ``mime.types`` format of
                                           Apache (string or list)
pelix.http.static.types         (none)     Extension to MIME type (dictionary),
                                           over the other tables
pelix.http.static.precompressed (none)     Content codings of the precompressed
                                           variants to look for (``br``,
                                           ``gzip``, ``zstd``: string or list,
                                           in order of preference)
=============================== ========== ======================================

Only the regular files inside the folder are served: a path with a hidden
segment (starting with a dot), a FIFO or a device (never opened) or a folder
without its index file is answered with a 404 error code, and folders are never
listed. A request on a folder without its trailing slash is redirected to it,
so that the relative links of its index file work, unless there is no index
file: it is then answered as a missing file.

By default, a path holding a symbolic link (or a Windows junction) is answered
with a 404 error code, wherever the link is in the path. When links are
followed, their target must still be inside the folder, unless
``pelix.http.static.links_outside`` is set, and must not hold a hidden segment.
On POSIX systems, each segment of the path (once resolved, when links are
followed) is opened relatively to its parent without following a link, so a
link can't be swapped in while the path is checked. Windows can't do that: the
path is checked before and after the file is opened, which doesn't see a link
swapped in and out meanwhile.

The MIME type and the content encoding come from the extension of the file,
with the table of the :mod:`mimetypes` module of Python (not the files of the
host, like ``/etc/mime.types``), then the ``pelix.http.static.mime_types``
files and the ``pelix.http.static.types`` table. A file without a known type
is sent as ``application/octet-stream``. A compressed file, like
``app.js.gz``, is sent with the type of its content and its encoding in the
``Content-Encoding`` header.

With ``pelix.http.static.precompressed``, the servlet looks for a variant of
the requested file compressed beforehand, named after it with the suffix of
the coding (``app.js.br``, ``app.js.gz``, ``app.js.zst``), checked like the
file itself. The variant accepted by the client with the highest weight of its
``Accept-Encoding`` header is sent, the configured order deciding between
equal weights, with its ``Content-Encoding`` and the type of the file. A
variant older than the file is ignored, so that a file updated without its
variants is never served stale. The answers then carry a
``Vary: Accept-Encoding`` header, and each variant has its own entity tag.
The servlet never compresses a file itself.

The component is both a synchronous and an asynchronous servlet, so
``pelix.http.path`` is enough on both HTTP services. On the asynchronous one,
it opens the file in the event loop, then lets the loop send it with the
``sendfile`` system call
(:meth:`~pelix.http.AbstractAsyncHTTPServletResponse.send_file`), without
copying it and without holding a thread of the service. On the synchronous one,
the file is sent the same way from the thread of the request
(:meth:`~pelix.http.AbstractHTTPServletResponse.send_file`). Both fall back to
blocks copied by Python when ``sendfile`` can't be used, as over TLS.

.. warning:: Opening the files in the event loop stalls the whole asynchronous
   HTTP service while a file system is slow to open them: every request and
   WebSocket waits for a network mount which hangs. Serve such a folder from
   the basic HTTP service, or copy it on a local disk.

The responses carry a strong
``ETag``, built from the modification time in nanoseconds and the size of the
file, and the ``Last-Modified`` header. The conditional headers
``If-Match``, ``If-None-Match``, ``If-Modified-Since`` and
``If-Unmodified-Since`` are evaluated as RFC 9110 requires. A ``GET`` request
for a single range of bytes is answered with a 206 code; requests for several
ranges get the whole file. ``If-Range`` only accepts the entity tag: a date at
the second is a weak validator.

.. code-block:: python

    context.install_bundle("pelix.http.static").start()

    with use_ipopo(context) as ipopo:
        ipopo.instantiate(
            "pelix.http.static.factory",
            "web-assets",
            {"pelix.http.path": "/static", "pelix.http.static.root": "/srv/app/static"},
        )

The servlet can also be registered without iPOPO:

.. autoclass:: pelix.http.static.StaticFilesServlet

.. versionadded:: 3.3.0

.. _http_auth:

Authentication
--------------

Both the basic and the asynchronous HTTP services authenticate the requests
with the :ref:`security layer <refcard_security>`. The work is split in two:

* an :class:`HttpAuthenticator` service extracts the credentials from the
  request, for an authentication scheme. The ``pelix.http.auth`` bundle provides
  the ``pelix.http.auth.basic.factory`` component factory
  (:data:`FACTORY_HTTP_AUTH_BASIC`), for the HTTP Basic scheme;
* the ``pelix.security`` services check them and resolve the groups and roles of
  the user, e.g. with an ``.htpasswd`` file. The ``pelix.security.core`` bundle
  must be started.

When the HTTP service has no authenticator bound and no requirement set, nothing
changes: requests are handled as anonymous.

Otherwise, for each request:

* credentials presented by the client are always checked, even if the resource
  doesn't require them. Wrong or malformed credentials are refused with a
  ``401`` error;
* if the resource requires authentication (``pelix.http.auth.required``, set on
  the HTTP service or on the servlet), a request without credentials is refused
  with a ``401`` error, carrying the challenges of the authenticators in its
  ``WWW-Authenticate`` header. When the HTTP service requires it, unknown paths
  get the same answer rather than a ``404``, so that an unauthenticated client
  can't tell which paths exist;
* the servlet is called as the authenticated subject (or as the anonymous
  one): it gets it with :func:`pelix.security.get_current_subject`, and the
  :mod:`pelix.security.decorators` can be applied to its methods. An
  :class:`~pelix.security.AuthenticationRequired` error raised by the servlet
  becomes a ``401`` with the challenges, so that the client can retry with
  credentials, and an :class:`~pelix.security.AccessDenied` error becomes a
  ``403``.

A servlet can override the requirement of the HTTP service in both directions,
e.g. to publish a health check on a protected server, or to protect a single
servlet on a public one. If authentication is required but no authenticator is
bound, all the requests are refused: a resource doesn't become public because
its authenticator is gone.

CORS preflight requests are answered before the authentication, as browsers
never send credentials in them (see :ref:`http_cors`).

.. warning:: The Basic scheme sends the password in clear text, only encoded:
   only use it over HTTPS. The HTTP service logs a warning when it receives
   credentials over plain HTTP.

For example, to protect all the servlets of an HTTP service with the users of an
``.htpasswd`` file, except those of a public servlet:

.. code-block:: python

    for name in ("pelix.security.core", "pelix.security.htpasswd", "pelix.http.auth"):
        context.install_bundle(name).start()

    with use_ipopo(context) as ipopo:
        ipopo.instantiate(
            "pelix.security.htpasswd.factory",
            "users",
            {"pelix.security.htpasswd.file": "/etc/my-app/.htpasswd"},
        )
        ipopo.instantiate("pelix.http.auth.basic.factory", "http-basic-auth", {})
        ipopo.instantiate(
            "pelix.http.service.basic.factory",
            "http-server",
            {
                "pelix.http.port": 8443,
                "pelix.https.cert_file": "/etc/my-app/server.crt",
                "pelix.https.key_file": "/etc/my-app/server.key",
                "pelix.http.auth.required": True,
            },
        )

    # A servlet which stays public
    context.register_service(
        "pelix.http.servlet",
        HealthServlet(),
        {"pelix.http.path": "/health", "pelix.http.auth.required": False},
    )

Another authentication scheme can be supported by providing an
:class:`HttpAuthenticator` service, which turns the headers of a request into
:class:`pelix.security.Credentials` handled by an
:class:`pelix.security.Authenticator` service:

.. autoclass:: HttpAuthenticator
   :members:

.. versionadded:: 3.2.3

API
---

.. _http_service_api:

HTTP service
^^^^^^^^^^^^

The HTTP service provides the following interface:

.. autoclass:: HTTPService
   :members: get_access, get_hostname, is_https, get_registered_paths,
             get_servlet, register_servlet, unregister

The service also provides two utility methods to ease the display of error
pages:

.. autoclass:: HTTPService
   :noindex:
   :members: make_not_found_page, make_exception_page


Servlet service
^^^^^^^^^^^^^^^

To use the whiteboard pattern, a servlet can be registered as a service
providing the ``pelix.http.servlet`` specification.
It must also have a valid ``pelix.http.path`` property, or it will be ignored.

The binding methods described below have a ``parameters`` argument, which
represents a set of properties of the server, given as a dictionary.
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
  (True) or synchronous (False). In the case of the basic HTTP service,
  this is always False, as it only supports synchronous servlets.

A servlet can, on the other hand, configure the way the HTTP service handles
the requests it will be given, with the following entries:

* ``pelix.http.max_body_size``: the maximum size, in bytes, of the body of a
  request handled by this servlet. It overrides the property of the same name
  of the HTTP service, in both directions: a servlet can accept bodies bigger
  than the other ones, which is useful to carry RPC payloads, or restrict
  itself to smaller ones. A value lesser than or equal to 0 removes the limit,
  an invalid one gives the limit of the HTTP service.
* ``pelix.http.cors.origins`` and the other ``pelix.http.cors.*`` entries: the
  CORS policy of the servlet, which replaces the one of the CORS handler
  service (see :ref:`http_cors`).
* ``pelix.http.auth.required`` and ``pelix.http.auth.realm``: whether the
  requests handled by the servlet must be authenticated, in both directions,
  and the realm of their challenges (see :ref:`http_auth`).

They can be given either as properties of the servlet service, next to
``pelix.http.path``, or in the ``parameters`` argument of
:meth:`~HTTPService.register_servlet`.

.. versionadded:: 3.2.2
   The ``pelix.http.max_body_size`` entry.

.. versionadded:: 3.2.3
   The ``pelix.http.cors.*`` and ``pelix.http.auth.*`` entries.

A servlet for the Pelix HTTP service has the following methods:

.. py:class:: pelix.http.Servlet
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

   .. py:method:: do_XXX(request: ~pelix.http.AbstractHTTPServletRequest, response: ~pelix.http.AbstractHTTPServletResponse) -> None

      Each request is handled by the method call ``do_XXX`` where ``XXX`` is
      the name of an HTTP method (``do_GET``, ``do_POST``, ``do_PUT``,
      ``do_HEAD``, ...).

      If it raises an exception, the server automatically sends an HTTP 500
      error page.
      In nominal behaviour, the method must use the ``response`` argument to
      send a reply to the client.

      :param request: A :class:`~pelix.http.AbstractHTTPServletRequest`
                      representation of the request
      :param response: The :class:`~pelix.http.AbstractHTTPServletResponse`
                       object to use to reply to the client

HTTP request
^^^^^^^^^^^^

Each request method has a request helper argument, which implements the
:class:`~pelix.http.AbstractHTTPServletRequest` abstract class.

.. autoclass:: pelix.http.AbstractHTTPServletRequest
   :members: get_command, get_client_address, get_header, get_headers, get_path, get_query,
                 get_prefix_path, get_sub_path, get_rfile, read_data

HTTP response
^^^^^^^^^^^^^

Each request method also has a response helper argument, which implements the
:class:`~pelix.http.AbstractHTTPServletResponse` abstract class.

.. autoclass:: pelix.http.AbstractHTTPServletResponse
   :members: set_response, set_header, is_header_set, end_headers, get_wfile,
                 write, send_content

Write a servlet
---------------

This snippet shows how to write a component providing the servlet service:

.. code-block:: python

    from pelix.ipopo.decorators import ComponentFactory, Property, Provides, \
        Requires, Validate, Invalidate, Unbind, Bind, Instantiate

    @ComponentFactory(name='simple-servlet-factory')
    @Instantiate('simple-servlet')
    @Provides(specifications='pelix.http.servlet')
    @Property('_path', 'pelix.http.path', "/servlet")
    class SimpleServletFactory:
      """
      Simple servlet factory
      """
      def __init__(self):
          self._path = None

      def bound_to(self, path, params):
          """
          Servlet bound to a path
          """
          print('Bound to ' + path)
          return True

      def unbound_from(self, path, params):
          """
          Servlet unbound from a path
          """
          print('Unbound from ' + path)
          return None

      def do_GET(self, request, response):
          """
          Handle a GET
          """
          clt_addr = request.get_client_address()
          content = f"""<html>
    <head>
    <title>Test SimpleServlet</title>
    </head>
    <body>
    <ul>
    <li>Client address: {clt_addr[0]}</li>
    <li>Client port: {clt_addr[1]}</li>
    <li>Host: {request.get_header('host', 0)}</li>
    <li>Keys: {request.get_headers().keys()}</li>
    </ul>
    </body>
    </html>"""

          response.send_content(200, content)

To test this snippet, install and start this bundle and the HTTP service bundle
in a framework, then open a browser to the servlet URL.
If you used the HTTP service instantiation sample, this URL should be
http://localhost:9000/servlet.


.. _http_sessions:

Sessions and login
------------------

Properties of the HTTP service:

* ``pelix.http.session.enabled`` (``False``): requests have sessions and ``login()``
* ``pelix.http.session.max_inactive_interval`` (``1800``): seconds without request before a session is dropped
* ``pelix.http.session.cookie.name`` (``PELIXSESSIONID``): name of the cookie. Services of one host need
  different names
* ``pelix.http.session.cookie.same_site`` (``Lax``): ``Strict`` for administration pages, so that no
  other site, port or sub-domain makes the browser send the cookie

With ``pelix.http.session.enabled``, a servlet can call ``request.get_session(create)``,
``request.login(user, password)`` and ``request.logout()`` (``await`` ``login()`` in an
asynchronous servlet). ``login()`` checks the password with ``pelix.security``, then puts the user name in a session
whose identifier is new. The next requests of the browser are handled as that user: its groups and roles
are asked to the membership providers each time, so a change applies at once.

The login servlet must be reachable without a session: set ``pelix.http.auth.required`` to ``False`` on it.

* Sessions are in memory and per HTTP service: a restart logs everyone out.
* An account removed from the identity store keeps its sessions until they expire.
* The cookie is ``HttpOnly`` and ``SameSite=Lax`` (or ``Strict``), and ``Secure`` when the client used
  HTTPS. Behind a TLS reverse proxy, set ``pelix.http.proxy.trusted``.
* There is no CSRF token. ``SameSite=Lax`` with ``pelix.http.cors.enforce`` refuse cross-site requests
  which change data; changing data with ``GET`` defeats them.
* An open WebSocket keeps the user it had when it was accepted: keep its session and check
  ``session.is_valid()`` before acting for the user (it doesn't keep the session alive, unlike a request).


Uploads
-------

``request.get_parts()`` (``await`` it in an asynchronous servlet) returns the fields of a
``multipart/form-data`` body as ``Part`` beans: ``name``, ``filename``, ``content_type`` and ``data``.
The whole body is in memory, bound by ``pelix.http.max_body_size``: raise it for the servlet which receives
files, with the ``pelix.http.max_body_size`` property of its registration. A malformed body raises
``MultipartError``, which the services answer with a 400 error code.

``filename`` and ``content_type`` come from the client: never use the file name as a path, and check the
content (its signature) before trusting its type.

