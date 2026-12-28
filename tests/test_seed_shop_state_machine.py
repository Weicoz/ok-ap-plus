"""种子店状态机属性测试：离线复现「未找到栗栗花小铺的交互图标」并固化不变量。

覆盖 APFLT-14d10a7fc3a9：
- 取帧/识别耗时不得吞噬方向键实际保持时长（最小反例含 2.0s 慢首帧与 0.9s 帧间隔）。
- 每次重试前必须重新进入家园，重试次数有界，耗尽后 Fail-Closed 抛 WaitFailedException。
- 未匹配交互图标时不得发送 F 或点击；确认弹窗点击只允许发生在按钮与提示文本同时匹配时。
- 失败不得被静默吞掉，也不得把缺货跳过误报为已购买。
"""

import random
import statistics
import unittest
from contextlib import ExitStack
from typing import cast
from unittest.mock import Mock

from ok import TaskDisabledException, WaitFailedException

from src.data.feature_list import FeatureList as F
from src.data.home_seeds import SHOP_SEEDS
from src.data.page import page_main
from src.home.seed_shop import SEEDS, SeedShop
from src.interaction.key import hold_key

MISSING_ICON = "未找到栗栗花小铺的交互图标。"
CANNOT_OPEN = "未能打开小铺或开启批量购买。"
MAX_FRAME_DELAY = 2.2
TERMINAL_KINDS = {"prompt", "loading", "unknown"}


class Clock:
    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def bind_loop(task) -> None:
    """与 BaseGameTask.loop 同口径：按 active_time 计超时并逐次取帧。"""

    def loop(time_out=10.0, yield_frame=True, raise_if_time_out=True):
        start_time = task.active_time()
        while task.active_time() - start_time < time_out:
            if yield_frame:
                yield task.next_frame()
            else:
                yield None
        if raise_if_time_out:
            if isinstance(raise_if_time_out, Exception):
                raise raise_if_time_out
            if isinstance(raise_if_time_out, type) and issubclass(raise_if_time_out, BaseException):
                raise raise_if_time_out("Loop time out.")
            raise TimeoutError("Loop time out.")

    task.loop = loop


def make_shop():
    task = Mock()
    task.tr = lambda message: message
    task.logger = Mock()
    task.click = Mock(return_value=True)
    task.send_key = Mock(return_value=True)
    task.send_key_down = Mock(return_value=True)
    task.send_key_up = Mock(return_value=True)
    task.info_set = Mock()
    task.sleep = Mock()
    task.ui_ensure = Mock(return_value=True)
    task._arrival_hud = Mock()
    task.box_of_screen = Mock(return_value="confirm_box")
    task.executor = Mock()
    task.executor.interaction = Mock()
    bind_loop(task)
    return task, SeedShop(task)


def mock_of(target, name: str) -> Mock:
    return cast(Mock, getattr(target, name))


def feed_frames(task, clock, plan, *, default_kind="hud", default_delay=0.2):
    """每次取帧推进给定时延；计划耗尽后按默认帧继续，保证循环必然有界结束。"""
    queue = list(plan)
    seen = []

    def next_frame():
        if queue:
            delay, kind = queue.pop(0)
        else:
            delay, kind = default_delay, default_kind
        clock.advance(delay)
        seen.append((clock.now, kind))
        return kind

    task.active_time = clock
    task.next_frame = next_frame
    return seen


def _legacy_walk_to_shop(shop):
    """移植前基线版 _walk_to_shop：单个 1.8s loop 同时承担取帧识别与按住方向键。"""
    with ExitStack() as keys:
        moving = False
        for frame in shop.task.loop(time_out=1.8, raise_if_time_out=False):
            if frame is None:
                continue
            if shop.task.is_loading_screen(frame) or shop.task.find_one(
                F.seed_shop_interact, frame=frame, threshold=0.84
            ):
                break
            if not shop.task._map_hud(frame):
                break
            if not moving:
                for key in ("w", "d"):
                    if keys.enter_context(hold_key(shop.task, key)) is None:
                        keys.close()
                        break
                else:
                    moving = True


