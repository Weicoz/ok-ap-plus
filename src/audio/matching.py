"""Streaming spectral template matching. Every packet and match stays in memory."""

from __future__ import annotations

import wave
from dataclasses import dataclass
from io import BytesIO
from math import isfinite, prod
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

import cv2
import numpy as np

SAMPLE_RATE = 48_000
_WINDOW = 960  # 20 ms
_HOP = 480  # 10 ms
_BINS = slice(3, 121)  # 150 Hz to 6 kHz, including for 16 kHz templates.
_BIN_COUNT = _BINS.stop - _BINS.start
_HANN = np.hanning(_WINDOW).astype(np.float32)
_MIN_SECONDS = 0.06
_MAX_SECONDS = 1.5
_MAX_SPECTRUM_FRAMES = (int(_MAX_SECONDS * SAMPLE_RATE) - _WINDOW) // _HOP + 1
_MAX_SPECTRUM_BYTES = _MAX_SPECTRUM_FRAMES * _BIN_COUNT * np.dtype(np.longdouble).itemsize
_MAX_FIELD_BYTES = 4 * 1024
_NPY_HEADER_BUDGET = 10 * 1024
_MAX_FINGERPRINT_BYTES = _MAX_SPECTRUM_BYTES + 128 * 1024


def _fingerprint_array(archive: ZipFile, name: str, limit: int = _MAX_FIELD_BYTES) -> np.ndarray:
    info = archive.getinfo(f"{name}.npy")
    if info.file_size > limit + _NPY_HEADER_BUDGET:
        raise ValueError(f"Audio fingerprint field is too large: {name}")
    if info.flag_bits & 1 or info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise ValueError(f"Unsupported audio fingerprint field: {name}")
    with archive.open(info) as entry:
        data = entry.read(info.file_size + 1)

    header = BytesIO(data)
    version = np.lib.format.read_magic(header)
    if version == (1, 0):
        shape, fortran_order, dtype = np.lib.format.read_array_header_1_0(header)
    elif version in ((2, 0), (3, 0)):
        # The simple dtype descriptors used here are ASCII in both NPY versions.
        shape, fortran_order, dtype = np.lib.format.read_array_header_2_0(header)
    else:
        raise ValueError(f"Unsupported NPY version in audio fingerprint: {name}")

    offset = header.tell()
    if dtype.kind not in "biufUS" or dtype.itemsize <= 0 or any(length < 0 for length in shape):
        raise ValueError(f"Invalid array type or dimensions in audio fingerprint: {name}")
    size = prod(shape) * dtype.itemsize
    if size > limit or size != len(data) - offset or len(data) != info.file_size:
        raise ValueError(f"Invalid array size in audio fingerprint: {name}")
    return np.frombuffer(data, dtype=dtype, offset=offset).reshape(shape, order="F" if fortran_order else "C")


def _spectra(frames: np.ndarray) -> np.ndarray:
    return np.abs(np.fft.rfft(frames * _HANN, axis=-1)[..., _BINS]).astype(np.float32)


