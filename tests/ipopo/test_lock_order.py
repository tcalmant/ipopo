#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests that the iPOPO service and the components take their internal locks in a
consistent order, and that a component validates only once its fields are injected.

:author: Thomas Calmant
"""

import sys
import threading
import time
import unittest
from unittest import mock

from pelix.framework import FrameworkFactory
from pelix.ipopo import decorators
from pelix.ipopo.constants import IPopoEvent, use_ipopo
from pelix.ipopo.instance import StoredInstance
from tests.ipopo import install_ipopo

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------

# Bound of the interleaving waits and of the final joins, in seconds
WAIT = 1
JOIN_TIMEOUT = 10

# Time a thread waits for a lock before reporting a lock order cycle, in seconds
CYCLE_TIMEOUT = 3


class LockOrderTest(unittest.TestCase):
    """
    instantiate() and unregister_factory() must not deadlock each other, nor a component and its
    dependency handlers
    """

    def setUp(self):
        self.deadlocked = False
        self.framework = FrameworkFactory.get_framework()
        self.framework.start()
        self.ipopo = install_ipopo(self.framework)
        self.context = self.framework.get_bundle_context()

    def tearDown(self):
        if self.deadlocked:
            # The blocked threads hold the iPOPO locks: stopping the framework would hang too
            return
        self.framework.stop()
        FrameworkFactory.delete_framework()

    def test_instantiate_vs_unregister_factory(self):
        """
        Thread A instantiates a component whose @Validate (run while the instances lock is held)
        instantiates another one; thread B unregisters a factory at the same time.
        Events force the interleaving, the joins are bounded so a regression fails instead of hanging.
        """
        a_validating = threading.Event()
        b_in_unregister = threading.Event()
        context = self.framework.get_bundle_context()

        @decorators.ComponentFactory("validating-factory")
        class Validating:
            @decorators.Validate
            def validate(self, ctx):
                a_validating.set()
                b_in_unregister.wait(WAIT)
                with use_ipopo(ctx) as ipopo:
                    ipopo.instantiate("plain-factory", "b")

        @decorators.ComponentFactory("plain-factory")
        class Plain:
            pass

        @decorators.ComponentFactory("other-factory")
        class Other:
            pass

        class Listener:
            def handle_ipopo_event(self, event):
                if event.get_kind() == IPopoEvent.UNREGISTERED and threading.current_thread().name == "B":
                    b_in_unregister.set()
                    a_validating.wait(WAIT)

        for cls in (Validating, Plain, Other):
            self.ipopo.register_factory(context, cls)
        self.ipopo.add_listener(Listener())

        thread_a = threading.Thread(
            name="A", target=self.ipopo.instantiate, args=("validating-factory", "a"), daemon=True
        )
        thread_b = threading.Thread(
            name="B", target=self.ipopo.unregister_factory, args=("other-factory",), daemon=True
        )
        thread_a.start()
        thread_b.start()
        thread_a.join(JOIN_TIMEOUT)
        thread_b.join(JOIN_TIMEOUT)
        self.deadlocked = thread_a.is_alive() or thread_b.is_alive()
        self.assertFalse(self.deadlocked, "deadlock between instantiate and unregister_factory")

    def _join(self, label, *threads):
        """
        Joins the threads with a bound: a deadlock fails the test instead of hanging it
        """
        deadline = time.monotonic() + JOIN_TIMEOUT
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        alive = any(thread.is_alive() for thread in threads)
        # Kept for tearDown() even if a later sub-test passes
        self.deadlocked |= alive
        self.assertFalse(alive, f"deadlock: {label}")

    def test_validate_after_injection(self):
        """
        Thread A registers the service required by a component and pauses in bind(), before the
        injection: its dependency handler already holds the service. Thread C then runs a
        check_lifecycle(), either through reconfigure() or through the arrival of the other
        required service. @Validate must not see an empty required field, whatever the kind of
        dependency handler.
        """
        for case, requires, two_deps in (
            ("reconfigure", decorators.Requires("_a", "reconfigure.a"), False),
            ("aggregate", decorators.Requires("_a", "aggregate.a", aggregate=True), False),
            ("map", decorators.RequiresMap("_a", "map.a", "key"), False),
            ("broadcast", decorators.RequiresBroadcast("_a", "broadcast.a", optional=False), False),
            ("other-dependency", decorators.Requires("_a", "other-dependency.a"), True),
        ):
            with self.subTest(case=case):
                self._check_validate_after_injection(case, requires, two_deps)

    def _check_validate_after_injection(self, case, requires, two_deps):
        spec_a, spec_b, name = f"{case}.a", f"{case}.b", f"component-{case}"
        fields = ("_a", "_b") if two_deps else ("_a",)
        empty = []
        a_binding, c_done = threading.Event(), threading.Event()

        class Consumer:
            @decorators.Validate
            def validate(self, ctx):
                # Not injected yet: None, or the empty dictionary of @RequiresMap
                empty.extend(field for field in fields if not getattr(self, field, None))

        requires(Consumer)
        if two_deps:
            decorators.Requires("_b", spec_b)(Consumer)
        decorators.ComponentFactory(f"factory-{case}")(Consumer)
        self.ipopo.register_factory(self.context, Consumer)
        self.ipopo.instantiate(f"factory-{case}", name)

        real_bind = StoredInstance.bind

        def bind(stored, *args):
            if threading.current_thread().name == "A":
                a_binding.set()
                c_done.wait(WAIT)
            return real_bind(stored, *args)

        def check():
            if two_deps:
                self.context.register_service(spec_b, object(), {})
            else:
                self.ipopo.reconfigure(name, {})
            c_done.set()

        with mock.patch.object(StoredInstance, "bind", bind):
            thread_a = threading.Thread(
                name="A",
                target=self.context.register_service,
                args=(spec_a, object(), {"key": "a"}),
                daemon=True,
            )
            thread_a.start()
            self.assertTrue(a_binding.wait(JOIN_TIMEOUT), "A never reached bind()")
            thread_c = threading.Thread(name="C", target=check, daemon=True)
            thread_c.start()
            self._join(case, thread_a, thread_c)

        self.assertEqual(empty, [], "@Validate called before the injection")
        self.assertEqual(self.ipopo.get_instance_details(name)["state"], StoredInstance.VALID)

    def test_broadcast_call_outside_lock(self):
        """
        A service called through a @RequiresBroadcast proxy waits for a thread which registers a
        service consumed by the caller component: the component lock must not be held during the
        call, or that thread can't inject the service before the call returns.
        """
        injected = []

        @decorators.ComponentFactory("broadcast-caller-factory")
        @decorators.RequiresBroadcast("_listeners", "probe.listener")
        @decorators.Requires("_other", "probe.other", optional=True)
        class Caller:
            @decorators.Bind
            def bind(self, svc, svc_ref):
                if svc_ref.get_property("objectClass") == ["probe.other"]:
                    injected.append(svc)

        context = self.context

        class Listener:
            def notify(self):
                registering = threading.Thread(
                    target=context.register_service, args=("probe.other", object(), {}), daemon=True
                )
                registering.start()
                # Bounded: with the component lock held by the caller, the registration
                # would only end after this call
                registering.join(CYCLE_TIMEOUT)

        self.ipopo.register_factory(self.context, Caller)
        caller = self.ipopo.instantiate("broadcast-caller-factory", "broadcast-caller")
        self.context.register_service("probe.listener", Listener(), {})

        self.assertTrue(caller._listeners.notify())
        self.assertEqual(len(injected), 1, "service not injected during the broadcast call")

    def test_component_vs_dependency_handler(self):
        """
        Thread W registers a required service: its dependency handler injects it, and pauses in
        bind(). Thread H holds the component lock and reaches a dependency handler, by
        instantiate() (update_bindings()), by the departure of another required service
        (unbind() then update_bindings()) or by get_instance_details() (get_bindings()).
        """
        for case, owner, method in (
            ("instantiate", None, "update_bindings"),
            ("departure", None, "update_bindings"),
            ("details", "SimpleDependency", "get_bindings"),
        ):
            with self.subTest(case=case):
                self._check_lock_cycle(case, owner, method)

    def _check_lock_cycle(self, case, owner, method):
        spec, name = f"{case}.dep", f"component-{case}"
        w_binding, h_waiting, h_holds = threading.Event(), threading.Event(), threading.Event()
        cycles = []

        class Consumer:
            pass

        decorators.Requires("_a", spec)(Consumer)
        if case == "departure":
            decorators.Requires("_other", f"{case}.other")(Consumer)
        decorators.ComponentFactory(f"factory-{case}")(Consumer)
        self.ipopo.register_factory(self.context, Consumer)

        if case == "instantiate":
            target, args = self.ipopo.instantiate, (f"factory-{case}", name)
        else:
            self.ipopo.instantiate(f"factory-{case}", name)
            if case == "departure":
                target, args = self.context.register_service(f"{case}.other", object(), {}).unregister, ()
            else:
                target, args = self.ipopo.get_instance_details, (name,)

        if owner is None:
            owner = StoredInstance
        else:
            # A previous framework uninstalled the handler bundles: take the class of the module
            # the current framework imported
            owner = getattr(sys.modules["pelix.ipopo.handlers.requires"], owner)

        real_bind = StoredInstance.bind
        real_hooked = getattr(owner, method)

        def bind(stored, *args):
            if threading.current_thread().name == "W":
                w_binding.set()
                h_holds.wait(WAIT)
                # H holds the component lock: if it waits for the dependency lock W holds, W gives
                # up, so that both threads end and the next tests can run
                if not stored.lock.acquire(timeout=CYCLE_TIMEOUT):
                    cycles.append(case)
                    raise RuntimeError(f"lock order cycle: {case}")
                stored.lock.release()
            return real_bind(stored, *args)

        def hook(obj, *args):
            if threading.current_thread().name == "H":
                h_waiting.set()
                w_binding.wait(WAIT)
                stored = obj if isinstance(obj, StoredInstance) else obj._ipopo_instance
                with stored.lock:
                    h_holds.set()
                    return real_hooked(obj, *args)
            return real_hooked(obj, *args)

        with mock.patch.object(StoredInstance, "bind", bind), mock.patch.object(owner, method, hook):
            thread_h = threading.Thread(name="H", target=target, args=args, daemon=True)
            thread_w = threading.Thread(
                name="W", target=self.context.register_service, args=(spec, object(), {}), daemon=True
            )
            if case == "instantiate":
                # W can only see the service once the component listens to it, then H waits for W
                # before taking the component lock
                thread_h.start()
                self.assertTrue(h_waiting.wait(JOIN_TIMEOUT), "H never reached the hook")
                thread_w.start()
            else:
                # H holds the component lock before the hook: W must get past check_event() first
                thread_w.start()
                self.assertTrue(w_binding.wait(JOIN_TIMEOUT), "W never reached bind()")
                thread_h.start()
            self._join(case, thread_h, thread_w)

        self.assertTrue(w_binding.is_set(), "W never reached bind()")
        self.assertTrue(h_holds.is_set(), "H never held the component lock")
        self.assertEqual(cycles, [], "lock order cycle between the component and its dependency handler")


if __name__ == "__main__":
    unittest.main()
