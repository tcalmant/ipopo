.. _rsa:

Remote Service Admin
####################

Pelix/iPOPO now includes an implementation of the
`Remote Service Admin OSGi specification <https://docs.osgi.org/specification/osgi.cmpn/7.0.0/service.remoteserviceadmin.html>`__.
It has been contributed by `Scott Lewis <https://github.com/scottslewis>`__,
leader of the `Eclipse Communication Framework <https://github.com/eclipse-ecf/ecf>`__
project.

This feature can be use to let multiple iPOPO and OSGi frameworks share their
services.
Note that Java is **not** mandatory when used only between iPOPO frameworks.

Links to ECF
============

The Remote Service Admin implementation in iPOPO is based an architecture
similar to the Eclipse Communication Framework (implemented in Java).
Most of the concepts have been kept in the Python implementation, it is
therefore useful to check the documentation of this Eclipse project.

* `ECF project page <https://github.com/eclipse-ecf/ecf>`__, the formal project page
* `ECF wiki <https://wiki.eclipse.org/Eclipse_Communication_Framework_Project>`__,
  where most of the documentation can be found
* `ECF blog <http://eclipseecf.blogspot.com/>`__, providing news and description
  of new features

Some pages of the wiki are related to the links between Java and Python worlds:

* `OSGi R7 Remote Services between Python and Java <https://wiki.eclipse.org/OSGi_R7_Remote_Services_between_Python_and_Java>`__
  describes how to share remote services between an iPOPO Framework and an OSGi
  Framework.

Package description
===================

The implementation of Remote Service Admin is provided by the ``pelix.rsa``
package, which is organized as follows (all names must be prefixed by
``pelix.rsa``):

========================== ====================================================
Module / Package           Description
========================== ====================================================
``edef``                   Definition of the EDEF XML endpoint description format
``endpointdescription``    ``EndpointDescription`` beans
``remoteserviceadmin``     Core implementation of RSA
``shell``                  Shell commands to control/debug RSA
``providers.discovery``    Package of discovery providers
``providers.distribution`` Package of transport providers
``topologymanagers.basic`` Basic implementation of a Topology Manager
========================== ====================================================

When a discovery provider modifies an endpoint, the endpoint event listeners
whose scope matched its previous description but doesn't match the new one get
a ``MODIFIED_ENDMATCH`` event (OSGi RSA 122.6.4): the basic topology manager
then closes the import of the endpoint. A listener whose scope only matches the
new description gets an ``ADDED`` event, so that the endpoint is imported.

.. versionadded:: 3.3.0
   The ``MODIFIED_ENDMATCH`` endpoint event.

Like in :ref:`Pelix Remote Services <refcard_remote_services>`, a remote caller
can only reach the public API of an exported service: the transport providers
resolve the name given by the caller with
:func:`~pelix.utilities.get_remote_method`, which refuses the private and
special members (leading underscore), the dotted names (``member.method``) and
the attributes which aren't callable.

.. versionchanged:: 3.2.2
   The name given by the caller was previously passed to ``getattr()`` without
   any check, letting a caller reach any member of the service.

The calls to the services exported by the XML-RPC provider are also checked as
described in :ref:`remote_services_security`: they need the permission given by
the ``pelix.remote.permission`` property of the service, or
``pelix.remote.call:<endpoint.id>`` when the HTTP service can be reached from
other hosts, and only the members of an exported ``Protocol`` specification
can be called. The permission is read from the current properties of the
service only, so that a change after the export applies to the next calls: a
``pelix.remote.permission`` given in the export properties is ignored, and
left out of the endpoint description announced to the peers. The
``endpoint.id`` of an export is a UUID generated when it is created, unless
the exporter gives it in the properties passed to ``export_service`` or in the
properties of the service (the export ones win, as for every property). A fixed
``endpoint.id`` gives a stable ``pelix.remote.call:<endpoint.id>`` permission
to write a policy with, for example:

.. code-block:: python

   rsa.export_service(svc_ref, {
       "service.exported.interfaces": "*",
       "endpoint.id": "sample-hello",
   })

The ``endpoint.id`` must be unique (OSGi RSA 122.4.3): an export using the
``endpoint.id`` of another export of the framework fails, and its export
registration holds the error. A service exported with several configurations
needs a distinct ``endpoint.id`` for each one. The other ways to write a
policy are setting ``pelix.remote.permission`` on the service, or granting
``pelix.remote.call`` without resource. The
``pelix.remote.allowed_clients`` and ``pelix.remote.auth.required`` properties
of Pelix Remote Services don't apply to this provider.

The XML-RPC importer sends the credentials given by the
``pelix.remote.credentials.provider`` services, as the Pelix Remote Services
importers do, with the transport name of their XML-RPC importer,
``remote.xmlrpc``: one entry of a credentials provider covers both. Peers which
send no credentials can only call the services exported on a loopback HTTP
service or with a ``pelix.remote.permission`` of ``"*"``.

