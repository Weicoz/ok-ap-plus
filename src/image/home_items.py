"""家园物品图标、星级与画面坐标。"""

from functools import lru_cache

import cv2
import numpy as np

from src.data.home_buildings import ITEM_DIR


def reference_frame(frame):
    if frame.shape[:2] == (1080, 1920):
        return frame[:, :, :3]
    return cv2.resize(frame[:, :, :3], (1920, 1080), interpolation=cv2.INTER_AREA)


def crop(frame, left, top, right, bottom):
    h, w = frame.shape[:2]
    return frame[round(top * h) : round(bottom * h), round(left * w) : round(right * w)]


# 把各界面的标称星距归一到 12 像素。搜索区在五星两端和上下都留出一个星距以上。
_STAR_PITCH = 12
_STAR_RADIUS = 11
_SEARCH_X, _SEARCH_Y = 44, 18
_MIN_STAR_SCORE = 0.59


def _star_kernel(size: float):
    """倾斜四角星的亮芯和暗边，共用一个平滑的形状模型。"""
    r = _STAR_RADIUS
    y, x = np.mgrid[-r : r + 1, -r : r + 1].astype(np.float32) / size
    # 星尖相对竖直方向偏转约 22.5°，纵向略长。指数小于 1 使四边向内凹。
    u = np.abs(0.924 * x - 0.383 * y) / 0.52
    v = np.abs(0.383 * x + 0.924 * y) / 0.61
    distance = (u**0.8 + v**0.8) ** 1.25
    mask = np.clip((1.16 - distance) / 0.21, 0, 1)
    core = np.clip((0.98 - distance) / 0.58, 0, 1)
    # 掩码外的物品纹理不参与打分，掩码内去均值后亮芯为正、描边为负。
    core -= (core * mask).sum() / mask.sum()
    # 水平穿过星芯时，左右描边距中心约为该尺度的 35%。
    return core * mask / np.sqrt((core**2 * mask).sum()), mask, round(size * 0.35)


_STAR_KERNELS = tuple(_star_kernel(size) for size in (9, 11.5, 14, 17))


def _star_scores(strip):
    blue, green, red = cv2.split(strip[:, :, :3].astype(np.float32))
    # 蓝绿通道中亮芯和描边的中间亮度约为 200。限制深色背景的影响，
    # 用局部能量归一化，给平坦区域保留噪声底，避免微弱纹理产生高分。
    contrast = np.maximum((blue + green) * 0.5 - 200, -85)
    energy = contrast**2 + 9**2
    r = _STAR_RADIUS
    local = cv2.blur(contrast, (3, 3))
    scores = []
    for kernel, mask, offset in _STAR_KERNELS:
        response = cv2.matchTemplate(contrast, kernel, cv2.TM_CCORR)
        power = cv2.matchTemplate(energy, mask, cv2.TM_CCORR)
        # 星标和图标之间的浅色空隙也可能形成亮斑，要求两侧都有暗边。
        left = local[r:-r, r - offset : -r - offset]
        right = local[r:-r, r + offset : -r + offset]
        relief = local[r:-r, r:-r] - np.maximum(left, right)
        scores.append(response / np.sqrt(power) * np.clip((relief + 12) / 24, 0, 1))

    # 只在星芯附近软判定蓝白色。抗锯齿、压缩和缩放会把描边混进亮芯。
    cool = cv2.blur(blue - red, (3, 3))
    bright = cv2.blur(blue, (5, 5))
    weight = np.clip((cool + 20) / 25, 0, 1) * np.clip((bright - 170) / 45, 0, 1)
    return np.maximum.reduce(scores) * weight[r:-r, r:-r]


