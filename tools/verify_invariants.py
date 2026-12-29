#!/usr/bin/env python3
"""ok-ap-plus WGC 帧访问与捕获恢复不变量可执行规约（新增编号顺延，不改旧项）。

校验项：
- INV-WGC-001：无新帧不放行且旧帧拒绝（next_frame 超时返回 None，缓存帧被清空且不回落旧帧）。
- INV-WGC-002：捕获会话检活/重建有界终止（限频、限窗、非阻塞加锁、失败不无限重试）。
- INV-WGC-003：暂停语义与子等待有界终止（仅独占 ignore_pause 作业的 helper 线程继承忽略暂停；
  真实用户暂停/非独占/owner 不匹配仍阻塞，且跨线程 sleep/next_frame 有界返回）。
- INV-WGC-004：失败零输入（补丁层不调用任何点击/按键/移动/置前接口，不伪造帧）。
- INV-WGC-005：脱敏闭合（日志仅记录异常类型名，源码无宿主用户路径/手机号/凭据原文）。
"""

from __future__ import annotations

import ast
import logging
import random
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_PAUSED_PATCH = REPO_ROOT / "src" / "patches" / "paused_frame_access_patch.py"
_WINDOW_PATCH = REPO_ROOT / "src" / "patches" / "window_capture_patch.py"
_STARTUP_PATCH = REPO_ROOT / "src" / "patches" / "startup_patches.py"
_CHILD_SESSION_PATCH = REPO_ROOT / "src" / "patches" / "child_session_patch.py"
_CHILD_SESSION_INTERACTION = REPO_ROOT / "src" / "interaction" / "child_session.py"
_CONFIG_MODULE = REPO_ROOT / "src" / "config.py"
_WINDOWS_COMPAT = REPO_ROOT / "src" / "core" / "windows_compatibility.py"
_LAUNCH_DX11_PATCH = REPO_ROOT / "src" / "patches" / "launch_dx11_patch.py"
SOURCES = (
    _PAUSED_PATCH,
    _WINDOW_PATCH,
    _STARTUP_PATCH,
    REPO_ROOT / "tests" / "test_paused_frame_access_patch.py",
    Path(__file__).resolve(),
    _WINDOWS_COMPAT,
    _LAUNCH_DX11_PATCH,
    REPO_ROOT / "tests" / "test_windows_dx11_capture_recovery.py",
    _CHILD_SESSION_PATCH,
    _CHILD_SESSION_INTERACTION,
    _CONFIG_MODULE,
)
PATCH_SOURCES = (_PAUSED_PATCH, _WINDOW_PATCH, _STARTUP_PATCH, _WINDOWS_COMPAT, _LAUNCH_DX11_PATCH)
PRODUCTION_SOURCES = (*PATCH_SOURCES, _CHILD_SESSION_PATCH, _CHILD_SESSION_INTERACTION, _CONFIG_MODULE)
# 交互层自身实现 click/send_key 等输入 API；失败路径零输入扫描只覆盖捕获/启动/配置补丁层。
ZERO_INPUT_SOURCES = (*PATCH_SOURCES, _CHILD_SESSION_PATCH, _CONFIG_MODULE)

FORBIDDEN_INPUT_CALLS = frozenset(
    {
        "click",
        "click_relative",
        "send_key",
        "send_key_down",
        "send_key_up",
        "move",
        "move_to",
        "swipe",
        "scroll",
        "drag",
        "ensure_foreground",
        "require_foreground",
        "SetForegroundWindow",
        "PostMessage",
        "SendMessage",
        "keybd_event",
        "mouse_event",
    }
)
FORBIDDEN_FRAME_FABRICATION = frozenset({"zeros", "empty", "full", "ones", "array", "copy"})
_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]+Users[\\/]+(?!(?:<|user\b|demo\b|example\b|placeholder\b|\[REDACTED))[A-Za-z0-9._-]+|"
    r"(?<![A-Za-z0-9_])/Users/(?!(?:<|user\b|demo\b|example\b|placeholder\b|\[REDACTED))[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(r"(?<![\d])(?:1[3-9]\d{9})(?!\d)")
_LONG_NUMBER_RE = re.compile(r"(?<!\d)\d{8,14}(?!\d)")
_KNOWN_NON_UID_NUMBERS = frozenset({"11644473600"})  # Windows FILETIME epoch offset in child-session startup guard.
# 仅豁免上游窗口监控的合法 contextvars 句柄写法 `token = updating.set((self, self.hwnd))`；
# 其余凭据赋值仍按原文拦截，避免放过硬编码密钥。
_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z])"
    r"(?!(?:token\s*=\s*updating\.set\(\(\s*self\s*,\s*self\.hwnd\s*\)\)))"
    r"(?:token|password|passwd|secret|api[_-]?key)\s*[:=]\s*['\"]?[A-Za-z0-9._-]{6,}"
)
_PEM_RE = re.compile("-----" + r"BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE " + "KEY-----")


