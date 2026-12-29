"""资源更新确认弹窗与订单看板识别的固定种子属性测试及最小反例回归。"""

from __future__ import annotations

import random
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import Box

from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.image.home_order_board import Card
from src.image.home_order_page import _BOARD_ROW_Y_BANDS, home_order_board_visible
from src.plus.ui_overlays import (
    _RESOURCE_UPDATE_CONFIRM_BODY_REGION,
    RESOURCE_UPDATE_CONFIRM_MAX_ATTEMPTS,
    RESOURCE_UPDATE_CONFIRM_OPERATOR,
    RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL,
    RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR,
    dismiss_transient_overlay,
    transient_overlay_diagnostics,
)

ROOT = Path(__file__).resolve().parents[1]
# 期望模型按语义独立实现：行带只过滤候选，同带内按 ±5 px 邻域聚类并至少两列。
_SAME_ROW_Y_TOLERANCE = 5

_LANG_OK = get_lang_accessor("zh_CN")
_LANGS = {
    "ok": _LANG_OK,
    "empty": SimpleNamespace(login=SimpleNamespace(matchers_for_all_locales=lambda key: [])),
    "error": SimpleNamespace(
        login=SimpleNamespace(matchers_for_all_locales=Mock(side_effect=RuntimeError("lang unavailable")))
    ),
}


def _lang_mode(mode: str):
    return _LANGS[mode]


class _OverlayTask:
    def __init__(self, *, template_hit: bool, ocr_mode: str, confirm: Box, lang_mode: str):
        self.executor = SimpleNamespace(feature_set=object())
        self.safe_box = object()
        self.template_hit = template_hit
        self.ocr_mode = ocr_mode
        self.confirm = confirm
        self.lang = _lang_mode(lang_mode)
        self.now = 0.0
        self.box_of_screen = Mock(return_value="probe_box")
        self.find_one = Mock(side_effect=self._find_one)
        self.find_panel_close_button = Mock(return_value=None)
        self.ocr = Mock(side_effect=self._ocr)
        self.click = Mock(return_value=True)
        self.sleep = Mock()
        self._plus_resource_update_confirm_attempts: list[float] = []
        self._plus_resource_update_confirm_misses = 0

    def active_time(self):
        return self.now

    def _find_one(self, feature_name=None, **kwargs):
        if self.template_hit and feature_name == FeatureList.confirm_button:
            return self.confirm
        return None

    def _ocr(self, *args, **kwargs):
        if self.ocr_mode == "error":
            raise RuntimeError("ocr down")
        if self.ocr_mode == "match":
            return [Box(800, 520, 400, 30, name="需要更新408.17M的游戏资源")]
        if self.ocr_mode == "mismatch":
            return [Box(800, 520, 400, 30, name="是否退出游戏？")]
        return []


