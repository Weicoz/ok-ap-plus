"""奇波管理「奇波进化」模式回归测试。

覆盖：数字牌遍历 + 详情进化图标判定（取代已弃用的网格红点检测，因红点会漏扫
且火系奇波红色会误检）、动画检测（颜色无关）、确认弹窗 OCR、二次确认、逐屏
点「点击继续/点击结束」、翻页停止，以及工作模式分发。
红点检测函数保留仅为历史参考，主流程已不再使用。
"""

import json
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from ok import Box

from src.tasks.onetime.kibo_hut_lock_task import (
    EVOLVE_CONFIRM_KEY,
    EVOLVE_ENABLE_KEY,
    EVOLVE_MATERIAL_KEY,
    MODE_ATTR,
    MODE_CLEAN,
    MODE_EVOLVE,
    WORK_MODE_KEY,
    WORK_MODES,
    HutSlot,
    KiboHutLockTask,
    detect_evolve_dots,
    evolution_animation_active,
    evolve_icon_available,
)


def _task() -> KiboHutLockTask:
    return KiboHutLockTask(mock.MagicMock(), mock.MagicMock())


def _red_dot_frame(centers, width=800, height=450):
    """构造含若干红色可进化圆点的合成帧(浅色草地 + 高饱和红圆)。"""
    img = np.full((height, width, 3), (180, 200, 190), dtype=np.uint8)  # BGR 浅草地
    # 高饱和红：BGR(0,0,220) -> H≈0 S≈255 V≈220。半径5 => 面积约78（实机70-110）。
    for cx, cy in centers:
        cv2_circle(img, (int(cx), int(cy)), 5, (0, 0, 220), -1)
    return img


def cv2_circle(img, center, radius, color, thickness):
    import cv2

    cv2.circle(img, center, radius, color, thickness)


def _evo_icon_frame(available: bool):
    """构造含进化图标的合成帧。可进化=青+黄闪电；不可进化=灰白火焰。"""
    img = np.full((450, 800, 3), (200, 210, 205), dtype=np.uint8)
    # 图标区基准 (497,50,528,86)，中心 (512,68)
    if available:
        # 青色 H≈90 -> BGR(220,200,40)? 用 HSV 反推：青 H90 S200 V220 -> BGR 约(40,220,180)
        img[58:78, 502:512] = (180, 220, 40)  # 青色块(BGR) -> H约90
        img[58:78, 514:522] = (40, 200, 230)  # 黄色块(BGR) -> H约25
    else:
        img[58:78, 502:522] = (235, 235, 235)  # 灰白火焰，无青黄
    return img


def _evo_icon_final_stage_frame():
    """最终阶段图标：棕圆底色会产生黄色像素，但完全没有青色闪电。

    这是实机误判的根因：旧逻辑用「青+黄合计 > 25」，最终阶段图标仅靠
    棕底就能贡献 30+ 黄色像素，从而被误判为可进化并点出「已成长到最终阶段」。
    """
    img = np.full((450, 800, 3), (200, 210, 205), dtype=np.uint8)
    # HSV(25,200,200) 的棕色，32 像素 > 旧黄色阈值；白色火焰无青色。
    img[58:66, 502:510] = (43, 174, 200)
    img[58:78, 512:518] = (235, 235, 235)
    return img


def _evo_icon_second_evolution_frame():
    """二次进化图标：青黄信号明显变弱，但仍清晰可见闪电。

    实机截图换算后 cyan≈21/yellow≈7；若黄色阈值设到 10 会漏掉二次进化。
    """
    img = np.full((450, 800, 3), (200, 210, 205), dtype=np.uint8)
    # 12 像素青色 + 4 像素黄色，模拟二次进化后变细的闪电。
    img[58:64, 503:505] = (180, 220, 40)
    img[58:62, 507:509] = (40, 200, 230)
    return img