def _call_names(text: str) -> set[str]:
    tree = ast.parse(text)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _run_in_thread(fn, timeout: float):
    box: dict[str, object] = {}

    def worker():
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=worker, name="invariant_worker", daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(timeout)
    return thread, box, time.monotonic() - started


def _job(owner: str = "mcp:run1", ignore_pause: bool = True):
    return SimpleNamespace(
        owner=owner,
        ignore_pause=ignore_pause,
        capture=None,
        interaction=None,
        cancel_requested=False,
    )


def _make_executor(*, paused=True, exclusive_owner=None, job=None, executor_thread=False, capture_method=None):
    from ok.task.TaskExecutor import TaskExecutor

    executor = object.__new__(TaskExecutor)
    executor._frame = None
    executor._last_frame = None
    executor._last_frame_time = 0.0
    executor._snapshot_enabled = False
    executor._frame_snapshot = None
    executor.paused = paused
    executor.debug_mode = False
    executor.debug = False
    executor.config = {}
    executor.scene = None
    executor.locale = "zh_CN"
    executor.exit_event = threading.Event()
    executor.current_task = SimpleNamespace(
        _enabled=True,
        paused=False,
        sleep_check_interval=-1,
        last_sleep_check_time=0.0,
        in_sleep_check=False,
    )
    executor.current_job = job
    executor._exclusive_owner = exclusive_owner
    executor.thread = threading.current_thread() if executor_thread else object()
    executor.blur_overlay_processor = None
    executor.device_manager = Mock()
    executor.device_manager.in_child_session = False
    executor.device_manager.get_preferred_device.return_value = {"device": "windows", "connected": True}
    method = capture_method if capture_method is not None else Mock()
    if isinstance(method, Mock):
        method.connected.return_value = True
        method.width = 1920
        method.height = 1080
    executor.device_manager.capture_method = method
    executor.device_manager.interaction = Mock()
    executor.device_manager.interaction.should_capture.return_value = True
    executor._job_queue = []
    executor.onetime_task_queue = []
    executor.onetime_tasks = []
    executor.trigger_tasks = []
    executor.lock = threading.Lock()
    return executor


def _patchable_target():
    return SimpleNamespace(
        app_exit_event=threading.Event(),
        exists=True,
        hwnd=73,
        capture_target_signature=(73, 0, 1920, 1080),
        width=1920,
        height=1080,
    )


def _fake_session():
    session = Mock()
    session.closed = False
    session.stale = False
    return session


class _CaptureHandler(logging.Handler):
    def __init__(self, records: list[logging.LogRecord]):
        super().__init__(level=logging.WARNING)
        self.records = records

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def check_inv_wgc_001() -> list[str]:
    """无新帧不放行且旧帧拒绝。"""
    violations: list[str] = []
    import numpy as np
    from ok.task.TaskExecutor import TaskExecutor

    from src.patches import paused_frame_access_patch

    for name in ("blocked_by_pause", "sleep", "next_frame"):
        current = getattr(TaskExecutor, name)
        if getattr(current, "__wrapped__", None) is None:
            violations.append(f"INV-WGC-001 TaskExecutor.{name} patch wrapper missing")
    module_source = Path(paused_frame_access_patch.__file__).read_text(encoding="utf-8")
    if "_last_frame" in module_source:
        violations.append("INV-WGC-001 patch module references cached _last_frame")
    if "numpy" in module_source:
        violations.append("INV-WGC-001 patch module imports numpy (must not fabricate frames)")
    if "frame = original_next_frame(self, time_out)" not in module_source:
        violations.append("INV-WGC-001 next_frame wrapper does not preserve upstream result")

    method = Mock()
    method.connected.return_value = True
    method.get_frame.return_value = None
    executor = _make_executor(
        paused=True,
        exclusive_owner="mcp:run1",
        job=_job(),
        capture_method=method,
    )
    stale = np.full((4, 4, 3), 9, dtype=np.uint8)
    executor._frame = stale
    executor._last_frame = stale
    thread, box, elapsed = _run_in_thread(lambda: executor.next_frame(time_out=0.02), timeout=2.0)
    if thread.is_alive():
        violations.append("INV-WGC-001 no-frame next_frame did not terminate")
    if box.get("value") is not None:
        violations.append("INV-WGC-001 no-frame next_frame returned non-None frame")
    if executor._frame is not None:
        violations.append("INV-WGC-001 stale cached frame remained after timeout")
    if elapsed > 1.2:
        violations.append(f"INV-WGC-001 no-frame next_frame exceeded bound: {elapsed:.2f}s")
    if method.get_frame.call_count < 1:
        violations.append("INV-WGC-001 capture backend was never requested")
    return violations


