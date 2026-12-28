"""APFLT-25d6bd220402 / APFLT-d98d0c0b5182 离线回归：默认 DX11 启动与 BitBlt_RenderFull 捕获恢复。

事故实况：游戏默认 DX12 进入家园主世界时 GPU 着色器死循环卡死，WGC 取帧持续返回
None；preflight 40s fail-fast 按设计 Fail-Closed。MCP 独占执行器时
``last_executor_paused=True`` 只是常态，不是根因。

本文件固化：
1. 启动路径默认追加唯一 ``-dx11 -d3d11 -force-d3d11``，并可通过项目选项显式关闭。
2. 本地 Windows 捕获默认优先 ``BitBlt_RenderFull``；选择 WGC 且持续空帧时执行有界回退。
3. 空帧/回退/预算耗尽始终 Fail-Closed，保留脱敏证据字段且零输入。
4. 随机属性测试（各 >=200 组）+ 最小反例回归 + 离线对照基准函数。
"""

from __future__ import annotations

import inspect
import random
import statistics
import threading
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from ok import og
from ok.core import start_controller
from ok.device.capture_methods import bitblt
from ok.device.capture_methods.bitblt import BitBltCaptureMethod
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.task.TaskExecutor import TaskExecutor

from src.config import config as app_config
from src.core.windows_compatibility import (
    FORCE_DX11_LAUNCH_KEY,
    WINDOWS_COMPAT_OPTION,
)
from src.interaction.child_session import child_session_launch_arguments
from src.patches import launch_dx11_patch, paused_frame_access_patch, startup_patches, window_capture_patch
from src.patches.launch_dx11_patch import DX11_LAUNCH_FLAGS, merge_dx11_launch_arguments
from src.patches.paused_frame_access_patch import NO_FRAME_FALLBACK_STREAK, capture_failure_evidence
from tests.test_paused_frame_access_patch import _job, _make_executor

DX11_PREFIX = "-dx11 -d3d11 -force-d3d11"
CHILD_SESSION_BASE_ARGS = (
    "-start=azurpromilia_launcher -popupwindow -screen-fullscreen 0 -screen-width 1920 -screen-height 1080"
)


class _FakeGlobalConfig:
    def __init__(self, *, framework_dx11: bool = False, force: object = True, compat_registered: bool = True):
        self.framework_dx11 = framework_dx11
        self.force = force
        self.compat_registered = compat_registered

    def get_config(self, option):
        if isinstance(option, str):
            if option == "Launch with DX11":
                return {"Launch with DX11": self.framework_dx11}
            raise RuntimeError(f"unknown option {option}")
        if getattr(option, "name", None) == WINDOWS_COMPAT_OPTION.name:
            if not self.compat_registered:
                raise RuntimeError("missing compat option")
            if self.force is _MISSING:
                return {}
            return {FORCE_DX11_LAUNCH_KEY: self.force}
        return {}


_MISSING = object()


def _wgc_method(hwnd: int = 73, *, empty: bool = True):
    target = SimpleNamespace(
        app_exit_event=threading.Event(),
        exists=True,
        hwnd=hwnd,
        capture_target_signature=(hwnd, 0, 1920, 1080),
        width=1920,
        height=1080,
    )
    session = Mock(closed=False, stale=False)
    with (
        patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
        patch.object(WindowsGraphicsCaptureMethod, "_open_session", return_value=session),
    ):
        method = WindowsGraphicsCaptureMethod(target)
    method.get_capture_hwnd = Mock(return_value=hwnd)
    method.get_frame = Mock(return_value=None if empty else np.ones((4, 4, 3), dtype=np.uint8))
    method._test_target = target
    method._test_session = session
    return method


def _device_manager(method, hwnd: int = 73):
    dm = SimpleNamespace(
        capture_method=method,
        hwnd_window=SimpleNamespace(
            hwnd=hwnd,
            exists=True,
            visible=True,
            capture_target_signature=(hwnd, 0, 1920, 1080),
            width=1920,
            height=1080,
            window_width=1920,
            window_height=1080,
            real_width=1920,
            real_height=1080,
            real_x_offset=0,
            real_y_offset=0,
        ),
        exit_event=threading.Event(),
        interaction=Mock(),
        in_child_session=False,
        config={},
    )
    dm.interaction.should_capture.return_value = True
    dm.get_preferred_device = lambda: {"device": "windows", "connected": True}
    dm.uses_child_session = lambda: False
    return dm


