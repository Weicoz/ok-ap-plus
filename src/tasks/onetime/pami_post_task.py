from src.core.base_game_task import BaseGameTask
from src.data.page import page_main, page_menu
from src.icons import Icons
from src.image import pami_post as ui


class PamiPostTask(BaseGameTask):
    """从主界面、目录或邮局内继续，按当前帧的红点选择下一步。"""

    ensure_main_on_start = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动帕米邮局"
        self.description = self.tr("逐页处理帕米邮局的红点来信，自动选择第一项回复。")
        self.icon = Icons.Task

    def _next_action(self, frame):
        if ui.letter_visible(frame):
            if y := ui.first_reply(frame):
                return "reply", (1180, y)
            # 选项淡入时正文已带红点，不能提前切换话题或退出。
            if ui.unread_body(frame):
                return None
            if topic := ui.first_topic(frame):
                return "topic", (180, topic[1] + 24)
            return "back", None

        if tab := ui.selected_tab(frame):
            unread = ui.unread_tabs(frame)
            if unread and tab not in unread:
                return "tab", (115, unread[0])
            if envelope := ui.first_envelope(frame):
                # 红点贴在倾斜的照片右上角，向内点，避开重叠的下一封。
                x, y = envelope
                return "envelope", (x - 38, y + 12)
            if tab in unread:
                return None  # 信封尚未飞入，不能把空白过渡帧当成完成。
            return "clear", None

        if (post_center := ui.post_button_center(frame)) is not None:
            return ("post", post_center) if ui.post_badge(frame) else ("no_post", None)
        if self._ui_page_appear_in_frame(page_menu, frame):
            return ("more", (960, 1021)) if ui.more_badge(frame) else ("no_more", None)
        if self._ui_page_appear_in_frame(page_main, frame):
            return "menu", None
        return None

    def run(self):
        previous = last_input = None
        since = next_input = 0.0
        progress = self.active_time()
        for frame in self.loop(time_out=300):
            if self.active_time() - progress > 12:
                raise TimeoutError(self.tr("帕米邮局画面长时间没有进展，请检查游戏界面。"))
            if frame is None or self.is_loading_screen(frame):
                previous = None
                continue
            action = self._next_action(frame)
            if action is None:
                previous = None
                continue
            kind, point = action
            now = self.active_time()
            if kind != previous:
                previous, since = kind, now
            # 回复会立即生成新的话题，连续新帧确认空列表后才返回或结束。
            if kind in ("clear", "no_more", "no_post", "back") and now - since < 0.22:
                continue
            if kind in ("clear", "no_more", "no_post"):
                return
            if kind == last_input and now < next_input:
                continue
            if kind != last_input:
                progress = now
            last_input = kind
            if point is None:
                self.send_key("esc")
            else:
                self.click(round(point[0] * frame.shape[1] / 1920), round(point[1] * frame.shape[0] / 1080))
            next_input = self.active_time() + (0.18 if kind in ("reply", "topic") else 0.32)
