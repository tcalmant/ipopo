#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the component requirements behavior

:author: Thomas Calmant
"""

import contextlib
import threading
import time
import unittest
from unittest import mock

from pelix.constants import SERVICE_RANKING, BundleException
from pelix.framework import Bundle, FrameworkFactory
from pelix.internals.events import ServiceEvent
from pelix.internals.registry import ServiceRegistration
from pelix.ipopo import constants
from pelix.ipopo.constants import IPopoEvent
from pelix.ipopo.decorators import (
    Bind,
    ComponentFactory,
    Property,
    Requires,
    RequiresBest,
    RequiresBroadcast,
    RequiresCondition,
    RequiresMap,
    RequiresVarFilter,
    Temporal,
    Unbind,
)
from pelix.ipopo.instance import StoredInstance
from pelix.services.condition import CONDITION_ID, INSTANCE, SERVICE_CONDITION
from tests import log_off, log_on
from tests.interfaces import IEchoService
from tests.ipopo import install_bundle, install_ipopo

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

NAME_A = "componentA"
NAME_B = "componentB"
NAME_C = "componentC"

# ------------------------------------------------------------------------------


class RequirementTest(unittest.TestCase):
    """
    Tests the component requirements behavior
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

    def testCycleInner(self):
        """
        Tests if the component is bound, validated then invalidated.
        The component unbind call must come after it has been killed
        """
        module = install_bundle(self.framework)

        # Instantiate A (validated)
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoA.states,
            f"Invalid component states: {compoA.states}",
        )
        compoA.reset()

        # Instantiate B (bound then validated)
        compoB = self.ipopo.instantiate(module.FACTORY_B, NAME_B)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.BOUND, IPopoEvent.VALIDATED],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )
        compoB.reset()

        # Invalidate B
        self.ipopo.invalidate(NAME_B)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoB.states, f"Invalid component states: {compoB.states}"
        )
        compoB.reset()

        # Uninstantiate B
        self.ipopo.kill(NAME_B)
        self.assertEqual([IPopoEvent.UNBOUND], compoB.states, f"Invalid component states: {compoB.states}")

        # Uninstantiate A
        self.ipopo.kill(NAME_A)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoA.states, f"Invalid component states: {compoA.states}"
        )

    def testCycleOuterEnd(self):
        """
        Tests if the required service is correctly unbound after the component
        invalidation
        """
        module = install_bundle(self.framework)

        # Instantiate A (validated)
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoA.states,
            f"Invalid component states: {compoA.states}",
        )
        compoA.reset()

        # Instantiate B (bound then validated)
        compoB = self.ipopo.instantiate(module.FACTORY_B, NAME_B)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.BOUND, IPopoEvent.VALIDATED],
            compoB.states,
            f"Invalid component states: {compoA.states}",
        )
        compoB.reset()

        # Uninstantiate A
        self.ipopo.kill(NAME_A)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoA.states, f"Invalid component states: {compoA.states}"
        )

        self.assertEqual(
            [IPopoEvent.INVALIDATED, IPopoEvent.UNBOUND],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )
        compoB.reset()

        # Uninstantiate B
        self.ipopo.kill(NAME_B)
        self.assertEqual([], compoB.states, f"Invalid component states: {compoA.states}")

    def testCycleOuterStart(self):
        """
        Tests if the required service is correctly bound after the component
        instantiation
        """
        module = install_bundle(self.framework)

        # Instantiate B (no requirement present)
        compoB = self.ipopo.instantiate(module.FACTORY_B, NAME_B)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED], compoB.states, f"Invalid component states: {compoB.states}"
        )
        compoB.reset()

        # Instantiate A (validated)
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoA.states,
            f"Invalid component states: {compoA.states}",
        )
        compoA.reset()

        # B must have been validated
        self.assertEqual(
            [IPopoEvent.BOUND, IPopoEvent.VALIDATED],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )
        compoB.reset()

        # Invalidate B
        self.ipopo.invalidate(NAME_B)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoB.states, f"Invalid component states: {compoB.states}"
        )
        compoB.reset()

        # Uninstantiate B
        self.ipopo.kill(NAME_B)
        self.assertEqual([IPopoEvent.UNBOUND], compoB.states, f"Invalid component states: {compoB.states}")

        # Uninstantiate A
        self.ipopo.kill(NAME_A)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoA.states, f"Invalid component states: {compoA.states}"
        )

    def testConfiguredInstance(self):
        """
        Tests if the filter can be overridden by instance properties
        """
        module = install_bundle(self.framework)

        # The module filter
        properties_b = {constants.IPOPO_REQUIRES_FILTERS: {"service": f"({module.PROP_USABLE}=True)"}}

        # Instantiate A (validated)
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)

        # Set A unusable
        compoA.change(False)

        # Instantiate B (must not be bound)
        compoB = self.ipopo.instantiate(module.FACTORY_B, NAME_B, properties_b)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED], compoB.states, f"Invalid component states: {compoB.states}"
        )
        compoB.reset()

        # Set A usable
        compoA.change(True)

        # B must be bound and validated
        self.assertEqual(
            [IPopoEvent.BOUND, IPopoEvent.VALIDATED],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )
        compoB.reset()

        # Set A unusable (again)
        compoA.change(False)

        # B must have been invalidated
        self.assertEqual(
            [IPopoEvent.INVALIDATED, IPopoEvent.UNBOUND],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )

    def testAggregateDependency(self):
        """
        Tests a component that aggregates dependencies
        """
        # Install the test bundle
        module = install_bundle(self.framework)

        # Instantiate C (no requirement present, but they are optional)
        compoC = self.ipopo.instantiate(module.FACTORY_C, NAME_C)
        self.assertIsNone(compoC.services, "Aggregate dependency without value must be None")
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoC.states,
            f"Invalid component states: {compoC.states}",
        )
        compoC.reset()

        # Register a first service
        context = self.framework.get_bundle_context()
        reg = context.register_service(IEchoService, self, None)

        # The dependency must be injected
        self.assertIn(self, compoC.services, "Service not injected")
        self.assertEqual([IPopoEvent.BOUND], compoC.states, f"Invalid component states: {compoC.states}")
        compoC.reset()

        # Instantiate A
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)

        # The dependency must be injected
        self.assertIn(self, compoC.services, "Service illegally removed")
        self.assertIn(compoA, compoC.services, "Service not injected")
        self.assertEqual([IPopoEvent.BOUND], compoC.states, f"Invalid component states: {compoC.states}")
        compoC.reset()

        # Delete A
        self.ipopo.kill(NAME_A)

        # The dependency must have been removed
        self.assertNotIn(compoA, compoC.services, "Service not removed")
        self.assertIn(self, compoC.services, "Service illegally removed")
        self.assertEqual([IPopoEvent.UNBOUND], compoC.states, f"Invalid component states: {compoC.states}")
        compoC.reset()

        # Instantiate A
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)
        self.assertIn(self, compoC.services, "Service illegally removed")
        self.assertIn(compoA, compoC.services, "Service not injected")
        self.assertEqual([IPopoEvent.BOUND], compoC.states, f"Invalid component states: {compoC.states}")
        compoC.reset()

        # Unregister the first service
        reg.unregister()

        # The dependency must have been removed
        self.assertNotIn(self, compoC.services, "Service not removed")
        self.assertIn(compoA, compoC.services, "Service illegally removed")
        self.assertEqual([IPopoEvent.UNBOUND], compoC.states, f"Invalid component states: {compoC.states}")
        compoC.reset()

        # Delete A
        self.ipopo.kill(NAME_A)

        # The dependency must have been removed
        self.assertIsNone(compoC.services, "Aggregate dependency without value must be None")
        self.assertEqual([IPopoEvent.UNBOUND], compoC.states, f"Invalid component states: {compoC.states}")
        compoC.reset()

        # Delete C
        self.ipopo.kill(NAME_C)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoC.states, f"Invalid component states: {compoC.states}"
        )

    def testAggregateDependencyLate(self):
        """
        Tests a component that aggregates dependencies, with one dependency
        already present before its instantiation
        """
        # Install the test bundle
        module = install_bundle(self.framework)

        # Register a first service
        context = self.framework.get_bundle_context()
        context.register_service(IEchoService, self, None)

        # Instantiate C (no requirement present, but they are optional)
        compoC = self.ipopo.instantiate(module.FACTORY_C, NAME_C)
        self.assertIn(self, compoC.services, "Existing service not injected")
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.BOUND, IPopoEvent.VALIDATED],
            compoC.states,
            f"Invalid component states: {compoC.states}",
        )

    def testCallbackRaiser(self):
        """
        Tests exception handling during a callback
        """
        module = install_bundle(self.framework)

        # Instantiate B (no requirement present)
        compoB = self.ipopo.instantiate(module.FACTORY_B, NAME_B)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED], compoB.states, f"Invalid component states: {compoB.states}"
        )
        compoB.reset()

        # Set B in raiser mode
        compoB.raiser = True

        # Instantiate A (validated)
        log_off()
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)
        log_on()

        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoA.states,
            f"Invalid component states: {compoA.states}",
        )
        compoA.reset()

        # B must have been validated
        self.assertEqual(
            [IPopoEvent.BOUND, IPopoEvent.VALIDATED],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )
        compoB.reset()

        # Uninstantiate A
        log_off()
        self.ipopo.kill(NAME_A)
        log_on()

        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoA.states, f"Invalid component states: {compoA.states}"
        )

        # Uninstantiate B
        self.assertEqual(
            [IPopoEvent.INVALIDATED, IPopoEvent.UNBOUND],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )

    def testCallbackInstantiateStopper(self):
        """
        Tests exception handling during a callback
        """
        module = install_bundle(self.framework)

        # Instantiate B (no requirement present)
        compoB = self.ipopo.instantiate(module.FACTORY_B, NAME_B)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED], compoB.states, f"Invalid component states: {compoB.states}"
        )
        compoB.reset()

        # Set B in raiser mode
        compoB.fw_raiser = True
        compoB.fw_raiser_stop = False

        # Instantiate A (validated)
        log_off()
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)
        log_on()

        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoA.states,
            f"Invalid component states: {compoA.states}",
        )
        compoA.reset()

        # B must have failed to start
        self.assertEqual(
            [IPopoEvent.BOUND, IPopoEvent.UNBOUND],
            compoB.states,
            f"Invalid component states: {compoB.states}",
        )
        compoB.reset()

        # Framework must still be active
        self.assertEqual(self.framework.get_state(), Bundle.ACTIVE, "Framework has stopped")

        # B must have been automatically killed
        instances = [info[0] for info in self.ipopo.get_instances()]
        self.assertIn(NAME_A, instances, "Component A should still be there")
        self.assertNotIn(NAME_B, instances, "Component B still in instances")

        # Kill A
        self.ipopo.kill(NAME_A)

        # Instantiate B (no requirement present)
        compoB = self.ipopo.instantiate(module.FACTORY_B, NAME_B)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED], compoB.states, f"Invalid component states: {compoB.states}"
        )
        compoB.reset()

        # Set B in raiser mode
        compoB.fw_raiser = True
        compoB.fw_raiser_stop = True

        # Instantiate A (validated)
        log_off()
        compoA = self.ipopo.instantiate(module.FACTORY_A, NAME_A)
        log_on()

        # Framework must have stopped now
        self.assertEqual(self.framework.get_state(), Bundle.RESOLVED, "Framework hasn't stopped")

    def testRequiresMap(self):
        """
        Tests the behavior of RequiresMap
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()

        # Instantiate "map" component
        compo = self.ipopo.instantiate(module.FACTORY_MAP, "map.component")
        self.assertListEqual([IPopoEvent.INSTANTIATED], compo.states, "Component not instantiated...")
        compo.reset()

        # Add a service, with no property
        svc1 = object()
        reg1 = context.register_service(module.MAP_SPEC_TEST, svc1, {})

        # Check insertion in dictionaries accepting None
        self.assertDictEqual({}, compo.single, "Injected in single")
        self.assertDictEqual({}, compo.multiple, "Injected in multiple")
        self.assertDictEqual({None: svc1}, compo.single_none, "Not injected in single_none")
        self.assertDictEqual({None: [svc1]}, compo.multiple_none, "Not injected in multiple_none")

        # Check state
        self.assertListEqual([], compo.states, "Component validated...")
        compo.reset()

        # Add a service, with property for "single"
        svc2 = object()
        value2 = 42
        reg2 = context.register_service(module.MAP_SPEC_TEST, svc2, {"single.key": value2})

        # Check state
        self.assertListEqual([IPopoEvent.VALIDATED], compo.states, "Component not validated...")
        compo.reset()

        # Check insertion in dictionaries "single"
        self.assertDictEqual({value2: svc2}, compo.single, "Not injected in single")
        self.assertDictEqual({}, compo.multiple, "Injected in multiple")
        self.assertDictEqual({None: svc1, value2: svc2}, compo.single_none, "Not injected in single_none")
        self.assertDictEqual({None: [svc1, svc2]}, compo.multiple_none, "Not injected in multiple_none")

        # Update the service to be injected in both single and multiple
        value2b = "some test value"
        reg2.set_properties({"single.key": value2, "other.key": value2b})

        # Check insertion in both dictionaries
        self.assertDictEqual({value2: svc2}, compo.single, "Not injected in single")
        self.assertDictEqual({value2b: [svc2]}, compo.multiple, "Not injected in multiple")
        self.assertDictEqual({None: svc1, value2: svc2}, compo.single_none, "Not injected in single_none")
        self.assertDictEqual(
            {None: [svc1], value2b: [svc2]}, compo.multiple_none, "Not injected in multiple_none"
        )

        # Remove the "other key"
        reg2.set_properties({"other.key": None})

        # Check removal in dictionaries "multiple"
        self.assertDictEqual({value2: svc2}, compo.single, "Not injected in single")
        self.assertDictEqual({}, compo.multiple, "Injected in multiple")
        self.assertDictEqual({None: svc1, value2: svc2}, compo.single_none, "Not injected in single_none")
        self.assertDictEqual({None: [svc1, svc2]}, compo.multiple_none, "Injected in multiple_none")

        # Remove the "single key"
        reg2.set_properties({"single.key": None})

        # Check state
        self.assertListEqual([IPopoEvent.INVALIDATED], compo.states, "Component not invalidated...")
        compo.reset()

        self.assertDictEqual({}, compo.single, "Injected in single")
        self.assertDictEqual({}, compo.multiple, "Injected in multiple")
        self.assertDictEqual({None: svc1}, compo.single_none, "Replacement in single_none")
        self.assertDictEqual({None: [svc1, svc2]}, compo.multiple_none, "Not injected in multiple_none")

        # Unregister service
        reg2.unregister()

        self.assertDictEqual({}, compo.single, "Injected in single")
        self.assertDictEqual({}, compo.multiple, "Injected in multiple")
        self.assertDictEqual({None: svc1}, compo.single_none, "Not injected in single_none")
        self.assertDictEqual({None: [svc1]}, compo.multiple_none, "Not injected in multiple_none")

        # Update service 1 properties
        value1 = ("why", "not", "use", "tuple")
        reg1.set_properties({"single.key": value1})

        # Check state
        self.assertListEqual([IPopoEvent.VALIDATED], compo.states, "Component not validated...")
        compo.reset()

        self.assertDictEqual({value1: svc1}, compo.single, "Not injected in single")
        self.assertDictEqual({}, compo.multiple, "Injected in multiple")
        self.assertDictEqual({value1: svc1}, compo.single_none, "Not injected in single_none")
        self.assertDictEqual({None: [svc1]}, compo.multiple_none, "Injected in multiple_none")

        # Remove components
        reg1.unregister()

        # Check state
        self.assertListEqual([IPopoEvent.INVALIDATED], compo.states, "Component not invalidated...")
        compo.reset()

    def testRequiresMapAllowNoneArrivalKeyCollision(self):
        """
        Regression test: SimpleDependency.on_service_arrival must reject a
        service whose key is already in use, even when allow_none=True.

        (Operator-precedence bug: "A and B or C" instead of "A and (B or C)"
        made the dedup check a no-op whenever allow_none was True.)
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()

        compo = self.ipopo.instantiate(module.FACTORY_MAP, "map.component")
        compo.reset()

        # First service takes the "single.key" == 10 slot in single_none
        # (allow_none=True, aggregate=False)
        svc_a = object()
        reg_a = context.register_service(module.MAP_SPEC_TEST, svc_a, {"single.key": 10})
        self.assertDictEqual({10: svc_a}, compo.single_none, "First service not injected in single_none")

        # A second service sharing the same key must be rejected instead of
        # silently overwriting the first one
        svc_b = object()
        reg_b = context.register_service(module.MAP_SPEC_TEST, svc_b, {"single.key": 10})
        self.assertDictEqual(
            {10: svc_a},
            compo.single_none,
            "Second service silently overwrote the first (allow_none precedence bug)",
        )

        reg_a.unregister()
        reg_b.unregister()

    def testRequiresMapAllowNoneModifyKeyCollision(self):
        """
        Regression test: SimpleDependency.on_service_modify must reject a
        property update that collides with an already-used key, even when
        allow_none=True.

        (Operator-precedence bug: "A or B and C" instead of "(A or B) and C"
        made the dedup check a no-op whenever the new value was not None.)
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()

        compo = self.ipopo.instantiate(module.FACTORY_MAP, "map.component")
        compo.reset()

        svc_a = object()
        reg_a = context.register_service(module.MAP_SPEC_TEST, svc_a, {"single.key": 1})
        svc_b = object()
        reg_b = context.register_service(module.MAP_SPEC_TEST, svc_b, {"single.key": 2})
        self.assertDictEqual({1: svc_a, 2: svc_b}, compo.single_none, "Services not injected correctly")

        # Move svc_b's key onto svc_a's: the collision must be rejected, i.e.
        # svc_b must be considered gone instead of silently overwriting
        # svc_a's slot
        reg_b.set_properties({"single.key": 1})
        self.assertDictEqual(
            {1: svc_a},
            compo.single_none,
            "Modified service silently overwrote the collision slot (allow_none precedence bug)",
        )

        reg_a.unregister()

    def test_immediate_rebind(self):
        """
        Tests the immediate_rebind flag of @Requires
        """
        module = install_bundle(self.framework)
        context = self.framework.get_bundle_context()

        # Instantiate the consumer
        consumer = self.ipopo.instantiate(module.FACTORY_IMMEDIATE, NAME_A)
        self.assertListEqual(
            [IPopoEvent.INSTANTIATED],
            consumer.states,
            f"Invalid component states: {consumer.states}",
        )
        consumer.reset()

        # Instantiate a service
        svc1 = object()
        reg1 = context.register_service(IEchoService, svc1, {})

        # The consumer must have been validated
        self.assertListEqual(
            [IPopoEvent.BOUND, IPopoEvent.VALIDATED],
            consumer.states,
            f"Invalid component states: {consumer.states}",
        )
        self.assertIs(consumer.service, svc1, "Wrong service injected")
        consumer.reset()

        # Register a second service
        svc2 = object()
        reg2 = context.register_service(IEchoService, svc2, {})

        # No modification for the consumer
        self.assertListEqual([], consumer.states, f"Invalid component states: {consumer.states}")
        self.assertIs(consumer.service, svc1, "Wrong service injected")
        consumer.reset()

        # Unregister service 1
        reg1.unregister()

        # Component must not have been invalidated, and the second service must
        # have been injected
        self.assertListEqual(
            [IPopoEvent.UNBOUND, IPopoEvent.BOUND],
            consumer.states,
            f"Invalid component states: {consumer.states}",
        )
        self.assertIs(consumer.service, svc2, "Wrong service injected")
        consumer.reset()

        # Unregister service 2
        reg2.unregister()

        # Component must have been invalidated
        self.assertListEqual(
            [IPopoEvent.INVALIDATED, IPopoEvent.UNBOUND],
            consumer.states,
            f"Invalid component states: {consumer.states}",
        )
        self.assertIsNone(consumer.service, "Service still injected")
        consumer.reset()

    def testInheritedRequires(self):
        """
        Tests that @Requires declared on parent classes (factory or not)
        are injected in the child factories (issue #99)
        """
        context = self.framework.get_bundle_context()

        class GrandParent:
            """Not a factory: only declares a requirement"""

            def __init__(self):
                self.tutu = None
                self.toto = None
                self.titi = None

        Requires("tutu", "spec.baz")(GrandParent)

        @ComponentFactory("inherit.parent")
        @Requires("toto", "spec.foo")
        class Parent(GrandParent):
            pass

        @ComponentFactory("inherit.child")
        @Requires("titi", "spec.bar")
        class Child(Parent):
            pass

        for spec in ("baz", "foo", "bar"):
            context.register_service(f"spec.{spec}", spec, {})

        self.ipopo.register_factory(context, Parent)
        self.ipopo.register_factory(context, Child)

        for factory, expected in (
            ("inherit.parent", {"tutu": "baz", "toto": "foo", "titi": None}),
            ("inherit.child", {"tutu": "baz", "toto": "foo", "titi": "bar"}),
        ):
            with self.subTest(factory=factory):
                instance = self.ipopo.instantiate(factory, f"{factory}.instance")
                for field, value in expected.items():
                    self.assertEqual(value, getattr(instance, field), field)

    def testRequiresCondition(self):
        """
        Tests that a component is valid only while its condition is registered
        """

        @ComponentFactory("condition-test-factory")
        @RequiresCondition("_cond", "test.ready")
        class Consumer:
            pass

        context = self.framework.get_bundle_context()
        self.ipopo.register_factory(context, Consumer)
        self.ipopo.instantiate("condition-test-factory", "condition-test")
        self.assertEqual(self.ipopo.get_instance_details("condition-test")["state"], StoredInstance.INVALID)

        # The "true" condition of the framework is not the awaited one
        self.assertIsNotNone(context.get_service_reference(SERVICE_CONDITION, f"({CONDITION_ID}=true)"))

        reg = context.register_service(SERVICE_CONDITION, INSTANCE, {CONDITION_ID: ["other", "test.ready"]})
        self.assertEqual(self.ipopo.get_instance_details("condition-test")["state"], StoredInstance.VALID)

        reg.unregister()
        self.assertEqual(self.ipopo.get_instance_details("condition-test")["state"], StoredInstance.INVALID)

    def testRequiresConditionInvalid(self):
        """
        Tests the arguments checks of RequiresCondition
        """
        for args, error in (
            (("_f", ""), ValueError),
            (("_f", 42), TypeError),
            (("", "id"), ValueError),
        ):
            with self.subTest(args=args), self.assertRaises(error):
                RequiresCondition(*args)  # type: ignore

    def testLateServiceEvent(self):
        """
        Tests the service events handled after the component has been killed,
        or after the service has been unregistered: they are ignored without
        error logs
        """
        context = self.framework.get_bundle_context()
        spec = "test.late"
        original = StoredInstance.check_event
        original_init = ServiceRegistration.__init__
        registrations: list[ServiceRegistration] = []

        def init(registration, *args, **kwargs):
            # The registration is needed before register_service() returns
            registrations.append(registration)
            original_init(registration, *args, **kwargs)

        for idx, requirement in enumerate(
            (
                Requires("_svc", spec, optional=True),
                Requires("_svc", spec, aggregate=True, optional=True),
                RequiresBest("_svc", spec, optional=True),
                RequiresMap("_svc", spec, "key", optional=True),
                RequiresMap("_svc", spec, "key", aggregate=True, optional=True),
                RequiresBroadcast("_svc", spec),
            )
        ):

            @ComponentFactory(f"late-event-{idx}")
            @requirement
            class Consumer:
                pass

            self.ipopo.register_factory(context, Consumer)
            for change in ("kill", "unregister"):
                with self.subTest(requirement=type(requirement).__name__, idx=idx, change=change):
                    name = f"late-{idx}-{change}"
                    self.ipopo.instantiate(f"late-event-{idx}", name)
                    armed = [True]
                    killer = threading.Thread(target=self.ipopo.kill, args=(name,))
                    registrations.clear()

                    def check_event(instance, event, armed=armed, change=change, killer=killer):
                        # Changes the component or the service once the event is accepted
                        result = original(instance, event)
                        if armed and result and event.get_kind() == ServiceEvent.REGISTERED:
                            armed.clear()
                            if change == "kill":
                                # Waits for the kill, unless the component lock is held
                                killer.start()
                                killer.join(0.2)
                            else:
                                registrations[0].unregister()
                        return result

                    try:
                        with (
                            mock.patch.object(StoredInstance, "check_event", check_event),
                            mock.patch.object(ServiceRegistration, "__init__", init),
                            self.assertNoLogs(level="ERROR"),
                        ):
                            context.register_service(spec, object(), {"key": 1})

                        if change == "kill":
                            killer.join(5)
                            self.assertFalse(self.ipopo.is_registered_instance(name))
                        else:
                            self.assertEqual(
                                self.ipopo.get_instance_details(name)["dependencies"]["_svc"]["bindings"], []
                            )
                    finally:
                        # Leave nothing to the next sub-tests, even after a failure
                        if killer.ident is not None:
                            killer.join(5)
                        for registration in registrations:
                            with contextlib.suppress(BundleException):
                                registration.unregister()
                        if self.ipopo.is_registered_instance(name):
                            self.ipopo.kill(name)

        # Better-ranked service gone before it replaces the bound one: the bound one stays
        @ComponentFactory("late-event-best")
        @RequiresBest("_svc", spec)
        class BestConsumer:
            pass

        self.ipopo.register_factory(context, BestConsumer)
        low_svc = object()
        low = context.register_service(spec, low_svc, {})
        try:
            consumer = self.ipopo.instantiate("late-event-best", "late-best")
            armed = [True]
            registrations.clear()

            def check_best(instance, event):
                result = original(instance, event)
                if armed and result and event.get_kind() == ServiceEvent.REGISTERED:
                    armed.clear()
                    registrations[0].unregister()
                return result

            with (
                mock.patch.object(StoredInstance, "check_event", check_best),
                mock.patch.object(ServiceRegistration, "__init__", init),
                self.assertNoLogs(level="ERROR"),
            ):
                context.register_service(spec, object(), {SERVICE_RANKING: 10})

            self.assertIs(consumer._svc, low_svc)
            details = self.ipopo.get_instance_details("late-best")
            self.assertEqual(details["dependencies"]["_svc"]["bindings"], [low.get_reference()])
            self.assertEqual(details["state"], StoredInstance.VALID)
        finally:
            low.unregister()

    def testInjectionBundleException(self):
        """
        Tests a component refusing the injection of a service, found by an
        event or by a scan of the registry: the error is logged once and the
        handler forgets the service, as the component never received it
        """
        context = self.framework.get_bundle_context()
        spec = "test.inject.error"
        # Provided by another bundle: the framework ignores the services a bundle uses from itself
        provider_bundle = context.install_bundle("tests.framework.simple_bundle")
        provider_bundle.start()
        provider = provider_bundle.get_bundle_context()
        for idx, requirement in enumerate(
            (
                Requires("_svc", spec),
                Requires("_svc", spec, aggregate=True),
                RequiresBest("_svc", spec),
                RequiresMap("_svc", spec, "key"),
                RequiresMap("_svc", spec, "key", aggregate=True),
                RequiresBroadcast("_svc", spec, optional=False),
                RequiresVarFilter("_svc", spec, spec_filter="(key=*)"),
                RequiresVarFilter("_svc", spec, aggregate=True, spec_filter="(key=*)"),
                Temporal("_svc", spec),
            )
        ):

            @ComponentFactory(f"inject-error-{idx}")
            @requirement
            @Property("_key", "key", 1)
            class Consumer:
                armed = False

                def __init__(self):
                    self.calls = []

                def __setattr__(self, name, value):
                    # The requirement decorator replaces a property: fail in __setattr__.
                    # RequiresMap injects an empty dictionary at start, and the field
                    # is reset after @Unbind (the Temporal proxy is kept): only fail
                    # injections
                    if name == "_svc" and value and self.armed and not self.__dict__.pop("unbound", False):
                        raise BundleException("injection failure")
                    super().__setattr__(name, value)

                @Bind
                def bind(self, svc, ref):
                    self.calls.append(("bind", ref))

                @Unbind
                def unbind(self, svc, ref):
                    self.calls.append(("unbind", ref))
                    self.unbound = True

            self.ipopo.register_factory(context, Consumer)
            paths = ["event", "scan"]
            if isinstance(requirement, RequiresMap):
                paths.append("modify")
            elif isinstance(requirement, Temporal):
                paths.append("grace")

            for path in paths:
                with self.subTest(requirement=type(requirement).__name__, idx=idx, path=path):
                    name = f"inject-error-{idx}-{path}"
                    registrations: list[ServiceRegistration] = []
                    services = [object(), object()]
                    try:
                        if path == "modify":
                            # Bound under a key, then refused under the new one
                            consumer = self.ipopo.instantiate(f"inject-error-{idx}", name)
                            registrations.append(provider.register_service(spec, services[0], {"key": 1}))
                            Consumer.armed = True
                            with self.assertLogs(level="ERROR") as logs:
                                registrations[0].set_properties({"key": 2})
                        elif path == "grace":
                            # Refused during the grace period of a previous service, which it ends
                            consumer = self.ipopo.instantiate(f"inject-error-{idx}", name)
                            previous = provider.register_service(spec, object(), {"key": 1})
                            previous_ref = previous.get_reference()
                            previous.unregister()
                            Consumer.armed = True
                            with self.assertLogs(level="ERROR") as logs:
                                registrations.append(provider.register_service(spec, object(), {"key": 1}))
                        else:
                            Consumer.armed = True
                            with self.assertLogs(level="ERROR") as logs:
                                if path == "event":
                                    consumer = self.ipopo.instantiate(f"inject-error-{idx}", name)
                                    registrations.append(
                                        provider.register_service(spec, object(), {"key": 1})
                                    )
                                else:
                                    registrations.append(
                                        provider.register_service(spec, object(), {"key": 1})
                                    )
                                    consumer = self.ipopo.instantiate(f"inject-error-{idx}", name)

                        self.assertEqual(
                            [str(record.exc_info[1]) for record in logs.records if record.exc_info],
                            ["injection failure"],
                        )
                        first = registrations[0].get_reference()
                        details = self.ipopo.get_instance_details(name)
                        if path == "modify":
                            # Still bound under its previous key, which the next service doesn't take
                            Consumer.armed = False
                            registrations.append(provider.register_service(spec, services[1], {"key": 2}))
                            second = registrations[1].get_reference()
                            expected = {1: services[0], 2: services[1]}
                            if requirement._requirement.aggregate:
                                expected = {key: [svc] for key, svc in expected.items()}
                            self.assertEqual(consumer._svc, expected)
                            self.assertEqual(consumer.calls, [("bind", first), ("bind", second)])
                            continue

                        # Forgotten and released by the handler, component left invalid
                        self.assertEqual(details["dependencies"]["_svc"]["bindings"], [])
                        self.assertEqual(details["state"], StoredInstance.INVALID)
                        self.assertEqual(first.get_using_bundles(), [])
                        if path == "grace":
                            self.assertEqual(
                                consumer.calls, [("bind", previous_ref), ("unbind", previous_ref)]
                            )
                            continue
                        self.assertEqual(consumer.calls, [])

                        # The next service is injected as usual, and only it is unbound
                        Consumer.armed = False
                        registrations.append(provider.register_service(spec, object(), {"key": 1}))
                        second = registrations[1].get_reference()
                        self.assertEqual(self.ipopo.get_instance_details(name)["state"], StoredInstance.VALID)
                        self.ipopo.kill(name)
                        self.assertEqual(consumer.calls, [("bind", second), ("unbind", second)])
                        self.assertEqual(first.get_using_bundles(), [])
                        self.assertEqual(second.get_using_bundles(), [])
                    finally:
                        Consumer.armed = False
                        for registration in registrations:
                            registration.unregister()
                        if self.ipopo.is_registered_instance(name):
                            self.ipopo.kill(name)

    def testUnbindingRefused(self):
        """
        Tests a component refusing the reset of its field after an unbind: the
        error is logged once and the service is released anyway
        """
        context = self.framework.get_bundle_context()
        spec = "test.unbind.error"
        # Provided by another bundle: the framework ignores the services a bundle uses from itself
        provider_bundle = context.install_bundle("tests.framework.simple_bundle")
        provider_bundle.start()
        provider = provider_bundle.get_bundle_context()
        for idx, requirement in enumerate(
            (
                Requires("_svc", spec),
                Requires("_svc", spec, aggregate=True),
                RequiresBest("_svc", spec),
                RequiresMap("_svc", spec, "key"),
                RequiresMap("_svc", spec, "key", aggregate=True),
                RequiresBroadcast("_svc", spec, optional=False),
                RequiresVarFilter("_svc", spec, spec_filter="(key=*)"),
                RequiresVarFilter("_svc", spec, aggregate=True, spec_filter="(key=*)"),
                Temporal("_svc", spec, timeout=0.1),
            )
        ):

            @ComponentFactory(f"unbind-error-{idx}")
            @requirement
            @Property("_key", "key", 1)
            class Consumer:
                refuse = False

                def __init__(self):
                    self.calls = []

                def __setattr__(self, name, value):
                    # The requirement decorator replaces a property: fail in __setattr__
                    if name == "_svc" and self.refuse:
                        raise BundleException("unbinding failure")
                    super().__setattr__(name, value)

                @Bind
                def bind(self, svc, ref):
                    self.calls.append(("bind", ref))

                @Unbind
                def unbind(self, svc, ref):
                    self.calls.append(("unbind", ref))

            self.ipopo.register_factory(context, Consumer)
            for path in ("departure", "kill"):
                with self.subTest(requirement=type(requirement).__name__, idx=idx, path=path):
                    name = f"unbind-error-{idx}-{path}"
                    registrations: list[ServiceRegistration] = []
                    try:
                        consumer = self.ipopo.instantiate(f"unbind-error-{idx}", name)
                        registrations.append(provider.register_service(spec, object(), {"key": 1}))
                        first = registrations[0].get_reference()
                        Consumer.refuse = True
                        with self.assertLogs(level="ERROR") as logs:
                            if path == "kill":
                                self.ipopo.kill(name)
                            else:
                                registrations.pop().unregister()
                                # Temporal unbinds once its grace period is over
                                deadline = time.time() + 5
                                while len(consumer.calls) < 2 and time.time() < deadline:
                                    time.sleep(0.01)

                        self.assertEqual(
                            [str(record.exc_info[1]) for record in logs.records if record.exc_info],
                            ["unbinding failure"],
                        )
                        self.assertEqual(consumer.calls, [("bind", first), ("unbind", first)])
                        self.assertEqual(first.get_using_bundles(), [])
                        if path == "kill":
                            self.assertFalse(self.ipopo.is_registered_instance(name))
                            continue

                        # Forgotten by the handler, component invalid until the next service
                        details = self.ipopo.get_instance_details(name)
                        self.assertEqual(details["dependencies"]["_svc"]["bindings"], [])
                        self.assertEqual(details["state"], StoredInstance.INVALID)
                        Consumer.refuse = False
                        registrations.append(provider.register_service(spec, object(), {"key": 1}))
                        second = registrations[0].get_reference()
                        self.assertEqual(self.ipopo.get_instance_details(name)["state"], StoredInstance.VALID)
                        self.assertEqual(consumer.calls[-1], ("bind", second))
                    finally:
                        Consumer.refuse = False
                        for registration in registrations:
                            registration.unregister()
                        if self.ipopo.is_registered_instance(name):
                            self.ipopo.kill(name)

    def testLateModifiedEvent(self):
        """
        Tests a MODIFIED event carrying a key older than the one the service is
        bound under: the service stays bound under its current key
        """
        context = self.framework.get_bundle_context()
        for idx, aggregate in enumerate((False, True)):
            with self.subTest(aggregate=aggregate):
                spec = f"test.late.modified.{idx}"

                @ComponentFactory(f"late-modified-{idx}")
                @RequiresMap("_svc", spec, "key", aggregate=aggregate)
                class Consumer:
                    pass

                self.ipopo.register_factory(context, Consumer)
                svc = object()
                reg = context.register_service(spec, svc, {"key": 1})
                try:
                    consumer = self.ipopo.instantiate(f"late-modified-{idx}", f"late-modified-{idx}")
                    reg.set_properties({"key": 2})
                    with self.assertNoLogs(level="ERROR"):
                        # Late copy of the event of the change above
                        self.framework._dispatcher.fire_service_event(
                            ServiceEvent(ServiceEvent.MODIFIED, reg.get_reference(), {"key": 1})
                        )
                    self.assertEqual(consumer._svc, {2: [svc] if aggregate else svc})
                finally:
                    if self.ipopo.is_registered_instance(f"late-modified-{idx}"):
                        self.ipopo.kill(f"late-modified-{idx}")
                    reg.unregister()


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
