"""ok-script 3.0.36 的窗口捕获兼容处理。升级框架时复核能力检查和取帧入口。"""

import ctypes
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from contextvars import ContextVar
from ctypes import wintypes
from functools import wraps
from typing import Protocol, cast

import numpy as np
import pywintypes
import win32con
import win32gui
from ok import Logger
from ok.capture.windows.python_wgc import PythonWGCSession
from ok.device.capture_methods import bitblt, bitblt_utils, hwnd_window, update
from ok.device.capture_methods.bitblt import BitBltCaptureMethod
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.task.exceptions import CaptureBusyException
from ok.util import window

from src.patches.capture_timestamp_patch import install_capture_timestamp_patch

logger = Logger.get_logger(__name__)
_installed = False

WGC_REFRESH_MAX_ATTEMPTS = 2
WGC_REFRESH_WINDOW_SEC = 10.0
WGC_REFRESH_MIN_INTERVAL_SEC = 1.5
CAPTURE_FALLBACK_MAX_ATTEMPTS = 1
CAPTURE_FALLBACK_WINDOW_SEC = 60.0
CAPTURE_FALLBACK_MIN_INTERVAL_SEC = 1.0
CAPTURE_FALLBACK_TARGET = "BitBlt_RenderFull"
_FALLBACK_DIAG_DEFAULTS: dict[str, object] = {
    "capture_fallback_calls": 0,
    "capture_fallback_switches": 0,
    "capture_fallback_rejections": 0,
    "capture_fallback_failures": 0,
    "capture_fallback_to": None,
    "capture_fallback_reason": None,
    "capture_fallback_rejection": None,
    "capture_fallback_error_type": None,
    "capture_fallback_noop": None,
}

_print_window = ctypes.WinDLL("user32", use_last_error=True).PrintWindow
_print_window.argtypes = (wintypes.HWND, wintypes.HDC, wintypes.UINT)
_print_window.restype = wintypes.BOOL
_get_bits = ctypes.WinDLL("gdi32", use_last_error=True).GetBitmapBits
_get_bits.argtypes = (wintypes.HBITMAP, wintypes.LONG, ctypes.c_void_p)
_get_bits.restype = wintypes.LONG


class _BitmapHandle(Protocol):
    def Detach(self) -> int: ...


class _CaptureModule(Protocol):
    capture_by_bitblt: Callable[..., np.ndarray | None]


class _WgcMethod(Protocol):
    _start_or_stop: Callable[..., bool]


class _WgcSession(Protocol):
    close: Callable[..., None]


class _BitBltMethod(Protocol):
    do_get_frame: Callable[..., np.ndarray | None]


class _WindowMonitor(Protocol):
    do_update_window_size: Callable[..., None]


def _restore_window(hwnd: int) -> bool:
    """ShowWindow 返回的是先前可见性。以原窗口实际退出最小化为准。"""
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        deadline = time.monotonic() + 0.5
        while win32gui.IsIconic(hwnd):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return bool(win32gui.IsWindow(hwnd))
    except (OSError, pywintypes.error):
        return False


def mark_window_restored(window, hwnd):
    """子会话也可能由保活线程还原。只记录还原事件，WGC 的生命周期留给取帧线程。"""
    window._capture_restore = (hwnd, object())


def local_capture_hwnd(window, *, prepare=False) -> int:
    """取帧前允许还原，取帧后只校验，防止接受最小化期间的画面。"""
    hwnd = getattr(window, "hwnd", 0)
    top = getattr(window, "top_hwnd", 0) or hwnd
    try:
        if not hwnd or not win32gui.IsWindow(hwnd) or (top != hwnd and not win32gui.IsWindow(top)):
            return 0
        minimized = win32gui.IsIconic(hwnd)
        if not minimized and (top == hwnd or not win32gui.IsIconic(top)):
            return hwnd
        if not prepare:
            return 0
        if minimized and not _restore_window(hwnd):
            return 0
        if top != hwnd and win32gui.IsIconic(top) and not _restore_window(top):
            return 0
        mark_window_restored(window, hwnd)
        # 重新计算客户区和裁剪框。子会话 Agent 的窗口尺寸是实时属性。
        refresh = getattr(window, "do_update_window_size", None)
        if refresh is not None:
            refresh()
        if (getattr(window, "top_hwnd", 0) or hwnd) != top or local_capture_hwnd(window) != hwnd:
            return 0
        return hwnd
    except (OSError, pywintypes.error):
        return 0