The services imported by RSA have a ``service.ranking`` of -1, whatever the
ranking announced by the peer: a local service of the default ranking always
wins over an imported one, even when it is registered after the import. An
update of the endpoint applies the same rules as the import: the reserved
properties of the endpoint (RSA and ECF ones, ``service.ranking``...) stay out
of the imported service.

The ``pelix.rsa.topologymanager.import.filter`` framework property gives an
LDAP filter the properties of an endpoint (``objectClass`` included) must match
to be imported by the basic topology manager, on top of its scope, for example
``(&(objectClass=sample.*)(endpoint.framework.uuid=...))``. It is distinct from
the ``pelix.remote.import.filter`` property of Pelix Remote Services. The filter
is checked when an endpoint is added and each time it is modified: an imported
endpoint whose new properties don't match it is removed, and an endpoint which
matches it after an update is imported. An invalid filter refuses every
endpoint. The property is read at each event: changing it doesn't affect the
endpoints already imported until their next update.

.. versionchanged:: 3.3.0
   The calls to the services exported by the XML-RPC provider are checked as
   in Pelix Remote Services, and run as the authenticated caller. The XML-RPC
   importer sends credentials. Imported services have a ranking of -1 instead
   of the default ranking. Added the import filter of the topology manager.

Providers included with Pelix/iPOPO
===================================

iPOPO includes some discovery and transport providers. More of them will be
added in future releases.

etcd3 Discovery
---------------

:Bundle: pelix.rsa.providers.discovery.etcd3
:Requires: *none*
:Libraries: `grpcio <https://grpc.io/>`__ and ``protobuf`` (``RSA`` extra)

This discovery provider uses `etcd <https://etcd.io/docs/v3.5/>`__ (v3 API) as
a store of descriptions of endpoints. It calls the etcd gRPC API directly, with
code generated from the etcd ``.proto`` files.

The bundle doesn't instantiate the provider: call
``instantiate_etcd3_discovery_provider(context, properties)`` from this module,
or instantiate the ``etcd3-endpoint-discovery-factory`` factory with iPOPO.

This provider can be configured with the following properties:

============================ ================================================================== ==============================================
Property                     Default value                                                      Description
============================ ================================================================== ==============================================
``etcd.hostname``            localhost                                                          Address of the etcd server
``etcd.port``                2379                                                               Port of the etcd server
``etcd.top_key``             org.eclipse.ecf.provider.etcd3.container.Etcd3DiscoveryContainer   Key prefix shared by all the discovery clients
``etcd.lease_ttl``           30                                                                 Time To Live of the lease, in seconds
``etcd.keepalive_interval``  25                                                                 Lease keep alive interval, in seconds
``etcd.call_timeout``        3                                                                  Timeout of the etcd calls, in seconds
``etcd.grpc_credentials``    None                                                               ``grpc.ChannelCredentials``: TLS if set
============================ ================================================================== ==============================================


XML-RPC Distribution
--------------------

:Bundle: pelix.rsa.providers.transport.xmlrpc
:Requires: HTTP Service
:Libraries: *nothing* (based on the Python Standard Library)

The XML-RPC distribution is the recommended provider for inter-Python
communications.
Note that it also supports communications between Python and Java applications.
Its main advantage is that is doesn't depend on an external library, XML-RPC
being supported by the Python Standard Library.

All components of this provider are automatically instantiated when the bundle
starts.
They can be configured using framework properties or by killing and restarting
its components with custom properties.

============================== ============= ==================================
Property                       Default value Description
============================== ============= ==================================
``ecf.xmlrpc.server.hostname`` localhost     Hostname of the HTTP server (``None`` for auto-detection)
``ecf.xmlrpc.server.path``     /xml-rpc      Path to use in the HTTP server
``ecf.xmlrpc.server.timeout``  30            XML-RPC requests timeout
============================== ============= ==================================

The calls of the imported services are bounded by the
``pelix.remote.client.timeout`` and ``pelix.remote.client.max_response_size``
framework properties of the remote services (30 seconds and 16 MiB by default).

Other properties are available but not presented here as they describe constants
used to mimic the Java side configuration.

A sample usage of this provider can be found in the tutorial
:ref:`rsa_tutorial_xmlrpc`.

Py4J Distribution
-----------------

:Bundle: pelix.rsa.providers.transport.py4j
:Requires: HTTP Service
:Libraries: `py4j <https://www.py4j.org/>`__,
   `osgiservicebridge <https://github.com/ECF/Py4j-RemoteServicesProvider>`__

This provider allows to discover and share a Python service with its Py4J
gateway and vice versa.

It can be configured with the following properties:

================================== ============= ==============================
Property                           Default value Description
================================== ============= ==============================
``ecf.py4j.javaport``              25333         Port of the Java proxy
``ecf.py4j.pythonport``            25334         Port of the Python proxy
``ecf.py4j.defaultservicetimeout`` 30            Timeout before gateway timeout
================================== ============= ==============================

A sample usage of this provider can be found in the tutorial
:ref:`rsa_tutorial_py4j`.
