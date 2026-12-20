"""Update the home terminal from a fresh collection and backpack scan."""

from src.core.base_game_task import BaseGameTask
from src.home.scheduler import TerminalRunner
from src.icons import Icons
from src.tasks.account_session import check_terminal_account


class HomeInventoryTask(BaseGameTask):
    uses_home = True
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45
    queue_replay_safe = True
    sub_task_config_name = "HomeInventoryTask"
    sub_task_default_config = {"自动开始制作": True}
    queue_config_overrides = {"自动开始制作": False}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "更新背包库存"
        self.description = "一键收集家园并扫描背包，按补货规则下单。"
        self.icon = Icons.Task
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(
            {"自动开始制作": self.tr("更新库存后执行终端待办。家园终端和超级队列调用时自动关闭。")}
        )
        self.requested_store = None
        self.crafting = False
        self.completed_runs = 0

    def disable(self):
        self.requested_store = None
        super().disable()

    def run(self):
        ctx = vars(self).get("queue_context")
        # A daily subtask may run while a separate terminal refresh is waiting in the executor.
        if self.requested_store is not None and not self.has_account_binding:
            store, self.requested_store = self.requested_store, None
            with self.use_account(self.account_scope, options=self.queue_config_overrides):
                completed = self._update(TerminalRunner(self, store))
        else:
            completed = self._update(TerminalRunner(self, ctx.host.home_store) if ctx else TerminalRunner(self))
        # A cancelled launch also goes idle. Only a successful run can reopen a plan.
        if completed and not self.has_account_binding:
            self.completed_runs += 1
        return completed

    def _update(self, runner):
        if self.current_account_id:
            check_terminal_account(self, runner.store.read())
        runner.refresh()
        if self._sub_task_cfg("自动开始制作") is True:
            self.crafting = True
            try:
                if not runner.run():
                    return False
                # A run can stop normally with requests blocked by missing materials.
                state = runner.store.read()
                return not (state.has_item_work or state.equip_requests)
            finally:
                self.crafting = False
        return True


class HomeProductionTask(BaseGameTask):
    """Only the terminal's explicit button can arm this hidden entry point."""

    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45
    ensure_main_on_start = False
    owns_game = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("制作")
        self.visible = False
        self.requested_store = None
        self.completed_runs = 0

    def run(self):
        store, self.requested_store = self.requested_store, None
        if store is None:
            raise ValueError(self.tr("请从超级队列或家园终端启动。"))
        self._logged_in = False
        self.ensure_main()
        if TerminalRunner(self, store).run():
            self.completed_runs += 1
