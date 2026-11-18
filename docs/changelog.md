# Release Notes

## iPOPO 3.3.0

:::{admonition} Release Date
:class: info

Unreleased
:::

### Project

* Dropped support for Python 3.10, which reached its end of life: iPOPO now
  requires Python 3.11 or newer. Use iPOPO 3.2.x with Python 3.10
* Removed the `tomli` dependency, replaced by the standard `tomllib`
* The tests also run on Windows in the CI, with the latest supported Python

### Framework

* `ThreadPool`: the count of pending tasks no longer drifts, when tasks are
  queued before the pool starts, dropped by `clear()` or interrupted while
  waiting for room in the queue. An idle worker no longer stops while a task is
  being queued for it, which could leave that task without a worker
* `ThreadPool.enqueue()` waits for room in a full bounded queue without holding
  the lock of the pool: the workers need it to finish their tasks, so they were
  stalled until the end of the wait
* Added `ThreadPool.offer()`, which queues a task only if the queue has room
  and never waits for it, and `ThreadPool.backlog`, the number of tasks waiting
  for a thread
* The LDAP filters match a `pelix.security.Secret` as they would match its
  value (equality, substrings, approximate and ordering operators), without
  raising its audit event. A filter given by a remote caller must be parsed
  with `get_ldap_filter(text, untrusted=True)`: it then only tests the
  presence of a secret, wherever the parsed filter is used
* Added the bundle metadata: a TOML block after a `.. pelix-bundle` line in a
  module-level docstring, or a `<module>.manifest.toml` file, read when the
  bundle is installed, before its module is imported. See
  `Bundle.get_headers()` and the bundles reference card. The `version` header
  now takes precedence over `__version__` in `Bundle.get_version()`, with a
  warning when they differ
* Added the bundle resources: `Bundle.get_entry()` and `Bundle.find_entries()`
  give access to the files of a package bundle, or to the `<module>.res`
  directory of a module bundle
* Added the framework state store (`pelix.internals.statestore`), a service
  registered by the framework itself, which keeps in memory the values a bundle
  must find again after it has been stopped or updated. Each bundle has its own
  view, kept under its symbolic name, and each value has a version given by the
  bundle, checked by the reader. The values of a stopped bundle expire after
  30 seconds (`pelix.framework.state_store.delay` framework property), unless
  it starts again before: a bundle stopped longer loses its state. Values are
  kept as is, so an instance of a class of the old module survives an update:
  its version tells the reader whether it can use it. See the state store
  reference card
