"""页面切换诊断、家园过渡弹窗安全关闭与进出家园提示节流回归测试。"""

from __future__ import annotations

import contextlib
import logging
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, Mock, patch

import cv2
import numpy as np
from ok import Box, WaitFailedException
from ok.feature.FeatureSet import FeatureSet
from ok.task.exceptions import FinishedException, TaskDisabledException
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.config import config
from src.core.base_game_task import BaseGameTask
from src.core.base_mixin.ui_mixin import UIMixin
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import Page, PageNotFoundError
from src.home.harvest import claim_home
from src.home.seed_shop import SeedShop
from src.plus.ui_overlays import (
    ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS,
    ELEMENT_PARTICLE_CAP_MISS_RESET_FRAMES,
    ELEMENT_PARTICLE_CAP_OPERATOR,
    OVERLAY_CLICK_INTERVAL,
    RESOURCE_UPDATE_CONFIRM_MAX_ATTEMPTS,
    RESOURCE_UPDATE_CONFIRM_OPERATOR,
    RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL,
    RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR,
    dismiss_element_particle_cap_overlay,
    dismiss_transient_overlay,
    transient_overlay_diagnostics,
)
from src.tasks.onetime.home_daily_task import HomeDailyTask

ROOT = Path(__file__).resolve().parents[1]


class _MockTask(UIMixin):
    def __init__(self):
        self.exit_event = MagicMock()
        self.exit_event.is_set.return_value = False
        self._executor = MagicMock(exit_event=self.exit_event)
        self.disabled = False
        self.once_sleep_time = 0.0
        self.clicks = []
        self.current_features = set()
        self._time = 0.0

    @property
    def executor(self):
        return self._executor

    def active_time(self):
        return self._time

    def is_task_disabled(self):
        return self.disabled

    def next_frame(self):
        return self.current_features

    def is_loading_screen(self, frame=None):
        return "loading" in (self.current_features if frame is None else frame)

    def sleep(self, timeout):
        pass

    def find_one(self, feature_name=None, *args, **kwargs):
        if feature_name in self.current_features:
            return {"box": [10, 10, 50, 50]}
        return None

    def click(self, x=-1, *args, **kwargs):
        self.clicks.append(x)

    loop = BaseGameTask.loop


class TestUIGotoDiagnostics(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(Page, "all_pages", {}))
        self.task = _MockTask()

    def replay_frames(self, timeline):
        frames = iter(timeline)
        now = 0.0

        def next_frame():
            nonlocal now
            now, self.task.current_features = next(frames)
            return self.task.current_features

        self.task.next_frame = next_frame
        self.task.active_time = lambda: now

    def test_unknown_page_logs_context_and_keeps_error(self):
        dest = Page("feat_dest", name="dest")
        self.replay_frames(
            [
                (0, set()),
                (2, {"loading"}),
                (7, {"loading"}),
                (9, set()),
                (11.9, set()),
                (12.1, set()),
            ]
        )
        with (
            patch("src.core.base_mixin.ui_mixin.logger") as logger,
            self.assertRaises(PageNotFoundError) as caught,
        ):
            self.task.ui_goto(dest, time_out=20, page_not_found_tolerance=3)
        self.assertEqual(str(caught.exception), "Unknown page.")
        message = logger.error.call_args.args[0]
        self.assertIn("page not found after 12.1s", message)
        self.assertIn("last_page=unknown", message)
        self.assertIn("tolerance=3", message)
        self.assertIn("loading_frames=2", message)
        self.assertIn("missing_frames=0", message)

    def test_timeout_logs_missing_frame_and_action_context(self):
        dest = Page("feat_dest", name="dest")
        start = Page("feat_start", name="start")
        start.link("btn_go", dest)
        Page.build()
        self.replay_frames([(0, {"feat_start"}), (1, {"feat_start"}), (2, {"feat_start"})])
        self.task.click = Mock(return_value=False)
        with (
            patch("src.core.base_mixin.ui_mixin.logger") as logger,
            self.assertRaises(WaitFailedException),
        ):
            self.task.ui_goto(dest, time_out=2, interval=0.0)
        warnings = [call.args[0] for call in logger.warning.call_args_list]
        self.assertTrue(any("rejected by input backend" in message for message in warnings))
        timeout_message = next(message for message in warnings if "timeout diagnostics" in message)
        self.assertIn("last_page=start", timeout_message)
        self.assertIn("actions=3", timeout_message)
        self.assertIn("rejected_actions=3", timeout_message)

    def test_timeout_logs_missing_frames(self):
        dest = Page("feat_dest", name="dest")
        self.replay_frames([(0, None), (1, None), (2, None)])
        with (
            patch("src.core.base_mixin.ui_mixin.logger") as logger,
            self.assertRaises(WaitFailedException),
        ):
            self.task.ui_goto(dest, time_out=2, interval=0.0)
        warnings = [call.args[0] for call in logger.warning.call_args_list]
        timeout_message = next(message for message in warnings if "timeout diagnostics" in message)
        self.assertIn("missing_frames=3", timeout_message)
        self.assertIn("last_page=unknown", timeout_message)

    def test_unknown_branch_uses_transient_overlay_hook_before_failing(self):
        dest = Page("feat_dest", name="dest")
        self.replay_frames([(0, set()), (0.5, set()), (1.0, set()), (1.5, {"feat_dest"})])
        overlay_frames = []

        def overlay(_task, frame):
            overlay_frames.append(frame)
            return len(overlay_frames) <= 2

        with patch.object(UIMixin, "_handle_transient_overlay", overlay):
            self.assertTrue(self.task.ui_goto(dest, time_out=5, page_not_found_tolerance=3))
        self.assertEqual(len(overlay_frames), 2)
        self.assertEqual(self.task.clicks, [])

    def test_on_unknown_keeps_priority_over_transient_overlay(self):
        dest = Page("feat_dest", name="dest")
        self.replay_frames([(0, set()), (0.5, set()), (1.0, set()), (1.5, {"feat_dest"})])
        unknown_calls = []
        overlay_calls = []

        def on_unknown(_task, frame):
            unknown_calls.append(frame)
            return True

        def overlay(_task, frame):
            overlay_calls.append(frame)
            return True

        with patch.object(UIMixin, "_handle_transient_overlay", overlay):
            self.assertTrue(self.task.ui_goto(dest, time_out=5, page_not_found_tolerance=3, on_unknown=on_unknown))
        self.assertEqual(len(unknown_calls), 1)
        self.assertEqual(overlay_calls, [])

    def test_stuck_overlay_is_bounded_and_still_raises_page_not_found(self):
        dest = Page("feat_dest", name="dest")
        self.replay_frames([(i * 0.5, set()) for i in range(14)])
        overlay_calls = []

        def overlay(_task, frame):
            overlay_calls.append(frame)
            return True

        with (
            patch.object(UIMixin, "_handle_transient_overlay", overlay),
            patch("src.core.base_mixin.ui_mixin.logger") as logger,
            self.assertRaises(PageNotFoundError),
        ):
            self.task.ui_goto(dest, time_out=20, page_not_found_tolerance=3, interval=0.0)
        self.assertEqual(len(overlay_calls), UIMixin.MAX_TRANSIENT_OVERLAY_ACTIONS)
        message = logger.error.call_args.args[0]
        self.assertIn(f"overlays={UIMixin.MAX_TRANSIENT_OVERLAY_ACTIONS}", message)

    def test_unknown_page_logs_overlay_hit_and_reason(self):
        dest = Page("feat_dest", name="dest")
        self.replay_frames([(0, set()), (1, set()), (2, set())])

        def overlay(task, frame):
            return False

        with (
            patch.object(UIMixin, "_handle_transient_overlay", overlay),
            patch.object(
                UIMixin,
                "_transient_overlay_diagnostics",
                lambda _self: {
                    "overlay_hit": "element_particle_cap_template",
                    "overlay_reason": "missing_cancel_label",
                },
            ),
            patch("src.core.base_mixin.ui_mixin.logger") as logger,
            self.assertRaises(PageNotFoundError),
        ):
            self.task.ui_goto(dest, time_out=20, page_not_found_tolerance=1)
        message = logger.error.call_args.args[0]
        self.assertIn("last_page=unknown", message)
        self.assertIn("overlay_hit=element_particle_cap_template", message)
        self.assertIn("overlay_reason=missing_cancel_label", message)