def check_inv_wgc_002() -> list[str]:
    """捕获会话检活/重建有界终止。"""
    violations: list[str] = []
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    from src.patches import window_capture_patch

    source = Path(window_capture_patch.__file__).read_text(encoding="utf-8")
    for token in ("acquire(blocking=False)", "suppress(CaptureBusyException)", "_refresh_attempt_allowed"):
        if token not in source:
            violations.append(f"INV-WGC-002 refresh missing bounded guard: {token}")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.FunctionDef)
            and node.name == "refresh_capture_session"
            and any(isinstance(child, ast.While) for child in ast.walk(node))
        ):
            violations.append("INV-WGC-002 refresh_capture_session contains unbounded loop")

    target = _patchable_target()
    sessions = [_fake_session() for _ in range(6)]
    with (
        patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
        patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=sessions) as opened,
    ):
        method = WindowsGraphicsCaptureMethod(target)
        clock_now = [100.0]

        def clock():
            return clock_now[0]

        started = time.monotonic()
        results = []
        for stamp, hwnd in ((100.0, 73), (100.0, 73), (102.0, 73), (103.0, 73), (113.0, 73), (114.0, 74)):
            clock_now[0] = stamp
            results.append(window_capture_patch.refresh_capture_session(hwnd=hwnd, method=method, clock=clock))
        elapsed = time.monotonic() - started
        if results != [True, False, True, False, True, False]:
            violations.append(f"INV-WGC-002 refresh budget decisions wrong: {results}")
        if opened.call_count != 4:
            violations.append(f"INV-WGC-002 refresh opened unexpected session count: {opened.call_count}")
        if elapsed > 0.5:
            violations.append(f"INV-WGC-002 refresh calls blocked: {elapsed:.2f}s")
        times = getattr(method, "_fork_wgc_refresh_times", [])
        if len(times) > window_capture_patch.WGC_REFRESH_MAX_ATTEMPTS:
            violations.append("INV-WGC-002 refresh attempts exceeded per-window budget")
        method.capture_target_signature = (99, 0, 1920, 1080)
        if window_capture_patch.refresh_capture_session(method=method, clock=lambda: 130.0):
            violations.append("INV-WGC-002 refresh closed session of another target hwnd")
        method.close()

    rng = random.Random(122505)
    for _ in range(120):
        times: list[float] = []
        now = 0.0
        max_attempts = rng.randint(1, 3)
        window_sec = rng.uniform(2.0, 12.0)
        min_interval = rng.uniform(0.0, 2.0)
        for _step in range(rng.randint(1, 12)):
            now += rng.uniform(0.0, 4.0)
            allowed, recent = window_capture_patch._refresh_attempt_allowed(
                times,
                now,
                max_attempts=max_attempts,
                window_sec=window_sec,
                min_interval_sec=min_interval,
            )
            if allowed:
                if recent and now - recent[-1] < min_interval:
                    violations.append("INV-WGC-002 cooldown violated")
                times = [*recent, now]
            else:
                times = recent
            if len(times) > max_attempts:
                violations.append("INV-WGC-002 model exceeded max attempts")
    return violations


