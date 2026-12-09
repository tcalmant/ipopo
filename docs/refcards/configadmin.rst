.. _configadmin:

Configuration Admin
###################

Concept
=======

The Configuration Admin service allows to easily set, update and delete the
configuration (a dictionary) of managed services.

The Configuration Admin service can be used by any bundle to configure a
service, either by creating, updating or deleting a Configuration object.

The Configuration Admin service handles the persistence of configurations and
distributes them to their target services.

Two kinds of managed services exist:

* Managed Services, which handle the configuration as is
* Managed Service Factories, which can handle multiple configuration of a kind

.. note:: Even if iPOPO doesn't fully respect it, you can find details about
   the Configuration Admin Service Specification in the
   `chapter 104 <https://docs.osgi.org/specification/osgi.cmpn/8.1.0/service.cm.html>`_
   of the OSGi Compendium Services Specification.

.. note:: iPOPO components can be created, configured and killed from
   ConfigurationAdmin: see :ref:`ipopo_configadmin`.

.. note:: This page is highly inspired from the
   `Configuration Admin tutorial <https://web.archive.org/web/20200229033154/http://felix.apache.org/documentation/subprojects/apache-felix-config-admin.html>`_
   from the `Apache Felix project <https://felix.apache.org/documentation/index.html>`_.


Basic Usage
===========

Here is a very basic example of a managed service able to handle a single
configuration.
This configuration contains a single entry: the length of a pretty printer.

The managed service must provide the ``pelix.configadmin.managed``
specification, associated to a persistent ID (PID) identifying its
configuration (``service.pid``).

The PID is just a string, which must be globally unique.
Assuming a simple case where your pretty printer configurator receives the
configuration has a unique class name, you may well use that name.

.. note:: The default persistence stores each configuration in a file named
   after its PID (in the folder given by the ``configuration.folder`` framework
   property: see :ref:`configadmin_persistence`), therefore it refuses the PIDs containing a path separator
   (``/`` or ``\``) or a null character.

   .. versionchanged:: 3.2.2
      Those PIDs were previously accepted, meaning a PID like
      ``../../some/file`` could be used to read, write or delete a file outside
      of the configuration folder.

So lets assume, our managed service is called ``PrettyPrinter`` and that name
is also used as the PID.
The class would be:

.. code-block:: python

   class PrettyPrinter:
       def updated(self, props):
           """
           A configuration has been updated
           """
           if props is None:
               # Configuration have been deleted
               pass
           else:
               # Apply configuration from config admin
               pass

Now, in your bundle activator's ``start()`` method you can register
``PrettyPrinter`` as a managed service:

.. code-block:: python

   @BundleActivator
   class Activator:
       def __init__(self):
           self.svc_reg = None

       def start(self, context):
           svc_props = {"service.pid": "pretty.printer"}
           self.svc_reg = context.register_service(
               "pelix.configadmin.managed", PrettyPrinter(), svc_props)

       def stop(self, context):
           if self.svc_reg is not None:
               self.svc_reg.unregister()
               self.svc_reg = None

That's more or less it.
You may now go on to use your favourite tool to create and edit the
configuration for the Pretty Printer, for example something like this:

.. code-block:: python

   # Get the current configuration
   pid = "pretty.printer"
   config = config_admin_svc.get_configuration(pid)
   props = config.get_properties()
   if props is None:
      props = {}

   # Set properties
   props.put("key", "value")

   # Update the configuration
   config.update(props)

After the call to ``update()`` the Configuration Admin service persists the new
configuration data and sends an update to the managed service registered with
the service PID ``pretty.printer``, which happens to be our PrettyPrinter class
as expected.


Managed Service Factory example
===============================

Registering a service as a Managed Service Factory means that it will be able
to receive several different configuration dictionaries.
This can be useful when used by a Service Factory, that is,
a service responsible for creating a distinct instance of a service according
to the bundle consuming it.

A Managed Service Factory needs to provide the
``pelix.configadmin.managed.factory`` specification, as shown below:

.. code-block:: python

   class SmsSenderFactory:
       def __init__(self):
           self.existing = {}

       def updated(self, pid, props):
           """
           Called when a configuration has been created or updated
           """
           if pid in self.existing:
               # Service already exist
               self.existing[pid].configure(props)
           else:
               # Create the service
               svc = self.create_instance()
               svc.configure(props)
               self.existing[pid] = svc

       def deleted(self, pid):
           """
           Called when a configuration has been deleted
           """
           self.existing[pid].close()
           del self.existing[pid]


The example above shows that, differently from a managed service, the
managed service factory is designed to manage multiple instances of a service.

In fact, the ``updated`` method accept a PID and a dictionary as arguments,
thus allowing to associate a certain configuration dictionary to a particular
service instance (identified by the PID).

Note also that the managed service factory specification requires to implement
(besides the getName method) a ``deleted`` method: this method is invoked when
the Configuration Admin service asks the managed service factory to delete a
specific instance.

The registration of a managed service factory follows the same steps of the
managed service sample:

.. code-block:: python

   @BundleActivator
   class Activator:
       def __init__(self):
           self.svc_reg = None

       def start(self, context):
           svc_props = {"service.pid": "sms.sender"}
           self.svc_reg = context.register_service(
               "pelix.configadmin.managed.factory", SmsSenderFactory(),
               svc_props)

       def stop(self, context):
           if self.svc_reg is not None:
               self.svc_reg.unregister()
               self.svc_reg = None


