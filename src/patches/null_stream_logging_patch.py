"""Guard logging.StreamHandler.emit against stream=None in consoleless/MCP runs.

Under ``pythonw.exe`` (no console), ``sys.stdout`` and ``sys.stderr`` are ``None``.
``ok.util.logger.config_logger`` skips console handlers, but third-party packages
such as ``mcp.server.mcpserver.utilities.logging.configure_logging()`` call
``logging.StreamHandler()`` with default ``stream=sys.stderr`` (``None``) and attach
it to the root logger. When ``ok.core.code_runner.capture_output`` later installs
a routing ``sys.stderr`` for MCP ``run.log``, every propagated ``ok`` log record
hits ``None.write()`` and dumps a multi-line ``--- Logging error ---`` traceback
into ``run.log``.

Re-verify on ok-script / mcp SDK upgrades.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import wraps
from typing import Protocol, cast

_PATCH_INSTALLED = False


class _PatchableStreamHandler(Protocol):
    emit: Callable[..., None]


def install_null_stream_logging_patch() -> None:
    """Skip StreamHandler.emit when its bound stream is None."""
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    original_emit = logging.StreamHandler.emit

    @wraps(original_emit)
    def _safe_emit(self: logging.StreamHandler, record: logging.LogRecord) -> None:
        if self.stream is None:
            return
        original_emit(self, record)

    cast(_PatchableStreamHandler, logging.StreamHandler).emit = _safe_emit
    _PATCH_INSTALLED = True