def check_inv_wgc_003() -> list[str]:
    """暂停语义与子等待有界终止。"""
    violations: list[str] = []
    import numpy as np
    from ok.task.TaskExecutor import TaskExecutor

    for paused in (False, True):
        for is_exec in (False, True):
            for has_job in (False, True):
                for ignore_pause in (False, True):
                    for owner_match in (False, True):
                        owner = "mcp:r1" if owner_match else "mcp:r2"
                        job = _job("mcp:r1", ignore_pause=ignore_pause) if has_job else None
                        fake = SimpleNamespace(
                            paused=paused,
                            debug_mode=False,
                            current_job=job,
                            exclusive_owner=owner,
                            is_executor_thread=lambda value=is_exec: value,
                        )
                        blocked = TaskExecutor.blocked_by_pause(cast(Any, fake))
                        job_owner = job.owner if job is not None else None
                        allowed = (not paused) or (
                            has_job and ignore_pause and (is_exec or (owner_match and job_owner == owner))
                        )
                        if blocked == allowed:
                            violations.append(
                                f"INV-WGC-003 pause gate wrong: paused={paused} exec={is_exec} "
                                f"job={has_job} ignore={ignore_pause} owner_match={owner_match} blocked={blocked}"
                            )

    executor = _make_executor(paused=True, exclusive_owner=None, job=None)
    executor.device_manager.interaction.should_capture.return_value = False
    started = time.monotonic()
    executor.sleep(0.05)
    elapsed = time.monotonic() - started
    if elapsed > 0.5:
        violations.append(f"INV-WGC-003 off-thread blocked sleep exceeded bound: {elapsed:.2f}s")

    frame = np.full((4, 4, 3), 5, dtype=np.uint8)
    method = Mock()
    method.connected.return_value = True
    method.get_frame.return_value = frame
    exclusive = _make_executor(
        paused=True,
        exclusive_owner="mcp:run1",
        job=_job(),
        capture_method=method,
    )
    thread, box, elapsed = _run_in_thread(lambda: exclusive.next_frame(time_out=1.0), timeout=2.0)
    if thread.is_alive() or box.get("value") is not frame:
        violations.append("INV-WGC-003 exclusive paused job helper thread did not get frame")
    if elapsed > 0.8:
        violations.append(f"INV-WGC-003 exclusive helper fetch exceeded bound: {elapsed:.2f}s")

    paused_executor = _make_executor(paused=True, exclusive_owner=None, job=None, capture_method=method)
    paused_method = paused_executor.device_manager.capture_method
    paused_method.get_frame.reset_mock()
    thread, box, elapsed = _run_in_thread(lambda: paused_executor.next_frame(time_out=0.05), timeout=4.0)
    if thread.is_alive():
        violations.append("INV-WGC-003 paused non-exclusive off-thread next_frame hung")
    if box.get("value") is not None:
        violations.append("INV-WGC-003 paused non-exclusive next_frame returned frame")
    if paused_method.get_frame.called:
        violations.append("INV-WGC-003 paused non-exclusive next_frame requested capture")
    if elapsed > 3.0:
        violations.append(f"INV-WGC-003 paused bounded next_frame exceeded bound: {elapsed:.2f}s")
    return violations


def check_inv_wgc_004() -> list[str]:
    """失败零输入且不伪造帧。"""
    violations: list[str] = []
    import numpy as np

    for path in ZERO_INPUT_SOURCES:
        calls = _call_names(path.read_text(encoding="utf-8"))
        forbidden = sorted(calls & FORBIDDEN_INPUT_CALLS)
        if forbidden:
            violations.append(f"INV-WGC-004 input API referenced in {path.name}: {forbidden}")
    new_calls = _call_names(_PAUSED_PATCH.read_text(encoding="utf-8"))
    fabricated = sorted(new_calls & FORBIDDEN_FRAME_FABRICATION)
    if fabricated:
        violations.append(f"INV-WGC-004 frame fabrication referenced in patch: {fabricated}")

    method = Mock()
    method.connected.return_value = True
    method.get_frame.return_value = None
    executor = _make_executor(paused=True, exclusive_owner="mcp:run1", job=_job(), capture_method=method)
    executor._frame = np.full((4, 4, 3), 1, dtype=np.uint8)

    def self_runner():
        return executor.next_frame(time_out=0.02)

    _run_in_thread(self_runner, timeout=2.0)
    interaction = executor.device_manager.interaction
    for name in (
        "click",
        "click_relative",
        "send_key",
        "send_key_down",
        "send_key_up",
        "move",
        "swipe",
        "scroll",
        "drag",
    ):
        if getattr(interaction, name).call_count:
            violations.append(f"INV-WGC-004 input called on no-frame path: {name}")
    return violations


