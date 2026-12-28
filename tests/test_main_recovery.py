import unittest
from pathlib import Path
from unittest.mock import Mock, call

import cv2
import numpy as np
from ok import TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import PageNotFoundError, page_claim_popup, page_home, page_login, page_main, page_small_month_card
from src.image.bond_level_up import bond_level_up_visible

ROOT = Path(__file__).resolve().parents[1]


def bond_frame():
    # 720p 的牵绊 3 → 4，有「前往查看」按钮。只保留面板和关闭提示。
    frame = np.zeros((720, 1280, 3), np.uint8)
    crop = cv2.imread(str(ROOT / "tests/fixtures/login/bond_level_up.png"))
    assert crop is not None
    frame[256:640, 576:976] = crop
    return frame


def mail_popup_frame():
    # Issue #405 收到新邮件弹窗右上角圆框关闭叉，按 1080p 原坐标回放。
    frame = np.zeros((1080, 1920, 3), np.uint8)
    crop = cv2.imread(str(ROOT / "tests/fixtures/login/mail_popup_close.png"))
    assert crop is not None
    frame[260:440, 1360:1560] = crop
    return frame


class TestBondLevelUp(unittest.TestCase):
    def test_different_characters_levels_and_optional_view_button(self):
        # 牵绊 2 → 3 的实机整图没有跳转按钮。
        other = cv2.imread(str(ROOT / "ok_templates/screenshot_20260925_001303.png"))
        assert other is not None
        for frame in (bond_frame(), other):
            for size in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
                with self.subTest(size=size, source=frame.shape):
                    scaled = cv2.resize(frame, size)
                    self.assertTrue(bond_level_up_visible(scaled))
                    self.assertTrue(bond_level_up_visible(cv2.cvtColor(scaled, cv2.COLOR_BGR2BGRA)))

    def test_does_not_depend_on_chinese_labels(self):
        frame = bond_frame()
        frame[274:295, 610:775] = frame[274:295, 760:761]
        frame[300:] = 105
        cv2.putText(frame, "Bond", (616, 290), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
        cv2.putText(frame, "Tap anywhere to close", (555, 618), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (202, 202, 202), 1)
        self.assertTrue(bond_level_up_visible(frame))

    def test_incomplete_overlay_and_unrelated_rewards(self):
        self.assertFalse(bond_level_up_visible(None))
        for region, fill in ((np.s_[270:298], 0), (np.s_[275:294, 857:882], 0), (np.s_[598:625], 255)):
            frame = bond_frame()
            frame[region] = fill
            self.assertFalse(bond_level_up_visible(frame))
        for stamp in ("20260920_211647", "20260925_153427", "20260925_123947", "20261208_164835", "20260918_224930"):
            with self.subTest(image=stamp):
                frame = cv2.imread(str(ROOT / f"ok_templates/screenshot_{stamp}.png"))
                self.assertIsNotNone(frame)
                self.assertFalse(bond_level_up_visible(frame))


class TestMainRecovery(unittest.TestCase):
    def advance_time(self, timeout):
        self.now += timeout

    def navigation_task(self):
        task = object.__new__(BaseGameTask)
        task._logged_in = False
        task.check_resolution = Mock()
        task.info_set = Mock()
        task.tr = lambda message: message
        self.now = 0.0
        task.active_time = lambda: self.now
        task.sleep = self.advance_time
        task.is_loading_screen = lambda frame=None: False
        task.next_frame = object
        return task

    def loading_task(self):
        task = self.navigation_task()
        task.is_loading_screen = lambda frame=None: self.now < 40
        task._ui_page_appear_in_frame = lambda page, frame: page is page_main
        return task

    def test_login_can_load_for_more_than_thirty_seconds(self):
        task = self.loading_task()
        task.ensure_main()
        self.assertTrue(task._logged_in)
        self.assertGreaterEqual(self.now, 40)

    def test_shorter_caller_timeout_still_applies_during_loading(self):
        task = self.loading_task()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=5)
        self.assertLess(self.now, 5.2)
        self.assertFalse(task._logged_in)

    def test_4k_main_hud_settles_without_opening_menu(self):
        # Issue #272 的两张 3840x2160 原图只保留右上角色按钮及周围背景，按原坐标回放。
        templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        for name in ("main_4k_1640.png", "main_4k_1645.png"):
            with self.subTest(name=name):
                hud = cv2.imread(str(Path(__file__).parent / "fixtures" / "login" / name))
                self.assertIsNotNone(hud)
                assert hud is not None
                frame = np.zeros((2160, 3840, 3), np.uint8)
                frame[48:128, 3664:3760] = hud
                executor = Mock(feature_set=templates, frame=frame, exit_event=None)
                executor.method.width, executor.method.height = 3840, 2160
                executor.device_manager.supported_ratio = 16 / 9
                task = self.navigation_task()
                task._executor = executor
                task.next_frame = Mock(return_value=frame)
                task.back = Mock()
                task.send_key = Mock()

                task.ensure_main(time_out=5)

                self.assertTrue(task._logged_in)
                task.back.assert_not_called()
                task.send_key.assert_not_called()

    def replay_login(self, timeline):
        task = self.navigation_task()
        task.find_one = Mock(return_value=None)
        frames = iter(timeline)
        visible = None

        def next_frame():
            nonlocal visible
            self.now, visible = next(frames)
            return object()

        task.next_frame = next_frame
        task.is_loading_screen = lambda frame: visible == "loading"
        task._ui_page_appear_in_frame = lambda page, frame: page is visible
        task.box_of_screen = lambda *bounds: bounds
        clicked = []
        task.click = Mock(side_effect=lambda box: clicked.append(visible))
        task.back = Mock()
        task.ensure_main()
        task.back.assert_not_called()
        self.assertTrue(task._logged_in)
        return clicked

    def test_cpu_warning_preempts_queue_close_and_retries(self):
        task = self.navigation_task()
        task.lang = get_lang_accessor(None)
        task.box_of_screen = lambda *bounds: bounds
        button = object()
        task.find_one = Mock(
            side_effect=lambda feature, **kw: button if feature == FeatureList.confirm_button_2 else None
        )
        task.ocr = Mock(side_effect=lambda *args, match, **kwargs: match.search("Intel 第 13/14 代"))
        task.click = Mock()
        recover = Mock(return_value=True)
        frames = iter([0, 0.1, 0.6, 1.2, 2, 2.8, 3.6])

        def next_frame():
            self.now = next(frames)
            return object()

        task.next_frame = next_frame
        task._ui_route_page = lambda *args: page_main if self.now >= 2 else None
        self.assertTrue(task.ui_goto(page_main, interval=0.5, on_unknown=recover))
        self.assertEqual(task.click.call_args_list, [call(button)] * 3)
        recover.assert_not_called()
        task.click.reset_mock()
        task.ocr.side_effect = None
        task.ocr.return_value = []
        self.assertFalse(task._handle_cpu_warning(object()))
        task.click.assert_not_called()

    def test_login_waits_through_both_brief_main_screens(self):
        clicked = self.replay_login(
            [
                (0, page_login),
                (2, "loading"),
                (54, page_main),
                (54.8, page_main),
                (55, page_small_month_card),
                (57, page_small_month_card),
                (59, None),
                (61, page_main),
                (63, page_main),
                (64, page_claim_popup),
                (66, page_main),
                (66.8, page_main),
                (67.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_login, page_small_month_card, page_small_month_card, page_claim_popup])
        self.assertEqual(self.now, 67.6)

    def test_card_may_have_disappeared_before_detection(self):
        clicked = self.replay_login(
            [
                (0, page_main),
                (0.5, None),
                (1, page_claim_popup),
                (3, page_main),
                (3.8, page_main),
                (4.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_claim_popup])
        self.assertEqual(self.now, 4.6)

    def test_login_without_card_needs_no_reward_click(self):
        clicked = self.replay_login(
            [
                (0, page_login),
                (2, "loading"),
                (20, page_main),
                (20.8, page_main),
                (21.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_login])

    def test_capture_gap_can_skip_the_entire_animation(self):
        clicked = self.replay_login(
            [
                (0, page_main),
                (0.6, page_main),
                (8, page_main),
                (8.4, page_claim_popup),
                (10, page_main),
                (10.8, page_main),
                (11.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_claim_popup])

    def test_persistent_card_retries_until_active_timeout(self):
        task = self.navigation_task()
        task.is_loading_screen = lambda frame=None: False
        task._ui_page_appear_in_frame = lambda page, frame: page is page_small_month_card
        task.box_of_screen = Mock()
        task.click = Mock()
        task.back = Mock()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=6)
        self.assertEqual(task.click.call_count, 4)
        task.back.assert_not_called()
        self.assertFalse(task._logged_in)

    def test_bond_over_main_retries_only_on_fresh_visible_frames(self):
        task = self.navigation_task()
        task._logged_in = True
        task.find_one = Mock(return_value=None)
        panel = bond_frame()
        main = object()
        loading = panel.copy()
        task.is_loading_screen = lambda frame: frame is loading
        task._ui_page_appear_in_frame = lambda page, frame: page is page_main and (frame is panel or frame is main)
        task.box_of_screen = lambda *bounds: bounds
        frames = iter(
            [
                (0, panel),
                (0.2, panel),
                (0.6, panel),
                (1.2, panel),
                (2, None),
                (3, loading),
                (4, object()),
                (5, main),
                (5.8, main),
                (6.6, main),
            ]
        )

        def next_frame():
            self.now, frame = next(frames)
            return frame

        task.next_frame = next_frame
        clicks = []
        task.click = lambda box: clicks.append((self.now, box))
        task.ensure_main()
        self.assertEqual(clicks, [(t, task.safe_box) for t in (0, 0.6, 1.2)])
        self.assertEqual(self.now, 6.6)

    def test_bond_blocks_non_main_shortcut_and_can_chain_into_a_reward(self):
        task = self.navigation_task()
        panel = bond_frame()
        task.next_frame = Mock(side_effect=[panel, panel, page_home])
        task._ui_page_appear_in_frame = lambda page, frame: page is page_home
        task.box_of_screen = lambda *bounds: bounds
        task.click = Mock()
        self.assertTrue(task.ui_ensure(page_home))
        task.click.assert_called_once_with(task.safe_box)
        self.assertEqual(task.next_frame.call_count, 3)

        task.next_frame = Mock(side_effect=[panel, page_claim_popup, page_main])
        task._ui_page_appear_in_frame = lambda page, frame: page is frame
        task._logged_in = True
        self.now += 1
        task.ensure_main()
        self.assertEqual(task.click.call_count, 3)

    def test_bond_timeout_and_cancellation(self):
        task = self.navigation_task()
        panel = bond_frame()
        task.next_frame = Mock(return_value=panel)
        task.box_of_screen = lambda *bounds: bounds
        task.click = Mock()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=1.2)
        self.assertEqual(task.click.call_count, 3)
        self.now += 1
        task.next_frame.side_effect = [panel, TaskDisabledException()]
        with self.assertRaises(TaskDisabledException):
            task.ensure_main()
        self.assertEqual(task.click.call_count, 4)

    def test_bond_appearing_during_unknown_page_recovery_preempts_confirm(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=[PageNotFoundError(), True])
        task.next_frame = Mock(return_value=bond_frame())
        task.box_of_screen = lambda *bounds: bounds
        task.click = Mock()
        task.handle_login = Mock(return_value=False)
        task.handle_confirm = Mock()
        task.ensure_main()
        task.click.assert_called_once_with(task.safe_box)
        task.handle_login.assert_not_called()
        task.handle_confirm.assert_not_called()
        self.assertEqual(task.ui_ensure.call_count, 2)

    def test_popup_retry_uses_remaining_active_time(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=[PageNotFoundError(), True])
        task.handle_login = Mock(return_value=True)
        task.ensure_main(time_out=600)
        self.assertEqual(
            task.ui_ensure.call_args_list,
            [
                call(page_main, time_out=600),
                call(page_main, time_out=600 - task.once_sleep_time),
            ],
        )

    def test_cancelled_navigation_does_not_mark_logged_in(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(return_value=False)
        with self.assertRaises(TaskDisabledException):
            task.ensure_main()
        self.assertFalse(task._logged_in)

    def test_stops_after_first_handled_popup(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=PageNotFoundError())
        task.handle_login = Mock(return_value=False)
        task.handle_confirm = Mock(return_value=True)
        task.handle_claim_popup = Mock()
        task.sleep = Mock()
        task.back = Mock()
        self.assertFalse(task._ensure_main(True))
        task.handle_claim_popup.assert_not_called()
        task.back.assert_not_called()

    def test_unknown_page_uses_back_only_when_close_is_visible(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=PageNotFoundError())
        task.handle_login = Mock(return_value=False)
        task.handle_confirm = Mock(return_value=False)
        task.handle_claim_popup = Mock(return_value=False)
        task.sleep = Mock()
        task.back = Mock()
        task.find_one = Mock(side_effect=[None, object()])
        self.assertFalse(task._ensure_main(True))
        task.back.assert_not_called()
        self.assertFalse(task._ensure_main(True))
        task.back.assert_called_once_with()

    def _template_task(self, templates, frame):
        executor = Mock(feature_set=templates, frame=frame, exit_event=None)
        executor.method.height, executor.method.width = frame.shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        task = self.navigation_task()
        task._executor = executor
        return task

    def test_mail_popup_close_button_detection_across_resolutions_and_guards(self):
        templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        popup = mail_popup_frame()

        for width, height in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
            scaled = cv2.resize(popup, (width, height))
            for frame in (scaled, cv2.cvtColor(scaled, cv2.COLOR_BGR2BGRA)):
                with self.subTest(size=(width, height), channels=frame.shape[2]):
                    task = self._template_task(templates, frame)
                    button = task.find_panel_close_button(frame)
                    self.assertIsNotNone(button)
                    cx, cy = button.center()
                    self.assertAlmostEqual(cx / width, 0.771, delta=0.005)
                    self.assertAlmostEqual(cy / height, 0.295, delta=0.005)

        task = self._template_task(templates, popup)
        self.assertIsNone(task.find_panel_close_button(None))
        self.assertIsNone(task.find_panel_close_button(object()))
        self.assertIsNone(task.find_panel_close_button((popup * 0.5).astype(np.uint8)))

        ambiguous = popup.copy()
        ambiguous[80:260, 1600:1800] = popup[260:440, 1360:1560]
        self.assertIsNone(task.find_panel_close_button(ambiguous))

        for name in (
            "0.png",
            "screenshot_20260918_224930.png",
            "screenshot_20260925_123947.png",
            "screenshot_20261201_194738.png",
            "screenshot_20261208_164835.png",
        ):
            with self.subTest(image=name):
                frame = cv2.imread(str(ROOT / "ok_templates" / name))
                self.assertIsNotNone(frame)
                self.assertIsNone(self._template_task(templates, frame).find_panel_close_button(frame))

    def test_mail_popup_closes_after_swallowed_click_and_delayed_dismissal(self):
        templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        popup = mail_popup_frame()
        blank = np.zeros_like(popup)
        loading = popup.copy()
        main = cv2.imread(str(ROOT / "ok_templates/screenshot_20260918_224930.png"))
        assert main is not None
        task = self._template_task(templates, popup)
        task.is_loading_screen = lambda frame=None: frame is loading

        # 第一次点击被吞；第二次点击后经历空白过渡与加载，再稳定进入主界面。
        timeline = iter(
            [
                (0.0, popup),
                (3.1, popup),
                (3.2, popup),  # 捕获 PageNotFoundError 后的恢复帧：第 1 次点关闭叉（被吞）
                (4.7, popup),
                (7.8, popup),
                (7.9, popup),  # 第 2 次点关闭叉（生效）
                (9.4, blank),
                (10.0, loading),
                (10.5, main),
                (11.3, main),
                (12.1, main),
            ]
        )

        def next_frame():
            self.now, frame = next(timeline)
            task._executor.frame = frame
            return frame

        clicks = []
        task.next_frame = next_frame
        task.click = Mock(side_effect=lambda box: clicks.append((self.now, box.center())))
        task.back = Mock()
        task.send_key = Mock()

        task.ensure_main(time_out=30)

        self.assertTrue(task._logged_in)
        self.assertEqual(len(clicks), 2)
        for _, (cx, cy) in clicks:
            self.assertAlmostEqual(cx, 1479, delta=5)
            self.assertAlmostEqual(cy, 319, delta=5)
        self.assertEqual([t for t, _ in clicks], [3.2, 7.9])
        task.back.assert_not_called()
        task.send_key.assert_not_called()

    def test_mail_popup_respects_esc_false_source_disappearance_and_confirm_priority(self):
        templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        popup = mail_popup_frame()
        blank = np.zeros_like(popup)

        # esc=False 时不得点击关闭叉；多轮重试耗尽总预算后报错包含总预算而非仅末次余量。
        task = self._template_task(templates, popup)
        frames = iter([(0.0, popup), (3.1, popup), (3.2, popup), (4.0, popup), (5.1, popup)])

        def next_frame():
            self.now, frame = next(frames)
            return frame

        task.next_frame = next_frame
        task.click = Mock()
        task.back = Mock()
        with self.assertRaisesRegex(WaitFailedException, r"budget 5s") as ctx:
            task.ensure_main(esc=False, time_out=5)
        self.assertIn("page_main", str(ctx.exception))
        self.assertFalse(task._logged_in)
        task.click.assert_not_called()
        task.back.assert_not_called()

        # 来源在恢复取帧前已消失时不误点。
        task2 = self._template_task(templates, blank)
        task2.ui_ensure = Mock(side_effect=PageNotFoundError())
        task2.next_frame = Mock(return_value=blank)
        task2.click = Mock()
        task2.back = Mock()
        self.assertFalse(task2._ensure_main(True))
        task2.click.assert_not_called()
        task2.back.assert_not_called()

        # 非队列模式下确认弹窗优先于关闭叉。
        notice = cv2.imread(str(ROOT / "ok_templates/screenshot_20260915_215005.png"))
        assert notice is not None
        task3 = self._template_task(templates, notice)
        task3.ui_ensure = Mock(side_effect=PageNotFoundError())
        task3.next_frame = Mock(return_value=notice)
        task3.handle_confirm = Mock(return_value=True)
        task3.find_panel_close_button = Mock()
        task3.click = Mock()
        self.assertFalse(task3._ensure_main(True))
        task3.handle_confirm.assert_called_once_with(notice)
        task3.find_panel_close_button.assert_not_called()
        task3.click.assert_not_called()