class TestDetectEvolveDots(unittest.TestCase):
    def test_detects_red_dots(self):
        centers = [(67, 90), (137, 90), (208, 158)]
        dots = detect_evolve_dots(_red_dot_frame(centers))
        self.assertEqual(len(dots), 3)
        for cx, cy in centers:
            self.assertTrue(any(abs(x - cx) < 4 and abs(y - cy) < 4 for x, y in dots))

    def test_no_dots_returns_empty(self):
        img = np.full((450, 800, 3), (180, 200, 190), dtype=np.uint8)
        self.assertEqual(detect_evolve_dots(img), [])

    def test_outside_grid_is_ignored(self):
        # 右侧详情面板区域(x>500基准)的红点不算网格红点。
        dots = detect_evolve_dots(_red_dot_frame([(600, 90), (700, 200)]))
        self.assertEqual(dots, [])

    def test_none_and_wrong_shape_are_safe(self):
        self.assertEqual(detect_evolve_dots(None), [])
        self.assertEqual(detect_evolve_dots(np.zeros((10, 10), dtype=np.uint8)), [])


class TestEvolveIconAvailable(unittest.TestCase):
    def test_available_icon(self):
        self.assertTrue(evolve_icon_available(_evo_icon_frame(True)))

    def test_unavailable_icon(self):
        self.assertFalse(evolve_icon_available(_evo_icon_frame(False)))

    def test_final_stage_brown_icon_is_not_available(self):
        # 最终阶段图标的棕底会被黄色阈值捕获，但没有青色闪电，必须判不可进化。
        self.assertFalse(evolve_icon_available(_evo_icon_final_stage_frame()))

    def test_second_evolution_weak_icon_is_available(self):
        # 二次进化图标信号变弱（cyan≈21/yellow≈7），仍必须判可进化。
        self.assertTrue(evolve_icon_available(_evo_icon_second_evolution_frame()))

    def test_none_and_wrong_shape_are_safe(self):
        self.assertFalse(evolve_icon_available(None))
        self.assertFalse(evolve_icon_available(np.zeros((10, 10), dtype=np.uint8)))


class TestEvolutionAnimation(unittest.TestCase):
    def _frame(self, orange_ratio: float):
        img = np.full((450, 800, 3), (200, 210, 205), dtype=np.uint8)
        n = int(orange_ratio * img.shape[0] * img.shape[1])
        img.flat[: n * 3] = np.tile(np.array([30, 180, 230], dtype=np.uint8), n)
        return img

    def test_orange_screen_is_animation(self):
        self.assertTrue(evolution_animation_active(self._frame(0.9)))

    def test_normal_screen_is_not_animation(self):
        self.assertFalse(evolution_animation_active(self._frame(0.0)))

    def test_green_screen_is_animation(self):
        # 颜色无关：实机进化动画是满屏深绿（BGR≈(60,200,90)），也应判为动画。
        img = np.full((450, 800, 3), (60, 200, 90), dtype=np.uint8)
        self.assertTrue(evolution_animation_active(img))

    def test_any_vivid_color_is_animation(self):
        # 不同奇波动画颜色各异；高饱和紫色过场同样应被识别。
        img = np.full((450, 800, 3), (180, 40, 200), dtype=np.uint8)
        self.assertTrue(evolution_animation_active(img))

    def test_low_saturation_ui_is_not_animation(self):
        # 普通小屋/弹窗界面饱和度均值仅约 25-28，不应误判。
        img = np.full((450, 800, 3), (200, 210, 205), dtype=np.uint8)
        self.assertFalse(evolution_animation_active(img))

    def test_none_is_safe(self):
        self.assertFalse(evolution_animation_active(None))


SLOT = HutSlot(67, 70, 90, 1)


def _frames(task, frames, dt=0.6):
    # 按测试序列推进活跃时间。帧耗尽等价于超时。
    clock = [0.0]
    task.active_time = lambda: clock[0]

    def replay(*args, **kwargs):
        for frame in frames:
            clock[0] += dt
            if isinstance(frame, Exception):
                raise frame
            yield frame

    task.loop = mock.Mock(side_effect=replay)


