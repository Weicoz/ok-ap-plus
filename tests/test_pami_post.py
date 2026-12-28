import unittest
from pathlib import Path
from unittest.mock import Mock, call

import cv2
import numpy as np

from src.config import config
from src.data.page import page_main, page_menu
from src.image import pami_post as ui
from src.tasks.onetime.pami_post_task import PamiPostTask


def frame():
    return np.zeros((1080, 1920, 3), np.uint8)


def sample(image, name, x, y):
    crop = cv2.imread(str(Path(__file__).parent / "fixtures" / "pami_post" / f"{name}.webp"))
    assert crop is not None, name
    h, w = crop.shape[:2]
    image[y : y + h, x : x + w] = crop
    return image


def overview(tabs):
    image = sample(frame(), tabs, 60, 320)
    image[26:64, 1855:1864] = 255
    return image


def letter(name):
    image = sample(frame(), name, 710, 656)
    image[25:56, 55:66] = 255
    image[25:48, 1850:1860] = 255
    image[221:656, 600:1750] = 246
    image[656:924, 1360:1750] = 220
    return image


class PamiPostTests(unittest.TestCase):
    def setUp(self):
        self.task = PamiPostTask(Mock(config=config), Mock())
        self.click = Mock()
        self.send_key = Mock()
        self.task.click = self.click
        self.task.send_key = self.send_key
        self.task.is_loading_screen = Mock(return_value=False)
        self.task._ui_page_appear_in_frame = Mock(return_value=False)

    def replay(self, *timed_frames):
        now = 0.0

        def loop(time_out):
            nonlocal now
            for timestamp, image in timed_frames:
                now = timestamp
                yield image
            self.fail("Task did not finish on the verified final frame")

        self.task.active_time = lambda: now
        self.task.loop = Mock(side_effect=loop)
        self.task.run()

    def test_entry_gates(self):
        self.assertIn(["src.tasks.onetime.pami_post_task", "PamiPostTask"], config["onetime_tasks"])
        menu = sample(frame(), "more", 950, 960)
        more = sample(frame(), "post", 735, 515)
        for x in (960, 1155):
            more[572:590, x - 10 : x + 10] = 255
        more[991:1011, 950:970] = (230, 210, 100)
        clean_menu = frame()
        clean_more = more.copy()
        clean_more[530:580, 768:815] = 0
        main = frame()
        self.task._ui_page_appear_in_frame = Mock(
            side_effect=lambda page, f: (
                (page is page_menu and (f is menu or f is clean_menu)) or (page is page_main and f is main)
            )
        )
        self.replay((0, clean_menu), (0.3, clean_menu))
        self.click.assert_not_called()
        self.send_key.assert_not_called()
        self.replay((0, main), (0.5, menu), (1, clean_more), (1.3, clean_more))
        self.send_key.assert_called_once_with("esc")
        self.click.assert_called_once_with(960, 1021)
        self.assertEqual(self.task._next_action(more), ("post", (763, 587)))

    def test_tab_on_orange_fence_and_moving_envelopes(self):
        # 实机木栏的红色分量与旅途页签相连，不能把整片背景当作一个红点。
        wood = overview("tabs_wood")
        clear = overview("tabs_clear")
        cards = sample(clear.copy(), "envelopes", 540, 759)
        for scale in (1, 1.5, 2):
            with self.subTest(scale=scale):
                self.assertEqual(
                    self.task._next_action(cv2.resize(wood, None, fx=scale, fy=scale)), ("tab", (115, 601))
                )
                self.assertEqual(self.task._next_action(cv2.resize(clear, None, fx=scale, fy=scale)), ("clear", None))
                x, y = ui.first_envelope(cv2.resize(cards, None, fx=scale, fy=scale))
                self.assertAlmostEqual(x, 605, delta=2)
                self.assertAlmostEqual(y, 799, delta=2)
        cards[759:845, 540:660] = 0
        self.assertAlmostEqual(ui.first_envelope(cards)[0], 776, delta=2)

    def test_reply_positions_and_new_topic(self):
        for name, y in (("one", 820), ("two", 782), ("three", 747)):
            with self.subTest(name=name):
                detail = sample(letter(name), "topic", 360, 303)
                kind, point = self.task._next_action(detail)
                self.assertEqual(kind, "reply")
                self.assertAlmostEqual(point[1], y, delta=2)
        done = letter("end")
        self.assertEqual(self.task._next_action(done), ("back", None))
        sample(done, "topic", 360, 303)
        self.assertEqual(self.task._next_action(done)[0], "topic")

    def test_dropped_inputs_delayed_topic_and_unknown_frames(self):
        tab = overview("tabs_wood")
        clear = overview("tabs_clear")
        card = sample(clear.copy(), "envelopes", 540, 759)
        reply = letter("two")
        done = letter("end")
        topic = sample(done.copy(), "topic", 360, 303)
        self.click.return_value = False
        self.replay(
            (0, tab),
            (0.1, tab),
            (0.4, tab),
            (0.8, tab),
            (1.2, None),
            (1.6, frame()),
            (2, card),
            (2.2, reply),
            (2.3, reply),
            (2.4, done),
            (2.55, topic),
            (2.65, reply),
            (2.8, done),
            (3.1, done),
            (3.3, clear),
            (3.5, None),
            (3.6, clear),
            (3.9, clear),
        )
        self.assertEqual(self.click.call_args_list[:3], [call(115, 601)] * 3)
        x, y = self.click.call_args_list[3].args
        self.assertTrue(530 < x < 599 and 780 < y < 848)
        self.assertEqual([c.args[0] for c in self.click.call_args_list[4:]], [1180, 180, 1180])
        self.send_key.assert_called_once_with("esc")

    def test_unknown_or_pending_does_not_finish(self):
        pending = overview("tabs_clear")
        pending[562:611, 145:194] = overview("tabs_wood")[562:611, 145:194]
        self.assertEqual(ui.selected_tab(pending), 601)
        self.assertIsNone(self.task._next_action(pending))
        with self.assertRaises(TimeoutError):
            self.replay((0, pending), (2, None), (3, frame()), (13, pending))
        self.click.assert_not_called()
        self.send_key.assert_not_called()

    def test_bright_background_is_not_a_mail_tab(self):
        other = overview("tabs_clear")
        other[350:410, 62:116] = 155
        self.assertIsNone(self.task._next_action(other))
