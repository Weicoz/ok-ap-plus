"""奇波餐桌自动补粮：只放入自制小份波波饼，严禁点击「一键添加」。"""

from __future__ import annotations

import re
import unicodedata

import cv2
import numpy as np
from cv2.typing import MatLike
from ok import TaskDisabledException, WaitFailedException

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.home_buildings import ITEM_DIR, HomeBuilding
from src.data.home_recipes import HOME_RECIPES, HomeRecipe
from src.data.page import page_home_restaurant, page_main
from src.home.buildings import BuildingNavigator
from src.home.harvest import find_levelup_popup
from src.home.production import (
    QUEUE_CAPACITY,
    InsufficientMaterials,
    ProductionPanel,
    RecipeNotFoundError,
    StartedBatch,
)
from src.home.reading import HomeReadError, ratio
from src.icons import Icons
from src.image.home_items import crop, detail_area, item_score

# 奇波餐桌界面（1920x1080 实机核验）。
_OCR_THRESHOLD = 0.55
_SLOT_COUNT = 6
_SLOT_LABEL_BOX = (0.27, 0.62, 0.71, 0.68)
_CARD_LABEL_BOX = (0.17, 0.815, 0.82, 0.865)
_CARD_LABEL_X_RANGE = (0.17, 0.82)
_CARD_LABEL_Y_RANGE = (0.815, 0.865)
_CARD_LABEL_MAX_WIDTH = 0.09
_CARD_LABEL_MAX_HEIGHT = 0.05
_CARD_CLICK_Y = 0.88
# 底部食物卡图标中心与尺寸（1080p 基准，经 screenshot_20260920_123132.png 实测校准）。
_CARD_ICON_Y = 946
_CARD_ICON_SIZE = 100
_BOBO_ICON_THRESHOLD = 0.65
# 右下角「一键添加」黄色按钮实测 (0.8302..0.8708, 0.8528..0.9259)，外扩留出安全边界。
_ONE_CLICK_ADD_BOX = (0.820, 0.845, 0.890, 0.945)
# 自制小份波波饼实测饱腹值 +55 / +82；基础食材与材料为 +2 或更低。
BOBO_FULLNESS_MIN = 50

# 烹饪锅与建筑管理界面（1920x1080 实机核验）。
_BOBO_RECIPE_KEY = "small_popo_cake"
_BOBO_RECIPE = HOME_RECIPES[_BOBO_RECIPE_KEY]
_BOBO_ICON_PATH = ITEM_DIR / (_BOBO_RECIPE.icon or "tex_icon_item_dishes901.webp")
# 经 home_recipes_cooking_pot_all_recipes_3.png 校准，落于 MAX 圆形按钮内部。
_POT_MAX_BOX = (0.858, 0.740, 0.872, 0.766)
# 经 home_buildings_idle.png 校准，落于左下角一键收取宝箱中心区域。
_COLLECT_ALL_BOX = (0.030, 0.785, 0.072, 0.875)
_QUEUE_WAIT_BUFFER_SECONDS = 30
# 上游 v0.11.6 移除了生产队列 UI 数量读数接口，奇波餐桌任务保留自身完工判定所需的只读测量。
_QUEUE_CLAIM_BOX = (0.210, 0.490, 0.248, 0.883)
_QUEUE_SLOT_CENTERS = tuple(0.540 + index * 0.092 for index in range(QUEUE_CAPACITY))


class _BuildingExitFailed(WaitFailedException):
    """离开建筑详情或建筑管理列表失败，不能继续假设处于可导航页面。"""


def normalize_text(text: str) -> str:
    """OCR 文本归一化：全角转半角并去掉空白。"""
    return "".join(unicodedata.normalize("NFKC", text or "").split())


def parse_fullness(text: str, matchers) -> int | None:
    """解析食物卡上的「饱腹值+NN」；匹配次数不是恰好一次时返回 None。"""
    normalized = normalize_text(text)
    values: list[int] = []
    for matcher in matchers:
        if not isinstance(matcher, re.Pattern):
            continue
        for match in matcher.finditer(normalized):
            if match.groups():
                token = match.group(1)
                if token and token.isdigit():
                    values.append(int(token))
    if len(values) != 1:
        return None
    return values[0]


