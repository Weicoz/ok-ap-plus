from __future__ import annotations

from collections.abc import Callable

import numpy as np
from ok import Logger, WaitFailedException

from src.core.base_mixin._typing import TaskMixinBase
from src.data.page import (
    Page,
    PageAction,
    PageNotFoundError,
    page_claim_popup,
    page_login,
    page_main,
    page_small_month_card,
)
from src.image.bond_level_up import bond_level_up_visible
from src.image.loading_screen import loading_screen_visible

logger = Logger.get_logger(__name__)


class UIMixin(TaskMixinBase):
    """UI 路由导航 Mixin，提供基于 Page 拓扑的状态检测与跳转能力。"""

    once_sleep_time = 1.5
    _logged_in = False
    _last_bond_click = -1.0
    # 登录加载结束和小月卡退场时，主界面都可能短暂出现。
    LOGIN_MAIN_STABLE_SECONDS = 1.5
    MAX_TRANSIENT_OVERLAY_ACTIONS = 4

    def is_loading_screen(self, frame=None) -> bool:
        """判断游戏是否处于加载界面，可传入已有帧。"""
        return loading_screen_visible(self.frame if frame is None else frame)

    def _ui_page_appear_in_frame(self, page: Page | str, frame=None) -> bool:
        target_page = Page.get(page)
        features = target_page.check_feature
        if features is not None:
            check_kwargs = dict(target_page.check_kwargs)
            if target_page.relative_box is not None:
                # find_one 的 box 使用像素坐标，需按当前画面尺寸转换。
                check_kwargs["box"] = self.box_of_screen(*target_page.relative_box)
            if frame is not None:
                check_kwargs["frame"] = frame
            if isinstance(features, (list, tuple)):
                if any(self.find_one(feature, **check_kwargs) is not None for feature in features):
                    return True
            elif self.find_one(features, **check_kwargs) is not None:
                return True
        check_fn = getattr(target_page, "check_fn", None)
        if callable(check_fn):
            current = frame if frame is not None else getattr(self, "frame", None)
            return current is not None and bool(check_fn(current))
        return False

    def ui_page_appear(self, page: Page | str) -> bool:
        """检查当前帧是否匹配指定页面的特征。"""
        return self._ui_page_appear_in_frame(page)

    def _handle_bond_level_up(self, frame) -> bool:
        """本帧有牵绊提升遮挡时只点底部空白处，由调用方在新帧核验。"""
        if not bond_level_up_visible(frame):
            return False
        if 0 <= self.active_time() - self._last_bond_click < 0.5:
            self.sleep(0.05)
        else:
            logger.info("Dismissing bond level-up popup")
            self.click(self.safe_box)
            self._last_bond_click = self.active_time()
        return True

    def _handle_cpu_warning(self, frame) -> bool:
        """登录时核对 Intel 兼容性提示正文，避免误点其他弹窗的确认勾。"""
        if not self.find_confirm_button(frame) or not self.ocr(
            0.26, 0.44, 0.74, 0.58, frame=frame, match=self.lang.login.cpu_warning
        ):
            return False
        logger.info("Continuing login after Intel CPU compatibility warning")
        return self.handle_confirm(frame)

    def _ui_route_page(self, destination: Page, frame) -> Page | None:
        if destination is page_main:
            # An overlay can coexist with the world HUD during login.
            for overlay in (page_claim_popup, page_small_month_card):
                if overlay.parent is not None and self._ui_page_appear_in_frame(overlay, frame):
                    return overlay
        if self._ui_page_appear_in_frame(destination, frame):
            return destination
        for page in Page.iter_pages():
            if (
                page.parent is not None
                and (page.check_feature is not None or callable(page.check_fn))
                and self._ui_page_appear_in_frame(page, frame)
            ):
                return page
        return None

    def _handle_transient_overlay(self, frame) -> bool:
        """已知非消费过渡/弹窗的安全处理钩子；plus 层可覆写。

        返回 True 表示本帧已处理，调用方应在新帧重新识别页面；默认不处理任何界面。
        """
        return False

    def _handle_element_particle_cap_overlay(self, frame) -> bool:
        """元素微粒存储上限警告框的安全处理钩子；plus 层可覆写。"""
        return False

    def _begin_transient_overlay_navigation(self) -> None:
        """开始一次导航时的弹窗诊断重置钩子；plus 层可覆写。"""
        return None

    def _reset_transient_overlay_state(self) -> None:
        """到达目标页时的弹窗重试与诊断清理钩子；plus 层可覆写。"""
        return None

    def _transient_overlay_diagnostics(self) -> dict[str, str]:
        """返回最近弹窗命中算子与原因的脱敏诊断字段；plus 层可覆写。"""
        return {"overlay_hit": "none", "overlay_reason": "none"}

    def ui_goto(
        self,
        destination: Page | str,
        time_out: float = 30.0,
        interval: float | None = None,
        page_not_found_tolerance: float = 3.0,
        *,
        on_unknown: Callable[[TaskMixinBase, np.ndarray], bool] | None = None,
    ) -> bool:
        """通过 BFS 路由拓扑导航前往目标页面。

        Args:
            destination: 目标页面实例或页面名称。
            time_out: 最大导航超时时间（秒）。
            interval: 页面切换动作后的防抖等待时间（秒），默认为 1.5。
            page_not_found_tolerance: 连续无法识别当前所在页面的最大容忍时间（秒）。
                加载帧会重置此计时。超时仍未匹配任何页面时抛出 PageNotFoundError。
            on_unknown: 页面图未命中时检查本帧。仅在识别并处理了界面时返回 True。

        Returns:
            bool: 是否成功到达目标页面。

        Raises:
            WaitFailedException: 导航超时或目标页面未到达。
            PageNotFoundError: 连续未识别当前页面超过 page_not_found_tolerance 秒。
            KeyError: 目标页面未在 Page 注册表中。
        """
        dest_page = Page.get(destination)

        Page.init_connection(dest_page)
        if interval is None:
            interval = self.once_sleep_time

        logger.info(f"UI goto destination: {dest_page}")
        self._begin_transient_overlay_navigation()
        page_not_found_time = None
        next_input = 0.0
        settling_login = dest_page is page_main and not self._logged_in
        main_since = None
        last_main = 0.0
        started_at = self.active_time()
        last_page: Page | None = None
        missing_frames = 0
        loading_frames = 0
        action_attempts = 0
        rejected_actions = 0
        overlay_actions = 0
        try:
            for frame in self.loop(time_out, raise_if_time_out=False):
                # 检查任务退出信号与禁用状态
                if (
                    hasattr(self, "executor")
                    and getattr(self.executor, "exit_event", None)
                    and self.executor.exit_event.is_set()
                ):
                    logger.info("UI goto aborted: task exit event is set")
                    return False
                is_disabled = getattr(self, "is_task_disabled", None)
                if callable(is_disabled) and is_disabled():
                    logger.info("UI goto aborted: task is disabled")
                    return False

                if frame is None or self.is_loading_screen(frame):
                    if frame is None:
                        missing_frames += 1
                    else:
                        loading_frames += 1
                    page_not_found_time = None
                    main_since = None
                    if frame is not None:
                        settling_login = True
                    self.sleep(0.1)
                    continue

                # 牵绊提升可覆盖任意页面，关闭后重新辨认下层页面。
                if self._handle_bond_level_up(frame):
                    page_not_found_time = None
                    main_since = None
                    continue
                current_page = self._ui_route_page(dest_page, frame)
                if current_page is not None:
                    last_page = current_page
                if current_page is not page_main:
                    main_since = None
                if current_page is None:
                    now = self.active_time()
                    if (
                        settling_login
                        and dest_page is page_main
                        and now >= next_input
                        and self._handle_cpu_warning(frame)
                    ):
                        page_not_found_time = None
                        next_input = self.active_time() + max(interval, 0.5)
                        continue
                    if page_not_found_time is None:
                        page_not_found_time = now
                    # 等转场过去再查退出入口。每次都复查目标和弹窗，节流只限制输入。
                    elif (
                        on_unknown is not None
                        and now >= max(next_input, page_not_found_time + 0.3)
                        and on_unknown(self, frame)
                    ):
                        page_not_found_time = None
                        next_input = self.active_time() + max(interval, 0.5)
                        continue
                    elif (
                        on_unknown is None
                        and overlay_actions < self.MAX_TRANSIENT_OVERLAY_ACTIONS
                        and now >= max(next_input, page_not_found_time + 0.3)
                        and self._handle_transient_overlay(frame)
                    ):
                        overlay_actions += 1
                        page_not_found_time = now
                        next_input = self.active_time() + max(interval, 0.5)
                        continue
                    if now - page_not_found_time > page_not_found_tolerance:
                        overlay_diag = self._transient_overlay_diagnostics()
                        logger.error(
                            f"UI goto {dest_page} page not found after {now - started_at:.1f}s: "
                            f"last_page={last_page or 'unknown'} tolerance={page_not_found_tolerance}s "
                            f"actions={action_attempts} rejected_actions={rejected_actions} "
                            f"overlays={overlay_actions} "
                            f"overlay_hit={overlay_diag['overlay_hit']} "
                            f"overlay_reason={overlay_diag['overlay_reason']} "
                            f"missing_frames={missing_frames} loading_frames={loading_frames}"
                        )
                        raise PageNotFoundError("Unknown page.")
                    self.sleep(0.1)
                    continue

                page_not_found_time = None
                if settling_login and current_page is page_main:
                    now = self.active_time()
                    # 取帧中断可能跳过整段动画，间隔过长的两帧不能证明主界面持续可见。
                    if main_since is None or now - last_main >= self.LOGIN_MAIN_STABLE_SECONDS:
                        main_since = now
                    last_main = now
                    if now - main_since < self.LOGIN_MAIN_STABLE_SECONDS:
                        self.sleep(0.1)
                        continue
                    self._logged_in = True
                    settling_login = False
                if current_page is dest_page:
                    self._reset_transient_overlay_state()
                    logger.info(f"Page arrived: {dest_page}")
                    return True

                if current_page in (page_login, page_small_month_card):
                    self._logged_in = False
                    settling_login = True
                if self.active_time() < next_input:
                    self.sleep(0.1)
                    continue
                next_page = current_page.parent
                if next_page is not None:
                    button = current_page.links.get(next_page)
                    logger.info(f"Page switch: {current_page} -> {next_page} via {button}")
                    action_attempts += 1
                    if self._ui_execute_action(button) is False:
                        rejected_actions += 1
                    if on_unknown is not None:
                        next_input = self.active_time() + max(interval, 0.5)
                    elif interval > 0:
                        self.sleep(interval)

            # 超时检测
            overlay_diag = self._transient_overlay_diagnostics()
            logger.warning(
                f"UI goto {dest_page} timeout diagnostics: last_page={last_page or 'unknown'} "
                f"actions={action_attempts} rejected_actions={rejected_actions} "
                f"overlays={overlay_actions} "
                f"overlay_hit={overlay_diag['overlay_hit']} "
                f"overlay_reason={overlay_diag['overlay_reason']} "
                f"missing_frames={missing_frames} loading_frames={loading_frames}"
            )
            logger.error(f"UI goto {dest_page} timed out after {time_out}s")
            raise WaitFailedException(f"UI goto {dest_page} timed out after {time_out}s")
        finally:
            Page.clear_connection()

    def _ui_execute_action(self, button: PageAction | None) -> object:
        """执行页面切换动作（以 task 为参数的回调或点击目标），返回输入后端结果。"""
        if callable(button):
            result = button(self)
        elif button is not None:
            result = self.click(button)
        else:
            return None
        if result is False:
            logger.warning(f"UI page switch action rejected by input backend: {button}")
        return result

    def ui_ensure(self, page: Page | str, time_out: float = 30.0) -> bool:
        """确保当前处于指定页面；若不在则触发导航。

        Args:
            page: 目标页面实例或页面名称。
            time_out: 导航超时时间（秒）。

        Returns:
            bool: 是否成功处于目标页面。
        """
        if Page.get(page) is page_main:
            return self.ui_goto(page, time_out=time_out)
        frame = self.next_frame()
        if (
            frame is not None
            and not self.is_loading_screen(frame)
            and self._ui_page_appear_in_frame(page, frame)
            and not bond_level_up_visible(frame)
        ):
            return True
        return self.ui_goto(page, time_out=time_out)