def _ready():
    task = _task()
    task.executor.method.width = 800
    task.executor.method.height = 450
    task.executor.device_manager.supported_ratio = 16 / 9
    task.click_relative = mock.Mock(return_value=True)
    task.click = mock.Mock(return_value=True)
    task.tr = lambda message: message
    task.info_set = mock.Mock()
    task.log_info = mock.Mock()
    task.config = dict(task.default_config)
    task._selected = mock.Mock(return_value=True)
    task._read_page = mock.Mock(return_value=1)
    task._read_detail_name = mock.Mock(return_value="水灵仔")
    task.ocr = mock.Mock(return_value=[])
    return task


class TestEvoWaitAnimation(unittest.TestCase):
    def setUp(self):
        self.task = _ready()
        self.task._read_detail_name.return_value = "水灵偶"
        self.anim = np.full((450, 800, 3), (60, 200, 90), np.uint8)
        self.detail = _evo_icon_frame(True)
        self.more = Box(350, 415, 100, 22, name="点击继续")
        self.done = Box(350, 415, 100, 22, name="点击结束")

    def wait(self, frames):
        _frames(self.task, frames)
        return self.task._evo_wait_animation(SLOT, "水灵偶", 0.35)

    def test_clicks_continue_each_screen_then_stops(self):
        self.task.ocr.side_effect = [[], [self.more], [self.done], [], []]
        self.assertTrue(self.wait([self.anim] * 3 + [self.detail] * 2))
        self.assertEqual(self.task.click.call_args_list, [mock.call(self.more), mock.call(self.done)])

    def test_no_blind_click_without_continue(self):
        self.assertTrue(self.wait([self.anim, self.detail, self.detail]))
        self.task.click.assert_not_called()

    def test_rejected_continue_clicks_never_restore_detail(self):
        self.task.ocr.return_value = [self.done]
        self.task.click.return_value = False
        self.assertFalse(self.wait([self.anim] + [self.detail] * 12))
        self.assertGreater(self.task.click.call_count, 1)

    def test_continue_without_animation_is_not_evidence(self):
        self.task.ocr.return_value = [self.done]
        self.assertFalse(self.wait([self.detail] * 4))
        self.task.click.assert_not_called()

    def test_swallowed_click_retries_only_while_prompt_visible(self):
        self.task.ocr.side_effect = [[self.done], [self.done], [self.done], [], []]
        self.assertTrue(self.wait([self.anim] + [self.detail] * 4))
        self.assertEqual(self.task.click.call_count, 3)

    def test_returns_false_when_wait_exhausted(self):
        self.assertFalse(self.wait([self.anim, None, self.anim]))

    def test_expected_name_once_is_not_stable(self):
        self.assertFalse(self.wait([self.anim, self.detail, None, self.detail]))

    def test_other_slot_is_not_proof(self):
        self.task._selected.return_value = False
        self.assertFalse(self.wait([self.anim, self.detail, self.detail]))

    def test_wrong_name_is_not_proof(self):
        self.task._read_detail_name.return_value = "其他奇波"
        self.assertFalse(self.wait([self.anim, self.detail, self.detail]))


class TestEvolveConfig(unittest.TestCase):
    def setUp(self):
        self.task = _task()

    def test_evolve_mode_is_third_option(self):
        self.assertEqual(WORK_MODES, (MODE_ATTR, MODE_CLEAN, MODE_EVOLVE))
        options = self.task.config_type[WORK_MODE_KEY]["options"]
        self.assertIn(MODE_EVOLVE, options)

    def test_evolve_configs_isolated(self):
        rule = self.task.config_type[WORK_MODE_KEY]["sub_configs"]
        self.assertIn(EVOLVE_ENABLE_KEY, rule[MODE_EVOLVE])
        self.assertNotIn(EVOLVE_ENABLE_KEY, rule[MODE_ATTR])
        self.assertNotIn(EVOLVE_ENABLE_KEY, rule[MODE_CLEAN])

    def test_confirm_nested_under_enable(self):
        self.assertEqual(
            self.task.config_type[EVOLVE_ENABLE_KEY]["sub_configs"],
            {True: [EVOLVE_CONFIRM_KEY]},
        )

    def test_defaults_are_off(self):
        self.assertFalse(self.task.default_config[EVOLVE_ENABLE_KEY])
        self.assertFalse(self.task.default_config[EVOLVE_CONFIRM_KEY])
        self.assertFalse(self.task.default_config[EVOLVE_MATERIAL_KEY])
        self.assertEqual(self.task.config_type[EVOLVE_CONFIRM_KEY]["sub_configs"], {True: [EVOLVE_MATERIAL_KEY]})

    def test_evolve_risk_descriptions(self):
        # 文案须覆盖"提前进化"和"不可逆"，且不再误导为"有红点奇波"。
        with mock.patch.object(KiboHutLockTask, "tr", lambda self, key: key):
            task = _task()
        self.assertEqual(
            task.config_description[EVOLVE_ENABLE_KEY],
            "危险！仅进化能核对下一形态的奇波，进化不可逆。",
        )
        self.assertEqual(
            task.config_description[EVOLVE_CONFIRM_KEY],
            "我已知晓进化可能会导致想要培养的奇波提前进化，进化不可逆，需同时开启才可正常使用",
        )


