"""Windows WASAPI process loopback. Open the client on a dedicated COM MTA thread."""

from __future__ import annotations

import ctypes as ct
import sys
from contextlib import suppress
from ctypes import HRESULT, wintypes
from threading import Event
from time import perf_counter
from typing import TYPE_CHECKING

import comtypes
import numpy as np
import win32api
import win32event
from comtypes import COMMETHOD, GUID, COMObject, IUnknown
from pycaw.api.audioclient import IAudioClient
from pycaw.api.audioclient.depend import WAVEFORMATEX as PycawWaveFormat

from src.audio.matching import SAMPLE_RATE, AudioPacket

if TYPE_CHECKING:
    from collections.abc import Callable

# Windows SDK ABI. See Microsoft's Application Loopback Audio Capture sample.
_STREAM_FLAGS = 0x00020000 | 0x00040000 | 0x80000000  # loopback, event callback, autoconvert PCM
_DISCONTINUITY, _SILENT, _TIMESTAMP_ERROR = 1, 2, 4


class _ProcessActivation(ct.Structure):
    _fields_ = [
        ("activation_type", ct.c_int),
        ("pid", wintypes.DWORD),
        ("mode", ct.c_int),
    ]


class _Blob(ct.Structure):
    _fields_ = [("size", wintypes.ULONG), ("data", ct.c_void_p)]


class _PropVariant(ct.Structure):
    _fields_ = [("vt", wintypes.WORD), ("reserved", wintypes.WORD * 3), ("blob", _Blob)]


class _WaveFormat(ct.Structure):
    _pack_ = 1
    _fields_ = [
        ("tag", wintypes.WORD),
        ("channels", wintypes.WORD),
        ("sample_rate", wintypes.DWORD),
        ("bytes_per_second", wintypes.DWORD),
        ("block_align", wintypes.WORD),
        ("bits_per_sample", wintypes.WORD),
        ("extra_size", wintypes.WORD),
    ]


class _CaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD(
            [],
            HRESULT,
            "GetBuffer",
            (["out"], ct.POINTER(ct.c_void_p), "data"),
            (["out"], ct.POINTER(wintypes.UINT), "frames"),
            (["out"], ct.POINTER(wintypes.DWORD), "flags"),
            (["out"], ct.POINTER(ct.c_uint64), "device_position"),
            (["out"], ct.POINTER(ct.c_uint64), "qpc_position"),
        ),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], wintypes.UINT, "frames")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], ct.POINTER(wintypes.UINT), "frames")),
    ]


class _ActivationOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [
        COMMETHOD(
            [],
            HRESULT,
            "GetActivateResult",
            (["out"], ct.POINTER(HRESULT), "result"),
            (["out"], ct.POINTER(ct.POINTER(IUnknown)), "interface"),
        ),
    ]


class _CompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [COMMETHOD([], HRESULT, "ActivateCompleted", (["in"], ct.POINTER(_ActivationOperation), "operation"))]


class _AgileObject(IUnknown):
    _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
    _methods_ = []


class _Completion(COMObject):
    _com_interfaces_ = [_CompletionHandler, _AgileObject]

    def __init__(self, pid: int):
        super().__init__()
        self.done = Event()
        self.params = _ProcessActivation(1, pid, 0)  # process loopback, include target tree
        self.variant = _PropVariant(65, blob=_Blob(ct.sizeof(self.params), ct.addressof(self.params)))  # VT_BLOB
        self.client = None
        self.failure = ""

    def _CompletionHandler_ActivateCompleted(self, this, operation):
        try:
            result, interface = operation.GetActivateResult()
            if result < 0:
                self.failure = f"WASAPI process loopback activation returned 0x{result & 0xFFFFFFFF:08X}"
            elif interface:
                self.client = interface.QueryInterface(IAudioClient)
        except Exception as exc:
            self.failure = str(exc)
        finally:
            self.done.set()
        return 0


def _activate(pid: int, stopped: Callable[[], bool]):
    activate = ct.WinDLL("mmdevapi.dll").ActivateAudioInterfaceAsync
    activate.restype = HRESULT
    activate.argtypes = (
        wintypes.LPCWSTR,
        ct.POINTER(GUID),
        ct.POINTER(_PropVariant),
        ct.POINTER(_CompletionHandler),
        ct.POINTER(ct.POINTER(_ActivationOperation)),
    )
    completion = _Completion(pid)
    operation = ct.POINTER(_ActivationOperation)()
    activate(
        "VAD\\Process_Loopback",
        ct.byref(IAudioClient._iid_),
        ct.byref(completion.variant),
        completion,
        ct.byref(operation),
    )
    deadline = perf_counter() + 4
    while not completion.done.wait(0.025):
        if stopped():
            return None
        if perf_counter() >= deadline:
            raise TimeoutError("WASAPI process loopback activation timed out")
    if not completion.client:
        raise OSError(completion.failure or "WASAPI process loopback did not supply an audio client")
    return completion.client


def _capture_packets(pid: int, stopped: Callable[[], bool], push: Callable[[AudioPacket], None]) -> None:
    client = _activate(pid, stopped)
    if client is None or stopped():
        return
    fmt = _WaveFormat(1, 2, SAMPLE_RATE, 4 * SAMPLE_RATE, 4, 16, 0)
    # Pycaw's interface has the correct ABI, but its WAVEFORMATEX uses WORD for the sample rate.
    client.Initialize(0, _STREAM_FLAGS, 200_000, 0, ct.cast(ct.byref(fmt), ct.POINTER(PycawWaveFormat)), None)
    event = win32event.CreateEvent(None, False, False, None)
    try:
        client.SetEventHandle(int(event))
        capture = client.GetService(ct.byref(_CaptureClient._iid_)).QueryInterface(_CaptureClient)
        client.Start()
        try:
            while not stopped():
                if not capture.GetNextPacketSize():
                    win32event.WaitForSingleObject(event, 20)
                    continue
                ptr, frames, flags, _, qpc = capture.GetBuffer()
                try:
                    if flags & _SILENT or not ptr:
                        pcm = bytes(frames * 2)
                    else:
                        stereo = np.frombuffer(ct.string_at(ptr, frames * 4), dtype="<i2").reshape(-1, 2)
                        pcm = (stereo.sum(axis=1, dtype=np.int32) // 2).astype("<i2").tobytes()
                finally:
                    capture.ReleaseBuffer(frames)
                if frames:
                    timestamp_reliable = bool(qpc) and not (flags & _TIMESTAMP_ERROR)
                    started_at = qpc / 10_000_000 if timestamp_reliable else perf_counter() - frames / SAMPLE_RATE
                    push(AudioPacket(pcm, started_at, bool(flags & _DISCONTINUITY), timestamp_reliable))
        finally:
            with suppress(Exception):
                client.Stop()
    finally:
        win32api.CloseHandle(event)


def capture_process(pid: int, stopped: Callable[[], bool], push: Callable[[AudioPacket], None]) -> None:
    """Read only the selected process tree's rendered audio, at the source session."""
    if sys.getwindowsversion().build < 20348:
        raise OSError("WASAPI process loopback requires Windows build 20348 or later")
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    try:
        _capture_packets(pid, stopped, push)
    finally:
        comtypes.CoUninitialize()
