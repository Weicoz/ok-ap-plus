import inspect
import random
import threading
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

import numpy as np
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.task.TaskExecutor import TaskExecutor

from src.patches import paused_frame_access_patch, startup_patches, window_capture_patch


def _patchable_method():
    target = SimpleNamespace(
        app_exit_event=threading.Event(),
        exists=True,
        hwnd=73,
        capture_target_signature=(73, 0, 1920, 1080),
        width=1920,
        height=1080,
    )
    return target


def _make_executor(
    *,
    paused=True,
    exclusive_owner=None,
    job=None,
    executor_thread=False,
    capture_method=None,
):
    executor = object.__new__(TaskExecutor)
    executor._frame = None
    executor._last_frame = None
    executor._last_frame_time = 0.0
    executor._snapshot_enabled = False
    executor._frame_snapshot = None
    executor.paused = paused
    executor.debug_mode = False
    executor.debug = False
    executor.config = {}
    executor.scene = None
    executor.locale = "zh_CN"
    executor.exit_event = threading.Event()
    executor.current_task = SimpleNamespace(
        _enabled=True,
        paused=False,
        sleep_check_interval=-1,
        last_sleep_check_time=0.0,
        in_sleep_check=False,
    )
    executor.current_job = job
    executor._exclusive_owner = exclusive_owner
    executor.thread = threading.current_thread() if executor_thread else object()
    executor.blur_overlay_processor = None
    executor.device_manager = Mock()
    executor.device_manager.in_child_session = False
    executor.device_manager.get_preferred_device.return_value = {"device": "windows", "connected": True}
    executor.device_manager.capture_method = capture_method if capture_method is not None else Mock()
    method = executor.device_manager.capture_method
    if isinstance(method, Mock):
        method.connected.return_value = True
        method.width = 1920
        method.height = 1080
    executor.device_manager.interaction = Mock()
    executor.device_manager.interaction.should_capture.return_value = True
    executor._job_queue = []
    executor.onetime_task_queue = []
    executor.onetime_tasks = []
    executor.trigger_tasks = []
    executor.lock = threading.Lock()
    return executor


def _job(owner="mcp:run1", *, ignore_pause=True):
    return SimpleNamespace(
        owner=owner,
        ignore_pause=ignore_pause,
        capture=None,
        interaction=None,
        cancel_requested=False,
    )


