#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the iPOPO @Provides decorator.

:author: Thomas Calmant
"""

import unittest
from typing import Any
from unittest import mock

from pelix.framework import BundleContext, FrameworkFactory
from pelix.internals.registry import ServiceReference
from pelix.ipopo.decorators import Bind, ComponentFactory, Invalidate, Provides, Requires, Unbind, Validate
from pelix.ipopo.handlers.provides import ServiceRegistrationHandler
from pelix.ipopo.instance import StoredInstance
from tests.interfaces import IEchoService
from tests.ipopo import install_bundle, install_ipopo

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

NAME_A = "componentA"

# ------------------------------------------------------------------------------


class ProvidesTest(unittest.TestCase):
    """
    Tests the component "provides" behavior
    """

    def setUp(self):
        """
        Called before each test. Initiates a framework.
        """
        self.framework = FrameworkFactory.get_framework()
        self.addCleanup(self.framework.delete, True)
        self.framework.start()
        self.ipopo = install_ipopo(self.framework)

    def tearDown(self):
        """
        Called after each test
        """
        self.framework.stop()
        FrameworkFactory.delete_framework()

    def testProvides(self):
        """
        Tests if the provides decorator works
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Assert that the service is not yet available
        self.assertIsNone(context.get_service_reference(IEchoService), "Service is already registered")

        # Instantiate the component
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)

        try:
            # Service should be there
            ref = context.get_service_reference(IEchoService)
            self.assertIsNotNone(ref, "Service hasn't been registered")

            # Second service should be there
            ref2 = context.get_service_reference("TestService")
            self.assertIsNotNone(ref, "Service hasn't been registered")

            # References must be different
            self.assertNotEqual(ref, ref2, "Service references must be different")

            # Compare service instances
            svc = context.get_service(ref)  # type: ignore
            self.assertIs(svc, compoA, "Different instances for service and component")

            svc2 = context.get_service(ref2)  # type: ignore
            self.assertEqual(svc, svc2, "Got different service instances")

            # Clean up
            context.unget_service(ref)  # type: ignore
            context.unget_service(ref2)  # type: ignore
            svc = None
            svc2 = None

            # Invalidate the component
            self.ipopo.invalidate(NAME_A)

            # Service should not be there anymore
            self.assertIsNone(context.get_service_reference(IEchoService), "Service is still registered")
        finally:
            try:
                self.ipopo.kill(NAME_A)
            except:  # noqa: E722, S110
                pass

    def testController(self):
        """
        Tests the service controller
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Assert that the service is not yet available
        self.assertIsNone(context.get_service_reference(IEchoService), "Service is already registered")
        self.assertIsNone(context.get_service_reference("TestService"), "TestService is already registered")

        # Instantiate the component
        self.ipopo.instantiate(module.FACTORY_A, NAME_A)

        try:
            # Service should be there (controller default value is True)
            self.assertIsNotNone(
                context.get_service_reference(IEchoService), "EchoService hasn't been registered"
            )

            ref = context.get_service_reference("TestService")
            self.assertIsNotNone(ref, "TestService hasn't been registered")

            # Get the service instance
            svc = context.get_service(ref)  # type: ignore

            # Change the value of the controller
            svc.change_controller(False)
            self.assertIsNone(
                context.get_service_reference("TestService"), "TestService hasn't been unregistered"
            )
            self.assertIsNotNone(
                context.get_service_reference(IEchoService), "EchoService has been unregistered"
            )

            # Re-change the value
            svc.change_controller(True)
            self.assertIsNotNone(
                context.get_service_reference("TestService"), "TestService hasn't been re-registered"
            )
            self.assertIsNotNone(
                context.get_service_reference(IEchoService), "EchoService has been unregistered"
            )

            # Invalidate the component
            self.ipopo.invalidate(NAME_A)

            # Re-change the value (once invalidated)
            svc.change_controller(True)

            # Service should not be there anymore
            self.assertIsNone(context.get_service_reference("TestService"), "TestService is still registered")
            self.assertIsNone(context.get_service_reference(IEchoService), "EchoService is still registered")

            # Clean up
            context.unget_service(ref)  # type: ignore
        finally:
            try:
                self.ipopo.kill(NAME_A)
            except:  # noqa: E722, S110
                pass

    def test_post_un_registration(self):
        """
        Tests the Post(Un)Registration decorator
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Assert that the service is not yet available
        self.assertIsNone(context.get_service_reference(IEchoService), "Service is already registered")
        self.assertIsNone(context.get_service_reference("TestService"), "TestService is already registered")

        # Instantiate the component
        component = self.ipopo.instantiate(module.FACTORY_A, NAME_A)

        try:
            # Service should be there (controller default value is True)
            ref_echo = context.get_service_reference(IEchoService)
            self.assertIsNotNone(ref_echo, "EchoService hasn't been registered")

            ref = context.get_service_reference("TestService")
            self.assertIsNotNone(ref, "TestService hasn't been registered")

            # Check if the component has been notified
            self.assertCountEqual(component.calls_register, [ref_echo, ref])
            self.assertListEqual(component.calls_unregister, [])
            del component.calls_register[:]
            del component.calls_unregister[:]

            # Get the service instance
            svc = context.get_service(ref)  # type: ignore

            # Change the value of the controller
            svc.change_controller(False)
            self.assertIsNone(
                context.get_service_reference("TestService"), "TestService hasn't been unregistered"
            )
            self.assertIsNotNone(
                context.get_service_reference(IEchoService), "EchoService has been unregistered"
            )

            self.assertListEqual(component.calls_register, [])
            self.assertListEqual(component.calls_unregister, [ref])
            del component.calls_register[:]
            del component.calls_unregister[:]

            # Re-change the value
            svc.change_controller(True)
            ref2 = context.get_service_reference("TestService")
            self.assertIsNotNone(ref2, "TestService hasn't been re-registered")
            self.assertIsNotNone(
                context.get_service_reference(IEchoService), "EchoService has been unregistered"
            )

            self.assertListEqual(component.calls_register, [ref2])
            self.assertListEqual(component.calls_unregister, [])
            del component.calls_register[:]
            del component.calls_unregister[:]

            # Invalidate the component
            self.ipopo.invalidate(NAME_A)

            self.assertListEqual(component.calls_register, [])
            self.assertCountEqual(component.calls_unregister, [ref_echo, ref2])
            del component.calls_register[:]
            del component.calls_unregister[:]

            # Re-change the value (once invalidated)
            svc.change_controller(True)

            # Service should not be there anymore
            self.assertIsNone(context.get_service_reference("TestService"), "TestService is still registered")
            self.assertIsNone(context.get_service_reference(IEchoService), "EchoService is still registered")

            # No notification here
            self.assertListEqual(component.calls_register, [])
            self.assertListEqual(component.calls_unregister, [])

            # Clean up
            context.unget_service(ref)  # type: ignore
        finally:
            try:
                self.ipopo.kill(NAME_A)
            except:  # noqa: E722, S110
                pass

    def test_kill_unregisters_service(self):
        """
        Tests that a killed component never leaves its provided service
        registered, even when @Validate is replayed during @Invalidate
        """
        context = self.framework.get_bundle_context()

        @ComponentFactory("kill-reentrant-factory")
        @Provides("kill.provided")
        @Requires("_boards", "kill.whiteboard", aggregate=True, optional=True)
        class Component:
            def __init__(self) -> None:
                self._reg = None

            @Validate
            def validate(self, ctx: BundleContext) -> None:
                if self._reg is None:
                    self._reg = ctx.register_service("kill.whiteboard", object(), {})

            @Invalidate
            def invalidate(self, ctx: BundleContext) -> None:
                # Unbinding our own optional dependency replays @Validate,
                # which registers the provided service again
                reg, self._reg = self._reg, None
                if reg is not None:
                    reg.unregister()

        self.ipopo.register_factory(context, Component)
        self.ipopo.instantiate("kill-reentrant-factory", NAME_A)
        self.assertIsNotNone(context.get_service_reference("kill.provided"))

        self.ipopo.kill(NAME_A)
        self.assertIsNone(context.get_service_reference("kill.provided"))

    def test_kill_unregisters_after_stop(self):
        """
        Tests that a service registered again after the handler is stopped (a
        dependency handler stopped later revalidating the component) doesn't
        survive the kill: the order of the handlers isn't defined
        """
        context = self.framework.get_bundle_context()

        @ComponentFactory("kill-after-stop-factory")
        @Provides("kill.after-stop")
        class Component:
            pass

        def stop(handler: ServiceRegistrationHandler) -> None:
            # Revalidation as a later stop() would trigger it
            handler.post_validate()

        self.ipopo.register_factory(context, Component)
        self.ipopo.instantiate("kill-after-stop-factory", NAME_A)
        with mock.patch.object(ServiceRegistrationHandler, "stop", stop, create=True):
            self.ipopo.kill(NAME_A)
        self.assertIsNone(context.get_service_reference("kill.after-stop"))

    def test_reentrant_registration(self):
        """
        Tests a consumer invalidating or validating the provider while the
        provided service is being registered or unregistered: the service must
        be registered exactly once while the provider is valid, never otherwise
        """
        context = self.framework.get_bundle_context()
        ipopo = self.ipopo

        # Mode, expected provider state (None: up to the life cycle)
        for mode, expected_state in (
            # The consumer invalidates the provider
            ("invalidate", StoredInstance.INVALID),
            # The consumer removes the provider dependency, which the provider
            # registers again in @Invalidate: it can be validated again
            ("revalidate", None),
            # The consumer brings the provider dependency back while the
            # provided service is being unregistered: it can be validated again
            ("unbind", None),
        ):
            with self.subTest(mode=mode):
                provided = f"reentrant.{mode}"
                x_spec = f"reentrant.{mode}.x"
                x_regs = [context.register_service(x_spec, object(), {})]

                @ComponentFactory(f"provider-{mode}")
                @Provides(provided)
                @Requires("_x", x_spec)
                class Provider:
                    # Loop variables, bound at each iteration
                    _mode, _x_spec, _x_regs = mode, x_spec, x_regs

                    @Invalidate
                    def invalidate(self, ctx: BundleContext) -> None:
                        if self._mode == "revalidate" and not self._x_regs:
                            self._x_regs.append(ctx.register_service(self._x_spec, object(), {}))

                @ComponentFactory(f"consumer-{mode}")
                @Requires("_p", provided)
                class Consumer:
                    _mode, _x_spec, _x_regs = mode, x_spec, x_regs

                    @Bind
                    def bind(self, svc: Any, ref: ServiceReference[Any]) -> None:
                        if self._mode == "invalidate":
                            ipopo.invalidate(f"provider-{self._mode}")
                        elif self._mode == "revalidate":
                            self._x_regs.pop().unregister()

                    @Unbind
                    def unbind(self, svc: Any, ref: ServiceReference[Any]) -> None:
                        if self._mode == "unbind" and not self._x_regs:
                            self._x_regs.append(context.register_service(self._x_spec, object(), {}))

                ipopo.register_factory(context, Provider)
                ipopo.register_factory(context, Consumer)
                ipopo.instantiate(f"consumer-{mode}", f"consumer-{mode}")
                ipopo.instantiate(f"provider-{mode}", f"provider-{mode}")
                try:
                    if mode == "unbind":
                        # Invalidates the provider, which unregisters its service
                        x_regs.pop().unregister()

                    state = ipopo.get_instance_details(f"provider-{mode}")["state"]
                    if expected_state is not None:
                        self.assertEqual(state, expected_state)

                    # One registration while valid, none otherwise
                    nb_refs = len(context.get_all_service_references(provided) or [])
                    self.assertEqual(nb_refs, int(state == StoredInstance.VALID))
                finally:
                    ipopo.kill(f"consumer-{mode}")
                    ipopo.kill(f"provider-{mode}")
                    for reg in x_regs:
                        reg.unregister()

                # No orphan registration left once the provider is killed
                self.assertIsNone(context.get_service_reference(provided))

    def test_factory(self):
        """
        Tests @Provides service factory handling
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()

        # Instantiate the provider
        component = self.ipopo.instantiate(module.FACTORY_PROVIDES_SVC_FACTORY, "provides.factory")

        # Ensure the initial state
        self.assertIsNone(component.caller, "Invalid initial state")
        self.assertIsNone(component.registration, "Invalid initial state")

        # Consume the service
        svc_ref = context.get_service_reference("factory.service")
        svc = context.get_service(svc_ref)  # type: ignore

        # Ensure the new state
        self.assertIs(component.caller, self.framework)
        self.assertIs(component.registration.get_reference(), svc_ref)
        self.assertIs(component.service, svc)

        # Reset state
        component.caller = None
        component.registration = None

        # Try to re-get the service
        svc2 = context.get_service(svc_ref)  # type: ignore

        # Ensure no sub call and same service
        self.assertIsNone(component.caller)
        self.assertIsNone(component.registration)
        self.assertIs(svc, svc2)

        # Unget the service
        context.unget_service(svc_ref)  # type: ignore
        self.assertIsNone(component.caller)
        self.assertIsNone(component.registration)
        self.assertIs(svc, svc2)

        # A second time
        context.unget_service(svc_ref)  # type: ignore
        self.assertIs(component.caller, self.framework)
        self.assertIs(component.registration.get_reference(), svc_ref)  # type: ignore
        self.assertFalse(component.service)

    def test_prototype(self):
        """
        Tests @Provides prototype service factory handling
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()

        # Instantiate the provider
        component = self.ipopo.instantiate(module.FACTORY_PROVIDES_SVC_PROTOTYPE, "provides.prototype")

        # Ensure the initial state
        self.assertIsNone(component.caller, "Invalid initial state")
        self.assertIsNone(component.registration, "Invalid initial state")

        # Consume the service
        svc_ref = context.get_service_reference("prototype.service")
        assert svc_ref is not None, "Service reference not found"
        objs = context.get_service_objects(svc_ref)
        svc = objs.get_service()

        # Ensure the new state
        self.assertIs(component.caller, self.framework)
        self.assertIs(component.registration.get_reference(), svc_ref)
        self.assertIs(component.services[-1], svc)

        # Reset state
        component.caller = None
        component.registration = None

        # Try to re-get the service
        svc2 = objs.get_service()

        # Ensure a new call has been made and we have a new service
        self.assertIs(component.caller, self.framework)
        self.assertIs(component.registration.get_reference(), svc_ref)  # type: ignore
        self.assertIsNot(svc, svc2)

        # Ensure that the previous service reference has been kept
        self.assertIn(svc, component.services)
        self.assertIs(component.services[-1], svc2)

        # Unget the first service
        objs.unget_service(svc)
        self.assertTrue(component.flag_unget_instance)
        self.assertFalse(component.flag_unget_service)
        self.assertIs(component.caller, self.framework)
        self.assertIs(component.registration.get_reference(), svc_ref)  # type: ignore
        self.assertNotIn(svc, component.services)
        self.assertIn(svc2, component.services)

        # Reset state
        component.flag_unget_instance = False
        component.caller = None
        component.registration = None

        # A second time
        objs.unget_service(svc2)
        self.assertTrue(component.flag_unget_instance)
        self.assertTrue(component.flag_unget_service)
        self.assertIs(component.caller, self.framework)
        self.assertIs(component.registration.get_reference(), svc_ref)  # type: ignore
        self.assertNotIn(svc, component.services)
        self.assertNotIn(svc2, component.services)


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
