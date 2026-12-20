"""An opt-in audio listener that can be polled from a frame-driven task."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from threading import Event, Lock, Thread
from time import perf_counter
from typing import Self

import numpy as np

from src.audio.matching import AudioMatch, AudioPacket, AudioTemplate, StreamMatcher

type CaptureSource = Callable[[Callable[[], bool], Callable[[AudioPacket], None]], None]


class AudioListener(AbstractContextManager):
    def __init__(
        self,
        templates: tuple[AudioTemplate, ...],
        source: CaptureSource,
        *,
        valid: Callable[[], bool] = lambda: True,
    ):
        self._matcher = StreamMatcher(templates)
        self._source = source
        self._valid = valid
        self._stop = Event()
        self._lock = Lock()
        self._latest: dict[str, AudioMatch] = {}
        self._last_packet = 0.0
        self._peak = 0.0
        self._error: str | None = None
        self._worker = Thread(target=self._run, name="GameAudioListener", daemon=True)

    def __enter__(self) -> Self:
        self._worker.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._stop.set()
        self._worker.join(timeout=0.1)

    def _run(self) -> None:
        try:
            self._source(self._stopped, self._push)
        except Exception as exc:
            with self._lock:
                self._error = str(exc) or type(exc).__name__
        finally:
            self._stop.set()

    def _stopped(self) -> bool:
        return self._stop.is_set() or not self._valid()

    def _push(self, packet: AudioPacket) -> None:
        if self._stop.is_set() or not packet.pcm:
            return
        hits = self._matcher.push(packet)
        pcm = np.frombuffer(packet.pcm, dtype="<i2")
        peak = max(-int(pcm.min()), int(pcm.max())) / 32768
        with self._lock:
            if packet.discontinuity:
                self._latest.clear()
            self._latest.update((hit.name, hit) for hit in hits)
            self._last_packet = perf_counter()
            self._peak = peak

    @property
    def ready(self) -> bool:
        return not self._stopped() and perf_counter() - self._last_packet < 0.25 and self._last_packet != 0.0

    @property
    def peak(self) -> float:
        """Last packet's peak amplitude (0 to 1), for live diagnostics."""
        return self._peak if self.ready else 0.0

    @property
    def error(self) -> str | None:
        return self._error

    def poll(self, name: str, *, since: float = 0.0, max_age: float = 0.25) -> AudioMatch | None:
        """Consume the newest fresh match whose audio started after the given perf_counter time."""
        if self._stopped():
            return None
        with self._lock:
            hit = self._latest.get(name)
            if hit is None:
                return None
            age = perf_counter() - hit.ended_at
            if age < 0:
                return None
            del self._latest[name]
        return hit if hit.started_at >= since and age <= max_age else None
