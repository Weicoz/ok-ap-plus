"""为近期两个缺属性测试的已修 bug 补充随机属性与最小反例回归。"""

from __future__ import annotations

import random
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np

from src.image.home_items import reference_frame
from src.image.home_order_board import Card, _icon_area, board_row
from src.tasks.daily.daily_task_runner import DailyTaskRunner
from tests.test_home_fixtures import fixture_frame


def _runner_for_finish():
    runner = object.__new__(DailyTaskRunner)
    runner.task = SimpleNamespace(
        tr=lambda message: message,
        log_info=Mock(),
        screenshot=Mock(),
        current_user="",
        current_account_id="",
    )
    runner.task_status = {"success": [], "failed": [], "aborted": [], "skipped": [], "all": []}
    runner.failure_details = {}
    runner.failure_screenshot_tasks = set()
    runner.final_summary = {"current_task": ""}
    runner.current_task_key = None
    runner._current_item_key = None
    runner._pending_attempts = {}
    runner._ledger = Mock()
    runner._ledger.attempt_failure_code = None
    runner._ledger.attempt_failure_summary = None
    runner._current_account_info = lambda: {"account_user": "", "account_id": ""}
    runner.set_task_failure = Mock()
    runner.clear_task_failure = Mock()
    return runner


class TestDelayedSettlementTimingProperty(unittest.TestCase):
    """ebf396b：延迟结清必须优先使用提交 ProductionJob 时刻的计时。"""

    def test_property_finish_task_prefers_submission_timing_260_sequences(self):
        rng = random.Random(122532)
        keys = ("家园每日", "委托每日", "每日收菜", "ensure_main")
        for _ in range(260):
            key = rng.choice(keys)
            other_key = rng.choice([k for k in keys if k != key])
            ledger_matches = rng.choice([True, False])
            has_pending = rng.choice([True, False])
            error = None if rng.choice([True, False]) else rng.choice(("任务返回 False", "执行失败"))
            ledger_started = "2026-12-28T02:00:00+08:00"
            ledger_duration = rng.randint(1000, 9999)
            pending_started = "2026-12-28T02:00:05+08:00"
            pending_duration = rng.randint(1, 99)
            runner = _runner_for_finish()
            runner._ledger.active_attempt_key = key if ledger_matches else other_key
            runner._ledger.attempt_timing = Mock(return_value=(ledger_started, ledger_duration))
            runner._ledger.record_task_outcome = Mock()
            if has_pending:
                runner._pending_attempts[key] = (pending_started, pending_duration)
            runner._finish_task(key, error)
            kwargs = runner._ledger.record_task_outcome.call_args.kwargs
            if has_pending:
                self.assertEqual(kwargs["started_at"], pending_started)
                self.assertEqual(kwargs["duration_ms"], pending_duration)
                self.assertNotIn(key, runner._pending_attempts)
            else:
                self.assertEqual(kwargs["started_at"], ledger_started)
                self.assertEqual(kwargs["duration_ms"], ledger_duration)
            self.assertEqual(kwargs["status"], "failed" if error is not None else "success")
            self.assertEqual(kwargs["task_name"], None if ledger_matches else key)
            if ledger_matches:
                runner._ledger.clear_task_attempt.assert_called_once_with()
            else:
                runner._ledger.clear_task_attempt.assert_not_called()
            self.assertEqual(runner.current_task_key, None)
            self.assertEqual(runner._current_item_key, None)

    def test_minimal_counterexample_matching_ledger_still_uses_pending_timing(self):
        runner = _runner_for_finish()
        key = "家园每日"
        runner._ledger.active_attempt_key = key
        runner._ledger.attempt_timing = Mock(return_value=("submitted-wait-wall", 5200))
        runner._ledger.record_task_outcome = Mock()
        runner._pending_attempts[key] = ("2026-12-28T02:00:00+08:00", 7)
        runner._finish_task(key, None)
        kwargs = runner._ledger.record_task_outcome.call_args.kwargs
        self.assertEqual(kwargs["started_at"], "2026-12-28T02:00:00+08:00")
        self.assertEqual(kwargs["duration_ms"], 7)
        self.assertEqual(runner._pending_attempts, {})


class TestTiltedOrderIconProperty(unittest.TestCase):
    """8e9cf79：倾斜订单卡片图标区域对齐在随机缩放下稳定，边界外返回 None。"""

    def test_property_icon_area_bounds_shape_and_read_only_240_sequences(self):
        rng = random.Random(122533)
        base = fixture_frame("ja_second_row.webp", 618, 430)
        snapshot = base.copy()
        for _ in range(240):
            height = rng.choice((720, 810, 900, 1080, 1260, 1440, 2160))
            width = height * 16 // 9
            interpolation = rng.choice((cv2.INTER_AREA, cv2.INTER_LINEAR, cv2.INTER_CUBIC))
            frame = cv2.resize(base, (width, height), interpolation=interpolation)
            x = rng.randint(-50, 2000)
            y = rng.randint(-50, 1200)
            area = _icon_area(frame, x, y)
            reference = reference_frame(frame)
            span = 58 // 2 + 4 + 4
            inside = y >= span and x >= span and y + span <= reference.shape[0] and x + span <= reference.shape[1]
            if inside:
                self.assertIsInstance(area, np.ndarray)
                self.assertEqual(area.shape, (66, 66, 3))
                self.assertEqual(area.dtype, frame.dtype)
            else:
                self.assertIsNone(area)
        np.testing.assert_array_equal(base, snapshot)

    def test_property_scaled_fixture_identification_and_rejection_40_scales(self):
        rng = random.Random(122534)
        base = fixture_frame("ja_second_row.webp", 618, 430)
        cards = board_row(base)
        self.assertEqual([(c.tier, c.ready) for c in cards], [(3, False), (2, False), (1, True), (1, True)])
        for _ in range(40):
            height = rng.randint(700, 1600)
            width = height * 16 // 9
            interpolation = rng.choice((cv2.INTER_AREA, cv2.INTER_LINEAR, cv2.INTER_CUBIC))
            frame = cv2.resize(base, (width, height), interpolation=interpolation)
            self.assertEqual(cards[0].identify(frame, 23), 1200005)
            self.assertEqual(cards[1].identify(frame, 280), 351000)
            self.assertIsNone(cards[0].identify(frame, 35))
            self.assertIsNone(cards[0].identify(frame, 28))
            self.assertIsNone(Card(-10, -10, 3, False).identify(frame, 23))
            self.assertIsNone(Card(9999, 9999, 3, False).identify(frame, 23))


if __name__ == "__main__":
    unittest.main()