def item_grade(frame, x: int, y: int, pitch: float) -> int:
    """按 1920×1080 下的大致行中心和星距读取 1～5 星。无星或行不完整时返回 0。"""
    h, w = frame.shape[:2]
    sx, sy = w / 1920, h / 1080
    step = pitch / _STAR_PITCH
    rx, ry = _SEARCH_X + _STAR_RADIUS, _SEARCH_Y + _STAR_RADIUS
    # 直接在原帧采样，保留亚像素中心，避免先缩放整帧再取窄条截断星尖。
    transform = np.array([[sx * step, 0, sx * (x - rx * step) - 0.5], [0, sy * step, sy * (y - ry * step) - 0.5]])
    strip = cv2.warpAffine(frame, transform, (2 * rx + 1, 2 * ry + 1), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    scores = _star_scores(strip)
    _, best, _, (_, row) = cv2.minMaxLoc(scores)
    # 搜索边界上的最大值可能只是窗口外图案的一部分。
    if best < _MIN_STAR_SCORE or row in (0, scores.shape[0] - 1):
        return 0

    # 一颗星在多个尺度只能贡献一个峰。以最清晰的星定位整行，允许纸张轻微倾斜。
    peaks = cv2.dilate(scores, np.ones((9, 11), np.uint8))
    ys, xs = np.nonzero((scores == peaks) & (scores >= _MIN_STAR_SCORE))
    # 五星在约 3° 的倾角下，首尾高度差可达 3 个归一化像素。
    centers = np.sort(xs[np.abs(ys - row) <= 3])
    if not 1 <= len(centers) <= 5:
        return 0
    center = (centers[0] + centers[-1]) / 2
    if abs(center - _SEARCH_X) * step > 8.5:
        return 0
    # 允许整行缩放和偏移，但不能把中间缺星或间距不规则的行当成低星。
    gaps = np.diff(centers)
    if gaps.size and (gaps.min() < 8 or gaps.max() > 16 or np.ptp(gaps) > 3):
        return 0

    # 小星距下少了边上一星只会使行中心平移几像素。检查整行可见性，
    # 任何贯穿星列的黑边或纯白遮挡都不能当成星列自然结束。
    cx, cy = round(center) + _STAR_RADIUS, row + _STAR_RADIUS
    reach = round(2.75 * _STAR_PITCH)
    band = strip[cy - 5 : cy + 6, cx - reach : cx + reach + 1, :3]
    if (band.max(axis=(0, 2)) < 8).any() or (band.min(axis=(0, 2)) > 247).any():
        return 0
    return len(centers)


@lru_cache(maxsize=512)
def item_texture(path):
    image = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None or image.ndim != 3 or image.shape[2] != 4:
        raise ValueError(f"Invalid recipe texture: {path}")
    return image


@lru_cache(maxsize=512)
def item_template(path, side, *, gray=False, ignore_center=False):
    icon = cv2.resize(item_texture(path), (side, side), interpolation=cv2.INTER_AREA)
    mask = (icon[:, :, 3] > 230).astype(np.uint8)
    if ignore_center:
        # A padlock obscures the center of locked resonance cards.
        cv2.circle(mask, (side // 2, side // 2), round(side * 0.21), 0, -1)
    if not mask.any():
        raise ValueError(f"Empty opaque region in recipe texture: {path}")
    return (cv2.cvtColor(icon, cv2.COLOR_BGRA2GRAY) if gray else icon[:, :, :3].copy()), mask


def color_error(area, texture, mask, x, y):
    side = len(texture)
    region = area[y : y + side, x : x + side, :3]
    return cv2.norm(region, texture, cv2.NORM_L1, mask) / (3 * 255 * cv2.countNonZero(mask))


def detail_area(frame, placement):
    x, y, size = placement
    height, width = frame.shape[:2]
    cx, cy = round(x * width / 1920), round(y * height / 1080)
    radius = round((size // 2 + 8) * height / 1080)
    region = frame[cy - radius : cy + radius, cx - radius : cx + radius, :3]
    side = size // 2 + 8
    return cv2.resize(region, (side, side), interpolation=cv2.INTER_AREA)


def item_score(area, path):
    texture, mask = item_template(path, area.shape[0] - 8)
    scores = cv2.matchTemplate(area, texture, cv2.TM_CCOEFF_NORMED, mask=mask)
    # Masked normalization can produce NaN or infinity in flat areas.
    scores[~np.isfinite(scores) | (scores > 1.001)] = 0
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    return score - color_error(area, texture, mask, x, y)


def matches_collection_preview(frame, icon: str) -> bool:
    """The first item in the collection preview is fixed, unlike the harvest bubble."""
    return item_score(detail_area(frame, (350, 595, 80)), ITEM_DIR / icon) >= 0.70
