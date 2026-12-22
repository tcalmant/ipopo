#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Checks that the source distribution only holds the expected top-level entries.

The sdist contents come from ``[tool.hatch.build.targets.sdist]`` in
``pyproject.toml``: this script catches a change of that configuration, or of
hatchling defaults, that would ship repository tooling files again.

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

import sys
import tarfile

# Module version
__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# Documentation strings format
__docformat__ = "restructuredtext en"

#: Top-level entries allowed in the sdist: the only-include list of
#: pyproject.toml, plus the files hatchling always adds
ALLOWED_ENTRIES = {
    "pelix",
    "tests",
    "samples",
    "docs",
    "README.rst",
    "LICENSE",
    "pyproject.toml",
    ".gitignore",
    "PKG-INFO",
}


def main() -> int:
    """
    Script entry point: checks every sdist given as argument

    :return: The exit code of the script
    """
    if len(sys.argv) < 2:
        print("Usage: check_sdist.py <sdist.tar.gz>...", file=sys.stderr)
        return 2

    unexpected: set[str] = set()
    for path in sys.argv[1:]:
        with tarfile.open(path) as archive:
            for name in archive.getnames():
                # Entries are prefixed by the "<name>-<version>/" root folder
                parts = name.split("/", 2)
                if len(parts) > 1 and parts[1] not in ALLOWED_ENTRIES:
                    unexpected.add(f"{path}: {parts[1]}")

    if unexpected:
        for entry in sorted(unexpected):
            print(f"::error::Unexpected entry in the sdist: {entry}", file=sys.stderr)
        return 1

    print("The sdist only holds the expected entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
