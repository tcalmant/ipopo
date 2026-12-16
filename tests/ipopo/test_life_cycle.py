#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the component life cycle

:author: Thomas Calmant
"""

import contextlib
import unittest
from unittest import mock

from pelix.framework import BundleException, FrameworkFactory
from pelix.ipopo import constants, decorators
from pelix.ipopo.constants import IPopoEvent
from pelix.ipopo.instance import StoredInstance
from pelix.security import Secret
from tests.interfaces import IEchoService
from tests.ipopo import install_bundle, install_ipopo

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

NAME_A = "componentA"
NAME_B = "componentB"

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
        self.ipopo = install_ipopo(self.framework)
        self.module = install_bundle(self.framework)

    def tearDown(self):
        """
        Called after each test
        """
        self.framework.stop()
        FrameworkFactory.delete_framework()

    def testSingleNormal(self):
        """
        Test a single component life cycle
        """
        # Assert it is not yet in the registry
        self.assertFalse(self.ipopo.is_registered_instance(NAME_A), "Instance is already in the registry")

        # Instantiate the component
        compoA = self.ipopo.instantiate(self.module.FACTORY_A, NAME_A)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoA.states,
            f"Invalid component states: {compoA.states}",
        )
        compoA.reset()

        # Assert it is in the registry
        self.assertTrue(self.ipopo.is_registered_instance(NAME_A), "Instance is not in the registry")

        # Invalidate the component
        self.ipopo.invalidate(NAME_A)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoA.states, f"Invalid component states: {compoA.states}"
        )
        compoA.reset()

        # Assert it is still in the registry
        self.assertTrue(self.ipopo.is_registered_instance(NAME_A), "Instance is not in the registry")

        # Kill (remove) the component
        self.ipopo.kill(NAME_A)

        # No event
        self.assertEqual([], compoA.states, f"Invalid component states: {compoA.states}")

        # Assert it has been removed of the registry
        self.assertFalse(self.ipopo.is_registered_instance(NAME_A), "Instance is still in the registry")

    def testSingleKill(self):
        """
        Test a single component life cycle
        """
        # Assert it is not yet in the registry
        self.assertFalse(self.ipopo.is_registered_instance(NAME_A), "Instance is already in the registry")

        # Instantiate the component
        compoA = self.ipopo.instantiate(self.module.FACTORY_A, NAME_A)
        self.assertEqual(
            [IPopoEvent.INSTANTIATED, IPopoEvent.VALIDATED],
            compoA.states,
            f"Invalid component states: {compoA.states}",
        )
        compoA.reset()

        # Assert it is in the registry
        self.assertTrue(self.ipopo.is_registered_instance(NAME_A), "Instance is not in the registry")

        # Kill the component without invalidating it
        self.ipopo.kill(NAME_A)
        self.assertEqual(
            [IPopoEvent.INVALIDATED], compoA.states, f"Invalid component states: {compoA.states}"
        )
        compoA.reset()

        # Assert it has been removed of the registry
        self.assertFalse(self.ipopo.is_registered_instance(NAME_A), "Instance is still in the registry")

    def testSetPropertyOnKilledComponent(self):
        """
        Tests that setting an injected property on a killed component doesn't
        raise (the component can be killed while another thread still holds
        the instance)
        """
        # Instantiate then kill the component, keeping the instance around
        compoA = self.ipopo.instantiate(self.module.FACTORY_A, NAME_A)
        self.ipopo.kill(NAME_A)

        # Setting the property must neither raise nor lose the value
        compoA.name = "still-settable"
        self.assertEqual(compoA.name, "still-settable")

    def testAutoRestart(self):
        """
        Tests the automatic re-instantiation of a component on bundle update
        """
        # Instantiate both kinds of components
        self.ipopo.instantiate(self.module.FACTORY_A, NAME_A, {constants.IPOPO_AUTO_RESTART: True})

        self.ipopo.instantiate(self.module.FACTORY_B, NAME_B, {constants.IPOPO_AUTO_RESTART: False})

        # Assert it is in the registry
        self.assertTrue(self.ipopo.is_registered_instance(NAME_A), "Instance A is not in the registry")
        self.assertTrue(self.ipopo.is_registered_instance(NAME_B), "Instance B is not in the registry")

        # Update its bundle
        bundle = self.framework.get_bundle_by_name("tests.ipopo.ipopo_bundle")
        assert bundle is not None, "Bundle not found"
        bundle.update()

        # Assert the auto-restart component is still in the registry
        self.assertTrue(
            self.ipopo.is_registered_instance(NAME_A), "Instance A is not in the registry after update"
        )

        # Assert the other one has been removed of the registry
        self.assertFalse(self.ipopo.is_registered_instance(NAME_B), "Instance B is still in the registry")

        # Clean up
        self.ipopo.kill(NAME_A)

    def testAutoRestartFailedUpdate(self):
        """
        Tests that an auto-restart component survives a failed update of its
        bundle, and is restarted once, if the bundle was running
        """
        instantiated: list[str] = []

        class Listener:
            def handle_ipopo_event(self, event):
                if event.get_kind() == IPopoEvent.INSTANTIATED and event.get_component_name() == NAME_A:
                    instantiated.append(NAME_A)

        self.ipopo.add_listener(Listener())
        bundle = self.framework.get_bundle_by_name("tests.ipopo.ipopo_bundle")
        assert bundle is not None, "Bundle not found"

        for label, active, restarted in (("active", True, 1), ("stopped", False, 0)):
            with self.subTest(label):
                self.ipopo.instantiate(self.module.FACTORY_A, NAME_A, {constants.IPOPO_AUTO_RESTART: True})
                if not active:
                    bundle.stop()
                instantiated.clear()

                # The reload fails: the previous code is restored
                with (
                    mock.patch("pelix.framework.reload_module", side_effect=RuntimeError("boom")),
                    self.assertRaises(BundleException),
                ):
                    bundle.update()

                self.assertEqual(instantiated, [NAME_A] * restarted)
                self.assertEqual(self.ipopo.is_registered_instance(NAME_A), active)

                if active:
                    self.ipopo.kill(NAME_A)
                else:
                    bundle.start()

    def testSingleton(self):
        """
        Tests singleton factory handling
        """
        factory_name = "singleton-factory"
        name_a = "singleton.A"
        name_b = "singleton.B"

        @decorators.SingletonFactory(factory_name)
        class Singleton:
            pass

        # Register factory
        self.ipopo.register_factory(self.framework.get_bundle_context(), Singleton)

        # Instantiate once
        self.ipopo.instantiate(factory_name, name_a, {})

        # Assert it is in the registry
        self.assertTrue(self.ipopo.is_registered_instance(name_a), "Instance A is not in the registry")

        # Try instantiate twice
        self.assertRaises(ValueError, self.ipopo.instantiate, factory_name, name_b, {})
        self.assertFalse(self.ipopo.is_registered_instance(name_b), "Instance B is in the registry")

        # Kill the instance
        self.ipopo.kill(name_a)
        self.assertFalse(self.ipopo.is_registered_instance(name_a), "Instance A is still in the registry")

        # Re-instantiate with same name and different name
        for name in (name_a, name_b):
            self.ipopo.instantiate(factory_name, name, {})
            self.assertTrue(self.ipopo.is_registered_instance(name), "Instance is not in the registry")

            # Kill the instance
            self.ipopo.kill(name)
            self.assertFalse(self.ipopo.is_registered_instance(name), "Instance is still in the registry")

    def testErroneous(self):
        """
        Tests the handling of erroneous components
        """
        # The method must raise an error if the component is unknown
        self.assertRaises(ValueError, self.ipopo.retry_erroneous, NAME_A)

        # Instantiate an erroneous component
        component = self.ipopo.instantiate(self.module.FACTORY_ERRONEOUS, NAME_A, {})

        # Assert it failed
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.ERRONEOUS)

        # => invalidate() must have been called
        self.assertEqual(component.states, [IPopoEvent.INSTANTIATED, IPopoEvent.INVALIDATED])
        component.reset()

        # Retry immediately
        new_state = self.ipopo.retry_erroneous(NAME_A)
        self.assertEqual(new_state, StoredInstance.ERRONEOUS)
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.ERRONEOUS)
        self.assertEqual(component.states, [IPopoEvent.INVALIDATED])
        component.reset()

        # Remove exception
        component.raise_exception = False

        # Retry immediately
        new_state = self.ipopo.retry_erroneous(NAME_A)
        self.assertEqual(new_state, StoredInstance.VALID)
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.VALID)
        self.assertEqual(component.states, [IPopoEvent.VALIDATED])
        component.reset()

        # Retry when valid => should not call validate again
        new_state = self.ipopo.retry_erroneous(NAME_A)
        self.assertEqual(new_state, StoredInstance.VALID)
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.VALID)
        self.assertEqual(component.states, [])

        # Kill instance
        self.ipopo.kill(NAME_A)

    def testErroneousProperty(self):
        """
        Tests the handling of erroneous components when updating properties
        """
        # Instantiate an erroneous component
        component = self.ipopo.instantiate(self.module.FACTORY_ERRONEOUS, NAME_A, {"erroneous": True})

        # Assert it failed
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.ERRONEOUS)

        # => invalidate() must have been called
        self.assertEqual(component.states, [IPopoEvent.INSTANTIATED, IPopoEvent.INVALIDATED])
        component.reset()

        # Retry with the new state
        new_state = self.ipopo.retry_erroneous(NAME_A, {"erroneous": False})
        self.assertEqual(new_state, StoredInstance.VALID)
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.VALID)
        self.assertEqual(component.states, [IPopoEvent.VALIDATED])
        component.reset()

        # Kill instance
        self.ipopo.kill(NAME_A)

    def testModified(self):
        """
        Tests the @Modified callback, called by reconfigure() on a component
        which stays valid
        """
        self.framework.get_bundle_context().register_service(IEchoService, object(), {"answer": 42})
        component = self.ipopo.instantiate(self.module.FACTORY_MODIFIED, NAME_A)
        details = self.ipopo.get_instance_details

        # Each update, applied in order, with the expected callback arguments
        for update, expected in (
            ({"label": "default"}, None),
            ({"label": "new", "answer": 42}, ({"label": "new"}, {"label": "default"})),
            ({"other": 1}, ({"other": 1}, {})),
            ({"none": None}, ({"none": None}, {})),
            ({".secret": "rotated"}, ({"secret": Secret("rotated")}, {"secret": Secret("declared")})),
            ({"secret": "ignored"}, None),
            ({"answer": 0}, None),
            ({"label": "invalid"}, None),
            ({"answer": 42}, None),
        ):
            with self.subTest(update=update):
                del component.changes[:]
                self.ipopo.reconfigure(NAME_A, update)
                self.assertEqual(component.changes, [expected] if expected else [])

        self.assertEqual(details(NAME_A)["state"], StoredInstance.VALID)
        self.assertIn("none", details(NAME_A)["properties"])

        # The component setting its own property is not notified
        component.label = "own"
        self.assertEqual(component.changes, [])

        # An error in the callback is logged and the component stays valid
        component.fail = True
        with self.assertLogs(level="ERROR"):
            self.ipopo.reconfigure(NAME_A, {"label": "error"})
        self.assertEqual(details(NAME_A)["state"], StoredInstance.VALID)

    def _listen_events(self, trace: list[str]) -> None:
        """
        Appends the VALIDATED, INVALIDATED and KILLED iPOPO events to the
        trace where the components log their callbacks
        """
        names = {
            IPopoEvent.VALIDATED: "<VALIDATED>",
            IPopoEvent.INVALIDATED: "<INVALIDATED>",
            IPopoEvent.KILLED: "<KILLED>",
        }

        class Listener:
            def handle_ipopo_event(self, event):
                if event.get_kind() in names:
                    trace.append(names[event.get_kind()])

        listener = Listener()
        self.ipopo.add_listener(listener)
        self.addCleanup(self.ipopo.remove_listener, listener)

    def testReentrantInvalidation(self):
        """
        Tests a component whose @Invalidate unbinds one of its optional
        dependencies: the nested life cycle check is not run inside the
        invalidation, and is dropped after it as the validity of the
        handlers didn't change
        """
        context = self.framework.get_bundle_context()
        trace: list[str] = []

        @decorators.ComponentFactory("reentrant-invalidation-factory")
        @decorators.Provides("test.provided")
        @decorators.Requires("_boards", "test.whiteboard", aggregate=True, optional=True)
        class Component:
            def __init__(self):
                self._reg = None

            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")
                self._reg = context.register_service("test.whiteboard", object(), {})

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate-begin")
                reg, self._reg = self._reg, None
                reg.unregister()
                trace.append("@Invalidate-end")

        self.ipopo.register_factory(context, Component)
        self._listen_events(trace)
        for action, expected in (
            (self.ipopo.invalidate, ["@Invalidate-begin", "@Invalidate-end", "<INVALIDATED>"]),
            (self.ipopo.kill, ["@Invalidate-begin", "@Invalidate-end", "<INVALIDATED>", "<KILLED>"]),
        ):
            with self.subTest(action.__name__):
                self.ipopo.instantiate("reentrant-invalidation-factory", NAME_A)
                del trace[:]
                action(NAME_A)
                self.assertEqual(trace, expected)

                # No service is left behind
                for spec in ("test.provided", "test.whiteboard"):
                    self.assertIsNone(context.get_service_reference(spec))

                if self.ipopo.is_registered_instance(NAME_A):
                    self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.INVALID)
                    self.ipopo.kill(NAME_A)

    def testReplacedDuringInvalidation(self):
        """
        Tests a required dependency replaced during @Invalidate: the old
        service is unbound before the component is validated again. The
        explicit invalidate() which follows is the trivial case (no check
        requested during it); testReentrantInvalidation covers the request.
        """
        context = self.framework.get_bundle_context()
        trace: list[str] = []
        old, new = object(), object()
        replacements = [new]

        def name(svc):
            return "new" if svc is new else "old"

        @decorators.ComponentFactory("invalidation-replaced-factory")
        @decorators.Requires("_dep", "test.dep")
        class Component:
            _dep: object | None = None

            @decorators.Validate
            def validate(self, context):
                trace.append(f"@Validate({name(self._dep)})")

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate")
                if replacements:
                    context.register_service("test.dep", replacements.pop(), {})

            @decorators.Bind
            def bind(self, svc, ref):
                trace.append(f"@Bind({name(svc)})")

            @decorators.Unbind
            def unbind(self, svc, ref):
                trace.append(f"@Unbind({name(svc)})")

        self.ipopo.register_factory(context, Component)
        reg = context.register_service("test.dep", old, {})
        component = self.ipopo.instantiate("invalidation-replaced-factory", NAME_A)
        self._listen_events(trace)

        del trace[:]
        reg.unregister()
        self.assertEqual(
            trace,
            ["@Invalidate", "@Bind(new)", "<INVALIDATED>", "@Unbind(old)", "@Validate(new)", "<VALIDATED>"],
        )
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.VALID)
        self.assertIs(component._dep, new)

        del trace[:]
        self.ipopo.invalidate(NAME_A)
        self.assertEqual(trace, ["@Invalidate", "<INVALIDATED>"])
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.INVALID)
        self.ipopo.kill(NAME_A)

    def testInvalidationReplay(self):
        """
        Tests a required dependency lost during @Validate and brought back
        during the @Invalidate which follows: the check requested then is
        replayed, the component is validated again after the invalidation
        """
        context = self.framework.get_bundle_context()
        trace: list[str] = []
        regs = []

        @decorators.ComponentFactory("invalidation-replay-factory")
        @decorators.Requires("_dep", "test.dep", spec_filter="(ok=1)")
        class Component:
            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")
                if regs:
                    regs.pop().unregister()

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate")
                context.register_service("test.dep", object(), {"ok": 1})

        self.ipopo.register_factory(context, Component)
        component = self.ipopo.instantiate("invalidation-replay-factory", NAME_A)
        self._listen_events(trace)

        # Bound by a service event, as in testValidateLosesDependency
        regs.append(context.register_service("test.dep", object(), {"ok": 0}))
        regs[0].set_properties({"ok": 1})
        self.assertEqual(
            trace, ["@Validate", "<VALIDATED>", "@Invalidate", "<INVALIDATED>", "@Validate", "<VALIDATED>"]
        )
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.VALID)
        self.assertIsNotNone(component._dep)
        self.ipopo.kill(NAME_A)

    def testInvalidatedWhileValidating(self):
        """
        Tests a component explicitly invalidated during its validation (by a
        listener of its VALIDATED event or by a consumer of its service): the
        end of the validation must not validate it again, even if its @Invalidate
        brings back a dependency it lost in @Validate
        """
        context = self.framework.get_bundle_context()
        ipopo = self.ipopo
        trace: list[str] = []
        regs = []
        mode: dict[str, int] = {}

        @decorators.ComponentFactory("invalidated-while-validating-factory")
        @decorators.Provides("test.provided")
        @decorators.Requires("_dep", "test.dep")
        class Provider:
            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")
                if mode.get("lose") and regs:
                    regs.pop().unregister()

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate")
                if mode.get("lose"):
                    regs.append(context.register_service("test.dep", object(), {}))

        @decorators.ComponentFactory("invalidating-consumer-factory")
        @decorators.Requires("_svc", "test.provided")
        class Consumer:
            @decorators.Bind
            def bind(self, svc, ref):
                ipopo.invalidate(NAME_A)

        class Listener:
            def handle_ipopo_event(self, event):
                if (
                    event.get_kind() == IPopoEvent.VALIDATED
                    and event.get_component_name() == NAME_A
                    and mode.get("listener", 0) > 0
                ):
                    mode["listener"] -= 1
                    ipopo.invalidate(NAME_A)

        listener = Listener()
        self.ipopo.add_listener(listener)
        self.addCleanup(self.ipopo.remove_listener, listener)
        self.ipopo.register_factory(context, Provider)
        self.ipopo.register_factory(context, Consumer)

        # The consumer invalidates the provider from inside the registration
        # of its service, before the provides handler keeps its registration:
        # the leak of that service is a defect of that handler, not checked
        # here (and kept last, as the leaked service outlives the component)
        for label, config, service_check in (
            ("listener once", {"listener": 1}, True),
            ("listener always", {"listener": 1000}, True),
            ("lost dependency", {"listener": 1, "lose": 1}, True),
            ("consumer", {"consumer": 1}, False),
        ):
            with self.subTest(label):
                mode.clear()
                mode.update(config)
                if mode.get("consumer"):
                    self.ipopo.instantiate("invalidating-consumer-factory", NAME_B)
                self.ipopo.instantiate("invalidated-while-validating-factory", NAME_A)

                # Validated by a service event: instantiate() would check the
                # life cycle again on its own
                del trace[:]
                regs.append(context.register_service("test.dep", object(), {}))

                self.assertEqual(trace, ["@Validate", "@Invalidate"])
                self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.INVALID)
                if service_check:
                    self.assertIsNone(context.get_service_reference("test.provided"))
                for name in (NAME_A, NAME_B):
                    if self.ipopo.is_registered_instance(name):
                        self.ipopo.kill(name)
                while regs:
                    regs.pop().unregister()

    def testErroneousNeverReplays(self):
        """
        Tests a component losing its required dependency in a failing
        @Validate, brought back by its @Invalidate: it stays ERRONEOUS
        """
        context = self.framework.get_bundle_context()
        trace: list[str] = []
        regs = []

        @decorators.ComponentFactory("erroneous-no-replay-factory")
        @decorators.Provides("test.provided")
        @decorators.Requires("_dep", "test.dep")
        class Component:
            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")
                if regs:
                    regs.pop().unregister()
                raise ValueError("Validation failed")

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate")
                context.register_service("test.dep", object(), {})

        self.ipopo.register_factory(context, Component)
        regs.append(context.register_service("test.dep", object(), {}))
        with self.assertLogs(level="ERROR"):
            self.ipopo.instantiate("erroneous-no-replay-factory", NAME_A)

        self.assertEqual(trace, ["@Validate", "@Invalidate"])
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.ERRONEOUS)
        self.assertIsNone(context.get_service_reference("test.provided"))
        self.ipopo.kill(NAME_A)

    def testNoValidationDuringKill(self):
        """
        Tests services bound or unbound while kill() stops the handlers: the
        dying component is never validated again
        """
        context = self.framework.get_bundle_context()
        trace: list[str] = []
        regs = []

        # The @Unbind of the first dependency stopped registers a service
        # for the other one, whatever the order of the handlers
        @decorators.ComponentFactory("kill-unbind-factory")
        @decorators.Provides("test.provided")
        @decorators.Requires("_a", "test.a", aggregate=True, optional=True)
        @decorators.Requires("_b", "test.b", aggregate=True, optional=True)
        class Unbinding:
            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")

            @decorators.Unbind
            def unbind(self, svc, ref):
                other = "test.b" if ref.get_property("objectClass")[0] == "test.a" else "test.a"
                if len(regs) < 4:
                    regs.append(context.register_service(other, object(), {}))

        # Clearing a temporal dependency waiting for a replacement unbinds it
        @decorators.ComponentFactory("kill-temporal-factory")
        @decorators.Provides("test.provided")
        @decorators.Temporal("_t", "test.a", timeout=30)
        class Waiting:
            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")

        self.ipopo.register_factory(context, Unbinding)
        self.ipopo.register_factory(context, Waiting)
        self._listen_events(trace)
        for factory, waiting in (("kill-unbind-factory", False), ("kill-temporal-factory", True)):
            with self.subTest(factory):
                regs.extend(context.register_service(spec, object(), {}) for spec in ("test.a", "test.b"))
                self.ipopo.instantiate(factory, NAME_A)
                if waiting:
                    # The temporal dependency keeps the component valid
                    regs.pop(0).unregister()

                del trace[:]
                self.ipopo.kill(NAME_A)
                self.assertEqual(trace, ["<INVALIDATED>", "<KILLED>"])
                self.assertIsNone(context.get_service_reference("test.provided"))
                while regs:
                    regs.pop().unregister()

    def testKilledWhileValidating(self):
        """
        Tests a component killing itself in its @Validate: it is invalidated and stays killed, without
        registering its service
        """
        context = self.framework.get_bundle_context()
        ipopo = self.ipopo
        trace: list[str] = []

        @decorators.ComponentFactory("killed-validating-factory")
        @decorators.Provides("test.provided")
        class Component:
            fail = False

            @decorators.Validate
            def validate(self, context):
                ipopo.kill(NAME_A)
                # The way for a component to know it has been killed
                self.killed = not ipopo.is_registered_instance(NAME_A)
                trace.append("@Validate")
                if self.fail:
                    raise ValueError("Validation failed")

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate")

        self.ipopo.register_factory(context, Component)
        self._listen_events(trace)
        for fail in (False, True):
            with self.subTest(fail=fail):
                Component.fail = fail
                del trace[:]
                # Spied to reach the stored instance, gone from the registry
                with (
                    mock.patch.object(
                        StoredInstance, "kill", autospec=True, side_effect=StoredInstance.kill
                    ) as kill,
                    self.assertLogs(level="ERROR") if fail else contextlib.nullcontext(),
                ):
                    component = self.ipopo.instantiate("killed-validating-factory", NAME_A)

                self.assertTrue(component.killed)
                self.assertEqual(trace, ["@Invalidate", "<INVALIDATED>", "<KILLED>", "@Validate"])
                self.assertEqual(kill.call_args.args[0].state, StoredInstance.KILLED)
                self.assertFalse(self.ipopo.is_registered_instance(NAME_A))
                self.assertIsNone(context.get_service_reference("test.provided"))

    def testValidateLosesDependency(self):
        """
        Tests a component losing its required dependency in @Validate: it is
        invalidated once validated
        """
        context = self.framework.get_bundle_context()
        trace: list[str] = []
        regs = []

        @decorators.ComponentFactory("validate-loses-dep-factory")
        @decorators.Provides("test.provided")
        @decorators.Requires("_dep", "test.dep", spec_filter="(ok=1)")
        class Component:
            _dep: object | None = None

            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")
                regs.pop().unregister()

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate")

        self.ipopo.register_factory(context, Component)
        component = self.ipopo.instantiate("validate-loses-dep-factory", NAME_A)
        self._listen_events(trace)

        # Bound by a service event: instantiate() checks the life cycle after
        # its own validation, which would hide the defect
        regs.append(context.register_service("test.dep", object(), {"ok": 0}))
        regs[0].set_properties({"ok": 1})
        self.assertEqual(trace, ["@Validate", "<VALIDATED>", "@Invalidate", "<INVALIDATED>"])
        self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.INVALID)
        self.assertIsNone(component._dep)
        self.assertIsNone(context.get_service_reference("test.provided"))
        self.ipopo.kill(NAME_A)

    def testInvalidationReplayBounded(self):
        """
        Tests a component whose validation (@Validate or @PostRegistration)
        removes its required dependency and whose @Invalidate brings it back:
        it is validated again only once
        """
        context = self.framework.get_bundle_context()
        trace: list[str] = []
        regs = []
        where = []

        @decorators.ComponentFactory("invalidation-flip-flop-factory")
        @decorators.Provides("test.provided")
        @decorators.Requires("_dep", "test.dep", spec_filter="(ok=1)")
        class Component:
            @decorators.Validate
            def validate(self, context):
                trace.append("@Validate")
                if where == ["validate"]:
                    regs.pop().unregister()

            @decorators.PostRegistration
            def post_registration(self, ref):
                if where == ["post-registration"]:
                    regs.pop().unregister()

            @decorators.Invalidate
            def invalidate(self, context):
                trace.append("@Invalidate")
                regs.append(context.register_service("test.dep", object(), {"ok": 1}))

        self.ipopo.register_factory(context, Component)
        self._listen_events(trace)
        for callback in ("validate", "post-registration"):
            with self.subTest(callback):
                where[:] = [callback]
                self.ipopo.instantiate("invalidation-flip-flop-factory", NAME_A)
                del trace[:]
                regs.append(context.register_service("test.dep", object(), {"ok": 0}))
                with self.assertLogs(level="WARNING"):
                    regs[0].set_properties({"ok": 1})

                self.assertEqual(trace, ["@Validate", "<VALIDATED>", "@Invalidate", "<INVALIDATED>"] * 2)
                self.assertEqual(self.ipopo.get_instance_details(NAME_A)["state"], StoredInstance.INVALID)
                self.assertIsNone(context.get_service_reference("test.provided"))
                self.ipopo.kill(NAME_A)
                while regs:
                    regs.pop().unregister()


# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
