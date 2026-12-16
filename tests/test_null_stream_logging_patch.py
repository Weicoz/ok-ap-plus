import io
import logging
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from ok.core.code_runner import capture_output
from ok.util.logger import Logger

from src.patches import null_stream_logging_patch


class TestNullStreamLoggingPatch(unittest.TestCase):
    def setUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(null_stream_logging_patch, "_PATCH_INSTALLED", False))
        raw_emit = logging.StreamHandler.emit
        while hasattr(raw_emit, "__wrapped__"):
            raw_emit = raw_emit.__wrapped__
        self.patches.enter_context(patch.object(logging.StreamHandler, "emit", raw_emit))

    def test_install_is_idempotent(self):
        null_stream_logging_patch.install_null_stream_logging_patch()
        installed = logging.StreamHandler.emit
        null_stream_logging_patch.install_null_stream_logging_patch()
        self.assertIs(installed, logging.StreamHandler.emit)

    def test_consoleless_mcp_root_stream_handler_does_not_spam_capture_output(self):
        null_stream_logging_patch.install_null_stream_logging_patch()

        root = logging.getLogger()
        original_handlers = list(root.handlers)
        self.addCleanup(setattr, root, "handlers", original_handlers)

        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            null_handler = logging.StreamHandler()
            self.assertIsNone(null_handler.stream)
            root.handlers = [null_handler]

            captured: list[str] = []
            log = Logger.get_logger("TestNullStream")
            with capture_output(captured.append):
                log.info("mill step ok")

        output = "".join(captured)
        self.assertIn("TestNullStream:mill step ok", output)
        self.assertNotIn("Logging error", output)
        self.assertNotIn("AttributeError", output)

    def test_valid_stream_handler_and_delayed_file_handler_still_write(self):
        null_stream_logging_patch.install_null_stream_logging_patch()

        buffer = io.StringIO()
        stream_handler = logging.StreamHandler(buffer)
        record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello stream", (), None)
        stream_handler.emit(record)
        self.assertIn("hello stream", buffer.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "delayed.log"
            file_handler = logging.FileHandler(log_path, encoding="utf-8", delay=True)
            try:
                self.assertIsNone(file_handler.stream)
                file_handler.emit(record)
                file_handler.flush()
            finally:
                file_handler.close()
            self.assertIn("hello stream", log_path.read_text(encoding="utf-8"))

    def test_mcp_configure_logging_under_none_stdio_is_safe(self):
        from mcp.server.mcpserver.utilities.logging import configure_logging

        null_stream_logging_patch.install_null_stream_logging_patch()

        root = logging.getLogger()
        original_handlers = list(root.handlers)
        original_level = root.level
        self.addCleanup(setattr, root, "handlers", original_handlers)
        self.addCleanup(root.setLevel, original_level)

        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            root.handlers = []
            configure_logging("INFO")
            captured: list[str] = []
            log = Logger.get_logger("TestMcpLogging")
            with capture_output(captured.append):
                log.info("mcp run_code step ok")

        output = "".join(captured)
        self.assertIn("TestMcpLogging:mcp run_code step ok", output)
        self.assertNotIn("Logging error", output)
        self.assertNotIn("AttributeError", output)


if __name__ == "__main__":
    unittest.main()
