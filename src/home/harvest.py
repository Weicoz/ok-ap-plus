"""Home harvest and level-up dialog handling."""

from ok import TaskDisabledException

from src.core.base_mixin.ui_mixin import UIMixin
from src.data.feature_list import FeatureList
from src.data.page import page_home
from src.home.buildings import BuildingNavigator
from src.image.frame_processes import local_contrast_map


def find_levelup_popup(task, frame):
    """以经验条缎带的左折角识别升级弹窗，避开与收获页共用的变色徽章。"""
    if frame is None:
        return None
    name = task.get_feature_by_resolution(FeatureList.home_levelup_popup)
    templates = task.executor.feature_set
    feature = templates.get_feature_by_name(frame, name)
    if feature is None:
        return None
    return task.find_one(
        name,
        frame=frame,
        box=templates.get_box_by_name(frame, name).scale(1.5),
        template=local_contrast_map(feature.mat),
        frame_processor=local_contrast_map,
        threshold=0.70,
    )


_CLAIM_FEATURES = (
    FeatureList.home_building_claim,
    FeatureList.home_ranch_claim,
)
_CLAIM_RESULT_TIMEOUT = 5.0
_CLAIM_LOOP_TIMEOUT = 50.0 + len(_CLAIM_FEATURES) * _CLAIM_RESULT_TIMEOUT
_CONFIRM_RETRY_INTERVAL = 0.5


def _plus_particle_cap_overlay_active(task) -> bool:
    """plus 弹窗补丁接管元素微粒上限弹窗时禁用上游的「确认」回退路径。

    plus 契约要求该警告框只点「取消」并在模板/OCR 任一不满足时保持 Fail-Closed；
    仅当运行环境未挂接 plus 弹窗处理器（纯上游环境及其单元测试）时才保留上游的
    「确认」领取路径。
    """
    handler = getattr(task, "_handle_element_particle_cap_overlay", None)
    if handler is None:
        return False
    if getattr(handler, "_plus_transient_overlay_wrapped", False):
        return True
    return (
        getattr(type(task), "_handle_element_particle_cap_overlay", None)
        is not UIMixin._handle_element_particle_cap_overlay
    )


def claim_home(task):
    """收获结果出现后才记为完成，徽标残留不能触发重复收获。"""
    task.last_home_levelup_clicks = 0
    frame = task.next_frame()
    if not find_levelup_popup(task, frame):
        # 先核实建筑列表已退出，再按日常任务的节奏进入家园。
        nav = BuildingNavigator(task)
        if nav.list_visible(frame):
            nav.leave_list()
        elif nav.detail_visible(frame):
            nav.close()
            nav.leave_list()
        # Keep harvest navigation at the daily task's pace even for fast order scans.
        if not task.ui_goto(page_home, interval=1.5):
            raise TaskDisabledException()

    completed = set()
    pending = None
    pending_confirmed = False
    retry_at = 0.0
    confirm_at = 0.0
    home_since = None
    frames_seen = 0
    missing_frames = 0
    loading_frames = 0
    unknown_frames = 0
    levelup_clicks = 0
    particle_cap_clicks = 0
    close_clicks = 0
    plus_cap_overlay = _plus_particle_cap_overlay_active(task)
    try:
        for frame in task.loop(_CLAIM_LOOP_TIMEOUT):
            frames_seen += 1
            if frame is None:
                missing_frames += 1
                home_since = None
                continue
            if task.is_loading_screen(frame):
                loading_frames += 1
                home_since = None
                continue
            if find_levelup_popup(task, frame):
                levelup_clicks += 1
                task.click(task.safe_box)
            elif task._handle_element_particle_cap_overlay(frame) is True:
                # 领取触发元素微粒上限警告框时安全取消，放弃当前已满槽位并保留另一槽位机会。
                particle_cap_clicks += 1
                if pending is not None:
                    completed.add(pending)
                    pending = None
                    pending_confirmed = False
                home_since = None
            elif close := task.find_one(FeatureList.home_claim_cross, frame=frame):
                close_clicks += 1
                if pending is not None:
                    completed.add(pending)
                    pending = None
                    pending_confirmed = False
                task.click(close)
            elif not plus_cap_overlay and (action := task.confirm_dialog_action(frame)) in (
                "checkbox",
                "confirm",
                "ambiguous",
            ):
                # 部分元素微粒达到存储上限时，一键领取会先弹出确认框。
                # 仅纯上游环境走该路径；plus 弹窗补丁接管后只取消、不点确认。
                now = task.active_time()
                if action != "ambiguous" and now >= confirm_at:
                    if task.handle_confirm(frame) and action == "confirm" and pending is not None:
                        pending_confirmed = True
                    confirm_at = now + _CONFIRM_RETRY_INTERVAL
            elif task.find_one(FeatureList.home_kibo_manage, frame=frame):
                now = task.active_time()
                if home_since is None:
                    home_since = now
                elapsed = now - home_since
                if pending is not None:
                    if elapsed >= _CLAIM_RESULT_TIMEOUT:
                        # 个别位置没有可领物品，但徽标仍然存在。保留另一个位置的领取机会。
                        completed.add(pending)
                        pending = None
                        pending_confirmed = False
                    elif (
                        not pending_confirmed
                        and elapsed >= 0.5
                        and now >= retry_at
                        and (target := task.find_one(pending, frame=frame))
                    ):
                        task.click(target)
                        retry_at = now + 1
                    if pending is not None:
                        continue
                for feature in _CLAIM_FEATURES:
                    if feature not in completed and (target := task.find_one(feature, frame=frame)):
                        task.click(target)
                        pending = feature
                        pending_confirmed = False
                        retry_at = now + 1
                        confirm_at = 0.0
                        home_since = now
                        break
                else:
                    if elapsed >= 1:
                        return
                continue
            else:
                unknown_frames += 1
            home_since = None
            task.sleep(0.1)
    except TimeoutError:
        task.logger.warning(
            f"家园收获等待超时：frames={frames_seen} missing={missing_frames} loading={loading_frames} "
            f"unknown={unknown_frames} levelup_clicks={levelup_clicks} close_clicks={close_clicks} "
            f"particle_cap_clicks={particle_cap_clicks} "
            f"completed={len(completed)} pending={pending is not None}"
        )
        raise
    finally:
        task.last_home_levelup_clicks = levelup_clicks
