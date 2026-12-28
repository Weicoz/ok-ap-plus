from ok import Logger, TriggerTask

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.icons import Icons
from src.image.button_detector import ButtonThresholds
from src.image.frame_processes import local_contrast_map

logger = Logger.get_logger(__name__)

# 剧情梗概的白色复选框在右侧按钮上方，1080p 下中、日文中心分别为 (1179, 720)、(1112, 720)。
STORY_REMEMBER_BOX = (0.52, 0.647, 0.68, 0.686)

TUTORIAL_CLOSE_BOX = (0.4120, 0.7741, 0.5854, 0.8231)
TUTORIAL_CLOSE_BUTTON = ButtonThresholds.for_button(
    text_hsv=((0, 0, 200), (180, 25, 255)),
    backdrop_hsv=((84, 40, 34), (96, 68, 52)),
    name="tutorial_close",
    min_backdrop_ratio=0.75,
)


class SkipDialogTask(BaseGameTask, TriggerTask):
    """跳过剧情触发式任务：自动点击跳过对话框和确认按钮。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "跳剧情"
        self.description = "跳过剧情触发式任务：自动点击跳过对话框和确认按钮。"
        self.icon = Icons.Trigger
        self.default_config.update({"确认提示弹窗": False})
        self.config_description["确认提示弹窗"] = (
            "识别到带「取消 / 确认」按钮的系统提示框时自动点击确认；弹窗上有「本次登录不再提示」时一并勾选。"
        )

    def _switch_on(self, key: str) -> bool:
        """读取布尔开关；config 尚未加载时回落到 default_config。"""
        value = self.config.get(key) if self.config is not None else None
        if value is None:
            value = self.default_config.get(key)
        return value is True

    def handle_confirm_popup(self) -> bool:
        """处理系统提示弹窗：复用 BaseGameTask.handle_confirm 勾选不再提示并确认。"""
        handled = False
        for frame in self.loop(5, raise_if_time_out=False):
            if frame is None:
                continue
            action = self.confirm_dialog_action(frame)
            if action is None:
                return handled
            if action != "ambiguous" and self.handle_confirm(frame, after_sleep=0.35):
                handled = True
        return handled

    def _find_tutorial_close(self, frame=None):
        if frame is None:
            frame = getattr(getattr(self, "executor", None), "frame", None)
        if frame is None:
            return None
        return self.find_button(
            self.box_of_screen(*TUTORIAL_CLOSE_BOX),
            frame=frame,
            name="tutorial_close",
            thresholds=TUTORIAL_CLOSE_BUTTON,
        )

    def _story_checkbox(self, frame):
        return self.find_one(
            [FeatureList.story_remember_uncheck, FeatureList.story_remember_check],
            box=self.box_of_screen(*STORY_REMEMBER_BOX),
            frame=frame,
        )

    def _story_option_row_empty(self, frame):
        # 旧版梗概的选项行只有模糊背景。仍有文字或图标时，不能把识别失败当成没有选项。
        row = self.box_of_screen(*STORY_REMEMBER_BOX).crop_frame(frame)
        return (local_contrast_map(row) > 40).mean() < 0.01

    def handle_dialog(self, *, story_only=False):
        last_seen = self.active_time()
        last_action = None
        retry_at = 0.0
        for frame in self.loop(5, raise_if_time_out=False):
            if frame is None or self.is_loading_screen(frame):
                continue
            now = self.active_time()
            if not story_only and (action := self.confirm_dialog_action(frame)) is not None:
                last_seen = now
                if action != "ambiguous" and (action != last_action or now >= retry_at) and self.handle_confirm(frame):
                    last_action = action
                    retry_at = now + 0.5
                continue
            target = None
            if not story_only:
                target = self.find_one(FeatureList.skip_dialog, frame=frame)
            if not target and (skip := self.find_skip_story_button(frame=frame)):
                if checkbox := self._story_checkbox(frame):
                    # 接手带选项的梗概后，只处理这一页，切页时不再点其他弹窗或沿用旧版逻辑。
                    story_only = True
                    target = skip if checkbox.name == FeatureList.story_remember_check else checkbox
                elif not story_only and self._story_option_row_empty(frame):
                    target = skip
            if not target:
                if now - last_seen >= 1:
                    return
                continue
            last_seen = now
            if target.name == last_action and now < retry_at:
                continue
            self.click(target)
            last_action = target.name
            retry_at = now + 0.5

    def handle_tutorial(self):
        last_seen = self.active_time()
        for frame in self.loop(60, raise_if_time_out=False):
            if frame is None:
                continue
            target = self._find_tutorial_close(frame=frame) or self.find_one(
                FeatureList.tutorial_arrow_right, frame=frame
            )
            if target:
                self.click(target, after_sleep=0.3)
                last_seen = self.active_time()
            elif self.active_time() - last_seen >= 5:
                return
            else:
                self.sleep(0.05)

    def run(self):
        frame = self.frame
        if frame is None:
            return
        if self.find_one(FeatureList.skip_dialog, frame=frame):
            logger.info("检测到跳过对话框，开始处理")
            self.handle_dialog()
            return

        if self.find_skip_story_button(frame=frame) and self._story_checkbox(frame):
            self.handle_dialog(story_only=True)
            return

        if self.find_one(FeatureList.tutorial_arrow_right, frame=frame) or self._find_tutorial_close(frame):
            logger.info("检测到教程，开始处理")
            self.handle_tutorial()
            return

        # 放在最后：剧情跳过和教程各有更强的特征，先让它们各自处理自己的画面。
        if self._switch_on("确认提示弹窗"):
            self.handle_confirm_popup()