class _OverlayTask:
    def __init__(self):
        self.executor = SimpleNamespace(feature_set=object())
        self.safe_box = object()
        self.now = 0.0
        self.clicks = []
        self.sleep = Mock()
        self.find_one = Mock(return_value=None)
        self.find_panel_close_button = Mock(return_value=None)
        self.click = Mock(return_value=True)

    def active_time(self):
        return self.now


class TestTransientOverlay(unittest.TestCase):
    def setUp(self):
        self.task = _OverlayTask()
        self.frame = SimpleNamespace(shape=(1080, 1920, 3))

    def test_levelup_popup_clicks_safe_box_and_throttles(self):
        with patch("src.home.harvest.find_levelup_popup", return_value=object()):
            self.assertTrue(dismiss_transient_overlay(self.task, self.frame))
            self.task.click.assert_called_once_with(self.task.safe_box)
            self.task.now += 0.1
            self.assertFalse(dismiss_transient_overlay(self.task, self.frame))
            self.assertEqual(self.task.click.call_count, 1)
            self.task.now += OVERLAY_CLICK_INTERVAL
            self.assertTrue(dismiss_transient_overlay(self.task, self.frame))
            self.assertEqual(self.task.click.call_count, 2)
        self.task.sleep.assert_called()

    def test_harvest_result_clicks_close_cross(self):
        cross = Box(1843, 252, 25, 26, name="home_claim_cross")
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch.object(self.task, "find_panel_close_button", return_value=cross),
        ):
            self.assertTrue(dismiss_transient_overlay(self.task, self.frame))
        self.task.click.assert_called_once_with(cross)

    def test_unknown_or_missing_frame_never_clicks(self):
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch.object(self.task, "find_panel_close_button", return_value=None),
        ):
            self.assertFalse(dismiss_transient_overlay(self.task, self.frame))
            self.assertFalse(dismiss_transient_overlay(self.task, None))
            self.task.executor.feature_set = None
            self.assertFalse(dismiss_transient_overlay(self.task, self.frame))
        self.task.click.assert_not_called()

    def test_missing_frame_records_explicit_diagnostic(self):
        self.assertFalse(dismiss_transient_overlay(self.task, None))
        self.assertEqual(
            transient_overlay_diagnostics(self.task),
            {"overlay_hit": "none", "overlay_reason": "empty_or_invalid_frame"},
        )
        self.assertFalse(dismiss_transient_overlay(self.task, SimpleNamespace(shape=("bad",))))
        self.assertEqual(transient_overlay_diagnostics(self.task)["overlay_reason"], "empty_or_invalid_frame")
        self.task.executor.feature_set = None
        self.assertFalse(dismiss_transient_overlay(self.task, SimpleNamespace(shape=(1080, 1920, 3))))
        self.assertEqual(transient_overlay_diagnostics(self.task)["overlay_reason"], "detector_unavailable")

    def test_throttled_sleep_propagates_control_signals(self):
        with patch("src.home.harvest.find_levelup_popup", return_value=object()):
            self.assertTrue(dismiss_transient_overlay(self.task, self.frame))
            self.task.now += 0.1
            self.task.sleep.side_effect = TaskDisabledException()
            with self.assertRaises(TaskDisabledException):
                dismiss_transient_overlay(self.task, self.frame)
        self.assertEqual(self.task.click.call_count, 1)

    def test_detection_propagates_finished_signal(self):
        with (
            patch("src.home.harvest.find_levelup_popup", side_effect=FinishedException()),
            self.assertRaises(FinishedException),
        ):
            dismiss_transient_overlay(self.task, self.frame)
        self.task.click.assert_not_called()

    def test_clock_domain_reset_does_not_freeze_overlay_click(self):
        with patch("src.home.harvest.find_levelup_popup", return_value=object()):
            self.task.now = 100.0
            self.assertTrue(dismiss_transient_overlay(self.task, self.frame))
            self.task.now = 1.0
            self.assertTrue(dismiss_transient_overlay(self.task, self.frame))
        self.assertEqual(self.task.click.call_count, 2)

    def test_install_patch_is_idempotent_and_wraps_hook(self):
        from src.patches import transient_overlay_patch

        def stub_handle(_self, _frame):
            return False

        def stub_cap(_self, _frame):
            return False

        def stub_begin(_self):
            return None

        def stub_reset(_self):
            return None

        def stub_diagnostics(_self):
            return {}

        with (
            patch.object(transient_overlay_patch, "_PATCH_INSTALLED", False),
            patch.object(UIMixin, "_handle_transient_overlay", stub_handle),
            patch.object(UIMixin, "_handle_element_particle_cap_overlay", stub_cap),
            patch.object(UIMixin, "_begin_transient_overlay_navigation", stub_begin),
            patch.object(UIMixin, "_reset_transient_overlay_state", stub_reset),
            patch.object(UIMixin, "_transient_overlay_diagnostics", stub_diagnostics),
        ):
            transient_overlay_patch.install_transient_overlay_patch()
            wrapper = UIMixin._handle_transient_overlay
            cap_wrapper = UIMixin._handle_element_particle_cap_overlay
            self.assertIsNot(wrapper, stub_handle)
            self.assertIsNot(cap_wrapper, stub_cap)
            self.assertTrue(getattr(wrapper, "_plus_transient_overlay_wrapped", False))
            self.assertTrue(getattr(cap_wrapper, "_plus_transient_overlay_wrapped", False))
            transient_overlay_patch.install_transient_overlay_patch()
            self.assertIs(UIMixin._handle_transient_overlay, wrapper)
            self.assertIs(UIMixin._handle_element_particle_cap_overlay, cap_wrapper)
            self.assertEqual(
                UIMixin._transient_overlay_diagnostics(cast(UIMixin, self.task)),
                {"overlay_hit": "none", "overlay_reason": "none"},
            )
            with patch("src.home.harvest.find_levelup_popup", return_value=object()):
                self.assertTrue(UIMixin._handle_transient_overlay(cast(UIMixin, self.task), self.frame))
            self.task.click.assert_called_once_with(self.task.safe_box)