def check_inv_wgc_005() -> list[str]:
    """脱敏闭合。"""
    violations: list[str] = []
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    from src.patches import window_capture_patch

    for path in SOURCES:
        text = path.read_text(encoding="utf-8")
        for label, regex in (
            ("user_path", _USER_PATH_RE),
            ("phone", _PHONE_RE),
            ("long_uid", _LONG_NUMBER_RE),
            ("secret", _SECRET_RE),
            ("pem", _PEM_RE),
        ):
            match = regex.search(text)
            if match:
                if label == "long_uid" and match.group(0) in _KNOWN_NON_UID_NUMBERS:
                    continue
                violations.append(f"INV-WGC-005 {label} pattern found in {path.name}: {match.group(0)[:16]}...")

    paused_source = _PAUSED_PATCH.read_text(encoding="utf-8")
    if "type(exc).__name__" not in paused_source or "{exc}" in paused_source:
        violations.append("INV-WGC-005 patch warning must log exception type name only")
    window_source = _WINDOW_PATCH.read_text(encoding="utf-8")
    if "WGC session refresh failed: {type(exc).__name__}" not in window_source:
        violations.append("INV-WGC-005 refresh warning must log exception type name only")

    target = _patchable_target()
    sessions = [_fake_session()]
    rng = random.Random(122506)
    for _ in range(120):
        digits = "".join(str(rng.randrange(10)) for _ in range(10))
        payload = " ".join(
            (
                "UID",
                digits,
                "1" + "39" + "1234" + "5678",
                "C:" + "\\" + "Users" + "\\" + "demo" + "\\" + "secret",
                "token" + "=" + "abcdef12",
            )
        )
        with (
            patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=list(sessions)) as opened,
        ):
            method = WindowsGraphicsCaptureMethod(target)
            method.close = Mock(side_effect=RuntimeError(payload))
            cast(Any, method)._fork_wgc_refresh_times = []
            records: list[logging.LogRecord] = []

            handler = _CaptureHandler(records)
            ok_logger = logging.getLogger("ok")
            saved_handlers = list(ok_logger.handlers)
            ok_logger.handlers = [handler]
            try:
                window_capture_patch.refresh_capture_session(method=method, clock=lambda: 100.0)
            finally:
                ok_logger.handlers = saved_handlers
            rendered = "\n".join(record.getMessage() for record in records)
            if "RuntimeError" not in rendered:
                violations.append("INV-WGC-005 refresh failure warning missing type name")
            for forbidden in (digits, "Users" + "\\" + "demo", "token" + "=" + "abcdef12"):
                if forbidden in rendered:
                    violations.append("INV-WGC-005 secret payload leaked into log")
            if opened.call_count != 1:
                violations.append(f"INV-WGC-005 unexpected open attempts: {opened.call_count}")
    return violations


def check_inv_wgc_006() -> list[str]:
    """启动路径默认 DX11、去重且可显式关闭；默认捕获优先 BitBlt_RenderFull。"""
    violations: list[str] = []
    from ok import og

    from src.config import config as app_config
    from src.patches import launch_dx11_patch
    from src.patches.launch_dx11_patch import DX11_LAUNCH_FLAGS, merge_dx11_launch_arguments

    capture_methods = list(app_config["windows"].get("capture_method") or ())
    if not capture_methods or capture_methods[0] != "BitBlt_RenderFull" or "WGC" not in capture_methods:
        violations.append(f"INV-WGC-006 default capture order wrong: {capture_methods}")
    if "install_launch_dx11_patch()" not in (REPO_ROOT / "src" / "patches" / "startup_patches.py").read_text(
        encoding="utf-8"
    ):
        violations.append("INV-WGC-006 launch patch not registered in startup_patches")
    rng = random.Random(122507)
    pieces = ("-start=azurpromilia_launcher", "-popupwindow", "-screen-width", "1920", "-logFile", "a.log")
    for _ in range(200):
        raw = " ".join(rng.choice(pieces) for _ in range(rng.randint(0, 5)))
        if rng.random() < 0.5:
            raw = f"{raw} {rng.choice(('-DX11', '-d3d11', '-Force-D3d11'))}".strip()
        if merge_dx11_launch_arguments(raw, enabled=False) != raw:
            violations.append("INV-WGC-006 explicit opt-out modified launch arguments")
        merged = merge_dx11_launch_arguments(raw, enabled=True) or ""
        tokens = merged.split()
        lower = [token.lower() for token in tokens]
        for flag in DX11_LAUNCH_FLAGS:
            if lower.count(flag) != 1:
                violations.append(f"INV-WGC-006 DX11 flag count wrong for {raw!r}")
                break
        if lower[:3] != list(DX11_LAUNCH_FLAGS):
            violations.append(f"INV-WGC-006 DX11 flags not canonical prefix: {tokens[:3]}")
        expected_tail = [token for token in raw.split() if token.lower() not in set(DX11_LAUNCH_FLAGS)]
        if tokens[3:] != expected_tail:
            violations.append("INV-WGC-006 non-DX11 launch tokens lost or reordered")
    for option_values, expected in (
        ({"Force DX11 Launch": False}, False),
        ({"Force DX11 Launch": True}, True),
        ({}, True),
    ):
        fake_global = SimpleNamespace(get_config=lambda option, values=option_values: values)
        with patch.object(og, "global_config", fake_global, create=True):
            actual = launch_dx11_patch.force_dx11_launch_enabled()
        if actual is not expected:
            violations.append(f"INV-WGC-006 option default wrong for {option_values}: {actual}")
    with patch.object(og, "global_config", SimpleNamespace(get_config=Mock(side_effect=RuntimeError("missing")))):
        if launch_dx11_patch.force_dx11_launch_enabled() is not True:
            violations.append("INV-WGC-006 missing config option did not default to safe DX11")

    from src.interaction.child_session import child_session_launch_arguments

    def _child_fake_global(framework_dx11: bool, force: bool):
        def get_config(option):
            if isinstance(option, str):
                if option == "Launch with DX11":
                    return {"Launch with DX11": framework_dx11}
                raise RuntimeError("unknown option")
            return {"Force DX11 Launch": force}

        return SimpleNamespace(get_config=get_config)

    child_base = "-start=azurpromilia_launcher -popupwindow -screen-fullscreen 0 -screen-width 1920 -screen-height 1080"
    dx11_prefix = " ".join(DX11_LAUNCH_FLAGS)
    for framework_dx11, force, expected in (
        (False, True, f"{dx11_prefix} {child_base}"),
        (True, True, f"{dx11_prefix} {child_base}"),
        (False, False, child_base),
    ):
        with patch.object(og, "global_config", _child_fake_global(framework_dx11, force)):
            actual = child_session_launch_arguments(
                {"child_session": {"resolution": (1920, 1080)}},
                include_dx11=True,
            )
        if actual != expected:
            violations.append(
                f"INV-WGC-006 child-session auto-launch args wrong for framework={framework_dx11} force={force}: "
                f"{actual}"
            )
    lifecycle_source = (REPO_ROOT / "src" / "core" / "game_lifecycle.py").read_text(encoding="utf-8")
    child_patch_source = _CHILD_SESSION_PATCH.read_text(encoding="utf-8")
    if (
        "include_dx11=True" not in lifecycle_source
        or "def auto_start_child" not in lifecycle_source
        or "auto_start_child(" not in child_patch_source
    ):
        violations.append("INV-WGC-006 child-session auto-launch does not request DX11 resolution")
    child_interaction_source = _CHILD_SESSION_INTERACTION.read_text(encoding="utf-8")
    if "force_dx11_launch_enabled" not in child_interaction_source or "merge_dx11_launch_arguments" not in (
        child_interaction_source
    ):
        violations.append("INV-WGC-006 child-session launch arguments bypass project DX11 option")
    return violations


