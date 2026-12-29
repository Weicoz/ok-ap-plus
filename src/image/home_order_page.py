"""订单看板页面的纯画面兜底识别，坐标基于 1920×1080 客户区。"""

from __future__ import annotations

import numpy as np

from src.image.home_items import reference_frame
from src.image.home_order_board import Card, board_row
from src.image.team_portraits import valid_frame

# 订单看板单帧只把完整落入首排或下排的卡片视为有效，与 _row 的等待区间一致。
# 行带只作候选过滤；同一排在实机中允许徽章中心有 1~3 px 抖动，
# 同带内再按 ±5 px 邻域聚类列集合，避免跨排卡片被聚成同一排。
_BOARD_ROW_Y_BANDS = ((268, 346), (565, 622))
_SAME_ROW_Y_TOLERANCE = 5


def _row_band_index(y: int) -> int | None:
    for index, (low, high) in enumerate(_BOARD_ROW_Y_BANDS):
        if low <= y <= high:
            return index
    return None


def _cluster_has_two_columns(cards: list[Card], tolerance: int = _SAME_ROW_Y_TOLERANCE) -> bool:
    for anchor in cards:
        columns = {card.x for card in cards if abs(card.y - anchor.y) <= tolerance}
        if len(columns) >= 2:
            return True
    return False


def home_order_board_visible(frame: np.ndarray | None) -> bool:
    """纯画面识别订单看板：同一有效行带的小容差 y 簇内至少有两列订单卡片徽章可见。"""
    if not valid_frame(frame):
        return False
    try:
        cards = board_row(reference_frame(frame))
    except Exception:
        return False
    cards_by_band: dict[int, list[Card]] = {}
    for card in cards:
        if card.x <= 0:
            continue
        band = _row_band_index(card.y)
        if band is not None:
            cards_by_band.setdefault(band, []).append(card)
    return any(_cluster_has_two_columns(band_cards) for band_cards in cards_by_band.values())
