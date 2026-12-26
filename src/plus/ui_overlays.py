"""已知非消费过渡/弹窗的安全关闭 helpers（plus 层导航加固）。

当前严格覆盖三类已由检测器/双重约束确认、点击不会消费资源或提交操作的弹窗：
- 家园升级弹窗（复用 ``src.home.harvest.find_levelup_popup`` 模板检测，点击空白安全区）；
- 元素微粒存储上限已满警告框（警告正文模板命中后，再用单次 OCR 确认 ``取消`` 与 ``确认``
  两个按钮唯一且同行并位于正文下方，仅点击 ``取消``）；
- 家园收获结果页右上角关闭叉（复用 ``BaseGameTask.find_panel_close_button``，
  含灰度亮度门槛与收获结果页固定位置校验，遮罩下压暗的底层关闭叉及警告框自带关闭叉不点）。

元素微粒上限弹窗的安全语义：
- 正文提示“部分元素微粒存储上限已满，是否仍要领取？只能领取未达到存储上限的元素微粒”。
- ``确认`` 表示“仍要领取”，会提交领取结算，可能触发溢出处理或后续资源变化，不在自动化
  授权范围内；``取消`` 只放弃本次领取，不扣除货币/道具、不提交领取或购买，满足零消费红线。
- 仅当正文模板与 OCR 按钮布局双重约束全部满足时才允许点击 ``取消``；任一约束不满足、
  按钮不唯一或尝试次数达到上限时一律不点击并保持 Fail-Closed，由调用方继续按原超时/
  未知页失败，同时记录结构化脱敏诊断字段。

未知界面一律返回 False，由调用方保持 Fail-Closed。
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from typing import Any

from ok import Logger
from ok.task.exceptions import FinishedException, TaskDisabledException

from src.data.lang import get_lang_accessor

logger = Logger.get_logger(__name__)

OVERLAY_CLICK_INTERVAL = 0.5
_CONTROL_EXCEPTIONS = (TaskDisabledException, FinishedException)

ELEMENT_PARTICLE_CAP_OPERATOR = "element_particle_cap_cancel"
ELEMENT_PARTICLE_CAP_TEMPLATE_OPERATOR = "element_particle_cap_template"
ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS = 3
ELEMENT_PARTICLE_CAP_MISS_RESET_FRAMES = 3

_ELEMENT_PARTICLE_CAP_TEMPLATE_REGION = (0.32, 0.38, 0.68, 0.60)
_ELEMENT_PARTICLE_CAP_TEMPLATE_THRESHOLD = 0.78
_ELEMENT_PARTICLE_CAP_BUTTON_REGION = (0.42, 0.57, 0.75, 0.66)
_ELEMENT_PARTICLE_CAP_OCR_THRESHOLD = 0.8
_ELEMENT_PARTICLE_CAP_BUTTON_ROW_TOLERANCE = 0.04
_HARVEST_RESULT_CROSS_REGION = (0.88, 0.15, 0.998, 0.34)

_FAIL_CLOSED = object()


@dataclass(frozen=True)
class _OverlayProbe:
    target: Any | None
    diagnostic: dict[str, Any]


def begin_transient_overlay_navigation(task: Any) -> None:
    """开始一次导航时重置诊断字段，保留同一弹窗的失败重试计数。"""
    try:
        task._plus_overlay_last_diagnostic = {"overlay_hit": "none", "overlay_reason": "none"}
        task._plus_overlay_fail_closed_signature = None
    except Exception:
        logger.debug("transient overlay navigation state reset skipped")


def reset_transient_overlay_state(task: Any) -> None:
    """到达目标页后清空弹窗重试计数与诊断，避免影响下一段导航。"""
    try:
        task._plus_element_particle_cap_attempts = []
        task._plus_element_particle_cap_misses = 0
        task._plus_overlay_last_diagnostic = {"overlay_hit": "none", "overlay_reason": "none"}
        task._plus_overlay_fail_closed_signature = None
    except Exception:
        logger.debug("transient overlay state reset skipped")


def transient_overlay_diagnostics(task: Any) -> dict[str, str]:
    """返回可直接写入脱敏诊断日志的弹窗命中算子字段。"""
    state = getattr(task, "_plus_overlay_last_diagnostic", None)
    if not isinstance(state, dict):
        state = {}
    return {
        "overlay_hit": str(state.get("overlay_hit", "none")),
        "overlay_reason": str(state.get("overlay_reason", "none")),
    }


def _set_diagnostic(task: Any, *, hit: str, reason: str, fields: dict[str, Any] | None = None) -> dict[str, Any]:
    state = getattr(task, "_plus_overlay_last_diagnostic", None)
    diagnostic = dict(state) if isinstance(state, dict) else {}
    diagnostic["overlay_hit"] = hit
    diagnostic["overlay_reason"] = reason
    if fields:
        diagnostic.update(fields)
    try:
        task._plus_overlay_last_diagnostic = diagnostic
    except Exception:
        logger.debug("transient overlay diagnostic state update skipped")
    return diagnostic


def _warn_fail_closed(task: Any, diagnostic: dict[str, Any]) -> None:
    signature = (
        diagnostic.get("overlay_hit"),
        diagnostic.get("overlay_reason"),
        bool(diagnostic.get("template_hit")),
        bool(diagnostic.get("ocr_cancel")),
        bool(diagnostic.get("ocr_confirm")),
    )
    if getattr(task, "_plus_overlay_fail_closed_signature", None) == signature:
        return
    with contextlib.suppress(Exception):
        task._plus_overlay_fail_closed_signature = signature
    logger.warning(
        "Transient overlay fail-closed: "
        f"operator={ELEMENT_PARTICLE_CAP_OPERATOR} "
        f"template_hit={bool(diagnostic.get('template_hit'))} "
        f"ocr_cancel={bool(diagnostic.get('ocr_cancel'))} "
        f"ocr_confirm={bool(diagnostic.get('ocr_confirm'))} "
        f"reason={diagnostic.get('overlay_reason', 'unknown')}"
    )


def _can_detect(task: Any, frame: Any) -> bool:
    if frame is None or not hasattr(frame, "shape"):
        return False
    shape = getattr(frame, "shape", None)
    if not isinstance(shape, tuple) or len(shape) < 2:
        return False
    executor = getattr(task, "executor", None)
    return getattr(executor, "feature_set", None) is not None


def _label_matchers(task: Any, key: str) -> list[Any]:
    lang = getattr(task, "lang", None)
    if lang is None:
        lang = get_lang_accessor(task)
    module = getattr(lang, "example", None)
    matchers_for_all_locales = getattr(module, "matchers_for_all_locales", None)
    if not callable(matchers_for_all_locales):
        return []
    return list(matchers_for_all_locales(key))


def _matches_label(name: Any, matchers: list[Any]) -> bool:
    if not isinstance(name, str):
        return False
    return any(
        (isinstance(matcher, str) and name == matcher) or (isinstance(matcher, re.Pattern) and re.search(matcher, name))
        for matcher in matchers
    )


def _ocr_button_region(task: Any, frame: Any) -> list[Any]:
    boxes = task.ocr(
        *_ELEMENT_PARTICLE_CAP_BUTTON_REGION,
        frame=frame,
        threshold=_ELEMENT_PARTICLE_CAP_OCR_THRESHOLD,
        target_height=1080,
    )
    return list(boxes or [])


def _split_button_boxes(
    boxes: list[Any], cancel_matchers: list[Any], confirm_matchers: list[Any]
) -> tuple[list[Any], list[Any]]:
    cancel_boxes = [box for box in boxes if _matches_label(getattr(box, "name", None), cancel_matchers)]
    confirm_boxes = [box for box in boxes if _matches_label(getattr(box, "name", None), confirm_matchers)]
    return cancel_boxes, confirm_boxes


def _validate_button_pair(
    frame: Any, template_match: Any, cancel_boxes: list[Any], confirm_boxes: list[Any]
) -> tuple[Any | None, str, dict[str, Any]]:
    fields = {"template_hit": True, "ocr_cancel": bool(cancel_boxes), "ocr_confirm": bool(confirm_boxes)}
    if not cancel_boxes:
        return None, "missing_cancel_label", fields
    if len(cancel_boxes) > 1:
        return None, "ambiguous_cancel_label", fields
    if not confirm_boxes:
        return None, "missing_confirm_label", fields
    if len(confirm_boxes) > 1:
        return None, "ambiguous_confirm_label", fields
    cancel, confirm = cancel_boxes[0], confirm_boxes[0]
    cancel_x, cancel_y = cancel.center()
    confirm_x, confirm_y = confirm.center()
    frame_height, frame_width = float(frame.shape[0]), float(frame.shape[1])
    template_bottom = float(template_match.y) + float(template_match.height)
    if cancel_x >= confirm_x:
        return None, "button_order_invalid", fields
    if abs(cancel_y - confirm_y) > max(frame_height * _ELEMENT_PARTICLE_CAP_BUTTON_ROW_TOLERANCE, 8.0):
        return None, "button_row_invalid", fields
    if cancel_y <= template_bottom or confirm_y <= template_bottom:
        return None, "button_position_invalid", fields
    if not (0 < cancel_x < frame_width and 0 < cancel_y < frame_height):
        return None, "button_position_invalid", fields
    return cancel, "matched", {**fields, "overlay_hit": ELEMENT_PARTICLE_CAP_OPERATOR, "overlay_reason": "matched"}


def _probe_element_particle_cap(task: Any, frame: Any) -> _OverlayProbe | None:
    from src.data.feature_list import FeatureList

    try:
        template_match = task.find_one(
            FeatureList.element_particle_cap_warning,
            box=task.box_of_screen(*_ELEMENT_PARTICLE_CAP_TEMPLATE_REGION),
            frame=frame,
            threshold=_ELEMENT_PARTICLE_CAP_TEMPLATE_THRESHOLD,
        )
    except _CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        logger.debug(f"element_particle_cap template probe skipped: {type(exc).__name__}: {exc}")
        return None
    if template_match is None:
        return None

    template_fields: dict[str, Any] = {
        "template_hit": True,
        "ocr_cancel": False,
        "ocr_confirm": False,
        "overlay_hit": ELEMENT_PARTICLE_CAP_TEMPLATE_OPERATOR,
        "overlay_reason": "missing_label_matchers",
    }
    cancel_matchers = _label_matchers(task, "cancel_button")
    confirm_matchers = _label_matchers(task, "confirm_button")
    if not cancel_matchers or not confirm_matchers:
        return _OverlayProbe(target=None, diagnostic=template_fields)

    try:
        boxes = _ocr_button_region(task, frame)
    except _CONTROL_EXCEPTIONS:
        raise
    except Exception as exc:
        logger.debug(f"element_particle_cap OCR probe failed: {type(exc).__name__}: {exc}")
        return _OverlayProbe(
            target=None,
            diagnostic={**template_fields, "overlay_reason": "ocr_error"},
        )
    cancel_boxes, confirm_boxes = _split_button_boxes(boxes, cancel_matchers, confirm_matchers)
    target, reason, fields = _validate_button_pair(frame, template_match, cancel_boxes, confirm_boxes)
    if target is None:
        return _OverlayProbe(
            target=None,
            diagnostic={
                **fields,
                "overlay_hit": ELEMENT_PARTICLE_CAP_TEMPLATE_OPERATOR,
                "overlay_reason": reason,
            },
        )
    return _OverlayProbe(target=target, diagnostic=fields)


def _cap_attempts(task: Any) -> list[float]:
    attempts = getattr(task, "_plus_element_particle_cap_attempts", None)
    if not isinstance(attempts, list):
        return []
    return [value for value in attempts if isinstance(value, (int, float))]


def _note_element_particle_cap_hit(task: Any) -> None:
    try:
        task._plus_element_particle_cap_misses = 0
    except Exception:
        logger.debug("element particle cap hit state update skipped")


def _note_element_particle_cap_miss(task: Any) -> None:
    misses = getattr(task, "_plus_element_particle_cap_misses", 0)
    if not isinstance(misses, int) or misses < 0:
        misses = 0
    misses += 1
    try:
        task._plus_element_particle_cap_misses = misses
        if misses >= ELEMENT_PARTICLE_CAP_MISS_RESET_FRAMES:
            task._plus_element_particle_cap_attempts = []
            task._plus_element_particle_cap_misses = 0
    except Exception:
        logger.debug("element particle cap miss state update skipped")


def _element_particle_cap_attempt_allowed(task: Any, now: float) -> bool:
    attempts = _cap_attempts(task)
    if len(attempts) < ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS:
        return True
    diagnostic = _set_diagnostic(
        task,
        hit=ELEMENT_PARTICLE_CAP_OPERATOR,
        reason="attempt_limit",
        fields={"template_hit": True, "ocr_cancel": True, "ocr_confirm": True},
    )
    _warn_fail_closed(task, diagnostic)
    return False


def _record_element_particle_cap_attempt(task: Any, now: float) -> None:
    attempts = _cap_attempts(task)
    attempts.append(now)
    try:
        task._plus_element_particle_cap_attempts = attempts
    except Exception:
        logger.debug("element particle cap attempt record skipped")


def _is_harvest_result_close_cross(frame: Any, cross: Any) -> bool:
    center = getattr(cross, "center", None)
    if not callable(center):
        return False
    x, y = center()
    frame_height, frame_width = float(frame.shape[0]), float(frame.shape[1])
    if frame_width <= 0 or frame_height <= 0:
        return False
    left, top, right, bottom = _HARVEST_RESULT_CROSS_REGION
    return left <= x / frame_width <= right and top <= y / frame_height <= bottom


def _handle_element_particle_cap_probe(
    task: Any, frame: Any, probe: _OverlayProbe | None
) -> tuple[str, Any] | object | None:
    if probe is None:
        _note_element_particle_cap_miss(task)
        return None
    _note_element_particle_cap_hit(task)
    if probe.target is None:
        diagnostic = _set_diagnostic(
            task,
            hit=str(probe.diagnostic.get("overlay_hit", ELEMENT_PARTICLE_CAP_TEMPLATE_OPERATOR)),
            reason=str(probe.diagnostic.get("overlay_reason", "unknown")),
            fields=probe.diagnostic,
        )
        _warn_fail_closed(task, diagnostic)
        return _FAIL_CLOSED
    _set_diagnostic(
        task,
        hit=ELEMENT_PARTICLE_CAP_OPERATOR,
        reason="matched",
        fields=probe.diagnostic,
    )
    return ELEMENT_PARTICLE_CAP_OPERATOR, probe.target


def _detect_overlay(task: Any, frame: Any) -> tuple[str, Any] | object | None:
    from src.home.harvest import find_levelup_popup

    try:
        if find_levelup_popup(task, frame) is not None:
            safe_box = getattr(task, "safe_box", None)
            if safe_box is not None:
                _set_diagnostic(task, hit="home_levelup_popup", reason="matched")
                return "home_levelup_popup", safe_box
    except Exception as exc:
        if isinstance(exc, _CONTROL_EXCEPTIONS):
            raise
        logger.debug(f"home_levelup_popup detection skipped: {type(exc).__name__}: {exc}")

    cap = _handle_element_particle_cap_probe(task, frame, _probe_element_particle_cap(task, frame))
    if isinstance(cap, tuple) or cap is _FAIL_CLOSED:
        return cap

    try:
        find_close = getattr(task, "find_panel_close_button", None)
        cross = find_close(frame) if callable(find_close) else None
    except Exception as exc:
        if isinstance(exc, _CONTROL_EXCEPTIONS):
            raise
        logger.debug(f"home_claim_cross detection skipped: {type(exc).__name__}: {exc}")
        cross = None
    if cross is not None and _is_harvest_result_close_cross(frame, cross):
        _set_diagnostic(task, hit="home_claim_cross", reason="matched")
        return "home_claim_cross", cross
    _set_diagnostic(task, hit="none", reason="no_overlay")
    return None


def _click_overlay_target(task: Any, name: str, target: Any) -> bool:
    now = task.active_time()
    last_at = getattr(task, "_plus_overlay_click_at", None)
    last_name = getattr(task, "_plus_overlay_click_name", None)
    if last_name == name and isinstance(last_at, (int, float)):
        elapsed = now - last_at
        if 0 <= elapsed < OVERLAY_CLICK_INTERVAL:
            _set_diagnostic(task, hit=name, reason="throttled")
            task.sleep(0.05)
            return False
    if name == ELEMENT_PARTICLE_CAP_OPERATOR and not _element_particle_cap_attempt_allowed(task, now):
        return False
    result = task.click(target)
    task._plus_overlay_click_at = now
    task._plus_overlay_click_name = name
    if name == ELEMENT_PARTICLE_CAP_OPERATOR:
        _record_element_particle_cap_attempt(task, now)
    if result is False:
        _set_diagnostic(task, hit=name, reason="click_rejected")
        logger.warning(f"Transient overlay dismissal click rejected: {name}")
    else:
        _set_diagnostic(task, hit=name, reason="clicked")
        logger.info(f"Dismissing transient overlay: {name}")
    return True


def dismiss_element_particle_cap_overlay(task: Any, frame: Any) -> bool:
    """仅处理元素微粒上限警告框；确认双重约束后只点击取消，其它界面返回 False。"""
    if not _can_detect(task, frame):
        return False
    outcome = _handle_element_particle_cap_probe(task, frame, _probe_element_particle_cap(task, frame))
    if not isinstance(outcome, tuple):
        return False
    name, target = outcome
    return _click_overlay_target(task, name, target)


def dismiss_transient_overlay(task: Any, frame: Any) -> bool:
    """识别并安全关闭已知过渡/警告弹窗；仅在真实发起一次点击时返回 True。"""
    if not _can_detect(task, frame):
        return False
    detected = _detect_overlay(task, frame)
    if not isinstance(detected, tuple):
        return False
    name, target = detected
    return _click_overlay_target(task, name, target)


__all__ = [
    "ELEMENT_PARTICLE_CAP_MAX_ATTEMPTS",
    "ELEMENT_PARTICLE_CAP_MISS_RESET_FRAMES",
    "ELEMENT_PARTICLE_CAP_OPERATOR",
    "ELEMENT_PARTICLE_CAP_TEMPLATE_OPERATOR",
    "OVERLAY_CLICK_INTERVAL",
    "begin_transient_overlay_navigation",
    "dismiss_element_particle_cap_overlay",
    "dismiss_transient_overlay",
    "reset_transient_overlay_state",
    "transient_overlay_diagnostics",
]