def _walk_probe(walk, plan, default_kind, default_delay):
    task, shop = make_shop()
    clock = Clock()
    events = []
    task.send_key_down = Mock(side_effect=lambda key: events.append((clock.now, "down", key)) or True)
    task.send_key_up = Mock(side_effect=lambda key: events.append((clock.now, "up", key)) or True)
    task._map_hud = Mock(side_effect=lambda frame: frame == "hud")
    task.is_loading_screen = Mock(side_effect=lambda frame: frame == "loading")
    task.find_one = Mock(
        side_effect=lambda feature, frame=None, **kwargs: feature is F.seed_shop_interact and frame == "prompt"
    )
    seen = feed_frames(task, clock, plan, default_kind=default_kind, default_delay=default_delay)
    walk(shop)
    downs = [stamp for stamp, action, _key in events if action == "down"]
    ups = [stamp for stamp, action, _key in events if action == "up"]
    if not downs:
        return False, [], None
    press_at = max(downs)
    release_at = min(ups)
    early_terminal = [kind for stamp, kind in seen if stamp > press_at and kind in TERMINAL_KINDS]
    return True, early_terminal, release_at - press_at


def benchmark_walk_hold(seed=20261226, groups=240):
    """离线对照基准：旧/新 _walk_to_shop 在相同随机时延下的方向键保持时长。

    口径：固定 seed 派生 groups 组取帧序列（最多 6 帧显式计划 + 默认帧，帧延迟取
    [0.05, 2.2]s，画面类型含 hud/prompt/loading/unknown/None）；只统计按下 w+d 且
    按键后未出现早停帧的「无早停完整行走」组；under_hold 指保持不足 WALK_SECONDS。
    """
    rng = random.Random(seed)
    kinds = ["hud", "hud", "hud", "hud", "prompt", "loading", "unknown", None]
    plans = []
    for _ in range(groups):
        steps = rng.randint(0, 6)
        plan = [(round(rng.uniform(0.05, MAX_FRAME_DELAY), 3), rng.choice(kinds)) for _ in range(steps)]
        default_kind = rng.choice(["hud", "hud", "prompt", "loading"])
        default_delay = round(rng.uniform(0.05, MAX_FRAME_DELAY), 3)
        plans.append((plan, default_kind, default_delay))
    variants = {
        "legacy": _legacy_walk_to_shop,
        "fixed": lambda shop: shop._walk_to_shop(),
    }
    result = {"seed": seed, "groups": groups, "frame_delay_range": [0.05, MAX_FRAME_DELAY]}
    for name, walk in variants.items():
        complete = 0
        under_hold = 0
        held_durations = []
        for plan, default_kind, default_delay in plans:
            pressed, early_terminal, held = _walk_probe(walk, plan, default_kind, default_delay)
            if not pressed or early_terminal:
                continue
            complete += 1
            held_durations.append(held)
            if held + 1e-9 < SeedShop.WALK_SECONDS:
                under_hold += 1
        result[name] = {
            "complete_groups": complete,
            "under_hold_groups": under_hold,
            "min_held": min(held_durations) if held_durations else None,
            "median_held": statistics.median(held_durations) if held_durations else None,
            "max_held": max(held_durations) if held_durations else None,
        }
    return result


