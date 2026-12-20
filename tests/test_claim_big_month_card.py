import unittest
from unittest.mock import Mock, call

from src.data.feature_list import FeatureList as F
from src.tasks.onetime.claim_daily_task import ClaimDailyTask


class TestClaimBigMonthCard(unittest.TestCase):
    def test_retry_weekly_limit_confirmation(self):
        task = object.__new__(ClaimDailyTask)
        task.ui_ensure = Mock(return_value=True)
        task.loop = Mock(side_effect=[["limit", "limit", "done"], ["reward"]])
        task.is_loading_screen = task.handle_claim_popup = Mock(return_value=False)
        task.box_of_screen = Mock()
        task.click = Mock()
        task.sleep = Mock()
        task.active_time = Mock(return_value=0)

        def find_one(feature, *, frame, **kwargs):
            if feature in (F.big_month_card_task_check, F.big_month_card_reward_check):
                return True
            if feature == F.confirm_button_2 and frame == "limit":
                return "confirm"
            return None

        task.find_one = Mock(side_effect=find_one)
        task.claim_big_month_card()
        self.assertEqual(task.click.call_args_list, [call("confirm"), call("confirm")])
