#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Components of the browser sample, run under Pyodide: a provider which loads
the greetings with a component task, and a consumer which shows them in the
page.

:author: Thomas Calmant
:copyright: Copyright 2026, Thomas Calmant
:license: Apache License 2.0
:version: 3.3.0

..

    Copyright 2026 Thomas Calmant

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

        https://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.
"""

from collections.abc import Awaitable, Callable
from typing import Protocol

# Modules of Pyodide, unknown to CPython
import js  # ty: ignore[import-not-found]
from pyodide.http import pyfetch  # ty: ignore[import-not-found]

from pelix.constants import Specification
from pelix.framework import BundleContext
from pelix.ipopo.decorators import (
    ComponentFactory,
    ComponentTask,
    Instantiate,
    Invalidate,
    Provides,
    Requires,
    Validate,
)

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# Served next to the page: relative to its URL
GREETINGS_URL = "greetings.json"

# ------------------------------------------------------------------------------


@Specification("sample.browser.greetings")
class Greetings(Protocol):
    """
    Specification of the greetings service
    """

    def get_greetings(self) -> list[str]:
        """
        Returns the loaded greetings
        """
        ...


@ComponentFactory("greetings-provider-factory")
@Provides(Greetings)
@Instantiate("greetings-provider")
class GreetingsProvider(Greetings):
    """
    Provides the greetings once they have been fetched
    """

    def __init__(self) -> None:
        self._greetings: list[str] = []

    @ComponentTask
    async def _load(self, ready: Callable[[], Awaitable[bool]]) -> None:
        """
        The task of the component: the service is registered only once the
        greetings are loaded. An error makes the component erroneous.
        """
        response = await pyfetch(GREETINGS_URL)
        response.raise_for_status()
        self._greetings = [str(text) for text in await response.json()]

        # The component can now be validated: wait for its service to be registered
        await ready()

    def get_greetings(self) -> list[str]:
        return list(self._greetings)


@ComponentFactory("greetings-consumer-factory")
@Requires("_greetings", Greetings)
@Instantiate("greetings-consumer")
class GreetingsConsumer:
    """
    Shows the greetings in the page while the service is there
    """

    _greetings: Greetings

    @Validate
    def _validate(self, context: BundleContext) -> None:
        items = js.document.getElementById("greetings")
        for text in self._greetings.get_greetings():
            item = js.document.createElement("li")
            item.textContent = text
            items.appendChild(item)

    @Invalidate
    def _invalidate(self, context: BundleContext) -> None:
        js.document.getElementById("greetings").replaceChildren()