class _ElementParticleCapTask:
    def __init__(
        self,
        *,
        template_match=True,
        cancel_boxes=None,
        confirm_boxes=None,
        ocr_error=None,
        lang=None,
    ):
        self.executor = SimpleNamespace(feature_set=object())
        self.safe_box = object()
        self.now = 0.0
        self.clicks = []
        self.sleep = Mock()
        self.lang = get_lang_accessor("zh_CN") if lang is None else lang
        self._template_match = template_match
        self._cancel_boxes = [Box(936, 647, 49, 28, name="取消")] if cancel_boxes is None else cancel_boxes
        self._confirm_boxes = [Box(1232, 647, 52, 29, name="确认")] if confirm_boxes is None else confirm_boxes
        self._ocr_error = ocr_error
        self.box_of_screen = Mock(return_value="probe_box")
        self.find_one = Mock(side_effect=self._find_one)
        self.find_panel_close_button = Mock(return_value=None)
        self.ocr = Mock(side_effect=self._ocr)
        self.click = Mock(side_effect=self._click)

    def _find_one(self, feature_name=None, **kwargs):
        if self._template_match and feature_name == FeatureList.element_particle_cap_warning:
            return Box(760, 506, 388, 58, name=FeatureList.element_particle_cap_warning)
        return None

    def _ocr(self, *args, match=None, **kwargs):
        if self._ocr_error is not None:
            raise self._ocr_error
        return [*self._cancel_boxes, *self._confirm_boxes]

    def _click(self, target):
        self.clicks.append(target)
        return True

    def active_time(self):
        return self.now


