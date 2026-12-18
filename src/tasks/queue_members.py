"""Adapt registered task instances without starting another executor or saving temporary settings."""

import time
from contextlib import contextmanager

from src.account.context import AccountScope
from src.account.override_mixin import AccountOverrideMixin
from src.super_queue.scheduler import Defer, Done, Yield


class ReviewRequired(RuntimeError):
    """Do not dispatch more work in this game session."""


class InvalidMember(ValueError):
    """An unavailable target or invalid setting should skip retries."""


def registered(executor):
    return {
        f"{type(t).__module__}.{type(t).__name__}": t
        for t in executor.onetime_tasks
        if getattr(t, "visible", True) and getattr(t, "owns_game", False) is not True
    }


def task_settings(task, options, account):
    """Determine the login mode before selecting anyone's overrides."""
    if not options.keys() <= task.default_config.keys():
        raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    for key, value in options.items():
        base = task.default_config[key]
        if base is not None and type(value) is not type(base) and not (type(base) is float and type(value) is int):
            raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    controls = {**task.default_config, **(task.config or {}), **options}
    # A switching daily task selects its own identity inside each round.
    scope = AccountScope.load(
        "" if controls.get("多账户模式") else account,
        independent=controls.get("多账户独立配置", True),
    )
    return scope, scope.config_for(task, options)


def task_options(task, options, account):
    return task_settings(task, options, account)[1]


@contextmanager
def _temporary(task, **attrs):
    old = vars(task).copy()
    try:
        vars(task).update(attrs)
        yield
    finally:
        for name in attrs:
            if name in old:
                vars(task)[name] = old[name]
            else:
                vars(task).pop(name, None)


class MemberSession:
    """Cooperative exits happen on the executor thread, after releasing the member's inputs."""

    def __init__(self, host, queue, run):
        self.host = host
        self.queue = queue
        self.run = run
        self.member = queue.members[run.member_id]
        self.entry = run.entry
        self.checkpoint = run.checkpoint
        self.result = None
        self.retry_allowed = True
        self.last = host.active_time()

    def elapsed(self):
        now = self.host.active_time()
        elapsed = max(0, now - self.last)
        self.run.active += elapsed
        self.run.idle += elapsed
        self.last = now

    def check(self):
        self.elapsed()
        if self.member.stall_timeout and self.run.idle >= self.member.stall_timeout:
            raise TimeoutError(self.host.tr("成员长时间没有进展。"))

    def progress(self):
        self.elapsed()
        self.run.idle = 0

    def should_yield(self, *, allow_preemption=True):
        self.host.executor.check_enabled()
        if self.host.skip_id == self.run.id:
            return True
        if not allow_preemption:
            return False
        priority = self.queue.priority(self.run.member_id)
        return self.queue.select(time.time(), above=priority, blocked=self.host.blocked) is not None

    def boundary(self, checkpoint, *, final=False, allow_preemption=True):
        """True tells the caller to return now. It must not enter another game step."""
        self.progress()
        if not final and self.should_yield(allow_preemption=allow_preemption):
            self.result = Yield(checkpoint)
            return True
        return False

    def task(self):
        task = registered(self.host.executor).get(self.member.target)
        if task is None:
            raise InvalidMember(self.member.target)
        plan = self.queue.state.plan
        scope, config = task_settings(task, self.member.options, plan.account)
        binding = (
            task.use_account(scope, config=config)
            if isinstance(task, AccountOverrideMixin)
            else _temporary(task, config=config, current_account_id=scope.account_id, current_user="")
        )
        with (
            binding,
            _temporary(
                task,
                info={},
                _logged_in=False,
                queue_context=self,
                queue_production=plan.production,
                active_time=self.host.active_time,
                daily_runner=None,
                running=True,
                _enabled=True,
                _paused=False,
                exit_after_task=False,
            ),
        ):
            if getattr(task, "should_ensure_main_on_start", lambda: False)():
                task.ensure_main(time_out=task.start_ensure_main_timeout)
            # Only opt-in tasks can repeat a failed run() without duplicating side effects.
            self.retry_allowed = getattr(task, "queue_replay_safe", False) is True
            with (
                _temporary(self.host, needs_frame=getattr(task, "needs_frame", True)),
                self.host.use_sleep_check(task.sleep_check, task.sleep_check_interval),
            ):
                returned = task.run()
            if self.result is not None:
                return self.result
            if isinstance(returned, (Yield, Defer, Done)):
                return returned
            if task.daily_runner and task.daily_runner.final_summary.get("status") == "未开始":
                return Done("skipped")
            if returned is False or (task.daily_runner and task.daily_runner.final_summary.get("all_fail_tasks")):
                # A known negative outcome is terminal. Do not replay an entire daily round.
                return Done("failed", task.tr("任务执行失败"))
            return Done()
