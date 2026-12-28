"""MCP 直执行路径的暂停感知帧访问与无新帧有界重建补丁。

背景：ok-script 3.0.27 的 MCP ``run_code`` 通过 ``TaskExecutor.submit`` 提交
``ignore_pause=True`` 的作业并以 ``acquire_exclusive`` 独占执行器，但不调用
``executor.start()``，因此 ``TaskExecutor.paused`` 保持默认的 ``True``。
``TaskExecutor.blocked_by_pause`` 只对执行器线程本身放行 ``ignore_pause``，
而 ``TaskExecutor.sleep`` 在暂停分支会无超时地循环。调用方从其他线程调用
``executor.next_frame(time_out=...)`` 时会永久停在 ``sleep(1)``，根本不会请求
捕获后端，表现为 WGC 首次取帧成功后持续 0 新帧并被 Fail-Closed 判为
``frame_unavailable``。

本补丁保持 Fail-Closed 与零输入语义：
1. ``blocked_by_pause``：仅当执行器被 ``current_job`` 的同一 owner 独占且该 job
   声明 ``ignore_pause=True`` 时，该作业的有界子等待线程继承忽略暂停语义；
   真实用户暂停、非独占作业或 owner 不匹配仍按原语义阻塞。
2. ``sleep``：非执行器线程在暂停/捕获阻塞分支原本会无限等待时，最多等待请求
   超时时长即返回；执行器线程语义不变。
3. ``next_frame``：连续无新帧达到阈值时调用 ``refresh_capture_session`` 做有界
   会话检活/重建；超时仍返回 ``None``，清空后的旧帧不会被当作新帧返回，且不
   发送任何输入。

升级 ok-script 前复核 TaskExecutor、McpTaskRunner 与 WindowsGraphicsCaptureMethod 契约。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from functools import wraps
from typing import Protocol, cast

from ok import Logger

from src.patches.window_capture_patch import (
    capture_diagnostics,
    fallback_to_bitblt_render_full,
    is_wgc_capture_method,
    refresh_capture_session,
)

logger = Logger.get_logger(__name__)

_PATCH_INSTALLED = False
NO_FRAME_REFRESH_STREAK = 2
NO_FRAME_FALLBACK_STREAK = 4

_EVIDENCE_DEFAULTS = {
    "frame_none_streak": 0,
    "frame_none_total": 0,
    "frame_none_peak": 0,
    "frame_ok_count": 0,
    "refresh_calls": 0,
    "refresh_successes": 0,
    "fallback_calls": 0,
    "fallback_successes": 0,
    "last_frame_ok": False,
    "stale_frame_cleared": False,
    "last_reason": None,
}


class _PatchableExecutor(Protocol):
    blocked_by_pause: Callable[..., bool]
    sleep: Callable[..., object]
    next_frame: Callable[..., object]
    is_executor_thread: Callable[..., bool]
    check_enabled: Callable[..., object]
    can_capture: Callable[..., bool]
    reset_scene: Callable[..., object]
    _wait_for_activity: Callable[..., object]


def _exclusive_pause_ignoring_job(executor) -> bool:
    job = getattr(executor, "current_job", None)
    if job is None or not bool(getattr(job, "ignore_pause", False)):
        return False
    owner = getattr(executor, "exclusive_owner", None)
    job_owner = getattr(job, "owner", None)
    return owner is not None and job_owner is not None and owner == job_owner


def _capture_blocked(executor) -> bool:
    interaction = getattr(executor, "interaction", None)
    if interaction is None:
        return True
    should_capture = getattr(interaction, "should_capture", None)
    if callable(should_capture):
        try:
            return not should_capture()
        except Exception:
            return True
    return False


def _sleep_would_block(executor) -> bool:
    try:
        if executor.blocked_by_pause():
            return True
    except Exception:
        return False
    task = getattr(executor, "current_task", None)
    if task is not None and bool(getattr(task, "paused", False)):
        return True
    return _capture_blocked(executor)


def _refresh_on_no_frame(executor) -> bool:
    exit_event = getattr(executor, "exit_event", None)
    if exit_event is not None and exit_event.is_set():
        return False
    device_manager = getattr(executor, "device_manager", None)
    method = getattr(device_manager, "capture_method", None) if device_manager is not None else None
    if method is None:
        return False
    try:
        return refresh_capture_session(method=method)
    except Exception as exc:
        logger.warning(f"bounded WGC refresh skipped: {type(exc).__name__}")
        return False


def _fallback_on_no_frame(executor) -> bool:
    exit_event = getattr(executor, "exit_event", None)
    if exit_event is not None and exit_event.is_set():
        return False
    device_manager = getattr(executor, "device_manager", None)
    method = getattr(device_manager, "capture_method", None) if device_manager is not None else None
    if device_manager is None or method is None:
        return False
    try:
        return fallback_to_bitblt_render_full(
            method=method,
            device_manager=device_manager,
            reason="wgc_empty_frames",
        )
    except Exception as exc:
        logger.warning(f"bounded BitBlt fallback skipped: {type(exc).__name__}")
        return False


def _fallback_eligible(executor) -> bool:
    device_manager = getattr(executor, "device_manager", None)
    method = getattr(device_manager, "capture_method", None) if device_manager is not None else None
    return is_wgc_capture_method(method)


def _evidence(executor) -> dict[str, object]:
    evidence = getattr(executor, "_fork_capture_evidence", None)
    if not isinstance(evidence, dict):
        evidence = dict(_EVIDENCE_DEFAULTS)
        executor._fork_capture_evidence = evidence
    for key, value in _EVIDENCE_DEFAULTS.items():
        evidence.setdefault(key, value)
    return evidence


def capture_failure_evidence(executor) -> dict[str, object]:
    """Return bounded, redacted capture evidence retained across failure paths."""
    evidence = dict(_evidence(executor))
    evidence["executor_paused"] = bool(getattr(executor, "paused", False))
    evidence["capture"] = capture_diagnostics(getattr(executor, "device_manager", None))
    return evidence


def _require_upstream_contract(TaskExecutor) -> None:
    required = (
        "blocked_by_pause",
        "sleep",
        "next_frame",
        "is_executor_thread",
        "check_enabled",
        "can_capture",
        "reset_scene",
        "_wait_for_activity",
    )
    missing = [name for name in required if not hasattr(TaskExecutor, name)]
    if missing:
        raise RuntimeError(f"paused_frame_access_patch missing TaskExecutor attrs: {missing}")


def install_paused_frame_access_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.task.TaskExecutor import TaskExecutor

    _require_upstream_contract(TaskExecutor)

    original_blocked_by_pause = TaskExecutor.blocked_by_pause

    @wraps(original_blocked_by_pause)
    def blocked_by_pause(self):
        if not original_blocked_by_pause(self):
            return False
        return not _exclusive_pause_ignoring_job(self)

    original_sleep = TaskExecutor.sleep

    @wraps(original_sleep)
    def sleep(self, timeout):
        if timeout <= 0 or self.is_executor_thread():
            return original_sleep(self, timeout)
        if not _sleep_would_block(self):
            return original_sleep(self, timeout)
        deadline = time.monotonic() + float(timeout)
        while not self.exit_event.is_set():
            self.check_enabled(check_pause=False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if not _sleep_would_block(self):
                return original_sleep(self, max(0.0, remaining))
            self._wait_for_activity(min(remaining, 0.1))
        return None

    original_next_frame = TaskExecutor.next_frame

    @wraps(original_next_frame)
    def next_frame(self, time_out=6):
        evidence = _evidence(self)
        try:
            frame = original_next_frame(self, time_out)
        except BaseException:
            evidence["last_reason"] = "next_frame_exception"
            raise
        if frame is None:
            streak = int(getattr(self, "_fork_frame_none_streak", 0)) + 1
            self._fork_frame_none_streak = streak
            total = int(evidence["frame_none_total"]) + 1
            evidence["frame_none_total"] = total
            evidence["frame_none_peak"] = max(int(evidence["frame_none_peak"]), total)
            evidence["frame_none_streak"] = streak
            evidence["last_frame_ok"] = False
            evidence["stale_frame_cleared"] = getattr(self, "_frame", None) is None
            evidence["last_reason"] = "frame_unavailable"
            if streak >= NO_FRAME_REFRESH_STREAK:
                self._fork_frame_none_streak = 0
                evidence["frame_none_streak"] = 0
                evidence["refresh_calls"] = int(evidence["refresh_calls"]) + 1
                if _refresh_on_no_frame(self):
                    evidence["refresh_successes"] = int(evidence["refresh_successes"]) + 1
            if total >= NO_FRAME_FALLBACK_STREAK and total % NO_FRAME_FALLBACK_STREAK == 0 and _fallback_eligible(self):
                evidence["fallback_calls"] = int(evidence["fallback_calls"]) + 1
                if _fallback_on_no_frame(self):
                    evidence["fallback_successes"] = int(evidence["fallback_successes"]) + 1
        else:
            self._fork_frame_none_streak = 0
            evidence["frame_none_streak"] = 0
            evidence["frame_none_total"] = 0
            evidence["frame_ok_count"] = int(evidence["frame_ok_count"]) + 1
            evidence["last_frame_ok"] = True
            evidence["last_reason"] = None
        return frame

    cast(_PatchableExecutor, TaskExecutor).blocked_by_pause = blocked_by_pause
    cast(_PatchableExecutor, TaskExecutor).sleep = sleep
    cast(_PatchableExecutor, TaskExecutor).next_frame = next_frame

    _PATCH_INSTALLED = True
    logger.info("paused_frame_access_patch installed")