class TestSeedShopStateMachine(unittest.TestCase):
    def test_property_walk_holds_direction_keys_full_duration_under_random_latency(self):
        rng = random.Random(20261226)
        kinds = ["hud", "hud", "hud", "hud", "prompt", "loading", "unknown", None]
        for _ in range(240):
            task, shop = make_shop()
            clock = Clock()
            events = []
            task.send_key_down = Mock(side_effect=lambda key: events.append((clock.now, "down", key)) or True)
            task.send_key_up = Mock(side_effect=lambda key: events.append((clock.now, "up", key)) or True)
            task._map_hud = Mock(side_effect=lambda frame: frame == "hud")
            task.is_loading_screen = Mock(side_effect=lambda frame: frame == "loading")
            task.find_one = Mock(
                side_effect=lambda feature, frame=None, **kwargs: feature is F.seed_shop_interact and frame == "prompt"
            )
            steps = rng.randint(0, 6)
            plan = [(round(rng.uniform(0.05, MAX_FRAME_DELAY), 3), rng.choice(kinds)) for _ in range(steps)]
            default_kind = rng.choice(["hud", "hud", "prompt", "loading"])
            seen = feed_frames(
                task,
                clock,
                plan,
                default_kind=default_kind,
                default_delay=round(rng.uniform(0.05, MAX_FRAME_DELAY), 3),
            )
            shop._walk_to_shop()

            downs = [stamp for stamp, action, _key in events if action == "down"]
            ups = [stamp for stamp, action, _key in events if action == "up"]
            self.assertEqual(mock_of(task, "send_key_down").call_count, mock_of(task, "send_key_up").call_count)
            mock_of(task, "click").assert_not_called()
            mock_of(task, "send_key").assert_not_called()
            if not downs:
                self.assertEqual(ups, [])
                continue
            self.assertEqual(mock_of(task, "send_key_down").call_count, 2)
            press_at = max(downs)
            release_at = min(ups)
            self.assertGreaterEqual(release_at, press_at)
            self.assertEqual(max(ups), release_at)
            early_terminal = [kind for stamp, kind in seen if stamp > press_at and kind in TERMINAL_KINDS]
            held = release_at - press_at
            # 释放发生在按下后首个到达的帧（单帧延迟上限 2.2s）或更早的早停帧；
            # WALK_FRAME_GRACE 约束第二段 loop 的生命周期，无法中断阻塞中的取帧。
            self.assertLessEqual(held, shop.WALK_SECONDS + MAX_FRAME_DELAY + 1e-6)
            if not early_terminal and default_kind == "hud":
                self.assertGreaterEqual(held + 1e-9, shop.WALK_SECONDS)

    def test_property_walk_rejected_keys_never_leave_a_direction_held(self):
        rng = random.Random(20261227)
        for _ in range(220):
            task, shop = make_shop()
            clock = Clock()
            held = set()
            events = []
            reject_mode = rng.choice(["none", "w_once", "d_once", "w_twice", "d_twice", "all_w", "all_d"])
            attempts = {"w": 0, "d": 0}

            def reject(key: str) -> bool:
                attempts[key] += 1
                if reject_mode == "all_w":
                    return key == "w"
                if reject_mode == "all_d":
                    return key == "d"
                if reject_mode == "w_once":
                    return key == "w" and attempts[key] == 1
                if reject_mode == "d_once":
                    return key == "d" and attempts[key] == 1
                if reject_mode == "w_twice":
                    return key == "w" and attempts[key] <= 2
                return key == "d" and attempts[key] <= 2

            def down(key: str) -> bool:
                if reject(key):
                    events.append(("reject", key))
                    return False
                held.add(key)
                events.append(("down", key))
                return True

            def up(key: str) -> bool:
                if key in held:
                    held.remove(key)
                    events.append(("up", key))
                return True

            task.send_key_down = Mock(side_effect=down)
            task.send_key_up = Mock(side_effect=up)
            task._map_hud = Mock(return_value=True)
            task.is_loading_screen = Mock(return_value=False)
            task.find_one = Mock(return_value=None)
            feed_frames(
                task,
                clock,
                [(round(rng.uniform(0.05, 0.6), 3), "hud") for _ in range(rng.randint(1, 6))],
                default_kind="hud",
                default_delay=round(rng.uniform(0.05, 0.6), 3),
            )
            shop._walk_to_shop()
            self.assertEqual(held, set())
            self.assertEqual(events.count(("down", "w")), events.count(("up", "w")))
            self.assertEqual(events.count(("down", "d")), events.count(("up", "d")))
            if ("reject", "w") in events:
                self.assertNotIn(("down", "d"), events[: events.index(("reject", "w")) + 1])
            mock_of(task, "click").assert_not_called()
            mock_of(task, "send_key").assert_not_called()

    def test_regression_slow_first_frame_2s_still_holds_full_walk_duration(self):
        # 最小反例：首帧取帧 2.0s 时旧实现按下即释放（0s 前进）。
        task, shop = make_shop()
        clock = Clock()
        events = []
        task.send_key_down = Mock(side_effect=lambda key: events.append((clock.now, "down", key)) or True)
        task.send_key_up = Mock(side_effect=lambda key: events.append((clock.now, "up", key)) or True)
        task._map_hud = Mock(side_effect=lambda frame: frame == "hud")
        task.is_loading_screen = Mock(return_value=False)
        task.find_one = Mock(return_value=None)
        feed_frames(task, clock, [(2.0, "hud"), (0.2, "hud")], default_kind="hud", default_delay=0.2)
        shop._walk_to_shop()
        press_at = min(stamp for stamp, action, _key in events if action == "down")
        release_at = max(stamp for stamp, action, _key in events if action == "up")
        self.assertEqual(mock_of(task, "send_key_down").call_count, 2)
        self.assertEqual(mock_of(task, "send_key_up").call_count, 2)
        self.assertGreaterEqual(release_at - press_at + 1e-9, shop.WALK_SECONDS)

    def test_regression_slow_frame_cadence_09s_still_holds_full_walk_duration(self):
        # 最小反例：帧间隔 0.9s 时旧实现只走 0.9s。
        task, shop = make_shop()
        clock = Clock()
        events = []
        task.send_key_down = Mock(side_effect=lambda key: events.append((clock.now, "down", key)) or True)
        task.send_key_up = Mock(side_effect=lambda key: events.append((clock.now, "up", key)) or True)
        task._map_hud = Mock(side_effect=lambda frame: frame == "hud")
        task.is_loading_screen = Mock(return_value=False)
        task.find_one = Mock(return_value=None)
        feed_frames(task, clock, [(0.9, "hud"), (0.9, "hud")], default_kind="hud", default_delay=0.9)
        shop._walk_to_shop()
        press_at = min(stamp for stamp, action, _key in events if action == "down")
        release_at = max(stamp for stamp, action, _key in events if action == "up")
        self.assertEqual(mock_of(task, "send_key_down").call_count, 2)
        self.assertEqual(mock_of(task, "send_key_up").call_count, 2)
        self.assertGreaterEqual(release_at - press_at + 1e-9, shop.WALK_SECONDS)

    def test_regression_near_timeout_first_frame_175s_still_holds_full_walk_duration(self):
        # 最小反例：首帧 1.75s 时旧实现只走 0.05s。
        task, shop = make_shop()
        clock = Clock()
        events = []
        task.send_key_down = Mock(side_effect=lambda key: events.append((clock.now, "down", key)) or True)
        task.send_key_up = Mock(side_effect=lambda key: events.append((clock.now, "up", key)) or True)
        task._map_hud = Mock(side_effect=lambda frame: frame == "hud")
        task.is_loading_screen = Mock(return_value=False)
        task.find_one = Mock(return_value=None)
        feed_frames(task, clock, [(1.75, "hud"), (0.05, "hud")], default_kind="hud", default_delay=0.05)
        shop._walk_to_shop()
        press_at = min(stamp for stamp, action, _key in events if action == "down")
        release_at = max(stamp for stamp, action, _key in events if action == "up")
        self.assertEqual(mock_of(task, "send_key_down").call_count, 2)
        self.assertEqual(mock_of(task, "send_key_up").call_count, 2)
        self.assertGreaterEqual(release_at - press_at + 1e-9, shop.WALK_SECONDS)

    def test_property_open_shop_retries_bounded_and_reenters_home_before_walk(self):
        rng = random.Random(20261228)
        for _ in range(260):
            task, shop = make_shop()
            events = []
            attempt_count = shop.SHOP_ATTEMPTS
            plan = []
            for _index in range(attempt_count):
                switch_mode = rng.choice(["enter", "reenter", "fail_prompt", "fail_after_leave"])
                interact_mode = rng.choice(["miss", "miss", "hit", "raise"])
                plan.append((switch_mode, interact_mode))

            switch_queue = []
            interact_queue = []
            for switch_mode, interact_mode in plan:
                if switch_mode == "enter":
                    switch_queue.append(("return", True))
                elif switch_mode == "reenter":
                    switch_queue.extend([("return", False), ("return", True)])
                elif switch_mode == "fail_prompt":
                    switch_queue.append(("raise", "无法确认进出家园的提示。"))
                else:
                    switch_queue.extend([("return", False), ("raise", "无法确认进出家园的提示。")])
                interact_queue.append(interact_mode)

            entered = {"value": False}

            def switch(*, entering_only=False):
                events.append(("switch", entering_only))
                kind, value = switch_queue.pop(0)
                if kind == "raise":
                    entered["value"] = False
                    raise WaitFailedException(value)
                entered["value"] = bool(value)
                return value

            def walk():
                events.append(("walk", entered["value"]))
                self.assertTrue(entered["value"], events)

            def interact():
                events.append(("interact",))
                mode = interact_queue.pop(0)
                if mode == "hit":
                    return True
                if mode == "raise":
                    raise WaitFailedException(CANNOT_OPEN)
                return False

            shop._switch_home = Mock(side_effect=switch)
            shop._walk_to_shop = Mock(side_effect=walk)
            shop._interact = Mock(side_effect=interact)

            simulated_error = None
            expected_events = []
            entered_sim = False
            for switch_mode, interact_mode in plan:
                expected_events.append(("switch", False))
                if switch_mode == "enter":
                    entered_sim = True
                elif switch_mode == "reenter":
                    expected_events.append(("switch", True))
                    entered_sim = True
                elif switch_mode == "fail_prompt":
                    simulated_error = "无法确认进出家园的提示。"
                    break
                else:
                    expected_events.append(("switch", True))
                    simulated_error = "无法确认进出家园的提示。"
                    break
                expected_events.append(("walk", entered_sim))
                expected_events.append(("interact",))
                if interact_mode == "hit":
                    break
                if interact_mode == "raise":
                    simulated_error = CANNOT_OPEN
                    break
            else:
                simulated_error = MISSING_ICON

            if simulated_error is None:
                shop._open_shop()
            else:
                with self.assertRaises(WaitFailedException) as caught:
                    shop._open_shop()
                self.assertEqual(str(caught.exception), simulated_error)
            self.assertEqual(events, expected_events)
            walks = [item[1] for item in events if item[0] == "walk"]
            self.assertLessEqual(len(walks), shop.SHOP_ATTEMPTS)
            self.assertTrue(all(walks))
            self.assertLessEqual(shop._interact.call_count, shop.SHOP_ATTEMPTS)
            mock_of(task, "click").assert_not_called()
            mock_of(task, "send_key").assert_not_called()
            mock_of(task, "info_set").assert_not_called()
            warnings = [record.args[0] for record in mock_of(task, "logger").warning.call_args_list]
            started_attempts = sum(1 for item in events if item[0] == "switch" and item[1] is False)
            for attempt_index in range(1, started_attempts):
                self.assertTrue(any(f"第 {attempt_index + 1} 次前往小铺" in message for message in warnings))
            if simulated_error == MISSING_ICON:
                self.assertEqual(len(walks), shop.SHOP_ATTEMPTS)
                self.assertTrue(any("停止购买" in message for message in warnings))

    def test_property_interact_never_presses_f_without_prompt_and_fails_closed(self):
        rng = random.Random(20261229)
        kinds = [None, "loading", "unknown", "hud", "hud", "prompt", "shop"]
        for _ in range(240):
            task, shop = make_shop()
            clock = Clock()
            current = {"kind": None}
            events = []
            seen = []
            task.sleep = Mock(side_effect=lambda seconds: clock.advance(seconds))
            shop._shop_visible = Mock(side_effect=lambda frame: frame == "shop")
            task._map_hud = Mock(side_effect=lambda frame: frame in ("hud", "prompt"))
            task.is_loading_screen = Mock(side_effect=lambda frame: frame == "loading")
            task.find_one = Mock(
                side_effect=lambda feature, frame=None, **kwargs: feature is F.seed_shop_interact and frame == "prompt"
            )

            def send_key(key, **kwargs):
                events.append((clock.now, key, current["kind"], kwargs.get("down_time")))
                return True

            task.send_key = Mock(side_effect=send_key)
            steps = rng.randint(1, 6)
            plan = [(round(rng.uniform(0.05, 0.8), 3), rng.choice(kinds)) for _ in range(steps)]
            default_kind = rng.choice(["hud", "hud", "loading", None, "prompt"])
            queue = list(plan)

            def next_frame():
                if queue:
                    delay, kind = queue.pop(0)
                else:
                    delay, kind = 0.25, default_kind
                clock.advance(delay)
                current["kind"] = kind
                seen.append(kind)
                return kind

            task.active_time = clock
            task.next_frame = next_frame
            plan_kinds = [kind for _delay, kind in plan]
            prompt_possible = "prompt" in plan_kinds or default_kind == "prompt"
            result = None
            error = None
            try:
                result = shop._interact()
            except WaitFailedException as caught:
                error = str(caught)
            self.assertLessEqual(len(seen), 80)
            if error is not None:
                self.assertIn(error, (MISSING_ICON, CANNOT_OPEN))
                if error == MISSING_ICON:
                    self.assertEqual(events, [])
                else:
                    self.assertGreaterEqual(len(events), 1)
            elif result:
                self.assertIn("shop", seen)
            else:
                self.assertEqual(events, [])
                self.assertNotIn("shop", seen)
            if not prompt_possible:
                self.assertEqual(events, [])
            for _stamp, key, frame_kind, down_time in events:
                self.assertEqual(key, "f")
                self.assertEqual(frame_kind, "prompt")
                self.assertEqual(down_time, 0.09)
            if "shop" in plan_kinds:
                self.assertNotIn(error, (MISSING_ICON, CANNOT_OPEN))
                if error is not None:
                    self.assertEqual(error, CANNOT_OPEN)
                    self.assertGreaterEqual(len(events), 1)
            self.assertEqual(mock_of(task, "send_key").call_count, len(events))
            mock_of(task, "click").assert_not_called()
            mock_of(task, "info_set").assert_not_called()

    def test_property_switch_home_never_clicks_unconfirmed_prompt(self):
        rng = random.Random(20261230)
        prompts = ["enter", "leave", "none", "both", "unknown"]
        for _ in range(240):
            task, shop = make_shop()
            clock = Clock()
            current = {"frame": None}
            events = []
            arrivals = []
            task.click = Mock(side_effect=lambda box: events.append((clock.now, "click", current["frame"])) or True)
            task.send_key = Mock(
                side_effect=lambda key, **kwargs: (
                    events.append((clock.now, "key", (key, current["frame"], kwargs.get("down_time")))) or True
                )
            )
            task._arrival_hud = Mock(side_effect=lambda: arrivals.append((clock.now, current["frame"])))
            task.find_one = Mock(
                side_effect=lambda feature, box=None, frame=None, **kwargs: (
                    "confirm" if frame is not None and frame[0] else None
                )
            )
            task._map_text = Mock(
                side_effect=lambda frame, key, region: (
                    frame is not None
                    and (
                        (key == "enter_home" and frame[1] in ("enter", "both"))
                        or (key == "leave_home" and frame[1] in ("leave", "both"))
                    )
                )
            )
            task._map_hud = Mock(side_effect=lambda frame: frame is not None and frame[3])
            task.is_loading_screen = Mock(side_effect=lambda frame: frame is not None and frame[2])
            plan = []
            for _step in range(rng.randint(1, 22)):
                confirm = rng.choice([True, False])
                prompt = rng.choice(prompts)
                loading = rng.choice([False, False, False, True])
                hud = rng.choice([True, True, False])
                plan.append((round(rng.uniform(0.05, 0.8), 3), (confirm, prompt, loading, hud)))
            queue = list(plan)

            def next_frame():
                if queue:
                    delay, frame = queue.pop(0)
                else:
                    delay, frame = 0.5, (False, "none", False, True)
                clock.advance(delay)
                current["frame"] = frame
                return frame

            task.active_time = clock
            task.next_frame = next_frame
            outcome = None
            error = None
            try:
                outcome = shop._switch_home()
            except WaitFailedException as exc:
                error = str(exc)

            accepted_click = None
            last_click_at = None
            last_key_at = None
            for stamp, kind, payload in events:
                if kind == "click":
                    frame = payload
                    self.assertTrue(frame[0])
                    self.assertIn(frame[1], ("enter", "leave", "both"))
                    if last_click_at is not None:
                        self.assertGreaterEqual(stamp - last_click_at + 1e-9, 1.0)
                    last_click_at = stamp
                    if accepted_click is None:
                        accepted_click = frame[1] in ("enter", "both")
                else:
                    key, frame = payload[0], payload[1]
                    down_time = payload[2]
                    self.assertEqual(key, "h")
                    self.assertEqual(down_time, 0.09)
                    self.assertIsNotNone(frame)
                    self.assertFalse(frame[0])
                    self.assertTrue(frame[3])
                    if last_key_at is not None:
                        self.assertGreaterEqual(stamp - last_key_at + 1e-9, 1.0)
                    last_key_at = stamp
                    if accepted_click is not None:
                        self.fail("accepted confirmation must stop further H presses")
            first_click_at = next((stamp for stamp, kind, _payload in events if kind == "click"), None)
            for stamp, frame in arrivals:
                self.assertIsNotNone(frame)
                self.assertTrue(frame[2])
                self.assertIsNotNone(first_click_at)
                self.assertGreaterEqual(stamp, first_click_at)
            if error == "进出家园后未检测到加载画面，已停止移动。":
                self.assertIsNotNone(accepted_click)
                self.assertEqual(arrivals, [])
            elif error == "无法确认进出家园的提示。":
                self.assertIsNone(accepted_click)
                self.assertEqual(arrivals, [])
            else:
                self.assertIsNotNone(outcome)
                self.assertIsNotNone(accepted_click)
                self.assertEqual(outcome, accepted_click)
                self.assertEqual(len(arrivals), 1)

    def test_property_buy_failure_not_swallowed_and_skip_is_explicit(self):
        rng = random.Random(20261231)
        names = list(SHOP_SEEDS)
        self.assertEqual(names, list(SEEDS))
        for _ in range(220):
            task, shop = make_shop()
            chosen = set(rng.sample(names, rng.randint(1, 4)))
            requested = [name for name in names if name in chosen]
            stock_names = [name for name in requested if rng.choice([True, False])]
            ui_disabled = rng.random() < 0.08
            failure = "none" if ui_disabled else rng.choice(["none", "none", "open", "prepare", "add", "checkout"])
            if failure in ("add", "checkout") and not stock_names:
                failure = rng.choice(["none", "open", "prepare"])
            enough_stock = (not ui_disabled) and failure == "none" and rng.random() < 0.12
            limits = {name: (1 if name in requested else 0) for name in names}
            stock = {
                kind.value: (1 if enough_stock else 0) if name in requested else 0 for name, kind in SHOP_SEEDS.items()
            }
            slot_for = {name: index for index, name in enumerate(stock_names)}
            calls = {"add": [], "checkout": []}

            def open_shop():
                if failure == "open":
                    raise WaitFailedException(MISSING_ICON)

            def prepare_batch():
                if failure == "prepare":
                    raise WaitFailedException(CANNOT_OPEN)
                return {name: slot_for[name] for name in stock_names}

            def add_seed(slot, name, cart):
                calls["add"].append((slot, name))
                if failure == "add" and len(calls["add"]) == 1:
                    raise WaitFailedException("无法核对商品或购买数量，已停止购买。")
                cart[slot] = (name, "mark")

            def checkout(cart):
                calls["checkout"].append(dict(cart))
                if failure == "checkout":
                    raise WaitFailedException("已点击购买但未确认到账，请检查背包后再运行。")

            shop._stock = Mock(return_value=stock)
            shop._open_shop = Mock(side_effect=open_shop)
            shop._prepare_batch = Mock(side_effect=prepare_batch)
            shop._add_seed = Mock(side_effect=add_seed)
            shop._checkout = Mock(side_effect=checkout)
            task.ui_ensure = Mock(return_value=not ui_disabled)
            task._map_hud = Mock(side_effect=lambda frame: frame == "hud")
            task.is_loading_screen = Mock(return_value=False)
            shop._shop_visible = Mock(return_value=False)
            task._ui_page_appear_in_frame = Mock(return_value=False)
            feed_frames(task, Clock(), [], default_kind="hud", default_delay=0.2)

            if ui_disabled:
                with self.assertRaises(TaskDisabledException):
                    shop.buy(limits)
                task.ui_ensure.assert_called_once_with(page_main)
                shop._open_shop.assert_not_called()
                self.assertEqual(mock_of(task, "info_set").call_count, 0)
                continue
            if enough_stock:
                self.assertIsNone(shop.buy(limits))
                task.ui_ensure.assert_not_called()
                shop._open_shop.assert_not_called()
                self.assertEqual(mock_of(task, "info_set").call_count, 0)
                continue

            if failure in ("open", "prepare", "add", "checkout"):
                with self.assertRaises(WaitFailedException):
                    shop.buy(limits)
            else:
                self.assertIsNone(shop.buy(limits))
            task.ui_ensure.assert_called_once_with(page_main)
            info_calls = mock_of(task, "info_set").call_args_list
            self.assertFalse(any(record.args and record.args[0] == "已购买种子" for record in info_calls))
            expected_skip = [name for name in requested if name not in stock_names]
            if failure in ("open", "prepare", "add"):
                self.assertEqual(len(info_calls), 0)
                self.assertEqual(calls["checkout"], [])
            elif failure == "checkout":
                self.assertEqual(len(calls["checkout"]), 1)
                if expected_skip:
                    self.assertEqual(len(info_calls), 1)
                    self.assertEqual(info_calls[0].args[0], "未找到可购买的种子")
                    self.assertTrue(all(name in info_calls[0].args[1] for name in expected_skip))
                else:
                    self.assertEqual(len(info_calls), 0)
            else:
                self.assertEqual([name for _slot, name in calls["add"]], stock_names)
                if stock_names:
                    self.assertEqual(len(calls["checkout"]), 1)
                    self.assertEqual(list(calls["checkout"][0].values()), [(name, "mark") for name in stock_names])
                else:
                    self.assertEqual(calls["checkout"], [])
                if expected_skip:
                    self.assertEqual(len(info_calls), 1)
                    self.assertEqual(info_calls[0].args[0], "未找到可购买的种子")
                    self.assertTrue(all(name in info_calls[0].args[1] for name in expected_skip))
                else:
                    self.assertEqual(len(info_calls), 0)

    def test_benchmark_legacy_vs_fixed_walk_hold_under_random_latency(self):
        result = benchmark_walk_hold(seed=20261226, groups=240)
        self.assertEqual(result["groups"], 240)
        legacy, fixed = result["legacy"], result["fixed"]
        self.assertGreater(legacy["complete_groups"], 0)
        self.assertGreater(fixed["complete_groups"], 0)
        self.assertGreater(legacy["under_hold_groups"], 0)
        self.assertEqual(fixed["under_hold_groups"], 0)
        self.assertGreaterEqual(fixed["min_held"] + 1e-9, SeedShop.WALK_SECONDS)
        self.assertLessEqual(fixed["max_held"], SeedShop.WALK_SECONDS + MAX_FRAME_DELAY + 1e-6)

    def test_incident_apflt_14d10a7fc3a9_missing_icon_fail_closed_regression(self):
        # 两次任务运行（日常步骤原样重试一次）x 每轮 3 次进店尝试，全部走完仍无交互图标。
        attempts_total = 0
        for _run in range(2):
            task, shop = make_shop()
            shop._switch_home = Mock(side_effect=[True, False, True, False, True])
            shop._walk_to_shop = Mock()
            shop._interact = Mock(return_value=False)
            with self.assertRaises(WaitFailedException) as caught:
                shop._open_shop()
            self.assertEqual(str(caught.exception), MISSING_ICON)
            self.assertEqual(shop._walk_to_shop.call_count, shop.SHOP_ATTEMPTS)
            self.assertEqual(shop._interact.call_count, shop.SHOP_ATTEMPTS)
            self.assertEqual(
                [record.kwargs.get("entering_only", False) for record in shop._switch_home.call_args_list],
                [False, False, True, False, True],
            )
            warnings = [record.args[0] for record in mock_of(task, "logger").warning.call_args_list]
            self.assertTrue(any("第 2 次前往小铺" in message for message in warnings))
            self.assertTrue(any("第 3 次前往小铺" in message for message in warnings))
            self.assertTrue(any("3 次前往小铺均未找到交互图标，停止购买" in message for message in warnings))
            attempts_total += shop._interact.call_count
            mock_of(task, "click").assert_not_called()
            mock_of(task, "send_key").assert_not_called()
            mock_of(task, "info_set").assert_not_called()
            mock_of(task, "sleep").assert_not_called()
        self.assertEqual(attempts_total, 2 * 3)

        # 任务失败必须原样传播，不能把种子店步骤标记为成功或吞掉异常。
        task, shop = make_shop()
        limits = {"金麦种子": 1, "新月薯种子": 1, "丰盈玉米种子": 1}
        shop._stock = Mock(return_value={kind.value: 0 for kind in SHOP_SEEDS.values()})
        shop._open_shop = Mock(side_effect=WaitFailedException(MISSING_ICON))
        shop._prepare_batch = Mock()
        shop._checkout = Mock()
        with self.assertRaises(WaitFailedException) as caught:
            shop.buy(limits)
        self.assertEqual(str(caught.exception), MISSING_ICON)
        shop._open_shop.assert_called_once_with()
        shop._prepare_batch.assert_not_called()
        shop._checkout.assert_not_called()
        mock_of(task, "info_set").assert_not_called()
        mock_of(task, "click").assert_not_called()
        mock_of(task, "send_key").assert_not_called()


if __name__ == "__main__":
    unittest.main()