@dataclass(frozen=True, slots=True)
class AudioTemplate:
    name: str
    spectrum: np.ndarray
    threshold: float
    cooldown: float

    @classmethod
    def from_fingerprint(cls, source: str | Path | BytesIO) -> AudioTemplate:
        """Load a magnitude spectrum saved for this version of the matcher."""
        if isinstance(source, (str, Path)):
            with Path(source).open("rb") as stream:
                encoded = stream.read(_MAX_FINGERPRINT_BYTES + 1)
        else:
            encoded = source.read(_MAX_FINGERPRINT_BYTES + 1)
        if len(encoded) > _MAX_FINGERPRINT_BYTES:
            raise ValueError("Audio fingerprint archive is too large")

        try:
            with ZipFile(BytesIO(encoded)) as archive:
                if (
                    int(_fingerprint_array(archive, "version").item()) != 1
                    or int(_fingerprint_array(archive, "match_sample_rate").item()) != SAMPLE_RATE
                    or int(_fingerprint_array(archive, "window_samples").item()) != _WINDOW
                    or int(_fingerprint_array(archive, "hop_samples").item()) != _HOP
                    or not np.array_equal(_fingerprint_array(archive, "bins"), [_BINS.start, _BINS.stop])
                ):
                    raise ValueError("Incompatible audio fingerprint format")
                name = str(_fingerprint_array(archive, "name").item())
                threshold = float(_fingerprint_array(archive, "threshold").item())
                cooldown = float(_fingerprint_array(archive, "cooldown").item())
                raw = _fingerprint_array(archive, "spectrum", _MAX_SPECTRUM_BYTES)
        except (BadZipFile, EOFError, KeyError, TypeError, ZlibError) as exc:
            raise ValueError("Invalid NPZ audio fingerprint") from exc

        if not name or not 0 < threshold <= 1 or not isfinite(cooldown) or cooldown < 0:
            raise ValueError("Invalid audio fingerprint settings")
        if raw.dtype.kind not in "biuf" or raw.ndim != 2 or raw.shape[1] != _BIN_COUNT:
            raise ValueError("Invalid audio fingerprint spectrum")
        duration = (_WINDOW + (len(raw) - 1) * _HOP) / SAMPLE_RATE
        if not _MIN_SECONDS <= duration <= _MAX_SECONDS:
            raise ValueError("Invalid audio fingerprint duration")
        spectrum = np.asarray(raw, dtype=np.float32)
        if not np.isfinite(spectrum).all() or np.any(spectrum < 0) or not np.isclose(np.linalg.norm(spectrum), 1.0):
            raise ValueError("Invalid audio fingerprint spectrum")
        spectrum.setflags(write=False)
        return cls(name, spectrum, threshold, cooldown)

    @classmethod
    def from_wav(
        cls,
        name: str,
        source: str | Path | BytesIO,
        *,
        threshold: float = 0.85,
        cooldown: float = 0.25,
    ) -> AudioTemplate:
        """Read a short PCM16 WAV from a path or an in-memory file."""
        with wave.open(str(source) if isinstance(source, Path) else source, "rb") as wav:
            rate = wav.getframerate()
            channels = wav.getnchannels()
            if wav.getsampwidth() != 2 or channels not in (1, 2) or not 16_000 <= rate <= 96_000:
                raise ValueError("Expected PCM16 WAV, mono or stereo, at 16 to 96 kHz")
            frames = wav.getnframes()
            if not _MIN_SECONDS <= frames / rate <= _MAX_SECONDS:
                raise ValueError("Audio templates must be 60 ms to 1.5 s")
            data = wav.readframes(frames)
        if len(data) != frames * channels * 2:
            raise ValueError("Incomplete WAV template")
        samples = np.frombuffer(data, dtype="<i2").reshape(-1, channels).mean(axis=1, dtype=np.float32) / 32768
        return cls.from_samples(name, samples, rate, threshold=threshold, cooldown=cooldown)

    @classmethod
    def from_samples(
        cls,
        name: str,
        samples: np.ndarray,
        rate: int,
        *,
        threshold: float = 0.85,
        cooldown: float = 0.25,
    ) -> AudioTemplate:
        """Build a template from mono float PCM in [-1, 1]."""
        if not name or not 0 < threshold <= 1 or not isfinite(cooldown) or cooldown < 0:
            raise ValueError("Expected a name, threshold in (0, 1] and finite nonnegative cooldown")
        samples = np.asarray(samples, dtype=np.float32)
        if not 16_000 <= rate <= 96_000 or samples.ndim != 1:
            raise ValueError("Expected mono audio at 16 to 96 kHz")
        if not _MIN_SECONDS <= samples.size / rate <= _MAX_SECONDS:
            raise ValueError("Audio templates must be 60 ms to 1.5 s")
        if not np.isfinite(samples).all() or np.max(np.abs(samples)) > 1:
            raise ValueError("Audio samples must be finite floats in [-1, 1]")
        if rate != SAMPLE_RATE:
            method = cv2.INTER_LINEAR if rate < SAMPLE_RATE else cv2.INTER_AREA
            size = round(samples.size * SAMPLE_RATE / rate)
            samples = cv2.resize(samples[None, :], (size, 1), interpolation=method)[0]
        frames = np.lib.stride_tricks.sliding_window_view(samples, _WINDOW)[::_HOP]
        spectrum = _spectra(frames)
        norm = float(np.linalg.norm(spectrum))
        if norm <= 1e-6:
            raise ValueError("Audio template has no signal in the matching band")
        spectrum /= norm
        spectrum.setflags(write=False)
        return cls(name, spectrum, threshold, cooldown)


