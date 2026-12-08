#!/usr/bin/env python
# -- Content-Encoding: UTF-8 --
"""
Tests the log service

:author: Thomas Calmant
"""

import logging
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import pelix.framework
import pelix.misc
from pelix.ipopo.constants import use_ipopo
from pelix.misc.log import LOG_DEBUG, LOG_ERROR, LOG_INFO, LOG_WARNING
from tests.ipopo.test_lock_order import run_isolated

# ------------------------------------------------------------------------------

__version_info__ = (3, 3, 0)
__version__ = ".".join(str(x) for x in __version_info__)

# A thread logs while another one installs a bundle which logs when imported, i.e. under the bundles
# lock. The filter holds the importing thread until the other one holds the lock of the handler. The
# handler looks for the bundle of the record of that one
INSTALL_SCRIPT = """
import logging
log_bundle = ctx.install_bundle("pelix.misc.log")
log_bundle.start()
handler = next(h for h in logging.getLogger().handlers if type(h).__name__ == "LogServiceFactory")
importing = threading.Event()
handler_locked = threading.Event()

class SignalingLock:
    def __init__(self, lock):
        self.lock = lock
    def acquire(self):
        self.lock.acquire()
        if threading.current_thread().name == "logger":
            handler_locked.set()
    def release(self):
        self.lock.release()
    def __enter__(self):
        self.acquire()
    def __exit__(self, *args):
        self.release()

def hold_import(record):
    if record.name == "logs_at_import":
        importing.set()
        wait_interleaved(handler_locked)
    return True

def log():
    wait_interleaved(importing)
    logging.getLogger("other").warning("during")

handler.lock = SignalingLock(handler.lock)
handler.addFilter(hold_import)
join_all([thread(ctx.install_bundle, "logs_at_import", sys.argv[1]), thread(log, name="logger")])
bundle = fw.get_bundle_by_name("logs_at_import")
check(bundle is not None and bundle.get_symbolic_name() == "logs_at_import", f"found {bundle}")
bundle.uninstall()
check(fw.get_bundle_by_name("logs_at_import") is None, "uninstalled bundle found")
fw.stop()
print("OK")
"""

# ------------------------------------------------------------------------------


