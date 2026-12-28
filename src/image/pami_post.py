"""帕米邮局单帧识别。坐标基于 1920×1080，信封随动画移动。"""

import cv2
import numpy as np

from src.image.combat_hud import hud_crop

TAB_ROWS = (378, 490, 601)


def _white(image, level=200):
    return cv2.countNonZero(cv2.inRange(image, (level, level, level), (255, 255, 255)))


def _badges(frame, left, top, right, bottom):
    """红菱形中间有白色感叹号。信封上的标记会随头像一起倾斜。"""
    roi = hud_crop(frame, left, top, right, bottom)
    # 红点的蓝绿通道接近，避免与背后的橙色木栏连成一个大色块。
    red = cv2.inRange(roi, (76, 77, 211), (155, 156, 255))
    red &= cv2.absdiff(roi[:, :, 0], roi[:, :, 1]) < 22
    for x, y, w, h, area in cv2.connectedComponentsWithStats(red)[2][1:]:
        if not (9 <= w <= 25 and 8 <= h <= 25 and abs(w - h) <= 6 and area >= 44):
            continue
        cx, cy = int(x + w // 2), int(y + h // 2)
        if _white(roi[cy - 4 : cy + 5, cx - 4 : cx + 5], 174) >= 4:
            yield left + cx, top + cy


def more_badge(frame):
    return any(_badges(frame, 966, 968, 1010, 1017))


def more_visible(frame):
    # 邮局、心愿清单、客服三个图标和底部蓝色返回键。
    back = hud_crop(frame, 934, 980, 986, 1025)
    return cv2.countNonZero(cv2.inRange(back, (180, 150, 35), (255, 255, 185))) > 120 and all(
        130 < _white(hud_crop(frame, x - 20, 560, x + 20, 609)) < 900 for x in (763, 960, 1155)
    )


def post_badge(frame):
    return any(_badges(frame, 768, 530, 815, 581))


def selected_tab(frame):
    """三枚信箱图标中，仅选中项为亮白色。"""
    if _white(hud_crop(frame, 1845, 25, 1892, 67)) < 130:
        return None
    selected = []
    for y in TAB_ROWS:
        icon = hud_crop(frame, 65, y - 19, 110, y + 19)
        # 其他页面的浅色渐变也能通过亮度检查，三处都必须有图标轮廓。
        if _white(icon, 110) < 320 or cv2.countNonZero(cv2.Canny(icon, 60, 130)) < 100:
            return None
        if _white(icon, 214) > 265:
            selected.append(y)
    return selected[0] if len(selected) == 1 else None


def unread_tabs(frame):
    return [y for y in TAB_ROWS if any(_badges(frame, 145, y - 39, 194, y + 10))]


def first_envelope(frame):
    return min(_badges(frame, 315, 690, 1760, 981), default=None)


def letter_visible(frame):
    # 左上角邮筒、右上角返回箭头和展开的信纸。
    return (
        _white(hud_crop(frame, 50, 25, 82, 68)) > 210
        and _white(hud_crop(frame, 1847, 25, 1892, 68)) > 90
        and _white(hud_crop(frame, 620, 255, 1720, 884)[::8, ::8]) > 7600
        and _white(hud_crop(frame, 700, 310, 1650, 540)[::5, ::5], 232) > 4300
    )


def first_topic(frame):
    return next(_badges(frame, 360, 303, 410, 987), None)


def unread_body(frame):
    return any(_badges(frame, 1717, 200, 1766, 689))


def first_reply(frame):
    """选项数会改变按钮位置。取信纸下方第一条独立白色按钮，排除已回复的整张白色信笺。"""
    strip = hud_crop(frame, 710, 656, 960, 946)
    bright = (strip[:, :, 0] > 237).mean(axis=1) > 0.85
    edges = np.flatnonzero(np.diff(bright.astype(np.int8), prepend=0, append=0))
    for start, end in edges.reshape(-1, 2):
        if 39 <= end - start <= 60 and start > 0 and end < len(strip):
            y = 656 + int((start + end) // 2)
            label = hud_crop(frame, 1000, y - 13, 1360, y + 13)
            if np.count_nonzero(label[:, :, 0] < 185) > 30:
                return y
    return None
