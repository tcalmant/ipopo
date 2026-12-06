#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Starts the framework of the browser sample, under Pyodide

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

from pelix.framework import Framework, create_framework

# ------------------------------------------------------------------------------

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

# ------------------------------------------------------------------------------


async def start() -> Framework:
    """
    Starts the framework and the bundles of the sample.

    A coroutine: the loop runner binds to the event loop running it, the one
    of the page, and the component tasks run there.

    :return: The started framework
    """
    framework = create_framework(
        (
            "pelix.ipopo.core",
            # The @ComponentTask handler and the runner of the tasks
            "pelix.ipopo.handlers.task",
            "pelix.ipopo.runners.loop",
            # The components of the sample
            "greetings",
        )
    )
    framework.start()
    return framework