class TestElementParticleCapOverlay(unittest.TestCase):
    def setUp(self):
        self.frame = SimpleNamespace(shape=(1080, 1920, 3))

    def test_cancel_is_clicked_only_after_template_and_both_labels(self):
        task = _ElementParticleCapTask()
        self.assertTrue(dismiss_transient_overlay(task, self.frame))
        self.assertEqual(task.ocr.call_count, 1)
        task.click.assert_called_once()
        clicked = task.click.call_args.args[0]
        self.assertEqual(clicked.name, "取消")
        self.assertEqual(clicked.center(), (960, 661))
        self.assertNotEqual(clicked.name, "确认")
        self.assertEqual(
            transient_overlay_diagnostics(task),
            {"overlay_hit": ELEMENT_PARTICLE_CAP_OPERATOR, "overlay_reason": "clicked"},
        )

    def test_uncertain_or_ambiguous_button_layouts_fail_closed(self):
        cases = (
            ({"cancel_boxes": []}, "missing_cancel_label"),
            ({"confirm_boxes": []}, "missing_confirm_label"),
            (
                {"cancel_boxes": [Box(936, 647, 49, 28, name="取消"), Box(940, 647, 49, 28, name="取消")]},
                "ambiguous_cancel_label",
            ),
            (
                {"confirm_boxes": [Box(1232, 647, 52, 29, name="确认"), Box(1240, 647, 52, 29, name="确认")]},
                "ambiguous_confirm_label",
            ),
            ({"cancel_boxes": [Box(1232, 647, 52, 29, name="取消")]}, "button_order_invalid"),
            ({"confirm_boxes": [Box(1232, 760, 52, 29, name="确认")]}, "button_row_invalid"),
            (
                {
                    "cancel_boxes": [Box(936, 536, 49, 28, name="取消")],
                    "confirm_boxes": [Box(1232, 536, 52, 29, name="确认")],
                },
                "button_position_invalid",
            ),
        )
        for kwargs, reason in cases:
            with self.subTest(reason=reason):
                task = _ElementParticleCapTask(**kwargs)
                with patch("src.plus.ui_overlays.logger") as logger:
                    self.assertFalse(dismiss_transient_overlay(task, self.frame))
                task.click.assert_not_called()
                self.assertEqual(transient_overlay_diagnostics(task)["overlay_reason"], reason)
                warning = logger.warning.call_args.args[0]
                self.assertIn(f"operator={ELEMENT_PARTICLE_CAP_OPERATOR}", warning)
                self.assertIn(f"reason={reason}", warning)

    def test_missing_label_matchers_fail_closed(self):
        lang = SimpleNamespace(example=SimpleNamespace(matchers_for_all_locales=lambda key: []))
        task = _ElementParticleCapTask(lang=lang)
        with patch("src.plus.ui_overlays.logger"):
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
        task.ocr.assert_not_called()
        task.click.assert_not_called()
        diagnostic = transient_overlay_diagnostics(task)
        self.assertEqual(diagnostic["overlay_hit"], "element_particle_cap_template")
        self.assertEqual(diagnostic["overlay_reason"], "missing_label_matchers")

    def test_ordinary_confirm_dialog_without_warning_template_never_clicks(self):
        task = _ElementParticleCapTask(template_match=False)
        with patch.object(task, "find_panel_close_button", return_value=None):
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
        task.ocr.assert_not_called()
        task.click.assert_not_called()
        self.assertEqual(transient_overlay_diagnostics(task)["overlay_hit"], "none")

    def test_ocr_error_fails_closed_without_falling_back_to_close_cross(self):
        task = _ElementParticleCapTask(ocr_error=RuntimeError("ocr down"))
        with (
            patch.object(task, "find_panel_close_button") as close_cross,
            patch("src.plus.ui_overlays.logger"),
        ):
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
        close_cross.assert_not_called()
        task.click.assert_not_called()
        self.assertEqual(transient_overlay_diagnostics(task)["overlay_reason"], "ocr_error")

    def test_control_signals_from_ocr_propagate_without_click(self):
        task = _ElementParticleCapTask(ocr_error=TaskDisabledException())
        with self.assertRaises(TaskDisabledException):
            dismiss_transient_overlay(task, self.frame)
        task.click.assert_not_called()

    def test_persistent_popup_is_bounded_and_resets_after_clearing(self):
        task = _ElementParticleCapTask()
        with patch("src.plus.ui_overlays.logger") as logger:
            for index in range(ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS + 2):
                task.now = float(index)
                expected = index < ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS
                self.assertEqual(dismiss_transient_overlay(task, self.frame), expected)
            self.assertEqual(task.click.call_count, ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS)
            self.assertEqual(transient_overlay_diagnostics(task)["overlay_reason"], "attempt_limit")
            warnings = [call.args[0] for call in logger.warning.call_args_list]
            self.assertTrue(
                any(
                    "reason=attempt_limit" in message and f"operator={ELEMENT_PARTICLE_CAP_OPERATOR}" in message
                    for message in warnings
                )
            )
            task._template_match = False
            with patch.object(task, "find_panel_close_button", return_value=None):
                self.assertFalse(dismiss_transient_overlay(task, self.frame))
            task._template_match = True
            task.now += 1.0
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
            self.assertEqual(task.click.call_count, ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS)
            task._template_match = False
            with patch.object(task, "find_panel_close_button", return_value=None):
                for _ in range(ELEMENT_PARTICLE_CAP_MISS_RESET_FRAMES):
                    self.assertFalse(dismiss_transient_overlay(task, self.frame))
            task._template_match = True
            task.now += 1.0
            self.assertTrue(dismiss_transient_overlay(task, self.frame))
        self.assertEqual(task.click.call_count, ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS + 1)