class TestPausedFrameAccessPatch(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.enterContext(patch.object(paused_frame_access_patch, "_PATCH_INSTALLED", False))
        for name in ("blocked_by_pause", "sleep", "next_frame"):
            original = inspect.unwrap(getattr(TaskExecutor, name))
            self.enterContext(patch.object(TaskExecutor, name, original))
        self.enterContext(patch.object(paused_frame_access_patch, "_refresh_on_no_frame", Mock(return_value=False)))
        paused_frame_access_patch.install_paused_frame_access_patch()
        self.refresh_mock = cast(Mock, paused_frame_access_patch._refresh_on_no_frame)

    def _run_in_thread(self, fn, *, timeout=2.0):
        box = {}

        def worker():
            try:
                box["value"] = fn()
            except BaseException as exc:
                box["error"] = exc

        thread = threading.Thread(target=worker, name="ap_recovery_subwait_test", daemon=True)
        started = time.monotonic()
        thread.start()
        thread.join(timeout)
        return thread, box, time.monotonic() - started

    def test_install_is_idempotent_and_registered_in_startup_patches(self):
        installed = TaskExecutor.blocked_by_pause
        paused_frame_access_patch.install_paused_frame_access_patch()
        self.assertIs(TaskExecutor.blocked_by_pause, installed)
        self.assertIs(installed, TaskExecutor.blocked_by_pause)
        source = inspect.getsource(startup_patches.install_startup_patches)
        self.assertIn("install_paused_frame_access_patch()", source)
        self.assertGreater(
            source.index("install_paused_frame_access_patch()"),
            source.index("install_no_frame_task_patch()"),
        )

    def test_incident_exclusive_paused_job_off_thread_next_frame_returns_fresh_frame(self):
        frame = np.full((1080, 1920, 3), 7, dtype=np.uint8)
        method = Mock()
        method.connected.return_value = True
        method.get_frame.return_value = frame
        executor = _make_executor(
            paused=True,
            exclusive_owner="mcp:run1",
            job=_job("mcp:run1"),
            capture_method=method,
        )
        self.assertFalse(executor.blocked_by_pause())
        thread, box, elapsed = self._run_in_thread(lambda: executor.next_frame(time_out=1.0))
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", box)
        self.assertIs(box["value"], frame)
        self.assertIs(executor._frame, frame)
        self.assertLess(elapsed, 1.0)
        method.get_frame.assert_called_once()

    def test_pause_boundary_matrix_keeps_user_pause_and_other_jobs_blocked(self):
        cases = [
            (True, None, None, False, True),
            (True, "mcp:run1", None, False, True),
            (True, "mcp:run1", _job("mcp:run1", ignore_pause=False), False, True),
            (True, "mcp:run2", _job("mcp:run1"), False, True),
            (True, None, _job("mcp:run1"), False, True),
            (True, "mcp:run1", _job("mcp:run1"), False, False),
            (True, "mcp:run1", _job("mcp:run1"), True, False),
            (False, None, None, False, False),
        ]
        for paused, owner, job, exec_thread, expect_blocked in cases:
            fake = SimpleNamespace(
                paused=paused,
                debug_mode=False,
                current_job=job,
                exclusive_owner=owner,
                is_executor_thread=lambda value=exec_thread: value,
            )
            self.assertEqual(
                TaskExecutor.blocked_by_pause(cast(Any, fake)),
                expect_blocked,
                (paused, owner, job, exec_thread),
            )

    def test_paused_non_exclusive_off_thread_next_frame_is_bounded_and_rejects_stale_frame(self):
        frame = np.full((4, 4, 3), 3, dtype=np.uint8)
        method = Mock()
        method.connected.return_value = True
        method.get_frame.return_value = frame
        executor = _make_executor(paused=True, exclusive_owner=None, job=None, capture_method=method)
        executor._frame = frame
        executor._last_frame = frame
        thread, box, elapsed = self._run_in_thread(lambda: executor.next_frame(time_out=0.2), timeout=4.0)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(box.get("value"))
        self.assertIsNone(executor._frame)
        self.assertLess(elapsed, 2.8)
        method.get_frame.assert_not_called()
        interaction = executor.device_manager.interaction
        for name in ("click", "send_key", "move", "swipe", "scroll"):
            getattr(interaction, name).assert_not_called()

    def test_off_thread_sleep_is_bounded_when_paused_or_capture_blocked(self):
        executor = _make_executor(paused=True, exclusive_owner=None, job=None)
        executor.device_manager.interaction.should_capture.return_value = False
        thread, box, elapsed = self._run_in_thread(lambda: executor.sleep(0.12), timeout=1.0)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", box)
        self.assertGreaterEqual(elapsed, 0.08)
        self.assertLess(elapsed, 0.6)

    def test_no_frame_returns_none_clears_frame_and_zero_input_plus_bounded_refresh_trigger(self):
        method = Mock()
        method.connected.return_value = True
        method.get_frame.return_value = None
        executor = _make_executor(
            paused=True,
            exclusive_owner="mcp:run1",
            job=_job("mcp:run1"),
            capture_method=method,
        )
        stale = np.full((4, 4, 3), 9, dtype=np.uint8)
        executor._frame = stale
        executor._last_frame = stale
        self.assertIsNone(executor.next_frame(time_out=0.02))
        self.assertIsNone(executor._frame)
        self.refresh_mock.assert_not_called()
        self.assertIsNone(executor.next_frame(time_out=0.02))
        self.assertIsNone(executor._frame)
        self.refresh_mock.assert_called_once_with(executor)
        interaction = executor.device_manager.interaction
        for name in ("click", "send_key", "move", "swipe", "scroll"):
            getattr(interaction, name).assert_not_called()

    def test_executor_thread_and_frameless_sentinel_paths_unchanged(self):
        frame = np.full((4, 4, 3), 5, dtype=np.uint8)
        method = Mock()
        method.connected.return_value = True
        method.get_frame.return_value = frame
        executor = _make_executor(
            paused=True,
            exclusive_owner="mcp:run1",
            job=_job("mcp:run1"),
            executor_thread=True,
            capture_method=method,
        )
        self.assertIs(executor.next_frame(time_out=0.5), frame)
        self.assertEqual(executor._fork_frame_none_streak, 0)


class TestBoundedWgcRefresh(unittest.TestCase):
    def _make_method(self, side_effect):
        target = _patchable_method()
        with (
            patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=side_effect),
        ):
            method = WindowsGraphicsCaptureMethod(target)
        return target, method

    def _session(self):
        session = Mock()
        session.closed = False
        session.stale = False
        return session

    def test_refresh_respects_window_budget_cooldown_and_hwnd_signature(self):
        target = _patchable_method()
        sessions = [self._session() for _ in range(6)]
        with (
            patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=sessions) as opened,
        ):
            method = WindowsGraphicsCaptureMethod(target)
            now = [100.0]

            def clock():
                return now[0]

            self.assertEqual(opened.call_count, 1)
            self.assertTrue(window_capture_patch.refresh_capture_session(hwnd=73, method=method, clock=clock))
            self.assertEqual(opened.call_count, 2)
            self.assertFalse(window_capture_patch.refresh_capture_session(hwnd=73, method=method, clock=clock))
            now[0] = 102.0
            self.assertTrue(window_capture_patch.refresh_capture_session(hwnd=73, method=method, clock=clock))
            self.assertEqual(opened.call_count, 3)
            now[0] = 103.0
            self.assertFalse(window_capture_patch.refresh_capture_session(hwnd=73, method=method, clock=clock))
            self.assertEqual(opened.call_count, 3)
            now[0] = 113.0
            self.assertTrue(window_capture_patch.refresh_capture_session(hwnd=73, method=method, clock=clock))
            self.assertEqual(opened.call_count, 4)
            current_session = method.session
            now[0] = 115.0
            before = opened.call_count
            self.assertFalse(window_capture_patch.refresh_capture_session(hwnd=74, method=method, clock=clock))
            self.assertEqual(opened.call_count, before)
            self.assertIs(method.session, current_session)
            method.capture_target_signature = (99, 0, 1920, 1080)
            self.assertFalse(window_capture_patch.refresh_capture_session(method=method, clock=clock))
            self.assertIs(method.session, current_session)
            self.assertEqual(opened.call_count, before)
            self.assertEqual(method.capture_target_signature, (99, 0, 1920, 1080))
            method.close()

    def test_refresh_busy_lock_returns_false_without_closing_session(self):
        target = _patchable_method()
        sessions = [self._session() for _ in range(3)]
        with (
            patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=sessions),
        ):
            method = WindowsGraphicsCaptureMethod(target)
            current = method.session
            locked = threading.Event()
            release = threading.Event()

            def hold():
                with method.get_frame_lock:
                    locked.set()
                    release.wait(2.0)

            holder = threading.Thread(target=hold, daemon=True)
            holder.start()
            self.assertTrue(locked.wait(1.0))
            started = time.monotonic()
            result = window_capture_patch.refresh_capture_session(
                method=method,
                clock=lambda: 100.0,
            )
            elapsed = time.monotonic() - started
            release.set()
            holder.join(1.0)
            self.assertFalse(result)
            self.assertLess(elapsed, 0.5)
            self.assertIs(method.session, current)
            self.assertFalse(hasattr(method, "_fork_wgc_refresh_times"))
            method.close()

    def test_refresh_failure_is_bounded_and_non_wgc_is_ignored(self):
        target = _patchable_method()
        opened = Mock(side_effect=RuntimeError("open failed"))
        with (
            patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", opened),
        ):
            method = WindowsGraphicsCaptureMethod(target)
            self.assertFalse(before_start := method.connected())
            now = [50.0]

            def clock():
                return now[0]

            self.assertFalse(window_capture_patch.refresh_capture_session(method=method, clock=clock))
            first_calls = opened.call_count
            self.assertFalse(window_capture_patch.refresh_capture_session(method=method, clock=clock))
            self.assertEqual(opened.call_count, first_calls)
            now[0] = 52.0
            self.assertFalse(window_capture_patch.refresh_capture_session(method=method, clock=clock))
            now[0] = 54.0
            self.assertFalse(window_capture_patch.refresh_capture_session(method=method, clock=clock))
            self.assertLessEqual(opened.call_count, 4)
            self.assertLessEqual(
                len(getattr(method, "_fork_wgc_refresh_times", ())),
                window_capture_patch.WGC_REFRESH_MAX_ATTEMPTS,
            )
            self.assertEqual(len(getattr(method, "_fork_wgc_refresh_times", ())), 2)
            method.close()
        self.assertFalse(window_capture_patch.refresh_capture_session(method=Mock(), clock=lambda: 1.0))
        self.assertFalse(window_capture_patch.refresh_capture_session(method=None, clock=lambda: 1.0))
        self.assertFalse(before_start)

    def test_hwnd_change_rebinds_through_upstream_start_or_stop(self):
        target = _patchable_method()
        first = self._session()
        second = self._session()
        with (
            patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=[first, second]) as opened,
        ):
            method = WindowsGraphicsCaptureMethod(target)
            target.hwnd = 81
            target.capture_target_signature = (81, 0, 1920, 1080)
            self.assertTrue(method.start_or_stop())
            first.close.assert_called_once_with()
            self.assertEqual(opened.call_count, 2)
            self.assertIs(method.session, second)
            self.assertEqual(method.capture_target_signature, (81, 0, 1920, 1080))
            method.close()

    def test_refresh_failure_log_is_redacted_and_trigger_is_bounded(self):
        target = _patchable_method()
        sessions = [self._session() for _ in range(3)]
        with (
            patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=sessions) as opened,
        ):
            method = WindowsGraphicsCaptureMethod(target)
            executor = _make_executor(
                paused=True,
                exclusive_owner="mcp:run1",
                job=_job("mcp:run1"),
                capture_method=method,
            )
            self.assertTrue(paused_frame_access_patch._refresh_on_no_frame(executor))
            self.assertEqual(opened.call_count, 2)
            self.assertFalse(paused_frame_access_patch._refresh_on_no_frame(executor))
            self.assertEqual(opened.call_count, 2)
            digits = "".join(str((index + 1) % 10) for index in range(12))
            phone = "1" + "39" + "1234" + "5678"
            host_path = "C:" + "\\" + "Users" + "\\" + "demo" + "\\" + "secret"
            token = "token" + "=" + "abc12345"
            payload = " ".join(("UID", digits, phone, host_path, token))
            method.close = Mock(side_effect=RuntimeError(payload))
            cast(Any, method)._fork_wgc_refresh_times = []
            with self.assertLogs(level="WARNING") as logs:
                self.assertFalse(window_capture_patch.refresh_capture_session(method=method, clock=lambda: 100.0))
            joined = "\n".join(logs.output)
            self.assertIn("RuntimeError", joined)
            for forbidden in (payload, "Users" + "\\" + "demo", phone, token, digits):
                self.assertNotIn(forbidden, joined)