class TestEvolveDetail(unittest.TestCase):
    def setUp(self):
        self.task = _ready()
        self.task._evo_confirm_dialog = mock.Mock(return_value=True)
        self.task._evo_wait_animation = mock.Mock(return_value=True)
        self.task._read_detail_name.return_value = "水灵偶"
        _frames(self.task, [_evo_icon_frame(True)])

    def test_single_evolution(self):
        result = self.task._evolve_detail(SLOT, "水灵偶", 0.35)
        self.assertEqual((int(result), result.requested, result.unknown), (1, 1, 0))
        self.task._evo_wait_animation.assert_called_once_with(SLOT, "汐灵偶", 0.35)

    def test_double_evolution(self):
        result = self.task._evolve_detail(SLOT, "水灵仔", 0.35)
        self.assertEqual((int(result), result.requested, result.unknown), (2, 2, 0))
        self.assertEqual(
            self.task._evo_confirm_dialog.call_args_list, [mock.call(SLOT, "水灵仔"), mock.call(SLOT, "水灵偶")]
        )

    def test_cannot_evolve_again_without_icon(self):
        _frames(self.task, [_evo_icon_frame(False)])
        self.assertEqual(self.task._evolve_detail(SLOT, "水灵仔", 0.35), 1)
        self.task._evo_confirm_dialog.assert_called_once()

    def test_recheck_requires_original_slot(self):
        self.task._selected.return_value = False
        self.assertEqual(self.task._evolve_detail(SLOT, "水灵仔", 0.35), 1)
        self.task._evo_confirm_dialog.assert_called_once()
        self.assertTrue(self.task._evo_aborted)

    def test_recheck_requires_expected_form(self):
        self.task._read_detail_name.return_value = "水灵仔"
        self.task._evolve_detail(SLOT, "水灵仔", 0.35)
        self.task._evo_confirm_dialog.assert_called_once()
        self.assertTrue(self.task._evo_aborted)

    def test_confirm_dialog_missing_does_not_count(self):
        self.task._evo_confirm_dialog.return_value = False
        result = self.task._evolve_detail(SLOT, "水灵仔", 0.35)
        self.assertEqual(result.requested, 0)
        self.task._evo_wait_animation.assert_not_called()

    def test_unknown_result_stops_even_if_icon_still_available(self):
        self.task._evo_wait_animation.return_value = False
        result = self.task._evolve_detail(SLOT, "水灵仔", 0.35)
        self.assertEqual((int(result), result.requested, result.unknown), (0, 1, 1))
        self.assertTrue(self.task._evo_aborted)
        self.task._evo_confirm_dialog.assert_called_once()

    def test_one_pixel_change_cannot_authorize_second_request(self):
        task = _ready()
        before = _evo_icon_frame(True)
        after = before.copy()
        after[58, 502] = 0
        animation = np.full_like(after, (30, 50, 200))
        task._evo_confirm_dialog = mock.Mock(return_value=True)
        _frames(task, [animation, after, before, after])
        result = task._evolve_detail(SLOT, "水灵仔", 0.35)
        self.assertEqual((int(result), result.requested, result.unknown), (0, 1, 1))
        task._evo_confirm_dialog.assert_called_once()
        self.assertTrue(task._evo_aborted)

    def test_interrupted_confirmation_keeps_pending(self):
        from ok import TaskDisabledException

        def stop(*args):
            self.assertEqual(self.task._evo_run_stats.requested, 1)
            self.assertEqual(self.task._evo_run_stats.unknown, 1)
            raise TaskDisabledException()

        self.task._evo_wait_animation.side_effect = stop
        with self.assertRaises(TaskDisabledException):
            self.task._evolve_detail(SLOT, "水灵仔", 0.35)
        self.assertIn("水灵仔", str(self.task.info_set.call_args_list))
        self.assertTrue(self.task._evo_aborted)

    def test_unknown_names_cannot_submit(self):
        for name in ["", "改名水灵仔", "水灵", "汐灵偶"]:
            self.assertEqual(self.task._evolve_detail(SLOT, name, 0.35), 0)
        self.task._evo_confirm_dialog.assert_not_called()

    def test_material_is_opt_in(self):
        self.assertFalse(self.task.default_config[EVOLVE_MATERIAL_KEY])
        self.assertIsNone(self.task._evolution_step("幻蝶"))
        self.task.config[EVOLVE_MATERIAL_KEY] = True
        name, step = self.task._evolution_step("幻蝶")
        self.assertEqual((name, step.material, step.amount), ("森彩灵蝶", "蝶变映镜", 1))

    def test_prefix_and_server_names_are_preserved(self):
        for name, after in [
            ("異彩レイニィ", "異彩レインエル"),
            ("異色水靈仔", "異色水靈偶"),
            ("闪光星彩水灵仔", "闪光星彩水灵偶"),
        ]:
            with self.subTest(name=name):
                self.assertEqual(self.task._evolution_step(name)[0], after)

    def test_all_client_transitions_are_consistent(self):
        for server in ("cn", "jp", "tw"):
            path = Path(__file__).resolve().parents[1] / "assets" / "kibo" / f"evolutions_{server}.json"
            rows = json.loads(path.read_bytes())
            self.assertGreater(len(rows), 100)
            for pet_id, (name, target, expected, material_id, material, amount) in rows.items():
                with self.subTest(server=server, pet_id=pet_id):
                    self.assertNotEqual(name, expected)
                    self.assertEqual(bool(material), amount > 0)
                    self.assertEqual(bool(material_id), amount > 0)
                    if str(target) in rows:
                        self.assertEqual(rows[str(target)][0], expected)