def check_inv_wgc_007() -> list[str]:
    """WGC 空帧回退 BitBlt_RenderFull 有界、只向前切换且失败保留旧后端。"""
    violations: list[str] = []
    from ok.device.capture_methods import bitblt
    from ok.device.capture_methods.bitblt import BitBltCaptureMethod
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    from src.patches import window_capture_patch as patch_mod

    source = Path(patch_mod.__file__).read_text(encoding="utf-8")
    for token in (
        "CAPTURE_FALLBACK_MAX_ATTEMPTS",
        "acquire(blocking=False)",
        "capture_fallback_rejections",
    ):
        if token not in source:
            violations.append(f"INV-WGC-007 fallback missing bounded guard: {token}")

    def make_wgc(hwnd=73):
        target = _patchable_target()
        target.hwnd = hwnd
        target.capture_target_signature = (hwnd, 0, 1920, 1080)
        with (
            patch.object(patch_mod.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=[_fake_session()]),
        ):
            method = WindowsGraphicsCaptureMethod(target)
        method.get_capture_hwnd = Mock(return_value=hwnd)
        method.close = Mock()
        return method

    method = make_wgc(73)
    dm = SimpleNamespace(
        capture_method=method,
        hwnd_window=method.hwnd_window,
        exit_event=threading.Event(),
        interaction=Mock(),
        config={},
    )
    now = [10.0]
    if not patch_mod.fallback_to_bitblt_render_full(method=method, device_manager=dm, clock=lambda: now[0]):
        violations.append("INV-WGC-007 first bounded fallback did not switch")
    if not isinstance(dm.capture_method, BitBltCaptureMethod) or not bitblt.render_full:
        violations.append("INV-WGC-007 fallback target is not BitBlt_RenderFull")
    if not method.close.called:
        violations.append("INV-WGC-007 previous WGC session was not closed after switch")
    second = make_wgc(73)
    dm.capture_method = second
    dm.interaction.capture = second
    for _ in range(6):
        now[0] += 2.0
        if patch_mod.fallback_to_bitblt_render_full(method=second, device_manager=dm, clock=lambda: now[0]):
            violations.append("INV-WGC-007 fallback exceeded per-window attempt budget")
    if dm.capture_method is not second:
        violations.append("INV-WGC-007 rejected fallback replaced current backend")
    diag = patch_mod.capture_diagnostics(dm)
    if diag.get("capture_fallback_switches") != 1:
        violations.append(f"INV-WGC-007 unexpected switch count: {diag.get('capture_fallback_switches')}")

    third = make_wgc(73)
    dm.capture_method = third
    with patch.object(patch_mod, "BitBltCaptureMethod", side_effect=RuntimeError("open failed")):
        now[0] += patch_mod.CAPTURE_FALLBACK_WINDOW_SEC + 1.0
        if patch_mod.fallback_to_bitblt_render_full(method=third, device_manager=dm, clock=lambda: now[0]):
            violations.append("INV-WGC-007 failed candidate reported success")
    if dm.capture_method is not third:
        violations.append("INV-WGC-007 failed candidate replaced old backend")
    if patch_mod.fallback_to_bitblt_render_full(method=Mock(), device_manager=dm, clock=lambda: now[0]):
        violations.append("INV-WGC-007 non-WGC method accepted by fallback")
    before_noop = patch_mod.capture_diagnostics(dm)
    non_wgc_method = BitBltCaptureMethod(dm.hwnd_window)
    if patch_mod.fallback_to_bitblt_render_full(method=non_wgc_method, device_manager=dm, clock=lambda: now[0]):
        violations.append("INV-WGC-007 non-WGC backend accepted by fallback")
    after_noop = patch_mod.capture_diagnostics(dm)
    for key in (
        "capture_fallback_calls",
        "capture_fallback_rejections",
        "capture_fallback_failures",
    ):
        if after_noop.get(key) != before_noop.get(key):
            violations.append(f"INV-WGC-007 non-WGC fallback grew {key}")
    if after_noop.get("capture_fallback_noop") != "not_wgc":
        violations.append("INV-WGC-007 non-WGC fallback not marked noop")

    saved_render_full = bitblt.render_full
    try:
        bitblt.render_full = False
        fourth = make_wgc(73)
        dm.capture_method = fourth
        dm.interaction.capture = fourth
        fail_at = now[0] + patch_mod.CAPTURE_FALLBACK_WINDOW_SEC + 5.0
        with patch.object(patch_mod, "BitBltCaptureMethod", side_effect=RuntimeError("open failed")):
            if patch_mod.fallback_to_bitblt_render_full(method=fourth, device_manager=dm, clock=lambda: fail_at):
                violations.append("INV-WGC-007 failed candidate reported success")
        if bitblt.render_full is not False:
            violations.append("INV-WGC-007 failed candidate modified global render_full")
        if dm.capture_method is not fourth:
            violations.append("INV-WGC-007 failed candidate replaced old backend")
        before_retry = patch_mod.capture_diagnostics(dm)
        with patch.object(patch_mod, "BitBltCaptureMethod", side_effect=RuntimeError("retry")) as retry_factory:
            if patch_mod.fallback_to_bitblt_render_full(method=fourth, device_manager=dm, clock=lambda: fail_at + 1.0):
                violations.append("INV-WGC-007 failed fallback retried inside window")
            if retry_factory.call_count != 0:
                violations.append("INV-WGC-007 rate-limited retry constructed a candidate")
        after_retry = patch_mod.capture_diagnostics(dm)
        if after_retry.get("capture_fallback_rejection") != "rate_limited":
            violations.append("INV-WGC-007 failed fallback not rate limited inside window")
        if after_retry.get("capture_fallback_failures") != before_retry.get("capture_fallback_failures"):
            violations.append("INV-WGC-007 rate-limited retry counted as another failure")
    finally:
        bitblt.render_full = saved_render_full
    return violations


