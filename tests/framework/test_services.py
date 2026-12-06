#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Pelix framework test module. Tests the framework, bundles handling, service
handling and events.

:author: Thomas Calmant
"""

import threading
import time
import unittest
from typing import Any

import pelix.constants
from pelix.framework import Bundle, BundleContext, BundleException, FrameworkFactory, ServiceReference
from pelix.internals.statestore import SERVICE_STATE_STORE
from pelix.services.condition import SERVICE_CONDITION

# Tests
from tests.interfaces import IEchoService

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------


class ServicesTest(unittest.TestCase):
    """
    Pelix services registry tests
    """

    def setUp(self):
        """
        Called before each test. Initiates a framework and loads the current
        module as the first bundle
        """
        self.test_bundle_name = "tests.framework.service_bundle"

        self.framework = FrameworkFactory.get_framework()

        self.addCleanup(self.framework.delete, True)
        self.framework.start()

    def tearDown(self):
        """
        Called after each test
        """
        self.framework.stop()
        FrameworkFactory.delete_framework()

    def testBundleRegister(self):
        """
        Test the service registration, request and unregister in a well formed
        bundle (activator that unregisters the service during the stop call)
        """
        svc_filter = "(test=True)"

        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Install the service bundle
        bundle = context.install_bundle(self.test_bundle_name)
        bundle_context = bundle.get_bundle_context()
        module_ = bundle.get_module()

        # Assert we can't access the service
        ref1 = context.get_service_reference(IEchoService)
        self.assertIsNone(ref1, f"get_service_reference found: {ref1}")

        ref2 = context.get_service_reference(IEchoService, svc_filter)
        self.assertIsNone(ref2, f"get_service_reference, filtered found: {ref2}")

        refs = context.get_all_service_references(IEchoService, None)
        self.assertIsNone(refs, f"get_all_service_reference found: {refs}")

        refs = context.get_all_service_references(IEchoService, svc_filter)
        self.assertIsNone(refs, f"get_all_service_reference, filtered found: {refs}")

        # --- Start it (registers a service) ---
        bundle.start()

        # Get the reference
        ref1 = context.get_service_reference(IEchoService)
        assert ref1 is not None, "get_service_reference found nothing"

        ref2 = context.get_service_reference(IEchoService, svc_filter)
        assert ref2 is not None, "get_service_reference, filtered found nothing"

        # Assert we found the same references
        self.assertIs(ref1, ref2, "References are not the same")

        # Get all IEchoServices
        refs = context.get_all_service_references(IEchoService, None)

        # Assert we found only one reference
        assert refs is not None, "get_all_service_reference found nothing"

        refs = context.get_all_service_references(IEchoService, svc_filter)

        # Assert we found only one reference
        assert refs is not None, "get_all_service_reference filtered found nothing"

        # Assert that the first found reference is the first of "all"
        # references
        self.assertIs(ref1, refs[0], "Not the same references through get and get_all")

        # Assert that the bundle can find its own services
        self.assertListEqual(
            refs,
            bundle_context.get_service_references(IEchoService, None),  # type: ignore
            "The bundle can't find its own services",
        )

        self.assertListEqual(
            refs,
            bundle_context.get_service_references(IEchoService, svc_filter),  # type: ignore
            "The bundle can't find its own filtered services",
        )

        # Assert that the framework bundle context can't find the bundle
        # services
        self.assertListEqual(
            [],
            context.get_service_references(IEchoService, None),  # type: ignore
            "Framework bundle shouldn't get the echo service",
        )

        self.assertListEqual(
            [],
            context.get_service_references(IEchoService, svc_filter),  # type: ignore
            "Framework bundle shouldn't get the filtered echo service",
        )

        # Get the service
        svc = context.get_service(ref1)
        assert isinstance(svc, IEchoService)

        # Validate the reference
        self.assertIs(svc, module_.service, "Not the same service instance...")

        # Unget the service
        context.unget_service(ref1)

        # --- Stop it (unregisters a service) ---
        bundle.stop()

        # Assert we can't access the service
        ref1 = context.get_service_reference(IEchoService)
        self.assertIsNone(ref1, f"get_service_reference found: {ref1}")

        ref2 = context.get_service_reference(IEchoService, svc_filter)
        self.assertIsNone(ref2, f"get_service_reference, filtered found: {ref2}")

        refs = context.get_all_service_references(IEchoService, None)
        self.assertIsNone(refs, f"get_all_service_reference found: {refs}")

        refs = context.get_all_service_references(IEchoService, svc_filter)
        self.assertIsNone(refs, f"get_all_service_reference, filtered found: {refs}")

        # --- Uninstall it ---
        bundle.uninstall()

    def testBundleUninstall(self):
        """
        Tests if a registered service is correctly removed, even if its
        registering bundle doesn't have the code for that
        """
        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Install the service bundle
        bundle = context.install_bundle(self.test_bundle_name)
        assert isinstance(bundle, Bundle)

        module_ = bundle.get_module()

        # --- Start it (registers a service) ---
        bundle.start()

        assert module_.service is not None, "The service instance is missing"

        # Get the reference
        ref = context.get_service_reference(IEchoService)
        assert ref is not None, "get_service_reference found nothing"
        self.assertIn(ref, bundle.get_registered_services(), "Reference not in registered services")

        # Get the service
        svc = context.get_service(ref)
        assert svc is not None, "Service not found"
        self.assertIn(ref, self.framework.get_services_in_use(), "Reference usage not indicated")

        # Release the service
        context.unget_service(ref)
        self.assertNotIn(ref, self.framework.get_services_in_use(), "Reference usage not removed")

        # --- Uninstall the bundle without stopping it first ---
        bundle.uninstall()

        # The service should be deleted
        ref = context.get_service_reference(IEchoService)
        self.assertIsNone(ref, f"get_service_reference found: {ref}")

        # We shouldn't have access to the bundle services anymore
        self.assertRaises(BundleException, bundle.get_registered_services)
        self.assertRaises(BundleException, bundle.get_services_in_use)

    def testRegisterInvalidSpecifications(self):
        """
        Empty, blank or non-string specifications must be rejected
        """
        context = self.framework.get_bundle_context()

        class BlankSpec:
            pass

        setattr(BlankSpec, pelix.constants.PELIX_SPECIFICATION_FIELD, ["valid", " "])

        invalid_values: tuple[Any, ...] = (
            "",
            "  ",
            [],
            [""],
            ["valid", ""],
            ("valid", "\t"),
            [123],
            123,
            BlankSpec,
        )
        for invalid in invalid_values:
            with self.assertRaises(BundleException, msg=f"Accepted {invalid!r}"):
                context.register_service(invalid, object(), {})

        # Nothing was registered
        self.assertListEqual(
            [ref.get_property("objectClass") for ref in self.framework.get_registered_services()],
            [[SERVICE_CONDITION], [SERVICE_STATE_STORE]],
        )

    def testHostileSpecifications(self):
        """
        Specification names holding LDAP wildcards or delimiters must be
        refused everywhere: they can only come from a hostile peer
        """
        context = self.framework.get_bundle_context()

        class HostileSpec:
            pass

        setattr(HostileSpec, pelix.constants.PELIX_SPECIFICATION_FIELD, ["valid", "evil*"])

        class Listener:
            def service_changed(self, event):
                pass

        hostile = [f"a{char}b" for char in sorted(pelix.constants.FORBIDDEN_SPECIFICATION_CHARACTERS)]
        hostile += ["*", ")(objectClass=*", "x)(|(objectClass=*", " spec", "spec "]
        for name in hostile:
            with self.subTest(name=name):
                with self.assertRaises(BundleException):
                    context.get_service_reference(name)
                with self.assertRaises(BundleException):
                    context.get_all_service_references(name)

                for spec in (name, ["valid", name], ("valid", name)):
                    with self.assertRaises(BundleException):
                        context.register_service(spec, object(), {})
                    with self.assertRaises(BundleException):
                        context.add_service_listener(Listener(), None, spec)

        with self.assertRaises(BundleException):
            context.register_service(HostileSpec, object(), {})
        with self.assertRaises(BundleException):
            context.get_service_reference(HostileSpec)

        # Nothing was registered
        self.assertListEqual(
            [ref.get_property("objectClass") for ref in self.framework.get_registered_services()],
            [[SERVICE_CONDITION], [SERVICE_STATE_STORE]],
        )

    def testServiceReferencesCmp(self):
        """
        Tests service references comparisons
        """

        # Invalid references...
        # ... empty properties
        self.assertRaises(BundleException, ServiceReference, self.framework, {})
        # ... no service ID
        self.assertRaises(
            BundleException, ServiceReference, self.framework, {pelix.constants.OBJECTCLASS: "a"}
        )
        # ... no object class
        self.assertRaises(
            BundleException, ServiceReference, self.framework, {pelix.constants.SERVICE_ID: "b"}
        )

        ref1b = ServiceReference(
            self.framework,
            {
                pelix.constants.OBJECTCLASS: "ref1_b",
                pelix.constants.SERVICE_ID: 1,
                pelix.constants.SERVICE_RANKING: 0,
            },
        )

        ref1 = ServiceReference(
            self.framework, {pelix.constants.OBJECTCLASS: "ref1", pelix.constants.SERVICE_ID: 1}
        )

        ref2 = ServiceReference(
            self.framework, {pelix.constants.OBJECTCLASS: "ref2", pelix.constants.SERVICE_ID: 2}
        )

        ref3 = ServiceReference(
            self.framework,
            {
                pelix.constants.OBJECTCLASS: "ref3",
                pelix.constants.SERVICE_ID: 3,
                pelix.constants.SERVICE_RANKING: -20,
            },
        )

        ref4 = ServiceReference(
            self.framework,
            {
                pelix.constants.OBJECTCLASS: "ref4",
                pelix.constants.SERVICE_ID: 4,
                pelix.constants.SERVICE_RANKING: 128,
            },
        )

        # Tests
        self.assertEqual(ref1, ref1, "ID1 == ID1")
        self.assertLessEqual(ref1, ref1, "ID1 == ID1")

        self.assertEqual(ref1, ref1b, "ID1 == ID1.0")
        self.assertGreaterEqual(ref1, ref1b, "ID1 >= ID1.0")

        # ID comparison
        self.assertGreater(ref2, ref1, "ID2 > ID1")
        self.assertGreaterEqual(ref2, ref1, "ID2 >= ID1")
        self.assertLess(ref1, ref2, "ID2 < ID1")
        self.assertLessEqual(ref1, ref2, "ID1 <= ID2")

        # Ranking comparison
        self.assertLess(ref4, ref3, "ID4.128 < ID3.-20")
        self.assertLessEqual(ref4, ref3, "ID4.128 <= ID3.-20")
        self.assertGreater(ref3, ref4, "ID3.-20 > ID4.128")
        self.assertGreaterEqual(ref3, ref4, "ID3.-20 >= ID4.128")

        # Ensure that comparison is not based on ID
        self.assertGreater(ref3, ref1, "ID3.-20 > ID1.0")
        self.assertLess(ref1, ref3, "ID3.-20 < ID1.0")

    def testServiceRegistrationUpdate(self):
        """
        Try to update service properties
        """
        context = self.framework.get_bundle_context()

        # Register service
        base_props = {pelix.constants.OBJECTCLASS: "titi", pelix.constants.SERVICE_ID: -1, "test": 42}

        reg = context.register_service("class", self, base_props)
        ref = reg.get_reference()

        # Ensure that reserved properties have been overridden
        object_class = ref.get_property(pelix.constants.OBJECTCLASS)
        self.assertListEqual(object_class, ["class"], f"Invalid objectClass property '{object_class}'")

        svc_id = ref.get_property(pelix.constants.SERVICE_ID)
        self.assertGreater(svc_id, 0, "Invalid service ID")

        # Ensure the reference uses a copy of the properties
        base_props["test"] = 21
        self.assertEqual(ref.get_property("test"), 42, "Property updated by the dictionary reference")

        # Update the properties
        update_props = {pelix.constants.OBJECTCLASS: "ref2", pelix.constants.SERVICE_ID: 20, "test": 21}

        reg.set_properties(update_props)

        # Ensure that reserved properties have been kept
        self.assertListEqual(
            ref.get_property(pelix.constants.OBJECTCLASS), object_class, "Modified objectClass property"
        )

        self.assertEqual(ref.get_property(pelix.constants.SERVICE_ID), svc_id, "Modified service ID")

        self.assertEqual(ref.get_property("test"), 21, "Extra property not updated")

    def testFilteredRankingOrder(self):
        """
        Ensures that get_service_reference(clazz, filter) deterministically
        returns the highest-ranked (then lowest service.id on ties) matching
        reference, even when a LDAP filter is given (regression test: the
        filtered branch used to collect matches in a Python set, discarding
        the ranking/service.id order maintained by the registry).
        """
        context = self.framework.get_bundle_context()
        spec = "test.filtered.ranking.order"

        # Rankings far enough apart that hash-order coincidence isn't
        # plausible: register several services, out of ranking order, all
        # matching the same LDAP filter.
        for ranking in (10, -500, 300, 0, 1000, -1000, 42):
            context.register_service(
                spec,
                self,
                {"matches": True, pelix.constants.SERVICE_RANKING: ranking},
            )

        # The highest ranking (1000) must always win, regardless of set
        # hashing/iteration order
        best_ref = context.get_service_reference(spec, "(matches=True)")
        assert best_ref is not None, "No reference found"
        self.assertEqual(best_ref.get_property(pelix.constants.SERVICE_RANKING), 1000)

        # Cross-check against the unfiltered order, which was already correct
        all_refs = context.get_all_service_references(spec, None)
        assert all_refs is not None
        filtered_refs = context.get_all_service_references(spec, "(matches=True)")
        assert filtered_refs is not None
        self.assertListEqual(all_refs, filtered_refs, "Filtered order differs from ranking order")

    def testGetServiceReferencesOwnBundleFiltering(self):
        """
        Ensures that BundleContext.get_service_references() correctly
        excludes every reference registered by another bundle, including
        when at least two consecutive foreign references are found
        (regression test: the filtering used to mutate the result list with
        .remove() while iterating over it, a skip-on-remove bug that let the
        second of two consecutive foreign references survive).
        """
        spec = "test.get_service_references.skip_on_remove"
        context = self.framework.get_bundle_context()

        # Register two services owned by the framework bundle itself: these
        # are the "foreign" references from the point of view of the echo
        # bundle installed below, and they are consecutive in ranking/id
        # order since nothing else is registered under this spec yet.
        context.register_service(spec, self, {})
        context.register_service(spec, self, {})

        # Install and start a bundle that registers its own IEchoService:
        # not under the same spec, but present in the registry so that
        # find_service_references(None, ...) returns a mixed-owner list.
        bundle = context.install_bundle(self.test_bundle_name)
        bundle.start()
        bundle_context = bundle.get_bundle_context()

        # From the echo bundle's own context, none of the "spec" services
        # belong to it: the result must be empty, not leaking a foreign ref.
        refs = bundle_context.get_service_references(spec, None)
        assert refs is not None
        self.assertListEqual(refs, [], "A foreign reference leaked through get_service_references")

    def testGetAllReferences(self):
        """
        Tests get_all_service_references() method
        """
        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Only the services of the framework itself (the true condition, the state store)
        framework_services = 2

        # Get all references count
        all_refs = context.get_all_service_references(None, None)
        assert all_refs is not None, "All references result must not be None"
        self.assertEqual(len(all_refs), framework_services, "Services list should be empty")

        # Install the service bundle
        bundle = context.install_bundle(self.test_bundle_name)

        # No services yet
        all_refs = context.get_all_service_references(None, None)
        assert all_refs is not None, "All references result must not be None"
        self.assertEqual(len(all_refs), framework_services, "Services list should be empty")

        # Start the bundle
        bundle.start()

        all_refs = context.get_all_service_references(None, None)
        assert all_refs is not None, "All references result must not be None"
        self.assertGreater(len(all_refs), 0, "Services list shouldn't be empty")

        # Try with an empty filter (lists should be equal)
        all_refs_2 = context.get_all_service_references(None, "")
        assert all_refs_2 is not None, "All references result must not be None"
        self.assertListEqual(all_refs, all_refs_2, "References lists should be equal")

        # Assert that the registered service is in the list
        ref = context.get_service_reference(IEchoService)
        self.assertIsNotNone(ref, "get_service_reference found nothing")
        self.assertIn(ref, all_refs, "Echo service should be the complete list")

        # Remove the bundle
        bundle.uninstall()

        # Test an invalid filter
        self.assertRaises(BundleException, context.get_all_service_references, None, "/// Invalid Filter ///")

    def testGetReferencesMultipleSpecifications(self):
        """
        Tests references lookup with a class declaring multiple specifications
        """

        @pelix.constants.Specification("test.spec.a", "test.spec.b")
        class MultiSpecService:
            pass

        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Register a service providing both specifications and one providing
        # only the first one
        reg_full = context.register_service(MultiSpecService, MultiSpecService(), None)
        reg_partial = context.register_service("test.spec.a", object(), None)

        try:
            # Lookup by class must not fail and must only return the service
            # providing all the specifications
            refs = context.get_all_service_references(MultiSpecService, None)
            assert refs is not None, "No reference found for the multi-specification class"
            self.assertListEqual(refs, [reg_full.get_reference()], "Expected the full-match service only")

            # Lookup must also work with an additional filter
            refs = context.get_all_service_references(MultiSpecService, "(!(missing=*))")
            assert refs is not None, "No reference found for the multi-specification class with filter"
            self.assertListEqual(refs, [reg_full.get_reference()], "Expected the full-match service only")
        finally:
            reg_full.unregister()
            reg_partial.unregister()

    def testMultipleUnregistrations(self):
        """
        Tests behavior when unregistering the same service twice
        """
        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Register a dummy service
        registration = context.register_service("test", self, None, False)

        # Unregister it twice
        registration.unregister()
        self.assertRaises(BundleException, registration.unregister)

    def testInvalidGetService(self):
        """
        Tests behavior when using get_service on an invalid service
        """
        context = self.framework.get_bundle_context()
        assert isinstance(context, BundleContext)

        # Register a dummy service
        registration = context.register_service("test", self, None, False)

        # Get the reference
        reference = registration.get_reference()

        # Unregister the service
        registration.unregister()

        # Try to get it
        self.assertRaises(BundleException, context.get_service, reference)

    def test_auto_release(self):
        """
        Tests auto-release of a simple service
        """
        # Register a service for the framework
        context_fw = self.framework.get_bundle_context()
        svc_reg = context_fw.register_service("test.cleanup", object(), {})
        svc_ref = svc_reg.get_reference()

        # Start a dummy bundle for its context
        bnd = context_fw.install_bundle("tests.dummy_1")
        bnd.start()
        ctx = bnd.get_bundle_context()

        # Consume the service
        svc = ctx.get_service(svc_ref)
        self.assertIsNotNone(svc)
        self.assertIn(bnd, svc_ref.get_using_bundles())

        # Stop the bundle
        bnd.stop()

        # Ensure the release of the service
        self.assertNotIn(bnd, svc_ref.get_using_bundles())

    def test_modified_event_outside_properties_lock(self):
        """
        A listener of a service modification can wait for a lock held by a
        thread reading the properties of that service (issue #114)
        """
        context = self.framework.get_bundle_context()
        registration = context.register_service("test.modified", object(), {"value": 1})
        svc_ref = registration.get_reference()

        # Lock of a component, held while reading the service properties
        component_lock = threading.Lock()
        in_listener = threading.Event()

        class Listener:
            def service_changed(self, event):
                # Needs the component, as an iPOPO dependency handler does
                in_listener.set()
                with component_lock:
                    pass

        context.add_service_listener(Listener(), "(objectClass=test.modified)")

        def reader():
            with component_lock:
                in_listener.wait(5)
                return svc_ref.get_property("value")

        results = []
        reader_thread = threading.Thread(target=lambda: results.append(reader()), daemon=True)
        setter_thread = threading.Thread(
            target=registration.set_properties, args=({"value": 2},), daemon=True
        )
        reader_thread.start()
        setter_thread.start()

        for thread in (reader_thread, setter_thread):
            thread.join(5)
            self.assertFalse(thread.is_alive(), "Deadlock between the properties lock and a listener")

        self.assertEqual(results, [2])

    def test_ranking_update_with_factory_updating_properties(self):
        """
        A ranking change must not hold the properties lock while waiting for the
        registry lock, which is held while calling a service factory that
        updates its own properties
        """
        context = self.framework.get_bundle_context()
        in_props_lock = threading.Event()
        timeouts = []

        class Factory:
            def get_service(self, bundle, registration):
                # Registry lock held here: wait for the ranking change to be
                # in its critical section, then update the properties
                in_props_lock.wait(5)
                time.sleep(0.2)
                registration.set_properties({"value": 1})
                return object()

            def unget_service(self, bundle, registration):
                pass

        registration = context.register_service("test.factory", Factory(), {}, factory=True)
        svc_ref = registration.get_reference()

        class NotifyingLock:
            def __init__(self, lock):
                self.__lock = lock

            def __enter__(self):
                # A timeout lets a deadlock end, so that the framework can be stopped
                if not self.__lock.acquire(timeout=3):
                    timeouts.append(threading.current_thread())
                    raise RuntimeError("Properties lock timeout")

                in_props_lock.set()

            def __exit__(self, *args):
                self.__lock.release()

        # The ranking change is the first one to take the lock
        svc_ref._props_lock = NotifyingLock(svc_ref._props_lock)

        ranking_thread = threading.Thread(
            target=registration.set_properties,
            args=({pelix.constants.SERVICE_RANKING: 10},),
            daemon=True,
        )
        getter_thread = threading.Thread(target=context.get_service, args=(svc_ref,), daemon=True)
        getter_thread.start()
        ranking_thread.start()

        for thread in (ranking_thread, getter_thread):
            thread.join(5)
            self.assertFalse(thread.is_alive(), "Deadlock between set_properties() and a factory")

        self.assertEqual(timeouts, [], "Deadlock between set_properties() and a factory")


# ------------------------------------------------------------------------------


if __name__ == "__main__":
    # Set logging level
    import logging

    logging.basicConfig(level=logging.DEBUG)

    unittest.main()
