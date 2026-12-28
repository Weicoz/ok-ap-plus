"""在运行一键日常或超级队列期间临时停用所有触发任务，并在结束后恢复原状态。"""

from __future__ import annotations

import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import Protocol, cast

from ok import Logger
from ok.core.events import EventSignal, communicate

logger = Logger.get_logger(__name__)

_CONTROLLER_LOCK = threading.Lock()
_LOCAL = threading.local()
_PATCH_ACTIVE = False


class _TaskEventBus(Protocol):
    task: EventSignal


def set_trigger_suspension_patch_active(active: bool) -> None:
    """由启动补丁调用，标记 TriggerTask.enable/disable 是否已接管持久化保护。"""
    global _PATCH_ACTIVE
    _PATCH_ACTIVE = bool(active)


def is_trigger_suspension_patch_active() -> bool:
    return _PATCH_ACTIVE


def should_suspend_triggers(task) -> bool:
    """任务显式声明 suspend_trigger_tasks = True 时，在运行期间停用全部触发任务。"""
    return getattr(task, "suspend_trigger_tasks", False) is True


def is_internal_trigger_suspend(task) -> bool:
    """当前线程是否正在对该触发任务执行不落盘的临时停用。"""
    return getattr(_LOCAL, "suspend_task", None) is task


def is_internal_trigger_restore(task) -> bool:
    """当前线程是否正在对该触发任务执行不落盘的恢复启用。"""
    return getattr(_LOCAL, "restore_task", None) is task


def _trigger_tasks(executor) -> list:
    tasks = getattr(executor, "trigger_tasks", None)
    if isinstance(tasks, (list, tuple)):
        return list(tasks)
    return []


def _get_controller(executor, *, create: bool) -> TriggerSuspension | None:
    if executor is None or not hasattr(executor, "__dict__"):
        return None
    state = vars(executor)
    controller = state.get("_trigger_suspension")
    if isinstance(controller, TriggerSuspension) or not create:
        return controller if isinstance(controller, TriggerSuspension) else None
    with _CONTROLLER_LOCK:
        controller = state.get("_trigger_suspension")
        if not isinstance(controller, TriggerSuspension):
            controller = TriggerSuspension(executor)
            state["_trigger_suspension"] = controller
        return controller


def is_triggers_suspended(executor) -> bool:
    """判断指定执行器当前是否处于触发任务临时停用状态。"""
    controller = _get_controller(executor, create=False)
    return controller is not None and controller.suspended


def suspend_triggers(executor, token: object) -> None:
    """登记停用令牌；首次进入时停用该执行器上的全部触发任务及其后台监听。"""
    controller = _get_controller(executor, create=True)
    if controller is not None:
        controller.acquire(token)


def resume_triggers(executor, token: object) -> None:
    """释放停用令牌；最后一个令牌释放后恢复原已启用的触发任务与后台监听。"""
    controller = _get_controller(executor, create=False)
    if controller is not None:
        controller.release(token)


@contextmanager
def suspend_trigger_tasks(executor, token: object | None = None) -> Generator[None, None, None]:
    """在上下文期间临时停用全部触发任务，退出时按嵌套计数恢复。"""
    key = object() if token is None else token
    suspend_triggers(executor, key)
    try:
        yield
    finally:
        resume_triggers(executor, key)


class TriggerSuspension:
    """按执行器维护触发任务临时停用状态（支持嵌套与多线程安全）。

    锁顺序约定：
    - ``_op_lock`` 仅用于串行化 acquire / release 状态切换；
    - ``_state_lock`` 仅保护内存状态读写，绝不在持有期间调用任务回调或事件总线，
      避免与自动冲刺 Handler 线程等外部回调产生死锁。
    """

    def __init__(self, executor):
        self.executor = executor
        self._op_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._tokens: set[object] = set()
        self._suspended = False
        self._saved_enabled: list[object] = []

    @property
    def suspended(self) -> bool:
        with self._state_lock:
            return self._suspended

    def acquire(self, token: object) -> None:
        with self._op_lock:
            with self._state_lock:
                if token in self._tokens:
                    return
                first = not self._tokens
                self._tokens.add(token)
                if not first:
                    return
                triggers = _trigger_tasks(self.executor)
                self._saved_enabled = [task for task in triggers if getattr(task, "enabled", False) is True]
                self._suspended = True

            for task in triggers:
                self._suspend_task(task)

    def release(self, token: object) -> None:
        with self._op_lock:
            with self._state_lock:
                if token not in self._tokens:
                    return
                self._tokens.remove(token)
                if self._tokens:
                    return
                saved = list(self._saved_enabled)
                self._saved_enabled.clear()
                self._suspended = False

            exit_event = getattr(self.executor, "exit_event", None)
            if exit_event is not None and exit_event.is_set():
                return

            current_triggers = _trigger_tasks(self.executor)
            saved_ids = {id(task) for task in saved}
            for task in current_triggers:
                if getattr(task, "_destroyed", False) is True:
                    continue
                self._restore_task(task, was_enabled=id(task) in saved_ids)

    def _suspend_task(self, task) -> None:
        previous = getattr(_LOCAL, "suspend_task", None)
        _LOCAL.suspend_task = task
        try:
            if getattr(task, "enabled", False) is True:
                self._disable_without_persist(task)
            hook = getattr(task, "on_trigger_suspension_changed", None)
            if callable(hook):
                hook(True)
        except Exception:
            logger.exception(f"临时停用触发任务失败: {task}")
        finally:
            _LOCAL.suspend_task = previous

    def _restore_task(self, task, *, was_enabled: bool) -> None:
        previous = getattr(_LOCAL, "restore_task", None)
        _LOCAL.restore_task = task
        try:
            if was_enabled:
                self._enable_without_persist(task)
            hook = getattr(task, "on_trigger_suspension_changed", None)
            if callable(hook):
                hook(False)
        except Exception:
            logger.exception(f"恢复触发任务失败: {task}")
        finally:
            _LOCAL.restore_task = previous

    @staticmethod
    def _disable_without_persist(task) -> None:
        if _PATCH_ACTIVE:
            task.disable()
            return
        # 未安装启动补丁的隔离单元测试兜底：用浅拷贝接住 config['_enabled'] = False，避免落盘。
        config = getattr(task, "config", None)
        if isinstance(config, dict):
            task.config = dict(config)
            try:
                task.disable()
            finally:
                task.config = config
        else:
            task.disable()

    @staticmethod
    def _enable_without_persist(task) -> None:
        if _PATCH_ACTIVE:
            task.enable()
            return
        # 未安装启动补丁的隔离单元测试兜底：直接恢复内存开关并通知界面，不调用 interaction.on_run()。
        if not getattr(task, "_enabled", False):
            task._enabled = True
            wake = getattr(getattr(task, "executor", None), "_wake_executor", None)
            if callable(wake):
                wake()
        cast(_TaskEventBus, communicate).task.emit(task)
