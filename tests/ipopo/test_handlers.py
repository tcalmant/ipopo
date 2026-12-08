#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests iPOPO handlers, using the sample logger handler

:author: Thomas Calmant
"""

import threading
import unittest
from typing import Any
from unittest import mock

from pelix.framework import FrameworkFactory
from pelix.internals.registry import ServiceRegistration
from pelix.ipopo.contexts import FactoryContext
from pelix.ipopo.decorators import ComponentFactory, Validate, get_factory_context
from pelix.ipopo.handlers import constants
from tests.ipopo import install_bundle, install_ipopo

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Handler bundle name
HANDLER_BUNDLE_NAME = "samples.handler.logger"

# Component bundle name
COMPONENT_BUNDLE_NAME = "samples.handler.sample"

# Handler ID
HANDLER_ID = "sample.handler.logger"

# Name of the component instantiated in samples.handler.sample
COMPONENT_NAME = "sample-logger-component"

# ------------------------------------------------------------------------------


class DummyHandlerFactory:
    """
    A dummy handler with a "called" flag
    """

    def __init__(self):
        """
        Sets up members
        """
        self.called = False

    def get_handlers(self, component_context, instance):
        """
        Called by iPOPO to generate handlers
        """
        self.called = True
        return []


# ------------------------------------------------------------------------------


class LifeCycleTest(unittest.TestCase):
    """
    Tests the component life cycle
    """

    def setUp(self):
        """
        Called before each test. Initiates a framework.
        """
        self.framework = FrameworkFactory.get_framework()
        self.addCleanup(self.framework.delete, True)
        self.framework.start()

    def tearDown(self):
        """
        Called after each test
        """
        assert self.framework is not None, "Framework not found"
        self.framework.stop()
        FrameworkFactory.delete_framework()
        self.framework = None

    def testHandlerAfterBundle(self):
        """
        Test a single component life cycle
        """
        assert self.framework is not None, "Framework not found"

        # Install iPOPO
        ipopo = install_ipopo(self.framework)

        # Install the component bundle
        install_bundle(self.framework, COMPONENT_BUNDLE_NAME)

        # The component must be absent
        self.assertFalse(ipopo.is_registered_instance(COMPONENT_NAME), "Instance already there")

        # Install the handler
        install_bundle(self.framework, HANDLER_BUNDLE_NAME)

        # The component must have been validated
        self.assertTrue(ipopo.is_registered_instance(COMPONENT_NAME), "Instance has not been validated")

        # Remove the handler
        self.framework.get_bundle_by_name(HANDLER_BUNDLE_NAME).stop()  # type: ignore

        # The component must be absent
        self.assertFalse(ipopo.is_registered_instance(COMPONENT_NAME), "Instance still there")

        # Remove the component
        self.framework.get_bundle_by_name(COMPONENT_BUNDLE_NAME).stop()  # type: ignore

    def testHandlerBeforeBundle(self):
        """
        Test a single component life cycle
        """
        assert self.framework is not None, "Framework not found"

        # Install the handler
        install_bundle(self.framework, HANDLER_BUNDLE_NAME)

        # Install iPOPO
        ipopo = install_ipopo(self.framework)

        # Install the component bundle
        install_bundle(self.framework, COMPONENT_BUNDLE_NAME)

        # The component must have been validated
        self.assertTrue(ipopo.is_registered_instance(COMPONENT_NAME), "Instance has not been validated")

        # Remove the component
        self.framework.get_bundle_by_name(COMPONENT_BUNDLE_NAME).stop()  # type: ignore

        # Remove the handler
        self.framework.get_bundle_by_name(HANDLER_BUNDLE_NAME).stop()  # type: ignore

    def testWaitingFactoryDetails(self):
        """
        Tests the "handlers" entry of factory details dictionary
        """
        assert self.framework is not None, "Framework not found"

        # Install iPOPO
        ipopo = install_ipopo(self.framework)

        # Install the component bundle
        install_bundle(self.framework, COMPONENT_BUNDLE_NAME)

        # Find the component in the waiting list
        waiting = ipopo.get_waiting_components()
        for name, factory, missing in waiting:
            if name == COMPONENT_NAME:
                break
        else:
            # Component not found
            self.fail("Component not in the waiting handler list")

        # Check the missing handler
        self.assertCountEqual(missing, [HANDLER_ID])

        # The instance details must fail (instance not ready)
        self.assertRaises(ValueError, ipopo.get_instance_details, COMPONENT_NAME)

        # Get factory details
        factory_details = ipopo.get_factory_details(factory)

        # The handlers details must be present
        self.assertIn(HANDLER_ID, factory_details["handlers"])

        # Install the handler
        install_bundle(self.framework, HANDLER_BUNDLE_NAME)

        # The component is not waiting anymore
        waiting = ipopo.get_waiting_components()
        for name, factory, missing in waiting:
            if name == COMPONENT_NAME:
                self.fail("Component is still waiting for its handler")

        # Get instance details (must not fail)
        ipopo.get_instance_details(COMPONENT_NAME)

        # Remove the handler
        self.framework.get_bundle_by_name(HANDLER_BUNDLE_NAME).stop()  # type: ignore

        # The component must be back in the waiting list
        waiting = ipopo.get_waiting_components()
        for name, factory, missing in waiting:
            if name == COMPONENT_NAME:
                break
        else:
            # Component not found
            self.fail("Component not in the waiting handler list")

        # The instance details must fail (instance not ready)
        self.assertRaises(ValueError, ipopo.get_instance_details, COMPONENT_NAME)

    def testDuplicateHandler(self):
        """
        Duplicated handler must be ignored
        """
        assert self.framework is not None, "Framework not found"

        # Install iPOPO
        ipopo = install_ipopo(self.framework)

        # Install the original handler
        install_bundle(self.framework, HANDLER_BUNDLE_NAME)

        # Register the duplicated handler
        properties = {constants.PROP_HANDLER_ID: HANDLER_ID}

        # Register the handler factory service
        context = self.framework.get_bundle_context()
        dummy_handler = DummyHandlerFactory()
        svc_reg = context.register_service(constants.SERVICE_IPOPO_HANDLER_FACTORY, dummy_handler, properties)

        # Install the component bundle
        install_bundle(self.framework, COMPONENT_BUNDLE_NAME)

        # The component is not waiting
        waiting = ipopo.get_waiting_components()
        for info in waiting:
            if info[0] == COMPONENT_NAME:
                self.fail("Component is waiting for its handler")

        # The duplicated handler must not have been called
        self.assertFalse(dummy_handler.called, "Second handler has been used")

        # Remove the original handler
        self.framework.get_bundle_by_name(HANDLER_BUNDLE_NAME).stop()  # type: ignore

        # The component is not waiting
        waiting = ipopo.get_waiting_components()
        for info in waiting:
            if info[0] == COMPONENT_NAME:
                self.fail("Component is waiting for its handler")

        # The duplicated handler must have been called
        self.assertTrue(dummy_handler.called, "Second handler has not been used")

        # Unregister the duplicated handler
        svc_reg.unregister()

        # The component must be back in the waiting list
        waiting = ipopo.get_waiting_components()
        for info in waiting:
            if info[0] == COMPONENT_NAME:
                break
        else:
            # Component not found
            self.fail("Component not in the waiting handler list")

    def testFactoryRegisteredDuringRemoval(self):
        """
        A factory registered while a handler factory leaves (here by a hook of the walk through the
        factories, as another thread would do) must not stop that walk
        """
        assert self.framework is not None, "Framework not found"
        ipopo = install_ipopo(self.framework)
        context = self.framework.get_bundle_context()

        @ComponentFactory("handled-factory")
        class Handled:
            pass

        @ComponentFactory("late-factory")
        class Late:
            pass

        get_factory_context(Handled).set_handler(HANDLER_ID, None)
        svc_reg = context.register_service(
            constants.SERVICE_IPOPO_HANDLER_FACTORY,
            DummyHandlerFactory(),
            {constants.PROP_HANDLER_ID: HANDLER_ID},
        )
        ipopo.register_factory(context, Handled)
        ipopo.instantiate("handled-factory", COMPONENT_NAME)

        get_handlers_ids = FactoryContext.get_handlers_ids

        def register_late(factory_context):
            if not ipopo.is_registered_factory("late-factory"):
                ipopo.register_factory(context, Late)
            return get_handlers_ids(factory_context)

        with mock.patch.object(FactoryContext, "get_handlers_ids", autospec=True, side_effect=register_late):
            svc_reg.unregister()

        self.assertTrue(ipopo.is_registered_factory("late-factory"))
        self.assertFalse(ipopo.is_registered_instance(COMPONENT_NAME))
        self.assertEqual([info[0] for info in ipopo.get_waiting_components()], [COMPONENT_NAME])

    def testWaitingListDuringArrival(self):
        """
        While a handler factory starts the components which were waiting for it, another thread reads
        them as waiting for it, not as waiting for nothing. The thread starting them sees its own change.
        """
        assert self.framework is not None, "Framework not found"
        ipopo = install_ipopo(self.framework)
        context = self.framework.get_bundle_context()

        @ComponentFactory("handled-factory")
        class Handled:
            pass

        get_factory_context(Handled).set_handler(HANDLER_ID, None)
        ipopo.register_factory(context, Handled)
        ipopo.instantiate("handled-factory", COMPONENT_NAME)
        seen: dict[str, list[tuple[str, str, set[str]]]] = {}

        class ReadingHandlerFactory(DummyHandlerFactory):
            def get_handlers(self, component_context, instance):
                # Called while the component is started
                seen["same"] = ipopo.get_waiting_components()
                reader = threading.Thread(target=lambda: seen.update(other=ipopo.get_waiting_components()))
                reader.start()
                reader.join(5)
                return super().get_handlers(component_context, instance)

        context.register_service(
            constants.SERVICE_IPOPO_HANDLER_FACTORY,
            ReadingHandlerFactory(),
            {constants.PROP_HANDLER_ID: HANDLER_ID},
        )
        self.assertEqual(
            seen,
            {
                "same": [(COMPONENT_NAME, "handled-factory", set())],
                "other": [(COMPONENT_NAME, "handled-factory", {HANDLER_ID})],
            },
        )
        self.assertEqual(ipopo.get_waiting_components(), [])

    def testWaitingListChangedDuringArrival(self):
        """
        A component started by the arrival of its handler factory can kill a component waiting for
        that factory, instantiate one waiting for another factory, or replace the former by the latter
        """
        assert self.framework is not None, "Framework not found"
        ipopo = install_ipopo(self.framework)
        context = self.framework.get_bundle_context()

        @ComponentFactory("late-factory")
        class Late:
            pass

        get_factory_context(Late).set_handler("missing.handler", None)
        ipopo.register_factory(context, Late)
        actions = {
            "kill": (lambda: ipopo.kill("other-kill"), ["starter-kill"], []),
            "instantiate": (
                lambda: ipopo.instantiate("late-factory", "late"),
                ["other-instantiate", "starter-instantiate"],
                ["late"],
            ),
            "replace": (
                lambda: (ipopo.kill("other-replace"), ipopo.instantiate("late-factory", "other-replace")),
                ["starter-replace"],
                ["other-replace"],
            ),
        }

        for action, (callback, instances, waiting) in actions.items():
            with self.subTest(action=action):
                handler_id = f"{HANDLER_ID}.{action}"

                @ComponentFactory(f"starter-{action}-factory")
                class Starter:
                    act = staticmethod(callback)

                    @Validate
                    def validate(self, _):
                        self.act()

                @ComponentFactory(f"other-{action}-factory")
                class Other:
                    pass

                # The starter is the first one of the waiting list
                for factory, name in ((Starter, f"starter-{action}"), (Other, f"other-{action}")):
                    factory_context = get_factory_context(factory)
                    factory_context.set_handler(handler_id, None)
                    ipopo.register_factory(context, factory)
                    ipopo.instantiate(factory_context.name, name)

                svc_reg = context.register_service(
                    constants.SERVICE_IPOPO_HANDLER_FACTORY,
                    DummyHandlerFactory(),
                    {constants.PROP_HANDLER_ID: handler_id},
                )
                self.assertEqual([info[0] for info in ipopo.get_instances()], instances)
                self.assertEqual([info[0] for info in ipopo.get_waiting_components()], waiting)

                # Nothing left for the next case
                svc_reg.unregister()
                for name in instances + waiting:
                    ipopo.kill(name)

    def testDepartureDuringArrival(self):
        """
        A component started by the arrival of its handler factory, which makes that factory leave, waits
        for it again
        """
        assert self.framework is not None, "Framework not found"
        ipopo = install_ipopo(self.framework)
        context = self.framework.get_bundle_context()
        leaving: list[ServiceRegistration[Any]] = []

        @ComponentFactory("handled-factory")
        class Handled:
            @Validate
            def validate(self, _):
                if leaving:
                    leaving.pop().unregister()

        get_factory_context(Handled).set_handler(HANDLER_ID, None)
        ipopo.register_factory(context, Handled)

        # Two handler factories of the same ID: the second one arrives when the first one leaves
        first, second = (
            context.register_service(
                constants.SERVICE_IPOPO_HANDLER_FACTORY,
                DummyHandlerFactory(),
                {constants.PROP_HANDLER_ID: HANDLER_ID},
            )
            for _ in range(2)
        )
        ipopo.instantiate("handled-factory", COMPONENT_NAME)
        leaving.append(second)
        first.unregister()

        self.assertEqual(ipopo.get_instances(), [])
        self.assertEqual([info[0] for info in ipopo.get_waiting_components()], [COMPONENT_NAME])


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
