"""Bind the audio listener to the current Windows game connection."""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, suppress
from time import sleep

import pywintypes
import win32process
from ok.child_session.client import AgentClient
from ok.child_session.protocol import AgentError

from src.audio.child_audio import allow_child_audio
from src.audio.listener import AudioListener
from src.audio.matching import AudioPacket, AudioTemplate
from src.audio.wasapi import capture_process
from src.interaction.child_session import is_child_session_window
from src.interaction.cloud_game import CloudCapture


def _child_source(project_dir, token: str, stopped, push) -> None:
    # Keep audio RPCs off the connection used for frames and input.
    client = AgentClient(project_dir)
    attempted_read = False
    try:
        while not stopped():
            attempted_read = True
            reply, payload = client.request("audio_read", listener=token)
            offset = 0
            estimated = set(reply.get("estimated_timestamps", ()))
            for i, (size, started_at, discontinuity) in enumerate(reply["packets"]):
                end = offset + size
                if size <= 0 or size % 2 or end > len(payload):
                    raise ValueError("Invalid child-session audio packet")
                push(AudioPacket(payload[offset:end], started_at, discontinuity, i not in estimated))
                offset = end
            if offset != len(payload):
                raise ValueError("Invalid child-session audio payload length")
            # The agent bounds this buffer and expires the capture if polling stops.
            sleep(0.02)
    finally:
        if attempted_read:
            with suppress(AgentError, OSError):
                client.call("audio_stop", listener=token)
        client.close()


def _window_pid(hwnd: int) -> int:
    if hwnd:
        with suppress(OSError, pywintypes.error):
            return win32process.GetWindowThreadProcessId(hwnd)[1]
    return 0


@contextmanager
def game_audio_listener(device, templates: tuple[AudioTemplate, ...]) -> Generator[AudioListener | None, None, None]:
    """Capture only the connected game, locally or at its child-session agent."""
    capture = device.capture_method
    window = getattr(capture, "hwnd_window", None)
    child = is_child_session_window(window)
    client = device.child_session_client() if child else None
    hwnd = 0 if child else getattr(window, "hwnd", 0)
    pid = _window_pid(hwnd) if capture is not None and not isinstance(capture, CloudCapture) else 0

    def valid():
        return (
            device.capture_method is capture
            and getattr(capture, "hwnd_window", None) is window
            and (not pid or (getattr(window, "hwnd", 0) == hwnd and _window_pid(hwnd) == pid))
        )

    with ExitStack() as permission:
        token = None
        if client is not None:
            try:
                token = permission.enter_context(allow_child_audio(client.project_dir))
            except pywintypes.error as exc:
                logging.getLogger(__name__).warning("Could not authorize child-session audio: %s", exc)
                yield None
                return

        def source(stopped, push):
            if client is not None and token is not None:
                _child_source(client.project_dir, token, stopped, push)
            elif pid:
                capture_process(pid, stopped, push)
            else:
                raise OSError("Audio capture requires a connected local or child-session Windows game")

        with AudioListener(templates, source, valid=valid) as listener:
            try:
                yield listener
            finally:
                # Revoke capture even when the source is still blocked in an old RPC.
                permission.close()
