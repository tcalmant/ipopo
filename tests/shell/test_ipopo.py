#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the iPOPO shell commands

:author: Thomas Calmant
"""

import unittest
from io import StringIO
from typing import Any, cast

import pelix.framework
import pelix.shell
from pelix.ipopo.constants import use_ipopo
from pelix.ipopo.decorators import ComponentFactory, Requires, Validate
from pelix.security import Authorization, Permission, Subject
from pelix.shell import PERMISSION_DEBUG, PERMISSION_READ, beans

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------


class IPopoShellTest(unittest.TestCase):
    """
    Tests the iPOPO shell commands
    """

    framework: pelix.framework.Framework
    context: pelix.framework.BundleContext
    shell: pelix.shell.ShellService

    def setUp(self) -> None:
        """
        Prepares a framework and a registers a service to export
        """
        # Create the framework
        self.framework = pelix.framework.create_framework(
            (
                "pelix.ipopo.core",
                "pelix.shell.core",
                "pelix.shell.ipopo",
                # Some bundles providing
                # factories
                "tests.ipopo.ipopo_bundle",
                "samples.handler.sample",
            )
        )
        self.addCleanup(self.framework.delete, True)
        self.framework.start()

        # Get the Shell service
        context = self.framework.get_bundle_context()
        svc_ref = context.get_service_reference(pelix.shell.ShellService)
        assert svc_ref is not None
        self.shell = context.get_service(svc_ref)

    def _run_command(self, command: str, *args: Any) -> str:
        """
        Runs the given command and returns the output stream
        """
        # String output
        str_output = StringIO()

        # Format command
        if args:
            command = command.format(*args)

        # Run command
        session = beans.ShellSession(beans.IOHandler(None, str_output), trusted=True)
        self.shell.execute(command, session)
        return str_output.getvalue()

    def tearDown(self) -> None:
        """
        Cleans up for next test
        """
        # Stop the framework
        pelix.framework.FrameworkFactory.delete_framework(self.framework)
        self.shell = None
        self.framework = None  # type: ignore

    def testFactoriesListing(self) -> None:
        """
        Tests listing of factories
        """
        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            # List factories
            output = self._run_command("factories")
            for factory_name in ipopo.get_factories():
                # Check that the factory has been listed
                self.assertIn(factory_name, output)

                details = ipopo.get_factory_details(factory_name)
                for command in ("factory", "factories"):
                    # Check its details
                    subout = self._run_command("{0} {1}", command, factory_name)

                    # Check name and bundle
                    self.assertIn(factory_name, subout)
                    self.assertIn(details["bundle"].get_symbolic_name(), subout)

    def testInstancesListing(self) -> None:
        """
        Tests listing of instances
        """
        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            # List instances
            output = self._run_command("instances")
            for details in ipopo.get_instances():
                # Get instance details
                name = details[0]
                factory = details[1]

                # Check that the instance has been listed
                self.assertIn(name, output)

                ipopo.get_instance_details(name)
                for command in ("instance", "instances"):
                    # Check its details
                    subout = self._run_command("{0} {1}", command, name)

                    # Check name, factory and bundle
                    self.assertIn(name, subout)
                    self.assertIn(factory, subout)

    def testWaitingListing(self) -> None:
        """
        Tests listing the waiting instances
        """
        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            # List waiting instances
            output = self._run_command("waiting")
            for details in ipopo.get_waiting_components():
                # Get instance details
                name = details[0]
                factory = details[1]

                # Check that the instance has been listed
                self.assertIn(name, output)

                # Check its details
                subout = self._run_command("waiting {0}", name)

                # Check name, factory and bundle
                self.assertIn(name, subout)
                self.assertIn(factory, subout)

    def testUnknownDetails(self) -> None:
        """
        Tests details of unknown factory or instance
        """
        for command in ("factory", "instance"):
            output = self._run_command("{0} <unknown>", command)
            self.assertIn("error", output.lower())

    def testLifeCycle(self) -> None:
        """
        Tests the instantiation of a components
        """
        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            # Instantiate a dummy component (from test.ipopo.ipopo_bundle)
            factory = "ipopo.tests.a"
            name = "component-shell-test"

            # Check if we're clear
            self.assertFalse(ipopo.is_registered_instance(name))

            # Instantiate the component
            self._run_command("instantiate {0} {1}", factory, name)

            # Check that the component is instantiated
            self.assertTrue(ipopo.is_registered_instance(name))

            # Instantiate it a second time (no exception must raise)
            self._run_command("instantiate {0} {1}", factory, name)

            # Kill it
            self._run_command("kill {0}", name)

            # Check that it is dead
            self.assertFalse(ipopo.is_registered_instance(name))

            # Kill it a second time (no exception must raise)
            self._run_command("kill {0}", name)

    def testInvalidInstantiate(self) -> None:
        """
        Tests invalid parameters to instantiate and kill
        """
        with use_ipopo(self.framework.get_bundle_context()) as ipopo:
            # Bad factory name
            self._run_command("instantiate <badfactory> good_name")
            self.assertFalse(ipopo.is_registered_instance("good_name"))

            # Bad component name
            self._run_command("kill <bad_component>")

    def testMultipleSpecifications(self) -> None:
        """
        Tests the display of requirements on several specifications
        """

        @ComponentFactory("shell-multi-spec-factory")
        @Requires("_all", ["spec.a", "spec.b"], optional=True)
        @Requires("_any", ["spec.a", "spec.b"], optional=True, match_any=True)
        @Requires("_single", "spec.a", optional=True)
        class MultiSpec:
            pass

        context = self.framework.get_bundle_context()
        with use_ipopo(context) as ipopo:
            ipopo.register_factory(context, MultiSpec)
            ipopo.instantiate("shell-multi-spec-factory", "shell-multi-spec")

        for command in ("factory shell-multi-spec-factory", "instance shell-multi-spec"):
            output = self._run_command(command)
            self.assertIn("spec.a & spec.b", output)
            self.assertIn("spec.a | spec.b", output)
            self.assertNotIn("spec.a & spec.a", output)

    def testErrorDetails(self) -> None:
        """
        The error of a component is only shown to a trusted session or with the debug
        permission
        """

        @ComponentFactory("shell-erroneous-factory")
        class Erroneous:
            @Validate
            def validate(self, context: Any) -> None:
                raise ValueError("secret detail")

        granted: set[Permission] = set()

        class FakeAuthorization:
            def is_permitted(self, permission: Permission, subject: Subject | None = None) -> bool:
                return permission in granted

        context = self.framework.get_bundle_context()
        context.register_service(Authorization, cast(Authorization, FakeAuthorization()), {})
        with use_ipopo(context) as ipopo:
            ipopo.register_factory(context, Erroneous)
            with self.assertLogs("InstanceManager-shell-erroneous", "ERROR"):
                ipopo.instantiate("shell-erroneous-factory", "shell-erroneous")

        for trusted, permissions, shown in (
            (True, set(), True),
            (False, {PERMISSION_READ}, False),
            (False, {PERMISSION_READ, PERMISSION_DEBUG}, True),
        ):
            with self.subTest(trusted=trusted, permissions=permissions):
                granted.clear()
                granted.update(permissions)
                output = StringIO()
                session = beans.ShellSession(
                    beans.IOHandler(None, output),
                    subject=Subject("reader", authenticated=True),
                    trusted=trusted,
                )
                self.assertTrue(self.shell.execute("instance shell-erroneous", session))
                self.assertIn("ERRONEOUS", output.getvalue())
                self.assertEqual("secret detail" in output.getvalue(), shown)
                self.assertEqual("Error trace" in output.getvalue(), shown)
