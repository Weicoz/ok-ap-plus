import unittest
from itertools import repeat
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
import polib
from ok import Box, TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.i18n import ensure_mo_compiled
from src.data.feature_list import FeatureList
from src.data.home_buildings import HomeBuilding
from src.data.lang import SUPPORTED_LOCALES, get_lang_accessor
from src.data.page import Page, page_home, page_home_restaurant, page_main
from src.home.buildings import BuildingNavigator
from src.home.production import (
    BatchUnconfirmed,
    InsufficientMaterials,
    ProductionPanel,
    RecipeNotFoundError,
    StartedBatch,
)
from src.tasks.onetime import home_dining_task as dining
from src.tasks.onetime.home_dining_task import (
    BOBO_FULLNESS_MIN,
    HomeDiningTask,
    parse_fullness,
)

ROOT = Path(__file__).resolve().parents[1]
SCREENSHOTS = ROOT / "ok_templates"


def _imread(path: Path) -> np.ndarray:
    frame = cv2.imread(str(path))
    assert frame is not None, f"无法读取测试样本: {path}"
    return frame


def empty_slots(count):
    return [Box(726 + index * 134, 689, 60, 30, name="未放入") for index in range(count)]


def card(x, name, width=84, height=24):
    return Box(x, 897, width, height, name=name)


def task_for_test():
    executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
    executor.method.width, executor.method.height = 1920, 1080
    executor.device_manager.supported_ratio = 16 / 9
    executor.blocked_by_pause.return_value = False
    task = HomeDiningTask(executor, Mock())
    task.lang = get_lang_accessor("zh_CN")
    task.config = dict(task.default_config)
    task.tr = lambda message: message
    task.logger = Mock()
    task.click = Mock(return_value=True)
    task.sleep = Mock()
    task.ui_ensure = Mock(return_value=True)
    return task


def use_ocr_frames(task, frames):
    sequence = iter(frames)

    def next_frame():
        return next(sequence, None)

    def ocr(box=None, frame=None, **kwargs):
        if box is None or frame is None:
            return []
        if box.y < task.height * 0.75:
            return list(frame["slots"])
        return list(frame["cards"])

    def loop(time_out=10, yield_frame=True, raise_if_time_out=True):
        while True:
            frame = next(sequence, None)
            if frame is None:
                if raise_if_time_out:
                    raise TimeoutError("Loop time out.")
                return
            yield frame

    task.next_frame = Mock(side_effect=next_frame)
    task.ocr = Mock(side_effect=ocr)
    task.loop = Mock(side_effect=loop)
    # 流程单测使用轻量 dict 假帧，真实图标过滤另由真实截图回归测试验证。
    task._matches_bobo_icon = Mock(return_value=True)


class TestDiningParsing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.matchers = get_lang_accessor("zh_CN").home_dining.matchers_for_all_locales("dining_fullness")

    def test_fullness_only_accepts_one_explicit_value(self):
        cases = {
            "饱腹值+55": 55,
            "饱腹值+82+": 82,
            "奇波饱腹值+82": 82,
            "饱腹值＋55": 55,
            " 饱 腹 值 + 5 5 ": 55,
            "饱腹值+2": 2,
            "饱腹值+": None,
            "+82": None,
            "饱腹值+55饱腹值+2": None,
            "饱腹值+55饱腹值+55": None,
            "": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_fullness(text, self.matchers), expected)

    def test_bobo_threshold_matches_verified_values(self):
        self.assertEqual(BOBO_FULLNESS_MIN, 50)
        self.assertGreaterEqual(55, BOBO_FULLNESS_MIN)
        self.assertGreaterEqual(82, BOBO_FULLNESS_MIN)
        self.assertLess(2, BOBO_FULLNESS_MIN)


class TestDiningTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.restaurant_frame = _imread(SCREENSHOTS / "screenshot_20260920_123132.png")
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])

    def setUp(self):
        self.task = task_for_test()

    def test_config_defaults_and_translations(self):
        task = self.task
        ensure_mo_compiled()
        self.assertIn([HomeDiningTask.__module__, HomeDiningTask.__name__], config["onetime_tasks"])
        self.assertIs(task.default_config["自动做波波饼"], False)
        self.assertIs(task.config["自动做波波饼"], False)
        keys = (
            task.name,
            task.description,
            "自动做波波饼",
            "补餐桌前先用烹饪锅把现有金麦做成小份波波饼并收取；默认关闭。",
            "自动补餐桌",
            "未找到自动补餐桌任务",
        )
        for locale in SUPPORTED_LOCALES:
            catalog = polib.mofile(str(ROOT / "i18n" / locale / "LC_MESSAGES/ok.mo"))
            for key in keys:
                entry = catalog.find(key)
                self.assertIsNotNone(entry, (locale, key))
                self.assertTrue(entry.msgstr, (locale, key))

    def test_bobo_cards_enforces_49_50_boundary_and_ocr_threshold(self):
        task = self.task
        task._matches_bobo_icon = Mock(return_value=True)
        boxes = [
            card(362, "饱腹值+49"),
            card(506, "饱腹值+50"),
            card(650, "饱腹值+55"),
        ]
        task.ocr = Mock(return_value=boxes)
        cards = task._bobo_cards(self.restaurant_frame)
        self.assertEqual([(item.name, value) for item, value in cards], [("饱腹值+50", 50), ("饱腹值+55", 55)])
        self.assertEqual(task.ocr.call_args.kwargs["threshold"], 0.55)

    def test_bobo_cards_accept_only_safe_verified_cards(self):
        task = self.task
        task._matches_bobo_icon = Mock(return_value=True)
        boxes = [
            card(362, "饱腹值+82+"),
            card(506, "饱腹值+2", width=74, height=20),
            card(660, "饱腹值+", width=48, height=20),
            card(1600, "饱腹值+99", width=60),
            card(300, "饱腹值+55饱腹值+2", width=260),
        ]
        task.ocr = Mock(return_value=boxes)
        cards = task._bobo_cards({"slots": [], "cards": boxes})
        self.assertEqual([(item.name, value) for item, value in cards], [("饱腹值+82+", 82)])
        self.assertIsNone(task._card_click_point(card(1600, "饱腹值+99", width=60)))
        self.assertTrue(task._in_one_click_add_area(1608, 941))

    def test_real_restaurant_screenshot_rejects_non_bobo_and_accepts_bobo_cards(self):
        task = self.task
        # screenshot_20260920_123132.png 前三张为非波波饼松饼（cx=403/545/687），第 4/5 张为真实小份波波饼（cx=830/972）。
        boxes = [
            card(403 - 42, "饱腹值+59"),
            card(545 - 42, "饱腹值+57"),
            card(687 - 42, "饱腹值+55"),
            card(830 - 42, "饱腹值+55"),
            card(972 - 42, "饱腹值+82+"),
        ]
        task.ocr = Mock(return_value=boxes)
        cards = task._bobo_cards(self.restaurant_frame)
        self.assertEqual(
            [(round(item.center()[0]), value) for item, value in cards],
            [(830, 55), (972, 82)],
        )
        # 非图像假帧、通道数不足、极小帧（radius<=0）必须 fail-closed 拒绝。
        self.assertFalse(task._matches_bobo_icon({"slots": [], "cards": boxes}, boxes[3]))
        self.assertFalse(task._matches_bobo_icon(np.zeros((1080, 1920, 1), dtype=np.uint8), boxes[3]))
        self.assertFalse(task._matches_bobo_icon(np.zeros((1080, 1920, 2), dtype=np.uint8), boxes[3]))
        self.assertFalse(task._matches_bobo_icon(np.zeros((8, 8, 3), dtype=np.uint8), boxes[3]))
        # 720p / 1440p 缩放分辨率同样拒绝非波波饼并识别真实小份波波饼。
        for width, height in ((1280, 720), (2560, 1440)):
            with self.subTest(size=(width, height)):
                scaled = cv2.resize(self.restaurant_frame, (width, height), interpolation=cv2.INTER_AREA)
                task.executor.method.width, task.executor.method.height = width, height
                scale_x = width / 1920
                non_bobo_box = Box(round((403 - 42) * scale_x), round(897 * height / 1080), round(84 * scale_x), 20)
                bobo_box = Box(round((830 - 42) * scale_x), round(897 * height / 1080), round(84 * scale_x), 20)
                self.assertFalse(task._matches_bobo_icon(scaled, non_bobo_box))
                self.assertTrue(task._matches_bobo_icon(scaled, bobo_box))

    def test_one_click_add_box_covers_entire_yellow_button_on_real_screenshot(self):
        task = self.task
        roi = self.restaurant_frame[880:1050, 1550:1750]
        yellow = (roi[:, :, 2] > 180) & (roi[:, :, 1] > 150) & (roi[:, :, 0] < 110)
        ys, xs = np.where(yellow)
        self.assertGreater(len(xs), 100)
        x_min, x_max = int(1550 + xs.min()), int(1550 + xs.max())
        y_min, y_max = int(880 + ys.min()), int(880 + ys.max())
        for px, py in ((x_min, y_min), (x_max, y_min), (x_min, y_max), (x_max, y_max)):
            self.assertTrue(task._in_one_click_add_area(px, py), (px, py))

    def test_restaurant_page_gray_match_zero_false_positives_and_handles_desaturated(self):
        self.assertTrue(page_home_restaurant.check_kwargs.get("use_gray_scale"))
        Page.init_connection(page_main)
        self.assertIs(page_home_restaurant.parent, page_home)

        hits = []
        for path in sorted(SCREENSHOTS.glob("*.png")):
            image = _imread(path)
            if self.templates.find_feature(
                image, FeatureList.home_restaurant_check, threshold=0.8, use_gray_scale=True
            ):
                hits.append(path.name)
        self.assertEqual(hits, ["screenshot_20260920_123132.png"])

        dimmed = (self.restaurant_frame.astype(np.float32) * 0.55).astype(np.uint8)
        desaturated = cv2.cvtColor(cv2.cvtColor(self.restaurant_frame, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        for label, sample in (("dimmed", dimmed), ("desaturated", desaturated)):
            with self.subTest(variant=label):
                found = self.templates.find_feature(
                    sample, FeatureList.home_restaurant_check, threshold=0.8, use_gray_scale=True
                )
                self.assertTrue(found)
                self.assertGreaterEqual(found[0].confidence, 0.95)

    def test_fill_table_clicks_only_bobo_card(self):
        task = self.task
        frames = [
            {"slots": empty_slots(5), "cards": [card(362, "饱腹值+82+"), card(506, "饱腹值+2", width=74)]},
            {"slots": empty_slots(4), "cards": [card(362, "饱腹值+2", width=74)]},
            *repeat({"slots": empty_slots(4), "cards": [card(362, "饱腹值+2", width=74)]}, 2),
        ]
        use_ocr_frames(task, frames)
        placed = task.fill_table()
        self.assertEqual(placed, 1)
        task.ui_ensure.assert_called_once_with(page_home_restaurant)
        task.click.assert_called_once()
        click_x, click_y = task.click.call_args.args
        self.assertEqual(click_x, 404)
        self.assertEqual(click_y, 950)
        self.assertFalse(task._in_one_click_add_area(click_x, click_y))
        self.assertNotEqual(click_x, task.box_of_screen(0.8375, 0.8667, 0.8630, 0.9157).center()[0])
        summary = task.logger.info.call_args.args[0]
        self.assertIn("已放入 1 份小份波波饼", summary)
        self.assertIn("+82", summary)
        self.assertIn("剩余空槽 4", summary)

    def test_fill_table_adds_each_available_bobo_card_in_order(self):
        task = self.task
        frames = [
            {
                "slots": empty_slots(6),
                "cards": [
                    card(362, "饱腹值+55", width=72, height=20),
                    card(506, "饱腹值+82+"),
                    card(650, "饱腹值+2", width=74, height=20),
                ],
            },
            {
                "slots": empty_slots(5),
                "cards": [card(362, "饱腹值+82+"), card(506, "饱腹值+2", width=74, height=20)],
            },
            {"slots": empty_slots(4), "cards": [card(362, "饱腹值+2", width=74, height=20)]},
            {"slots": empty_slots(4), "cards": [card(362, "饱腹值+2", width=74, height=20)]},
            {"slots": empty_slots(4), "cards": [card(362, "饱腹值+2", width=74, height=20)]},
        ]
        use_ocr_frames(task, frames)
        placed = task.fill_table()
        self.assertEqual(placed, 2)
        self.assertEqual(task.click.call_count, 2)
        clicked = [call_args.args for call_args in task.click.call_args_list]
        self.assertEqual(clicked, [(398, 950), (404, 950)])
        for click_x, click_y in clicked:
            self.assertFalse(task._in_one_click_add_area(click_x, click_y))
        summary = task.logger.info.call_args.args[0]
        self.assertIn("已放入 2 份小份波波饼", summary)
        self.assertIn("+55、+82", summary)

    def test_no_bobo_cards_means_zero_clicks_even_with_basic_food_and_add_all(self):
        task = self.task
        frame = {
            "slots": empty_slots(6),
            "cards": [
                card(506, "饱腹值+2", width=74, height=20),
                card(650, "饱腹值+2", width=74, height=20),
                card(1600, "饱腹值+99", width=60),
            ],
        }
        use_ocr_frames(task, [frame, frame, frame, frame])
        placed = task.fill_table()
        self.assertEqual(placed, 0)
        task.click.assert_not_called()
        self.assertIn("已放入 0 份小份波波饼", task.logger.info.call_args.args[0])

    def test_all_six_slots_filled_means_zero_clicks(self):
        task = self.task
        frame = {
            "slots": [Box(612, 611, 40, 22, name="+55")],
            "cards": [card(362, "饱腹值+82+")],
        }
        use_ocr_frames(task, [frame, frame, frame])
        placed = task.fill_table()
        self.assertEqual(placed, 0)
        task.click.assert_not_called()

    def test_unconfirmed_click_stops_without_repeating(self):
        task = self.task
        frame = {"slots": empty_slots(5), "cards": [card(362, "饱腹值+82+")]}
        use_ocr_frames(task, [frame])
        placed = task.fill_table()
        self.assertEqual(placed, 0)
        task.click.assert_called_once()
        self.assertIn("已放入 0 份小份波波饼", task.logger.info.call_args.args[0])

    def test_cancelled_navigation_stops_without_clicking(self):
        task = self.task
        task.ui_ensure = Mock(return_value=False)
        task.next_frame = Mock(return_value=None)
        self.assertEqual(task.fill_table(), 0)
        task.next_frame.assert_not_called()
        task.click.assert_not_called()


class TestDiningAutoCook(unittest.TestCase):
    def setUp(self):
        self.task = task_for_test()

    def test_pot_max_box_and_collect_all_box_are_calibrated(self):
        max_cx, max_cy = self.task.box_of_screen(*dining._POT_MAX_BOX).center()
        # 经 home_recipes_cooking_pot_all_recipes_3.png 核验，MAX 圆形位于 x=[1643..1678], y=[795..835]。
        self.assertTrue(1643 <= max_cx <= 1678, max_cx)
        self.assertTrue(795 <= max_cy <= 835, max_cy)

        chest_cx, chest_cy = self.task.box_of_screen(*dining._COLLECT_ALL_BOX).center()
        # 经 home_buildings_idle.png 核验，一键收取宝箱位于 x=[40..159], y=[794..976]。
        self.assertTrue(40 <= chest_cx <= 159, chest_cx)
        self.assertTrue(794 <= chest_cy <= 976, chest_cy)

    def test_run_without_auto_cook_only_fills_table_and_returns_to_main(self):
        task = self.task
        events = []
        task.make_bobo = Mock()
        task.fill_table = Mock(side_effect=lambda: events.append("fill") or 1)
        task.ui_ensure = Mock(side_effect=lambda page: events.append(page) or True)
        task.run()
        task.make_bobo.assert_not_called()
        task.fill_table.assert_called_once_with()
        task.ui_ensure.assert_called_once_with(page_main)
        self.assertEqual(events, ["fill", page_main])

    def test_run_with_auto_cook_makes_food_before_filling(self):
        task = self.task
        task.config["自动做波波饼"] = True
        events = []
        task.make_bobo = Mock(side_effect=lambda: events.append("make") or 2)
        task.fill_table = Mock(side_effect=lambda: events.append("fill") or 1)
        task.ui_ensure = Mock(return_value=True)
        task.run()
        self.assertEqual(events, ["make", "fill"])
        task.ui_ensure.assert_called_once_with(page_main)

    def test_auto_cook_failure_still_fills_table(self):
        task = self.task
        task.config["自动做波波饼"] = True
        task.make_bobo = Mock(side_effect=RuntimeError("cook failed"))
        task.fill_table = Mock(return_value=0)
        task.ui_ensure = Mock(return_value=True)
        task.run()
        task.fill_table.assert_called_once_with()
        self.assertIn("自动做波波饼失败", task.logger.warning.call_args.args[0])

    def test_auto_cook_task_disabled_propagates(self):
        task = self.task
        task.config["自动做波波饼"] = True
        task.make_bobo = Mock(side_effect=TaskDisabledException())
        task.fill_table = Mock()
        with self.assertRaises(TaskDisabledException):
            task.run()
        task.fill_table.assert_not_called()

    def test_auto_cook_building_exit_failure_stops_without_filling_table(self):
        task = self.task
        task.config["自动做波波饼"] = True
        task.make_bobo = Mock(side_effect=dining._BuildingExitFailed("未能退出建筑管理列表"))
        task.fill_table = Mock()
        task.ui_ensure = Mock()
        with self.assertRaises(dining._BuildingExitFailed):
            task.run()
        task.fill_table.assert_not_called()
        task.ui_ensure.assert_not_called()
        self.assertIn("未能退出建筑界面", task.logger.error.call_args.args[0])

    def test_make_bobo_starts_batch_waits_completion_and_collects_with_popup_cleanup(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = False
        started = StartedBatch(slot=1, quantity=42, started=10.0)
        panel.start_batch.return_value = started
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 3))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")
        task._read_max_quantity = Mock(return_value=42)
        task._wait_batch_complete = Mock(return_value=True)
        task._collect_from_building_list = Mock(return_value=True)

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            quantity = task.make_bobo()

        self.assertEqual(quantity, 42)
        nav.ensure_list.assert_called_once_with()
        panel.start_batch.assert_called_once_with(dining._BOBO_RECIPE, 42, expected_free=3)
        task._wait_batch_complete.assert_called_once_with(panel, started, dining._BOBO_RECIPE)
        nav.close.assert_called_once_with()
        task._collect_from_building_list.assert_called_once_with(nav)
        nav.leave_list.assert_called_once_with()

    def test_make_bobo_red_ingredient_aborts_without_starting(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = True
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 2))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            self.assertEqual(task.make_bobo(), 0)

        panel.start_batch.assert_not_called()
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        self.assertIn("原料不足", task.logger.warning.call_args.args[0])

    def test_make_bobo_unreadable_quantity_does_not_start(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = False
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 2))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")
        task._read_max_quantity = Mock(return_value=None)

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            self.assertEqual(task.make_bobo(), 0)

        panel.start_batch.assert_not_called()
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()

    def test_make_bobo_skips_missing_recipe(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 2))
        task._select_bobo_recipe = Mock(return_value=None)

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            self.assertEqual(task.make_bobo(), 0)

        panel.start_batch.assert_not_called()
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        self.assertIn("未选中", task.logger.warning.call_args.args[0])

    def test_make_bobo_batch_unconfirmed_is_fail_closed(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = False
        panel.start_batch.side_effect = BatchUnconfirmed("slot 1 unconfirmed")
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 4))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")
        task._read_max_quantity = Mock(return_value=10)
        task._wait_batch_complete = Mock()
        task._collect_from_building_list = Mock()

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            self.assertEqual(task.make_bobo(), 0)

        task._wait_batch_complete.assert_not_called()
        task._collect_from_building_list.assert_not_called()
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        self.assertIn("开工未确认", task.logger.warning.call_args.args[0])

    def test_make_bobo_insufficient_materials_on_start_is_fail_closed(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = False
        panel.start_batch.side_effect = InsufficientMaterials("red count")
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 4))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")
        task._read_max_quantity = Mock(return_value=10)

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            self.assertEqual(task.make_bobo(), 0)

        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        self.assertIn("原料不足", task.logger.warning.call_args.args[0])

    def test_make_bobo_wait_timeout_skips_collect(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = False
        panel.start_batch.return_value = StartedBatch(slot=0, quantity=5, started=1.0)
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 4))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")
        task._read_max_quantity = Mock(return_value=5)
        task._wait_batch_complete = Mock(return_value=False)
        task._collect_from_building_list = Mock()

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            self.assertEqual(task.make_bobo(), 0)

        task._collect_from_building_list.assert_not_called()
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        self.assertIn("完工超时", task.logger.warning.call_args.args[0])

    def test_make_bobo_task_disabled_propagates_without_cleanup(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = False
        panel.start_batch.side_effect = TaskDisabledException()
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 2))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")
        task._read_max_quantity = Mock(return_value=8)

        with (
            patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav),
            self.assertRaises(TaskDisabledException),
        ):
            task.make_bobo()

        nav.close.assert_not_called()
        nav.leave_list.assert_not_called()

    def test_make_bobo_unexpected_error_still_exits_building_ui_before_reraising(self):
        task = self.task
        nav = Mock()
        panel = Mock()
        panel.has_red_ingredient_count.return_value = False
        panel.start_batch.side_effect = RuntimeError("unexpected boom")
        task._open_available_cooking_panel = Mock(return_value=(panel, "detail", 2))
        task._select_bobo_recipe = Mock(return_value="recipe_frame")
        task._read_max_quantity = Mock(return_value=8)

        with (
            patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav),
            self.assertRaisesRegex(RuntimeError, "unexpected boom"),
        ):
            task.make_bobo()

        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()

    def test_make_bobo_open_panel_midway_failure_still_attempts_detail_and_list_cleanup(self):
        task = self.task
        nav = Mock()
        task._open_available_cooking_panel = Mock(side_effect=WaitFailedException("open failed"))

        with patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav):
            self.assertEqual(task.make_bobo(), 0)

        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()

    def test_read_max_quantity_cases_and_recheck_on_one(self):
        max_center = self.task.box_of_screen(*dining._POT_MAX_BOX).center()

        # 1. 红字缺料返回 0
        task = task_for_test()
        panel = Mock()
        panel.on_recipe.return_value = True
        panel.has_red_ingredient_count.return_value = True
        task.loop = Mock(return_value=["f1"])
        self.assertEqual(task._read_max_quantity(panel, dining._BOBO_RECIPE), 0)
        task.click.assert_called_once()
        self.assertEqual(task.click.call_args.args[0].center(), max_center)
        self.assertEqual(task.click.call_args.kwargs["after_sleep"], 0.35)

        # 2. 首击延迟仍显示默认 1，补点 MAX 后读到真实数量 42
        task = task_for_test()
        panel = Mock()
        panel.on_recipe.return_value = True
        panel.has_red_ingredient_count.return_value = False
        panel._quantity.side_effect = [1, 1, 42, 42]
        task.loop = Mock(return_value=["f1", "f2", "f3", "f4"])
        self.assertEqual(task._read_max_quantity(panel, dining._BOBO_RECIPE), 42)
        self.assertEqual(task.click.call_count, 2)
        self.assertTrue(all(c.kwargs["after_sleep"] == 0.35 for c in task.click.call_args_list))

        # 3. 真实仅能做 1 个，复核后仍为 1
        task = task_for_test()
        panel = Mock()
        panel.on_recipe.return_value = True
        panel.has_red_ingredient_count.return_value = False
        panel._quantity.side_effect = [1, 1, 1, 1]
        task.loop = Mock(return_value=["f1", "f2", "f3", "f4"])
        self.assertEqual(task._read_max_quantity(panel, dining._BOBO_RECIPE), 1)
        self.assertEqual(task.click.call_count, 2)

        # 4. 不可读超时返回 None
        task = task_for_test()
        panel = Mock()
        panel.on_recipe.return_value = True
        panel.has_red_ingredient_count.return_value = False
        panel._quantity.return_value = None
        task.loop = Mock(return_value=["f1", "f2"])
        self.assertIsNone(task._read_max_quantity(panel, dining._BOBO_RECIPE))

    def test_read_max_quantity_works_with_real_production_panel(self):
        task = task_for_test()
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        nav = BuildingNavigator(task)
        panel = ProductionPanel(nav, HomeBuilding.COOKING_POT)
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        task.ocr = Mock(return_value=[Box(1450, 820, 40, 24, name="42")])
        task.loop = Mock(return_value=[frame, frame])

        self.assertEqual(task._read_max_quantity(panel, dining._BOBO_RECIPE), 42)
        self.assertEqual(task.click.call_count, 1)
        self.assertEqual(task.click.call_args.kwargs["after_sleep"], 0.35)

    def test_open_available_cooking_panel_skips_full_queue_and_uses_next_building(self):
        task = self.task
        nav = Mock(MAX_SCROLLS=2)
        nav.scroll.return_value = False
        nav.list_frame.side_effect = ["page0", "page1"]
        pot_box = Box(260, 596, 84, 73)
        shop_box = Box(600, 596, 84, 73)
        nav.cards.side_effect = [
            {(0, 0): pot_box},
            {},
            {},
            {(1, 0): shop_box},
        ]
        full_panel = Mock()
        full_panel.read_queue.return_value = ("pot_detail", 0)
        free_panel = Mock()
        free_panel.read_queue.return_value = ("shop_detail", 2)

        with patch("src.tasks.onetime.home_dining_task.ProductionPanel", side_effect=[full_panel, free_panel]):
            opened = task._open_available_cooking_panel(nav, (HomeBuilding.COOKING_POT, HomeBuilding.COOKING_SHOP))

        self.assertEqual(opened, (free_panel, "shop_detail", 2))
        nav.close.assert_called_once_with()
        self.assertEqual(nav.open.call_count, 2)

    def test_select_bobo_recipe_handles_read_failure(self):
        task = self.task
        panel = Mock()
        panel.open_recipe.side_effect = RecipeNotFoundError("missing")
        self.assertIsNone(task._select_bobo_recipe(panel, "detail", dining._BOBO_RECIPE))

    def test_wait_batch_complete_uses_recipe_seconds_and_checks_collect_badge(self):
        task = self.task
        panel = Mock()
        panel.on_building.return_value = True
        task._slot_quantity = Mock(return_value=42)
        task.find_one = Mock(side_effect=[None, Box(420, 620, 30, 30)])
        task.loop = Mock(return_value=["frame1", "frame2"])
        started = StartedBatch(slot=1, quantity=42, started=0.0)

        self.assertTrue(task._wait_batch_complete(panel, started, dining._BOBO_RECIPE))
        task._slot_quantity.assert_called_once_with(panel, "frame2", 1)
        self.assertEqual(dining._BOBO_RECIPE.seconds, 10)
        task.loop.assert_called_once_with(42 * 10 + dining._QUEUE_WAIT_BUFFER_SECONDS, raise_if_time_out=False)

    def test_wait_batch_complete_requires_matching_slot_quantity(self):
        task = self.task
        panel = Mock()
        panel.on_building.return_value = True
        task._slot_quantity = Mock(return_value=None)
        task.find_one = Mock(return_value=Box(420, 620, 30, 30))
        task.loop = Mock(return_value=["frame1"])
        started = StartedBatch(slot=0, quantity=5, started=0.0)

        self.assertFalse(task._wait_batch_complete(panel, started, dining._BOBO_RECIPE))

    def test_collect_from_building_list_dismisses_harvest_and_levelup_popups(self):
        task = self.task
        nav = Mock()
        close_box = Box(900, 800, 40, 40, name=FeatureList.home_claim_cross)
        frames = ["list_start", "harvest_popup", "levelup_popup", "list_after_1", "list_after_2"]
        times = iter([0.0, 2.0, 2.9])
        task.active_time = Mock(side_effect=lambda: next(times))
        task.is_loading_screen = Mock(return_value=False)
        task.loop = Mock(return_value=frames)
        nav.list_ready.side_effect = lambda f: f.startswith("list_")
        task.find_one = Mock(side_effect=lambda feat, frame=None, **kw: close_box if frame == "harvest_popup" else None)

        with patch(
            "src.tasks.onetime.home_dining_task.find_levelup_popup",
            side_effect=lambda t, f: Box(1, 1, 1, 1) if f == "levelup_popup" else None,
        ):
            self.assertTrue(task._collect_from_building_list(nav))

        clicked_centers = [call_args.args[0].center() for call_args in task.click.call_args_list]
        self.assertEqual(
            clicked_centers,
            [
                task.box_of_screen(*dining._COLLECT_ALL_BOX).center(),
                close_box.center(),
                task.safe_box.center(),
            ],
        )

    def test_collect_from_building_list_raises_when_popup_never_clears(self):
        task = self.task
        nav = Mock()
        nav.list_ready.return_value = False
        task.is_loading_screen = Mock(return_value=False)
        task.loop = Mock(return_value=["stuck_popup"])
        task.find_one = Mock(return_value=None)

        with (
            patch("src.tasks.onetime.home_dining_task.find_levelup_popup", return_value=None),
            self.assertRaises(WaitFailedException),
        ):
            task._collect_from_building_list(nav)


if __name__ == "__main__":
    unittest.main()