def _install_window_monitor():
    # 3.0.36 在 do_update_window_size 内重新查找窗口，读取位置后直接决定是否暂停。
    # 只拦截本次检查的读数，不影响其他线程或 try_resize_to 的尺寸读取。
    updating: ContextVar[tuple[hwnd_window.HwndWindow, int] | None] = ContextVar("updating_window", default=None)
    update_size = hwnd_window.HwndWindow.do_update_window_size

    @wraps(update_size)
    def do_update_window_size(self):
        token = updating.set((self, self.hwnd))
        try:
            return update_size(self)
        finally:
            updating.reset(token)

    @wraps(hwnd_window.get_window_bounds)
    def get_window_bounds(hwnd):
        bounds = window.get_window_bounds(hwnd)
        current = updating.get()
        if current is None:
            return bounds
        target, previous_hwnd = current
        method = getattr(target.device_manager, "capture_method", None)
        if (
            hwnd != previous_hwnd
            or target.hwnd != hwnd
            or not isinstance(method, (WindowsGraphicsCaptureMethod, bitblt.BitBltCaptureMethod))
            or method.hwnd_window is not target
        ):
            return bounds
        x, y, _, _, width, height, _ = bounds
        # 最小化时坐标可能仍在屏幕内，框架的 check_pos 也接受宽高为零的客户区。
        if width > 0 and height > 0 and hwnd_window.check_pos(x, y, width, height, target.monitors_bounds):
            return bounds
        if win32gui.IsIconic(hwnd):
            # 只保留原窗口的几何信息，焦点、静音和退出检测仍由框架更新。
            # 返回裁剪前的客户区，避免框架再次按宽高比裁剪。
            return (
                target.x,
                target.y,
                target.window_width,
                target.window_height,
                target.client_width,
                target.client_height,
                target.scaling,
            )
        # 取帧线程可能在读取位置后已经还原。重新读取以区分过期坐标和真正越界。
        return window.get_window_bounds(hwnd)

    cast(_WindowMonitor, hwnd_window.HwndWindow).do_update_window_size = do_update_window_size
    hwnd_window.get_window_bounds = get_window_bounds


def _bordered_wgc_available() -> bool:
    # Windows 10 支持窗口捕获和隐藏光标。框架在这些版本上会跳过关闭边框的调用。
    try:
        from ok.rotypes.roapi import GetActivationFactory
        from ok.rotypes.Windows.Graphics.Capture import IGraphicsCaptureItemInterop

        GetActivationFactory("Windows.Graphics.Capture.GraphicsCaptureItem").astype(IGraphicsCaptureItemInterop)
        return True
    except Exception as exc:
        logger.warning(f"WGC unavailable: {exc}")
        return False


def _capture_render_full(context, hwnd, width, height, x, y, render_full_content):
    # 框架传入窗口坐标系内的裁剪框。主窗口和合成子窗口均直接绘制到独立位图，
    # 避免 PrintWindow 失败后从窗口 DC 读到遮挡它的其他应用。
    if not hwnd or width <= 0 or height <= 0 or x < 0 or y < 0:
        return None
    # 附属窗口由框架单独合成，不经过主窗口的 do_get_frame。
    if win32gui.IsIconic(hwnd) and not _restore_window(hwnd):
        return None
    pixels = np.empty((y + height, x + width, 4), dtype=np.uint8)
    with ExitStack() as cleanup:
        handle = win32gui.CreateBitmap(x + width, y + height, 1, 32, None)
        bitmap = cast(_BitmapHandle, handle).Detach()
        cleanup.callback(win32gui.DeleteObject, bitmap)
        dc = win32gui.CreateCompatibleDC(0)
        cleanup.callback(win32gui.DeleteDC, dc)
        previous = win32gui.SelectObject(dc, bitmap)
        try:
            ctypes.set_last_error(0)
            if not _print_window(hwnd, int(dc), bitblt_utils.PW_RENDERFULLCONTENT):
                error = ctypes.get_last_error()
                raise OSError(f"PrintWindow failed (WinError {error})")
        finally:
            win32gui.SelectObject(dc, previous)
        if _get_bits(bitmap, pixels.nbytes, pixels.ctypes.data) != pixels.nbytes:
            raise OSError("GetBitmapBits returned an incomplete frame")
    return pixels[y:, x:]


