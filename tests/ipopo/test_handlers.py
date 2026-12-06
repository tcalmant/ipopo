#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests iPOPO handlers, using the sample logger handler

:author: Thomas Calmant
"""

import unittest

from pelix.framework import FrameworkFactory
from pelix.ipopo.constants import IPopoEvent
from pelix.ipopo.decorators import ComponentFactory, Invalidate, Requires, get_factory_context
from pelix.ipopo.handlers import constants
from pelix.ipopo.instance import StoredInstance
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


class ActivationHandler(constants.ActivationHandler, constants.HandlerFactory):
    """
    An activation handler, and its own factory, which records what it is told
    """

    def __init__(self):
        """
        Sets up members
        """
        self.valid = False
        self.others = []

    def get_handlers(self, component_context, instance):
        """
        Called by iPOPO to generate handlers
        """
        return [self]

    def get_kinds(self):
        """
        Returns the kinds of this handler
        """
        return (constants.KIND_ACTIVATION,)

    def manipulate(self, stored_instance, component_instance):
        """
        Nothing to manipulate
        """

    def is_valid(self):
        """
        Checks this handler is valid
        """
        return self.valid

    def on_others_validity(self, others_valid):
        """
        Called at each life cycle check
        """
        self.others.append(others_valid)

    def get_waiting_reason(self):
        """
        Tells what the handler waits for
        """
        return None if self.valid else "test"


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

    def testActivationHandler(self):
        """
        Tests the notification of the activation handlers and the erroneous
        state they can set
        """
        assert self.framework is not None, "Framework not found"
        ipopo = install_ipopo(self.framework)
        context = self.framework.get_bundle_context()

        handler = ActivationHandler()
        context.register_service(
            constants.SERVICE_IPOPO_HANDLER_FACTORY, handler, {constants.PROP_HANDLER_ID: HANDLER_ID}
        )

        events = []

        class Listener:
            def handle_ipopo_event(self, event):
                events.append(event.get_kind())

        ipopo.add_listener(Listener())

        class Component:
            @Invalidate
            def invalidate(self, _):
                events.append("@Invalidate")

        get_factory_context(Component).set_handler(HANDLER_ID, True)
        factory = ComponentFactory("activation-factory")(Requires("_dep", "activation.dependency")(Component))
        ipopo.register_factory(context, factory)
        ipopo.instantiate("activation-factory", COMPONENT_NAME)
        stored = ipopo._IPopoService__instances[COMPONENT_NAME]

        def state():
            return ipopo.get_instance_details(COMPONENT_NAME)["state"]

        # The handler is told about the others at each check, valid or not
        self.assertEqual(handler.others, [False])
        registration = context.register_service("activation.dependency", object(), {})
        self.assertEqual(handler.others, [False, True])
        self.assertEqual(state(), StoredInstance.INVALID)
        self.assertEqual(ipopo.get_instance_details(COMPONENT_NAME)["waiting"], ["test"])

        handler.valid = True
        stored.check_lifecycle()
        self.assertEqual(state(), StoredInstance.VALID)
        self.assertEqual(ipopo.get_instance_details(COMPONENT_NAME)["waiting"], [])

        # State of the component, result, expected events
        error = ValueError("failed")
        del events[:]
        for label, result, expected in (
            ("valid", True, ["@Invalidate", IPopoEvent.INVALIDATED, IPopoEvent.ERRONEOUS]),
            ("erroneous", False, []),
            ("invalid", True, [IPopoEvent.ERRONEOUS]),
        ):
            with self.subTest(label):
                if label == "invalid":
                    handler.valid = False
                    self.assertEqual(ipopo.retry_erroneous(COMPONENT_NAME), StoredInstance.INVALID)

                self.assertEqual(stored.set_erroneous(error), result)
                self.assertEqual(state(), StoredInstance.ERRONEOUS)
                self.assertIs(ipopo.get_instance_error(COMPONENT_NAME), error)
                self.assertEqual(events, expected)
                del events[:]

        # Like after a failed validation, nothing moves without a retry
        registration.unregister()
        self.assertEqual(state(), StoredInstance.ERRONEOUS)

        ipopo.kill(COMPONENT_NAME)
        self.assertFalse(stored.set_erroneous(error))


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
