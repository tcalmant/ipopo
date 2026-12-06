#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the framework state store

:author: Thomas Calmant
"""

import threading
import types
import unittest
from collections.abc import Container
from typing import Any
from unittest import mock

from pelix.constants import BundleException
from pelix.framework import Bundle, Framework, FrameworkFactory
from pelix.internals.statestore import PROP_STATE_STORE_DELAY, StateStore, Stored

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

BUNDLE_NAME = "tests.framework.state_store_bundle"
OTHER_BUNDLE_NAME = "tests.framework.simple_bundle"

# ------------------------------------------------------------------------------


def get_store(bundle: Bundle) -> StateStore:
    """
    Returns the view of the state store of the given bundle
    """
    context = bundle.get_bundle_context()
    ref = context.get_service_reference(StateStore)
    assert ref is not None
    return context.get_service(ref)


class StateStoreTest(unittest.TestCase):
    """
    Tests the framework state store
    """

    framework: Framework

    def setUp(self) -> None:
        # Manual clock: no sleep to test the expiration
        self.now = 1000.0
        patcher = mock.patch(
            "pelix.internals.statestore.time", types.SimpleNamespace(monotonic=lambda: self.now)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start_framework(None)

    def tearDown(self) -> None:
        self.framework.stop()
        FrameworkFactory.delete_framework()

    def start_framework(self, properties: dict[str, Any] | None) -> None:
        """
        Starts a framework with a started test bundle
        """
        self.framework = FrameworkFactory.get_framework(properties)
        self.framework.start()
        context = self.framework.get_bundle_context()
        self.bundle = context.install_bundle(BUNDLE_NAME)
        self.bundle.start()

    def test_registration(self) -> None:
        """
        The framework registers the store as a service factory
        """
        context = self.framework.get_bundle_context()
        ref = context.get_service_reference(StateStore)
        assert ref is not None
        self.assertIs(ref.get_bundle(), self.framework)
        self.assertTrue(ref.is_factory())
        self.assertIsNot(get_store(self.framework), get_store(self.bundle))

    def test_get_versions(self) -> None:
        """
        get() and pop() return the value only if its version is accepted
        """
        value = object()
        versions: list[tuple[int | Container[int], bool]] = [
            (2, True),
            (1, False),
            (range(1, 4), True),
            (range(3, 5), False),
            ({1, 2}, True),
            ({1, 3}, False),
            ([2], True),
            ((), False),
        ]
        store = get_store(self.bundle)
        for accepted, found in versions:
            with self.subTest(versions=accepted):
                store.put("key", value, 2)
                expected = Stored(2, value) if found else None
                self.assertEqual(store.get("key", accepted), expected)
                self.assertEqual(store.pop("key", accepted), expected)

                # A refused version doesn't remove the value
                self.assertEqual(store.get("key", 2) is not None, not found)

    def test_operations(self) -> None:
        """
        put() replaces, pop() and remove() remove, an absent key gives None
        """
        store = get_store(self.bundle)
        self.assertIsNone(store.get("key", 1))
        self.assertIsNone(store.pop("key", 1))
        store.remove("key")

        store.put("key", "a", 1)
        store.put("key", "b", 2)
        stored: Stored[str] | None = store.get("key", {1, 2})
        self.assertEqual(stored, Stored(2, "b"))
        assert stored is not None
        self.assertEqual((stored.version, stored.value), (2, "b"))

        self.assertEqual(store.pop("key", 2), Stored(2, "b"))
        self.assertIsNone(store.get("key", 2))

        # remove() ignores the version
        store.put("key", "c", 3)
        store.remove("key")
        self.assertIsNone(store.get("key", 3))

    def test_pop_replaced(self) -> None:
        """
        pop() checks again a value replaced between the check of its version
        and its removal
        """
        store = get_store(self.bundle)
        store.put("key", "old", 1)
        checks: list[object] = []

        class Replacing:
            # Accepts the versions 1 and 2, replaces the value at the first check
            def __contains__(self, version: object) -> bool:
                checks.append(version)
                if len(checks) == 1:
                    store.put("key", "new", 2)
                return version in (1, 2)

        self.assertEqual(store.pop("key", Replacing()), Stored(2, "new"))
        self.assertEqual(checks, [1, 2])
        self.assertIsNone(store.get("key", {1, 2}))

    def test_isolation(self) -> None:
        """
        Each bundle has its own keys
        """
        other = self.framework.get_bundle_context().install_bundle(OTHER_BUNDLE_NAME)
        other.start()
        store, other_store = get_store(self.bundle), get_store(other)

        store.put("key", "mine", 1)
        self.assertIsNone(other_store.get("key", 1))
        other_store.put("key", "other", 1)
        other_store.remove("key")
        self.assertEqual(store.get("key", 1), Stored(1, "mine"))

    def test_survival(self) -> None:
        """
        The state survives a stop/start and an update of its bundle
        """
        old_class = self.bundle.get_module().Payload
        value = old_class()
        get_store(self.bundle).put("key", value, 1)

        self.bundle.stop()
        self.bundle.start()
        stored = get_store(self.bundle).get("key", 1)
        assert stored is not None
        self.assertIs(stored.value, value)

        self.bundle.update()
        new_class = self.bundle.get_module().Payload
        self.assertIsNot(new_class, old_class)

        # Kept as is: an instance of the class of the old module
        stored = get_store(self.bundle).get("key", 1)
        assert stored is not None
        self.assertIs(stored.value, value)
        self.assertIs(type(stored.value), old_class)

    def test_expiration(self) -> None:
        """
        The state of a stopped bundle expires after the delay, unless it starts before
        """
        cases = [
            # Framework property, time stopped, kept
            (None, 29.0, True),
            (None, 30.0, False),
            (5, 4.0, True),
            ("5", 5.0, False),
            (0, 0.0, False),
            ("invalid", 29.0, True),
            (-1, 30.0, False),
            ("inf", 1e12, True),
            (float("nan"), 30.0, False),
        ]
        for prop, stopped, kept in cases:
            with self.subTest(delay=prop, stopped=stopped):
                self.framework.stop()
                FrameworkFactory.delete_framework()
                self.start_framework({PROP_STATE_STORE_DELAY: prop} if prop is not None else None)

                get_store(self.bundle).put("key", "value", 1)
                self.bundle.stop()
                self.now += stopped
                self.bundle.start()
                self.assertEqual(get_store(self.bundle).get("key", 1) is not None, kept)

                # Restarted: no more expiration
                self.now += 1000
                self.assertEqual(get_store(self.bundle).get("key", 1) is not None, kept)

    def test_failed_start(self) -> None:
        """
        The state is readable while the bundle starts, and a failed start
        doesn't cancel the expiration delay
        """
        module = self.bundle.get_module()
        get_store(self.bundle).put("key", "value", 1)
        self.bundle.stop()
        self.now += 10

        module.FAIL = True
        self.assertRaises(BundleException, self.bundle.start)
        self.assertEqual(module.SEEN[-1], Stored(1, "value"))

        # The delay of the stop still runs
        module.FAIL = False
        self.now += 20
        self.bundle.start()
        self.assertIsNone(module.SEEN[-1])
        self.assertIsNone(get_store(self.bundle).get("key", 1))

    def test_lazy_expiration(self) -> None:
        """
        The expired state is removed at the next access, by any bundle
        """
        other = self.framework.get_bundle_context().install_bundle(OTHER_BUNDLE_NAME)
        other.start()

        store = get_store(self.bundle)
        store.put("key", "value", 1)
        self.bundle.stop()
        self.now += 31

        # The access of another bundle purges it: a reader of the old view gets nothing
        self.assertIsNone(get_store(other).get("key", 1))
        self.assertIsNone(store.get("key", 1))

    def test_uninstall(self) -> None:
        """
        The state of an uninstalled bundle expires too, and it is kept by name
        """
        context = self.framework.get_bundle_context()
        for stopped, kept in ((10.0, True), (30.0, False)):
            with self.subTest(stopped=stopped):
                get_store(self.bundle).put("key", "value", 1)
                self.bundle.uninstall()
                self.now += stopped

                self.bundle = context.install_bundle(BUNDLE_NAME)
                self.bundle.start()
                self.assertEqual(get_store(self.bundle).get("key", 1) is not None, kept)

    def test_framework_stop(self) -> None:
        """
        Stopping the framework clears all the states
        """
        get_store(self.bundle).put("key", "value", 1)
        self.framework.stop()
        self.framework.start()
        self.bundle.start()
        self.assertIsNone(get_store(self.bundle).get("key", 1))

    def test_concurrency(self) -> None:
        """
        Concurrent accesses on the same view, while another bundle restarts
        (purges and bundle events). It proves that no access raises, that a
        value is popped by one thread at most, and that the keys of each
        thread end removed. It can't prove the absence of every race: the
        threads only interleave where the interpreter switches.
        """
        other = self.framework.get_bundle_context().install_bundle(OTHER_BUNDLE_NAME)
        other.start()
        store = get_store(self.bundle)
        errors: list[Exception] = []
        popped: list[int] = []

        def worker(index: int) -> None:
            try:
                for i in range(200):
                    store.put(f"own-{index}", i, i)
                    assert store.get(f"own-{index}", i) == Stored(i, i)
                    store.put("shared", index * 1000 + i, 1)
                    stored = store.pop("shared", range(2))
                    if stored is not None:
                        popped.append(stored.value)
                    store.remove(f"own-{index}")
            except Exception as ex:  # noqa: BLE001
                errors.append(ex)

        def restarter() -> None:
            for _ in range(50):
                other.stop()
                other.start()

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        threads.append(threading.Thread(target=restarter))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        self.assertEqual(errors, [])
        # A value is popped once at most, and only values which were put
        self.assertEqual(len(popped), len(set(popped)))
        self.assertTrue(popped)
        self.assertTrue(all(value % 1000 < 200 and value // 1000 < 8 for value in popped))
        for index in range(8):
            self.assertIsNone(store.get(f"own-{index}", range(200)))
