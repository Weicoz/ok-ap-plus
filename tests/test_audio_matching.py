from __future__ import annotations

import io
import unittest
import wave
from threading import Event
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import win32api
import win32event
from ok.child_session.protocol import AgentError

from src.audio.child_audio import ChildAudioRelay, _CaptureLease, _open_permission, allow_child_audio
from src.audio.game_audio import _child_source, game_audio_listener
from src.audio.listener import AudioListener
from src.audio.matching import (
    _BINS,
    _HOP,
    _MAX_SECONDS,
    _WINDOW,
    SAMPLE_RATE,
    AudioPacket,
    AudioTemplate,
    StreamMatcher,
)


def chirp(rate, frequency, sweep):
    t = np.arange(round(rate * 0.12)) / rate
    return (np.sin(2 * np.pi * (frequency * t + sweep * t * t)) * np.hanning(t.size) * 0.6).astype(np.float32)


def pcm(samples):
    return (samples * 32767).astype("<i2").tobytes()


def wav(samples, rate):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", ""))
        stream.writeframes(pcm(samples))
    output.seek(0)
    return output


def fingerprint(template, spectrum):
    output = io.BytesIO()
    np.savez_compressed(
        output,
        version=1,
        name=template.name,
        spectrum=spectrum,
        threshold=template.threshold,
        cooldown=template.cooldown,
        match_sample_rate=SAMPLE_RATE,
        window_samples=_WINDOW,
        hop_samples=_HOP,
        bins=(_BINS.start, _BINS.stop),
    )
    output.seek(0)
    return output