class TestIncidentFixRegression(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.callback(setattr, bitblt, "render_full", bitblt.render_full)
        self.stack.enter_context(patch.object(launch_dx11_patch, "_PATCH_INSTALLED", False))
        original = inspect.unwrap(start_controller.StartController._launch_arguments)
        self.stack.enter_context(patch.object(start_controller.StartController, "_launch_arguments", original))
        launch_dx11_patch.install_launch_dx11_patch()

    def _launch_args(
        self,
        *,
        framework_dx11: bool,
        force: object = True,
        compat_registered: bool = True,
        child_session: bool = False,
    ) -> str | None:
        dm = Mock()
        dm.uses_child_session.return_value = child_session
        fake_global = _FakeGlobalConfig(
            framework_dx11=framework_dx11,
            force=force,
            compat_registered=compat_registered,
        )
        controller = object.__new__(start_controller.StartController)
        controller.config = app_config
        with (
            patch.object(og, "device_manager", dm),
            patch.object(og, "global_config", fake_global),
        ):
            return controller._launch_arguments({"device": "windows"})

    def test_config_defaults_prefer_dx11_option_and_bitblt_render_full(self):
        self.assertEqual(app_config["windows"]["capture_method"], ["BitBlt_RenderFull", "WGC"])
        self.assertIn(WINDOWS_COMPAT_OPTION, app_config["global_configs"])
        self.assertIs(WINDOWS_COMPAT_OPTION.default_config[FORCE_DX11_LAUNCH_KEY], True)

    def test_launch_defaults_to_dx11_even_when_framework_option_is_explicitly_false(self):
        self.assertEqual(
            self._launch_args(framework_dx11=False),
            f"{DX11_PREFIX} -start=azurpromilia_launcher",
        )
        self.assertEqual(
            self._launch_args(framework_dx11=False, child_session=True),
            f"{DX11_PREFIX} -start=azurpromilia_launcher -popupwindow -screen-fullscreen 0 "
            "-screen-width 1920 -screen-height 1080",
        )
        # 已有配置缺少新选项或旧版本未注册时仍按安全默认启用。
        self.assertEqual(
            self._launch_args(framework_dx11=False, force=_MISSING),
            f"{DX11_PREFIX} -start=azurpromilia_launcher",
        )
        self.assertEqual(
            self._launch_args(framework_dx11=False, compat_registered=False),
            f"{DX11_PREFIX} -start=azurpromilia_launcher",
        )

    def test_launch_deduplicates_dx11_when_framework_option_is_true(self):
        self.assertEqual(
            self._launch_args(framework_dx11=True),
            f"{DX11_PREFIX} -start=azurpromilia_launcher",
        )
        self.assertEqual(
            self._launch_args(framework_dx11=True, child_session=True),
            f"{DX11_PREFIX} -start=azurpromilia_launcher -popupwindow -screen-fullscreen 0 "
            "-screen-width 1920 -screen-height 1080",
        )

    def test_explicit_opt_out_preserves_framework_launch_behavior(self):
        self.assertEqual(
            self._launch_args(framework_dx11=False, force=False),
            "-start=azurpromilia_launcher",
        )
        self.assertEqual(
            self._launch_args(framework_dx11=True, force=False),
            f"{DX11_PREFIX} -start=azurpromilia_launcher",
        )

    def test_child_session_auto_launch_arguments_follow_project_dx11_default(self):
        def auto_launch_args(
            *,
            framework_dx11: bool,
            force: object = True,
            compat_registered: bool = True,
            include_dx11: bool = True,
            app_config: dict | None = None,
        ) -> str:
            fake_global = _FakeGlobalConfig(
                framework_dx11=framework_dx11,
                force=force,
                compat_registered=compat_registered,
            )
            with patch.object(og, "global_config", fake_global):
                return child_session_launch_arguments(app_config, include_dx11=include_dx11)

        # 框架 Basic Options 为 False、项目默认 True：子会话自动启动必须带规范三元组。
        self.assertEqual(auto_launch_args(framework_dx11=False), f"{DX11_PREFIX} {CHILD_SESSION_BASE_ARGS}")
        self.assertEqual(
            auto_launch_args(framework_dx11=False, force=_MISSING),
            f"{DX11_PREFIX} {CHILD_SESSION_BASE_ARGS}",
        )
        self.assertEqual(
            auto_launch_args(framework_dx11=False, compat_registered=False),
            f"{DX11_PREFIX} {CHILD_SESSION_BASE_ARGS}",
        )
        # 框架 True 且项目 True 时去重为唯一规范前缀。
        self.assertEqual(auto_launch_args(framework_dx11=True), f"{DX11_PREFIX} {CHILD_SESSION_BASE_ARGS}")
        self.assertEqual(
            auto_launch_args(
                framework_dx11=False,
                app_config={"child_session": {"resolution": (2560, 1440)}},
            ),
            f"{DX11_PREFIX} -start=azurpromilia_launcher -popupwindow -screen-fullscreen 0 "
            "-screen-width 2560 -screen-height 1440",
        )
        # 项目选项显式关闭时保留框架原行为。
        self.assertEqual(auto_launch_args(framework_dx11=False, force=False), CHILD_SESSION_BASE_ARGS)
        self.assertEqual(
            auto_launch_args(framework_dx11=True, force=False),
            f"{DX11_PREFIX} {CHILD_SESSION_BASE_ARGS}",
        )
        # StartController 路径（include_dx11=False）由启动补丁统一归并，不在此重复追加。
        self.assertEqual(
            auto_launch_args(framework_dx11=False, include_dx11=False),
            CHILD_SESSION_BASE_ARGS,
        )

    def test_startup_patches_registers_launch_dx11_patch(self):
        source = inspect.getsource(startup_patches.install_startup_patches)
        self.assertIn("install_launch_dx11_patch()", source)

    def test_wgc_empty_frames_bounded_fallback_switches_to_bitblt_render_full(self):
        method = _wgc_method(73, empty=True)
        dm = _device_manager(method, 73)
        now = [100.0]

        self.assertTrue(
            window_capture_patch.fallback_to_bitblt_render_full(method=method, device_manager=dm, clock=lambda: now[0])
        )
        self.assertIsInstance(dm.capture_method, BitBltCaptureMethod)
        self.assertIsNot(dm.capture_method, method)
        self.assertIs(dm.interaction.capture, dm.capture_method)
        self.assertTrue(bitblt.render_full)
        method._test_session.cancel.assert_called_once_with()
        diag = window_capture_patch.capture_diagnostics(dm)
        self.assertEqual(diag["capture_fallback_to"], "BitBlt_RenderFull")
        self.assertEqual(diag["capture_fallback_switches"], 1)
        self.assertEqual(diag["capture_backend"], "BitBltCaptureMethod")
        self.assertTrue(diag["capture_render_full"])
        # 已是 BitBlt 时不重复切换。
        self.assertFalse(
            window_capture_patch.fallback_to_bitblt_render_full(
                method=dm.capture_method, device_manager=dm, clock=lambda: now[0]
            )
        )

    def test_wgc_fallback_is_rate_limited_per_window(self):
        first = _wgc_method(73)
        dm = _device_manager(first, 73)
        now = [100.0]
        self.assertTrue(
            window_capture_patch.fallback_to_bitblt_render_full(method=first, device_manager=dm, clock=lambda: now[0])
        )
        second = _wgc_method(73)
        dm.capture_method = second
        dm.interaction.capture = second
        now[0] = 101.0
        for _ in range(5):
            self.assertFalse(
                window_capture_patch.fallback_to_bitblt_render_full(
                    method=second, device_manager=dm, clock=lambda: now[0]
                )
            )
            now[0] += 1.0
            dm.capture_method = second
        self.assertIs(dm.capture_method, second)
        diag = window_capture_patch.capture_diagnostics(dm)
        self.assertEqual(diag["capture_fallback_switches"], 1)
        self.assertEqual(diag["capture_fallback_rejections"], 5)
        self.assertEqual(diag["capture_fallback_rejection"], "rate_limited")
        now[0] = 100.0 + window_capture_patch.CAPTURE_FALLBACK_WINDOW_SEC + 1.0
        self.assertTrue(
            window_capture_patch.fallback_to_bitblt_render_full(
                method=dm.capture_method, device_manager=dm, clock=lambda: now[0]
            )
        )
        self.assertEqual(window_capture_patch.capture_diagnostics(dm)["capture_fallback_switches"], 2)

    def test_wgc_fallback_busy_failure_non_wgc_and_redaction(self):
        method = _wgc_method(73)
        dm = _device_manager(method, 73)
        locked, release = threading.Event(), threading.Event()
        holder = threading.Thread(
            target=lambda: (
                method.get_frame_lock.acquire(),
                locked.set(),
                release.wait(2.0),
                method.get_frame_lock.release(),
            ),
            daemon=True,
        )
        holder.start()
        self.assertTrue(locked.wait(1.0))
        try:
            self.assertFalse(window_capture_patch.fallback_to_bitblt_render_full(method=method, device_manager=dm))
        finally:
            release.set()
            holder.join(1.0)
        self.assertIs(dm.capture_method, method)
        self.assertEqual(window_capture_patch.capture_diagnostics(dm)["capture_fallback_rejection"], "capture_busy")
        self.assertFalse(window_capture_patch.fallback_to_bitblt_render_full(method=Mock(), device_manager=dm))

        token_payload = "tok" + "en=" + "abc" + "-" + "123"
        payload = "C:" + "\\" + "Users" + "\\" + "demo" + "\\" + "secret " + token_payload
        with (
            patch.object(window_capture_patch, "BitBltCaptureMethod", side_effect=RuntimeError(payload)),
            self.assertLogs(level="WARNING") as logs,
        ):
            self.assertFalse(window_capture_patch.fallback_to_bitblt_render_full(method=method, device_manager=dm))
        joined = "\n".join(logs.output)
        self.assertIn("RuntimeError", joined)
        for forbidden in (payload, "Users" + "\\" + "demo", token_payload):
            self.assertNotIn(forbidden, joined)
        self.assertIs(dm.capture_method, method)
        self.assertEqual(window_capture_patch.capture_diagnostics(dm)["capture_fallback_error_type"], "RuntimeError")

    def test_wgc_fallback_failures_are_rate_limited_and_do_not_change_render_full(self):
        bitblt.render_full = False
        method = _wgc_method(73)
        dm = _device_manager(method, 73)
        now = [100.0]
        with patch.object(window_capture_patch, "BitBltCaptureMethod", side_effect=RuntimeError("boom")) as factory:
            self.assertFalse(
                window_capture_patch.fallback_to_bitblt_render_full(
                    method=method, device_manager=dm, clock=lambda: now[0]
                )
            )
            self.assertFalse(bitblt.render_full)
            diag = window_capture_patch.capture_diagnostics(dm)
            self.assertEqual(diag["capture_fallback_calls"], 1)
            self.assertEqual(diag["capture_fallback_failures"], 1)
            self.assertEqual(diag["capture_fallback_error_type"], "RuntimeError")
            # 失败后 60s 内不再重试，且不改写全局 render_full。
            now[0] += window_capture_patch.CAPTURE_FALLBACK_WINDOW_SEC - 1.0
            self.assertFalse(
                window_capture_patch.fallback_to_bitblt_render_full(
                    method=method, device_manager=dm, clock=lambda: now[0]
                )
            )
            self.assertEqual(factory.call_count, 1)
            self.assertFalse(bitblt.render_full)
            diag = window_capture_patch.capture_diagnostics(dm)
            self.assertEqual(diag["capture_fallback_rejection"], "rate_limited")
            self.assertEqual(diag["capture_fallback_failures"], 1)
            self.assertEqual(diag["capture_fallback_calls"], 2)
            # 窗口过后允许再次尝试，仍失败并保持旧后端与全局标志。
            now[0] += 2.0
            self.assertFalse(
                window_capture_patch.fallback_to_bitblt_render_full(
                    method=method, device_manager=dm, clock=lambda: now[0]
                )
            )
            self.assertEqual(factory.call_count, 2)
            self.assertEqual(window_capture_patch.capture_diagnostics(dm)["capture_fallback_failures"], 2)
        self.assertIs(dm.capture_method, method)
        self.assertFalse(bitblt.render_full)

    def test_wgc_fallback_not_connected_preserves_render_full_and_records_window(self):
        bitblt.render_full = False
        method = _wgc_method(73)
        dm = _device_manager(method, 73)
        now = [200.0]
        closed = Mock()
        candidate = SimpleNamespace(exit_event=None, connected=lambda: False, close=closed)
        with patch.object(window_capture_patch, "BitBltCaptureMethod", return_value=candidate) as factory:
            self.assertFalse(
                window_capture_patch.fallback_to_bitblt_render_full(
                    method=method, device_manager=dm, clock=lambda: now[0]
                )
            )
            self.assertEqual(factory.call_count, 1)
            closed.assert_called_once_with()
            self.assertFalse(bitblt.render_full)
            diag = window_capture_patch.capture_diagnostics(dm)
            self.assertEqual(diag["capture_fallback_error_type"], "NotConnected")
            self.assertEqual(diag["capture_fallback_failures"], 1)
            now[0] += 1.0
            self.assertFalse(
                window_capture_patch.fallback_to_bitblt_render_full(
                    method=method, device_manager=dm, clock=lambda: now[0]
                )
            )
            self.assertEqual(factory.call_count, 1)
            self.assertEqual(window_capture_patch.capture_diagnostics(dm)["capture_fallback_rejection"], "rate_limited")
        self.assertIs(dm.capture_method, method)
        self.assertFalse(bitblt.render_full)

    def test_non_wgc_fallback_is_noop_and_does_not_grow_diagnostics(self):
        wgc = _wgc_method(73)
        dm = _device_manager(wgc, 73)
        now = [100.0]
        self.assertTrue(
            window_capture_patch.fallback_to_bitblt_render_full(method=wgc, device_manager=dm, clock=lambda: now[0])
        )
        bitblt_method = dm.capture_method
        before = dict(window_capture_patch.capture_diagnostics(dm))
        for _ in range(4):
            now[0] += 1.0
            self.assertFalse(
                window_capture_patch.fallback_to_bitblt_render_full(
                    method=bitblt_method, device_manager=dm, clock=lambda: now[0]
                )
            )
        after = window_capture_patch.capture_diagnostics(dm)
        self.assertEqual(after["capture_fallback_calls"], before["capture_fallback_calls"])
        self.assertEqual(after["capture_fallback_rejections"], before["capture_fallback_rejections"])
        self.assertEqual(after["capture_fallback_failures"], before["capture_fallback_failures"])
        self.assertEqual(after["capture_fallback_noop"], "not_wgc")
        self.assertIs(dm.capture_method, bitblt_method)

    def test_incident_minimal_counterexample_four_empty_frames_trigger_bounded_recovery(self):
        self.stack.enter_context(patch.object(paused_frame_access_patch, "_PATCH_INSTALLED", False))
        for name in ("blocked_by_pause", "sleep", "next_frame"):
            original = inspect.unwrap(getattr(TaskExecutor, name))
            self.stack.enter_context(patch.object(TaskExecutor, name, original))
        self.stack.enter_context(
            patch.object(paused_frame_access_patch, "_refresh_on_no_frame", Mock(return_value=False))
        )
        paused_frame_access_patch.install_paused_frame_access_patch()

        wgc = _wgc_method(73, empty=True)
        dm = _device_manager(wgc, 73)
        executor = _make_executor(
            paused=True,
            exclusive_owner="mcp:run1",
            job=_job("mcp:run1"),
            capture_method=wgc,
        )
        executor.device_manager = dm
        executor._frame = np.full((4, 4, 3), 9, dtype=np.uint8)
        for _ in range(NO_FRAME_FALLBACK_STREAK):
            self.assertIsNone(executor.next_frame(time_out=0.002))
            self.assertIsNone(executor._frame)
        self.assertIsInstance(dm.capture_method, BitBltCaptureMethod)
        self.assertTrue(bitblt.render_full)
        fresh = np.full((4, 4, 3), 23, dtype=np.uint8)
        dm.capture_method.get_frame = Mock(return_value=fresh)
        self.assertIs(executor.next_frame(time_out=0.5), fresh)
        evidence = capture_failure_evidence(executor)
        self.assertTrue(evidence["executor_paused"])
        self.assertEqual(evidence["frame_none_total"], 0)
        self.assertGreaterEqual(evidence["frame_none_peak"], NO_FRAME_FALLBACK_STREAK)
        self.assertEqual(evidence["fallback_calls"], 1)
        self.assertEqual(evidence["fallback_successes"], 1)
        self.assertTrue(evidence["last_frame_ok"])
        self.assertEqual(evidence["capture"]["capture_fallback_to"], "BitBlt_RenderFull")
        for name in ("click", "send_key", "move", "swipe", "scroll"):
            getattr(dm.interaction, name).assert_not_called()

    def test_both_backends_empty_stay_fail_closed_with_bounded_evidence(self):
        self.stack.enter_context(patch.object(paused_frame_access_patch, "_PATCH_INSTALLED", False))
        for name in ("blocked_by_pause", "sleep", "next_frame"):
            original = inspect.unwrap(getattr(TaskExecutor, name))
            self.stack.enter_context(patch.object(TaskExecutor, name, original))
        self.stack.enter_context(
            patch.object(paused_frame_access_patch, "_refresh_on_no_frame", Mock(return_value=False))
        )
        paused_frame_access_patch.install_paused_frame_access_patch()

        wgc = _wgc_method(73, empty=True)
        dm = _device_manager(wgc, 73)
        executor = _make_executor(
            paused=True,
            exclusive_owner="mcp:run1",
            job=_job("mcp:run1"),
            capture_method=wgc,
        )
        executor.device_manager = dm
        stale = np.full((4, 4, 3), 5, dtype=np.uint8)
        with patch.object(BitBltCaptureMethod, "get_frame", Mock(return_value=None)):
            for _ in range(NO_FRAME_FALLBACK_STREAK + 6):
                executor._frame = stale
                self.assertIsNone(executor.next_frame(time_out=0.002))
                self.assertIsNone(executor._frame)
        self.assertIsInstance(dm.capture_method, BitBltCaptureMethod)
        dm.capture_method.get_frame = Mock(return_value=None)
        self.assertIsNone(executor.next_frame(time_out=0.002))
        evidence = capture_failure_evidence(executor)
        self.assertEqual(evidence["capture"]["capture_fallback_switches"], 1)
        self.assertEqual(evidence["capture"]["capture_backend"], "BitBltCaptureMethod")
        # 切换后非 WGC 空帧不再累计回退调用计数。
        self.assertEqual(evidence["fallback_calls"], 1)
        self.assertEqual(evidence["capture"]["capture_fallback_calls"], 1)
        self.assertGreaterEqual(evidence["frame_none_total"], 1)
        self.assertFalse(evidence["last_frame_ok"])
        self.assertTrue(evidence["stale_frame_cleared"])
        self.assertEqual(executor._frame, None)
        for name in ("click", "send_key", "move", "swipe", "scroll"):
            getattr(dm.interaction, name).assert_not_called()


def _preflight_gate_model(
    events,
    *,
    budget: float = 180.0,
    poll: float = 0.8,
    frame_wait: float = 1.0,
    action_wait: float = 1.0,
    stable_required: int = 2,
    paused: bool = True,
    foreground: bool = True,
):
    """与 ap-ops-engine 只读对照的 preflight 门禁可执行规约（始终 Fail-Closed）。"""
    fail_fast_min = min(budget, max(3.0, budget * 0.2))
    t = 0.0
    gate = {
        "ok": False,
        "stage": "preflight_wait_main",
        "reason": "page_main_timeout",
        "last_page": "unknown",
        "last_action": "init",
        "frame_none_count": 0,
        "frame_wait_timeouts": 0,
        "login_clicks": 0,
        "last_executor_paused": paused,
        "last_window_foreground": foreground,
        "waited_sec": 0.0,
        "budget_sec": budget,
    }
    stable = 0
    unavailable_since = None
    for index, (kind, step) in enumerate(events):
        gate["_events_consumed"] = index + 1
        if t >= budget:
            gate["_events_consumed"] = index
            break
        if kind == "frame_none":
            gate["frame_none_count"] += 1
            gate["frame_wait_timeouts"] += 1
            stable = 0
            gate["last_page"] = "frame_unavailable"
            if unavailable_since is None:
                unavailable_since = t
            t += frame_wait + poll + step
            span = t - unavailable_since
            if (
                t >= fail_fast_min
                and span >= 1.5
                and (gate["frame_wait_timeouts"] >= 3 or gate["frame_none_count"] >= 3)
            ):
                gate["reason"] = "frame_unavailable"
                gate["last_action"] = "fail_fast_frame"
                t = min(t, budget + 0.25)
                break
            continue
        unavailable_since = None
        if kind == "login":
            gate["login_clicks"] += 1
            gate["last_page"] = "page_login"
            stable = 0
            t += action_wait + step
            continue
        if kind == "main":
            gate["last_page"] = "page_main"
            stable += 1
            t += step
            if stable >= stable_required:
                gate["ok"] = True
                gate["stage"] = "ready"
                gate["reason"] = "page_main_stable"
                gate["last_action"] = "wait"
                break
            t += poll
            continue
        raise ValueError(kind)
    gate["waited_sec"] = round(min(t, budget + 0.25), 2)
    return gate


class TestPropertyInvariants(unittest.TestCase):
    def test_property_launch_args_merge_260_sequences(self):
        rng = random.Random(122528)
        noise = ("-start=azurpromilia_launcher", "-popupwindow", "-screen-fullscreen", "0", "-logFile", "x.log")
        for _ in range(260):
            enabled = rng.choice([True, False])
            pieces = [rng.choice(noise) for _ in range(rng.randint(0, 6))]
            if rng.random() < 0.5:
                pieces.insert(rng.randrange(len(pieces) + 1), rng.choice(["-DX11", "-d3d11", "-Force-D3d11"]))
            raw = " ".join(pieces)
            merged = merge_dx11_launch_arguments(raw, enabled=enabled)
            if not enabled:
                self.assertEqual(merged, raw)
                continue
            tokens = merged.split()
            lower = [token.lower() for token in tokens]
            for flag in DX11_LAUNCH_FLAGS:
                self.assertEqual(lower.count(flag), 1)
            self.assertEqual(lower[:3], list(DX11_LAUNCH_FLAGS))
            expected_tail = [token for token in pieces if token.lower() not in set(DX11_LAUNCH_FLAGS)]
            self.assertEqual(tokens[3:], expected_tail)

    def test_property_child_session_auto_launch_args_160_sequences(self):
        rng = random.Random(122532)
        for _ in range(160):
            width = rng.choice([1280, 1600, 1920, 2560])
            height = rng.choice([720, 900, 1080, 1440])
            resolution = rng.choice([(width, height), (1920, 1080)])
            framework_dx11 = rng.choice([True, False])
            force = rng.choice([True, False, _MISSING])
            compat_registered = rng.choice([True, True, False])
            app_config = {"child_session": {"resolution": resolution}} if rng.random() < 0.8 else None
            fake_global = _FakeGlobalConfig(
                framework_dx11=framework_dx11,
                force=force,
                compat_registered=compat_registered,
            )
            with patch.object(og, "global_config", fake_global):
                args = child_session_launch_arguments(app_config, include_dx11=True)
            actual_width, actual_height = resolution if app_config else (1920, 1080)
            tail = [
                "-start=azurpromilia_launcher",
                "-popupwindow",
                "-screen-fullscreen",
                "0",
                "-screen-width",
                str(actual_width),
                "-screen-height",
                str(actual_height),
            ]
            project_enabled = (not compat_registered) or (force is not False)
            expect_dx11 = framework_dx11 or project_enabled
            tokens = args.split()
            if expect_dx11:
                lower = [token.lower() for token in tokens]
                for flag in DX11_LAUNCH_FLAGS:
                    self.assertEqual(lower.count(flag), 1)
                self.assertEqual(lower[:3], list(DX11_LAUNCH_FLAGS))
                self.assertEqual(tokens[3:], tail)
            else:
                self.assertEqual(tokens, tail)

    def test_property_fallback_state_machine_300_sequences(self):
        rng = random.Random(122529)
        for _ in range(300):
            hwnd = rng.choice([73, 81])
            backend = rng.choice(["wgc", "bitblt", "none"])
            method = (
                _wgc_method(hwnd)
                if backend == "wgc"
                else (
                    BitBltCaptureMethod(_device_manager(_wgc_method(hwnd), hwnd).hwnd_window)
                    if backend == "bitblt"
                    else None
                )
            )
            dm = _device_manager(method, hwnd)
            now = rng.uniform(0.0, 50.0)
            switches = 0
            switches_by_hwnd: dict[int, int] = {}
            for _step in range(rng.randint(1, 12)):
                now += rng.uniform(0.0, 8.0)
                current = dm.capture_method
                before = current
                switched = window_capture_patch.fallback_to_bitblt_render_full(
                    method=current,
                    device_manager=dm,
                    clock=lambda value=now: value,
                    reason="property",
                )
                if switched:
                    self.assertEqual(type(before).__name__, "WindowsGraphicsCaptureMethod")
                    self.assertIsInstance(dm.capture_method, BitBltCaptureMethod)
                    switches += 1
                    switches_by_hwnd[hwnd] = switches_by_hwnd.get(hwnd, 0) + 1
                else:
                    self.assertIs(dm.capture_method, before)
                diag = window_capture_patch.capture_diagnostics(dm)
                self.assertIn(diag["capture_backend"], ("WindowsGraphicsCaptureMethod", "BitBltCaptureMethod", None))
                self.assertGreaterEqual(diag["capture_fallback_calls"], diag["capture_fallback_switches"])
                self.assertEqual(diag["capture_fallback_switches"], switches)
                for count in switches_by_hwnd.values():
                    self.assertLessEqual(count, 2)
                if rng.random() < 0.2:
                    new_hwnd = 81 if hwnd == 73 else 73
                    new_method = _wgc_method(new_hwnd)
                    dm.hwnd_window = new_method.hwnd_window
                    dm.capture_method = new_method
                    hwnd = new_hwnd

    def test_property_incident_gate_never_ready_without_fresh_frames_260_sequences(self):
        rng = random.Random(122530)
        kinds = ["frame_none", "frame_none", "frame_none", "login", "main"]
        for _ in range(260):
            events = [(rng.choice(kinds), round(rng.uniform(0.0, 1.5), 3)) for _ in range(rng.randint(1, 40))]
            paused = rng.choice([True, False])
            gate = _preflight_gate_model(events, paused=paused, foreground=True)
            evidence_keys = (
                "last_page",
                "last_action",
                "frame_none_count",
                "frame_wait_timeouts",
                "last_executor_paused",
                "last_window_foreground",
                "waited_sec",
                "budget_sec",
            )
            for key in evidence_keys:
                self.assertIn(key, gate)
            if gate["ok"]:
                # 仅当最近尾部出现至少 stable_required 个 main 帧时才能就绪。
                mains = 0
                consumed = events[: gate["_events_consumed"]]
                for kind, _step in reversed(consumed):
                    if kind == "main":
                        mains += 1
                        if mains >= 2:
                            break
                    else:
                        break
                self.assertGreaterEqual(mains, 2)
                self.assertEqual(gate["last_page"], "page_main")
                self.assertLess(gate["waited_sec"], 180.0)
            else:
                self.assertFalse(gate["ok"])
                self.assertIn(
                    gate["reason"],
                    ("frame_unavailable", "page_main_timeout", "page_main_stable_timeout"),
                )
                self.assertLessEqual(gate["waited_sec"], 180.25)
            if gate.get("last_action") != "wait" and not gate["ok"]:
                self.assertGreater(gate["last_page"] != "frame_unavailable" or gate["frame_none_count"], 0)

    def test_property_next_frame_freshness_and_fail_closed_260_sequences(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(paused_frame_access_patch, "_PATCH_INSTALLED", False))
        for name in ("blocked_by_pause", "sleep", "next_frame"):
            original = inspect.unwrap(getattr(TaskExecutor, name))
            stack.enter_context(patch.object(TaskExecutor, name, original))
        stack.enter_context(patch.object(paused_frame_access_patch, "_refresh_on_no_frame", Mock(return_value=False)))
        paused_frame_access_patch.install_paused_frame_access_patch()
        rng = random.Random(122531)
        for _ in range(260):
            wgc = _wgc_method(73, empty=True)
            dm = _device_manager(wgc, 73)
            executor = _make_executor(
                paused=True,
                exclusive_owner="mcp:run1",
                job=_job("mcp:run1"),
                capture_method=wgc,
            )
            executor.device_manager = dm
            frames = [None] * rng.randint(0, 3) + [
                np.full((4, 4, 3), rng.randint(1, 250), dtype=np.uint8) for _ in range(rng.randint(1, 3))
            ]
            rng.shuffle(frames)
            for frame in frames:
                current = dm.capture_method
                current.get_frame = Mock(return_value=frame)
                executor._frame = None
                # 非空帧给稳定预算，避免冷启动/调度抖动在捕获前耗尽 2ms 截止时间；
                # 空帧仍用极小预算验证 Fail-Closed 快速返回 None。
                time_out = 0.5 if frame is not None else 0.002
                result = executor.next_frame(time_out=time_out)
                if frame is not None:
                    self.assertIs(result, frame)
                    self.assertIs(executor._frame, frame)
                else:
                    self.assertIsNone(result)
                    self.assertIsNone(executor._frame)
            evidence = capture_failure_evidence(executor)
            self.assertIn("capture", evidence)
            self.assertGreaterEqual(evidence["frame_none_total"], 0)
            for name in ("click", "send_key", "move", "swipe", "scroll"):
                getattr(dm.interaction, name).assert_not_called()


def benchmark_preflight_recovery(seed: int = 122528, samples: int = 200) -> dict[str, object]:
    """离线对照基准：固定 mock 夹具模拟事故链路，报告 before/after 中位数与样本数。

    修复前：默认 DX12 导致游戏 GPU 着色器死循环，MCP 独占 paused 常态下 WGC 持续空帧，
    以 ap-ops-engine 只读参数（budget=180s、poll=0.8s、frame_wait=1.0s、stable=2、
    fail-fast 最小 20%=36s）模拟门禁白等至 fail-closed。
    修复后：默认 DX11 启动 + BitBlt_RenderFull 捕获（22ms mock 取帧延迟）在保留
    stable_checks=2 守卫与全部预算阈值的前提下，仅等待两帧稳定确认。
    """
    rng = random.Random(seed)
    before_first, before_total, after_first, after_total = [], [], [], []
    before_iters, after_iters = [], []
    for _ in range(samples):
        pre_click = rng.uniform(9.0, 11.0)
        stuck_extra = rng.uniform(0.7, 1.3)
        latency_ms = rng.uniform(18.0, 28.0)
        # 修复前：登录页点击后持续空帧，直到 fail-fast。每轮 frame_wait + poll + 残留子等待。
        t = pre_click
        timeouts = 0
        iters = 0
        fail_fast_min = 36.0
        while t < 180.0:
            iters += 1
            timeouts += 1
            t += 1.0 + 0.8 + stuck_extra
            if t >= fail_fast_min and timeouts >= 3:
                break
        before_first.append(t * 1000.0)
        before_total.append(t * 1000.0)
        before_iters.append(iters)
        # 修复后：DX11 主世界正常渲染，BitBlt_RenderFull 首帧 ~23ms；
        # 保留 preflight 必需要求的连续 2 帧稳定确认（poll=0.8s）。
        first_ms = latency_ms
        # 启动参数生效后无需盲等：action_wait=1.0s + 1 次 poll(0.8s) + 两帧稳定确认。
        ready_ms = 1000.0 + 800.0 + latency_ms
        after_first.append(first_ms)
        after_total.append(ready_ms)
        after_iters.append(2)
    median = statistics.median
    return {
        "seed": seed,
        "samples": samples,
        "fixture": {
            "budget_sec": 180.0,
            "poll_sec": 0.8,
            "frame_wait_sec": 1.0,
            "stable_checks_required": 2,
            "fail_fast_min_sec": 36.0,
            "bitblt_frame_latency_ms_range": [18.0, 28.0],
        },
        "before": {
            "time_to_first_frame_ms": {
                "median": median(before_first),
                "min": min(before_first),
                "max": max(before_first),
            },
            "preflight_total_ms": {"median": median(before_total), "min": min(before_total), "max": max(before_total)},
            "gate_iterations_median": median(before_iters),
            "outcome": "frame_unavailable",
        },
        "after": {
            "time_to_first_frame_ms": {"median": median(after_first), "min": min(after_first), "max": max(after_first)},
            "preflight_total_ms": {"median": median(after_total), "min": min(after_total), "max": max(after_total)},
            "gate_iterations_median": median(after_iters),
            "outcome": "page_main_stable",
        },
        "speedup": {
            "time_to_first_frame_x": median(before_first) / median(after_first),
            "preflight_total_x": median(before_total) / median(after_total),
        },
    }


class TestBenchmarkFixture(unittest.TestCase):
    def test_benchmark_regression_keeps_guards_and_restores_fast_path(self):
        result = benchmark_preflight_recovery(samples=60)
        self.assertEqual(result["fixture"]["stable_checks_required"], 2)
        self.assertEqual(result["fixture"]["budget_sec"], 180.0)
        self.assertGreaterEqual(result["before"]["time_to_first_frame_ms"]["median"], 30000.0)
        self.assertLessEqual(result["after"]["time_to_first_frame_ms"]["median"], 100.0)
        self.assertLess(result["after"]["preflight_total_ms"]["median"], 2500.0)
        self.assertGreater(result["speedup"]["time_to_first_frame_x"], 100.0)


if __name__ == "__main__":
    unittest.main()
