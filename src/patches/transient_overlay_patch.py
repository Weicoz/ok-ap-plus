"""plus 导航补丁：在 UIMixin 默认钩子上叠加已知非消费弹窗安全处理。

``UIMixin`` 只保留默认空实现钩子，本补丁统一挂接 ``src/plus/ui_overlays.py``：
- ``_handle_transient_overlay`` 处理未知页上的已知过渡/弹窗；
- ``_handle_element_particle_cap_overlay`` 仅处理元素微粒存储上限警告框；
- ``_begin_transient_overlay_navigation`` / ``_reset_transient_overlay_state`` /
  ``_transient_overlay_diagnostics`` 同步导航诊断与重试状态。

未知画面仍原样抛出 ``PageNotFoundError`` / 超时，保持 Fail-Closed。
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps

from src.core.base_mixin.ui_mixin import UIMixin
from src.plus.ui_overlays import (
    begin_transient_overlay_navigation,
    dismiss_element_particle_cap_overlay,
    dismiss_transient_overlay,
    reset_transient_overlay_state,
    transient_overlay_diagnostics,
)

_PATCH_INSTALLED = False
_WRAPPED_FLAG = "_plus_transient_overlay_wrapped"


def _wrap_hook(hook_name: str, apply: Callable[[Callable, object, tuple, dict], object]) -> None:
    original = getattr(UIMixin, hook_name)
    if getattr(original, _WRAPPED_FLAG, False):
        return

    @wraps(original)
    def wrapped(self, *args, **kwargs):
        return apply(original, self, args, kwargs)

    setattr(wrapped, _WRAPPED_FLAG, True)
    setattr(UIMixin, hook_name, wrapped)


def install_transient_overlay_patch() -> None:
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    _wrap_hook(
        "_handle_transient_overlay",
        lambda original, self, args, kwargs: (
            True if original(self, *args, **kwargs) else dismiss_transient_overlay(self, *args, **kwargs)
        ),
    )
    _wrap_hook(
        "_handle_element_particle_cap_overlay",
        lambda original, self, args, kwargs: (
            True if original(self, *args, **kwargs) else dismiss_element_particle_cap_overlay(self, *args, **kwargs)
        ),
    )

    def _begin(original, self, args, kwargs):
        result = original(self, *args, **kwargs)
        begin_transient_overlay_navigation(self)
        return result

    def _reset(original, self, args, kwargs):
        result = original(self, *args, **kwargs)
        reset_transient_overlay_state(self)
        return result

    def _diagnostics(original, self, args, kwargs):
        base = original(self, *args, **kwargs)
        diagnostics = dict(base) if isinstance(base, dict) else {}
        diagnostics.update(transient_overlay_diagnostics(self))
        return diagnostics

    _wrap_hook("_begin_transient_overlay_navigation", _begin)
    _wrap_hook("_reset_transient_overlay_state", _reset)
    _wrap_hook("_transient_overlay_diagnostics", _diagnostics)
    _PATCH_INSTALLED = True


__all__ = ["install_transient_overlay_patch"]
