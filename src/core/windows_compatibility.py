"""Windows 游戏启动与捕获兼容性选项。

《蓝色星原：旅谣》默认 DX12 会在进入家园主世界时触发 GPU 着色器死循环，导致
窗口停止出帧。本选项默认启用 DX11 启动并在检测到显式关闭时才退回框架参数。
"""

from ok import ConfigOption, og

WINDOWS_COMPAT_OPTION_NAME = "Windows Compatibility"
FORCE_DX11_LAUNCH_KEY = "Force DX11 Launch"

WINDOWS_COMPAT_OPTION = ConfigOption(
    WINDOWS_COMPAT_OPTION_NAME,
    default={FORCE_DX11_LAUNCH_KEY: True},
    config_description={
        FORCE_DX11_LAUNCH_KEY: (
            "Launch the Windows game with -dx11 -d3d11 -force-d3d11. "
            "Disable only for explicit troubleshooting; the default DX12 path can hang the GPU."
        ),
    },
)


def force_dx11_launch_enabled() -> bool:
    """Return True unless the project option is explicitly disabled."""
    global_config = getattr(og, "global_config", None)
    get_config = getattr(global_config, "get_config", None)
    if not callable(get_config):
        return True
    try:
        config = get_config(WINDOWS_COMPAT_OPTION)
    except Exception:
        return True
    try:
        return config.get(FORCE_DX11_LAUNCH_KEY) is not False
    except Exception:
        return True
