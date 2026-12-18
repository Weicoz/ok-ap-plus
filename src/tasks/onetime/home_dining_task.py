"""奇波餐桌自动补粮：只放入自制小份波波饼，严禁点击「一键添加」。"""

from __future__ import annotations

import re
import unicodedata
from contextlib import suppress

from ok import TaskDisabledException, WaitFailedException

from src.core.base_game_task import BaseGameTask
from src.data.home_buildings import HomeBuilding
from src.data.home_recipes import HOME_RECIPES, HomeRecipe
from src.data.page import page_home_restaurant, page_main
from src.home.buildings import BuildingNavigator
from src.home.production import ProductionPanel, RecipeNotFoundError
from src.home.reading import HomeReadError
from src.icons import Icons

# 奇波餐桌界面（1920x1080 实机核验）。
_SLOT_COUNT = 6
_SLOT_LABEL_BOX = (0.27, 0.62, 0.71, 0.68)
_CARD_LABEL_BOX = (0.17, 0.815, 0.82, 0.865)
_CARD_LABEL_X_RANGE = (0.17, 0.82)
_CARD_LABEL_Y_RANGE = (0.815, 0.865)
_CARD_LABEL_MAX_WIDTH = 0.09
_CARD_LABEL_MAX_HEIGHT = 0.05
_CARD_CLICK_Y = 0.88
# 右下角「一键添加」按钮。任何点击位置或候选框都不得进入该区域。
_ONE_CLICK_ADD_BOX = (0.825, 0.855, 0.885, 0.94)
# 自制小份波波饼实测饱腹值 +55 / +82；基础食材与材料为 +2 或更低。
BOBO_FULLNESS_MIN = 50

# 烹饪锅界面（1920x1080 实机核验）。
_BOBO_RECIPE_KEY = "small_popo_cake"
_POT_MAX_BOX = (0.855, 0.735, 0.89, 0.765)
_POT_START_BOX = (0.75, 0.825, 0.82, 0.86)
_POT_QUANTITY_BOX = (0.73, 0.735, 0.80, 0.78)
_POT_INGREDIENT_BOX = (0.65, 0.35, 0.73, 0.40)
_COLLECT_ALL_BOX = (0.035, 0.72, 0.085, 0.84)
_BOBO_SECONDS_PER_ITEM = 5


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


def parse_quantity(text: str) -> int | None:
    """解析烹饪锅数量输入框；只接受纯数字。"""
    normalized = normalize_text(text)
    if not normalized.isdecimal():
        return None
    value = int(normalized)
    return value if value <= 9999 else None