class TestElementParticleCapRealFrames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        frame = cv2.imread(str(ROOT / "ok_templates/element_particle_cap_alert.png"))
        assert frame is not None
        cls.frame = frame
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )

    def make_task(self, frame):
        executor = Mock(
            config=config,
            locale="zh_CN",
            pause_start=None,
            text_fix={},
            ocr_po_translation=None,
            frame=frame,
            feature_set=self.templates,
        )
        executor.method.width, executor.method.height = frame.shape[1], frame.shape[0]
        executor.device_manager.supported_ratio = 16 / 9
        executor.blocked_by_pause.return_value = False
        executor.ocr_lib.return_value = self.ocr
        task = HomeDailyTask(executor, Mock())
        task.lang = get_lang_accessor("zh_CN")
        task.active_time = lambda: 0.0
        task.click = Mock(return_value=True)
        task.sleep = Mock()
        task.log_info = Mock()
        task.logger = Mock()
        return task

    def test_real_popup_clicks_cancel_and_scales(self):
        for size in ((1920, 1080), (1280, 720), (2560, 1440)):
            with self.subTest(size=size):
                frame = self.frame if size == (1920, 1080) else cv2.resize(self.frame, size)
                task = self.make_task(frame)
                with patch("src.home.harvest.find_levelup_popup", return_value=None):
                    self.assertTrue(dismiss_transient_overlay(task, frame))
                task.click.assert_called_once()
                clicked = task.click.call_args.args[0]
                center_x, center_y = clicked.center()
                self.assertAlmostEqual(center_x, 960 * size[0] / 1920, delta=14 * size[0] / 1920)
                self.assertAlmostEqual(center_y, 661 * size[1] / 1080, delta=12 * size[1] / 1080)
                self.assertEqual(
                    transient_overlay_diagnostics(task)["overlay_hit"],
                    ELEMENT_PARTICLE_CAP_OPERATOR,
                )

    def test_warning_template_does_not_match_other_screenshots(self):
        task = self.make_task(self.frame)
        checked = 0
        for path in sorted((ROOT / "ok_templates").glob("*.png")):
            if path.name == "element_particle_cap_alert.png":
                continue
            frame = cv2.imread(str(path))
            if frame is None or frame.shape[:2] != (1080, 1920):
                continue
            checked += 1
            with self.subTest(source=path.name):
                self.assertIsNone(
                    task.find_one(
                        FeatureList.element_particle_cap_warning,
                        box=task.box_of_screen(0.32, 0.38, 0.68, 0.60),
                        frame=frame,
                        threshold=0.78,
                    )
                )
        self.assertGreater(checked, 40)

    def test_same_buttons_without_warning_text_never_click(self):
        frame = self.frame.copy()
        frame[495:575, 740:1170] = 247
        task = self.make_task(frame)

        # 警告框自带的右上角关闭叉仍会被通用关闭叉算子命中，不能靠涂黑掩盖回退路径。
        self.assertIsNotNone(task.find_panel_close_button(frame))
        with patch("src.home.harvest.find_levelup_popup", return_value=None):
            self.assertFalse(dismiss_transient_overlay(task, frame))
        task.click.assert_not_called()

    def test_warning_text_without_buttons_fails_closed(self):
        frame = self.frame.copy()
        frame[610:720, 800:1450] = 247
        task = self.make_task(frame)
        with patch("src.home.harvest.find_levelup_popup", return_value=None):
            self.assertFalse(dismiss_transient_overlay(task, frame))
        task.click.assert_not_called()
        diagnostic = transient_overlay_diagnostics(task)
        self.assertEqual(diagnostic["overlay_hit"], "element_particle_cap_template")
        self.assertIn(
            diagnostic["overlay_reason"],
            ("missing_cancel_label", "missing_confirm_label"),
        )

    def claim_frames(self, frames):
        home = cv2.imread(str(ROOT / "ok_templates/screenshot_20261127_220754.png"))
        harvest = cv2.imread(str(ROOT / "ok_templates/screenshot_20260920_180007.png"))
        assert home is not None and harvest is not None

        def resolve(frame):
            if isinstance(frame, str):
                if frame == "home":
                    return home
                if frame == "harvest":
                    return harvest
            return frame

        resolved = [resolve(frame) for frame in frames]
        task = self.make_task(resolved[0])
        task.next_frame = Mock(return_value=resolved[0])
        task.ui_goto = Mock(return_value=True)
        task.is_loading_screen = Mock(return_value=False)
        now = 0.0

        def replay():
            nonlocal now
            for frame in resolved:
                now += 0.5
                task.executor.frame = frame
                yield frame
            raise TimeoutError("Loop time out.")

        task.active_time = lambda: now
        task.loop = Mock(side_effect=lambda *args, **kwargs: replay())
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch.object(
                HomeDailyTask,
                "_handle_element_particle_cap_overlay",
                lambda daily_task, frame: dismiss_element_particle_cap_overlay(daily_task, frame),
            ),
            contextlib.suppress(TimeoutError),
        ):
            claim_home(task)
        return task, home, harvest

    def test_claim_home_cancels_element_cap_popup_and_preserves_other_claim_spot(self):
        task, _, _ = self.claim_frames(["home", self.frame, "home", "harvest", "home", "home", "home"])
        clicked_names = [call.args[0].name for call in task.click.call_args_list]
        self.assertEqual(
            clicked_names,
            [
                FeatureList.home_building_claim,
                "取消",
                FeatureList.home_ranch_claim,
                FeatureList.home_claim_cross,
            ],
        )
        self.assertNotIn("确认", clicked_names)
        cap_click = task.click.call_args_list[1].args[0]
        self.assertAlmostEqual(cap_click.center()[0], 960, delta=14)
        self.assertAlmostEqual(cap_click.center()[1], 661, delta=12)

    def test_claim_home_rejects_popup_without_warning_text(self):
        negative = self.frame.copy()
        negative[495:575, 740:1170] = 247
        task, _, _ = self.claim_frames(["home", negative, "home", "home", "home"])
        clicked_names = [call.args[0].name for call in task.click.call_args_list]
        self.assertNotIn("取消", clicked_names)
        self.assertNotIn("确认", clicked_names)
        self.assertGreaterEqual(clicked_names.count(FeatureList.home_building_claim), 2)
        warning = task.logger.warning.call_args.args[0]
        self.assertIn("particle_cap_clicks=0", warning)


