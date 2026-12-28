import inspect
import os
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Protocol, cast
from unittest.mock import Mock, patch

import numpy as np
import psutil
from ok import og
from ok.core import start_controller
from ok.device.capture import BitBltCaptureMethod
from ok.device.capture_methods.hwnd_window import HwndWindow
from ok.device.DeviceManager import DeviceManager

from src.config import config
from src.data.feature_list import FeatureList
from src.patches import (
    start_controller_connected_patch,
    start_login_page_patch,
    startup_patches,
    task_login_patch,
)


class _PatchedStartController(Protocol):
    LOGIN_PAGE_POLL_INTERVAL: float
    LOGIN_PAGE_REFRESH_INTERVAL: float
    LOGIN_PAGE_CAPTURE_BUSY_WAIT: float


def _make_fake_process(
    *,
    running: bool = True,
    status: str = "running",
    name: str = "AzurPromilia.exe",
    exe: str = r"F:\AzurPromilia\AzurPromilia_Game\AzurPromilia.exe",
) -> Mock:
    proc = Mock()
    proc.is_running.return_value = running
    proc.status.return_value = status
    proc.name.return_value = name
    proc.exe.return_value = exe
    return proc


class TestStartControllerConnectedPatch(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        ctrl_cls = start_controller.StartController
        self.stack.enter_context(patch.object(ctrl_cls, "start_device", ctrl_cls.start_device))
        self.stack.enter_context(patch.object(ctrl_cls, "_wait_until_device_ready", ctrl_cls._wait_until_device_ready))
        self.stack.enter_context(patch.object(ctrl_cls, "check_device_error", ctrl_cls.check_device_error))
        self.stack.enter_context(patch.object(ctrl_cls, "check_resolution", ctrl_cls.check_resolution))
        self.stack.enter_context(patch.object(ctrl_cls, "start", ctrl_cls.start))
        self.stack.enter_context(patch.object(ctrl_cls, "_mark_task_enabled", ctrl_cls._mark_task_enabled))
        self.stack.enter_context(patch.object(ctrl_cls, "_do_start", ctrl_cls._do_start))
        for attr in (
            "_wait_until_login_page",
            "LOGIN_PAGE_POLL_INTERVAL",
            "LOGIN_PAGE_REFRESH_INTERVAL",
            "LOGIN_PAGE_ERROR_LOG_INTERVAL",
            "LOGIN_PAGE_CAPTURE_BUSY_WAIT",
        ):
            if hasattr(ctrl_cls, attr):
                self.stack.enter_context(patch.object(ctrl_cls, attr, getattr(ctrl_cls, attr)))
            else:
                self.stack.callback(lambda name=attr: delattr(ctrl_cls, name) if hasattr(ctrl_cls, name) else None)

        from ok.task.TaskExecutor import TaskExecutor

        self.stack.enter_context(
            patch.object(TaskExecutor, "_prepare_task_for_run", TaskExecutor._prepare_task_for_run)
        )
        self.stack.enter_context(patch.object(TaskExecutor, "start", TaskExecutor.start))
        self.stack.enter_context(patch.object(TaskExecutor, "next_task", TaskExecutor.next_task))
        self.stack.enter_context(patch.object(DeviceManager, "do_start", DeviceManager.do_start))
        self.stack.enter_context(patch.object(HwndWindow, "update_window", HwndWindow.update_window))

        self.stack.enter_context(patch.object(start_login_page_patch, "_PATCH_INSTALLED", False))
        self.stack.enter_context(patch.object(task_login_patch, "_PATCH_INSTALLED", False))
        self.stack.enter_context(patch.object(start_controller_connected_patch, "_PATCH_INSTALLED", False))

        # 按与 startup_patches 相同的生产顺序安装三条启动相关补丁
        start_login_page_patch.install_start_login_page_patch()
        task_login_patch.install_task_login_patch()
        start_controller_connected_patch.install_start_controller_connected_patch()

        patched = cast(_PatchedStartController, ctrl_cls)
        patched.LOGIN_PAGE_POLL_INTERVAL = 0.01
        patched.LOGIN_PAGE_REFRESH_INTERVAL = 0.01
        patched.LOGIN_PAGE_CAPTURE_BUSY_WAIT = 0.01

    def _enter_live_window_mocks(
        self,
        *,
        is_window: bool = True,
        is_iconic: bool = False,
        is_visible: bool = True,
        class_name: str = "UnityWndClass",
        client_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
        pid: int = 4321,
        process: Mock | Exception | None = None,
    ) -> None:
        fake_win32gui = Mock()
        fake_win32gui.IsWindow.return_value = is_window
        fake_win32gui.IsIconic.return_value = is_iconic
        fake_win32gui.IsWindowVisible.return_value = is_visible
        fake_win32gui.GetClassName.return_value = class_name
        fake_win32gui.GetClientRect.return_value = client_rect

        fake_win32process = Mock()
        fake_win32process.GetWindowThreadProcessId.return_value = (100, pid)

        fake_psutil = Mock()
        fake_psutil.Error = psutil.Error
        fake_psutil.AccessDenied = psutil.AccessDenied
        fake_psutil.NoSuchProcess = psutil.NoSuchProcess
        fake_psutil.STATUS_ZOMBIE = psutil.STATUS_ZOMBIE
        if isinstance(process, Exception):
            fake_psutil.Process.side_effect = process
        else:
            fake_psutil.Process.return_value = _make_fake_process() if process is None else process

        self.stack.enter_context(patch.object(start_controller_connected_patch, "win32gui", fake_win32gui))
        self.stack.enter_context(patch.object(start_controller_connected_patch, "win32process", fake_win32process))
        self.stack.enter_context(patch.object(start_controller_connected_patch, "psutil", fake_psutil))

    def _build_start_env(self, *, device: dict, capture_method: Mock, feature_set: Mock):
        directory = self.stack.enter_context(TemporaryDirectory(prefix="AzurPromiliaTest_"))
        exe = Path(directory, "AzurPromilia.exe")
        exe.touch()
        device.setdefault("full_path", str(exe))

        device_manager = Mock()
        device_manager.uses_child_session.return_value = False
        device_manager.get_preferred_device.return_value = device
        device_manager.get_exe_path.return_value = str(exe)
        device_manager.capture_method = capture_method
        device_manager.hwnd_window = capture_method.hwnd_window
        device_manager.windows_capture_config = {
            "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
            "hwnd_class": "UnityWndClass",
        }

        executor = SimpleNamespace(
            feature_set=feature_set,
            ocr_lib=Mock(),
            check_frame_and_resolution=Mock(return_value=(True, "1920x1080")),
        )
        global_config = Mock()
        global_config.get_config.return_value = {"Launch with DX11": False}
        communicate = Mock()

        self.stack.enter_context(patch.object(og, "device_manager", device_manager))
        self.stack.enter_context(patch.object(og, "executor", executor, create=True))
        self.stack.enter_context(patch.object(og, "global_config", global_config, create=True))
        self.stack.enter_context(patch.object(start_controller, "Handler"))
        self.stack.enter_context(patch.object(start_controller, "is_admin", return_value=True))
        self.stack.enter_context(patch.object(start_controller, "communicate", communicate))
        startfile_mock = self.stack.enter_context(patch.object(os, "startfile"))

        exit_event = threading.Event()
        watchdog = threading.Timer(5, exit_event.set)
        watchdog.start()
        self.stack.callback(watchdog.cancel)
        controller = start_controller.StartController(config, exit_event)
        self.stack.enter_context(patch.object(controller, "_wait_until_started_window_stable", return_value=True))
        return controller, device_manager, communicate, startfile_mock

    def test_live_game_window_prevents_false_relaunch_and_page_login_wait(self):
        home_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        capture_ready = {"value": False}

        capture_method = Mock(spec=BitBltCaptureMethod)
        capture_method.hwnd_window = Mock(hwnd=365039710, top_hwnd=365039710, pos_valid=True, exists=True)
        capture_method.connected.side_effect = lambda: capture_ready["value"]
        capture_method.get_frame.return_value = home_frame

        feature_set = Mock()
        feature_set.check_size.return_value = True
        feature_set.find_feature.return_value = []

        device = {
            "device": "windows",
            "nick": "AzurPromilia",
            "connected": False,
            "real_hwnd": 365039710,
            "width": 1920,
            "height": 1080,
            "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
        }
        controller, dm, communicate, startfile_mock = self._build_start_env(
            device=device,
            capture_method=capture_method,
            feature_set=feature_set,
        )
        self._enter_live_window_mocks(process=_make_fake_process(exe=str(device["full_path"])))
        dm.do_refresh.side_effect = lambda current=False: capture_ready.__setitem__("value", True)

        with patch("src.core.game_window.local_capture_hwnd", return_value=365039710):
            self.assertTrue(controller.start_device(initial_refresh_done=True))

        self.assertTrue(device["connected"])
        startfile_mock.assert_not_called()
        dm.do_refresh.assert_called_once_with(True)
        capture_method.get_frame.assert_called_once_with(busy_wait=1)
        self.assertEqual(
            [call.args[1] for call in feature_set.find_feature.call_args_list],
            [FeatureList.confirm_button.value],
        )
        communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_do_start_preserves_connected_when_capture_transiently_disconnected(self):
        self._enter_live_window_mocks()

        for notify in (False, True):
            with self.subTest(notify=notify):
                preferred = {
                    "device": "windows",
                    "nick": "AzurPromilia",
                    "connected": True,
                    "real_hwnd": 365039710,
                    "width": 1920,
                    "height": 1080,
                    "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
                    "full_path": r"F:\AzurPromilia\AzurPromilia_Game\AzurPromilia.exe",
                }
                dm = DeviceManager.__new__(DeviceManager)
                dm_any = cast(Any, dm)
                dm_any.device_dict = {"pc_365039710": preferred}
                dm_any.config = {"preferred": "pc_365039710", "capture": "windows"}
                dm_any.windows_capture_config = {
                    "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
                    "hwnd_class": "UnityWndClass",
                }
                dm_any.child_session_config = None
                dm_any.hwnd_window = Mock(hwnd=365039710, exists=True)
                dm_any.capture_method = Mock()
                dm_any.capture_method.connected.return_value = False
                dm_any.win_interaction_class = type("FakeInteraction", (), {"__init__": lambda self, cap, win: None})
                dm_any.interaction = dm_any.win_interaction_class(dm_any.capture_method, dm_any.hwnd_window)
                dm_any.ensure_hwnd = Mock()
                dm_any.use_windows_capture = Mock()
                dm_any._leave_child_session = Mock()

                bus = Mock()
                with (
                    patch.object(start_controller_connected_patch, "communicate", bus),
                    patch("ok.device.DeviceManager.communicate", bus),
                ):
                    dm.do_start(notify=notify)

                self.assertTrue(preferred["connected"])
                if notify:
                    self.assertGreaterEqual(bus.adb_devices.emit.call_count, 1)
                else:
                    bus.adb_devices.emit.assert_not_called()

    def test_hwnd_window_update_window_avoids_zeroing_live_same_target_hwnd(self):
        self._enter_live_window_mocks(is_window=True)

        observed_hwnds: list[int] = []
        hw = HwndWindow.__new__(HwndWindow)
        hw.hwnd = 365039710
        hw.exists = True
        hw.title = None
        hw.exe_names = ["AzurPromilia.exe", "AzurPromiliaJP.exe"]
        hw.frame_width = 0
        hw.frame_height = 0
        hw.player_id = -1
        hw.hwnd_class = "UnityWndClass"
        hw.top_hwnd_class = None
        hw.do_update_window_size = lambda: observed_hwnds.append(hw.hwnd)

        hw.update_window(
            None,
            ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
            0,
            0,
            player_id=-1,
            hwnd_class="UnityWndClass",
            top_hwnd_class=None,
        )
        self.assertEqual(observed_hwnds, [365039710])
        self.assertEqual(hw.hwnd, 365039710)

        # 目标变化时仍走原始重置路径（将 hwnd 清零后重查）
        observed_hwnds.clear()
        hw.update_window(
            "OtherTitle",
            ["Other.exe"],
            0,
            0,
            player_id=-1,
            hwnd_class="UnityWndClass",
            top_hwnd_class=None,
        )
        self.assertEqual(observed_hwnds, [0])

    def test_true_not_started_game_still_launches_and_waits_for_page_login(self):
        self._enter_live_window_mocks(is_window=False)

        splash_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        login_frame = np.ones((1080, 1920, 3), dtype=np.uint8)

        capture_method = Mock(spec=BitBltCaptureMethod)
        capture_method.hwnd_window = Mock(hwnd=999, top_hwnd=999, pos_valid=True, exists=False)
        capture_method.connected.return_value = True
        capture_method.get_frame.side_effect = [splash_frame, splash_frame, login_frame]

        feature_set = Mock()
        feature_set.check_size.return_value = True
        feature_set.find_feature.side_effect = lambda frame, name, **kw: (
            [object()] if frame is login_frame and name == FeatureList.login_setting.value else []
        )

        device = {
            "device": "windows",
            "nick": "AzurPromilia",
            "connected": False,
            "real_hwnd": 0,
            "width": 0,
            "height": 0,
            "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
        }
        controller, _, communicate, startfile_mock = self._build_start_env(
            device=device,
            capture_method=capture_method,
            feature_set=feature_set,
        )

        with patch("src.core.game_window.local_capture_hwnd", return_value=999):
            self.assertTrue(controller.start_device(initial_refresh_done=True))

        startfile_mock.assert_called_once()
        self.assertEqual(capture_method.get_frame.call_count, 3)
        communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_crashed_or_invalid_windows_are_not_treated_as_live(self):
        base_device = {
            "device": "windows",
            "connected": False,
            "real_hwnd": 365039710,
            "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
            "full_path": r"F:\AzurPromilia\AzurPromilia_Game\AzurPromilia.exe",
        }
        dm = Mock()
        dm.uses_child_session.return_value = False
        dm.windows_capture_config = {
            "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
            "hwnd_class": "UnityWndClass",
        }

        cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
            ("zero_hwnd", {**base_device, "real_hwnd": 0}, {}),
            ("dead_hwnd", base_device, {"is_window": False}),
            ("minimized", base_device, {"is_iconic": True}),
            ("hidden", base_device, {"is_visible": False}),
            ("zero_size", base_device, {"client_rect": (0, 0, 0, 0)}),
            ("tiny_size", base_device, {"client_rect": (0, 0, 80, 80)}),
            ("wrong_class", base_device, {"class_name": "OtherWndClass"}),
            ("zero_pid", base_device, {"pid": 0}),
            ("no_such_process", base_device, {"process": psutil.NoSuchProcess(4321)}),
            ("not_running", base_device, {"process": _make_fake_process(running=False)}),
            ("zombie_process", base_device, {"process": _make_fake_process(status=psutil.STATUS_ZOMBIE)}),
            (
                "recycled_hwnd_other_exe",
                base_device,
                {"process": _make_fake_process(name="notepad.exe", exe=r"C:\Windows\notepad.exe")},
            ),
            (
                "same_basename_different_full_path",
                base_device,
                {"process": _make_fake_process(name="AzurPromilia.exe", exe=r"C:\Evil\AzurPromilia.exe")},
            ),
            ("non_windows_device", {**base_device, "device": "adb"}, {}),
        ]

        for label, device_case, mock_kwargs in cases:
            with self.subTest(case=label):
                self._enter_live_window_mocks(**mock_kwargs)
                self.assertFalse(start_controller_connected_patch.is_live_game_window(device_case, dm))

        # expected_names 与 expected_full_path 同为空时必须 fail-closed 返回 False
        with self.subTest(case="empty_exe_and_full_path_fail_closed"):
            self._enter_live_window_mocks()
            empty_dm = Mock()
            empty_dm.uses_child_session.return_value = False
            empty_dm.windows_capture_config = {}
            empty_device = {"device": "windows", "connected": False, "real_hwnd": 365039710}
            self.assertFalse(start_controller_connected_patch.is_live_game_window(empty_device, empty_dm))

        # proc.exe 因 AccessDenied 不可读时回退 basename 比对
        with self.subTest(case="proc_exe_access_denied_falls_back_to_basename"):
            restricted_proc = _make_fake_process(name="AzurPromilia.exe")
            restricted_proc.exe.side_effect = psutil.AccessDenied(4321)
            self._enter_live_window_mocks(process=restricted_proc)
            self.assertTrue(start_controller_connected_patch.is_live_game_window(base_device, dm))

        # 子会话走独立连接逻辑，不受本机窗口兜底影响
        with self.subTest(case="child_session"):
            self._enter_live_window_mocks()
            child_dm = Mock()
            child_dm.uses_child_session.return_value = True
            self.assertFalse(start_controller_connected_patch.is_live_game_window(base_device, child_dm))

    def test_capture_method_connected_logs_warning_on_exception(self):
        dm = Mock()
        dm.capture_method.connected.side_effect = RuntimeError("wgc boom")
        with patch.object(start_controller_connected_patch.logger, "warning") as warn_mock:
            self.assertFalse(start_controller_connected_patch._capture_method_connected(dm))
        warn_mock.assert_called_once()
        self.assertIn("wgc boom", warn_mock.call_args.args[0])

    def test_crashed_game_with_stale_hwnd_still_relaunches(self):
        self._enter_live_window_mocks(is_window=False)

        login_frame = np.ones((1080, 1920, 3), dtype=np.uint8)
        capture_method = Mock(spec=BitBltCaptureMethod)
        capture_method.hwnd_window = Mock(hwnd=555, top_hwnd=555, pos_valid=True, exists=False)
        capture_method.connected.return_value = True
        capture_method.get_frame.return_value = login_frame

        feature_set = Mock()
        feature_set.check_size.return_value = True
        feature_set.find_feature.side_effect = lambda frame, name, **kw: (
            [object()] if name == FeatureList.login_setting.value else []
        )

        device = {
            "device": "windows",
            "nick": "AzurPromilia",
            "connected": False,
            "real_hwnd": 365039710,
            "exe": ["AzurPromilia.exe", "AzurPromiliaJP.exe"],
        }
        controller, _, _, startfile_mock = self._build_start_env(
            device=device,
            capture_method=capture_method,
            feature_set=feature_set,
        )

        with patch("src.core.game_window.local_capture_hwnd", return_value=555):
            self.assertTrue(controller.start_device(initial_refresh_done=True))

        startfile_mock.assert_called_once()

    def test_install_is_idempotent_and_registered_after_login_patches(self):
        before_start = start_controller.StartController.start_device
        before_do_start = DeviceManager.do_start
        before_update = HwndWindow.update_window

        start_controller_connected_patch.install_start_controller_connected_patch()

        self.assertIs(start_controller.StartController.start_device, before_start)
        self.assertIs(DeviceManager.do_start, before_do_start)
        self.assertIs(HwndWindow.update_window, before_update)

        source = inspect.getsource(startup_patches.install_startup_patches)
        pos_login = source.index("install_start_login_page_patch()")
        pos_task_login = source.index("install_task_login_patch()")
        pos_connected = source.index("install_start_controller_connected_patch()")
        self.assertGreater(pos_connected, pos_login)
        self.assertGreater(pos_connected, pos_task_login)


if __name__ == "__main__":
    unittest.main()