class LogServiceTest(unittest.TestCase):
    """
    Tests the log service
    """

    def setUp(self):
        """
        Prepares a framework and a registers a service to export
        """
        # Create the framework
        self.framework = pelix.framework.create_framework(("pelix.ipopo.core", "pelix.misc.log"))
        self.framework.start()

        # Get the service
        self.logger = self._get_logger()
        self.reader = self._get_reader()

        # Setup logging level
        logging.getLogger().setLevel(logging.INFO)

    def tearDown(self):
        """
        Cleans up for next test
        """
        # Stop the framework
        pelix.framework.FrameworkFactory.delete_framework(self.framework)

    def _get_logger(self) -> pelix.misc.LogService:
        """
        Returns the log service
        """
        context = self.framework.get_bundle_context()
        ref = context.get_service_reference(pelix.misc.LogService)
        assert ref is not None
        return context.get_service(ref)

    def _get_reader(self) -> pelix.misc.LogReader:
        """
        Returns the log reader service
        """
        context = self.framework.get_bundle_context()
        ref = context.get_service_reference(pelix.misc.LogReader)
        assert ref is not None
        return context.get_service(ref)

    def test_log(self):
        """
        Basic tests for the log service
        """
        # Try to log at various log levels
        prev_logs = []
        for level, osgi_level in (
            (logging.DEBUG, LOG_DEBUG),
            (logging.INFO, LOG_INFO),
            (logging.WARNING, LOG_WARNING),
            (logging.ERROR, LOG_ERROR),
            (logging.CRITICAL, LOG_ERROR),
        ):
            # Log at the expected level
            self.logger.log(level, logging.getLevelName(level))

            # Get new logs
            new_logs = self.reader.get_log()
            latest = new_logs[-1]

            # Check time stamp
            self.assertLessEqual(latest.time, time.time() + 0.5, "Log in future")
            self.assertGreaterEqual(latest.time, time.time() - 10, "Log too far in past")

            # Check stored info
            self.assertEqual(latest.level, level, "Wrong log level")
            self.assertEqual(latest.osgi_level, osgi_level, "Wrong OSGi log level")
            self.assertEqual(latest.message, logging.getLevelName(level), "Wrong log message")
            self.assertIs(latest.bundle, self.framework, "No bundle info")
            self.assertIsNone(latest.exception, "Unexpected exception data")
            self.assertIsNone(latest.reference, "Unexpected reference data")

            # Compare list (not tuples)
            new_logs = list(new_logs)
            self.assertListEqual(new_logs, prev_logs + [latest], "Logs list changed")
            prev_logs = new_logs

    def test_logging(self):
        """
        Tests if logs made with the logging are handled
        """
        # Debug logs aren't taken into account
        logging.debug("Some log message at %s", logging.getLevelName(logging.DEBUG))  # noqa: LOG015
        self.assertListEqual(list(self.reader.get_log()), [], "Debug message logged")

        # Try to log at various log levels
        prev_logs = []
        for level, osgi_level in (
            (logging.INFO, LOG_INFO),
            (logging.WARNING, LOG_WARNING),
            (logging.ERROR, LOG_ERROR),
            (logging.CRITICAL, LOG_ERROR),
        ):
            # Log at the expected level
            logging.log(level, "Some log message at %s", logging.getLevelName(level))  # noqa: LOG015

            # Get new logs
            new_logs = self.reader.get_log()
            latest = new_logs[-1]

            # Check time stamp
            self.assertLessEqual(latest.time, time.time() + 0.5, "Log in future")
            self.assertGreaterEqual(latest.time, time.time() - 10, "Log too far in past")

            # Check stored info
            self.assertEqual(latest.level, level, "Wrong log level")
            self.assertEqual(latest.osgi_level, osgi_level, "Wrong OSGi log level")
            self.assertIn(logging.getLevelName(level), latest.message, "Wrong log message")
            self.assertIsNone(latest.bundle, "Unexpected bundle info")
            self.assertIsNone(latest.exception, "Unexpected exception data")
            self.assertIsNone(latest.reference, "Unexpected reference data")

            # Check string representation
            self.assertIn(logging.getLevelName(level), str(latest))

            # Compare list (not tuples)
            new_logs = list(new_logs)
            self.assertListEqual(new_logs, prev_logs + [latest], "Logs list changed")
            prev_logs = new_logs

    def test_logging_filter_level(self):
        """
        Tests the change of filter for the logging handler
        """
        for filter_level in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR):
            for int_level in (True, False):
                # Restart the framework
                self.tearDown()
                self.setUp()

                # Ensure logging emits all records
                logging.getLogger().setLevel(logging.DEBUG)

                # Change the framework property and reload the log service
                if int_level:
                    self.framework.add_property(pelix.misc.PROPERTY_LOG_LEVEL, filter_level)
                else:
                    self.framework.add_property(
                        pelix.misc.PROPERTY_LOG_LEVEL, logging.getLevelName(filter_level)
                    )

                self.framework.get_bundle_by_name("pelix.misc.log").update()  # type: ignore
                self.logger = self._get_logger()
                self.reader = self._get_reader()

                # Log for each level
                for level in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR):
                    # Log something
                    logging.log(level, "Some log at %s", logging.getLevelName(level))  # noqa: LOG015

                    try:
                        latest = self.reader.get_log()[-1]
                        if level >= filter_level:
                            self.assertIn(logging.getLevelName(level), latest.message)
                    except IndexError:
                        if level >= filter_level:
                            self.fail("Missing a log matching the filter")

        # Try with invalid levels, default level is INFO
        filter_level = logging.INFO
        for invalid in (None, "", "deb", "ug", "foobar", {1: 2}, [1, 2]):
            # Restart the framework
            self.tearDown()
            self.setUp()

            # Change the framework property and reload the log service
            self.framework.add_property(pelix.misc.PROPERTY_LOG_LEVEL, invalid)

            self.framework.get_bundle_by_name("pelix.misc.log").update()  # type: ignore
            self.logger = self._get_logger()
            self.reader = self._get_reader()

            # Log for each level
            for level in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR):
                # Log something
                logging.log(level, "Some log at %s", logging.getLevelName(level))  # noqa: LOG015

                try:
                    latest = self.reader.get_log()[-1]
                    if level >= filter_level:
                        self.assertIn(logging.getLevelName(level), latest.message)
                except IndexError:
                    if level >= filter_level:
                        self.fail("Missing a log matching the filter")

    def test_listener(self):
        """
        Tests when log listeners are notified
        """
        entries = []

        # Prepare the listener
        class Listener(pelix.misc.LogListener):
            def logged(self, entry):
                entries.append(entry)

        listener = Listener()

        # Register it twice
        self.reader.add_log_listener(listener)
        self.reader.add_log_listener(listener)

        # Also, check with a null log listener
        self.reader.add_log_listener(None)

        # Log something
        self.logger.log(logging.WARNING, "Some log")

        # Get the log entry through the service
        latest = self.reader.get_log()[-1]

        # Compare with what we stored
        self.assertListEqual(entries, [latest], "Bad content for the listener")

        # Clean up
        del entries[:]

        # Unregister the listener once
        self.reader.remove_log_listener(listener)

        # Log something
        self.logger.log(logging.WARNING, "Some log")

        # Nothing must have been logged
        self.assertListEqual(entries, [], "Something has been logged")

        # Nothing must happen if we unregister the listener twice
        self.reader.remove_log_listener(listener)
        self.reader.remove_log_listener(None)

    def test_bad_listener(self):
        """
        Tests a listener raising an exception
        """

        # Prepare the listener
        class GoodListener:
            def __init__(self):
                self.entries = []

            def logged(self, entry):
                self.entries.append(entry)
                raise OSError("Something went wrong")

        class BadListener(GoodListener):
            def logged(self, entry):
                super(BadListener, self).logged(entry)
                raise OSError("Something went wrong")

        good1 = GoodListener()
        bad = GoodListener()
        good2 = GoodListener()

        # Register listeners
        self.reader.add_log_listener(good1)
        self.reader.add_log_listener(bad)
        self.reader.add_log_listener(good2)

        # Log something
        self.logger.log(logging.WARNING, "Some log")

        # Get the log entry through the service
        latest = self.reader.get_log()[-1]

        self.assertEqual(latest.level, logging.WARNING)
        for listener in (good1, bad, good2):
            self.assertIs(latest, listener.entries[-1], "Entry not kept")

    def test_reference(self):
        """
        Tests the service reference handling in logs
        """
        # Register a service, with the Framework context
        context = self.framework.get_bundle_context()
        svc_reg = context.register_service("test.svc", object(), {})
        svc_ref = svc_reg.get_reference()

        # Log something
        self.logger.log(logging.WARNING, "Some text", reference=svc_ref)

        # Check what has been stored
        latest = self.reader.get_log()[-1]
        self.assertIs(latest.reference, svc_ref, "Wrong service reference")
        self.assertIs(latest.bundle, self.framework, "Wrong bundle found")

        # Log with wrong references
        for wrong_ref in (None, object(), svc_reg):
            self.logger.log(logging.WARNING, "Some text", reference=wrong_ref)

            latest = self.reader.get_log()[-1]
            self.assertIsNone(latest.reference, "Non-None service reference")
            self.assertIs(latest.bundle, self.framework, "No bundle info")

    def test_bundle(self):
        """
        Tests the detection of the calling bundle
        """
        # Install a test bundle
        context = self.framework.get_bundle_context()
        bnd = context.install_bundle("tests.misc.log_bundle")
        module = bnd.get_module()
        bnd.start()

        # Instantiate a test component
        with use_ipopo(context) as ipopo:
            comp = ipopo.instantiate(module.SIMPLE_FACTORY, "test.log", {})

        # Log something
        comp.log(logging.WARNING, "Some log")

        # Check the bundle
        latest = self.reader.get_log()[-1]
        self.assertIs(latest.bundle, bnd, "Wrong bundle found")

        # Check if the bundle in the string representation
        self.assertIn(bnd.get_symbolic_name(), str(latest))

        # Remove the name of the module: this should not mess with the result
        comp.remove_name()

        # Log something
        comp.log(logging.WARNING, "Some log")

        # Check the bundle
        latest = self.reader.get_log()[-1]
        self.assertIs(latest.bundle, bnd, "Wrong bundle found")

        # A record of the logging module belongs to the bundle named as its logger
        comp.log_record(logging.WARNING, "Some record")
        latest = self.reader.get_log()[-1]
        self.assertIs(latest.bundle, bnd, "Wrong bundle found")

        # Call from the framework
        self.logger.log(logging.WARNING, "final log")
        latest = self.reader.get_log()[-1]
        self.assertIs(latest.bundle, self.framework, "Wrong bundle")

    def test_logging_during_install(self):
        """
        Tests that logging doesn't wait for the installation of a bundle
        """
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "logs_at_import.py").write_text(
                "import logging\nlogging.getLogger(__name__).warning('imported')\n", encoding="utf-8"
            )
            self.assertEqual(run_isolated(INSTALL_SCRIPT, folder), "OK")

    def test_exception(self):
        """
        Tests the exception information
        """
        try:
            raise ValueError("Some error")
        except ValueError:
            self.logger.log(logging.ERROR, "Error!", sys.exc_info())

        latest = self.reader.get_log()[-1]
        assert latest.exception is not None
        self.assertTrue(isinstance(latest.exception, tuple), "Exception info must be a tuple")
        self.assertEqual(len(latest.exception), 3, "Invalid exception format")
        for i in range(3):
            self.assertIsNotNone(latest.exception[i])

    def test_logging_exception(self):
        """
        Tests that the exception of a standard logging record is kept
        """
        try:
            raise ValueError("Some error")
        except ValueError:
            logging.getLogger("test.log").exception("Failed")

        latest = self.reader.get_log()[-1]
        assert latest.exception is not None
        self.assertIs(latest.exception[0], ValueError)
        self.assertIn("ValueError: Some error", str(latest))

        # The logger name is kept, also as the name of the record
        self.assertEqual(latest.logger_name, "test.log")
        self.assertEqual(latest.to_record().name, "test.log")

    def test_to_record_formatter(self):
        """
        Tests that an entry can be rendered by a standard formatter
        """
        self.logger.log(logging.WARNING, "formatted")
        record = self.reader.get_log()[-1].to_record()
        self.assertEqual(logging.Formatter("%(levelname)s|%(message)s").format(record), "WARNING|formatted")
        # Given to the log service: no logger
        self.assertIsNone(self.reader.get_log()[-1].logger_name)

    def test_stream(self):
        """
        Tests the log stream: history, bound, live feed and close
        """
        self.logger.log(logging.INFO, "old")

        for history in (False, True):
            with self.subTest(history=history), self.reader.stream(history=history) as stream:
                expected = [e.message for e in self.reader.get_log()] if history else []
                self.logger.log(logging.INFO, "a")
                self.logger.log(logging.INFO, "b")
                expected += ["a", "b"]
                self.assertEqual([stream.get(1).message for _ in expected], expected)
                self.assertIsNone(stream.get(0.01))

        # Bounded: the oldest entries are discarded
        with self.reader.stream(max_size=2) as stream:
            for i in range(5):
                self.logger.log(logging.INFO, f"m{i}")
            self.assertEqual([stream.get(0).message, stream.get(0).message], ["m3", "m4"])

        # Closed: iteration ends and no new entry arrives
        stream = self.reader.stream()
        threading.Timer(0.1, stream.close).start()
        self.assertEqual(list(stream), [])
        self.logger.log(logging.INFO, "after")
        self.assertIsNone(stream.get(0.01))