class TestScanEvolveScreen(unittest.TestCase):
    def setUp(self):
        self.task = _ready()
        self.frame = _evo_icon_frame(True)
        self.task._click_slot_until_selected = mock.Mock(return_value=self.frame)
        self.task._evolve_detail = mock.Mock(return_value=1)
        self.centers = [(67, 90), (137, 90), (67, 158)]

    def scan(self):
        with mock.patch("src.tasks.onetime.kibo_hut_lock_task.detect_badge_centers", return_value=self.centers):
            return self.task._scan_evolve_screen(self.frame, 1, 0.35)

    def test_evolves_all_badges_including_same_name(self):
        self.assertEqual(self.scan(), 3)
        self.assertEqual(self.task._evolve_detail.call_count, 3)
        self.assertEqual(self.task._click_slot_until_selected.call_count, 3)

    def test_firetype_without_icon_not_evolved(self):
        self.task._click_slot_until_selected.return_value = _evo_icon_frame(False)
        self.assertEqual(self.scan(), 0)
        self.task._evolve_detail.assert_not_called()
        self.assertEqual(self.task._click_slot_until_selected.call_count, 3)

    def test_disappeared_source_discards_all_locations(self):
        self.task._click_slot_until_selected.return_value = None
        self.assertEqual(self.scan(), 0)
        self.task._click_slot_until_selected.assert_called_once()

    def test_aborted_scan_stops_remaining_badges(self):
        def abort(*args):
            self.task._evo_aborted = True
            return 0

        self.task._evolve_detail.side_effect = abort
        self.assertEqual(self.scan(), 0)
        self.task._evolve_detail.assert_called_once()


