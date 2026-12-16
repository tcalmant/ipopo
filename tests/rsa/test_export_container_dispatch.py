#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the dispatch of calls to services exported by RSA

:author: Thomas Calmant
"""

import unittest
import xmlrpc.client as xmlrpclib
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

import pelix.framework

# Imported first: pelix.rsa.providers.distribution can't be loaded on its own
import pelix.rsa.remoteserviceadmin
from pelix.constants import SERVICE_ID, Specification
from pelix.remote import security
from pelix.rsa import RemoteServiceError
from pelix.rsa.providers.distribution import ExportContainer
from pelix.rsa.providers.distribution.xmlrpc import ServerDispatcher
from pelix.security import (
    ANONYMOUS,
    AccessDenied,
    AuthenticationRequired,
    Authorization,
    Permission,
    Subject,
    get_current_subject,
    run_as,
)

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

RS_ID = 42

SERVICE_SECRET = "s3cr3t-value"

ENDPOINT_ID = "endpoint-id"

ALICE = Subject("alice", authenticated=True)

# ------------------------------------------------------------------------------


class DummyService:
    """
    Dummy exported service
    """

    def __init__(self) -> None:
        """
        Sets up members
        """
        self.calls: list[str] = []
        self._secret = SERVICE_SECRET

    def echo(self, value: Any) -> Any:
        """
        Returns the given value
        """
        self.calls.append("echo")
        return value

    def _private_method(self) -> str:
        """
        Private method: it must not be callable by a remote caller
        """
        self.calls.append("_private_method")
        return self._secret


@Specification("test.rsa.hello")
class Hello(Protocol):
    def hello(self) -> str: ...


class HelloImpl(Hello):
    def hello(self) -> str:
        return "hello"

    def extra(self) -> str:
        return "extra"


class FakeAuthorization:
    """
    Grants a fixed set of permissions to every authenticated subject
    """

    def __init__(self, granted: set[str]) -> None:
        self.granted = granted

    def is_permitted(self, permission: Permission, subject: Subject | None = None) -> bool:
        return subject is not None and subject.authenticated and str(permission) in self.granted

    def check_permitted(self, permission: Permission, subject: Subject | None = None) -> None:
        if not self.is_permitted(permission, subject):
            raise AccessDenied(str(permission))


class LocalExportContainer(ExportContainer):
    """
    Export container which tells whether it is local only
    """

    local_only = True

    def _is_local_only(self) -> bool:
        return self.local_only


class FakeEndpointDescription:
    """
    Minimal stand-in for an EndpointDescription: the dispatch only looks for
    the remote service ID, the service ID, the properties and the interfaces
    """

    def __init__(
        self,
        rs_id: int,
        service_id: int,
        properties: dict[str, Any] | None = None,
        interfaces: list[str] | None = None,
    ) -> None:
        self._rs_id = rs_id
        self._service_id = service_id
        self._properties = properties or {}
        self._interfaces = interfaces or ["test.dummy"]

    def get_id(self) -> str:
        return ENDPOINT_ID

    def get_properties(self) -> dict[str, Any]:
        return self._properties.copy()

    def get_service_id(self) -> int:
        return self._service_id

    def get_interfaces(self) -> list[str]:
        return self._interfaces

    def get_remoteservice_id(self) -> tuple[tuple[str, str], int]:
        """
        Returns the ID of the remote service
        """
        return ("namespace", "container"), self._rs_id


# ------------------------------------------------------------------------------


class ExportContainerDispatchTest(unittest.TestCase):
    """
    Tests the restrictions applied when calling an exported service
    """

    def setUp(self) -> None:
        """
        Prepares a container with a single exported service
        """
        framework = pelix.framework.create_framework(())
        framework.start()
        self.addCleanup(pelix.framework.FrameworkFactory.delete_framework)
        self.context = framework.get_bundle_context()

        self.service = DummyService()
        self.container = LocalExportContainer()
        self.container._bundle_context = self.context
        self.export(self.service)

    def export(
        self,
        service: Any,
        properties: dict[str, Any] | None = None,
        interfaces: list[str] | None = None,
        export_properties: dict[str, Any] | None = None,
    ) -> None:
        """
        Registers the service and replaces the exported one by it

        :param properties: Properties of the service registration
        :param export_properties: Properties of the endpoint description only
        """
        svc_ref = self.context.register_service("test.dummy", service, properties or {}).get_reference()
        ed = FakeEndpointDescription(RS_ID, svc_ref.get_property(SERVICE_ID), export_properties, interfaces)
        exported: dict[str, tuple[Any, Any]] = {ENDPOINT_ID: (service, ed)}
        self.container._exported_services = exported

    def dispatch(self, method_name: str, params: Any = None) -> Any:
        """
        Calls a method of the exported service
        """
        return self.container._dispatch_exported(RS_ID, method_name, params if params is not None else [])

    def test_public_method(self) -> None:
        """
        The public API of the service must be callable
        """
        self.assertEqual(self.dispatch("echo", ["hello"]), "hello")
        self.assertListEqual(self.service.calls, ["echo"])

    def test_unknown_method(self) -> None:
        """
        An unknown method must be refused
        """
        self.assertRaises(RemoteServiceError, self.dispatch, "unknown")

    def test_unknown_service(self) -> None:
        """
        A call to an unknown service must be refused
        """
        self.assertRaises(RemoteServiceError, self.container._dispatch_exported, RS_ID + 1, "echo", [])

    def test_unregistered_service(self) -> None:
        """
        A call to an exported service which is no longer registered must be refused
        """
        ed = FakeEndpointDescription(RS_ID, 999999)
        self.container._exported_services = {ENDPOINT_ID: (self.service, ed)}
        self.assertRaises(RemoteServiceError, self.dispatch, "echo", ["hello"])

    def test_special_methods_are_refused(self) -> None:
        """
        Special methods must not be callable by a remote caller
        """
        for method_name in (
            "__init__",
            "__class__",
            "__dict__",
            "__str__",
            "__repr__",
            "__getattribute__",
            "__setattr__",
            "__reduce__",
        ):
            with self.subTest(method_name=method_name):
                self.assertRaises(RemoteServiceError, self.dispatch, method_name)

        self.assertListEqual(self.service.calls, [], "Service called by a refused method")

    def test_private_members_are_refused(self) -> None:
        """
        Private methods and attributes must not be callable by a remote caller
        """
        for method_name in ("_private_method", "_secret"):
            with self.subTest(method_name=method_name):
                self.assertRaises(RemoteServiceError, self.dispatch, method_name)

        self.assertListEqual(self.service.calls, [], "Service called by a refused method")

    def test_non_callable_members_are_refused(self) -> None:
        """
        Public but non-callable attributes must not be callable
        """
        self.assertRaises(RemoteServiceError, self.dispatch, "calls")

    def test_private_state_is_not_readable(self) -> None:
        """
        The internal state of the service must not be readable through a
        special method
        """
        self.assertRaises(RemoteServiceError, self.dispatch, "__getattribute__", ["_secret"])
        self.assertEqual(self.service._secret, SERVICE_SECRET)

    def test_service_is_not_altered(self) -> None:
        """
        A refused call must not modify the service
        """
        self.assertRaises(RemoteServiceError, self.dispatch, "__init__")
        self.assertRaises(RemoteServiceError, self.dispatch, "__setattr__", ["_secret", "altered"])

        self.assertEqual(self.service._secret, SERVICE_SECRET)
        self.assertEqual(self.dispatch("echo", ["still alive"]), "still alive")

    def test_authorization(self) -> None:
        """
        Calls allowed or refused depending on the permission of the service and where
        the container listens, as for the Remote Services exporters. Only the current
        properties of the service count, not the ones of the export
        """
        self.context.register_service(
            Authorization, FakeAuthorization({f"pelix.remote.call:{ENDPOINT_ID}", "custom"}), {}
        )

        # declared permission, local only, subject, expected exception
        cases: list[tuple[str | None, bool, Subject, type[Exception] | None]] = [
            (None, True, ANONYMOUS, None),
            (None, False, ANONYMOUS, AuthenticationRequired),
            (None, False, ALICE, None),
            ("*", False, ANONYMOUS, None),
            ("custom", False, ALICE, None),
            ("other", True, ALICE, AccessDenied),
            ("other", True, ANONYMOUS, AuthenticationRequired),
        ]
        for declared, local_only, subject, expected in cases:
            with self.subTest(declared=declared, local_only=local_only, subject=subject.name):
                properties = {} if declared is None else {security.PROP_PERMISSION: declared}
                self.export(self.service, properties, export_properties={security.PROP_PERMISSION: "export"})
                self.container.local_only = local_only
                with run_as(subject):
                    if expected is None:
                        self.assertEqual(self.dispatch("echo", ["hello"]), "hello")
                    else:
                        self.assertRaises(expected, self.dispatch, "echo", ["hello"])

    def test_specification_members_only(self) -> None:
        """
        Only the members of an exported Protocol specification can be called
        """
        for interfaces, method_name, allowed in (
            (["test.rsa.hello"], "hello", True),
            (["test.rsa.hello"], "extra", False),
            (["test.rsa.untyped"], "extra", True),
        ):
            with self.subTest(interfaces=interfaces, method_name=method_name):
                self.export(HelloImpl(), interfaces=interfaces)
                if allowed:
                    self.dispatch(method_name)
                else:
                    self.assertRaises(RemoteServiceError, self.dispatch, method_name)


class ServerDispatcherTest(unittest.TestCase):
    """
    Tests the XML-RPC servlet of the RSA provider
    """

    def test_call_runs_as_caller(self) -> None:
        """
        The call runs as the subject of the request, even in the executor
        """
        executor = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(executor.shutdown)
        servlet = ServerDispatcher(lambda rs_id, name, params: get_current_subject().name, 5, executor)
        with run_as(ALICE):
            self.assertEqual(servlet._dispatch("1.whoami", []), ALICE.name)

    def test_refusal_message(self) -> None:
        """
        A refused call gets a fixed error, not an internal error
        """
        for error, message in (
            (AuthenticationRequired("detail"), "Authentication required"),
            (AccessDenied("detail"), "Access denied"),
        ):
            with self.subTest(error=type(error).__name__):

                def refuse(rs_id: str, name: str, params: Any, error: Exception = error) -> Any:
                    raise error

                with self.assertRaises(xmlrpclib.Fault) as raised:
                    ServerDispatcher(refuse)._dispatch("1.method", [])
                self.assertEqual(raised.exception.faultString, message)


# ------------------------------------------------------------------------------


if __name__ == "__main__":
    unittest.main()