def parse_ingredient_owned(text: str) -> int | None:
    """解析原料计数「拥有/需求」，返回拥有数量。"""
    normalized = normalize_text(text).replace("⁄", "/").replace("∕", "/")
    match = re.fullmatch(r"(\d+)/(\d+)", normalized)
    if not match:
        return None
    return int(match.group(1))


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
        words = self.ocr(box=self.box_of_screen(*_SLOT_LABEL_BOX), frame=frame, threshold=0.35)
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

    def _bobo_cards(self, frame):
        """只返回能确认为自制波波饼的食物卡，按从左到右排序。"""
        if frame is None:
            return []
        words = self.ocr(box=self.box_of_screen(*_CARD_LABEL_BOX), frame=frame, threshold=0.35)
        matchers = self._patterns("dining_fullness")
        cards = []
        for word in words:
            fullness = parse_fullness(word.name, matchers)
            if fullness is None or fullness < BOBO_FULLNESS_MIN:
                continue
            if not self._valid_card_label(word):
                self.logger.warning(f"奇波餐桌跳过无法确认的食物卡：{word.name!r}，饱腹值 +{fullness}")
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

    def _open_cooking_building(
        self, nav: BuildingNavigator, buildings: tuple[HomeBuilding, ...]
    ) -> HomeBuilding | None:
        for page in range(nav.MAX_SCROLLS):
            if page and nav.scroll(down=True):
                break
            frame = nav.list_frame()
            for building in buildings:
                cards = nav.cards(building, frame)
                if cards:
                    nav.open(building, next(iter(cards.values())))
                    return building
        return None

    def _select_bobo_recipe(self, panel: ProductionPanel, recipe: HomeRecipe) -> bool:
        try:
            panel.open_recipe(panel.next_frame(), recipe)
        except (HomeReadError, RecipeNotFoundError, WaitFailedException):
            return False
        return True

    def _read_quantity(self):
        last_frame = None
        for frame in self.loop(3, raise_if_time_out=False):
            last_frame = frame
            if frame is None:
                self.sleep(0.15)
                continue
            words = self.ocr(box=self.box_of_screen(*_POT_QUANTITY_BOX), frame=frame, threshold=0.35)
            if len(words) == 1 and (quantity := parse_quantity(words[0].name)) is not None:
                return quantity, frame
            self.sleep(0.15)
        return None, last_frame

    def _read_ingredient_owned(self, frame):
        if frame is None:
            return None
        words = self.ocr(box=self.box_of_screen(*_POT_INGREDIENT_BOX), frame=frame, threshold=0.35)
        for word in words:
            if (owned := parse_ingredient_owned(word.name)) is not None:
                return owned
        return None

    def _wait_started(self, owned_before: int) -> bool:
        for frame in self.loop(4, raise_if_time_out=False):
            if frame is None:
                self.sleep(0.2)
                continue
            owned_after = self._read_ingredient_owned(frame)
            if owned_after is not None and owned_after < owned_before:
                return True
            self.sleep(0.2)
        return False

    def make_bobo(self) -> int:
        """用烹饪锅把现有金麦做成小份波波饼并收取，返回确认开始生产的数量。"""
        recipe = HOME_RECIPES[_BOBO_RECIPE_KEY]
        nav = BuildingNavigator(self)
        in_list = False
        in_detail = False
        cancelled = False
        try:
            try:
                nav.ensure_list()
            except WaitFailedException:
                self.logger.warning("自动做波波饼：未能打开烹饪锅，跳过")
                return 0
            in_list = True
            try:
                building = self._open_cooking_building(nav, recipe.buildings)
            except WaitFailedException:
                building = None
            if building is None:
                self.logger.warning("自动做波波饼：未能打开烹饪锅，跳过")
                return 0
            in_detail = True
            panel = ProductionPanel(nav, building)
            if not self._select_bobo_recipe(panel, recipe):
                self.logger.warning("自动做波波饼：未选中「小份波波饼」配方，跳过")
                return 0
            self.click(self.box_of_screen(*_POT_MAX_BOX))
            self.sleep(0.3)
            quantity, frame = self._read_quantity()
            if not quantity:
                self.logger.warning("自动做波波饼：点击 MAX 后未读到有效生产数量，取消开始生产")
                return 0
            owned_before = self._read_ingredient_owned(frame)
            self.click(self.box_of_screen(*_POT_START_BOX))
            if owned_before is not None and not self._wait_started(owned_before):
                self.logger.warning("自动做波波饼：开始生产后未确认金麦扣减，停止等待与收取")
                return 0
            wait_seconds = quantity * _BOBO_SECONDS_PER_ITEM + 2
            self.logger.info(f"自动做波波饼：已开始制作 {quantity} 个，等待 {wait_seconds} 秒后收取")
            for _ in self.loop(wait_seconds, yield_frame=False, raise_if_time_out=False):
                self.sleep(1)
            try:
                nav.close()
            except WaitFailedException:
                self.logger.warning("自动做波波饼：未能返回建筑管理，跳过一键收取")
                return 0
            in_detail = False
            self.click(self.box_of_screen(*_COLLECT_ALL_BOX))
            self.sleep(1.5)
            self.logger.info(f"自动做波波饼：已收取 {quantity} 个小份波波饼")
            return quantity
        except TaskDisabledException:
            cancelled = True
            raise
        finally:
            if not cancelled:
                if in_detail:
                    with suppress(WaitFailedException):
                        nav.close()
                        in_detail = False
                if in_list and not in_detail:
                    with suppress(WaitFailedException):
                        nav.leave_list()

    def run(self):
        if self._sub_task_cfg("自动做波波饼") is True:
            try:
                self.make_bobo()
            except TaskDisabledException:
                raise
            except Exception as exc:
                self.logger.warning(f"自动做波波饼失败，继续补餐桌：{exc}")
        self.fill_table()
        if not self.ui_ensure(page_main):
            raise TaskDisabledException()