class TestResourceUpdateOverlayProperties(unittest.TestCase):
    """校验三重约束、5 秒节流、3 次上限与失败清零的输入/状态序列性质。"""

    def test_property_overlay_decisions_and_state_sequences_240_sequences(self):
        rng = random.Random(122535)
        body_ratio = _RESOURCE_UPDATE_CONFIRM_BODY_REGION[3]
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            for sequence in range(240):
                frame_height = rng.choice((720, 1080, 1440))
                frame_width = frame_height * 16 // 9
                body_bottom = frame_height * body_ratio
                frame = SimpleNamespace(shape=(frame_height, frame_width, 3))
                box_w, box_h = 24, 21
                center_x = rng.uniform(1.0, frame_width - 1.0)
                roll = rng.random()
                if roll < 0.45:
                    center_y = rng.uniform(body_bottom + 0.5, frame_height - 0.5)
                elif roll < 0.8:
                    center_y = rng.uniform(0.5, body_bottom)
                else:
                    center_y = rng.choice((-5.0, float(frame_height) + 5.0))
                    if rng.random() < 0.5:
                        center_x = rng.choice((-5.0, float(frame_width) + 5.0))
                confirm = Box(
                    round(center_x - box_w / 2), round(center_y - box_h / 2), box_w, box_h, name="confirm_button"
                )
                cx, cy = confirm.center()
                position_valid = 0 < cx < frame_width and 0 < cy < frame_height and cy > body_bottom

                task = _OverlayTask(
                    template_hit=True,
                    ocr_mode="match",
                    confirm=confirm,
                    lang_mode="ok",
                )
                attempts: list[float] = []
                misses = 0
                last_at: float | None = None
                last_name: str | None = None
                click_count = 0
                steps = rng.randint(1, 8)
                for _ in range(steps):
                    task.now += rng.choice(
                        (
                            0.0,
                            rng.uniform(0.0, RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL - 0.01),
                            RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL,
                            rng.uniform(RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL, 12.0),
                        )
                    )
                    template_hit = rng.random() < 0.75
                    ocr_mode = rng.choice(("match", "match", "match", "mismatch", "error", "empty"))
                    lang_mode = rng.choice(("ok", "ok", "ok", "ok", "error", "empty"))
                    task.template_hit = template_hit
                    task.ocr_mode = ocr_mode
                    task.lang = _lang_mode(lang_mode)
                    patterns_ok = lang_mode == "ok"

                    expected_click = False
                    if not template_hit:
                        misses += 1
                        if misses >= 3:
                            attempts = []
                            misses = 0
                        expected_diag = {"overlay_hit": "none", "overlay_reason": "no_overlay"}
                    else:
                        misses = 0
                        if not patterns_ok:
                            expected_diag = {
                                "overlay_hit": RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR,
                                "overlay_reason": "missing_update_matchers",
                            }
                        elif ocr_mode == "error":
                            expected_diag = {
                                "overlay_hit": RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR,
                                "overlay_reason": "ocr_error",
                            }
                        elif ocr_mode != "match":
                            expected_diag = {
                                "overlay_hit": RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR,
                                "overlay_reason": "text_not_update",
                            }
                        elif not position_valid:
                            expected_diag = {
                                "overlay_hit": RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR,
                                "overlay_reason": "button_position_invalid",
                            }
                        elif (
                            last_name == RESOURCE_UPDATE_CONFIRM_OPERATOR
                            and last_at is not None
                            and 0 <= task.now - last_at < RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL
                        ):
                            expected_diag = {
                                "overlay_hit": RESOURCE_UPDATE_CONFIRM_OPERATOR,
                                "overlay_reason": "throttled",
                            }
                        elif len(attempts) >= RESOURCE_UPDATE_CONFIRM_MAX_ATTEMPTS:
                            expected_diag = {
                                "overlay_hit": RESOURCE_UPDATE_CONFIRM_OPERATOR,
                                "overlay_reason": "attempt_limit",
                            }
                        else:
                            expected_click = True
                            attempts = [*attempts, task.now]
                            last_at = task.now
                            last_name = RESOURCE_UPDATE_CONFIRM_OPERATOR
                            click_count += 1
                            expected_diag = {
                                "overlay_hit": RESOURCE_UPDATE_CONFIRM_OPERATOR,
                                "overlay_reason": "clicked",
                            }

                    actual = dismiss_transient_overlay(task, frame)
                    self.assertEqual(
                        actual,
                        expected_click,
                        msg=f"sequence={sequence} now={task.now} diag={transient_overlay_diagnostics(task)}",
                    )
                    self.assertEqual(task.click.call_count, click_count, msg=f"sequence={sequence}")
                    actual_attempts = getattr(task, "_plus_resource_update_confirm_attempts", [])
                    self.assertEqual(actual_attempts, attempts, msg=f"sequence={sequence}")
                    self.assertEqual(
                        transient_overlay_diagnostics(task),
                        expected_diag,
                        msg=f"sequence={sequence} template={template_hit} ocr={ocr_mode} lang={lang_mode}",
                    )

    def test_minimal_counterexamples_position_text_and_throttle(self):
        frame = SimpleNamespace(shape=(1080, 1920, 3))
        body_bottom = 1080 * _RESOURCE_UPDATE_CONFIRM_BODY_REGION[3]
        # 最小反例 1：确认按钮中心 510.5 位于正文区底边 615.6 上方，必须零点击且记录位置无效。
        above = Box(1161, 500, 24, 21, name="confirm_button")
        self.assertLess(above.center()[1], body_bottom)
        task = _OverlayTask(template_hit=True, ocr_mode="match", confirm=above, lang_mode="ok")
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            self.assertFalse(dismiss_transient_overlay(task, frame))
        task.click.assert_not_called()
        self.assertEqual(
            transient_overlay_diagnostics(task),
            {"overlay_hit": RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR, "overlay_reason": "button_position_invalid"},
        )

        # 最小反例 2：模板未命中但正文命中时不得 OCR 也不得点击。
        miss = _OverlayTask(template_hit=False, ocr_mode="match", confirm=Box(1161, 659, 24, 21), lang_mode="ok")
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            self.assertFalse(dismiss_transient_overlay(miss, frame))
        miss.ocr.assert_not_called()
        miss.click.assert_not_called()

        # 最小反例 3：5 秒节流期内复测返回 False、零点击且不累计尝试次数。
        throttled = _OverlayTask(
            template_hit=True,
            ocr_mode="match",
            confirm=Box(1161, 659, 24, 21, name="confirm_button"),
            lang_mode="ok",
        )
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            throttled.now = 10.0
            self.assertTrue(dismiss_transient_overlay(throttled, frame))
            throttled.now = 10.0 + RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL - 0.1
            self.assertFalse(dismiss_transient_overlay(throttled, frame))
        self.assertEqual(throttled.click.call_count, 1)
        self.assertEqual(throttled._plus_resource_update_confirm_attempts, [10.0])
        self.assertEqual(transient_overlay_diagnostics(throttled)["overlay_reason"], "throttled")


