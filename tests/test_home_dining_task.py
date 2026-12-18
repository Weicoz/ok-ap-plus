import unittest
from itertools import repeat
from pathlib import Path
from unittest.mock import Mock, patch

import polib
from ok import Box, TaskDisabledException

from src.config import config
from src.data.home_buildings import HomeBuilding
from src.data.lang import SUPPORTED_LOCALES, get_lang_accessor
from src.data.page import Page, page_home, page_home_restaurant, page_main
from src.tasks.onetime import home_dining_task as dining
from src.tasks.onetime.home_dining_task import (
    BOBO_FULLNESS_MIN,
    HomeDiningTask,
    parse_fullness,
    parse_ingredient_owned,
    parse_quantity,
)

ROOT = Path(__file__).resolve().parents[1]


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

    def test_quantity_and_ingredient_parsing(self):
        self.assertEqual(parse_quantity("42"), 42)
        self.assertEqual(parse_quantity("０"), 0)
        for invalid in ("", "1/2", "1,234", "12345", "MAX"):
            self.assertIsNone(parse_quantity(invalid))
        self.assertEqual(parse_ingredient_owned("171/168"), 171)
        self.assertEqual(parse_ingredient_owned("3／168"), 3)
        for invalid in ("", "171", "abc/d", "171/168/1"):
            self.assertIsNone(parse_ingredient_owned(invalid))

    def test_bobo_threshold_matches_verified_values(self):
        self.assertEqual(BOBO_FULLNESS_MIN, 50)
        self.assertGreaterEqual(55, BOBO_FULLNESS_MIN)
        self.assertGreaterEqual(82, BOBO_FULLNESS_MIN)
        self.assertLess(2, BOBO_FULLNESS_MIN)


class TestDiningTable(unittest.TestCase):
    def setUp(self):
        self.task = task_for_test()

    def test_config_defaults_and_translations(self):
        task = self.task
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

    def test_bobo_cards_accept_only_safe_verified_cards(self):
        task = self.task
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

    def test_restaurant_page_connects_to_home(self):
        Page.init_connection(page_main)
        self.assertIs(page_home_restaurant.parent, page_home)


class TestDiningAutoCook(unittest.TestCase):
    def setUp(self):
        self.task = task_for_test()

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

    def test_make_bobo_clicks_max_start_and_collects_after_waiting(self):
        task = self.task
        task._open_cooking_building = Mock(return_value=HomeBuilding.COOKING_POT)
        task._select_bobo_recipe = Mock(return_value=True)
        task._read_quantity = Mock(return_value=(42, "frame"))
        task._read_ingredient_owned = Mock(return_value=171)
        task._wait_started = Mock(return_value=True)
        task.loop = Mock(return_value=[])
        nav = Mock()
        with (
            patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav),
            patch("src.tasks.onetime.home_dining_task.ProductionPanel"),
        ):
            quantity = task.make_bobo()
        self.assertEqual(quantity, 42)
        centers = [click_args.args[0].center() for click_args in task.click.call_args_list]
        self.assertEqual(
            centers,
            [
                task.box_of_screen(*dining._POT_MAX_BOX).center(),
                task.box_of_screen(*dining._POT_START_BOX).center(),
                task.box_of_screen(*dining._COLLECT_ALL_BOX).center(),
            ],
        )
        nav.ensure_list.assert_called_once_with()
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        task.loop.assert_called_once_with(
            42 * dining._BOBO_SECONDS_PER_ITEM + 2, yield_frame=False, raise_if_time_out=False
        )
        task._wait_started.assert_called_once_with(171)

    def test_make_bobo_does_not_start_when_quantity_is_unreadable(self):
        task = self.task
        task._open_cooking_building = Mock(return_value=HomeBuilding.COOKING_POT)
        task._select_bobo_recipe = Mock(return_value=True)
        task._read_quantity = Mock(return_value=(None, "frame"))
        nav = Mock()
        with (
            patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav),
            patch("src.tasks.onetime.home_dining_task.ProductionPanel"),
        ):
            self.assertEqual(task.make_bobo(), 0)
        clicked = [click_args.args[0].center() for click_args in task.click.call_args_list]
        self.assertEqual(clicked, [task.box_of_screen(*dining._POT_MAX_BOX).center()])
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()

    def test_make_bobo_skips_missing_recipe(self):
        task = self.task
        task._open_cooking_building = Mock(return_value=HomeBuilding.COOKING_POT)
        task._select_bobo_recipe = Mock(return_value=False)
        nav = Mock()
        with (
            patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav),
            patch("src.tasks.onetime.home_dining_task.ProductionPanel"),
        ):
            self.assertEqual(task.make_bobo(), 0)
        task.click.assert_not_called()
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        self.assertIn("未选中", task.logger.warning.call_args.args[0])

    def test_make_bobo_stops_when_start_not_confirmed(self):
        task = self.task
        task._open_cooking_building = Mock(return_value=HomeBuilding.COOKING_POT)
        task._select_bobo_recipe = Mock(return_value=True)
        task._read_quantity = Mock(return_value=(10, "frame"))
        task._read_ingredient_owned = Mock(return_value=40)
        task._wait_started = Mock(return_value=False)
        nav = Mock()
        with (
            patch("src.tasks.onetime.home_dining_task.BuildingNavigator", return_value=nav),
            patch("src.tasks.onetime.home_dining_task.ProductionPanel"),
        ):
            self.assertEqual(task.make_bobo(), 0)
        clicked = [click_args.args[0].center() for click_args in task.click.call_args_list]
        self.assertEqual(
            clicked,
            [
                task.box_of_screen(*dining._POT_MAX_BOX).center(),
                task.box_of_screen(*dining._POT_START_BOX).center(),
            ],
        )
        nav.close.assert_called_once_with()
        nav.leave_list.assert_called_once_with()
        self.assertIn("未确认金麦扣减", task.logger.warning.call_args.args[0])

    def test_open_cooking_building_falls_back_from_pot_to_cooking_shop(self):
        task = self.task
        nav = Mock(MAX_SCROLLS=2)
        nav.scroll.return_value = False
        nav.list_frame.side_effect = ["page0", "page1"]
        shop_box = Box(260, 596, 84, 73)
        nav.cards.side_effect = [
            {},
            {},
            {},
            {(1, 0): shop_box},
        ]
        opened = task._open_cooking_building(nav, (HomeBuilding.COOKING_POT, HomeBuilding.COOKING_SHOP))
        self.assertIs(opened, HomeBuilding.COOKING_SHOP)
        nav.open.assert_called_once_with(HomeBuilding.COOKING_SHOP, shop_box)

    def test_select_bobo_recipe_handles_read_failure(self):
        from src.home.production import RecipeNotFoundError

        task = self.task
        panel = Mock()
        panel.next_frame.return_value = "frame"
        panel.open_recipe.side_effect = RecipeNotFoundError("missing")
        self.assertFalse(task._select_bobo_recipe(panel, dining.HOME_RECIPES[dining._BOBO_RECIPE_KEY]))


if __name__ == "__main__":
    unittest.main()