class TestClickSlotSelected(unittest.TestCase):
    def setUp(self):
        self.task = _ready()
        self.frame = _evo_icon_frame(False)
        self.task._slot_present = mock.Mock(return_value=True)
        self.task._card_selected = mock.Mock(return_value=True)

    def select(self, frames):
        _frames(self.task, frames)
        return self.task._click_slot_until_selected(SLOT, 0.35)

    def test_selected_same_name_needs_no_click(self):
        self.assertIs(self.select([self.frame] * 2), self.frame)
        self.task.click_relative.assert_not_called()

    def test_no_selection_retries_offsets(self):
        self.task._card_selected.return_value = False
        self.assertIsNone(self.select([self.frame] * 8))
        self.assertEqual(self.task.click_relative.call_count, 8)

    def test_disappeared_target_prevents_offset_retry(self):
        self.task._slot_present.side_effect = [True, False]
        self.task._card_selected.return_value = False
        self.assertIsNone(self.select([self.frame] * 8))
        self.task.click_relative.assert_called_once()

    def test_empty_frames_do_not_click(self):
        self.assertIsNone(self.select([None, None]))
        self.task.click_relative.assert_not_called()

    def test_swallowed_then_delayed_selection(self):
        self.task._card_selected.side_effect = [False, False, False, True, True]
        self.task.click_relative.side_effect = [False, True, True]
        self.assertIs(self.select([self.frame] * 5), self.frame)
        self.assertEqual(self.task.click_relative.call_count, 3)


