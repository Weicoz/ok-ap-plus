"""ok-script 3.0.27 启动连接态防误判补丁：防止已运行的正常游戏窗口被误判未连接并重拉。

背景：``DeviceManager.do_refresh(True)`` 依次执行 ``update_pc_device()``（识别到
``real_hwnd > 0``、``connected = True``）与 ``do_start(notify=False)``。在 ``do_start`` 中：
1. ``ensure_hwnd()`` -> ``HwndWindow.update_window()`` -> ``update_frame_size()`` 会无条件
   将 ``hwnd_window.hwnd`` 暂置为 ``0`` 再重新查找，制造短暂空窗期；后台捕获线程（如
   ``star-link-e-toggle``）落入该空窗期会触发 ``WindowsGraphicsCaptureMethod.close()``。
2. 随后的 ``use_windows_capture()`` 遇 ``CaptureBusyException`` 延迟校验并返回关闭中的
   WGC 实例，紧接着 ``do_start()`` 执行 ``preferred['connected'] = capture_method.connected()``
   将其覆写为 ``False``。
3. ``StartController.start_device()``、``start_login_page_patch`` 与 ``task_login_patch``
   读到 ``connected=False`` 后会重新拉起 ``AzurPromilia.exe``，并在已进游戏的情况下永久卡在
   ``waiting for page_login after launching game``。

本补丁通过三处协同防护消除该故障，同时完整保留真未启动、已崩溃、最小化或无效窗口时的启动与
登录页等待流程：
1. ``HwndWindow.update_window``：目标参数未变且当前 ``hwnd`` 仍存活时直接刷新尺寸，不再瞬时清零 ``hwnd``。
2. ``DeviceManager.do_start``：捕获后端瞬时报告未连接，但目标 ``real_hwnd`` 存活、进程匹配且窗口正常时，
   保留 ``preferred['connected'] = True``。
3. ``StartController.start_device``（置于 ``startup_patches`` 最外层）：进入启动流程前兜底校验目标窗口，
   避免上游和登录补丁误判重拉与误等 ``page_login``；若捕获尚未就绪则强制首轮刷新使其立即恢复。

升级 ok-script 前复核 StartController、DeviceManager 与 HwndWindow 契约。
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from contextlib import suppress
from functools import wraps
from typing import Protocol, cast

import psutil
import pywintypes
import win32gui
import win32process
from ok import Logger, og
from ok.core.events import EventSignal, communicate

from src.interaction.child_session import device_uses_child_session

logger = Logger.get_logger(__name__)

_PATCH_INSTALLED = False

# 正常游戏窗口的最低有效客户区尺寸（排除 0x0、最小化及极小占位窗口，不拦截 720p 等可交由分辨率检查处理的窗口）
MIN_LIVE_WINDOW_SIZE = (100, 100)


class _DeviceEventBus(Protocol):
    adb_devices: EventSignal


class _PatchableHwndWindow(Protocol):
    update_window: Callable[..., object]


class _PatchableDeviceManager(Protocol):
    do_start: Callable[..., object]


class _PatchableStartController(Protocol):
    start_device: Callable[..., object]


def _is_window_handle_alive(hwnd: object) -> bool:
    if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0:
        return False
    try:
        return bool(win32gui.IsWindow(hwnd))
    except (OSError, pywintypes.error):
        return False


def _matches_hwnd_class(actual: str, expected: object) -> bool:
    if not expected:
        return True
    patterns = expected if isinstance(expected, (list, tuple)) else (expected,)
    for pattern in patterns:
        if isinstance(pattern, str):
            if actual == pattern:
                return True
        elif isinstance(pattern, re.Pattern) and pattern.search(actual):
            return True
    return False


def _collect_expected_exes(
    device: Mapping[str, object],
    win_cfg: Mapping[str, object] | None,
) -> tuple[set[str], str | None]:
    raw_items: list[object] = []
    for source in (device.get("exe"), win_cfg.get("exe") if win_cfg is not None else None):
        if isinstance(source, str):
            raw_items.append(source)
        elif isinstance(source, (list, tuple, set)):
            raw_items.extend(source)

    full_path_raw = device.get("full_path")
    expected_full_path = (
        full_path_raw.strip()
        if isinstance(full_path_raw, str) and full_path_raw.strip() and full_path_raw.strip().lower() != "none"
        else None
    )

    expected_names = {os.path.basename(str(item)).casefold() for item in raw_items if item}
    return expected_names, expected_full_path


def _process_matches_target(
    pid: int,
    expected_names: set[str],
    expected_full_path: str | None,
) -> bool:
    if not expected_names and not expected_full_path:
        return False
    try:
        process = psutil.Process(pid)
        if not process.is_running():
            return False
        with suppress(psutil.AccessDenied):
            if process.status() == psutil.STATUS_ZOMBIE:
                return False

        proc_exe = ""
        with suppress(psutil.AccessDenied):
            proc_exe = process.exe() or ""

        if expected_full_path and proc_exe:
            return os.path.normcase(os.path.normpath(proc_exe)) == os.path.normcase(
                os.path.normpath(expected_full_path)
            )

        fallback_names = set(expected_names)
        if expected_full_path:
            fallback_names.add(os.path.basename(expected_full_path).casefold())

        if proc_exe and os.path.basename(proc_exe).casefold() in fallback_names:
            return True

        proc_name = ""
        with suppress(psutil.AccessDenied):
            proc_name = process.name() or ""

        return bool(proc_name and proc_name.casefold() in fallback_names)
    except (OSError, psutil.Error):
        return False


def is_live_game_window(device: object, device_manager: object = None) -> bool:
    """判断本机 Windows 游戏窗口是否已存活、进程匹配且处于正常可见非最小化有效尺寸状态。"""
    if not isinstance(device, Mapping) or device.get("device") != "windows":
        return False
    if device_uses_child_session(device_manager, device):
        return False

    hwnd = device.get("real_hwnd")
    if not _is_window_handle_alive(hwnd):
        return False
    assert isinstance(hwnd, int)

    win_cfg_raw = getattr(device_manager, "windows_capture_config", None)
    win_cfg = win_cfg_raw if isinstance(win_cfg_raw, Mapping) else None

    try:
        if win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return False

        expected_class = win_cfg.get("hwnd_class") if win_cfg is not None else None
        if expected_class and not _matches_hwnd_class(win32gui.GetClassName(hwnd) or "", expected_class):
            return False

        left, top, right, bottom = win32gui.GetClientRect(hwnd)
        width = right - left
        height = bottom - top
        if width < MIN_LIVE_WINDOW_SIZE[0] or height < MIN_LIVE_WINDOW_SIZE[1]:
            return False

        _, pid = win32process.GetWindowThreadProcessId(hwnd)
    except (OSError, pywintypes.error):
        return False

    if not isinstance(pid, int) or pid <= 0:
        return False

    expected_names, expected_full_path = _collect_expected_exes(device, win_cfg)
    return _process_matches_target(pid, expected_names, expected_full_path)


def _capture_method_connected(device_manager: object) -> bool:
    method = getattr(device_manager, "capture_method", None)
    if method is None:
        return False
    connected_fn = getattr(method, "connected", None)
    if not callable(connected_fn):
        return False
    try:
        return bool(connected_fn())
    except Exception as exc:
        logger.warning(f"capture_method.connected() check failed: {exc}")
        return False


def _require_upstream_contract(StartController, DeviceManager, HwndWindow) -> None:
    checks = (
        ("StartController", StartController, ("start_device",)),
        ("DeviceManager", DeviceManager, ("do_start", "get_preferred_device")),
        ("HwndWindow", HwndWindow, ("update_window", "do_update_window_size")),
    )
    missing = [f"{label}.{attr}" for label, cls, attrs in checks for attr in attrs if not hasattr(cls, attr)]
    if missing:
        raise RuntimeError(f"start_controller_connected_patch missing upstream attrs: {missing}")


def install_start_controller_connected_patch() -> None:
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.core.start_controller import StartController
    from ok.device.capture_methods.hwnd_window import HwndWindow
    from ok.device.DeviceManager import DeviceManager

    _require_upstream_contract(StartController, DeviceManager, HwndWindow)

    original_update_window = HwndWindow.update_window
    original_do_start = DeviceManager.do_start
    original_start_device = StartController.start_device

    @wraps(original_update_window)
    def update_window(
        self,
        title,
        exe_name,
        frame_width,
        frame_height,
        player_id=-1,
        hwnd_class=None,
        top_hwnd_class=None,
    ):
        normalized_exe = [exe_name] if isinstance(exe_name, str) else exe_name
        same_target = (
            bool(getattr(self, "exists", False))
            and _is_window_handle_alive(getattr(self, "hwnd", 0))
            and getattr(self, "title", None) == title
            and getattr(self, "exe_names", None) == normalized_exe
            and getattr(self, "frame_width", None) == frame_width
            and getattr(self, "frame_height", None) == frame_height
            and getattr(self, "player_id", None) == player_id
            and getattr(self, "hwnd_class", None) == hwnd_class
            and getattr(self, "top_hwnd_class", None) == top_hwnd_class
        )
        if same_target:
            self.do_update_window_size()
            return
        return original_update_window(
            self,
            title,
            exe_name,
            frame_width,
            frame_height,
            player_id=player_id,
            hwnd_class=hwnd_class,
            top_hwnd_class=top_hwnd_class,
        )

    @wraps(original_do_start)
    def do_start(self, notify=True):
        result = original_do_start(self, notify=notify)
        preferred = self.get_preferred_device()
        if isinstance(preferred, dict) and not preferred.get("connected") and is_live_game_window(preferred, self):
            preferred["connected"] = True
            logger.warning(
                f"DeviceManager.do_start preserved connected=True for live game window "
                f"hwnd={preferred.get('real_hwnd')} ({preferred.get('width')}x{preferred.get('height')})"
            )
            if notify:
                cast(_DeviceEventBus, communicate).adb_devices.emit(True)
        return result

    @wraps(original_start_device)
    def start_device(self, initial_refresh_done=False):
        dm = getattr(og, "device_manager", None)
        device = dm.get_preferred_device() if dm is not None else None
        if isinstance(device, dict):
            if not device.get("connected") and is_live_game_window(device, dm):
                device["connected"] = True
                logger.warning(
                    f"StartController.start_device repaired connected=True for live game window "
                    f"hwnd={device.get('real_hwnd')}, skipping game relaunch"
                )
                if initial_refresh_done and not _capture_method_connected(dm):
                    initial_refresh_done = False
            elif initial_refresh_done and device.get("connected") and not _capture_method_connected(dm):
                if is_live_game_window(device, dm):
                    initial_refresh_done = False
        return original_start_device(self, initial_refresh_done=initial_refresh_done)

    cast(_PatchableHwndWindow, HwndWindow).update_window = update_window
    cast(_PatchableDeviceManager, DeviceManager).do_start = do_start
    cast(_PatchableStartController, StartController).start_device = start_device

    _PATCH_INSTALLED = True
    logger.info("start_controller_connected_patch installed")
