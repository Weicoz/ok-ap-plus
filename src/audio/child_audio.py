"""Relay child-session game PCM over the existing authenticated agent connection."""

from __future__ import annotations

from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from threading import Event, Lock, Thread
from time import perf_counter
from uuid import uuid4

import pywintypes
import win32api
import win32con
import win32event
import win32process
import win32security
from ok.child_session.protocol import project_key

from src.audio.matching import AudioPacket
from src.audio.wasapi import capture_process

_LEASE = 1.0
_MAX_PACKETS = 32  # Normally 320 ms; the sender drops old packets on a stalled host.


def _user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        win32api.CloseHandle(token)


def _permission_name(project_dir: str, token: str) -> str:
    return f"Global\\ok-ap-combat-audio-{project_key(project_dir)}-{token}"


@contextmanager
def allow_child_audio(project_dir: str) -> Generator[str, None, None]:
    """Hold a per-listener permission event across Windows sessions."""
    token = uuid4().hex
    user = _user_sid()
    acl = win32security.ACL()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, win32event.EVENT_ALL_ACCESS, user)
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorOwner(user, False)
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    event = win32event.CreateEvent(attributes, True, False, _permission_name(project_dir, token))
    try:
        yield token
    finally:
        try:
            win32event.SetEvent(event)
        finally:
            win32api.CloseHandle(event)


def _open_permission(project_dir: str, token: str) -> int | None:
    try:
        event = win32event.OpenEvent(
            win32con.SYNCHRONIZE | win32con.READ_CONTROL, False, _permission_name(project_dir, token)
        )
    except pywintypes.error:
        return None
    try:
        descriptor = win32security.GetSecurityInfo(
            event, win32security.SE_KERNEL_OBJECT, win32security.OWNER_SECURITY_INFORMATION
        )
        if (
            descriptor.GetSecurityDescriptorOwner() == _user_sid()
            and win32event.WaitForSingleObject(event, 0) == win32event.WAIT_TIMEOUT
        ):
            return event
    except pywintypes.error:
        pass
    win32api.CloseHandle(event)
    return None


class _CaptureLease:
    def __init__(self, token: str, hwnd: int, pid: int, permission: int):
        self.token = token
        self.permission = permission
        self.hwnd = hwnd
        self.pid = pid
        self.deadline = perf_counter() + _LEASE
        self.stop = Event()
        self.error: str | None = None
        self._lock = Lock()
        self._packets: deque[AudioPacket] = deque(maxlen=_MAX_PACKETS)
        self._dropped = False
        self.worker = Thread(target=self._run, name="ChildSessionAudio", daemon=True)

    def _run(self) -> None:
        try:
            capture_process(self.pid, self.expired, self._push)
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
        finally:
            self.stop.set()

    def expired(self) -> bool:
        return (
            self.stop.is_set()
            or perf_counter() >= self.deadline
            or win32event.WaitForSingleObject(self.permission, 0) != win32event.WAIT_TIMEOUT
        )

    def _push(self, packet: AudioPacket) -> None:
        with self._lock:
            self._dropped |= len(self._packets) == _MAX_PACKETS
            self._packets.append(packet)

    def drain(self):
        with self._lock:
            packets = list(self._packets)
            dropped = self._dropped
            self._packets.clear()
            self._dropped = False
        headers = [
            (len(packet.pcm), packet.started_at, packet.discontinuity or (dropped and i == 0))
            for i, packet in enumerate(packets)
        ]
        estimated = [i for i, packet in enumerate(packets) if not packet.timestamp_reliable]
        timestamps = {"estimated_timestamps": estimated} if estimated else {}
        return {"packets": headers, **timestamps}, b"".join(packet.pcm for packet in packets)


class ChildAudioRelay:
    def __init__(self, window, session_id: int, project_dir: str):
        self._window = window
        self._project_dir = project_dir
        self._session_id = session_id
        self._lease: _CaptureLease | None = None

    def read(self, token):
        """Called serially by the agent; the capture thread owns the WASAPI client."""
        from ok.child_session.win_api import process_session_id

        hwnd = self._window.hwnd
        if not hwnd:
            self.close()
            return {"error": "Game window not found in the child session"}, None
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        lease = self._lease
        if lease is None or lease.token != token:
            if lease is not None and not lease.expired():
                return {"error": "Child-session audio already has an active listener"}, None
            if process_session_id(pid) != self._session_id:
                return {"error": "Game window is outside the child session"}, None
            permission = _open_permission(self._project_dir, token)
            if permission is None:
                return {"error": "Child-session audio is not enabled for this listener"}, None
            self.close()
            lease = self._lease = _CaptureLease(token, hwnd, pid, permission)
            lease.worker.start()
        elif (lease.hwnd, lease.pid) != (hwnd, pid):
            self.close()
            return {"error": "Child-session game window changed"}, None
        if lease.expired():
            self.close(token)
            return {"error": lease.error or "Child-session audio capture stopped"}, None
        lease.deadline = perf_counter() + _LEASE
        return lease.drain()

    def close(self, token=None) -> None:
        lease = self._lease
        if lease is not None and (token is None or token == lease.token):
            lease.stop.set()
            self._lease = None