def check_inv_wgc_008() -> list[str]:
    """失败证据字段完整、脱敏且不吞异常。"""
    violations: list[str] = []
    import numpy as np
    from ok.device.capture_methods.bitblt import BitBltCaptureMethod
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    from src.patches import paused_frame_access_patch, window_capture_patch

    paused_source = _PAUSED_PATCH.read_text(encoding="utf-8")
    if "def capture_failure_evidence" not in paused_source or "except Exception as exc" not in paused_source:
        violations.append("INV-WGC-008 capture evidence helper or exception propagation missing")
    if "{exc}" in paused_source:
        violations.append("INV-WGC-008 paused patch logs raw exception text")
    window_source = _WINDOW_PATCH.read_text(encoding="utf-8")
    for token in ("BitBlt_RenderFull fallback failed: {type(exc).__name__}", "capture_fallback_calls"):
        if token not in window_source:
            violations.append(f"INV-WGC-008 fallback evidence/redaction missing: {token}")

    target = _patchable_target()
    with (
        patch.object(window_capture_patch.win32gui, "IsWindow", return_value=True),
        patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=[_fake_session(), _fake_session()]),
    ):
        method = WindowsGraphicsCaptureMethod(target)
    method.get_capture_hwnd = Mock(return_value=73)
    method.get_frame = Mock(return_value=None)
    dm = SimpleNamespace(
        capture_method=method,
        hwnd_window=target,
        exit_event=threading.Event(),
        interaction=Mock(),
        config={},
        in_child_session=False,
        get_preferred_device=lambda: {"device": "windows", "connected": True},
    )
    dm.interaction.should_capture.return_value = True
    executor = _make_executor(
        paused=True,
        exclusive_owner="mcp:run1",
        job=_job(),
        capture_method=method,
    )
    executor.device_manager = dm
    stale = np.full((4, 4, 3), 7, dtype=np.uint8)
    with patch.object(BitBltCaptureMethod, "get_frame", Mock(return_value=None)):
        for _ in range(paused_frame_access_patch.NO_FRAME_FALLBACK_STREAK + 2):
            executor._frame = stale
            if executor.next_frame(time_out=0.002) is not None:
                violations.append("INV-WGC-008 empty backends returned a frame")
                break
            if executor._frame is not None:
                violations.append("INV-WGC-008 stale frame remained cached on failure")
                break
    evidence = paused_frame_access_patch.capture_failure_evidence(executor)
    for key in (
        "executor_paused",
        "frame_none_total",
        "frame_none_peak",
        "fallback_calls",
        "fallback_successes",
        "last_frame_ok",
        "stale_frame_cleared",
        "capture",
    ):
        if key not in evidence:
            violations.append(f"INV-WGC-008 evidence missing key: {key}")
    capture = evidence.get("capture") or {}
    for key in (
        "capture_backend",
        "capture_render_full",
        "capture_fallback_calls",
        "capture_fallback_switches",
        "capture_fallback_to",
        "capture_fallback_reason",
    ):
        if key not in capture:
            violations.append(f"INV-WGC-008 capture diagnostics missing key: {key}")
    if (
        evidence.get("fallback_calls") != 1
        or capture.get("capture_fallback_switches") != 1
        or capture.get("capture_fallback_calls") != 1
    ):
        violations.append("INV-WGC-008 fallback evidence not retained or non-WGC grew counters")
    for name in ("click", "send_key", "move", "swipe", "scroll"):
        if getattr(dm.interaction, name).call_count:
            violations.append(f"INV-WGC-008 input called on no-frame failure: {name}")
    return violations