* Added `BundleContext.wait_registered()`, which blocks until a service is
  registered for each of the given specifications, optionally matching an LDAP
  filter, and returns one reference per specification, or raises a
  `TimeoutError` naming the missing ones (issue #302). It waits for service
  events, without polling, raises a `BundleException` if the framework isn't
  running, and must not be called from a component callback: `@Requires` and
  the Condition service remain the way to wait for services in components

* **Breaking:** `Bundle.update()` now raises a `BundleException` (the cause is
  chained) and sends `UPDATE_FAILED` when the new code can't be loaded, instead
  of logging the error of a syntax or import error and sending `UPDATED`, and
  instead of raising the raw exception of the module for any other error. The
  previous code is restored and restarted. The new metadata is checked before
  the bundle is stopped, and all the names of the module are cleared before the
  reload, the dunder ones included: a removed attribute, or a removed activator,
  no longer survives an update. The shell `update` command reports the failure
  and stops
* Fixed a deadlock between a filtered service lookup and a change of the
  `service.ranking` property of a service: the properties of a service are now
  replaced as a whole when they are updated, so
  `ServiceReference.get_properties()`, `get_property()` and
  `get_property_keys()` no longer take a lock
* Fixed a deadlock between `ServiceRegistration.set_properties()` changing the
  service ranking and a service factory updating its properties from
  `get_service()`
* Filtered service lookups are faster (#15): the filter is matched on the
  properties of the service without copying them, and the references of the
  whole registry are kept sorted instead of being sorted at each lookup without
  a specification
* LDAP filters are matched faster (#15): the common types of values (strings,
  integers, lists of strings such as `objectClass`) are tested without the
  generic type checks
* Parsing LDAP filters is faster (#15): the removal of the duplicated criteria
  is no longer quadratic for the criteria of a filter (it still is for its
  nested sub-filters). A filter with 200 criteria is parsed about 5 times faster
* `BundleContext.install_bundle()` raises a `BundleException` instead of a
  `ValueError` for an invalid module name
* Fixed a deadlock between a thread logging while the `pelix.misc.log` bundle
  is active and the installation of a bundle whose module logs when imported:
  `Framework.get_bundle_by_name()` no longer waits for the lock of the bundles
  registry, held while the module is imported. A bundle being installed by
  another thread is not found (`None`) until its installation ends, instead of
  being waited for

### Security

* Added `pelix.security.Secret`, an immutable wrapper of a confidential value
  (a `str` or `bytes` password, an `int` PIN, a dictionary of credentials...),
  masked in its text forms (`***`), compared with another secret in constant
  time, with a plain value only by `equals()` (audited like `reveal()`), hashed
  with a process-random key, refused
  by pickle and JSON, whose `reveal()` method raises the
  `pelix.security.secret.reveal` audit event (PEP 578) with its owner and the
  calling module. See the security reference card
* Added the optional `pelix.security.audit` bundle: a component writing the
  `pelix/security/*` events and the reveals of secrets (with the current
  subject) to the `pelix.security.audit` logger, without secret values
* `Subject` has two new fields, `peer_address` (the other end of the
  connection) and `client_address` (the client, as told by the trusted proxies),
  set by the HTTP services and the remote shell and shown by `whoami`.
  `restore_subject()` takes them too
* **Breaking:** the HTTP services now bind to `127.0.0.1` by default, instead
  of `0.0.0.0`. Set `pelix.http.address` to `0.0.0.0` to accept connections
  from other machines, for example to export remote services
* **Breaking:** the XMPP shell and the bots of `pelix.misc.xmpp` now verify the
  certificate of the XMPP server by default. Set `shell.xmpp.tls.verify` to `0`
  (or use the `--no-tls-verify` argument of `python -m pelix.shell.xmpp`), or
  give `ssl_verify=False` to the bots, to restore the previous behaviour.
  `python -m pelix.shell.xmpp` also uses STARTTLS by default, like the XMPP
  shell component: use `--no-tls` to disable it
* **Breaking:** the remote shell refuses to start when `pelix.shell.ssl.cert` is
  set without `pelix.shell.ssl.ca`, instead of only logging an error: any client
  certificate signed by any authority of the system trust store was accepted
* **Breaking:** the shell commands require a permission in the sessions which
  are not trusted, i.e. every session but the console and the clients of a
  remote shell Unix socket run by the same user: `pelix.shell.read` for the
  listings, `pelix.shell.admin` for everything else, including the commands
  which declare nothing. Without `pelix.security.core` and an authorizer, such
  a session can run nothing. Command providers declare the permission of a
  command with the new `pelix.shell.CommandPermission` decorator. In those
  sessions, a refused command looks unknown, `help` only lists the commands
  which can be run, `$name` no longer gives the framework properties, and the
  details of an error need `pelix.shell.debug`
* **Breaking:** `ShellService.execute()` called without a session checks the
  permissions, as the line may come from anywhere: give a
  `ShellSession(..., trusted=True)` to run commands as the local user
* **Breaking:** a TCP client of the remote shell must always log in: the
  `pelix.shell.auth.required` property is removed. Without TLS, the remote shell
  refuses to listen on another address than a loopback one. The new
  `pelix.shell.ssl.client_auth` property (`--client-auth` argument) makes the
  client certificate `required` (default), `optional` or not asked (`none`),
  the others logging in with a password over TLS. A valid certificate mapped to
  no user no longer counts as a failure of its address for the brute-force
  throttle. `python -m pelix.shell.remote` starts `pelix.security.core`
* **Breaking:** the XMPP shell only answers the JIDs listed in the new
  `shell.xmpp.users` property (`--user JID=NAME` argument), as the user name
  they are associated with, and ignores the messages delivered late. It
  answered anyone who could send a message to its account, and accepted every
  presence subscription: only its users may now subscribe to its presence, and
  the subscription of a removed user is revoked
* XMPP shell: each session runs its commands in its own thread, so that a
  command waiting for an answer no longer blocks the other users. An answer
  waits at most `shell.xmpp.idle_timeout` seconds (3600), which also ends the
  idle sessions, and `shell.xmpp.max_sessions` (4) limits the number of
  sessions of each JID
* `pelix.security.core` logs a warning, once per class, about an
  `Authenticator` which gives groups or roles itself: they are lost when the
  subject is restored by an HTTP session or a shell, and belong to a
  `MembershipProvider`
* The console and the clients of a remote shell Unix socket run as the user
  of the operating system, as `whoami` shows
* The `redis.password` property of the Redis discovery is hidden: it was
  shown in the details of the component
* **Breaking:** added the `pelix.http.cors.enforce` property to the HTTP
  services, on by default: a request carrying an `Origin` header which is
  neither the origin of the server nor allowed by the CORS policy is answered
  with a 403 error code, instead of being handled with only the CORS headers
  missing in the response. A "simple" cross-site request, like a form posted
  by a page of another site, was executed by the servlet. The pages of other
  origins calling the server need a CORS policy (`CorsHandler` or servlet
  parameters), or the property set to false
* **Breaking:** added the `pelix.http.allowed_hosts` property to the HTTP
  services, to refuse requests whose `Host` header is not listed (DNS
  rebinding). The header was not checked at all. A service bound to a loopback
  address accepts `localhost`, `127.0.0.1` and `[::1]` by default; set the
  property to the other names, or to an empty string to disable the check.
  Migration: behind a reverse proxy which keeps the public `Host` header (as
  `pelix.http.proxy.trusted` requires), add the public name to the property,
  or the proxied requests get a 403 error code. A service bound to another
  address doesn't check the header unless the property is set, and logs a
  warning at start about DNS rebinding
* **Breaking:** the remote services dispatcher servlet (`/endpoints`) and the
  JSON-RPC, Jabsorb-RPC, XML-RPC and RSA XML-RPC servlets answer a 415 error
  code to a `POST` whose `Content-Type` is not JSON (`application/json`,
  `application/json-rpc`, `application/jsonrequest`) or XML (`text/xml`,
  `application/xml`), so that a browser can't send them a cross-site request
  without a CORS preflight
* **Breaking:** iPOPO requires `jsonrpclib-pelix` 1.2.0 or newer, the first
  release which refuses to instantiate the classes named by a JSON-RPC peer
  unless they are registered. The JSON-RPC and Jabsorb-RPC transports accepted
  the older releases
* Basic HTTP service: a negative `Content-Length` is handled as an invalid
  one, i.e. an empty body. `read_data()` read the whole stream, ignoring
  `pelix.http.max_body_size`
* Basic HTTPS service: the TLS handshake is done by the thread of the client,
  under `pelix.http.socket_timeout`, instead of in the thread accepting the
  connections, where a client which never completed it blocked all the others
* The XML-RPC servlets of the remote services and of RSA refuse a document
  declaring a document type (400 error code) before parsing it, as the EDEF
  parsers already did, against entity expansion
* The JSON-RPC, XML-RPC, RSA XML-RPC and MQTT-RPC exporters answer a failed
  call with an error ID instead of the message of the exception, which can
  describe the server; the log gets the details with the same ID
* HTTP services: the failed logins are logged at the WARNING level with the
  address of the client, as the remote shell does, without the attempted user
  name
* HTTP services: an invalid `pelix.http.socket_timeout` gives the default
  timeout (60 seconds) with a warning, instead of removing the timeout
* **Breaking:** the EventAdmin MQTT bridge shares no topic by default: set its
  `event.topics` property (it was `*`). The messages received from the MQTT
  server are only posted as events when their topic matches `event.topics`,
  and the `pelix/security/*` events never go through the bridge, either way
* **Breaking:** the shell scripts (`pelix.shell`, `pelix.shell.remote`,
  `pelix.shell.xmpp`) no longer load the `.pelix.conf` file of the working
  folder, nor let its modules be imported: they remove it from `sys.path`,
  where `python -m` puts it, and set the new `pelix.path.cwd` framework
  property to false. The new repeatable `--trusted-folder PATH` argument adds a
  folder to both the configuration lookup and `sys.path`:
  `--trusted-folder .` restores the previous behaviour
* New `pelix.path.cwd` framework property: when false, the creation of the
  framework no longer puts the working folder first in `sys.path`. True by
  default
* The multicast discovery binds its socket to the multicast group instead of
  `0.0.0.0` or `::` (except on Windows), so that it ignores the unicast packets.
  The protocol only sends to the group, so frameworks keep discovering each
  other. An IPv6 link-local group needs its interface (`ff02::1%eth0`), else the
  socket is bound to `::` as before, with a warning
* The XML-RPC, JSON-RPC and Jabsorb-RPC proxies of the remote services and of
  RSA, and the requests of the dispatcher servlet to the discovered frameworks,
  time out after 30 seconds without network activity and refuse responses
  bigger than 16 MiB, or compressed: see the new
  `pelix.remote.client.timeout` and `pelix.remote.client.max_response_size`
  framework properties. They had neither limit, including the calls made by
  the multicast discovery from its reading thread
* `SECURITY.md` explains how to deploy a web application with logins behind a
  TLS reverse proxy
* **Breaking:** the default ConfigAdmin persistence no longer creates and uses
  `./conf` under the working directory. Without the `configuration.folder`
  framework property, configurations are kept in memory (new
  `MemoryPersistence`) and are lost when the framework stops. The JSON
  persistence refuses to start without a folder, creates it with mode `0700`
  and its files with mode `0600`, and warns when the folder or a configuration
  file is accessible to other users
* The MQTT discovery, MQTT-RPC and EventAdmin MQTT bridge components can connect to their broker with
  TLS and credentials, with the new `mqtt.tls`, `mqtt.tls.ca_file`,
  `mqtt.tls.cert_file`, `mqtt.tls.key_file`, `mqtt.username` and
  `mqtt.password` (hidden) properties, plus `mqtt.client_id` and
  `mqtt.keepalive`. The broker certificate and host name are always verified.
  They are read by the new `pelix.misc.mqtt_client.MqttConnectionConfig`, shared
  by all the MQTT components (fixed #55)
* **Breaking:** the MQTT-RPC exporter publishes each reply on a topic of its
  caller (`<topic>/reply/<caller framework UID>`) instead of one reply topic
  shared by all callers, so that broker ACLs can restrict who reads them. An
  MQTT-RPC importer of iPOPO 3.2 doesn't receive the replies of a 3.3 exporter,
  and vice-versa: update all the frameworks sharing a broker together
* The MQTT-RPC exporter handles at most 10 requests at once and keeps at most
  100 waiting, instead of starting one thread per message: the requests beyond
  are refused at once with a "Server busy" error
* Fixed a dead lock of `MqttClient.publish()` when publishing with a QoS of 1
  or 2 from several threads. `MqttClient.wait_publication()` now returns
  `False` when the client is disconnected while waiting
* `MqttClient` relies on the reconnection of Paho only (delay from 1 to 120
  seconds), instead of also running its own timer, logs each failed connection
  as a warning with its cause (TLS errors were silent), and subscribes again
  to its topics after a reconnection without session
* `MqttClient.publish()` returns the message ID of the QoS 1 and 2 messages it
  queues while disconnected, sent on reconnection, instead of `None` although
  the message was sent later. The queue is bounded by the new
  `max_queued_messages` argument and `mqtt.max_queued_messages` property
  (1000 by default)
* `MqttClient` works with MQTT v5: the constructor raised a `ValueError`
* LDAP substring filters (`(a=x*y*z)`) no longer use a regular expression,
  which removes a denial of service with patterns holding many wildcards
  (a filter given by a remote caller could take minutes to match). A wildcard
  now also matches a line break
* The LDAP filter parser follows RFC 1960 more closely: it now rejects a
  second filter after the first one (`(a=1)(b=2)`), text outside the
  parentheses or between the sub-filters of an operator, an operator
  without sub-filter (`(&)`), and an unescaped `(` in a criterion, instead of
  ignoring them. The Pelix extensions and the tolerance to spaces are kept
* A filter parsed as untrusted keeps that mode when a service lookup or a
  service listener is given several specifications: the filters are now
  combined as objects, instead of being formatted and parsed again. A
  trusted criterion is no longer equal to its untrusted twin

### HTTP service

* `get_registered_paths()` reads the servlets under the lock: it is called by
  request threads for the 404 page in debug mode
* The requests read a normalized snapshot of the live configuration (body size
  limit, socket timeout, allowed hosts, trusted proxies, CORS and authentication
  settings, debug pages, HTTPS flag, case of the paths, session cookie), replaced
  at once: during an update of the properties, they could read a raw value
  before the component normalized it
* `pelix.http.debug` given as a string is read as a boolean: `"false"` from the
  shell or a configuration file showed the stack traces and the registered paths
  to the clients
* An update of `pelix.http.case_sensitive_paths` or `pelix.https` is only
  applied when the HTTP service starts again, like the port: the keys of the
  registered servlets depend on the first, the second comes from the certificate
* Fixed the async HTTP service on Windows: it used a selector event loop,
  limited to 512 sockets, and its stop blocked forever once that loop had
  failed. It now uses the default event loop of the platform
* HTTP sessions and login, for browsers: with `pelix.http.session.enabled`, a
  servlet gets the `HttpSession` of its request with `get_session(create)`, and
  calls `login(user, password)` and `logout()`. The password goes through
  `pelix.security`, the session id is replaced at each login, and the later
  requests of the browser are handled as that user, with the groups and roles
  of the moment (`pelix.security.core.restore_subject()`, new). An unknown or
  expired cookie is an anonymous request, not a 401. The cookie is `HttpOnly`,
  `SameSite=Lax`, and `Secure` for HTTPS clients. Sessions are kept in memory,
  per service. `HttpSession.is_valid()` checks a session without keeping it
  alive, e.g. from a long-lived WebSocket
* `get_query()` on servlet requests returns the parameters of the query string
* `pelix.http.session.cookie.same_site` sets the `SameSite` attribute of the
  session cookie (`Lax` by default, or `Strict`)
* New `pelix.http.proxy.trusted` property: the addresses or networks of the
  reverse proxies which are believed when they tell who the client is
  (`X-Forwarded-For`) and whether it used HTTPS (`X-Forwarded-Proto`).
  `get_client_address()` (used by the authentication throttle) and the
  `Origin` check then see the client instead of the proxy; `is_secure()` is
  new. Empty by default: the headers are ignored. Custom request classes
  should implement the new `get_peer_address()` to benefit from it
* Responses can repeat a header with `add_header()` (e.g. `Set-Cookie`) and
  send a cookie with `add_cookie()`; requests give their cookies with
  `get_cookies()`. The `set_header()` of the async service now replaces the
  previous value, as the basic service does, instead of adding one
* `request.get_parts()` reads a `multipart/form-data` body (an upload form) as
  a list of `Part`; `parse_multipart()` does it for any body. The upload is
  bounded by `pelix.http.max_body_size` (also per servlet). A malformed form is
  answered with a 400 error code
* The basic and async HTTP services share the checks of the `Host` and
  `Origin` headers, done before looking for a servlet
* An update of `pelix.http.allowed_hosts`, `pelix.http.cors.enforce`,
  `pelix.http.proxy.trusted`, `pelix.http.max_body_size`,
  `pelix.http.socket_timeout` or `pelix.http.auth.*` (e.g. by the
  ConfigurationAdmin bridge) applies to the running HTTP service, without
  restarting it. The address, port, TLS and session properties still need a
  restart (`ipopo.update.policy=restart`): the running service keeps their
  previous values, with a warning. Before, the updated values reached the
  service without being normalized
* Async HTTP service: stopping it with a WebSocket open no longer blocks. The
  open sessions are closed with the code 1001 and `ws_close()` is called
* `WebSocketSession` has `submit_text()`, `submit_binary()` and
  `submit_close()`, thread-safe versions of its coroutines
* Async HTTP service: a WebSocket servlet registered with the
  `pelix.http.max_body_size` parameter now also uses it as the maximum size of
  the messages it receives (`None` for no limit). Without it, the default
  limit of aiohttp (4 MiB) still applies: bigger frames close the connection
  with the code 1009
* `RestDispatcher` now dispatches the `PATCH` and `OPTIONS` requests: a route
  declared for one of those verbs was never called, and answered with a 404
  error. Added the `@HttpPatch` decorator. The CORS preflight requests are
  still answered by the HTTP service, before any servlet
* `RestDispatcher` answers a request on a path handled only for other verbs
  with an error 405 and an `Allow` header, instead of an error 404, or with a
  204 answer and that header for an `OPTIONS` request. A `HEAD` request without
  a `HEAD` route is handled by the `GET` route
* The basic HTTP service doesn't send the body of the answer to a `HEAD`
  request, as the asynchronous one already did
* The `path` type of the routes accepts any character, as the default type
  does, plus slashes: dots and dashes were refused, so a route like
  `/upload/<filename:path>` didn't match `file.txt`. It can contain `..`
* New `pelix.http.static` bundle: the `pelix.http.static.factory` component
  factory serves the files of a folder (`pelix.http.static.root`) by blocks,
  with `GET`, `HEAD`, single byte ranges, a strong `ETag` and the conditional
  headers of RFC 9110. Compressed files are sent with their `Content-Encoding`,
  the charset of the text files and the MIME types (files in the `mime.types`
  format of Apache, or a table) can be configured, as extra headers. Hidden
  files, symbolic links (unless followed), FIFOs and devices (never opened)
  and folder listings are refused.
  With `pelix.http.static.precompressed`, a file is sent as its precompressed
  variant (`app.js.br`, `app.js.gz`, `app.js.zst`) when the client accepts its
  coding and the variant is not older than the file
* Async HTTP service: the body written by a synchronous servlet is no longer
  kept whole in memory. It is buffered up to 64 KiB, so that small answers keep
  their computed `Content-Length` and the error pages, then streamed to the
  client, also as soon as the servlet calls `get_wfile().flush()`. A servlet
  failing after that point gets its connection closed instead of an error page
* Async HTTP service: with a random port, the server only listens on the first
  address of its host name, like the basic one. It listened on each address of
  the name (`::1` and `127.0.0.1` for `localhost`), on a different port each,
  and only announced one of them
* Async HTTP service: once streamed, the writes of a synchronous servlet are
  queued for the event loop, which sends them while the servlet goes on, up to
  256 KiB by default (new `pelix.http.write_queue_size` property): the servlet
  thread no longer waits for each write to be sent, and an update of the size
  applies to the running server. A write
  failing in the event loop is reported by the next one, by `flush()` or when
  the servlet returns
* Async HTTP service: an asynchronous servlet failing after sending its
  headers gets its connection cut, instead of an error page written in its
  body. A connection lost while a servlet answers is logged as a debug line
* Async HTTP service: the new `pelix.http.executor_size` property sets the
  number of threads running the synchronous servlets (5 by default, as before),
  only read when the service starts
* `AbstractHTTPServletResponse.send_file()` sends a part of a file; the basic
  HTTP service uses `socket.sendfile()` when the connection allows it, and
  copies blocks otherwise (TLS, files which aren't regular). The static files
  servlet sends its files with it. Both HTTP services close the connection
  when the file is shorter than the announced `Content-Length`
* Basic HTTP service: a client leaving while its answer is sent is logged as a
  debug line instead of two tracebacks, also when the write times out or fails
  on TLS: no "request timeout" page is appended to the body anymore, and the
  connection is closed
* Basic HTTP service: the `pelix.http.request_queue_size` property (size of the
  listen queue) is applied again: it was ignored since 3.2.2. Like the port, an
  update is only applied when the service starts again
* `AbstractAsyncHTTPServletResponse.send_file()` sends a part of a file; the
  async HTTP service uses the `sendfile` system call when the connection allows
  it, and writes from a thread otherwise (TLS, chunked encoding)
* Async HTTP service: a service providing both the synchronous and the
  asynchronous servlet specifications is handled as an asynchronous servlet on
  the paths of `pelix.http.path` too, its synchronous methods answering the
  verbs it has no coroutine for. Behavior changes for such existing servlets:
  `accept_binding()` and `bound_to()` get `http.async=True` on those paths, and
  a coroutine (`do_async_GET`) takes precedence over the synchronous method of
  the same verb (`do_GET`). An asynchronous-only servlet with a stray `do_X`
  method now answers that verb, running it in the executor
* The static files component is also an asynchronous servlet: on the async HTTP
  service, it opens the files and sends them from the event loop with
  `send_file()`, without holding a thread of the service
* Async HTTP service: `pelix.http.socket_timeout` is applied to the answers of
  the servlets: a client which stops reading for longer gets its connection
  cut, and the servlet a `TimeoutError`. Such a client kept a thread of the
  executor forever, and a few of them stalled all the synchronous servlets.
  The `send_file()` of the asynchronous servlets sends the file by blocks of
  1 MiB, each one under the timeout
* Async HTTP service: the passwords are checked by their own threads, as many
  as `pelix.http.executor_size`: synchronous servlets taking all the threads
  of the executor blocked the authentication of every request
* HTTP services: `set_header()` and `add_header()` raise a `ValueError` for a
  header name which is not a token (RFC 9110). The basic service wrote a name
  holding a line break as is, adding headers to the response, and a name with
  a trailing space (`Content-Length `) went past the checks of both services
* Basic HTTP service: a servlet failing after sending its headers gets its
  connection closed, as on the async HTTP service, instead of a second status
  line and an error page (with the stack trace in debug mode) in its body

### Services

* EventAdmin: events posted with `post()` reach each handler in posting order
  (OSGi Event Admin 113.7.3), one handler being served by at most one thread of
  the pool at a time: a slow handler no longer delays the other handlers of the
  same event. A handler can ask for unordered delivery with the new
  `event.delivery` service property
* EventAdmin: an invalid `event.filter` disables its handler with a warning
  (OSGi 113.4), instead of making `send()` and `post()` raise
* EventAdmin: the topic of an event can be tested by a handler filter, as the
  `event.topics` property (OSGi 113.3.2)
* EventAdmin: `send()` accepts `raise_errors=True` to raise an
  `EventDeliveryError`, an `ExceptionGroup`, once all the handlers were
  notified, if some of them failed
* EventAdmin: `send()` and `post()` accept `copy=False` to give all the
  handlers one shared immutable `EventProperties` instead of a deep copy each,
  so that values which can't be copied (locks, connections) can travel with
  the event
* Added the Typed Event bus (`pelix.services.typedevent`, component factory
  `pelix-services-typedevent-factory`), inspired by the OSGi Typed Event
  specification: events are dataclass instances, delivered to handlers by topic
  and type, with untyped and unhandled event handlers, synchronous or ordered
  asynchronous delivery, and an optional event history
* ConfigAdmin: added `get_factory_configuration(factory_pid, name)` (PID
  `factory_pid~name`), `Configuration.get_change_count()` and
  `Configuration.update_if_different()`, aligned on OSGi Configuration Admin 1.6
* ConfigAdmin: added the `IConfigurationListener` service, notified with a
  `ConfigurationEvent` (`CM_UPDATED`, `CM_DELETED`, `CM_LOCATION_CHANGED`) once
  a configuration is stored, updated, deleted or bound to another location
* ConfigAdmin: the bundle location of a configuration is now persisted and
  reloaded, and can no longer be set through the `service.bundleLocation`
  entry of the properties
* ConfigAdmin: managed service factories (and managed services) sharing a PID
  are notified by decreasing service ranking
* **Breaking:** ConfigAdmin keeps the `str` and `bytes` values of the keys
  matching the new `pelix.security.secret_keys` framework property as
  `pelix.security.Secret` objects owned by the configuration PID: they are what
  `Configuration.get_properties()` gives to every caller, iPOPO components and
  plain managed services alike, and `str()` gives `***`. The property holds
  comma-separated, case-insensitive `fnmatch` patterns, by default those of
  `pelix.security.DEFAULT_SECRET_KEYS` (`*password*`, `*passwd*`, `*pwd*`,
  `*passphrase*`, `*secret*`, `*token*`, `*api_key*`, `*apikey*`,
  `*credential*`, `*private_key*`, `*dsn*` and `*.key`); an empty value
  disables it.
  The JSON persistence stores a secret as `{"$secret": "..."}` and reads it back
  as a `Secret`, whatever the patterns
* Added `pelix.services.eventdelivery`, the delivery code and topic rules
  shared by both event services
* Added the Condition service (`pelix.services.condition`), after the OSGi
  Condition Service specification: the framework registers the "true"
  condition (`osgi.condition.id=true`) each time it starts, and any bundle can
  register markers for the states of the system it reaches

### iPOPO

* Inherited `@Requires` (parent class declaring requirements, with or without
  `@ComponentFactory`) are covered by a test (#99)
* A failing `@Instantiate` constructor no longer prevents the instantiation of
  the components of the next factories of the bundle: the error is logged with
  the component and factory names
* `get_instance_details()` gives the `error` of an `ERRONEOUS` component (type
  and message as strings), the list of its `unsatisfied` requirements and the
  `valid` flag of each dependency. The new `get_instance_error()` method
  returns the exception object. The shell command `ipopo.instance` prints them
* The `IPopoEvent.BOUND` and `IPopoEvent.UNBOUND` events, declared but never
  sent, are now fired when a service is injected in or removed from a field of a
  component. `IPopoEvent.get_field()` gives the field name
* `Framework.stop()` called while `Framework.start()` runs (e.g. a component
  raising a `FrameworkException` with `needs_stop` in an `@Instantiate`d
  component) is no longer ignored: the framework stops when the start loop ends
  and `start()` returns `False`
* Fixed the typing of `@Specification`: ty keeps the decorated Protocol usable
  as a type annotation (it reported `invalid-type-form`). A test checks it with
  ty outside of the project configuration. The `invalid-type-form` override of
  `pyproject.toml` is kept: removing it exposes diagnostics in `tests/` which
  are now ignored there by rule
* Added the `IPopoEvent.ERRONEOUS` event, sent when a component goes to the
  `ERRONEOUS` state. The exception is available with `get_instance_error()`
* Added `get_instances_providing(specification)`, the components whose factory
  provides a specification with their state, as plain data. The shell command
  `ipopo.instance` lists them under each unsatisfied requirement
* Added the `@ErrorHandler` callback decorator (discussion #167): it receives the
  exception raised by the `@Validate` or `@Invalidate` callback of the component
  and can return `True` to prevent iPOPO from logging the error trace.
  The handler runs on a component that may be half initialized: it is meant for
  logging, not for recovering. OSGi Declarative Services has no equivalent.
* Added the `@RequiresCondition` decorator: a component is valid only while
  the Condition service of the given `osgi.condition.id` is registered, which
  orders the start of components without start levels
* Added the `@Modified` callback decorator, the counterpart of the `modified`
  method of OSGi Declarative Services: `reconfigure()`, and thus an update of
  the Configuration Admin configuration of a component, gives it the new and
  the previous values of the changed properties, as long as it stays valid
* The callback decorators (`@Bind`, `@Validate`, `@PostRegistration`, ...)
  keep the exact type of the decorated method, whose signature is still
  checked: a type checker no longer sees it as a positional-only callable
* Fixed a component killed by a `FrameworkException` raised in `@Validate`: it
  was set back to `VALID` then invalidated without the iPOPO service, so that
  `instantiate()` raised a `ValueError` to its caller
* **Breaking:** the values of the properties declared with `@HiddenProperty`
  are `pelix.security.Secret` objects owned by the component instance: the
  declared default, the values given to `instantiate()`, the confidential
  updates of a `.name` key (from `reconfigure()` or Configuration Admin), the
  values the component sets itself and those given to `@Modified`. The
  component calls `reveal()` to read the value: `str()` gives `***`.
  `get_factory_details()["hidden_properties"]` gives `Secret` objects owned by
  the factory, and `get_instance_details()["hidden_properties"]` (new) the
  secrets of the component, `None` when unset. The bundled components (HTTP, remote shell, XMPP shell, MQTT,
  Redis) are adapted
* Fixed a deadlock between `instantiate()` and `unregister_factory()` (or the removal of the
  factories of a bundle): they took the instances and factories locks in opposite orders. All
  the methods now take the instances lock, then the factories lock
* Fixed `@Requires(aggregate=True)` on a specification that the component provides itself: the
  registry scan was skipped when the component's own service was injected first, so the
  providers registered before it were never bound
* Fixed `@Validate` called in the middle of `@Invalidate` when the invalidation
  changed a dependency of the component (e.g. `@Invalidate` unregistering a
  service it consumes): the life cycle checks requested during a validation,
  an invalidation or a kill are now delayed to its end, like iPOJO does. After
  an invalidation, the check is replayed only for an invalidation caused by
  unsatisfied requirements which are all satisfied again at its end, never
  when the component is killed or explicitly invalidated. A component killed
  this way could keep its provided services registered, or be validated again
  while its handlers were stopped. A dependency replaced during `@Invalidate`
  now unbinds the old service before the component is validated again. A
  component losing a required dependency during its own `@Validate` is now
  invalidated right after, instead of staying `VALID` with an unset field, and
  a component invalidated during its validation (e.g. by a listener of its
  `VALIDATED` event) is no longer validated again, nor announced `VALIDATED`
* The dependency handlers (`@Requires`, `@RequiresBest`, `@RequiresVarFilter`, `@Temporal`,
  `@RequiresMap`, `@RequiresBroadcast`) now use the lock of their component instead of their
  own. This fixes a `@Validate` called before the injection of a required field, when another
  thread checked the component in between (`reconfigure()`, the arrival of another required
  service), and deadlocks between a component and its dependency handlers: `instantiate()`,
  the departure of a required service or `get_instance_details()` racing with the arrival of a
  service. A third-party dependency handler must do the same: it uses the lock given by
  `StoredInstance.lock` (new, provisional: the locking model may change later) in
  `manipulate()`, see `DependencyHandler`. The proxy of `@RequiresBroadcast` now calls the
  services without holding any lock, on a copy of the bound services: a service may wait for
  another thread injecting a service in the caller component
* A killed component no longer leaves its provided service registered: the
  `@Provides` handler unregisters it once all handlers are stopped, in case a
  callback run during the kill (e.g. `@Validate` re-entered from `@Invalidate`
  or from the unbinding of a stopped dependency) registered it again
* Fixed the ConfigAdmin bridge following the components which declare a
  `service.pid` property: the managed service of a killed component ignores
  the configuration updates, which could reconfigure a new component of the
  same name, and an invalidated bridge no longer registers the managed service
  of a component instantiated during its invalidation
* The `@Provides` handler no longer leaves the service of an invalid component
  registered, nor registers it twice, when the component is invalidated (and
  possibly validated again) by a listener of its own registration, e.g. the
  `@Bind` of a consumer. Likewise, a component validated again by a listener
  of its service unregistration now registers it anew
* Fixed a deadlock between a component callback (e.g. `@Validate`) calling the iPOPO service and
  another thread reading the details or properties of that component, or killing or invalidating
  it while the callback calls `get_instances()` or `reconfigure()`: the read methods
  (`get_instances()`, `get_instance_details()`, `get_instance_properties()`,
  `get_instance_error()`, `is_registered_instance()`) and `reconfigure()` no longer wait for the
  lock serializing the changes of the instances registry. A `kill()` or `invalidate()` of a
  component still deadlocks with an `instantiate()` called by its own `@Validate`.
  The read methods can see the intermediate states of an ongoing change (e.g. a component
  `INVALID` before its start, or briefly absent while a handler factory is removed)
* Added the "Threads and Component Callbacks" reference card: the locks held
  during a component callback, the known deadlocks (an iPOPO call in a
  callback while another thread mutates, a cycle in the dependency graph) and
  the risky patterns, with their alternatives. The tests have a lock order
  recorder (`tests/lock_order.py`) which reports the cycles in the order the
  threads acquire the Pelix locks, even without a deadlock
* Added the `pelix.ipopo.lock_wait_warning` framework property, disabled by
  default: set to a number of seconds (e.g. 5), a thread waiting longer than
  that for the lock of a component logs a warning with its stack and the stack
  of the thread holding the lock, then keeps waiting, so that a deadlock
  between components is no longer a silent hang
* Fixed a deadlock between the registration of a factory (`register_factory()` or the start of
  its bundle) awaited by the waiting list (or by any iPOPO listener instantiating components on
  its `REGISTERED` event) and an `instantiate()` or an `unregister_factory()` in another
  thread: they no longer wait for the lock of the factories registry, held while the
  `REGISTERED` event is sent, while they hold the lock of the instances registry
* Fixed a deadlock between a component callback reading the factories (`is_registered_factory()`,
  `get_factories()`, `get_factory_bundle()`, `get_factory_details()`,
  `get_instances_providing()`) or the waiting components (`get_waiting_components()`) and
  another thread killing that component from `unregister_factory()`, the stop of a bundle or the
  departure of a handler factory: those read methods no longer wait for the locks held while
  components are killed or started. They can see the intermediate states of those changes, e.g.
  a factory already unregistered while its components are being killed. While a handler factory
  starts the components which were waiting for it, the other threads still read them as waiting
  for it
* The ConfigAdmin bridge following the components which declare a
  `service.pid` property registers their managed service outside of its lock:
  ConfigurationAdmin binds it under its component lock, while the kill of a
  component takes the bridge lock under the lock of that component. The
  instances lock of iPOPO hid that cycle. A managed service registered while
  its component is killed or the bridge invalidated, e.g. by a listener of
  its registration, is now unregistered instead of being kept
* Fixed a component killing itself in its `@Validate` (or killed by a call it makes in the same
  thread): its `@Invalidate` was not called, and its stored instance, already removed from the
  registry, was set back to `VALID`. `@Invalidate` is now called by the kill, before `@Validate`
  returns, to clean up what it started, the `INVALIDATED` event is sent before the `KILLED` one
  and the component stays `KILLED`. Its services are still not registered. A
  `FrameworkException` raised by `@Validate` still kills the component without calling
  `@Invalidate`
* Fixed a deadlock between two components whose callbacks (e.g. `@Validate`) read the details of
  each other: `get_instance_details()` and `get_instance_properties()` take the lock of the
  component only if no other thread holds it, and no longer wait for it. A component busy in
  another thread is read during its change, as its own callbacks see it, and raises a
  `ValueError` if it is killed meanwhile. `get_bindings()` of the dependency handlers and
  `StoredInstance.get_handlers()` no longer take the lock of the component
* Fixed the departure of a handler factory while another thread registers a component factory:
  the walk through the factories raised a `RuntimeError`, and the components using the handler
  were left running
* Fixed a component using `@RequiresConfiguration` validated with its declared
  property values instead of those of its first configuration, when another
  thread checked it while the configuration was being applied (e.g. the
  arrival of a required service): the handler now becomes valid only once the
  configured properties are set
* Fixed deadlocks on the fields injected by `@Property`, `@HiddenProperty` and
  the controller of `@Provides`: each field had a lock shared by all the
  components of its factory, taken before the lock of the component when setting
  the field and after it when a callback read the field. Setting a field to a
  new value now takes the lock of its component only (setting it to its current
  value takes no lock), and reading it takes no lock: a reader, or a thread
  setting the value another thread has just set, can see the new value before
  its notification (service properties update, controller change) is done. A
  thread setting a field no longer deadlocks with a field callback of the same
  component, or of another component of the same factory, reading it
* Fixed the arrival of a handler factory while a component it starts instantiates or kills a
  component waiting for a handler: the walk through the waiting list raised a `RuntimeError`,
  the next components were not started and the started ones stayed in the waiting list. A
  component making that handler factory leave while it starts was lost, neither running nor
  waiting. A component now leaves the waiting list when it starts, not once all of them are
  started

### Shell

* `ShellUtils.make_table()` has a `width` argument: the widest columns shrink and
  their cells wrap to fit. By default, it uses the `COLUMNS` session variable
  (20 to 500) of the running command, which the local console sets from the
  terminal size. Tables now measure wide and combining characters in terminal
  cells, split cells on their newlines and expand tabs. The "Invalid type of
  line" error message is now formatted
* Added `ShellSession.prompt_secret()` (and `IOHandler.prompt_secret()`): it reads
  a line as a `pelix.security.Secret`, without echo in the console. The remote
  and XMPP shells have no echo control. It raises an `EOFError` when there is
  nothing to read
* The remote shell can listen on a Unix domain socket (Linux and macOS), with
  the new `pelix.shell.unix.path` property or the `--unix` argument of
  `python -m pelix.shell.remote`. The socket is created with the mode `0600` in
  a folder the user controls, a stale socket file is replaced at start, and the
  file is removed at stop. Where the system tells it (`SO_PEERCRED`), the
  clients run by another user than the server (root excepted) are refused,
  unless `pelix.shell.unix.check_peer` is false. The TLS properties are refused
  on a Unix socket
* The stop of the remote shell waits up to `STOP_TIMEOUT` seconds (2) for its
  sessions to end: a session is no longer cut by the end of the process
  without its closing message
* The `exit` and `quit` commands print "Closing the shell session" instead of
  "Raising KeyboardInterrupt to stop main thread", in every front-end
* Fixed the shell completion without the `readline` module (Windows): it
  raised a `NameError`

### Remote

* The service properties holding a `pelix.security.Secret` are left out of the
  endpoints of Remote Services and of Remote Service Admin, and the JSON-RPC
  and Jabsorb transports refuse to serialize a `Secret` (`TypeError`), as
  XML-RPC already did
* **Breaking:** a call to an exported service is refused unless the caller
  holds the `pelix.remote.call:<endpoint name>` permission, when the transport
  can be reached from other hosts (HTTP service not bound to a loopback
  address, or remote MQTT broker). Exports reachable from the local host only
  are not affected. Set the `pelix.remote.permission` property of the exported
  service to `*` to allow every caller as before, or to the permission to
  check. The calls run as the authenticated caller, so the decorators of
  `pelix.security.decorators` also apply to the exported methods. See the
  "Authentication and authorization" section of the remote services
  reference card
* **Breaking:** the dispatcher servlet follows the same rule: reading and
  sending endpoints from other hosts needs `pelix.remote.endpoints.read` and
  `pelix.remote.endpoints.publish`. Set its `pelix.remote.allowed_clients`
  property to the network of a multicast discovery group to accept its
  anonymous requests, or its `pelix.remote.permission` property to `*` to
  accept every one as before
* **Breaking:** when an exported specification is a `Protocol` decorated with
  `@Specification`, only its methods can be called remotely, not the other
  public methods of the implementation
* **Breaking:** imported services have a `service.ranking` of at most -1, so
  that a peer can't outrank the local services. The
  `pelix.remote.import.max_ranking` framework property changes the cap
* New `pelix.remote.auth.required` property of the XML-RPC, JSON-RPC and
  Jabsorb-RPC exporters: requests without credentials get a 401 error
* The importers send credentials given by the
  `pelix.remote.credentials.provider` services, only over HTTPS or to a
  loopback host. `pelix.remote.security` provides one reading a TOML file,
  keyed by the origin of the peer
* New `pelix.remote.import.filter` framework property: an LDAP filter the
  endpoints must match to be imported
* The multicast discovery signs its packets with a key shared by the group,
  and ignores the others, when `pelix.remote.discovery.key.file` is set
* The MQTT discovery signs its messages the same way with
  `pelix.remote.discovery.key.file`. MQTT-RPC calls run as the subject named
  by the new `mqttrpc.peer.name` exporter property (anonymous by default), and
  the MQTT-RPC importer gives up waiting for a reply after
  `pelix.remote.client.timeout`
* A refused remote call gets an `Access denied` or `Authentication required`
  error, without the permission it lacked
* New `pelix.remote.allowed_clients` property of the exporters and of the
  dispatcher servlet: addresses and networks (IPv4, IPv6, CIDR) whose clients
  are allowed without permission, for example the network of a multicast
  discovery group. The client address is the one resolved behind the trusted
  proxies
* Removed the etcd2 discovery provider
  (`pelix.rsa.providers.discovery.discovery_etcd`) and the `etcd2` extra,
  deprecated since iPOPO 3.1.0: use the etcd3 one
  (`pelix.rsa.providers.discovery.etcd3`) instead. This also removes the
  unmaintained `python-etcd` dependency
* Fixed the mDNS discovery: the endpoints read from the mDNS records had
  neither a name nor a server, and were ignored by the transports. The records
  are now browsed before the dispatcher is registered, and the exported
  endpoints are announced without probing, which took more than a second each
* Fixed the mDNS discovery between frameworks of a Windows host: the browsers
  ask for multicast answers there, as Windows gives a unicast answer to a single
  one of the sockets sharing the mDNS port

### Misc

* The log service keeps the exception of the records coming from the `logging`
  module in `LogEntry.exception`, as it already did for `LogService.log()`.
  The traceback, and the frames it references, stay alive until the entry leaves
  the log reader ring (`pelix.log.max_entries`, 100 by default)
* `LogEntry.to_record()` is now part of the `LogEntry` specification: a
  `logging.Formatter` can format any log entry (#111). The `log` shell command
  takes a third argument, a `logging.Formatter` format
* New `LogReader.stream(history, max_size)`: a thread-safe, bounded feed of the
  log entries, discarding the oldest ones when the consumer is too slow
* `LogEntry.logger_name`: the name of the Python logger which emitted an entry
  (None for entries given to the log service), also used as the record name
* Fixed the bundle of the log entries coming from the `logging` module: it was
  looked for by the name of the source file of the record, without its package
  (`LogRecord.module`), which only found the bundles without a package and
  could find the wrong one. It is now the bundle named as the logger of the
  record (`LogRecord.name`), i.e. the one of a module which logs with
  `logging.getLogger(__name__)`
* `InitFileHandler` takes a `search_path` argument: the folders where it looks
  for the default `.pelix.conf` file, instead of `DEFAULT_PATH` (which includes
  the current folder)
* `InitFileHandler.normalize(cwd_first=False)` doesn't force `.` first in
  `sys.path`, where a module of the current folder hides an installed one
* `InitFileHandler.instantiate_components(context, stop_on_error=False)` tries
  all the components and returns the `(name, error)` tuples of the failed ones
* Fixed the paths of an initial configuration containing `~` or an environment
  variable, which were dropped as they were looked for before being expanded

### Documentation

* Added the Typed Event reference card, and updated the EventAdmin, HTTP,
  shell and initial configuration ones
* The quickstart starts the remote shell on its default address, shows its
  login prompt, and gives a Unix socket alternative: it listened on `0.0.0.0`
  without TLS, which the remote shell now refuses

## iPOPO 3.2.4

:::{admonition} Release Date
:class: info

2026-10-08
:::

### Project

* Updated dependencies

### Tests

* Python 3.15 is now fully tested in CI, including for RSA tests

### Services

* Fixed a race in ConfigurationAdmin notifications: a managed service no longer
  gets outdated (or deleted) properties when `update()` (or `delete()`) runs at
  the same time as the notification of a binding
* Fixed a deadlock between ConfigurationAdmin and the iPOPO instances lock, when
  a component updates its configuration from `@Validate`: notifications now
  queue when a service is busy instead of holding its lock across `updated()`
* Fixed flaky FileInstall tests on slow runners

### Shell

* Added `pelix.utilities.StreamBase`, a base class for the file-like objects
* The XMPP shell front-end now uses `pelix.utilities.StreamBase` for its input and output streams

## iPOPO 3.2.3

:::{admonition} Release Date
:class: info

2026-09-19
:::

### Project

* Every module now declares its public API in `__all__`, which is checked by
  the tests
* Added a `CLAUDE.md` file

### Dependencies

* Added `tomli` (Python 3.10 only) and the optional `bcrypt` extra
* The etcd3 discovery provider now requires `protobuf` 6.33.2 or newer

### Pelix

* Fixed the ranking order of `find_service_references()` and the filtering of
  `get_service_references()`
* Empty or blank specification names are now refused
* An escaped star (`\*`) is no longer handled as a wildcard in LDAP filters
* `ThreadPool` tasks now run in a copy of the context of their caller

### iPOPO

* `@Requires` and its variants accept several specifications: services must
  provide all of them, or any of them with `match_any=True`
* Components can be managed by ConfigurationAdmin, with the new
  `pelix.ipopo.configadmin` bundle
  ([#112](https://github.com/tcalmant/ipopo/issues/112))
* Added `reconfigure()` and `get_instance_properties()` to the iPOPO service,
  and `update()` to its waiting list
* Decorator misuse now raises an error instead of logging a warning (breaking
  change)
* `RequiresBroadcast.handle_call()` now returns `True` only if a call succeeded
  (breaking change)
* Fixed float timeout overrides of `@Temporal`

### Services

* Fixed deadlocks in ConfigurationAdmin
  ([#114](https://github.com/tcalmant/ipopo/issues/114)) and FileInstall
* Fixed the ordering of ConfigurationAdmin notifications, and each managed
  service now gets its own copy of the properties
* The JSON persistence of ConfigurationAdmin now writes atomically and ignores
  the other files of its folder

### HTTP service

* Added CORS support, with the new `pelix.http.cors` bundle
* Added HTTP Basic authentication, based on `pelix.security`
* Request paths are normalized before routing: a malformed path gets a 400 error
* The asynchronous service now carries the context variables of the request
  into the servlet
* Fixed the route selection of `RestDispatcher` when a parameter is not given

### Remote

* The etcd3 gRPC code is now generated from the upstream `.proto` files, and
  its package was renamed to `pelix.rsa.providers.discovery.etcd3.rpc`
* Fixed `pelix.rsa.time_since_epoch()`, the RSA unregistration events and the
  handling of string intents
* Fixed the handling of malformed and updated records in mDNS discovery

### Shell

* The remote shell can now authenticate its users, with a certificate or a
  password
* Fixed the console completion of an empty line

### Authentication and authorization

* Added the `pelix.security` package: a transport-neutral notion of a caller
  (identity, groups, roles and permissions), with `.htpasswd`, TOML policy and
  certificate stores, brute-force throttling and audit events.
  Nothing is permissive by default

### Security

All versions up to 3.2.2 are affected.

* Servlet paths are now matched case-sensitively (breaking change: see
  `pelix.http.case_sensitive_paths` to opt out) and are no longer vulnerable to
  path traversal
* The 404 error page only lists the servlet paths if `pelix.http.debug` is set
* Specification names holding LDAP special characters are now refused, and the
  shell `sd` command no longer injects its argument in an LDAP filter
* The remote shell now limits the length of a line, the idle and login times,
  and the number of clients

### Tests

* Added tests for the discovery providers, RSA, the console and `ipv6utils`

## iPOPO 3.2.2

:::{admonition} Release Date
:class: info

2026-08-10
:::

### Project

* Added a `SECURITY.md` file, describing how to notify the project about security
  issues
* `uv` is now used to handle the development environment: `uv.lock` is part of
  the repository and the continuous integration uses `uv sync --all-extras`.
  The `requirements.txt` file has been removed
* Added a Dependabot configuration for both the project and the documentation
* Added the generation of a Software Bill of Materials (SBOM), in the CycloneDX
  format (JSON and XML).
  It is kept as an artifact of the `SBOM` workflow, and is attached to the
  GitHub releases. The published SBOM also lists the released artifacts and
  their SHA-256 digests
* Releases are now built and published by the `Publish` workflow, triggered by
  the push of a signed tag. Nothing is uploaded from a developer machine
  anymore
* iPOPO is now published to PyPI using Trusted Publishing: the upload is
  authenticated with a short-lived OpenID Connect token instead of a long-lived
  API token, and each artifact carries a [PEP 740](https://peps.python.org/pep-0740/)
  attestation, verifiable on PyPI
* Added a SLSA build provenance attestation to the released artifacts, which can
  be checked with `gh attestation verify <file> --repo tcalmant/ipopo`
* Release tags are now annotated and signed with the maintainer GPG key
* The notes of a GitHub release are now generated from this changelog, and a
  release fails if the version is inconsistent across `pyproject.toml` and the
  modules of `pelix`
* Added a `CHANGELOG.md` file at the root of the repository, pointing to these
  release notes
* Documented in `SECURITY.md` how long a version is supported and how to verify
  the integrity of a release
* Overall linting and typing review. `ruff check`, `ruff format --check` and
  `ty check pelix/ tests/` are now part of the continuous integration, so that
  they keep returning no error.
* The documentation is now built with the `-W` flag in the continuous
  integration, *i.e.* warnings are considered as errors
* `ruff` is now the only linter and formatter of the project. `pylintrc` and
  `[tool.black]` configurations have been removed.
  `CONTRIBUTING.md` and `README.rst` now describe the commands the continuous
  integration runs
* Added `ruff` and `ty` to the `dev` dependency group, so that `uv sync` gives
  the tools the continuous integration uses
* Removed `setup.cfg` as it only declared a Python 2/3 universal wheel, which
  doesn't apply to iPOPO 3.x
* Added an empty `py.typed` as per [PEP 561](https://peps.python.org/pep-0561/)
* Coverage reports don't count the `if TYPE_CHECKING:` blocks nor the
  `@overload` declarations anymore, as they are never executed at run time

### Security

All versions up to 3.2.1 are affected.

* The Zeroconf/mDNS discovery provider no longer calls `eval()` on the values it
  reads from mDNS records.
  Those records are sent over unauthenticated multicast, meaning any host on the
  local link could execute arbitrary code in the framework process.
  Values using the `pelix-type:` pseudo-serialization are now converted with an
  explicit list of supported types (`bool`, `float`, `int` and `str`): values of
  any other type are kept as strings instead of being interpreted
* Remote callers can now only reach the public API of an exported service.
  The method name given by the caller was passed to `getattr()` without any
  check, so a caller could reach any member of the service: reading its internal
  state with `__getattribute__`, resetting it with `__init__`, or calling its
  private methods.
  Special members (leading underscore), dotted names and non-callable attributes
  are now refused, in both Pelix Remote Services (all RPC transports) and the
  Remote Service Admin
* The JSON persistence of Configuration Admin now refuses PIDs containing a path
  separator.
  A PID is used as a file name, so a PID like `../../some/file` could be used to
  read, write or delete a file outside of the configuration folder.
  PIDs are otherwise unchanged: only `/`, `\` and the null character are refused
* The HTTP services don't send the details of an error to the clients anymore.
  The stack trace of any error raised by a servlet was sent in the 500 error
  page, describing the server (file paths, packages in use) and often the data
  it was handling (through the message of the exception).
  Error pages now only give an error ID, which allows to find the details of the
  error in the logs of the server.
  Set the new `pelix.http.debug` property to get the previous behaviour, e.g. in
  a development environment
* The EDEF XML readers now refuse documents declaring a document type (DTD).
  Entities can only be declared in a DTD, and their expansion can make a parser
  allocate a huge amount of memory from a small document ("billion laughs").
  EDEF documents are read from the network by the MQTT, Redis and ZooKeeper
  discovery providers, and have no use for a DTD.
  Recent versions of `expat` limit that expansion, but Pelix also supports
  systems where it is not the case
* The remote shell now logs an error when `pelix.shell.ssl.cert` is set without
  `pelix.shell.ssl.ca`.
  In that case, the shell requires a client certificate but validates it against
  the system trust store, meaning any certificate signed by any publicly trusted
  authority is accepted.
  The configuration is only reported in this release, to avoid breaking existing
  deployments in a patch version: **it will be refused in iPOPO 3.3.0**
* The XMPP shell can now verify the certificate of the XMPP server, with the new
  `shell.xmpp.tls.verify` property (or the `--tls-verify` argument of
  `python -m pelix.shell.xmpp`).
  The XMPP shell is a full remote administration channel, but it gave no way to
  follow the hardening guidance of `SECURITY.md`: it always used the
  `ssl_verify=False` default of `pelix.misc.xmpp`, so an attacker able to
  intercept the connection could impersonate the server and capture the
  credentials.
  The property **defaults to `0`**, keeping the previous behaviour in a patch
  version: **it will default to `1` in iPOPO 3.3.0**
* The HTTP services now bound the requests they handle.
  A `POST` request without a `Content-Length` header made the synchronous
  service read its body until the client closed the connection: the handling
  thread was blocked for as long as the client wanted, and being neither a
  daemon nor tracked by the server, it also prevented the interpreter from
  exiting.
  Such a request is now considered as having an empty body.
  Two properties were added to limit the resources a single client can use:
  `pelix.http.max_body_size` (1 MiB by default), which answers a 413 error code
  to a bigger request, and `pelix.http.socket_timeout` (60 seconds by default),
  which answers a 408 error code to a client which takes too long to send its
  request.
  Both accept a value lesser than or equal to 0 to remove the limit.
  The timeout is only applied by the synchronous service: the asynchronous one
  leaves the timeouts of the connections to `aiohttp`
* The `read_data()` method of a request given to an asynchronous servlet
  (`do_async_*`) was not limited at all.
  It read the body itself instead of going through the reader of `aiohttp`,
  which is where the size of the body of the other requests was checked.
  It now applies `pelix.http.max_body_size` in both cases: on the announced size
  of the body and, for a chunked request which declares none, on the bytes
  actually read.
  Note that `get_rfile()` gives the raw input stream in both HTTP services: a
  servlet reading it instead of calling `read_data()` is responsible for
  limiting what it reads

### Utilities

* Multicast socket utility accepts `0` as port (random port), and now returns
  the bound port in addition to the socket and the bound address.

### Remote

* Fixed the serialization of Zeroconf/mDNS properties: a value that JSON can't
  handle (a `set`, a custom object, ...) raised a `TypeError` that aborted the
  export of the whole endpoint. Such values are now logged and sent as strings

### HTTP service

* Shared code of synchronous and asynchronous HTTP services has been moved to
  a common base class in the `pelix.http._base` module. It is intended for
  internal use only
* Stopping the asynchronous HTTP service doesn't raise an error anymore when its
  event loop is still running.
  `aiohttp` keeps a connection alive for a few seconds after a refused request,
  to read and discard the body the client is still sending, which can outlast
  the delay the service waits for its thread
* The threads handling the requests of the synchronous HTTP service are now
  registered by `ThreadingMixIn`, so that stopping the service waits for the
  requests being handled instead of ignoring them. They keep the name giving
  the address of their client, and are still marked as daemons according to the
  `daemon_threads` flag of the server, which `ThreadingMixIn` applies itself
* Added the `pelix.http.BodyTooLargeError` exception, raised by `read_data()`
  when a request declares a body bigger than `pelix.http.max_body_size`.
  Servlets don't have to handle it: the HTTP service answers a 413 error code
* A servlet can now override `pelix.http.max_body_size` for the requests it
  handles, by giving it as a service property (next to `pelix.http.path`) or in
  the `parameters` argument of `register_servlet()`.
  The limit of the HTTP service is a sane default for a servlet handling forms,
  but not for one carrying RPC payloads: without this, accepting a big body on
  a single path meant raising the limit of the whole server

### Shell

* The remote shell lets `ThreadingMixIn` start the threads handling its clients,
  like the HTTP service does, instead of starting them itself. Their name and
  their daemon flag are unchanged: the threads are simply registered by the
  server, which would let it wait for them if they ever stopped being daemons

### Documentation

* The `@Specification` decorator is now described in the *Services* reference
  card and in the API documentation: the name it stores, the declaration of
  several specifications at once, the behaviour on inheritance and the
  `ignore_parent` argument.
  It also explains why a specification should be given an explicit name: the
  framework otherwise falls back on the name of the class, so two unrelated
  bundles declaring a `Store` protocol share the same specification
* Documented the behaviour changes of this release where they are used: the
  restriction of the PIDs accepted by the Configuration Admin persistence, the
  restriction of the members reachable by a remote caller and the types
  supported by the Zeroconf/mDNS properties
* The reference card of the asynchronous HTTP service now lists the properties
  it had missed (`pelix.http.debug` and `pelix.http.max_body_size`) and the
  per-servlet body size limit
* The mDNS discovery reference card doesn't ask to patch `pyzeroconf` anymore:
  that library was replaced by `zeroconf` a long time ago
* Fixed dead links, and typos found by `codespell`

### Tests

* Added tests for the Zeroconf/mDNS property serialization
* Added tests for the restrictions applied when calling an exported service
* Added tests for the handling of PIDs by the Configuration Admin persistence
* Added tests for the content of the HTTP error pages
* Added tests for the rejection of XML document type declarations
* Added tests for the code shared by the HTTP service implementations
* Python 3.15 is now tested in CI, except for RSA which has some dependencies
  not yet available pre-built for that version
* Added tests for the TLS configuration of the remote and XMPP shells
* Added tests for the body size limit, the socket timeout and the lifecycle of
  the request handling threads of the HTTP services
* Added a test for the name and the daemon flag of the threads handling the
  clients of the remote shell
* The MQTT service and EventAdmin MQTT bridge tests are now skipped when no
  broker is available
* Fixed the test infrastructure composition for SELinux

## iPOPO 3.2.1

:::{admonition} Release Date
:class: info

2026-07-13
:::

### Project

* Removed `setup.py` as we're only using `pyproject.toml` now
* Fixed wrong module references and Python 2 remnants in the documentation

### Pelix

* Fixed LDAP filter when looking up services with multiple specifications
* Use `re` to handle LDAP filters with a joker (`*`)
* Fixed potential deadlock in `ThreadPool.clear()`
* Removed unnecessary intermediate state reset if the `Bundle.stop()` activator fails

### iPOPO

* Fixed error when updating a property on a killed component

### Tests

* Tests depending on external servers (etcd, MQTT, Redis, XMPP, ZooKeeper)
  are now skipped when the `tests-infra` containers are not running
* Added tests for shell and utilities

## iPOPO 3.2.0

:::{admonition} Release Date
:class: info

2026-05-16
:::

### Dependencies

* Upgraded dependencies
  * Updated `grpcio` to 1.80
  * Updated `kazoo` to 2.11
  * Updated `osgiservicebridge` to 1.5.9
  * Updated `redis` to 7.4
  * Updated `slixmpp` to 1.12 for Python 3.10 and 1.15 for Python 3.11+
  * Updated `zeroconf` to 0.148.0
* Removed `Pipfile`

### Project

* Updated documentation
* Scott Lewis (@scottslewis) added a Remote Tools Server sample (see pull request [#170](https://github.com/tcalmant/ipopo/pull/170))
* Added Python 3.14 as continuous integration target

### HTTP service

* Added an asynchronous HTTP service, based on [`aiohttp`](https://github.com/aio-libs/aiohttp)
  * Supports Server Sent Events (SSE) and WebSockets

## iPOPO 3.1.0

:::{admonition} Release Date
:class: info

2025-04-27
:::

### Project

* Addition of the `pyproject.toml` file

### Dependencies

* Updated and fixed [SliXMPP](https://pypi.org/project/slixmpp/) to 1.10
* Updated `osgiservicebridge` to 1.5.8
* Removed `etcd3` dependency

### Remote Services Admin

* Scott Lewis (@scottslewis) replaced the etcd3 implementation by a custom one
  (see issue [#143](https://github.com/tcalmant/ipopo/issues/143)
  and pull request [#145](https://github.com/tcalmant/ipopo/pull/145))
* The etcd2 endpoint discovery is now **deprecated**.
  Removal is expected in next minor version (3.2) or when it breaks.


### XMPP client

* `pelix.misc.xmpp.BasicBot` doesn't inherit `slixmpp.ClientXMPP` anymore,
  but is the class to call to create an XMPP client.
  This ensures that the client will run in a specific thread with a valid
  asyncio loop and will forward common methods to that thread.
  Its main purpose is to provide a non-async API toward the underlying bot.

* XMPP bots should now inherit `pelix.misc.xmpp.XMPPBotClient` which behaves
  like the previous `BasicBot` class (without asyncio loop handling)
  and inherits `slixmpp.ClientXMPP`.


## iPOPO 3.0.0

:::{admonition} Release Date
:class: info

2024-08-26
:::

### Project

* Dropped support for Python 2.7 and versions earlier than 3.10
* Kept compatibility with iPOPO 1.0 on API level
* Moved from Travis-CI to GitHub actions to test project against Python 3.10, 3.11 and 3.12
* Added type hints where possible
* Support types in specifications
* Documentation updates
* Fixed most deprecation warnings from Python 3.12

### Dependencies

* Upgraded Eclipse Paho to 2.1
* Replaced [SleekXMPP](https://github.com/fritzy/SleekXMPP)
  by [SliXMPP](https://pypi.org/project/slixmpp/)

### Remote Services Admin

* Added an etcd3 discovery provider
* Updated `osgiservicebridge` to 1.5.7 because of `protobuf` version issues

### Tests

* Fixed link to Karaf

## iPOPO 1.0.2

:::{admonition} Release Date
:class: info

2023-10-28
:::

### iPOPO

* Fixed component not being validated correctly on filter update in the
  `@RequiresVarFilter` handler.
  See [#119](https://github.com/tcalmant/ipopo/issues/113) for more details.

## iPOPO 1.0.1

:::{admonition} Release Date
:class: info

2020-11-10
:::

### iPOPO

* Added a `RequiresBroadcast` decorator, which injects a proxy that
  broadcasts calls to all services matched by the requirement. It also
  transparently ignores calls when no service matches the requirement.

### Misc

* `ConfigurationAdmin` default persistence can now be disabled by
  setting the `pelix.configadmin.persistence.default.disable`
  framework property to any non-empty value.
  See [#113](https://github.com/tcalmant/ipopo/issues/113) for more details.
* Added a `to_record()` method in `LogEntry` objects. This converts
  the Pelix entry to a `logging.LogRecord` object, which can then be
  formatted using standard formatters. Note that some information is
  missing, like the place the log record is from (file path and line).

## iPOPO 1.0.0

:::{admonition} Release Date
:class: info

2020-01-19
:::

### Project

* The Pelix/iPOPO is now split in two branches: iPOPO (`v1` branch)
  and ipopo2 (`v2` branch). The `v2` branch requires Python 3.7+,
  whereas `v1` will keep compatibility with Python 2.7.

### Pelix

* Fixed an error when starting the framework after having loaded
  native modules, *e.g.* `numpy`. These modules don't have a
  `__path__` set, which case was not handled when the framework
  normalizes the existing module paths.
* Fixed an invalid import of `collections` abstract classes for Python
  3.3+ in `pelix.internals.hooks`.

## iPOPO 0.8.1

:::{admonition} Release Date
:class: info

2018-11-17
:::

### Pelix

* Fixed a memory leak in the thread pool implementation. The patch comes from
  issue #35 of the [jsonrpclib-pelix](https://github.com/tcalmant/jsonrpclib/)
  project.

### Remote Services

* Fixed a deadlock in the Py4J provider (issue #100), contributed by
  Scott Lewis (@scottslewis).
  See [#101](https://github.com/tcalmant/ipopo/pull/101) for more details.
* Use a local `etcd` server in Travis-CI instead of a public one.

## iPOPO 0.8.0

:::{admonition} Release Date
:class: info

2018-08-19
:::

### Project

* Version bump to 0.8 as the addition of Remote Service Admin is a big step forward.
* Fixed unit tests for `pelix.threadpool`
* Added a word about Python 3.7 dataclasses in the iPOPO reference card
* All the source code has been reformatted with
  [black](https://github.com/psf/black) (`black -l 80 pelix`)

### Remote Services

* Added the implementation of Remote Service Admin OSGi specification,
  contributed by Scott Lewis (@scottslewis). This is a major feature
  which intends to be used instead of Pelix Remote Services. The
  latter will be kept for retro-compatibility reasons.

## iPOPO 0.7.1

:::{admonition} Release Date
:class: info

2018-06-16
:::

### Project

* Added a CONTRIBUTING description file to describe the code style
* The `zeroconf` dependency is now forced to version 0.19, to stay
  compatible with Python 2.7
* Changed them in the documentation (back to standard ReadTheDocs theme)
* Added some reference cards in the documentation:
  initial configuration file, shell, shell report

### Pelix

* Added support for Event Listeners Hooks.
  See [#88](https://github.com/tcalmant/ipopo/pull/88) for more details.
* Fixed `Framework.delete()` when framework was already stopped.

### iPOPO

* Added `@ValidateComponent` and `@InvalidateComponent` decorators.
  They allow to define callback methods for component in/validation
  with access to component context and properties (read-only).
  `@Validate` and `@Invalidate` decorators are now simple aliases to
  those decorators.
* Checked behaviour with *data classes*, introduced in Python 3.7: all
  seems to work perfectly. See [#89](https://github.com/tcalmant/ipopo/issues/89)
  for more details.

### Shell

* New shell completion system: completion is now extensible and can
  work with both commands and arguments. This system relies on `readline`.
* Added a TLS version of the shell. Its usage and the generation of
  certificates are described in the Pelix Shell reference card in the
  documentation.
* `ShellSession.write_line()` can now be called without argument
  (prints an empty line)

### Misc

* Fixed the access bug to the Python LogRecord message in the Log Service

## iPOPO 0.7.0

:::{admonition} Release Date
:class: info

2017-12-30
:::

### Project

* Removed Python 2.6 compatibility code
* New version of the logo, with SVG sources in the repository
* Added some tests for `install_package()`

### Pelix

* When a bundle is stopped, the framework now automatically releases
  the services it consumed. This was required to avoid stale
  references when using (prototype) service factories.

  **WARNING:** this can lead to issues if you were using stale references to
  pass information from one bundle version to another (which is bad).
* Added support for Prototype Service Factories, which were missing
  from issue [Service Factories (#75)](https://github.com/tcalmant/ipopo/issues/75).
* Handle deprecation of the `imp` module (see #85)
* Added a `delete()` method to the `Framework` class.
  The `FrameworkFactory` class can now be fully avoided by developers.

## iPOPO 0.6.5

:::{admonition} Release Date
:class: info

2017-09-17
:::

### Project

* Project documentation migrated to [Read The Docs](https://ipopo.readthedocs.io/)
  as the previous documentation server crashed.
  All references to the previous server (`coderxpress.net`) have been removed.
* The documentation is being completely rewritten while it is converted from
  Dokuwiki to Sphinx.
* Removed Pypy 3 from Travis-CI/Tox tests, as it is not compatible with pip.

### Pelix

* The import path normalization now ensures that the full path of the
  initial working directory is stored in the path, and that the
  current working directory marker (empty string) is kept as the first
  entry of the Python path.
* Merged [#65](https://github.com/tcalmant/ipopo/pull/65), to ignore import
  errors when normalizing the Python path.
* Merged [#68](https://github.com/tcalmant/ipopo/pull/68), correcting the
  behaviour of the thread pool.

### iPOPO

* The `@Validate` method of components is now always called after the
  bundle activator has returned.
  ([#66](https://github.com/tcalmant/ipopo/issues/66))
* Added a `get_instance(name)` method to access to the component
  instance object by its name.
  ([#74](https://github.com/tcalmant/ipopo/issues/74))

### HTTP

* Added some utility methods to `HttpServletRequest`:
  * `get_command()`: get the HTTP command of the request
  * `get_prefix_path()`: get the servlet prefix path
  * `get_sub_path()`: get the part of the path corresponding to the servlet
    (*i.e.* without the prefix path)
* `get_servlet()` now returns the servlet prefix along with the
  servlet and the server parameters.
* Added a `pelix.https` service property and an `is_https()` service
  method to indicate that the server uses HTTPS.
* Added a utility module, `pelix.http.routing`, which eases the
  routing of HTTP requests with decorators like `@Http`, `@HttpGet`, ...
* Merged [#70](https://github.com/tcalmant/ipopo/pull/70), avoiding remote
  HTTP servlets to be used by the local HTTP server.

### Remote Services

* JSON-RPC and XML-RPC transports providers now support HTTPS.
* Added a [Redis](https://redis.io/)-based discovery provider, working
  with all HTTP-based transport providers.

### Shell

* Added the *Configuration Handler*, which allows to give a JSON file
  to set the initial configuration of a framework: properties,
  bundles, instances, ...

## iPOPO 0.6.4

:::{admonition} Release Date
:class: info

2016-06-12
:::

### iPOPO

* Added `@RequiresVariableFilter`, which works like `@Requires` but
  also supports the use of component properties as variables in LDAP
  filter.
* Added `@HiddenProperty`, which extends `@Property`, but ensures that
  the property key and value won't be seen in the description API nor
  in the shell. (it will stay visible using the standard reflection
  API of Python)

### HTTP Service

* The HTTP basic component now support HTTPS. It is activated when
  given two files (a certificate and a key) in its component
  properties. A password can also be given if the key file is
  encrypted. This is a prototype feature and should be used carefully.
  Also, it should not be used with remote services.

### Services

* A new *log service* has been added to this version, though the
  `pelix.misc.log` bundle. It provides the OSGi API to log traces, but
  also keeps track of the traces written with the `logging` module.
  The log entries can be accessed locally (but not through remote
  services). They can be printed in the shell using commands provided
  by pelix.shell.log.

## iPOPO 0.6.3

:::{admonition} Release Date
:class: info

2015-10-23
:::

### Project

* iPOPO now has a logo ! (thanks to @debbabi)
* README file has been rewritten
* Better PEP-8 compliance
* Updated `jsonrpclib-pelix` requirement version to 0.2.6

### Framework

* Optimization of the service registry (less dictionaries, use of sets, ...)
* Added the `hide_bundle_services()` to the service registry. It is by
  the framework to hide the services of a stopping bundle from
  `get_service_reference` methods, and before those services will be
  unregistered.
* Removed the deprecated `ServiceEvent.get_type()` method

### iPOPO

* Optimization of StoredInstance (handlers, use of sets, ...)

### HTTP Service

* Added a `is_header_set()` method to the HTTPServletResponse bean.
* Response headers are now sent on `end_headers()`, not on
  `set_header()`, to avoid duplicate headers.
* The request queue size of the basic HTTP server can now be set as a
  component property (`pelix.http.request_queue_size`)

### Remote Services

* Added support for keyword arguments in most of remote services
  transports (all except XML-RPC)
* Added support for `pelix.remote.export.only` and
  `pelix.remote.export.none` service properties.
  `pelix.remote.export.only` tells the exporter to export the given
  specifications only, while `pelix.remote.export.none` forbids the
  export of the service.

### Shell

* The `pelix.shell.console` module can now be run as a main script
* Added the *report* shell command
* Added the name of *varargs* in the signature of commands
* Corrected the signature shown in the help description for static methods
* Corrected the *thread* and *threads* shell commands for Pypy

### Utilities

* Updated the MQTT client to follow the new API of Eclipse Paho MQTT Client

### Tests

* Travis-CI: Added Python 3.5 and Pypy3 targets
* Better configuration of coverage
* Added tests for the remote shell
* Added tests for the MQTT client and for MQTT-RPC

## iPOPO 0.6.2

:::{admonition} Release Date
:class: info

2015-06-17
:::

### iPOPO

* The properties of a component can be updated when calling the
  `retry_erroneous()` method. This allows to modify the configuration
  of a component before trying to validate it again (HTTP port, ...).
* The `get_instance_details()` dictionary now always contains a
  *filter* entry for each of the component requirement description,
  even if not filter has been set.

### HTTP Service

* Protection of the `ServletRequest.read_data()` method against empty
  or invalid `Content-Length` headers

### Shell

* The `ipopo.retry` shell command accepts properties to be reconfigure
  the instance before trying to validate it again.
* The bundle commands (*start*, *stop*, *update*, *uninstall*) now
  print the name of the bundle along with its ID.
* The `threads` and `threads` shell commands now accept a stack depth
  limit argument.

## iPOPO 0.6.1

:::{admonition} Release Date
:class: info

2015-04-20
:::

### iPOPO

* The stack trace of the exception that caused a component to be in
  the `ERRONEOUS` state is now kept, as a string. It can be seen
  through the `instance` shell command.

### Shell

* The command parser has been separated from the shell core service.
  This allows to create custom shells without giving access to Pelix
  administration commands.
* Added `cd` and `pwd` shell commands, which allow changing the
  working directory of the framework and printing the current one.
* Corrected the encoding of the shell output string, to avoid
  exceptions when printing special characters.

### Remote Services

* Corrected a bug where an imported service with the same endpoint
  name as an exported service could be exported after the
  unregistration of the latter.

## iPOPO 0.6.0

:::{admonition} Release Date
:class: info

2015-03-12
:::

### Project

* The support of Python 2.6 has been removed

### Utilities

* The XMPP bot class now supports anonymous connections using SSL or
  StartTLS. This is a workaround for
  [#351](https://github.com/fritzy/SleekXMPP/issues/351) of
  [SleekXMPP](https://github.com/fritzy/SleekXMPP).

## iPOPO 0.5.9

:::{admonition} Release Date
:class: info

2015-02-18
:::

### Project

* iPOPO now works with IronPython (tested inside Unity 3D)

### iPOPO

* Components raising an error during validation goes in the
  `ERRONEOUS` state, instead of going back to `INVALID`. This avoids
  trying to validate them automatically.
* The `retry_erroneous()` method of the iPOPO service and the `retry`
  shell command allows to retry the validation of an `ERRONEOUS` component.
* The `@SingletonFactory` decorator can replace the
  `@ComponentFactory` one. It ensures that only one component of this
  factory can be instantiated at a time.
* The `@Temporal` requirement decorator allows to require a service
  and to wait a given amount of time for its replacement before
  invalidating the component or while using the requirement.
* `@RequiresBest` ensures that it is always the service with the best
  ranking that is injected in the component.
* The `@PostRegistration` and `@PreUnregistration` callbacks allows
  the component to be notified right after one of its services has
  been registered or will be unregistered.

### HTTP Service

* The generated 404 page shows the list of registered servlets paths.
* The 404 and 500 error pages can be customized by a hook service.
* The default binding address is back to `0.0.0.0` instead of
  `localhost` (for those who used the development version).

### Utilities

* The `ThreadPool` class is now a cached thread pool. It now has a
  minimum and maximum number of threads: only the required threads are
  alive. A thread waits for a task during 60 seconds (by default)
  before stopping.

## iPOPO 0.5.8

:::{admonition} Release Date
:class: info

2014-10-13
:::

### Framework

* `FrameworkFactory.delete_framework()` can be called with `None` or
  without argument. This simplifies the clean up afters tests, etc.
* The list returned by `Framework.get_bundles()` is always sorted by bundle ID.

### iPOPO

* Added the `immediate_rebind` option to the `@Requires` decorator.
  This indicates iPOPO to not invalidate then re-validate a component
  if a service can replace an unbound required one. This option only
  applies to non-optional, non-aggregate requirements.

### Shell

* The I/O handler is now part of a `ShellSession` bean. The latter has
  the same API as the I/O handler so there is no need to update
  existing commands. I/O Handler write methods are now synchronized.
* The shell supports variables as arguments, *e.g.* `echo $var`. See
  [string.Template](https://docs.python.org/3/library/string.html#template-strings-pep292)
  for more information. The Template used in Pelix Shell allows `.` (dot) in names.
* A special variable `$?` stores the result of the last command which
  returned a result, *i.e.* anything but `None` or `False`.
* Added *set* and *unset* commands to work with variables
* Added the *run* command to execute a script file.
* Added protection against `AttributeError` in *threads* and *thread*

## iPOPO 0.5.7

:::{admonition} Release Date
:class: info

2014-09-18
:::

### Project

* Code review to be more PEP-8 compliant
* [jsonrpclib-pelix](https://pypi.org/project/jsonrpclib-pelix/) is
  now an install requirement (instead of an optional one)

### Framework

* Forget about previous global members when calling `Bundle.update()`.
  This ensures to have a fresh dictionary of members after a bundle update
* Removed `from pelix.constants import *` in `pelix.framework`: only
  use `pelix.constants` to access constants

### Remote Services

* Added support for endpoint name reuse
* Added support for synonyms: specifications that can be used on the
  remote side, or which describe a specification of another language
  (*e.g.* a Java interface)
* Added support for a `pelix.remote.export.reject` service property:
  the specifications it contains won't be exported, event if
  indicated in `service.exported.interfaces`.
* JABSORB-RPC:
  * Use the common `dispatch()` method, like JSON-RPC
* MQTT(-RPC):
  * Explicitly stop the reading loop when the MQTT client is disconnecting
  * Handle unknown correlation ID

### Shell

* Added a `loglevel` shell command, to update the log level of any logger
* Added a `--verbose` argument to the shell console script
* Remote shell module can be ran as a script

### HTTP Service

* Remove double-slashes when looking for a servlet

### XMPP

* Added base classes to write a XMPP client based on
  [SleekXMPP](https://github.com/fritzy/SleekXMPP)
* Added a XMPP shell interface, to control Pelix/iPOPO from XMPP

### Miscellaneous

* Added an IPv6 utility module, to setup double-stack and to avoids
  missing constants bugs in Windows versions of Python
* Added a `EventData` class: it acts like `Event`, but it allows to
  store a data when setting the event, or to raise an exception in all
  callers of `wait()`
* Added a `CountdownEvent` class, an `Event` which is set until a
  given number of calls to `step()` is reached
* `threading.Future` class now supports a callback methods, to avoid
  to actively wait for a result.

## iPOPO 0.5.6

:::{admonition} Release Date
:class: info

2014-04-28
:::

### Project

* Added samples to the project repository
* Removed the static website from the repository
* Added the project to [Coveralls](https://coveralls.io/)
* Increased code coverage

### Framework

* Added a `@BundleActivator` decorator, to define the bundle activator
  class. The `activator` module variable should be replaced by this decorator.
* Renamed specifications constants: from `XXX_SPEC` to `SERVICE_XXX`

### iPOPO

* Added a *waiting list* service: instantiates components as soon as
  the iPOPO service and the component factory are registered
* Added `@RequiresMap` handler
* Added an `if_valid` parameter to binding callbacks decorators:
  `@Bind`, `@Update`, `@Unbind`, `@BindField`, `@UpdateField`,
  `@UnbindField`. The decorated method will be called if and only if
  the component valid.
* The `get_factory_context()` from `decorators` becomes public to ease
  the implementation of new decorators

### Remote Services

* Large rewriting of Remote Service core modules
  * Now using OSGi Remote Services properties
  * Added support for the OSGi EDEF file format (XML)
* Added an abstract class to easily write RPC implementations
* Added mDNS service discovery
* Added an MQTT discovery protocol
* Added an MQTT-RPC protocol, based on Node.js
  [MQTT-RPC module](https://github.com/wolfeidau/mqtt-rpc)
* Added a Jabsorb-RPC transport. Pelix can now use Java services and vice-versa, using:
    * [Cohorte Remote Services](https://github.com/cohorte/cohorte-remote-services)
    * [Eclipse ECF](https://wiki.eclipse.org/ECF/) and the
      [Jabsorb-RPC provider](https://github.com/cohorte/cohorte-remote-services/tree/master/deprecated/org.cohorte.ecf.provider.jabsorb)

### Shell

* Enhanced completion with `readline`
* Enhanced commands help generation
* Added arguments to filter the output of `bl`, `sl`, `factories` and `instances`
* Corrected `prompt` when using `readline`
* Corrected `write_lines()` when not giving format arguments
* Added an `echo` command, to test string parsing

### Services

* Added support for *managed service factories* in ConfigurationAdmin
* Added an EventAdmin-MQTT bridge: events from EventAdmin with an
  `event.propagate` property are published over MQTT
* Added an early version of an MQTT Client Factory service

### Miscellaneous

* Added a `misc` package, with utility modules and bundles:
  * `eventadmin_printer`: an EventAdmin handler that prints
    or logs the events it receives
  * `jabsorb`: converts dictionary from and to the Jabsorb-RPC format
  * `mqtt_client`: a wrapper for the [Paho](https://eclipse.dev/paho/)
     MQTT client, used in MQTT discovery and MQTT-RPC.

## iPOPO 0.5.5

:::{admonition} Release Date
:class: info

2013-11-15
:::

### Project

The license of the iPOPO project is now the
[Apache Software License 2.0](https://www.apache.org/licenses/LICENSE-2.0.html).

### Framework

* `get_*_service_reference*()` methods have a default LDAP filter set to `None`.
  Only the service specification is required, event if set to `None`.
* Added a context `use_service(context, svc_ref)`, that allows to
  consume a service in a `with` block.

### iPOPO

* Added the *Handler Factory* pattern: all instance handlers are
  created by their factory, called by iPOPO according to the handler
  IDs found in the factory context. This will simplify the creation of
  new handlers.

### Services

* Added the `ConfigurationAdmin` service
* Added the `FileInstall` service

## iPOPO 0.5.4

:::{admonition} Release Date
:class: info

2013-10-01
:::

### Project

* Global speedup replacing `list.append()` by `bisect.insort()`.
* Optimizations in handling services, components and LDAP filters.
* Some classes of Pelix framework and iPOPO core modules extracted to new modules.
* Fixed support of Python 2.6.
* Replaced Python 3 imports conditions by *try-except* blocks.

### iPOPO

* `@Requires` accepts only one specification
* Added a context `use_ipopo(bundle_context)`, to simplify the usage
  of the iPOPO service, using the keyword `with`.
* `get_factory_details(name)` method now also returns the ID of the
  bundle provided the component factory, and the component instance
  properties.
* Protection of the unregistration of factories, as a component can
  kill another one of the factory during its invalidation.

### Remote Services

* Protection of the unregistration loop during the invalidation of
  JSON-RPC and XML-RPC exporters.
* The *Dispatcher Servlet* now handles the *discovered* part of the
  discovery process. This simplifies the *Multicast Discovery*
  component and suppresses a socket bug/feature on BSD (including Mac OS).

### Shell

* The help command now uses the `inspect` module to list the required
  and optional parameters.
* `IOHandler` now has a `prompt()` method to ask the user to enter a line.
  It replaces the `read()` method, which was to buggy.
* The `make_table()` method now accepts generators as parameters.
* Remote commands handling removed: `get_methods_names()` is not used anymore.

## iPOPO 0.5.3

:::{admonition} Release Date
:class: info

2013-08-01
:::

### iPOPO

* New `get_factory_details(name)` method in the iPOPO service, acting
  like `get_instance_details(name)` but for factories. It returns a
  dictionary describing the given factory.
* New `factory` shell command, which describes a component factory:
  properties, requirements, provided services, ...

### HTTP Service

* Servlet exceptions are now both sent to the client and logged locally

### Remote Services

* Data read from the servlets or sockets are now properly converted
  from bytes to string before being parsed (Python 3 compatibility).

### Shell

* Exceptions are now printed using `str(ex)` instead of `ex.message`
  (Python 3 compatibility).
* The shell output is now flushed, both by the shell I/O handler and
  the text console. The remote console was already flushing its
  output. This allows to run the Pelix shell correctly inside Eclipse.

## iPOPO 0.5.2

:::{admonition} Release Date
:class: info

2013-07-19
:::

### iPOPO

* An error is now logged if a class is manipulated twice. Decorators
  executed after the first manipulation, i.e. upon
  `@ComponentFactory()`, are ignored.
* Better handling of inherited and overridden methods: a decorated
  method can now be overridden in a child class, with the name,
  without warnings.
* Better error logs, with indication of the error source file and line

### HTTP Service

* New servlet binding parameters:
  * `http.name`: Name of HTTP service. The name of component
    instance in the case of the basic implementation.
  * `http.extra`: Extra properties of the HTTP service. In the
    basic implementation, this the content of the `http.extra`
    property of the HTTP server component
* New method `accept_binding(path, params)` in servlets. This allows
  to refuse the binding with a server before to test the availability
  of the registration path, thus to avoid raising a meaningless exception.

### Remote Services

* End points are stored according to their framework
* Added a method `lost_framework(uid)` in the registry of imported
  services, which unregisters all the services provided by the given framework.

### Shell

* Shell *help* command now accepts a command name to print a specific documentation

## iPOPO 0.5.1

:::{admonition} Release Date
:class: info

2013-07-05
:::

### Framework

* `Bundle.update()` now logs the SyntaxError exception that be raised in Python 3.

### HTTP Service

* The HTTP service now supports the update of servlet services
  properties. A servlet service can now update its registration path
  property after having been bound to a HTTP service.
* A *500 server error* page containing an exception trace is now
  generated when a servlet fails.
* The `bound_to()` method of a servlet is called only after the HTTP
  service is ready to accept clients.

### Shell

* The remote shell now provides a service, `pelix.shell.remote`, with
  a `get_access()` method that returns the *(host, port)* tuple where
  the remote shell is waiting for clients.
* Fixed the `threads` command that wasn't working on Python 3.

## iPOPO 0.5

:::{admonition} Release Date
:class: info

2013-05-21
:::

### Framework

* `BundleContext.install_bundle()` now returns the `Bundle` object
  instead of the bundle ID. `BundleContext.get_bundle()` has been
  updated to accept both IDs and `Bundle` objects in order to keep a
  bit of compatibility
* `Framework.get_symbolic_name()` now returns `pelix.framework`
  instead of `org.psem2m.pelix`
* `ServiceEvent.get_type()` is renamed `get_kind()`. The other name is
  still available but is declared deprecated (a warning is logged on
  its first use).
* `BundleContext.install_visiting(path, visitor)`: visits the given
  path and installs the found modules if the visitor accepts them
* `BundleContext.install_package(path)` (*experimental*):
  * Installs all the modules found in the package at the given path
  * Based on `install_visiting()`

### iPOPO

* Components with a `pelix.ipopo.auto_restart` property set to `True` are
  automatically re-instantiated after their bundle has been updated.

### Services

* Remote Services: use services of a distant Pelix instance
  * Multicast discovery
  * XML-RPC transport (not fully usable)
  * JSON-RPC transport (based on a patched version of jsonrpclib)
* EventAdmin: send events (a)synchronously

### Shell

* Shell command methods now take an `IOHandler` object in parameter
  instead of input and output file-like streams. This hides the
  compatibility tricks between Python 2 and 3 and simplifies the
  output formatting.

## iPOPO 0.4

:::{admonition} Release Date
:class: info

2012-11-21
:::

### Framework

* New `create_framework()` utility method
* The framework has been refactored, allowing more efficient services
  and events handling

### iPOPO

 * A component can provide multiple services
 * A service controller can be injected for each provided service, to
   activate or deactivate its registration
 * Dependency injection and service providing mechanisms have been
   refactored, using a basic handler concept.

### Services

* Added a HTTP service component, using the concept of *servlet*
* Added an extensible shell, interactive and remote, simplifying the
  usage of a framework instance

## iPOPO 0.3

:::{admonition} Release Date
:class: info

2012-04-13
:::

Packages have been renamed. As the project goes public, it may not have
relations to isandlaTech projects anymore.

| Previous name            | New name           |
|--------------------------|--------------------|
| `psem2m`                 | `pelix`            |
| `psem2m.service.pelix`   | `pelix.framework`  |
| `psem2m.component`       | `pelix.ipopo`      |
| `psem2m.component.ipopo` | `pelix.ipopo.core` |

## iPOPO 0.2

:::{admonition} Release Date
:class: info

2012-02-07
:::

Version 0.2 is the first public release of the project, under the terms
of the [GPLv3 license](https://www.gnu.org/licenses/gpl-3.0.txt).

## iPOPO 0.1

:::{admonition} Release Date
:class: info

2012-01-20
:::

The first version of the Pelix framework, with packages still named
after the `python.injection` and PSEM2M (now named Cohorte) projects by
isandlaTech (now named Cohorte Technologies).

Back then, Pelix (bundles and services) was the most advanced part of
the project, iPOPO was only an extension of it to handle basic
components.

## python.injections

:::{admonition} Release Date
:class: info

2011-12-20
:::

The proof-of-concept package trying to mimic the iPOJO framework in
Python 2.6. It only supported basic injections described by decorators.