class TestHomeOrderBoardProperties(unittest.TestCase):
    """校验小容差 y 聚类容忍跨列抖动、拒绝同带跨排，以及分辨率归一后的识别性质。"""

    def test_property_row_band_aggregation_240_random_card_sets(self):
        rng = random.Random(122536)
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        columns = (793, 1095, 1398, 1700)
        outcomes: set[bool] = set()
        with patch("src.image.home_order_page.board_row") as board_row_mock:
            for _ in range(240):
                low, high = rng.choice(_BOARD_ROW_Y_BANDS)
                anchor_y = rng.randint(low, high)
                cards = []
                for _ in range(rng.randint(0, 7)):
                    x = rng.choice((*columns, 0, -10, 999))
                    if rng.random() < 0.55:
                        y = min(max(anchor_y + rng.randint(-12, 12), low), high)
                    else:
                        y = rng.randint(low, high)
                    cards.append(Card(x, y, rng.randint(1, 3), rng.choice((True, False))))
                board_row_mock.return_value = cards
                expected = self._band_columns_visible(cards)
                outcomes.add(expected)
                self.assertEqual(home_order_board_visible(frame), expected, msg=str(cards))
        self.assertEqual(outcomes, {True, False})

    @staticmethod
    def _band_columns_visible(cards: list[Card]) -> bool:
        valid = [card for card in cards if card.x > 0]
        for low, high in _BOARD_ROW_Y_BANDS:
            band_cards = [card for card in valid if low <= card.y <= high]
            for anchor in band_cards:
                columns = {card.x for card in band_cards if abs(card.y - anchor.y) <= _SAME_ROW_Y_TOLERANCE}
                if len(columns) >= 2:
                    return True
        return False

    def test_minimal_counterexample_cross_column_y_jitter(self):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        jittered = [Card(793, 322, 1, True), Card(1095, 320, 2, True), Card(1398, 323, 3, False)]
        with patch("src.image.home_order_page.board_row", return_value=jittered):
            self.assertTrue(home_order_board_visible(frame))
        single_column = [Card(793, 322, 1, True), Card(793, 323, 2, True)]
        with patch("src.image.home_order_page.board_row", return_value=single_column):
            self.assertFalse(home_order_board_visible(frame))
        boundary = [Card(793, 323, 1, True), Card(1095, 320, 2, True)]
        with patch("src.image.home_order_page.board_row", return_value=boundary):
            self.assertTrue(home_order_board_visible(frame))
        over_tolerance = [Card(793, 323, 1, True), Card(1095, 313, 2, True)]
        with patch("src.image.home_order_page.board_row", return_value=over_tolerance):
            self.assertFalse(home_order_board_visible(frame))
        same_band_far = [Card(793, 304, 3, True), Card(1095, 269, 3, False)]
        with patch("src.image.home_order_page.board_row", return_value=same_band_far):
            self.assertFalse(home_order_board_visible(frame))

    def test_property_board_recognition_is_resolution_invariant_60_scales(self):
        rng = random.Random(122537)
        board = cv2.imread(str(ROOT / "ok_templates/screenshot_20261202_023352.png"))
        other = cv2.imread(str(ROOT / "ok_templates/screenshot_20261129_171645.png"))
        world = cv2.imread(str(ROOT / "ok_templates/3.png"))
        assert board is not None and other is not None and world is not None
        for _ in range(60):
            height = rng.randint(700, 1600)
            width = height * 16 // 9
            interpolation = rng.choice((cv2.INTER_AREA, cv2.INTER_LINEAR, cv2.INTER_CUBIC))
            scaled = cv2.resize(board, (width, height), interpolation=interpolation)
            self.assertTrue(
                home_order_board_visible(scaled),
                msg=f"height={height} width={width} interpolation={interpolation}",
            )
            if rng.random() < 0.25:
                self.assertTrue(home_order_board_visible(cv2.cvtColor(scaled, cv2.COLOR_BGR2BGRA)))
        for height in (720, 900, 1080, 1440):
            scaled_other = cv2.resize(other, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
            self.assertFalse(home_order_board_visible(scaled_other))
            scaled_world = cv2.resize(world, (height * 16 // 9, height), interpolation=cv2.INTER_AREA)
            self.assertFalse(home_order_board_visible(scaled_world))
        self.assertFalse(home_order_board_visible(world))
        self.assertFalse(home_order_board_visible(None))
        self.assertFalse(home_order_board_visible(np.zeros((1080, 1920), dtype=np.uint8)))


if __name__ == "__main__":
    unittest.main()