def reset_restored_wgc(hwnd):
    """输入还原窗口时没有后续取帧保证，立即重建对应的 WGC 会话。"""
    from ok import og

    method = getattr(og.device_manager, "capture_method", None)
    if not isinstance(method, WindowsGraphicsCaptureMethod):
        return
    # 使用已打开会话的目标，避免窗口刚切换时关闭其他窗口的会话。
    signature = method.capture_target_signature
    if signature and signature[0] == hwnd:
        method.close()
        # 3.0.36 关闭后 connected() 返回 False，执行器不会再请求帧。
        # 若其他线程已持有取帧锁，它会自行重建会话。
        if method.get_capture_hwnd() == hwnd:
            with suppress(CaptureBusyException):
                method.start_or_stop()


def _prune_refresh_attempts(times: list[float], now: float, window_sec: float) -> list[float]:
    return [stamp for stamp in times if now - stamp < window_sec]


def _refresh_attempt_allowed(
    times: list[float],
    now: float,
    *,
    max_attempts: int,
    window_sec: float,
    min_interval_sec: float,
) -> tuple[bool, list[float]]:
    recent = _prune_refresh_attempts(times, now, window_sec)
    if len(recent) >= max(0, int(max_attempts)):
        return False, recent
    if recent and now - recent[-1] < min_interval_sec:
        return False, recent
    return True, recent


def refresh_capture_session(
    hwnd=None,
    *,
    method=None,
    clock=None,
    max_attempts: int = WGC_REFRESH_MAX_ATTEMPTS,
    window_sec: float = WGC_REFRESH_WINDOW_SEC,
    min_interval_sec: float = WGC_REFRESH_MIN_INTERVAL_SEC,
) -> bool:
    """持续无新帧时对当前 WGC 会话做有界检活与重建（限频、限窗、不阻塞）。"""
    from ok import og
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
    from ok.task.exceptions import CaptureBusyException

    if method is None:
        method = getattr(getattr(og, "device_manager", None), "capture_method", None)
    if not isinstance(method, WindowsGraphicsCaptureMethod):
        return False
    capture_hwnd = method.get_capture_hwnd()
    if not capture_hwnd:
        return False
    if hwnd is not None and hwnd != capture_hwnd:
        return False
    signature = getattr(method, "capture_target_signature", None)
    if signature and signature[0] != capture_hwnd:
        # 目标已切换时由上游 start_or_stop 重绑，不能在这里关闭其他窗口的会话。
        return False
    now = (clock or time.monotonic)()
    allowed, times = _refresh_attempt_allowed(
        list(getattr(method, "_fork_wgc_refresh_times", ()) or ()),
        now,
        max_attempts=max_attempts,
        window_sec=window_sec,
        min_interval_sec=min_interval_sec,
    )
    if not allowed:
        return False
    lock = getattr(method, "get_frame_lock", None)
    if lock is not None and not lock.acquire(blocking=False):
        return False
    try:
        times.append(now)
        method._fork_wgc_refresh_times = times
        method.close()
        if method.get_capture_hwnd() != capture_hwnd:
            return False
        with suppress(CaptureBusyException):
            return bool(method.start_or_stop())
        return False
    except Exception as exc:
        logger.warning(f"WGC session refresh failed: {type(exc).__name__}")
        return False
    finally:
        if lock is not None:
            lock.release()


def _fallback_diag(device_manager) -> dict[str, object]:
    diag = getattr(device_manager, "_fork_capture_diag", None)
    if not isinstance(diag, dict):
        diag = dict(_FALLBACK_DIAG_DEFAULTS)
        with suppress(Exception):
            device_manager._fork_capture_diag = diag
    for key, value in _FALLBACK_DIAG_DEFAULTS.items():
        diag.setdefault(key, value)
    return diag


def _fallback_times(device_manager) -> list[tuple[int, float]]:
    raw = getattr(device_manager, "_fork_capture_fallback_times", None)
    if not isinstance(raw, (list, tuple)):
        return []
    return [(int(item[0]), float(item[1])) for item in raw if isinstance(item, (list, tuple)) and len(item) == 2]