class TestConfirmDialog(unittest.TestCase):
    """用 ok-script 实际裁剪、坐标换算和匹配，只代替底层识别引擎。"""

    def setUp(self):
        self.task = _ready()
        self.task.executor.config = {"ocr": {"default": {"lib": "onnxocr"}}}
        self.task.executor.method.width = 1920
        self.task.executor.method.height = 1080
        self.task.executor.ocr_po_translation = None
        self.task.executor.text_fix = {}
        self.task.executor.blocked_by_pause.return_value = False
        del self.task.ocr
        self.frame = np.full((1080, 1920, 3), 190, np.uint8)
        self.engine = self.task.executor.ocr_lib.return_value.ocr
        self.engine.side_effect = self.ocr
        self.words = [(580, 432, "奇波成长"), (960, 497, "奇波成长不可逆转，确认要继续吗？"), (1257, 660, "确认")]

    def ocr(self, crop):
        return [
            [
                ([(x - 30, y - 10), (x + 30, y - 10), (x + 30, y + 10), (x - 30, y + 10)], (s, 0.99))
                for x, y, s in self.words
                if x + 30 <= crop.shape[1] and y + 10 <= crop.shape[0]
            ]
        ]

    def test_all_three_servers_click_the_button_inside_ocr_region(self):
        for server in ("cn", "jp", "tw"):
            with self.subTest(server=server):
                samples = json.loads((Path(__file__).parent / "fixtures" / f"{server}_ocr.json").read_bytes())[
                    "examples"
                ]["kibo_hut"]
                self.words = [
                    (x, y, samples[k][0])
                    for (x, y, _), k in zip(self.words, ("evolve_title", "evolve_confirm_body", "confirm"), strict=True)
                ]
                found = self.task._evo_button(self.frame)
                self.assertIsNotNone(found)
                self.assertEqual(found.name, samples["confirm"][0])
                self.assertGreaterEqual(self.engine.call_args.args[0].shape[0], 670)

    def test_rejects_name_bar_title(self):
        self.words[0] = (1300, 146, "奇波成长")
        self.assertIsNone(self.task._evo_button(self.frame))

    def test_generic_confirm_body_rejected(self):
        self.words[1] = (960, 497, "确认要继续其他操作吗")
        self.assertIsNone(self.task._evo_button(self.frame))

    def test_title_body_and_button_are_independently_required(self):
        words = self.words
        for missing in range(3):
            self.words = words[:missing] + words[missing + 1 :]
            self.assertIsNone(self.task._evo_button(self.frame))

    def test_rejects_unrelated_button_position(self):
        self.words[2] = (430, 660, "确认")
        self.assertIsNone(self.task._evo_button(self.frame))

    def test_rejected_click_retries_on_verified_dialog(self):
        self.dialog_flow([False, True, True], [False, True], True)
        self.assertEqual(self.task.click.call_count, 2)

    def test_confirmation_not_repeated_after_acceptance(self):
        self.dialog_flow([False, True, True], [True], True)
        self.task.click.assert_called_once()

    def test_existing_dialog_never_confirmed(self):
        self.dialog_flow([True], [], False)
        self.task.click_relative.assert_not_called()
        self.task.click.assert_not_called()

    def test_rejected_icon_cannot_authorize_dialog(self):
        self.task.click_relative.return_value = False
        self.dialog_flow([False, True], [], False)
        self.task.click.assert_not_called()

    def test_lost_icon_click_retried(self):
        self.dialog_flow([False, False, False, True], [True], True)
        self.assertGreater(self.task.click_relative.call_count, 1)

    def test_all_clicks_rejected_returns_false(self):
        self.dialog_flow([False, True, True], [False, False], False)

    def test_same_name_lost_selection_cannot_confirm(self):
        self.task._selected.side_effect = [True, False]
        self.dialog_flow([False, True], [], False)
        self.task.click.assert_not_called()

    def test_dimmed_original_slot_still_requires_badge_and_highlight(self):
        self.task.executor.method.width = 800
        self.task.executor.method.height = 450
        del self.task._selected
        screen = _evo_icon_frame(True)
        screen[40:80, 40:95] = (235, 235, 200)
        screen[84:96, 52:97] = 35
        screen[87:93, 63:69] = 240
        dim = screen // 2
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                popup = dim.copy()
                if hidden:
                    popup[40:96, 40:97] = 70
                self.task._evo_button = mock.Mock(side_effect=[None, Box(500, 280, 48, 12, name="确认")])
                _frames(self.task, [screen, popup])
                self.assertEqual(self.task._evo_confirm_dialog(SLOT, "水灵仔"), not hidden)
        self.task.click.assert_called_once()

    def test_changed_object_cannot_confirm(self):
        self.task._read_detail_name.side_effect = ["水灵仔", "火灵仔"]
        self.dialog_flow([False, True], [], False)
        self.task.click.assert_not_called()

    def dialog_flow(self, visible, receipts, expected):
        self.task.click.side_effect = receipts
        self.task._evo_button = mock.Mock(
            side_effect=[Box(1200, 650, 80, 20, name="确认") if v else None for v in visible]
        )
        _frames(self.task, [_evo_icon_frame(True)] * len(visible), 0.8)
        self.assertEqual(self.task._evo_confirm_dialog(SLOT, "水灵仔"), expected)