class TestOverlayRealFrames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.bright = cv2.imread("ok_templates/screenshot_20260920_180007.png")
        assert cls.bright is not None
        cls.dimmed = np.clip(cls.bright.astype(np.float32) * 0.35, 0, 255).astype(np.uint8)

    def make_task(self, frame):
        executor = Mock(frame=frame, feature_set=self.templates, pause_start=None)
        executor.method.height, executor.method.width = frame.shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        task = HomeDailyTask(executor, Mock())
        task.active_time = lambda: 0.0
        task.click = Mock(return_value=True)
        task.sleep = Mock()
        return task

    def test_dimmed_background_close_cross_is_not_clicked(self):
        task = self.make_task(self.dimmed)
        with patch("src.home.harvest.find_levelup_popup", return_value=None):
            self.assertFalse(dismiss_transient_overlay(task, self.dimmed))
        task.click.assert_not_called()
        task.sleep.assert_not_called()

    def test_bright_harvest_close_cross_is_clicked(self):
        task = self.make_task(self.bright)
        with patch("src.home.harvest.find_levelup_popup", return_value=None):
            self.assertTrue(dismiss_transient_overlay(task, self.bright))
        self.assertEqual(task.click.call_count, 1)


class _ResourceUpdateTask:
    def __init__(
        self,
        *,
        confirm=None,
        ocr_text="需要更新408.17M的游戏资源",
        ocr_error=None,
        lang=None,
        close_cross=None,
        template_hit=True,
    ):
        self.executor = SimpleNamespace(feature_set=object())
        self.safe_box = object()
        self.now = 0.0
        self.template_hit = template_hit
        self.confirm = Box(1161, 659, 24, 21, name="confirm_button") if confirm is None else confirm
        self.lang = get_lang_accessor("zh_CN") if lang is None else lang
        self.ocr_text = ocr_text
        self.ocr_error = ocr_error
        self.box_of_screen = Mock(return_value="probe_box")
        self.find_one = Mock(side_effect=self._find_one)
        self.find_panel_close_button = Mock(return_value=close_cross)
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
        if self.ocr_error is not None:
            raise self.ocr_error
        return [Box(800, 530, 400, 30, name=self.ocr_text)] if self.ocr_text else []


