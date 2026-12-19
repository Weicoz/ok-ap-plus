import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np

from src.route.shiny_alert import ShinyAlert
from src.route.task import BaseRouteTask


class ShinyHistoryTest(unittest.TestCase):
    def test_stores_notification_and_keeps_unrelated_files(self):
        with tempfile.TemporaryDirectory() as folder, patch("src.route.shiny_alert.HISTORY", Path(folder)):
            other = Path(folder) / "shiny-manual.png"
            other.write_bytes(b"keep")
            for index in range(14):
                masked = np.full((16, 24, 3), index, np.uint8)
                alert = ShinyAlert("found", masked + 1, notification_frame=masked)
                alert.save_notification()
                alert.save_notification()
                saved = alert.saved_path
                assert saved is not None
                np.testing.assert_array_equal(cv2.imdecode(np.frombuffer(saved.read_bytes(), np.uint8), 1), masked)
            self.assertEqual(len(list(Path(folder).glob("*.png"))), 13)
            self.assertEqual(other.read_bytes(), b"keep")

    def test_disk_error_after_pause_does_not_swallow_notification(self):
        task = Mock()
        alert = ShinyAlert("found", None, notification_frame=object())

        def fail():
            task.executor.pause.assert_called_once()
            raise OSError("disk full")

        with (
            patch.object(alert, "save_notification", side_effect=fail),
            self.assertRaises(ShinyAlert) as raised,
            BaseRouteTask._watch_frames(task, object(), None),
        ):
            raise alert
        self.assertIs(raised.exception, alert)
        task.log_info.assert_called_once_with("found", notify=True, images=alert.notification_frame)
        self.assertIsNone(task.scheduler)