def capture_diagnostics(device_manager=None) -> dict[str, object]:
    """Return redacted capture backend and fallback evidence for failure reports."""
    from ok import og

    dm = device_manager if device_manager is not None else getattr(og, "device_manager", None)
    if dm is None:
        return {
            "capture_backend": None,
            "capture_render_full": bool(bitblt.render_full),
            "capture_hwnd": None,
        }
    diag = dict(_fallback_diag(dm))
    method = getattr(dm, "capture_method", None)
    hwnd = None
    get_hwnd = getattr(method, "get_capture_hwnd", None)
    if callable(get_hwnd):
        with suppress(Exception):
            value = get_hwnd()
            if isinstance(value, int) and not isinstance(value, bool):
                hwnd = value or None
    diag.update(
        {
            "capture_backend": type(method).__name__ if method is not None else None,
            "capture_render_full": bool(bitblt.render_full),
            "capture_hwnd": hwnd,
        }
    )
    return diag


def is_wgc_capture_method(method) -> bool:
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    return isinstance(method, WindowsGraphicsCaptureMethod)


def fallback_to_bitblt_render_full(
    *,
    method=None,
    device_manager=None,
    clock=None,
    reason: str = "wgc_empty_frames",
) -> bool:
    """Bounded WGC -> BitBlt_RenderFull fallback when WGC keeps producing empty frames.

    Only switches once per window per time budget, keeps the old backend on any
    failure, never fabricates frames, and never sends input.
    """
    from ok import og

    dm = device_manager if device_manager is not None else getattr(og, "device_manager", None)
    if method is None and dm is not None:
        method = getattr(dm, "capture_method", None)
    if dm is None:
        return False
    diag = _fallback_diag(dm)
    if not is_wgc_capture_method(method):
        # 已是非 WGC 后端或没有捕获方法时属于无操作，不计为失败或回退尝试。
        diag["capture_fallback_noop"] = "no_method" if method is None else "not_wgc"
        return False
    diag["capture_fallback_noop"] = None
    diag["capture_fallback_calls"] = int(diag["capture_fallback_calls"]) + 1
    diag["capture_fallback_reason"] = reason
    if getattr(dm, "capture_method", method) is not method:
        diag["capture_fallback_rejections"] = int(diag["capture_fallback_rejections"]) + 1
        diag["capture_fallback_rejection"] = "method_changed"
        return False
    hwnd_window = getattr(method, "hwnd_window", None)
    get_hwnd = getattr(method, "get_capture_hwnd", None)
    hwnd = get_hwnd() if callable(get_hwnd) else 0
    if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd <= 0 or hwnd_window is None:
        diag["capture_fallback_rejections"] = int(diag["capture_fallback_rejections"]) + 1
        diag["capture_fallback_rejection"] = "no_hwnd"
        return False
    now = (clock or time.monotonic)()
    times = _fallback_times(dm)
    allowed, _recent = _refresh_attempt_allowed(
        [stamp for h, stamp in times if h == hwnd],
        now,
        max_attempts=CAPTURE_FALLBACK_MAX_ATTEMPTS,
        window_sec=CAPTURE_FALLBACK_WINDOW_SEC,
        min_interval_sec=CAPTURE_FALLBACK_MIN_INTERVAL_SEC,
    )
    if not allowed:
        diag["capture_fallback_rejections"] = int(diag["capture_fallback_rejections"]) + 1
        diag["capture_fallback_rejection"] = "rate_limited"
        return False
    lock = getattr(method, "get_frame_lock", None)
    if lock is not None and not lock.acquire(blocking=False):
        diag["capture_fallback_rejections"] = int(diag["capture_fallback_rejections"]) + 1
        diag["capture_fallback_rejection"] = "capture_busy"
        return False
    # 允许尝试后立即记账，失败（含构造异常/未连接）同样受 60s 限频窗口约束。
    times.append((hwnd, now))
    with suppress(Exception):
        dm._fork_capture_fallback_times = times
    candidate = None
    try:
        try:
            candidate = BitBltCaptureMethod(hwnd_window)
            candidate.exit_event = getattr(method, "exit_event", None) or getattr(dm, "exit_event", None)
            if not candidate.connected():
                candidate.close()
                candidate = None
                diag["capture_fallback_failures"] = int(diag["capture_fallback_failures"]) + 1
                diag["capture_fallback_error_type"] = "NotConnected"
                return False
        except Exception as exc:
            logger.warning(f"BitBlt_RenderFull fallback failed: {type(exc).__name__}")
            if candidate is not None:
                with suppress(Exception):
                    candidate.close()
            candidate = None
            diag["capture_fallback_failures"] = int(diag["capture_fallback_failures"]) + 1
            diag["capture_fallback_error_type"] = type(exc).__name__
            return False
        bitblt.render_full = True
        dm.capture_method = candidate
        interaction = getattr(dm, "interaction", None)
        if interaction is not None:
            with suppress(Exception):
                interaction.capture = candidate
        diag["capture_fallback_switches"] = int(diag["capture_fallback_switches"]) + 1
        diag["capture_fallback_to"] = CAPTURE_FALLBACK_TARGET
        diag["capture_fallback_rejection"] = None
        try:
            method.close()
        except Exception as exc:
            logger.warning(f"WGC close after fallback failed: {type(exc).__name__}")
            diag["capture_fallback_error_type"] = type(exc).__name__
        return True
    finally:
        if lock is not None:
            lock.release()


