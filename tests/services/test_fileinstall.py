#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the FileInstall service

:author: Thomas Calmant
"""

import contextlib
import os
import queue
import shutil
import tempfile
import unittest
from collections.abc import Generator, Iterable
from typing import Any, cast
from unittest import mock

import pelix.framework
from pelix import services

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# ------------------------------------------------------------------------------


class Listener:
    """
    Records the folder changes
    """

    def __init__(self) -> None:
        self.changes: queue.Queue[tuple[set[str], set[str], set[str]]] = queue.Queue()

    def folder_change(
        self, folder: str, added: Iterable[str], updated: Iterable[str], deleted: Iterable[str]
    ) -> None:
        self.changes.put((set(added), set(updated), set(deleted)))


class FileInstallTest(unittest.TestCase):
    """
    Tests the FileInstall service
    """

    def setUp(self) -> None:
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)

        self.framework = pelix.framework.create_framework(("pelix.ipopo.core", "pelix.services.fileinstall"))
        self.framework.start()
        self.addCleanup(pelix.framework.FrameworkFactory.delete_framework, self.framework)

        context = self.framework.get_bundle_context()
        svc_ref = context.get_service_reference(services.FileInstall)
        assert svc_ref is not None
        self.fileinstall = context.get_service(svc_ref)
        cast(Any, self.fileinstall)._poll_time = 0.05

    def _write(self, name: str) -> str:
        """
        Writes a file in the watched folder
        """
        path = os.path.join(self.folder, name)
        with open(path, "w") as filep:
            filep.write(name)
        return path

    @contextlib.contextmanager
    def _unreadable(self) -> Generator[None]:
        path = self._write("bad.txt")
        os.chmod(path, 0)
        try:
            yield
        finally:
            os.chmod(path, 0o600)

    @contextlib.contextmanager
    def _vanishing(self) -> Generator[None]:
        # Removed between the listing of the folder and the reading of the file
        getmtime = os.path.getmtime

        def failing_getmtime(path: Any) -> float:
            if os.path.basename(path) == "bad.txt":
                raise FileNotFoundError(path)
            return getmtime(path)

        self._write("bad.txt")
        with mock.patch("os.path.getmtime", failing_getmtime):
            yield

    @contextlib.contextmanager
    def _unlistable(self) -> Generator[None]:
        # Folder removed between the test of its existence and its listing
        listdir = os.listdir

        def failing_listdir(path: Any) -> list[str]:
            if path == self.folder:
                raise FileNotFoundError(path)
            return listdir(path)

        with mock.patch("os.listdir", failing_listdir):
            yield
        self._write("bad.txt")

    def test_file_errors(self) -> None:
        """
        Tests that the folder is still watched after an error reading it or one of its files
        """
        for name, failure in (
            ("unreadable", self._unreadable),
            ("vanishing", self._vanishing),
            ("unlistable", self._unlistable),
        ):
            with self.subTest(name):
                if name == "unreadable" and (os.name != "posix" or os.geteuid() == 0):
                    self.skipTest("Needs a POSIX user subject to the file mode")

                for filename in os.listdir(self.folder):
                    os.remove(os.path.join(self.folder, filename))

                listener = Listener()
                self.fileinstall.add_listener(self.folder, cast(services.FileInstallListener, listener))
                try:
                    self._write("ok.txt")
                    self.assertEqual(listener.changes.get(timeout=5), ({"ok.txt"}, set(), set()))

                    # Let the watcher meet the error a few times
                    with failure(), self.assertRaises(queue.Empty):
                        listener.changes.get(timeout=0.3)

                    # Reported once readable, with the next new file
                    self._write("later.txt")
                    added: set[str] = set()
                    while added != {"bad.txt", "later.txt"}:
                        new_files, _, _ = listener.changes.get(timeout=5)
                        added.update(new_files)
                finally:
                    self.fileinstall.remove_listener(
                        self.folder, cast(services.FileInstallListener, listener)
                    )
