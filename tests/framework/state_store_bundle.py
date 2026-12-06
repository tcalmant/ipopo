#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Bundle defining a class whose instances are kept in the state store across an
update, and an activator which reads the state while it starts.

:author: Thomas Calmant
"""

from typing import Any

from pelix.constants import ActivatorProto, BundleActivator
from pelix.framework import BundleContext
from pelix.internals.statestore import StateStore

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# The next start fails
FAIL = False

# Value of "key" (version 1) read by each start
SEEN: list[Any] = []


class Payload:
    """
    A value of the state store, redefined at each reload
    """


@BundleActivator
class Activator(ActivatorProto):
    """
    Reads the state while the bundle starts
    """

    def start(self, context: BundleContext) -> None:
        ref = context.get_service_reference(StateStore)
        assert ref is not None
        SEEN.append(context.get_service(ref).get("key", 1))
        if FAIL:
            raise ValueError("Start failure")

    def stop(self, context: BundleContext) -> None:
        pass