class TestResourceUpdateConfirmOverlay(unittest.TestCase):
    def setUp(self):
        self.frame = SimpleNamespace(shape=(1080, 1920, 3))

    def test_confirms_only_when_confirm_template_and_update_text_match(self):
        task = _ResourceUpdateTask()
        with patch("src.home.harvest.find_levelup_popup", return_value=None):
            self.assertTrue(dismiss_transient_overlay(task, self.frame))
        task.click.assert_called_once_with(task.confirm)
        self.assertEqual(
            transient_overlay_diagnostics(task),
            {"overlay_hit": RESOURCE_UPDATE_CONFIRM_OPERATOR, "overlay_reason": "clicked"},
        )

    def test_other_confirm_dialog_text_never_clicks(self):
        task = _ResourceUpdateTask(ocr_text="是否退出游戏？")
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
        task.click.assert_not_called()
        diagnostic = transient_overlay_diagnostics(task)
        self.assertEqual(diagnostic["overlay_hit"], RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR)
        self.assertEqual(diagnostic["overlay_reason"], "text_not_update")

    def test_missing_patterns_and_ocr_errors_fail_closed(self):
        empty_lang = SimpleNamespace(login=SimpleNamespace(matchers_for_all_locales=lambda key: []))
        for task, reason in (
            (_ResourceUpdateTask(lang=empty_lang), "missing_update_matchers"),
            (_ResourceUpdateTask(ocr_error=RuntimeError("ocr down")), "ocr_error"),
        ):
            with self.subTest(reason=reason):
                with (
                    patch("src.home.harvest.find_levelup_popup", return_value=None),
                    patch("src.plus.ui_overlays.logger"),
                ):
                    self.assertFalse(dismiss_transient_overlay(task, self.frame))
                task.click.assert_not_called()
                diagnostic = transient_overlay_diagnostics(task)
                self.assertEqual(diagnostic["overlay_hit"], RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR)
                self.assertEqual(diagnostic["overlay_reason"], reason)

    def test_persistent_popup_is_throttled_and_bounded(self):
        task = _ResourceUpdateTask()
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            for index in range(RESOURCE_UPDATE_CONFIRM_MAX_ATTEMPTS + 2):
                task.now = index * (RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL + 0.1)
                expected = index < RESOURCE_UPDATE_CONFIRM_MAX_ATTEMPTS
                self.assertEqual(dismiss_transient_overlay(task, self.frame), expected)
            self.assertEqual(task.click.call_count, RESOURCE_UPDATE_CONFIRM_MAX_ATTEMPTS)
            self.assertEqual(transient_overlay_diagnostics(task)["overlay_reason"], "attempt_limit")
            task.now += RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
            self.assertEqual(task.click.call_count, RESOURCE_UPDATE_CONFIRM_MAX_ATTEMPTS)

    def test_confirm_button_above_body_bottom_fails_closed_with_zero_clicks(self):
        # 帧高 1080 的正文区底边为 615.6；按钮中心位于其上时必须零点击并记录位置无效。
        task = _ResourceUpdateTask(confirm=Box(1161, 500, 24, 21, name="confirm_button"))
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger") as logger,
        ):
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
        task.click.assert_not_called()
        diagnostic = transient_overlay_diagnostics(task)
        self.assertEqual(diagnostic["overlay_hit"], RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR)
        self.assertEqual(diagnostic["overlay_reason"], "button_position_invalid")
        warning = logger.warning.call_args.args[0]
        self.assertIn(f"operator={RESOURCE_UPDATE_CONFIRM_OPERATOR}", warning)
        self.assertIn("reason=button_position_invalid", warning)

    def test_retry_within_five_seconds_is_throttled_without_new_attempt(self):
        task = _ResourceUpdateTask()
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            task.now = 10.0
            self.assertTrue(dismiss_transient_overlay(task, self.frame))
            attempts = list(task._plus_resource_update_confirm_attempts)
            self.assertEqual(attempts, [10.0])
            task.now = 10.0 + RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL - 0.1
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
            self.assertEqual(task.click.call_count, 1)
            self.assertEqual(task._plus_resource_update_confirm_attempts, attempts)
            self.assertEqual(transient_overlay_diagnostics(task)["overlay_reason"], "throttled")
            task.sleep.assert_called_with(0.05)
            task.now = 10.0 + RESOURCE_UPDATE_CONFIRM_RETRY_INTERVAL
            self.assertTrue(dismiss_transient_overlay(task, self.frame))
            self.assertEqual(task.click.call_count, 2)
            self.assertEqual(task._plus_resource_update_confirm_attempts, [10.0, 15.0])

    def test_update_text_without_template_hits_never_clicks(self):
        task = _ResourceUpdateTask(template_hit=False)
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
        task.ocr.assert_not_called()
        task.click.assert_not_called()
        self.assertEqual(transient_overlay_diagnostics(task)["overlay_hit"], "none")

    def test_lang_lookup_failure_fails_closed_with_zero_clicks(self):
        class _BrokenLogin:
            @property
            def matchers_for_all_locales(self):
                raise RuntimeError("lang unavailable")

        task = _ResourceUpdateTask(lang=SimpleNamespace(login=_BrokenLogin()))
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.plus.ui_overlays.logger"),
        ):
            self.assertFalse(dismiss_transient_overlay(task, self.frame))
        task.ocr.assert_not_called()
        task.click.assert_not_called()
        diagnostic = transient_overlay_diagnostics(task)
        self.assertEqual(diagnostic["overlay_hit"], RESOURCE_UPDATE_CONFIRM_TEMPLATE_OPERATOR)
        self.assertEqual(diagnostic["overlay_reason"], "missing_update_matchers")


class TestResourceUpdateConfirmRealFrame(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.36 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        popup = cv2.imread(str(ROOT / "tests/fixtures/login/resource_update.jpg"))
        assert popup is not None
        cls.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        cls.frame[420:700, 480:1440] = popup
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )

    def make_task(self, frame):
        executor = Mock(
            config=config,
            locale="zh_CN",
            pause_start=None,
            text_fix={},
            ocr_po_translation=None,
            frame=frame,
            feature_set=self.templates,
        )
        executor.method.width, executor.method.height = frame.shape[1], frame.shape[0]
        executor.device_manager.supported_ratio = 16 / 9
        executor.blocked_by_pause.return_value = False
        executor.ocr_lib.return_value = self.ocr
        task = HomeDailyTask(executor, Mock())
        task.lang = get_lang_accessor("zh_CN")
        task.active_time = lambda: 0.0
        task.click = Mock(return_value=True)
        task.sleep = Mock()
        task.log_info = Mock()
        task.logger = Mock()
        return task

    def test_real_update_popup_clicks_confirm(self):
        task = self.make_task(self.frame)
        with patch("src.home.harvest.find_levelup_popup", return_value=None):
            self.assertTrue(dismiss_transient_overlay(task, self.frame))
        task.click.assert_called_once()
        clicked = task.click.call_args.args[0]
        center_x, center_y = clicked.center()
        self.assertAlmostEqual(center_x, 1173, delta=16)
        self.assertAlmostEqual(center_y, 670, delta=14)
        self.assertEqual(
            transient_overlay_diagnostics(task),
            {"overlay_hit": RESOURCE_UPDATE_CONFIRM_OPERATOR, "overlay_reason": "clicked"},
        )

    def test_blank_frame_never_clicks(self):
        blank = np.zeros((1080, 1920, 3), dtype=np.uint8)
        task = self.make_task(blank)
        with patch("src.home.harvest.find_levelup_popup", return_value=None):
            self.assertFalse(dismiss_transient_overlay(task, blank))
        task.click.assert_not_called()


