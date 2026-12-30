import unittest
from unittest.mock import Mock

import cv2
import numpy as np

from src.config import config
from src.image import pami_post as ui
from src.tasks.onetime.pami_post_task import PamiPostTask


def _blank(color=(0, 0, 0)):
    frame = np.empty((1080, 1920, 3), np.uint8)
    frame[:] = color
    return frame


def _draw_back_button(frame):
    frame[988:1022, 945:975] = (207, 189, 132)


def _draw_badge(frame, cx, cy):
    """绘制红菱形 + 白色感叹号，满足 _badges 的尺寸、颜色与白点阈值。"""
    pts = np.array([[cx, cy - 8], [cx + 8, cy], [cx, cy + 8], [cx - 8, cy]], np.int32)
    cv2.fillConvexPoly(frame, pts, (110, 110, 240))
    frame[cy - 3 : cy + 3, cx - 1 : cx + 2] = (240, 240, 240)


def _build_more_frame(xs, badge_center=None):
    frame = _blank((35, 35, 35))
    _draw_back_button(frame)
    for x in xs:
        frame[576:598, x - 9 : x + 9] = (245, 245, 245)
    if badge_center is not None:
        _draw_badge(frame, *badge_center)
    return frame


class PamiPostMoreUiTests(unittest.TestCase):
    def setUp(self):
        self.task = PamiPostTask(Mock(config=config), Mock())
        self.task.is_loading_screen = Mock(return_value=False)
        self.task._ui_page_appear_in_frame = Mock(return_value=False)

    def test_four_icon_layout_with_and_without_badge(self):
        with_badge = _build_more_frame(ui.MORE_ICON_XS_4, badge_center=(888, 562))
        without_badge = _build_more_frame(ui.MORE_ICON_XS_4)

        for scale in (1, 1.5, 2):
            with self.subTest(scale=scale):
                scaled_badge = cv2.resize(with_badge, None, fx=scale, fy=scale)
                scaled_clean = cv2.resize(without_badge, None, fx=scale, fy=scale)
                self.assertTrue(ui.more_visible(scaled_badge))
                self.assertTrue(ui.post_badge(scaled_badge))
                self.assertEqual(ui.post_button_center(scaled_badge), (860, 587))
                self.assertEqual(self.task._next_action(scaled_badge), ("post", (860, 587)))

                self.assertTrue(ui.more_visible(scaled_clean))
                self.assertFalse(ui.post_badge(scaled_clean))
                self.assertEqual(ui.post_button_center(scaled_clean), (860, 587))
                self.assertEqual(self.task._next_action(scaled_clean), ("no_post", None))

    def test_legacy_three_icon_layout_compatible(self):
        with_badge = _build_more_frame(ui.MORE_ICON_XS_3, badge_center=(791, 562))
        without_badge = _build_more_frame(ui.MORE_ICON_XS_3)

        self.assertTrue(ui.more_visible(with_badge))
        self.assertTrue(ui.post_badge(with_badge))
        self.assertEqual(ui.post_button_center(with_badge), (763, 587))
        self.assertEqual(self.task._next_action(with_badge), ("post", (763, 587)))

        self.assertTrue(ui.more_visible(without_badge))
        self.assertFalse(ui.post_badge(without_badge))
        self.assertEqual(self.task._next_action(without_badge), ("no_post", None))

    def test_badge_on_other_icon_does_not_trigger_post_badge(self):
        # 红点位于云游戏或心愿清单右上角，不应误判为帕米邮局红点。
        for x in (664 + 28, 1056 + 28, 1252 + 28):
            with self.subTest(badge_x=x):
                frame = _build_more_frame(ui.MORE_ICON_XS_4, badge_center=(x, 562))
                self.assertTrue(ui.more_visible(frame))
                self.assertFalse(ui.post_badge(frame))
                self.assertEqual(self.task._next_action(frame), ("no_post", None))

    def test_negative_frames_return_false(self):
        rng = np.random.default_rng(42)
        noise = rng.integers(0, 256, size=(1080, 1920, 3), dtype=np.uint8)

        # 模拟主菜单（有返回键色块与角落红点，但无更多子菜单图标）
        menu_like = _blank((40, 40, 40))
        _draw_back_button(menu_like)
        _draw_badge(menu_like, 988, 992)

        # 模拟收件箱（左上角有内容与红点，但无底部青色返回键）
        inbox_like = _blank((210, 210, 210))
        _draw_badge(inbox_like, 888, 562)
        _draw_badge(inbox_like, 791, 562)

        # 模拟信纸（大面积亮白）
        letter_like = _blank((246, 246, 246))

        # 模拟纯蓝/青底（满足返回键颜色但无图标）
        cyan_like = _blank((207, 189, 132))

        for name, frame in (
            ("black", _blank((0, 0, 0))),
            ("white", _blank((255, 255, 255))),
            ("cyan", cyan_like),
            ("noise", noise),
            ("menu_like", menu_like),
            ("inbox_like", inbox_like),
            ("letter_like", letter_like),
        ):
            with self.subTest(frame=name):
                self.assertFalse(ui.more_visible(frame))
                self.assertFalse(ui.post_badge(frame))
                self.assertIsNone(ui.post_button_center(frame))

    def test_missing_back_button_rejects_icons_and_badge(self):
        frame = _build_more_frame(ui.MORE_ICON_XS_4, badge_center=(888, 562))
        frame[980:1025, 934:986] = 0
        self.assertFalse(ui.more_visible(frame))
        self.assertFalse(ui.post_badge(frame))
        self.assertIsNone(ui.post_button_center(frame))
