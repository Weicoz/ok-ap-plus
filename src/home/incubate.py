"""孵化桩补蛋。同一颗蛋的选择和开工逐帧核实，确认空位减少后再选下一颗。"""

import re

from ok import WaitFailedException

from src.home.hatch import HatchCollector
from src.home.production import IDLE_SLOT_BOX, QUEUE_CAPACITY, count_idle_slots
from src.home.reading import clean
from src.image.home_buildings import matches_building_detail
from src.image.home_hatch import Egg, has_card_cost, scroll_position, visible_eggs
from src.image.home_items import crop
from src.image.stability import changed_pixel_ratio, stability_sample
from src.interaction.cloud_game import cloud_scroll_budget

_EGG_BOOK_BOX = (0.268, 0.156, 0.630, 0.870)


class _EggPreviewTimeout(WaitFailedException):
    """仅用于未提交孵化操作的选蛋预览超时。"""


class HatchIncubator(HatchCollector):
    MAX_EGG_SCROLLS = 18
    SETTLE_MAX_RATIO = 0.02

    def __init__(self, task, *, include_special: bool = False):
        super().__init__(task)
        self.include_special = include_special
        self.started = 0
        self._occupied_prefix = 0

    def _on_station(self, frame) -> bool:
        return self._queue_settled(frame) and matches_building_detail(frame, self.building)

    def _frames(self, time_out: float):
        """正常沿用原超时；遇到危机讨伐通知遮挡时在总上限内等待通知消失后重新计时。"""
        grace = self.nav.NOTICE_GRACE_SECONDS
        used_grace = 0.0
        while True:
            yielded = 0
            saw_notice = False
            notice_start = None
            for frame in self.task.loop(time_out, raise_if_time_out=False):
                yielded += 1
                if frame is not None and self._notice_visible(frame):
                    if notice_start is None:
                        notice_start = self.task.active_time()
                    saw_notice = True
                    yield frame
                    self.task.sleep(0.2)
                    continue
                if notice_start is not None:
                    used_grace += max(0.0, self.task.active_time() - notice_start)
                    notice_start = None
                yield frame
            if notice_start is not None:
                used_grace += max(0.0, self.task.active_time() - notice_start)
            if not yielded or not saw_notice or used_grace >= grace:
                return

    @staticmethod
    def _shelf_snapshot(frame, *, require_eggs: bool = False):
        eggs = tuple(visible_eggs(frame))
        scroll = scroll_position(frame)
        # 刚开工或收蛋重排时会短暂出现空白书页，不能作为稳态画面。
        if not eggs and (scroll is not None or require_eggs):
            return None
        book = stability_sample(crop(frame, *_EGG_BOOK_BOX))
        slots = stability_sample(crop(frame, *IDLE_SLOT_BOX))
        return eggs, scroll, book, slots

    def _shelf_settled(self, previous, current) -> bool:
        if previous is None or current is None:
            return False
        prev_eggs, prev_scroll, prev_book, prev_slots = previous
        eggs, scroll, book, slots = current
        return (
            eggs == prev_eggs
            and scroll == prev_scroll
            and changed_pixel_ratio(prev_book, book) < self.SETTLE_MAX_RATIO
            and changed_pixel_ratio(prev_slots, slots) < self.SETTLE_MAX_RATIO
        )

    def process_building(self) -> None:
        super().process_building()
        # 只有本桩的蛋移到最前面。去掉本桩状态条和不孵的特殊蛋后，之前顺序放入的蛋仍占据列表前部。
        self._occupied_prefix = self.started
        frame, free = self._queue(min_free=self.claimed) if self.claimed else self._queue()
        for _ in range(free):
            if not (egg := self._select_next(frame, free)):
                break
            frame, free = self._queue(after_start=free, egg=egg)
            self.started += 1
            self.task.logger.info(f"自动孵蛋：已放入 {self.started} 颗，本桩剩余 {free} 个空位")

    def _queue(
        self,
        *,
        after_start: int | None = None,
        egg: Egg | None = None,
        min_free: int = 0,
        require_eggs: bool = False,
    ):
        """空位连续两帧恰好减少一个才记账，待蛋架与空位停稳后再返回。出现消耗弹窗或空位变化后不再点开始。"""
        task = self.task
        ctx = vars(task).get("queue_context")
        previous = None
        prev_shelf = None
        confirmed_start = False
        submitted = False
        dialog_seen = False
        confirmations = 0
        start_at = check_at = confirm_at = 0.0
        observe_only = False
        for frame in self._frames(10):
            if frame is None:
                previous = None
                prev_shelf = None
                if dialog_seen and (confirmations or observe_only):
                    observe_only = True
                continue
            if task.is_loading_screen(frame) or self._notice_visible(frame):
                previous = None
                prev_shelf = None
                if dialog_seen:
                    observe_only = True
                continue

            # 弹窗淡出时可能同时看见队列。空位变化立即停止输入，等弹窗消失后再核实结果。
            free = count_idle_slots(task, frame) if self._on_station(frame) else None
            if after_start is not None and free is not None and free != after_start:
                observe_only = True
            action = task.confirm_dialog_action(frame) if submitted else None
            if action is not None:
                dialog_seen = True
                previous = None
                prev_shelf = None
                if observe_only:
                    continue
                if confirmations and action != "confirm":
                    observe_only = True
                    continue
                if action == "ambiguous":
                    continue
                now = task.active_time()
                if action == "confirm" and now >= confirm_at:
                    if task.handle_confirm(frame):
                        confirmations += 1
                        observe_only = confirmations == 2
                    confirm_at = task.active_time() + 1.5
                elif action == "checkbox" and now >= check_at:
                    task.handle_confirm(frame)
                    check_at = task.active_time() + 0.5
                continue

            if dialog_seen and (confirmations or observe_only):
                observe_only = True
            if free is None:
                previous = None
                prev_shelf = None
                task.sleep(0.12)
                continue
            if after_start is None:
                if free < min_free:
                    previous = None
                    prev_shelf = None
                    task.sleep(0.12)
                    continue
                shelf = self._shelf_snapshot(frame, require_eggs=require_eggs)
                if shelf is None:
                    previous = None
                    prev_shelf = None
                    task.sleep(0.12)
                    continue
                if free == previous and self._shelf_settled(prev_shelf, shelf):
                    return frame, free
                previous = free
                prev_shelf = shelf
                task.sleep(0.12)
                continue
            if submitted and free == after_start - 1:
                shelf = self._shelf_snapshot(frame) if free > 0 else None
                if free == previous:
                    confirmed_start = True
                    if ctx:
                        ctx.pending_review = ""
                    if free == 0 or self._shelf_settled(prev_shelf, shelf):
                        return frame, free
                previous = free
                prev_shelf = shelf
                task.sleep(0.12)
                continue
            prev_shelf = None
            if (
                free == previous
                and egg is not None
                and not dialog_seen
                and free == after_start
                and not observe_only
                and task.active_time() >= start_at
                and self._ready(frame, egg)
            ):
                if task.click(0.82, 0.838, after_sleep=0) is not False:
                    submitted = True
                    if ctx:
                        ctx.pending_review = task.tr("未能确认孵化已开始，已停止放入奇波蛋。")
                start_at = task.active_time() + 1.5
                continue
            previous = free
            task.sleep(0.12)
        if after_start is not None and not confirmed_start:
            raise WaitFailedException(task.tr("未能确认孵化已开始，已停止放入奇波蛋。"))
        raise WaitFailedException(task.tr("无法确认孵化桩的空位。"))

    def _scroll_eggs(self, position, free, *, top=False):
        attempts = 0
        ticks = 100 if top else -12
        timeout = 5 + cloud_scroll_budget(self.task, ticks, 3)
        for frame in self._frames(timeout):
            if frame is None or not self._on_station(frame) or self._notice_visible(frame):
                continue
            if count_idle_slots(self.task, frame) != free:
                continue
            current = scroll_position(frame)
            if current is None:
                continue
            if current <= 3 if top else current > position + 3:
                return frame
            if not top and attempts >= 3:
                return None
            self.task.scroll_relative(0.44, 0.49, ticks, after_sleep=0.4)
            attempts += 1
        raise WaitFailedException(self.task.tr("无法确认孵化桩的空位。"))

    def _select_next(self, frame, free: int) -> Egg | None:
        # 领完最后一颗或刚开工刷新时，左侧空位可能先于蛋架稳定。只在尚未提交时重新读一次列表。
        prefix = self._occupied_prefix
        if not visible_eggs(frame) and free < QUEUE_CAPACITY:
            frame, current_free = self._queue(min_free=free, require_eggs=True)
            if current_free != free:
                raise _EggPreviewTimeout(self.task.tr("未能确认选中的奇波蛋可以孵化。"))
        try:
            return self._scan_eggs(frame, free)
        except _EggPreviewTimeout:
            self.task.logger.warning("自动孵蛋：选蛋预览超时，重新核对空位和蛋架一次")
            fresh, current_free = self._queue()
            if current_free != free:
                raise
            self._occupied_prefix = prefix
            return self._scan_eggs(fresh, free)

    def _scan_eggs(self, frame, free: int) -> Egg | None:
        if (position := scroll_position(frame)) is not None and position > 3:
            frame = self._scroll_eggs(position, free, top=True)
        for page in range(self.MAX_EGG_SCROLLS + 1):
            position = scroll_position(frame)
            eggs = [e for e in visible_eggs(frame) if not e.busy and (self.include_special or not e.special)]
            for egg in eggs[self._occupied_prefix if page == 0 else 0 :]:
                if self._preview(egg, free):
                    return egg
                if page == 0:
                    self._occupied_prefix += 1
            if position is None or page == self.MAX_EGG_SCROLLS:
                break
            frame = self._scroll_eggs(position, free)
            if frame is None:
                break
        return None

    def _matched_text(self, frame, area, key):
        boxes = self.task.ocr(*area, frame=frame, threshold=0.6)
        text = clean("".join(b.name for b in boxes))
        if any(re.search(p, text) for p in self.task.lang.home_production.matchers_for_all_locales(key)):
            return text
        return None

    def _ready(self, frame, egg):
        return (
            any(
                e.selected
                and not e.busy
                and e.x == egg.x
                and abs(e.y - egg.y) < 4
                and e.special == egg.special
                and (self.include_special or not e.special)
                for e in visible_eggs(frame)
            )
            and has_card_cost(frame)
            and self._matched_text(frame, (0.774, 0.811, 0.875, 0.864), "start_hatching") is not None
        )

    def _preview(self, egg: Egg, free: int) -> bool:
        """只在仍能定位到原格时点选，等到右页也显示可开工。"""
        task = self.task
        for frame in self._frames(4):
            if frame is None or not self._on_station(frame) or self._notice_visible(frame):
                continue
            if count_idle_slots(task, frame) != free:
                continue
            current = next((e for e in visible_eggs(frame) if e.x == egg.x and abs(e.y - egg.y) < 4), None)
            if current is None or current.special != egg.special:
                continue
            if current.busy or (current.special and not self.include_special):
                return False
            if not current.selected:
                task.click(current.x / 1920, current.y / 1080, after_sleep=0.35)
            elif not has_card_cost(frame):
                return False
            elif self._ready(frame, egg):
                return True
            task.sleep(0.12)
        task.logger.warning(f"自动孵蛋：预览超时，目标格 ({egg.x}, {egg.y})，特殊标志 {egg.special}，空位 {free}")
        raise _EggPreviewTimeout(task.tr("未能确认选中的奇波蛋可以孵化。"))
