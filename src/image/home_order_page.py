"""订单看板页面的纯画面兜底识别，坐标基于 1920×1080 客户区。"""

from __future__ import annotations

import numpy as np

from src.image.home_items import reference_frame
from src.image.home_order_board import board_row
from src.image.team_portraits import valid_frame

# 订单看板单帧只把完整落入首排或下排的卡片视为有效，与 _row 的等待区间一致。
# 同一排在实机中允许徽章中心有 1~3 px 抖动，按行带聚合列集合，不按精确整数 y 分组。
_BOARD_ROW_Y_BANDS = ((268, 346), (565, 622))


def _row_band_index(y: int) -> int | None:
    for index, (low, high) in enumerate(_BOARD_ROW_Y_BANDS):
        if low <= y <= high:
            return index
    return None


def home_order_board_visible(frame: np.ndarray | None) -> bool:
    """纯画面识别订单看板：同一有效行带内至少有两列订单卡片徽章可见。"""
    if not valid_frame(frame):
        return False
    try:
        cards = board_row(reference_frame(frame))
    except Exception:
        return False
    columns_by_band: dict[int, set[int]] = {}
    for card in cards:
        if card.x <= 0:
            continue
        band = _row_band_index(card.y)
        if band is not None:
            columns_by_band.setdefault(band, set()).add(card.x)
    return any(len(columns) >= 2 for columns in columns_by_band.values())