class TestRunEvolve(unittest.TestCase):
    def setUp(self):
        self.task = _ready()
        self.task.config.update({EVOLVE_ENABLE_KEY: True, EVOLVE_CONFIRM_KEY: True})
        self.task._try_enter_hut = mock.Mock(return_value=True)
        self.screen = _evo_icon_frame(True)
        self.task._stable_grid = mock.Mock(return_value=self.screen)
        self.task._scan_evolve_screen = mock.Mock(return_value=0)
        _frames(self.task, [self.screen] * 6, 1.0)

    def test_requires_both_confirmations(self):
        for key in [EVOLVE_ENABLE_KEY, EVOLVE_CONFIRM_KEY]:
            with mock.patch.dict(self.task.config, {key: False}):
                self.task._run_evolve()
        self.task._try_enter_hut.assert_not_called()

    def test_immediate_page_change(self):
        def turn(*a):
            self.task._read_page.return_value = 80
            return True

        self.task._read_page.return_value = 79
        self.task.click_relative.side_effect = turn
        self.task._run_evolve()
        self.assertEqual([c.args[1] for c in self.task._scan_evolve_screen.call_args_list], [79, 80])
        self.task.click_relative.assert_called_once()

    def test_late_page_change(self):
        self.task._read_page.side_effect = [79, 79, 79, 80, 80]
        self.task._run_evolve()
        self.assertEqual(self.task._scan_evolve_screen.call_count, 2)
        self.task.click_relative.assert_called_once()

    def test_rejected_and_swallowed_page_clicks(self):
        self.task.click_relative.side_effect = [False, True]
        self.task._read_page.side_effect = [79, 79, 79, 79, 79, 80, 80]
        self.task._run_evolve()
        self.assertEqual(self.task._scan_evolve_screen.call_count, 2)
        self.assertEqual(self.task.click_relative.call_count, 2)

    def test_stuck_page_timeout_not_reported_as_last(self):
        self.task._run_evolve()
        self.task._scan_evolve_screen.assert_called_once()
        self.assertGreater(self.task.click_relative.call_count, 1)
        self.assertNotIn("最后一页", str(self.task.log_info.call_args_list))
        self.assertIn("提前结束", str(self.task.log_info.call_args_list))

    def test_no_page_no_blind_click(self):
        self.task._read_page.return_value = None
        self.task._run_evolve()
        self.task.click_relative.assert_not_called()
        self.task._scan_evolve_screen.assert_not_called()

    def test_page_jump_aborts_paging(self):
        self.task._read_page.side_effect = [3, 3, 5]
        self.task._run_evolve()
        self.task._scan_evolve_screen.assert_called_once()
        self.task.click_relative.assert_called_once()

    def test_no_click_past_page_eighty(self):
        self.task._read_page.return_value = 80
        self.task._run_evolve()
        self.task.click_relative.assert_not_called()

    def test_abort_stops_paging_and_reports_unknown(self):
        def stop(*args):
            self.task._evo_aborted = True
            self.task._evo_bump(confirmed=2, requested=3, unknown=1)
            return 2

        self.task._scan_evolve_screen.side_effect = stop
        self.task._run_evolve()
        self.task.click_relative.assert_not_called()
        self.task.info_set.assert_any_call("已进化次数", "2")
        self.task.info_set.assert_any_call("结果未知次数", "1")

    def test_inflight_request_survives_page_exception(self):
        self.task._evo_confirm_dialog = mock.Mock(return_value=True)
        self.task._evo_wait_animation = mock.Mock(side_effect=RuntimeError("cancel"))
        self.task._scan_evolve_screen.side_effect = lambda *a: self.task._evolve_detail(SLOT, "水灵仔", 0.35)
        with self.assertRaisesRegex(RuntimeError, "cancel"):
            self.task._run_evolve()
        self.task.info_set.assert_any_call("已进化次数", "0")
        self.task.info_set.assert_any_call("结果未知次数", "1")
        self.assertIn("已请求 1 次", str(self.task.log_info.call_args_list))
        self.task.click_relative.assert_not_called()

    def test_exception_still_publishes_accumulated_result(self):
        def scan(*args):
            self.task._evo_bump(confirmed=1, requested=1)
            raise RuntimeError("stop")

        self.task._scan_evolve_screen.side_effect = scan
        with self.assertRaisesRegex(RuntimeError, "stop"):
            self.task._run_evolve()
        self.task.info_set.assert_any_call("已进化次数", "1")
        self.task.info_set.assert_any_call("结果未知次数", "0")


class TestRunDispatch(unittest.TestCase):
    def test_dispatches_evolve_mode(self):
        task = _task()
        task.config_str = mock.Mock(
            side_effect=lambda k, d="": {
                WORK_MODE_KEY: MODE_EVOLVE,
            }.get(k, d)
        )
        task._run_evolve = mock.Mock()
        task.run()
        task._run_evolve.assert_called_once()

    def test_default_dispatches_attr(self):
        task = _task()
        task.config_str = mock.Mock(
            side_effect=lambda k, d="": {
                WORK_MODE_KEY: MODE_ATTR,
            }.get(k, d)
        )
        task._run_attr_lock = mock.Mock()
        task.run()
        task._run_attr_lock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