class AudioMatchingTests(unittest.TestCase):
    def test_fingerprint_accepts_the_maximum_duration_and_bounds_expanded_arrays(self):
        samples = np.resize(chirp(SAMPLE_RATE, 800, 5600), int(_MAX_SECONDS * SAMPLE_RATE))
        template = AudioTemplate.from_samples("rise", samples, SAMPLE_RATE)
        wide_spectrum = template.spectrum.astype(np.float64)
        restored = AudioTemplate.from_fingerprint(fingerprint(template, wide_spectrum))
        self.assertEqual(restored.name, template.name)
        np.testing.assert_array_equal(restored.spectrum, template.spectrum)
        self.assertFalse(restored.spectrum.flags.writeable)

        too_long = np.tile(wide_spectrum, (3, 1))
        with self.assertRaisesRegex(ValueError, "fingerprint field is too large: spectrum"):
            AudioTemplate.from_fingerprint(fingerprint(template, too_long))

    def test_two_templates_share_stream_and_match_low_rate_reference_in_noise(self):
        low_rate = 16_000
        rising = AudioTemplate.from_wav("rise", wav(chirp(low_rate, 800, 5600), low_rate))
        falling = AudioTemplate.from_samples("fall", chirp(SAMPLE_RATE, 4100, -6800), SAMPLE_RATE)
        matcher = StreamMatcher((rising, falling))
        samples = np.concatenate(
            (
                np.zeros(2800),
                chirp(SAMPLE_RATE, 800, 5600) * 0.5,
                np.zeros(3400),
                chirp(SAMPLE_RATE, 4100, -6800),
                np.zeros(1300),
            )
        )
        samples += np.random.default_rng(20).normal(0, 0.022, samples.size)
        hits = []
        for offset in range(0, samples.size, 613):
            hits.extend(matcher.push(AudioPacket(pcm(samples[offset : offset + 613]), 30 + offset / SAMPLE_RATE)))
        self.assertEqual([hit.name for hit in hits], ["rise", "fall"])
        self.assertAlmostEqual(hits[0].started_at, 30 + 2800 / SAMPLE_RATE, delta=0.02)
        self.assertTrue(all(hit.score >= 0.85 for hit in hits))

    def test_reanchors_estimated_start_after_a_reliable_packet(self):
        samples = chirp(SAMPLE_RATE, 800, 5600)
        template = AudioTemplate.from_samples("rise", samples, SAMPLE_RATE)
        split = 1200
        start = 30.0
        for discontinuity in (False, True):
            with self.subTest(discontinuity=discontinuity):
                matcher = StreamMatcher((template,))
                if discontinuity:
                    matcher.push(AudioPacket(pcm(np.zeros(960)), start - 0.02))
                first = AudioPacket(pcm(samples[:split]), start + 0.02, discontinuity, timestamp_reliable=False)
                self.assertEqual(matcher.push(first), [])
                hits = matcher.push(AudioPacket(pcm(samples[split:]), start + split / SAMPLE_RATE))
                self.assertEqual(len(hits), 1)
                self.assertAlmostEqual(hits[0].started_at, start, delta=0.001)

    def test_estimates_continue_an_existing_anchor_without_shifting_it(self):
        samples = chirp(SAMPLE_RATE, 800, 5600)
        template = AudioTemplate.from_samples("rise", samples, SAMPLE_RATE)
        matcher = StreamMatcher((template,))
        self.assertEqual(matcher.push(AudioPacket(pcm(samples[:960]), 30.0)), [])
        self.assertEqual(
            matcher.push(AudioPacket(pcm(samples[960:2400]), 30.10, timestamp_reliable=False)),
            [],
        )
        hits = matcher.push(AudioPacket(pcm(samples[2400:]), 30.05))
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0].started_at, 30.0, delta=0.001)

    def test_unanchored_samples_do_not_emit_timed_matches(self):
        samples = chirp(SAMPLE_RATE, 800, 5600)
        matcher = StreamMatcher((AudioTemplate.from_samples("rise", samples, SAMPLE_RATE),))
        self.assertEqual(matcher.push(AudioPacket(pcm(samples), 30.02, timestamp_reliable=False)), [])

    def test_child_audio_round_trips_estimated_timestamp_flags(self):
        packets = (
            AudioPacket(b"\x01\x00", 30.02, timestamp_reliable=False),
            AudioPacket(b"\x02\x00", 30.03),
        )
        lease = _CaptureLease("listener", hwnd=101, pid=42, permission=0)
        for packet in packets:
            lease._push(packet)
        reply, payload = lease.drain()
        received = []
        with patch("src.audio.game_audio.AgentClient") as create_client:
            create_client.return_value.request.return_value = reply, payload
            _child_source("project", "listener", lambda: len(received) == len(packets), received.append)
        self.assertEqual(tuple(received), packets)

    def test_discontinuity_does_not_join_two_halves(self):
        samples = chirp(SAMPLE_RATE, 800, 5600)
        matcher = StreamMatcher((AudioTemplate.from_samples("rise", samples, SAMPLE_RATE),))
        half = samples.size // 2
        self.assertEqual(matcher.push(AudioPacket(pcm(samples[:half]), 30)), [])
        self.assertEqual(matcher.push(AudioPacket(pcm(samples[half:]), 30 + half / SAMPLE_RATE, True)), [])

    def test_silence_and_unrelated_audio_do_not_trigger(self):
        samples = chirp(SAMPLE_RATE, 800, 5600)
        matcher = StreamMatcher((AudioTemplate.from_samples("rise", samples, SAMPLE_RATE),))
        self.assertEqual(matcher.push(AudioPacket(pcm(np.zeros(SAMPLE_RATE // 5)), 30)), [])
        other = chirp(SAMPLE_RATE, 3000, 2000)
        self.assertEqual(matcher.push(AudioPacket(pcm(other), 31)), [])

    def test_listener_consumes_fresh_events_and_rejects_samples_before_press(self):
        samples = chirp(SAMPLE_RATE, 800, 5600)
        template = AudioTemplate.from_samples("rise", samples, SAMPLE_RATE)
        available = Event()
        started_at = perf_counter() - samples.size / SAMPLE_RATE - 0.015

        def source(stopped, push):
            push(AudioPacket(pcm(samples), started_at))
            available.set()
            release.wait(1)

        release = Event()
        try:
            with AudioListener((template,), source) as listener:
                self.assertTrue(available.wait(1))
                self.assertTrue(listener.ready)
                self.assertGreater(listener.peak, 0)
                self.assertIsNotNone(listener.poll("rise", since=started_at - 0.01))
                self.assertIsNone(listener.poll("rise"))
            available.clear()
            with AudioListener((template,), source) as listener:
                self.assertTrue(available.wait(1))
                self.assertIsNone(listener.poll("rise", since=started_at + 0.01))
        finally:
            release.set()

    def test_revoked_child_audio_permission_allows_next_fight_before_rpc_cleanup(self):
        project_dir = "audio-test-project"
        relay = ChildAudioRelay(SimpleNamespace(hwnd=101), session_id=5, project_dir=project_dir)
        self.addCleanup(relay.close)
        with (
            patch("src.audio.child_audio.win32process.GetWindowThreadProcessId", return_value=(9, 42)),
            patch("ok.child_session.win_api.process_session_id", return_value=5),
            patch("src.audio.child_audio.Thread") as worker,
            patch("src.audio.child_audio.perf_counter", return_value=100.0),
        ):
            with allow_child_audio(project_dir) as prior:
                self.assertIsNone(_open_permission("other-project", prior))
                self.assertEqual(relay.read(prior), ({"packets": []}, b""))
            expired, payload = relay.read(prior)
            self.assertIn("error", expired)
            self.assertIsNone(payload)
            worker.reset_mock()
            with allow_child_audio(project_dir) as first:
                self.assertEqual(relay.read(first), ({"packets": []}, b""))
            with allow_child_audio(project_dir) as second:
                # The preceding fight never delivered its stop RPC.
                self.assertEqual(relay.read(second), ({"packets": []}, b""))
                relay.close(first)
                self.assertEqual(relay.read(second), ({"packets": []}, b""))
            self.assertEqual(worker.call_count, 2)

    def test_listener_revokes_child_audio_when_the_read_is_blocked(self):
        device = Mock()
        project_dir = device.child_session_client.return_value.project_dir = "audio-test-project"
        sample = AudioTemplate.from_samples("rise", chirp(SAMPLE_RATE, 800, 5600), SAMPLE_RATE)
        received = Event()
        release = Event()
        permission = None

        def source(_project_dir, token, _stopped, _push):
            nonlocal permission
            permission = _open_permission(project_dir, token)
            received.set()
            release.wait(2)

        try:
            with (
                patch("src.audio.game_audio.is_child_session_window", return_value=True),
                patch("src.audio.game_audio._child_source", side_effect=source),
                game_audio_listener(device, (sample,)),
            ):
                self.assertTrue(received.wait(1))
                assert permission is not None
                self.assertEqual(win32event.WaitForSingleObject(permission, 0), win32event.WAIT_TIMEOUT)
            self.assertEqual(win32event.WaitForSingleObject(permission, 0), win32event.WAIT_OBJECT_0)
        finally:
            release.set()
            if permission is not None:
                win32api.CloseHandle(permission)

    def test_child_audio_stops_even_when_first_read_reply_is_lost(self):
        with patch("src.audio.game_audio.AgentClient") as create_client:
            client = create_client.return_value
            client.request.side_effect = AgentError("child-session audio response lost")
            with self.assertRaises(AgentError):
                _child_source("project", "listener", lambda: False, Mock())
            client.call.assert_called_once_with("audio_stop", listener="listener")
            client.close.assert_called_once()

    def test_rejects_silent_wav_and_duplicate_template_names(self):
        with self.assertRaises(ValueError):
            AudioTemplate.from_wav("silent", wav(np.zeros(3200), 16_000))
        template = AudioTemplate.from_samples("rise", chirp(SAMPLE_RATE, 800, 5600), SAMPLE_RATE)
        with self.assertRaises(ValueError):
            StreamMatcher((template, template))