Finally, using the ConfigurationAdmin interface, it is possible to send new or
updated configuration dictionaries to the newly created managed service
factory:

.. code-block:: python

   @BundleActivator
   class Activator:
       def __init__(self):
           self.configs = {}

       def start(self, context):
           svc_ref = context.get_service_reference("pelix.configadmin")
           if svc_ref is not None:
               # Get the configuration admin service
               config_admin_svc = context.get_service(svc_ref)

               # Create a new configuration for the given factory
               config = config_admin_svc.create_factory_configuration(
                   "sms.sender")

               # Update it
               props = {"key": "value"}
               config.update(props)

               # Store it for future use
               self.configs[config.get_pid()] = config

       def stop(self, context):
           # Clear all configurations (for this example)
           for config in self.configs:
               config.delete()

           self.configs.clear()


Named factory configurations
============================

``create_factory_configuration(factory_pid)`` gives a configuration a unique
PID chosen by Configuration Admin.
``get_factory_configuration(factory_pid, name)`` instead gets, or creates, the
configuration with the PID ``factory_pid~name``, so that a program can find
it again after a restart:

.. code-block:: python

   config = config_admin_svc.get_factory_configuration("sms.sender", "office")
   config.update({"key": "value"})

A managed service factory is notified of a configuration only once it has been
updated. It gets ``updated(pid, properties)`` for a new or an existing PID, and
``deleted(pid)`` when a configuration it knew is deleted. When it is
registered, it gets all the existing configurations of its PID, including the
ones loaded from the persistence. Several factories sharing a PID are notified
by decreasing service ranking.


Change count and events
=======================

``Configuration.get_change_count()`` grows each time the properties or the
location of a configuration change. It is not persisted.

``update()`` does nothing if the properties are the same as the current ones
(unlike OSGi, where it always updates). ``update_if_different()`` does the
same and returns ``True`` if the configuration has changed.

A service providing ``pelix.configadmin.listener`` (``IConfigurationListener``)
receives a ``ConfigurationEvent`` (type, PID, factory PID, configuration
identifier) from ``configuration_event()``:

* ``CM_UPDATED`` after the properties are stored and the managed services
  notified;
* ``CM_DELETED`` after the deletion;
* ``CM_LOCATION_CHANGED`` after ``set_bundle_location()`` changed the location.

Events are sent in the thread which changed the configuration, like the
managed service notifications: a listener must not block. An exception raised
by a listener is logged.

As each thread sends its own events, the events of a PID changed by several
threads can arrive out of order: a ``CM_DELETED`` can arrive after the
``CM_UPDATED`` of a new configuration which took the same PID meanwhile. A
listener keeping a state per PID must check that the configuration is really
gone before forgetting it: the ``configuration_id`` of the event is the
identifier of the configuration object (``Configuration.get_id()``), drawn when
it is created and not persisted. A ``CM_DELETED`` whose ``configuration_id``
differs from the one of the last ``CM_UPDATED`` of its PID is about an older
configuration, and can be ignored. ``list_configurations(f"(service.pid={event.pid})")``
tells as well whether a configuration currently holds the PID.

.. versionadded:: 3.3.0
   ``Configuration.get_id()`` and ``ConfigurationEvent.configuration_id``.

.. note:: Not implemented from the OSGi specification: configuration plugins,
   targeted PIDs, location based visibility, read-only configurations and
   asynchronous listeners.


.. _configadmin_persistence:

Persistence
===========

The ``configuration.folder`` framework property gives the folder in which the
JSON persistence stores one ``<pid>.config.js`` file per configuration. The
folder is created with the mode ``0700`` and the files with the mode ``0600``,
and a warning is logged when an existing folder or file is accessible to other
users, as configurations can hold secrets.

Without this property, configurations are kept in memory by ``MemoryPersistence``
and are lost when the framework stops. Set
``pelix.configadmin.persistence.default.disable`` to provide your own
persistence service instead.

.. versionchanged:: 3.3.0
   The default persistence no longer writes to ``./conf`` under the working
   directory.


Notifications and threads
=========================

A managed service (or managed service factory) is notified:

* from the thread calling ``update()`` or ``delete()`` on a configuration;
* from the Configuration Admin thread when the service is registered, if a
  configuration already exists for its PID, and when the Configuration Admin
  service starts.

The notifications of a given service are serialized: its ``updated()`` (or
``deleted()``) method is never called by two threads at the same time.
If a thread is already notifying a service, the new state of the
configuration is given to the service by that thread, once the notification
in progress is over: intermediate states can be skipped, but the service
always ends up with the latest one.
The same properties are never given twice in a row to a service.

``update()`` and ``delete()`` return once the matching services have been
notified. If another thread is notifying one of them, they wait for it at most
one second (``NOTIFICATION_WAIT`` in ``pelix.services.configadmin``): waiting
longer could deadlock, as the caller can hold a lock the service needs, e.g.
the iPOPO lock held while a component is validated. The service is then
notified after ``update()`` or ``delete()`` returned.

.. note:: If ``updated()`` updates the configuration of its own service, the
   service is given the new properties once ``updated()`` returns, instead of
   by a nested call.

.. versionchanged:: 3.2.4
   Notifications given from the Configuration Admin thread could previously
   run at the same time as the one of an update, and give outdated or deleted
   properties to the service.
