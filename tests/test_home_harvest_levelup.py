"""Unit tests for task.last_home_levelup_clicks tracking in claim_home."""

import unittest
from unittest.mock import Mock, patch

from ok import TaskDisabledException

from src.data.feature_list import FeatureList
from src.home.harvest import claim_home


def _make_task(frames, *, times, ui_goto_return=True, click_side_effect=None):
    task = Mock()
    task.safe_box = object()
    task.next_frame = Mock(return_value="home_init")
    task.ui_goto = Mock(return_value=ui_goto_return)
    task.is_loading_screen = Mock(return_value=False)
    task._handle_element_particle_cap_overlay = Mock(return_value=False)
    task.confirm_dialog_action = Mock(return_value=None)
    task.sleep = Mock()
    task.click = Mock(side_effect=click_side_effect)
    task.loop = Mock(return_value=iter(frames))

    time_iter = iter(times)
    task.active_time = Mock(side_effect=lambda: next(time_iter))

    def fake_find_one(feature, frame=None):
        if frame == "home" and feature == FeatureList.home_kibo_manage:
            return object()
        return None

    task.find_one = Mock(side_effect=fake_find_one)
    return task


class TestClaimHomeLevelupClicks(unittest.TestCase):
    def test_zero_levelup_clicks_sets_zero(self):
        task = _make_task(frames=["home", "home"], times=[0.0, 1.0])
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.home.harvest.BuildingNavigator.list_visible", return_value=False),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
        ):
            claim_home(task)

        self.assertEqual(task.last_home_levelup_clicks, 0)
        task.click.assert_not_called()

    def test_counts_n_levelup_clicks(self):
        frames = ["levelup", "levelup", "levelup", "home", "home"]
        task = _make_task(frames=frames, times=[0.0, 1.0])
        with (
            patch(
                "src.home.harvest.find_levelup_popup",
                side_effect=lambda _task, frame: object() if frame == "levelup" else None,
            ),
            patch("src.home.harvest.BuildingNavigator.list_visible", return_value=False),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
        ):
            claim_home(task)

        self.assertEqual(task.last_home_levelup_clicks, 3)
        self.assertEqual(task.click.call_count, 3)

    def test_resets_before_run_and_records_count_on_exception(self):
        # 1. 首次运行产生 3 次升级点击，留下旧值 3
        task = _make_task(frames=["levelup", "levelup", "levelup", "home", "home"], times=[0.0, 1.0])
        with (
            patch(
                "src.home.harvest.find_levelup_popup",
                side_effect=lambda _task, frame: object() if frame == "levelup" else None,
            ),
            patch("src.home.harvest.BuildingNavigator.list_visible", return_value=False),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
        ):
            claim_home(task)
        self.assertEqual(task.last_home_levelup_clicks, 3)

        # 2. 二次调用在导航阶段即抛 TaskDisabledException，应先清零不残留旧值 3
        task.ui_goto = Mock(return_value=False)
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.home.harvest.BuildingNavigator.list_visible", return_value=False),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
            self.assertRaises(TaskDisabledException),
        ):
            claim_home(task)
        self.assertEqual(task.last_home_levelup_clicks, 0)

        # 3. 三次调用发生 2 次升级点击后中途抛 RuntimeError，应保留中断前的真实计数 2
        click_calls = 0

        def fail_on_second_click(_box):
            nonlocal click_calls
            click_calls += 1
            if click_calls == 2:
                raise RuntimeError("boom")

        task.ui_goto = Mock(return_value=True)
        task.loop = Mock(return_value=iter(["levelup", "levelup", "home"]))
        task.click = Mock(side_effect=fail_on_second_click)
        with (
            patch(
                "src.home.harvest.find_levelup_popup",
                side_effect=lambda _task, frame: object() if frame == "levelup" else None,
            ),
            patch("src.home.harvest.BuildingNavigator.list_visible", return_value=False),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
            self.assertRaisesRegex(RuntimeError, "boom"),
        ):
            claim_home(task)
        self.assertEqual(task.last_home_levelup_clicks, 2)

        # 4. 四次调用 0 次升级点击正常完成，应覆盖为 0
        task.loop = Mock(return_value=iter(["home", "home"]))
        task.active_time = Mock(side_effect=[0.0, 1.0])
        task.click = Mock()
        with (
            patch("src.home.harvest.find_levelup_popup", return_value=None),
            patch("src.home.harvest.BuildingNavigator.list_visible", return_value=False),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
        ):
            claim_home(task)
        self.assertEqual(task.last_home_levelup_clicks, 0)

    def test_timeout_records_partial_levelup_clicks_and_reraises(self):
        def timeout_loop(_timeout):
            yield "levelup"
            yield "levelup"
            raise TimeoutError("Loop time out.")

        task = _make_task(frames=[], times=[])
        task.loop = Mock(side_effect=timeout_loop)
        task.last_home_levelup_clicks = 99
        with (
            patch(
                "src.home.harvest.find_levelup_popup",
                side_effect=lambda _task, frame: object() if frame == "levelup" else None,
            ),
            patch("src.home.harvest.BuildingNavigator.list_visible", return_value=False),
            patch("src.home.harvest.BuildingNavigator.detail_visible", return_value=False),
            self.assertRaises(TimeoutError),
        ):
            claim_home(task)

        self.assertEqual(task.last_home_levelup_clicks, 2)
        task.logger.warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