class TestPropertyInvariants(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.enterContext(patch.object(paused_frame_access_patch, "_PATCH_INSTALLED", False))
        for name in ("blocked_by_pause", "sleep", "next_frame"):
            original = inspect.unwrap(getattr(TaskExecutor, name))
            self.enterContext(patch.object(TaskExecutor, name, original))
        self.enterContext(patch.object(paused_frame_access_patch, "_refresh_on_no_frame", Mock(return_value=False)))
        paused_frame_access_patch.install_paused_frame_access_patch()
        self.refresh_mock = cast(Mock, paused_frame_access_patch._refresh_on_no_frame)

    def test_property_paused_exclusive_gate_matrix_260_sequences(self):
        rng = random.Random(122501)
        for _ in range(260):
            paused = rng.choice([True, False])
            is_exec = rng.choice([True, False])
            has_job = rng.choice([True, False])
            ignore_pause = rng.choice([True, False])
            owner_match = rng.choice([True, False])
            owner = "mcp:r1" if owner_match else "mcp:r2"
            job = _job("mcp:r1", ignore_pause=ignore_pause) if has_job else None
            fake = SimpleNamespace(
                paused=paused,
                debug_mode=False,
                current_job=job,
                exclusive_owner=owner,
                is_executor_thread=lambda value=is_exec: value,
            )
            blocked = TaskExecutor.blocked_by_pause(cast(Any, fake))
            job_owner = job.owner if job is not None else None
            allowed = (not paused) or (has_job and ignore_pause and (is_exec or (owner_match and job_owner == owner)))
            self.assertEqual(blocked, not allowed)

    def test_property_next_frame_freshness_refresh_and_zero_input_260_sequences(self):
        rng = random.Random(122502)
        frame = np.full((4, 4, 3), 11, dtype=np.uint8)
        for _ in range(260):
            steps = rng.randint(1, 8)
            outcomes = [rng.choice(["frame", "none"]) for _ in range(steps)]
            current = {"mode": "frame"}
            method = Mock()
            method.connected.return_value = True
            method.get_frame.side_effect = lambda **kwargs: frame if current["mode"] == "frame" else None
            executor = _make_executor(
                paused=True,
                exclusive_owner="mcp:run1",
                job=_job("mcp:run1"),
                capture_method=method,
            )
            executor._last_frame = frame
            self.refresh_mock.reset_mock()
            streak = 0
            expected_refresh = 0
            for outcome in outcomes:
                current["mode"] = outcome
                executor._frame = frame
                # 非空帧给稳定预算，避免冷启动/调度抖动在捕获前耗尽 2ms 截止时间；
                # 空帧仍用极小预算验证 Fail-Closed 快速返回 None。
                time_out = 0.5 if outcome == "frame" else 0.002
                result = executor.next_frame(time_out=time_out)
                if outcome == "frame":
                    self.assertIs(result, frame)
                    self.assertIs(executor._frame, frame)
                    streak = 0
                else:
                    self.assertIsNone(result)
                    self.assertIsNone(executor._frame)
                    streak += 1
                    if streak >= paused_frame_access_patch.NO_FRAME_REFRESH_STREAK:
                        streak = 0
                        expected_refresh += 1
            self.assertEqual(self.refresh_mock.call_count, expected_refresh)
            interaction = executor.device_manager.interaction
            for name in ("click", "send_key", "move", "swipe", "scroll"):
                getattr(interaction, name).assert_not_called()

    def test_property_refresh_budget_260_random_clock_sequences(self):
        rng = random.Random(122503)
        for _ in range(260):
            times: list[float] = []
            now = 0.0
            attempts = []
            max_attempts = rng.randint(1, 3)
            window_sec = rng.uniform(2.0, 12.0)
            min_interval = rng.uniform(0.0, 2.0)
            for _step in range(rng.randint(1, 12)):
                now += rng.uniform(0.0, 4.0)
                allowed, recent = window_capture_patch._refresh_attempt_allowed(
                    times,
                    now,
                    max_attempts=max_attempts,
                    window_sec=window_sec,
                    min_interval_sec=min_interval,
                )
                if allowed:
                    if recent:
                        self.assertGreaterEqual(now - recent[-1], min_interval)
                    attempts.append(now)
                    times = [*recent, now]
                else:
                    times = recent
                self.assertLessEqual(
                    sum(1 for stamp in attempts if now - stamp < window_sec),
                    max_attempts,
                )
            self.assertLessEqual(len(attempts), 12)


if __name__ == "__main__":
    unittest.main()
