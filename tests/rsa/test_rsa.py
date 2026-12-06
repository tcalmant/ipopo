#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the RSA basic methods

:author: Thomas Calmant
"""

import tempfile
import threading
import unittest
import xmlrpc.client
from typing import cast

import pelix.constants
import pelix.framework
import pelix.rsa.remoteserviceadmin as rsa
from pelix.ipopo.constants import use_ipopo
from pelix.rsa.edef import EDEFReader, EDEFWriter

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------


class RSABundleTests(unittest.TestCase):
    """
    Tests the RSA bundle behaviour
    """

    def setUp(self):
        """
        Prepares a framework and a registers a service to export
        """
        # Create the framework
        self.framework = pelix.framework.create_framework(["pelix.ipopo.core"])
        self.addCleanup(pelix.framework.FrameworkFactory.delete_framework)
        self.framework.start()

    def tearDown(self):
        """
        Stops the framework
        """
        self.framework.delete(True)

    def test_start(self):
        """
        Simple check of the services/instances started with the bundle
        """
        context = self.framework.get_bundle_context()

        # Disable debug mode
        self.framework.add_property(rsa.DEBUG_PROPERTY, "false")

        # Start RSA bundle
        context.install_bundle("pelix.rsa.remoteserviceadmin").start()

        # Check services
        # No debug service (disabled)
        self.assertIsNone(context.get_service_reference(rsa.RemoteServiceAdminListener))

        # Check all services that should be started with the bundle
        for spec in (
            rsa.ExportContainerSelector,
            rsa.ImportContainerSelector,
            rsa.RemoteServiceAdmin,
        ):
            self.assertIsNotNone(context.get_service_reference(spec))

    def test_start_debug(self):
        """
        Simple check of the services/instances started with the bundle
        """
        context = self.framework.get_bundle_context()

        # Disable debug mode
        self.framework.add_property(rsa.DEBUG_PROPERTY, "true")

        # Start RSA bundle
        context.install_bundle("pelix.rsa.remoteserviceadmin").start()

        # Check all services that should be started with the bundle
        # Debug service must be active
        for spec in (
            rsa.ExportContainerSelector,
            rsa.ImportContainerSelector,
            rsa.RemoteServiceAdmin,
            rsa.RemoteServiceAdminListener,
        ):
            self.assertIsNotNone(context.get_service_reference(spec))


# ------------------------------------------------------------------------------


class RSABasicFeatures(unittest.TestCase):
    """
    Tests RSA basic features
    """

    def setUp(self):
        """
        Prepares a framework and a registers a service to export
        """
        # Create the framework
        self.framework = pelix.framework.create_framework(
            ["pelix.ipopo.core", "pelix.rsa.remoteserviceadmin"]
        )
        self.addCleanup(pelix.framework.FrameworkFactory.delete_framework)
        self.framework.start()

        # Get the RSA service
        context = self.framework.get_bundle_context()
        svc_ref = context.get_service_reference(rsa.RemoteServiceAdmin)
        assert svc_ref is not None
        self.rsa = cast(rsa.RemoteServiceAdminImpl, context.get_service(svc_ref))

    def tearDown(self):
        """
        Stops the framework
        """
        self.framework.delete(True)

    def test_export_import(self):
        """
        Tests an export of a service (with XML-RPC)
        """
        context = self.framework.get_bundle_context()

        # Start an HTTP server, required by XML-RPC
        context.install_bundle("pelix.http.basic").start()
        with use_ipopo(context) as ipopo:
            ipopo.instantiate(
                "pelix.http.service.basic.factory",
                "http-server",
                {"pelix.http.address": "localhost", "pelix.http.port": 0},
            )

        # Install the XML-RPC provider to have an endpoint
        # Indicate the XML-RPC server
        self.framework.add_property("ecf.xmlrpc.server.hostname", "localhost")
        context.install_bundle("pelix.rsa.providers.distribution.xmlrpc").start()

        # Register a service to be exported
        spec = "test.svc"
        svc = object()
        svc_reg = context.register_service(spec, svc, {})
        svc_ref = svc_reg.get_reference()

        # Export the service
        export_regs = self.rsa.export_service(
            svc_ref, {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"}
        )

        # Get the export endpoints
        export_endpoints = []
        for export_reg in export_regs:
            exp = export_reg.get_exception()
            if exp:
                self.fail(f"Error exporting service: {exp}")

            export_endpoints.append(export_reg.get_description())

        if not export_endpoints:
            self.fail("No exported endpoints")

        # Temporary file
        _tmp_fd, tmp_file = tempfile.mkstemp()

        # Write the EDEF XML file
        EDEFWriter().write(export_endpoints, tmp_file)

        # Reload it
        with open(tmp_file) as fd:
            parsed_endpoints = EDEFReader().parse(fd.read())

        for parsed_endpoint in parsed_endpoints:
            import_reg = self.rsa.import_service(parsed_endpoint)
            if import_reg:
                exp = import_reg.get_exception()
                _ = import_reg.get_description()

                if exp:
                    self.fail(f"Error importing service: {exp}")
                else:
                    break
        else:
            self.fail("No imported service")

    def test_calls_in_place_without_threads(self):
        """
        pelix.threads.available set to "false": the exported service runs in the request handling
        """
        context = self.framework.get_bundle_context()
        context.install_bundle("pelix.http.basic").start()
        with use_ipopo(context) as ipopo:
            ipopo.instantiate(
                "pelix.http.service.basic.factory",
                "http-server",
                {"pelix.http.address": "localhost", "pelix.http.port": 0},
            )
        self.framework.add_property("ecf.xmlrpc.server.hostname", "localhost")
        self.framework.add_property(pelix.constants.PROP_THREADS_AVAILABLE, "false")
        context.install_bundle("pelix.rsa.providers.distribution.xmlrpc").start()

        class Service:
            thread_name = ""

            def hello(self, name):
                Service.thread_name = threading.current_thread().name
                return f"hello {name}"

        svc_reg = context.register_service("test.svc", Service(), {})
        export_regs = self.rsa.export_service(
            svc_reg.get_reference(),
            {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"},
        )
        self.assertIsNone(export_regs[0].get_exception())
        props = export_regs[0].get_description().get_properties()
        url = next(value for value in props.values() if isinstance(value, str) and value.startswith("http"))

        proxy = xmlrpc.client.ServerProxy(url)
        self.assertEqual(getattr(proxy, f"{props['ecf.rsvc.id']}.hello")("rsa"), "hello rsa")
        self.assertFalse(Service.thread_name.startswith("ThreadPoolExecutor"), Service.thread_name)

    def test_import_uses_the_http_client_service(self):
        """
        The proxies of the XML-RPC import container send their calls through the HTTP client service
        """
        from pelix.remote.transport.http_client import StdlibHttpClient

        context = self.framework.get_bundle_context()
        context.install_bundle("pelix.http.basic").start()
        with use_ipopo(context) as ipopo:
            ipopo.instantiate(
                "pelix.http.service.basic.factory",
                "http-server",
                {"pelix.http.address": "localhost", "pelix.http.port": 0},
            )
        self.framework.add_property("ecf.xmlrpc.server.hostname", "localhost")
        context.install_bundle("pelix.rsa.providers.distribution.xmlrpc").start()

        requests = []

        class Client:
            def request(self, method, url, body, headers, limits):
                requests.append(method)
                return StdlibHttpClient().request(method, url, body, headers, limits)

        context.register_service("pelix.remote.http_client", Client(), {})

        class Service:
            def hello(self, name):
                return f"hello {name}"

        svc_reg = context.register_service("test.svc", Service(), {})
        export_regs = self.rsa.export_service(
            svc_reg.get_reference(),
            {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"},
        )
        import_reg = self.rsa.import_service(export_regs[0].get_description())
        self.assertIsNone(import_reg.get_exception())
        ref = import_reg.get_import_reference().get_reference()
        self.assertEqual(context.get_service(ref).hello("rsa"), "hello rsa")
        self.assertEqual(requests, ["POST"])

    def test_export_import_update(self):
        """
        Tests an export of a service (with XML-RPC)
        """
        context = self.framework.get_bundle_context()

        # Start an HTTP server, required by XML-RPC
        context.install_bundle("pelix.http.basic").start()
        with use_ipopo(context) as ipopo:
            ipopo.instantiate(
                "pelix.http.service.basic.factory",
                "http-server",
                {"pelix.http.address": "localhost", "pelix.http.port": 0},
            )

        # Install the XML-RPC provider to have an endpoint
        # Indicate the XML-RPC server
        self.framework.add_property("ecf.xmlrpc.server.hostname", "localhost")
        context.install_bundle("pelix.rsa.providers.distribution.xmlrpc").start()

        # Register a service to be exported
        spec = "test.svc"
        key = "foo"
        val_1 = "bar"
        val_2 = "fighters"

        svc_reg = context.register_service(spec, object(), {key: val_1})
        svc_ref = svc_reg.get_reference()

        # Export the service
        export_regs = self.rsa.export_service(
            svc_ref, {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"}
        )

        # Get the export endpoints
        export_reg = None
        export_endpoint = None
        for export_reg in export_regs:
            exp = export_reg.get_exception()
            if exp:
                self.fail(f"Error exporting service: {exp}")
            else:
                export_endpoint = export_reg.get_description()
                break

        # Export & import the EDEF XML
        assert export_endpoint is not None
        edef_1 = EDEFWriter().to_string([export_endpoint])
        parsed_endpoint = EDEFReader().parse(edef_1)[0]

        import_endpoint = None
        import_reg = self.rsa.import_service(parsed_endpoint)
        if import_reg:
            exp = import_reg.get_exception()
            if exp:
                self.fail(f"Error importing service: {exp}")
            else:
                import_endpoint = import_reg.get_description()

        # Get the imported service
        assert import_endpoint is not None
        imported_svc_ref = context.get_service_reference(spec, "(service.imported=*)")
        assert imported_svc_ref is not None

        # Check property value in export and import beans
        self.assertEqual(val_1, export_endpoint.get_properties()[key])
        self.assertEqual(val_1, import_endpoint.get_properties()[key])
        self.assertEqual(val_1, imported_svc_ref.get_property(key))

        # Update service properties
        svc_reg.set_properties({key: val_2})

        # Update the endpoint
        assert export_reg is not None
        export_endpoint_2 = export_reg.get_export_reference().update({})  # type: ignore
        assert export_endpoint_2 is not None
        self.assertEqual(val_2, export_endpoint_2.get_properties()[key])

        # Write & load it
        # Export & import the EDEF XML
        edef_2 = EDEFWriter().to_string([export_endpoint_2])
        parsed_endpoint_2 = EDEFReader().parse(edef_2)[0]

        # Check parsed file
        self.assertEqual(val_2, parsed_endpoint_2.get_properties()[key])

        import_endpoint_2 = None
        import_reg_2 = self.rsa.import_service(parsed_endpoint_2)
        if import_reg_2:
            exp = import_reg_2.get_exception()
            if exp:
                self.fail(f"Error re-importing service: {exp}")
            else:
                import_endpoint_2 = import_reg_2.get_description()

        # Check property value in export and import beans
        assert import_endpoint_2 is not None
        self.assertEqual(val_2, import_endpoint_2.get_properties()[key])

        # Check if the imported have been updated
        self.assertEqual(val_2, imported_svc_ref.get_property(key))
