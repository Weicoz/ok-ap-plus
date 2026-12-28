"""Process checks shared by the desktop and the agent in its own Windows session."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable
from enum import Enum, auto

import psutil
from ok.child_session import win_api

PROCESS_START_GRACE = 10.0


class LaunchState(Enum):
    RUNNING = auto()
    STARTED = auto()
    PENDING = auto()
    FAILED = auto()


def game_running(session: int, names: Iterable[str], path: str | None) -> bool:
    """A client may be starting without a window or may hide its full path from us."""
    targets = {os.path.basename(name).casefold() for name in names if name}
    if path:
        targets.add(os.path.basename(path).casefold())
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if (proc.info["name"] or "").casefold() in targets and win_api.process_session_id(
                proc.info["pid"]
            ) == session:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return False


class SessionGame:
    """Serialize check + dispatch, including retries after a lost agent response."""

    def __init__(self, session: int):
        self.session = session
        self._lock = threading.Lock()
        self._pending_until = 0.0

    def ensure_started(self, names: Iterable[str], path: str | None, launch: Callable[[], bool]) -> LaunchState:
        with self._lock:
            if time.monotonic() < self._pending_until:
                return LaunchState.PENDING
            if game_running(self.session, names, path):
                return LaunchState.RUNNING
            if not launch():
                return LaunchState.FAILED
            # ShellExecute can return before the process is visible to psutil.
            self._pending_until = time.monotonic() + PROCESS_START_GRACE
            return LaunchState.STARTED

    def close(self, stop: Callable):
        with self._lock:
            result = stop()
            self._pending_until = 0.0
            return result