def _close_python_wgc(self):
    """等在途帧完成映射和读取，随后允许迟到的 WinRT 回调在原生释放期间退出。"""
    with self.lock:
        # 3.0.36 的 _on_closed 也会设置 closed，但不会清理资源。以移交资源保证只释放一次。
        self.closed = True
        self.cancel()
        pool, self.frame_pool = self.frame_pool, None
        session, self.session = self.session, None
        item, self.item = self.item, None
        texture, self.cputex = self.cputex, None
        context, self.immediatedc = self.immediatedc, None
        device, self.dxdevice = self.dxdevice, None
        rtdevice, self.rtdevice = self.rtdevice, None

    # Close / Release 可能等待 frame_arrived_callback，而回调必须先拿到上面的锁。
    # 逆序执行，先关闭帧池和捕获会话，再依次释放纹理、上下文和设备。
    with ExitStack() as cleanup:
        for resource in (device, rtdevice, context, texture):
            if resource:
                cleanup.callback(resource.Release)
        if session is not None:
            cleanup.callback(session.Close)
        if pool is not None:
            cleanup.callback(pool.Close)
    del item  # 最后一个引用的析构也必须在锁外。


def _install_capture_preparation():
    global _installed
    if _installed:
        return
    start_wgc = WindowsGraphicsCaptureMethod._start_or_stop
    read_bitmap = bitblt.BitBltCaptureMethod.do_get_frame

    @wraps(start_wgc)
    def start_or_stop(self, capture_cursor=False):
        # 3.0.36 首次建池、探测、整帧、区域和 GPU 查询均在取帧锁内经过这里。
        target = self.hwnd_window
        if not self.exit_event.is_set() and getattr(target, "hwnd", 0):
            hwnd = local_capture_hwnd(target, prepare=True)
            if not hwnd:
                return False
            restored = getattr(target, "_capture_restore", None)
            if restored is not None and restored is not getattr(self, "_capture_restore", None):
                self._capture_restore = restored
                signature = self.capture_target_signature
                if signature and signature[0] == hwnd == restored[0]:
                    self.close()
        return start_wgc(self, capture_cursor)

    @wraps(read_bitmap)
    def do_get_frame(self):
        # 必须在框架计算裁剪框之前刷新尺寸。
        hwnd = local_capture_hwnd(self.hwnd_window, prepare=True)
        if not hwnd:
            return None
        frame = read_bitmap(self)
        return frame if local_capture_hwnd(self.hwnd_window) == hwnd else None

    _install_window_monitor()
    cast(_WgcSession, PythonWGCSession).close = _close_python_wgc
    cast(_WgcMethod, WindowsGraphicsCaptureMethod)._start_or_stop = start_or_stop
    cast(_BitBltMethod, bitblt.BitBltCaptureMethod).do_get_frame = do_get_frame
    _installed = True


def install_window_capture_patch():
    install_capture_timestamp_patch()
    _install_capture_preparation()
    # OK 初始化时会先过滤截图选项，必须在构造 OK 之前安装。设备连接还会再检查一次。
    if window.WGC_MIN_BUILD <= window.WINDOWS_BUILD_NUMBER < window.WGC_NO_BORDER_MIN_BUILD:
        import ok

        ok.windows_graphics_available = _bordered_wgc_available
        update.windows_graphics_available = _bordered_wgc_available

    # 主窗口在 bitblt 中直接导入函数，附属窗口由 bitblt_utils 合成。
    for module in (bitblt, bitblt_utils):
        cast(_CaptureModule, module).capture_by_bitblt = _capture_render_full