class TestSeedShopSwitchHome(unittest.TestCase):
    def make_task(self):
        executor = Mock(config={}, locale="en_US", pause_start=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = Mock(config={}, locale="en_US", pause_start=None)
        task.tr = lambda message: message
        task.logger = Mock()
        task.box_of_screen = Mock(return_value="confirm_box")
        task.find_one = Mock(return_value=None)
        task.click = Mock(return_value=True)
        task.send_key = Mock()
        task._arrival_hud = Mock()
        task._map_hud = Mock(return_value=False)
        task._map_text = Mock(return_value=False)
        task.is_loading_screen = Mock(return_value=False)
        return task, SeedShop(task)

    def walk_frames(self, task, *frames):
        now = 0.0

        task.active_time = lambda: now

        def advance_loop(time_out, **kwargs):
            nonlocal now
            for frame in frames:
                now += 0.5
                yield frame

        task.loop = Mock(side_effect=advance_loop)

    def test_rejected_confirmation_click_is_throttled_and_logged(self):
        task, shop = self.make_task()
        task.find_one = Mock(return_value="confirm")
        task._map_text = Mock(side_effect=lambda frame, key, region: key == "enter_home")
        attempts = []

        def reject(_box):
            attempts.append(task.active_time())
            return False

        task.click = Mock(side_effect=reject)
        self.walk_frames(task, *(["prompt"] * 12))
        with self.assertRaises(WaitFailedException) as caught:
            shop._switch_home()
        self.assertIn("无法确认进出家园的提示", str(caught.exception))
        self.assertEqual(attempts, [0.5, 1.5, 2.5, 3.5, 4.5, 5.5])
        warning = task.logger.warning.call_args.args[0]
        self.assertIn("prompt_direction=True", warning)
        self.assertIn("h_presses=0", warning)
        self.assertIn("unknown_frames=0", warning)

    def test_not_on_main_hud_failure_reports_h_never_sent(self):
        task, shop = self.make_task()
        self.walk_frames(task, *(["unknown"] * 25))
        with self.assertRaises(WaitFailedException) as caught:
            shop._switch_home()
        self.assertIn("无法确认进出家园的提示", str(caught.exception))
        task.send_key.assert_not_called()
        task.click.assert_not_called()
        warning = task.logger.warning.call_args.args[0]
        self.assertIn("not_on_main_hud=True", warning)
        self.assertIn("h_presses=0", warning)

    def test_rejected_h_press_counted_and_cooldown_not_unknown(self):
        task, shop = self.make_task()
        task._map_hud = Mock(return_value=True)
        task.send_key = Mock(return_value=False)
        self.walk_frames(task, *(["hud"] * 8))
        with self.assertRaises(WaitFailedException):
            shop._switch_home()
        self.assertEqual(task.send_key.call_count, 4)
        warning = task.logger.warning.call_args.args[0]
        self.assertIn("h_presses=4", warning)
        self.assertIn("h_rejected=4", warning)
        self.assertIn("unknown_frames=0", warning)


class TestHarvestTimeoutDiagnostics(unittest.TestCase):
    def test_claim_home_timeout_logs_frame_context_and_reraises(self):
        task = Mock()
        task.next_frame = Mock(return_value="first")
        task.find_one = Mock(return_value=None)
        task.ui_goto = Mock(return_value=True)
        task.active_time = Mock(return_value=0.0)
        task.sleep = Mock()
        task.click = Mock()
        task.logger = Mock()
        task.is_loading_screen = Mock(side_effect=lambda frame: frame == "loading")

        def loop(time_out):
            yield "unknown"
            yield "loading"
            yield None
            raise TimeoutError("Loop time out.")

        task.loop = Mock(side_effect=loop)
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
            self.assertRaises(TimeoutError) as caught,
        ):
            claim_home(task)
        self.assertEqual(str(caught.exception), "Loop time out.")
        task.click.assert_not_called()
        warning = task.logger.warning.call_args.args[0]
        self.assertIn("家园收获等待超时", warning)
        self.assertIn("frames=3", warning)
        self.assertIn("unknown=1", warning)
        self.assertIn("loading=1", warning)
        self.assertIn("missing=1", warning)

    def test_handled_overlays_are_not_counted_as_unknown_frames(self):
        task = Mock()
        task.next_frame = Mock(return_value="first")
        cross_box = object()

        def find_one(feature=None, *, frame=None, **kwargs):
            return cross_box if frame == "cross" else None

        task.find_one = Mock(side_effect=find_one)
        task.ui_goto = Mock(return_value=True)
        task.active_time = Mock(return_value=0.0)
        task.sleep = Mock()
        task.click = Mock()
        task.logger = Mock()
        task.is_loading_screen = Mock(return_value=False)

        def loop(time_out):
            yield "levelup"
            yield "cross"
            yield "unknown"
            yield None
            raise TimeoutError("Loop time out.")

        task.loop = Mock(side_effect=loop)
        with (
            patch(
                "src.home.harvest.find_levelup_popup",
                side_effect=lambda _task, frame: object() if frame == "levelup" else None,
            ),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
            self.assertRaises(TimeoutError),
        ):
            claim_home(task)
        self.assertEqual(task.click.call_count, 2)
        warning = task.logger.warning.call_args.args[0]
        self.assertIn("frames=4", warning)
        self.assertIn("levelup_clicks=1", warning)
        self.assertIn("close_clicks=1", warning)
        self.assertIn("unknown=1", warning)


if __name__ == "__main__":
    unittest.main()