def check_all_invariants() -> dict[str, object]:
    from src.patches import paused_frame_access_patch

    paused_frame_access_patch.install_paused_frame_access_patch()
    checks = {
        "INV-WGC-001": check_inv_wgc_001(),
        "INV-WGC-002": check_inv_wgc_002(),
        "INV-WGC-003": check_inv_wgc_003(),
        "INV-WGC-004": check_inv_wgc_004(),
        "INV-WGC-005": check_inv_wgc_005(),
        "INV-WGC-006": check_inv_wgc_006(),
        "INV-WGC-007": check_inv_wgc_007(),
        "INV-WGC-008": check_inv_wgc_008(),
    }
    total = sum(len(items) for items in checks.values())
    return {
        "ok": total == 0,
        "total_violations": total,
        "checks": checks,
        "invariants": [
            "INV-WGC-001: no new frame fails closed and stale cached frames are rejected",
            "INV-WGC-002: WGC session liveness refresh is bounded (windowed, rate-limited, non-blocking)",
            "INV-WGC-003: pause gate scoped to exclusive ignore-pause job helpers; off-thread waits are bounded",
            "INV-WGC-004: failure paths send zero input and never fabricate frames",
            "INV-WGC-005: logs/sources stay redacted (exception type names only, no secrets/paths/UIDs)",
            "INV-WGC-006: Windows launch defaults to canonical DX11 flags with explicit opt-out and BitBlt_RenderFull preferred",
            "INV-WGC-007: WGC empty-frame fallback to BitBlt_RenderFull is bounded, forward-only and failure-safe",
            "INV-WGC-008: failure evidence (paused/frame_none/fallback) is retained, redacted and zero-input",
        ],
    }


def main() -> int:
    import json

    report = check_all_invariants()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