class HomeDiningTask(BaseGameTask):
    """奇波餐桌补粮：只把自制小份波波饼放进空槽，绝不点击「一键添加」。"""

    uses_home = True
    sub_task_config_name = "HomeDiningTask"
    sub_task_default_config = {"自动做波波饼": False}
    sub_task_config_description = {
        "自动做波波饼": "补餐桌前先用烹饪锅把现有金麦做成小份波波饼并收取；默认关闭。",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "奇波餐桌补粮"
        self.description = "只把自制小份波波饼放入奇波餐桌空槽，不点一键添加。"
        self.icon = Icons.Task
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(self.sub_task_config_description)

    def _patterns(self, key):
        matchers = self.lang.home_dining.matchers_for_all_locales(key)
        return [matcher for matcher in matchers if isinstance(matcher, re.Pattern)]

    def _empty_slots(self, frame):
        if frame is None:
            return []
        words = self.ocr(box=self.box_of_screen(*_SLOT_LABEL_BOX), frame=frame, threshold=_OCR_THRESHOLD)
        matchers = self._patterns("dining_empty_slot")
        return [word for word in words if any(matcher.search(normalize_text(word.name)) for matcher in matchers)]

    def _valid_card_label(self, box) -> bool:
        width, height = self.width, self.height
        if width <= 0 or height <= 0:
            return False
        center_x, center_y = box.center()
        if not (
            _CARD_LABEL_X_RANGE[0] <= center_x / width <= _CARD_LABEL_X_RANGE[1]
            and _CARD_LABEL_Y_RANGE[0] <= center_y / height <= _CARD_LABEL_Y_RANGE[1]
        ):
            return False
        if box.width > width * _CARD_LABEL_MAX_WIDTH or box.height > height * _CARD_LABEL_MAX_HEIGHT:
            return False
        add_left, add_right = _ONE_CLICK_ADD_BOX[0] * width, _ONE_CLICK_ADD_BOX[2] * width
        add_top, add_bottom = _ONE_CLICK_ADD_BOX[1] * height, _ONE_CLICK_ADD_BOX[3] * height
        return (
            box.x + box.width <= add_left or box.x >= add_right or box.y + box.height <= add_top or box.y >= add_bottom
        )

    def _in_one_click_add_area(self, x: int, y: int) -> bool:
        width, height = self.width, self.height
        if width <= 0 or height <= 0:
            return True
        normalized_x, normalized_y = x / width, y / height
        return (
            _ONE_CLICK_ADD_BOX[0] <= normalized_x <= _ONE_CLICK_ADD_BOX[2]
            and _ONE_CLICK_ADD_BOX[1] <= normalized_y <= _ONE_CLICK_ADD_BOX[3]
        )

    def _matches_bobo_icon(self, frame, box) -> bool:
        """核验食物卡图标为小份波波饼（tex_icon_item_dishes901.webp），拒绝其他高饱腹度料理。"""
        if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] < 3:
            return False
        height, width = frame.shape[:2]
        if height <= 0 or width <= 0 or self.width <= 0:
            return False
        ref_x = box.center()[0] * 1920 / self.width
        radius = round((_CARD_ICON_SIZE // 2 + 8) * height / 1080)
        if radius <= 0:
            return False
        cx = round(ref_x * width / 1920)
        cy = round(_CARD_ICON_Y * height / 1080)
        if cx - radius < 0 or cy - radius < 0 or cx + radius > width or cy + radius > height:
            return False
        area = detail_area(frame, (ref_x, _CARD_ICON_Y, _CARD_ICON_SIZE))
        if area.shape[0] < 9 or area.shape[1] < 9:
            return False
        return item_score(area, _BOBO_ICON_PATH) >= _BOBO_ICON_THRESHOLD

    def _bobo_cards(self, frame):
        """只返回能确认为自制小份波波饼的食物卡，按从左到右排序。"""
        if frame is None:
            return []
        words = self.ocr(box=self.box_of_screen(*_CARD_LABEL_BOX), frame=frame, threshold=_OCR_THRESHOLD)
        matchers = self._patterns("dining_fullness")
        cards = []
        for word in words:
            fullness = parse_fullness(word.name, matchers)
            if fullness is None or fullness < BOBO_FULLNESS_MIN:
                continue
            if not self._valid_card_label(word):
                self.logger.warning(f"奇波餐桌跳过无法确认的食物卡：{word.name!r}，饱腹值 +{fullness}")
                continue
            if not self._matches_bobo_icon(frame, word):
                self.logger.info(f"奇波餐桌跳过非小份波波饼食物卡：{word.name!r}，饱腹值 +{fullness}")
                continue
            cards.append((word, fullness))
        return sorted(cards, key=lambda item: item[0].center()[0])

    def _card_click_point(self, box):
        if not self._valid_card_label(box):
            return None
        click_x = round(box.center()[0])
        click_y = round(self.height * _CARD_CLICK_Y)
        if self._in_one_click_add_area(click_x, click_y):
            return None
        return click_x, click_y

    def _wait_bobo_cards(self):
        last_frame = None
        for _ in range(2):
            self.sleep(0.3)
            last_frame = self.next_frame()
            cards = self._bobo_cards(last_frame)
            if cards:
                return cards, last_frame
        return [], last_frame

    def _confirm_placed(self, empty_before: int, card_count_before: int):
        """确认点击后空槽减少或波波饼卡减少，避免未生效时重复点击。"""
        for next_frame in self.loop(3, raise_if_time_out=False):
            if next_frame is None:
                self.sleep(0.15)
                continue
            empty_after = len(self._empty_slots(next_frame))
            card_count_after = len(self._bobo_cards(next_frame))
            if empty_after < empty_before or card_count_after < card_count_before:
                return True, next_frame, empty_after
            self.sleep(0.15)
        return False, None, empty_before

    def fill_table(self) -> int:
        """逐张点击波波饼卡填入空槽，返回确认放入的份数。"""
        if not self.ui_ensure(page_home_restaurant):
            self.logger.warning("奇波餐桌导航被取消，停止补粮")
            return 0
        placed: list[int] = []
        empty_left: int | None = None
        frame = self.next_frame()
        for _ in range(_SLOT_COUNT):
            if frame is None:
                frame = self.next_frame()
            if frame is None:
                self.logger.warning("奇波餐桌未取得画面，停止补粮")
                break
            empty_before = len(self._empty_slots(frame))
            empty_left = empty_before
            if not empty_before:
                self.logger.info("奇波餐桌没有空槽或未识别到空槽，停止补粮")
                break
            cards = self._bobo_cards(frame)
            if not cards:
                cards, frame = self._wait_bobo_cards()
                if not cards:
                    self.logger.info("奇波餐桌没有可放入的小份波波饼")
                    break
                empty_before = len(self._empty_slots(frame))
                empty_left = empty_before
                if not empty_before:
                    self.logger.info("奇波餐桌没有空槽或未识别到空槽，停止补粮")
                    break
            card, fullness = cards[0]
            point = self._card_click_point(card)
            if point is None:
                self.logger.warning(f"奇波餐桌跳过无法确认点击位置的食物卡：{card.name!r}")
                break
            click_x, click_y = point
            if self.click(click_x, click_y) is False:
                self.logger.warning("奇波餐桌点击波波饼卡失败，停止补粮")
                break
            confirmed, next_frame, empty_after = self._confirm_placed(empty_before, len(cards))
            if not confirmed:
                self.logger.warning(f"奇波餐桌点击饱腹值 +{fullness} 的波波饼卡后未确认放入，停止补粮")
                break
            placed.append(fullness)
            empty_left = empty_after
            frame = next_frame
        values = "、".join(f"+{value}" for value in placed) if placed else "无"
        empty_summary = "未知" if empty_left is None else str(empty_left)
        self.logger.info(
            f"奇波餐桌补粮完成：已放入 {len(placed)} 份小份波波饼（饱腹值 {values}），剩余空槽 {empty_summary}"
        )
        return len(placed)

    def _open_available_cooking_panel(
        self, nav: BuildingNavigator, buildings: tuple[HomeBuilding, ...]
    ) -> tuple[ProductionPanel, MatLike, int] | None:
        """查找并打开有空闲队列槽位的烹饪建筑；满槽时自动尝试下一座建筑。"""
        for page in range(nav.MAX_SCROLLS):
            if page and nav.scroll(down=True):
                break
            frame = nav.list_frame()
            for building in buildings:
                for card_box in nav.cards(building, frame).values():
                    nav.open(building, card_box)
                    panel = ProductionPanel(nav, building)
                    try:
                        detail_frame, free = panel.read_queue("cooking queue")
                    except HomeReadError:
                        nav.close()
                        continue
                    if free > 0:
                        return panel, detail_frame, free
                    self.logger.info(f"自动做波波饼：{building.value} 队列已满，尝试下一座建筑")
                    nav.close()
        return None

    def _select_bobo_recipe(self, panel: ProductionPanel, frame: MatLike, recipe: HomeRecipe) -> MatLike | None:
        try:
            return panel.open_recipe(frame, recipe)
        except (HomeReadError, RecipeNotFoundError, WaitFailedException):
            return None

    def _read_max_quantity(self, panel: ProductionPanel, recipe: HomeRecipe) -> int | None:
        """点击 MAX 后连续两帧核对稳定数量；首次稳定为 1 时补点一次 MAX 复核。红字缺料返回 0，不可读返回 None。"""
        max_box = self.box_of_screen(*_POT_MAX_BOX)
        if self.click(max_box, after_sleep=0.35) is False:
            return None
        previous: int | None = None
        rechecked_one = False
        for frame in self.loop(5, raise_if_time_out=False):
            if frame is None or not panel.on_recipe(frame, recipe):
                previous = None
                continue
            if panel.has_red_ingredient_count(frame):
                return 0
            quantity = panel._quantity(frame)
            if quantity is not None and quantity == previous:
                if quantity == 1 and not rechecked_one:
                    rechecked_one = True
                    previous = None
                    if self.click(max_box, after_sleep=0.35) is False:
                        return None
                    continue
                return quantity
            previous = quantity
            self.sleep(0.15)
        return None

    def _slot_quantity(self, panel: ProductionPanel, frame: MatLike, index: int) -> int | None:
        """读取指定生产槽的「当前/上限」数量；无法确认时返回 None，由调用方按未完工处理。"""
        if not 0 <= index < len(_QUEUE_SLOT_CENTERS):
            return None
        y = _QUEUE_SLOT_CENTERS[index]
        region = (0.150, y - 0.016, 0.208, y + 0.018)
        number = ratio(panel._text(frame, region))
        if number is None:
            count = crop(frame, region[0], region[1], 0.196, region[3])
            count = cv2.resize(count, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            text = panel._text(count, (0, 0, 1, 1))
            number = ratio(text)
            # A completed batch can display the same number on both sides of the slash.
            if (
                number is None
                and (repeated := re.fullmatch(r"([1-9]\d{0,4})1\1", text))
                and self.find_one(
                    FeatureList.home_hatch_collect,
                    box=self.box_of_screen(_QUEUE_CLAIM_BOX[0], y - 0.05, _QUEUE_CLAIM_BOX[2], y + 0.04),
                    frame=frame,
                )
            ):
                number = repeated[1], int(repeated[1])
        if number is not None and number[0].isdecimal() and int(number[0]) <= number[1]:
            return number[1]
        return None

    def _wait_batch_complete(
        self, panel: ProductionPanel, started: StartedBatch, recipe: HomeRecipe, slot: int
    ) -> bool:
        """轮询实际队列完成标志与数量，以 recipe.seconds 为基准设置超时上限。"""
        index = slot
        y = _QUEUE_SLOT_CENTERS[index]
        claim_area = self.box_of_screen(_QUEUE_CLAIM_BOX[0], y - 0.05, _QUEUE_CLAIM_BOX[2], y + 0.04)
        timeout = started.quantity * recipe.seconds + _QUEUE_WAIT_BUFFER_SECONDS
        self.logger.info(
            f"自动做波波饼：已开始制作 {started.quantity} 个（槽位 {index + 1}），等待完工（超时 {timeout} 秒）"
        )
        for frame in self.loop(timeout, raise_if_time_out=False):
            if frame is None or not panel.on_building(frame):
                continue
            if (
                self.find_one(FeatureList.home_hatch_collect, box=claim_area, frame=frame)
                and self._slot_quantity(panel, frame, index) == started.quantity
            ):
                return True
            self.sleep(1.0)
        return False

    def _collect_from_building_list(self, nav: BuildingNavigator) -> bool:
        """在建筑管理列表点击一键收取，清理收获与升级弹窗并确认回到 list_ready。"""
        claimed = False
        clicked = False
        retry_at = 0.0
        list_since: float | None = None
        for frame in self.loop(15, raise_if_time_out=False):
            if frame is None or self.is_loading_screen(frame):
                list_since = None
                continue
            if find_levelup_popup(self, frame):
                self.click(self.safe_box)
                list_since = None
                self.sleep(0.2)
                continue
            if close := self.find_one(FeatureList.home_claim_cross, frame=frame):
                claimed = True
                self.click(close)
                list_since = None
                self.sleep(0.2)
                continue
            if nav.list_ready(frame):
                now = self.active_time()
                if list_since is None:
                    list_since = now
                if not claimed:
                    if clicked and now - list_since >= 4.0:
                        return False
                    if now >= retry_at:
                        self.click(self.box_of_screen(*_COLLECT_ALL_BOX))
                        retry_at = now + 1.2
                        clicked = True
                elif now - list_since >= 0.8:
                    return True
                self.sleep(0.1)
                continue
            list_since = None
            self.sleep(0.1)
        raise WaitFailedException("一键收取后未能清理弹窗并返回建筑管理列表")

    def _exit_building_ui(self, nav: BuildingNavigator, *, may_be_in_detail: bool, in_list: bool) -> None:
        """确认离开建筑详情与建筑管理列表；任一步失败则抛出 _BuildingExitFailed。"""
        if may_be_in_detail:
            try:
                nav.close()
            except WaitFailedException as exc:
                raise _BuildingExitFailed(f"未能关闭建筑详情页：{exc}") from exc
        if in_list:
            try:
                nav.leave_list()
            except WaitFailedException as exc:
                raise _BuildingExitFailed(f"未能退出建筑管理列表：{exc}") from exc

    def make_bobo(self) -> int:
        """用烹饪锅/料理铺把现有金麦做成小份波波饼并收取，返回确认完工并收取的数量。"""
        recipe = _BOBO_RECIPE
        nav = BuildingNavigator(self)
        in_list = False
        may_be_in_detail = False
        cleanup = True
        try:
            try:
                nav.ensure_list()
            except WaitFailedException:
                self.logger.warning("自动做波波饼：未能打开建筑管理，跳过")
                return 0
            in_list = True
            may_be_in_detail = True
            try:
                opened = self._open_available_cooking_panel(nav, recipe.buildings)
            except WaitFailedException:
                opened = None
            else:
                if opened is None:
                    may_be_in_detail = False
            if opened is None:
                self.logger.warning("自动做波波饼：未找到有空闲槽位的烹饪建筑，跳过")
                return 0
            panel, detail_frame, free = opened

            recipe_frame = self._select_bobo_recipe(panel, detail_frame, recipe)
            if recipe_frame is None:
                self.logger.warning("自动做波波饼：未选中「小份波波饼」配方，跳过")
                return 0
            if panel.has_red_ingredient_count(recipe_frame):
                self.logger.warning("自动做波波饼：金麦原料不足，跳过")
                return 0

            quantity = self._read_max_quantity(panel, recipe)
            if quantity == 0:
                self.logger.warning("自动做波波饼：金麦原料不足，跳过")
                return 0
            if quantity is None:
                self.logger.warning("自动做波波饼：点击 MAX 后未读到有效生产数量，取消开始生产")
                return 0

            try:
                started = panel.start_batch(recipe, quantity, expected_free=free, inputs=())
            except InsufficientMaterials:
                self.logger.warning("自动做波波饼：金麦原料不足，跳过")
                return 0
            except (HomeReadError, WaitFailedException) as exc:
                self.logger.warning(f"自动做波波饼：开工未确认，停止等待与收取：{exc}")
                return 0

            if started.quantity <= 0:
                self.logger.warning("自动做波波饼：开工未确认，停止等待与收取。")
                return 0
            slot = QUEUE_CAPACITY - free
            if not self._wait_batch_complete(panel, started, recipe, slot):
                self.logger.warning(f"自动做波波饼：等待 {started.quantity} 个波波饼完工超时，跳过一键收取")
                return 0

            self._exit_building_ui(nav, may_be_in_detail=True, in_list=False)
            may_be_in_detail = False
            collected = self._collect_from_building_list(nav)
            self._exit_building_ui(nav, may_be_in_detail=False, in_list=True)
            in_list = False
            if collected:
                self.logger.info(f"自动做波波饼：已确认完工并收取 {started.quantity} 个小份波波饼")
                return started.quantity
            self.logger.warning("自动做波波饼：一键收取未确认收获弹窗，跳过记数")
            return 0
        except (TaskDisabledException, _BuildingExitFailed):
            cleanup = False
            raise
        finally:
            if cleanup and (may_be_in_detail or in_list):
                self._exit_building_ui(nav, may_be_in_detail=may_be_in_detail, in_list=in_list)

    def run(self):
        if self._sub_task_cfg("自动做波波饼") is True:
            try:
                self.make_bobo()
            except TaskDisabledException:
                raise
            except _BuildingExitFailed as exc:
                self.logger.error(f"自动做波波饼未能退出建筑界面，停止补餐桌：{exc}")
                raise
            except Exception as exc:
                self.logger.warning(f"自动做波波饼失败，继续补餐桌：{exc}")
        self.fill_table()
        if not self.ui_ensure(page_main):
            raise TaskDisabledException()