@dataclass(frozen=True, slots=True)
class AudioPacket:
    pcm: bytes  # 48 kHz mono, little-endian PCM16.
    started_at: float  # perf_counter clock, shared by the two Windows sessions.
    discontinuity: bool = False
    timestamp_reliable: bool = True


@dataclass(frozen=True, slots=True)
class AudioMatch:
    name: str
    score: float
    started_at: float
    ended_at: float


class StreamMatcher:
    """Compute one spectrum per hop and compare it against all registered templates."""

    def __init__(self, templates: tuple[AudioTemplate, ...]):
        if not templates or len({template.name for template in templates}) != len(templates):
            raise ValueError("Audio template names must be unique and at least one template is required")
        grouped: dict[int, list[AudioTemplate]] = {}
        for template in templates:
            grouped.setdefault(len(template.spectrum), []).append(template)
        self._groups = [
            (length, group, np.stack([template.spectrum.ravel() for template in group]))
            for length, group in grouped.items()
        ]
        self._capacity = max(grouped)
        self._history = np.empty((self._capacity * 2, _BIN_COUNT), dtype=np.float32)
        self._head = self._count = 0
        self._pending = np.empty(0, dtype=np.float32)
        self._next_at = 0.0
        self._packet_end: float | None = None
        self._timestamp_anchored = False
        self._last_hit: dict[str, float] = {}

    def push(self, packet: AudioPacket) -> list[AudioMatch]:
        samples = np.frombuffer(packet.pcm, dtype="<i2").astype(np.float32) / 32768
        if not samples.size:
            return []
        packet_end = self._packet_end
        if (
            packet.discontinuity
            or packet_end is None
            or (self._timestamp_anchored and packet.timestamp_reliable and abs(packet.started_at - packet_end) > 0.035)
        ):
            self._head = self._count = 0
            self._pending = self._pending[:0]
            self._timestamp_anchored = False
            self._next_at = packet_end = packet.started_at
        if packet.timestamp_reliable:
            if not self._timestamp_anchored:
                # The pending samples precede the first reliable packet.
                self._next_at = packet.started_at - self._pending.size / SAMPLE_RATE
                self._timestamp_anchored = True
            packet_end = packet.started_at
        self._packet_end = packet_end + samples.size / SAMPLE_RATE
        data = np.concatenate((self._pending, samples))
        if data.size < _WINDOW:
            self._pending = data
            return []

        rows = _spectra(np.lib.stride_tricks.sliding_window_view(data, _WINDOW)[::_HOP])
        hits = []
        for row in rows:
            head = self._head
            self._history[head] = self._history[head + self._capacity] = row
            self._head = (head + 1) % self._capacity
            self._count = min(self._count + 1, self._capacity)
            ended_at = self._next_at + _WINDOW / SAMPLE_RATE
            if self._timestamp_anchored:
                hits.extend(self._compare(ended_at))
            self._next_at += _HOP / SAMPLE_RATE
        self._pending = data[len(rows) * _HOP :].copy()
        return hits

    def _compare(self, ended_at: float) -> list[AudioMatch]:
        hits = []
        end = self._head + self._capacity
        for length, templates, spectra in self._groups:
            if self._count < length:
                continue
            window = self._history[end - length : end].ravel()
            norm = float(np.linalg.norm(window))
            if norm <= 1e-6:
                continue
            scores = np.einsum("ij,j->i", spectra, window) / norm
            started_at = ended_at - (_WINDOW + (length - 1) * _HOP) / SAMPLE_RATE
            for template, score in zip(templates, scores, strict=True):
                if (
                    score < template.threshold
                    or ended_at - self._last_hit.get(template.name, -np.inf) < template.cooldown
                ):
                    continue
                self._last_hit[template.name] = ended_at
                hits.append(AudioMatch(template.name, min(1.0, float(score)), started_at, ended_at))
        return hits
