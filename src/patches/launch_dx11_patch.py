"""启动参数补丁：默认以 DX11 启动本地 Windows 游戏并规范化重复参数。

框架只在 Basic Options 的 ``Launch with DX11`` 为 True 时追加
``-dx11 -d3d11 -force-d3d11``，但既有用户配置可能仍为 False。本补丁在
``StartController._launch_arguments`` 外层按项目兼容性选项默认补齐并去重，
同时覆盖本地启动、子会话启动与 ``relaunch_game`` 重拉路径。显式关闭项目选项时
完整保留框架原行为。
"""

from __future__ import annotations

from functools import wraps
from typing import Protocol, cast

from ok import Logger

from src.core.windows_compatibility import force_dx11_launch_enabled

logger = Logger.get_logger(__name__)

_PATCH_INSTALLED = False
DX11_LAUNCH_FLAGS = ("-dx11", "-d3d11", "-force-d3d11")
_DX11_FLAG_SET = frozenset(flag.lower() for flag in DX11_LAUNCH_FLAGS)


class _StartControllerLike(Protocol):
    def _launch_arguments(self, device): ...


def merge_dx11_launch_arguments(args: str | None, *, enabled: bool) -> str | None:
    """Normalize DX11 flags to a single canonical leading triple when enabled."""
    if not enabled:
        return args
    tokens = args.split() if isinstance(args, str) else []
    remaining = [token for token in tokens if token.lower() not in _DX11_FLAG_SET]
    return " ".join((*DX11_LAUNCH_FLAGS, *remaining))


def install_launch_dx11_patch() -> None:
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.core.start_controller import StartController

    if not hasattr(StartController, "_launch_arguments"):
        raise RuntimeError("launch_dx11_patch missing StartController._launch_arguments")
    original = StartController._launch_arguments

    @wraps(original)
    def _launch_arguments(self, device):
        return merge_dx11_launch_arguments(
            original(self, device),
            enabled=force_dx11_launch_enabled(),
        )

    cast(_StartControllerLike, StartController)._launch_arguments = _launch_arguments
    _PATCH_INSTALLED = True
    logger.info("launch_dx11_patch installed")
