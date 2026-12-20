"""已知非消费过渡/弹窗的安全关闭 helpers（plus 层导航加固）。

仅处理两类已由现有检测器严格确认、点击不会消费资源或提交操作的弹窗：
- 家园升级弹窗（复用 ``src.home.harvest.find_levelup_popup`` 模板检测，点击空白安全区）；
- 家园收获结果页右上角关闭叉（复用 ``src.tasks.queue_members._panel_close_button``，
  含灰度亮度门槛，遮罩下压暗的底层关闭叉不会误点）。

未知界面一律返回 False，由调用方保持 Fail-Closed。
"""

from __future__ import annotations

from typing import Any

from ok import Logger
from ok.task.exceptions import FinishedException, TaskDisabledException

logger = Logger.get_logger(__name__)

OVERLAY_CLICK_INTERVAL = 0.5
_CONTROL_EXCEPTIONS = (TaskDisabledException, FinishedException)


def _can_detect(task: Any, frame: Any) -> bool:
    if frame is None or not hasattr(frame, "shape"):
        return False
    executor = getattr(task, "executor", None)
    return getattr(executor, "feature_set", None) is not None


def _detect_overlay(task: Any, frame: Any) -> tuple[str, Any] | None:
    from src.home.harvest import find_levelup_popup

    try:
        if find_levelup_popup(task, frame) is not None:
            safe_box = getattr(task, "safe_box", None)
            if safe_box is not None:
                return "home_levelup_popup", safe_box
    except Exception as exc:
        if isinstance(exc, _CONTROL_EXCEPTIONS):
            raise
        logger.debug(f"home_levelup_popup detection skipped: {type(exc).__name__}: {exc}")

    try:
        from src.tasks.queue_members import _panel_close_button

        cross = _panel_close_button(task, frame)
    except Exception as exc:
        if isinstance(exc, _CONTROL_EXCEPTIONS):
            raise
        logger.debug(f"home_claim_cross detection skipped: {type(exc).__name__}: {exc}")
        cross = None
    if cross is not None:
        return "home_claim_cross", cross
    return None


def dismiss_transient_overlay(task: Any, frame: Any) -> bool:
    """识别并安全关闭已知家园过渡弹窗；仅在真实发起一次点击时返回 True。"""
    if not _can_detect(task, frame):
        return False
    detected = _detect_overlay(task, frame)
    if detected is None:
        return False
    name, target = detected
    now = task.active_time()
    last_at = getattr(task, "_plus_overlay_click_at", None)
    last_name = getattr(task, "_plus_overlay_click_name", None)
    if last_name == name and isinstance(last_at, (int, float)):
        elapsed = now - last_at
        if 0 <= elapsed < OVERLAY_CLICK_INTERVAL:
            task.sleep(0.05)
            return False
    result = task.click(target)
    task._plus_overlay_click_at = now
    task._plus_overlay_click_name = name
    if result is False:
        logger.warning(f"Transient overlay dismissal click rejected: {name}")
    else:
        logger.info(f"Dismissing transient overlay: {name}")
    return True


__all__ = ["OVERLAY_CLICK_INTERVAL", "dismiss_transient_overlay"]
