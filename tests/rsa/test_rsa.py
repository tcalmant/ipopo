#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the RSA basic methods

:author: Thomas Calmant
"""

import tempfile
import unittest
import xmlrpc.client as xmlrpclib
from collections.abc import Mapping
from typing import Any, cast
from unittest import mock

import pelix.constants
import pelix.framework
import pelix.rsa.remoteserviceadmin as rsa
from pelix.ipopo.constants import use_ipopo
from pelix.remote import security
from pelix.rsa import ENDPOINT_ID
from pelix.rsa.edef import EDEFReader, EDEFWriter
from pelix.rsa.endpointdescription import EndpointDescription
from pelix.security import UsernamePassword

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------


class HelloService:
    """
    Exported service
    """

    def hello(self) -> str:
        return "hello"


class FixedCredentials:
    """
    Credentials provider recording its requests
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []

    def get_credentials(self, transport: str, url: str, endpoint: Mapping[str, Any]) -> UsernamePassword:
        self.requests.append((transport, url))
        return UsernamePassword("batch", "secret")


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

    def _export_hello(self, address: str, properties: dict[str, Any]) -> Any:
        """
        Exports a HelloService with XML-RPC, on an HTTP service bound to the given address

        :return: The service registration and the export endpoint description
        """
        context = self.framework.get_bundle_context()
        context.install_bundle("pelix.http.basic").start()
        with use_ipopo(context) as ipopo:
            ipopo.instantiate(
                "pelix.http.service.basic.factory",
                "http-server",
                {"pelix.http.address": address, "pelix.http.port": 0},
            )
        self.framework.add_property("ecf.xmlrpc.server.hostname", "127.0.0.1")
        context.install_bundle("pelix.rsa.providers.distribution.xmlrpc").start()

        svc_reg = context.register_service("test.hello", HelloService(), properties)
        export_reg = self.rsa.export_service(
            svc_reg.get_reference(),
            {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"},
        )[0]
        self.assertIsNone(export_reg.get_exception())
        return svc_reg, export_reg.get_description()

    def _check_anonymous_calls(self, address: str, steps: tuple[tuple[str | None, bool], ...]) -> None:
        """
        Checks anonymous XML-RPC calls while changing the pelix.remote.permission of the
        exported service after the export

        :param address: Binding address of the HTTP service
        :param steps: (permission to set, or None to keep, call allowed) tuples
        """
        svc_reg, ed = self._export_hello(address, {})
        (_, url), rs_id = ed.get_remoteservice_id()
        for permission, allowed in steps:
            with self.subTest(permission=permission):
                if permission is not None:
                    svc_reg.set_properties({security.PROP_PERMISSION: permission})
                method = getattr(xmlrpclib.ServerProxy(url), f"{rs_id}.hello")
                if allowed:
                    self.assertEqual(method(), "hello")
                else:
                    with self.assertRaisesRegex(xmlrpclib.Fault, "Authentication required"):
                        method()

    def test_call_authorization_loopback(self):
        """
        Without permission, a service exported on a loopback HTTP service can be called by anybody
        """
        self._check_anonymous_calls("127.0.0.1", ((None, True), ("admin.only", False), ("*", True)))

    def test_call_authorization_any_address(self):
        """
        Without permission, a service exported on an HTTP service reachable from other hosts
        needs an authenticated caller
        """
        self._check_anonymous_calls("0.0.0.0", ((None, False), ("*", True), ("admin.only", False)))

    def test_export_permission_not_announced(self):
        """
        A permission given in the export properties is not announced to the peers, as it is
        not checked: only the one of the service is
        """
        export_properties = {
            rsa.SERVICE_EXPORTED_INTERFACES: "*",
            rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server",
            security.PROP_PERMISSION: "export",
        }
        # Starts the HTTP service and the XML-RPC provider
        self._export_hello("127.0.0.1", {})
        context = self.framework.get_bundle_context()
        for service_permission in (None, "admin.only"):
            with self.subTest(service_permission=service_permission):
                properties = (
                    {} if service_permission is None else {security.PROP_PERMISSION: service_permission}
                )
                svc_ref = context.register_service("test.hello", HelloService(), properties).get_reference()
                export_reg = self.rsa.export_service(svc_ref, export_properties)[0]
                self.assertIsNone(export_reg.get_exception())
                ed = export_reg.get_description()
                self.assertEqual(ed.get_properties().get(security.PROP_PERMISSION), service_permission)
                updated = export_reg.update({security.PROP_PERMISSION: "update"})
                self.assertEqual(updated.get_properties().get(security.PROP_PERMISSION), service_permission)

    def test_endpoint_id(self):
        """
        The endpoint.id can be given by the export or service properties, the export one
        winning, and must be unique among the exports of the framework
        """
        # Starts the HTTP service and the XML-RPC provider
        self._export_hello("127.0.0.1", {})
        context = self.framework.get_bundle_context()
        configs = {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"}
        # service endpoint.id, export endpoint.id, expected endpoint.id (None: generated, "": refused)
        for svc_id, export_id, expected in (
            (None, None, None),
            ("from-service", None, "from-service"),
            (None, " from-export ", "from-export"),
            ("ignored", "both", "both"),
            (None, "from-export", ""),
            ("from-service", None, ""),
        ):
            with self.subTest(svc_id=svc_id, export_id=export_id):
                properties = {} if svc_id is None else {ENDPOINT_ID: svc_id}
                export_props = configs if export_id is None else {**configs, ENDPOINT_ID: export_id}
                svc_ref = context.register_service("test.hello", HelloService(), properties).get_reference()
                export_reg = self.rsa.export_service(svc_ref, export_props)[0]
                if expected == "":
                    exception = export_reg.get_exception()
                    assert exception is not None
                    self.assertIn("already used", str(exception[1]))
                else:
                    self.assertIsNone(export_reg.get_exception())
                    endpoint_id = export_reg.get_description().get_id()
                    if expected is None:
                        self.assertTrue(endpoint_id)
                    else:
                        self.assertEqual(endpoint_id, expected)

    def test_shared_registrations(self):
        """
        Each closed registration of an endpoint imported or exported twice leaves the RSA,
        whatever the closing order
        """
        _, ed = self._export_hello("127.0.0.1", {})
        context = self.framework.get_bundle_context()
        configs = {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"}
        sides = {
            "import": (self.rsa._get_import_regs, self.rsa.get_imported_endpoints),
            "export": (self.rsa._get_export_regs, self.rsa.get_exported_services),
        }
        for side, first in (("import", 0), ("import", 1), ("export", 0), ("export", 1)):
            with self.subTest(side=side, first=first):
                get_regs, get_references = sides[side]
                baseline = len(get_regs())
                if side == "import":
                    regs = [self.rsa.import_service(ed), self.rsa.import_service(ed)]
                else:
                    svc_ref = context.register_service("test.hello", HelloService(), {}).get_reference()
                    regs = [self.rsa.export_service(svc_ref, configs)[0] for _ in range(2)]

                for closed, reg in enumerate((regs[first], regs[1 - first]), 1):
                    reg.close()
                    self.assertEqual(len(get_regs()), baseline + 2 - closed)
                    # Must not fail on a closed registration
                    get_references()

    def test_errored_registrations(self):
        """
        A closed import or export registration in error leaves the RSA
        """
        _, ed = self._export_hello("127.0.0.1", {})
        context = self.framework.get_bundle_context()
        configs = {rsa.SERVICE_EXPORTED_INTERFACES: "*", rsa.SERVICE_EXPORTED_CONFIGS: "ecf.xmlrpc.server"}
        events: list[int] = []
        listener = mock.Mock(remote_admin_event=lambda event: events.append(event.get_type()))
        context.register_service(rsa.RemoteServiceAdminListener, listener, {})
        for side in ("export", "import"):
            with self.subTest(side=side):
                if side == "export":
                    # Reuses the endpoint.id of the first export
                    svc_ref = context.register_service("test.hello", HelloService(), {}).get_reference()
                    reg = self.rsa.export_service(svc_ref, {**configs, ENDPOINT_ID: ed.get_id()})[0]
                    get_regs, get_references = self.rsa._get_export_regs, self.rsa.get_exported_services
                else:
                    # No importer for this configuration
                    properties = {**ed.get_properties(), rsa.REMOTE_CONFIGS_SUPPORTED: ["unknown.config"]}
                    reg = self.rsa.import_service(EndpointDescription(properties=properties))
                    get_regs, get_references = self.rsa._get_import_regs, self.rsa.get_imported_endpoints

                self.assertIsNotNone(reg.get_exception())
                count = len(get_regs())
                # The listener got the error event of the registration
                self.assertTrue(events)
                events.clear()
                reg.close()
                self.assertEqual(len(get_regs()), count - 1)
                # Must not fail on a closed registration
                get_references()
                # As before, closing a registration in error sends no event
                self.assertEqual(events, [])

    def test_import_credentials(self):
        """
        The XML-RPC importer sends the credentials given by the credentials providers
        """
        _, ed = self._export_hello("127.0.0.1", {security.PROP_PERMISSION: "*"})
        provider = FixedCredentials()
        context = self.framework.get_bundle_context()
        context.register_service(security.RemoteCredentialsProvider, provider, {})

        import pelix.rsa.providers.distribution.xmlrpc as xmlrpc_provider

        with mock.patch.object(
            xmlrpc_provider, "make_client_transport", wraps=xmlrpc_provider.make_client_transport
        ) as make_transport:
            import_reg = self.rsa.import_service(EDEFReader().parse(EDEFWriter().to_string([ed]))[0])
            assert import_reg is not None
            self.assertIsNone(import_reg.get_exception())
            svc_ref = context.get_service_reference("test.hello", "(service.imported=*)")
            assert svc_ref is not None
            self.assertEqual(context.get_service(svc_ref).hello(), "hello")

        self.assertEqual(provider.requests, [("remote.xmlrpc", ed.get_remoteservice_id()[0][1])])
        headers = make_transport.call_args.args[2]
        self.assertTrue(headers["Authorization"].startswith("Basic "))

    def _import_ranked_hello(self) -> Any:
        """
        Imports a HelloService exported with a high ranking, then registers a local one

        :return: The import registration and the endpoint description of the export
        """
        _, exported = self._export_hello("127.0.0.1", {})
        # A peer can announce any ranking in its endpoint description
        ed = EndpointDescription.fromprops(
            {**exported.get_properties(), pelix.constants.SERVICE_RANKING: 100}
        )
        import_reg = self.rsa.import_service(ed)
        assert import_reg is not None
        self.assertIsNone(import_reg.get_exception())
        self.framework.get_bundle_context().register_service("test.hello", HelloService(), {"local": True})
        return import_reg, ed

    def _assert_local_wins(self) -> None:
        """
        Checks that the local service registered after the import wins over the imported one
        """
        context = self.framework.get_bundle_context()
        imported = context.get_service_reference("test.hello", "(service.imported=*)")
        assert imported is not None
        self.assertEqual(imported.get_property(pelix.constants.SERVICE_RANKING), -1)
        best = context.get_service_reference("test.hello", "(|(service.imported=*)(local=*))")
        assert best is not None
        self.assertTrue(best.get_property("local"))

    def test_import_ranking(self):
        """
        An imported service has a ranking of -1, whatever the ranking of the exported one
        """
        self._import_ranked_hello()
        self._assert_local_wins()

    def test_import_update_ranking(self):
        """
        An update of an import keeps the properties of its creation, the ranking of -1 included
        """
        import_reg, ed = self._import_ranked_hello()
        imported = import_reg.get_reference()
        before = imported.get_properties()
        self.assertTrue(import_reg.update(ed))
        self._assert_local_wins()
        # The update applies the same rules as the creation: no reserved property comes back
        self.assertDictEqual(imported.get_properties(), before)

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
