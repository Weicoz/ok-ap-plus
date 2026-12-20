"""plus 导航补丁：在未知页分支安全关闭已知家园过渡/弹窗。

``UIMixin._handle_transient_overlay`` 由上游 ``ui_goto`` 与 ``ensure_main`` 在
Page 拓扑未命中时调用；本补丁只叠加严格模板确认的非消费弹窗关闭逻辑，
未知画面仍原样抛出 ``PageNotFoundError`` / 超时，保持 Fail-Closed。
"""

from __future__ import annotations

from functools import wraps

from src.core.base_mixin.ui_mixin import UIMixin
from src.plus.ui_overlays import dismiss_transient_overlay

_PATCH_INSTALLED = False
_WRAPPED_FLAG = "_plus_transient_overlay_wrapped"
_HOOK_NAME = "_handle_transient_overlay"


def install_transient_overlay_patch() -> None:
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return
    original = UIMixin._handle_transient_overlay
    if not getattr(original, "_plus_transient_overlay_wrapped", False):

        @wraps(original)
        def _handle_transient_overlay(self, frame) -> bool:
            if original(self, frame):
                return True
            return dismiss_transient_overlay(self, frame)

        setattr(_handle_transient_overlay, _WRAPPED_FLAG, True)
        setattr(UIMixin, _HOOK_NAME, _handle_transient_overlay)
    _PATCH_INSTALLED = True


__all__ = ["install_transient_overlay_patch"]
