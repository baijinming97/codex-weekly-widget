from pathlib import Path
import queue
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rate_limits import WeeklyQuota
from tray import AUTO_REFRESH_SECONDS, QUICK_RETRY_SECONDS, TrayApp


class AutoRefreshTests(unittest.TestCase):
    def setUp(self):
        self.app = TrayApp.__new__(TrayApp)
        self.app.closed = False
        self.app.busy = False
        self.app.quota = None
        self.app.client = None
        self.app._auto_refresh_enabled = True
        self.app._next_refresh_at = 60.0
        self.app._quick_retry_used = False
        self.app._quick_retry_pending = False
        self.app.results = queue.Queue()
        self.app.events = queue.Queue()
        self.app._refresh_pending = False
        self.app.root = MagicMock()
        self.app._sync_icon = MagicMock()
        self.client_patch = patch("tray.AppServerClient")
        self.clients = self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.thread_patch = patch("tray.threading.Thread")
        self.threads = self.thread_patch.start()
        self.addCleanup(self.thread_patch.stop)

    def poll_at(self, monotonic, *, wall=100.0):
        with patch("tray.time.monotonic", return_value=monotonic), patch("tray.time.time", return_value=wall):
            self.app._poll()

    def test_startup_due_reads_without_menu_action(self):
        self.app._next_refresh_at = 10.0
        self.poll_at(10.0)
        self.clients.assert_called_once()
        self.assertTrue(self.app.busy)

    def test_interval_ignores_wall_clock_changes(self):
        self.poll_at(59.9, wall=9_000_000_000.0)
        self.clients.assert_not_called()
        self.app.root.after.assert_called_once()

    def test_long_overdue_reads_once_without_catching_up(self):
        self.poll_at(10000.0)
        self.poll_at(10000.0)
        self.clients.assert_called_once()
        self.threads.return_value.start.assert_called_once()
        self.assertEqual(self.app._next_refresh_at, 10000.0 + AUTO_REFRESH_SECONDS)

    def test_busy_reader_prevents_duplicate_requests(self):
        self.app.busy = True
        self.poll_at(1000.0)
        self.clients.assert_not_called()
        self.assertEqual(self.app._next_refresh_at, 60.0)

    def test_manual_refresh_restarts_one_minute_interval(self):
        with patch("tray.time.monotonic", return_value=200.0):
            self.app.refresh()
        self.assertEqual(self.app._next_refresh_at, 260.0)
        with patch("tray.time.time", return_value=100.0):
            self.app._apply_result(WeeklyQuota(50, 50, 500, "primary", 100))
        self.poll_at(259.9)
        self.clients.assert_called_once()

    def test_failure_retries_once_after_ten_seconds_then_returns_to_minute(self):
        self.app.busy = True
        with patch("tray.time.monotonic", return_value=100.0):
            self.app._apply_result("暂不可用")
        self.assertIsNone(self.app.quota)
        self.assertEqual(self.app._next_refresh_at, 100.0 + QUICK_RETRY_SECONDS)
        self.poll_at(109.9)
        self.clients.assert_not_called()
        self.poll_at(110.0)
        self.poll_at(110.0)
        self.clients.assert_called_once()
        with patch("tray.time.monotonic", return_value=112.0):
            self.app._apply_result("暂不可用")
        self.assertIsNone(self.app.quota)
        self.assertEqual(self.app._next_refresh_at, 170.0)
        self.poll_at(169.9)
        self.clients.assert_called_once()
        self.poll_at(170.0)
        self.assertEqual(self.clients.call_count, 2)
        with patch("tray.time.monotonic", return_value=172.0):
            self.app._apply_result("暂不可用")
        self.assertEqual(self.app._next_refresh_at, 182.0)

    def test_refresh_keeps_real_unexpired_quota_and_labels_it_as_previous(self):
        quota = WeeklyQuota(52, 48, 500, "primary", 90)
        self.app.quota = quota
        with patch("tray.time.time", return_value=100.0):
            self.app.refresh()
            tip = self.app.tooltip()
        self.assertIs(self.app.quota, quota)
        self.assertTrue(self.app.busy)
        self.assertIn("52%", tip)
        self.assertIn("正在刷新", tip)
        self.assertIn("上次成功读数", tip)

    def test_failed_refresh_clears_last_success_immediately(self):
        self.app.quota = WeeklyQuota(52, 48, 500, "primary", 90)
        with patch("tray.time.time", return_value=100.0):
            self.app.refresh()
            self.app._apply_result("额度读取失败，请稍后刷新")
        self.assertIsNone(self.app.quota)
        self.assertIn("暂不可用", self.app.tooltip())
        self.assertIn("10秒后", self.app.tooltip())

    def test_expired_quota_is_not_kept_when_refresh_starts(self):
        self.app.quota = WeeklyQuota(52, 48, 100, "primary", 90)
        with patch("tray.time.time", return_value=100.0):
            self.app.refresh()
        self.assertIsNone(self.app.quota)

    def test_expiry_during_refresh_preserves_client_and_prevents_second_reader(self):
        self.app.quota = WeeklyQuota(52, 48, 100, "primary", 90)
        with patch("tray.time.time", return_value=99.0):
            self.app.refresh()
        client = self.app.client
        self.poll_at(1000.0, wall=100.0)
        self.assertIsNone(self.app.quota)
        self.assertTrue(self.app.busy)
        self.assertIs(self.app.client, client)
        self.clients.assert_called_once()

    def test_disabled_auto_does_not_schedule_quick_retry(self):
        self.app._auto_refresh_enabled = False
        self.app._next_refresh_at = None
        self.app._apply_result("暂不可用")
        self.assertFalse(self.app._quick_retry_pending)
        self.assertIsNone(self.app._next_refresh_at)

    def test_success_clears_pending_retry(self):
        self.app._quick_retry_used = self.app._quick_retry_pending = True
        with patch("tray.time.time", return_value=100.0):
            self.app._apply_result(WeeklyQuota(52, 48, 500, "primary", 100))
        self.assertFalse(self.app._quick_retry_used)
        self.assertFalse(self.app._quick_retry_pending)

    def test_click_event_refreshes_once_and_restarts_interval(self):
        self.app._popup = MagicMock()
        self.app._refresh_pending = True
        self.app.events.put("refresh")
        self.poll_at(200.0)
        self.clients.assert_called_once()
        self.app._popup.assert_not_called()
        self.assertFalse(self.app._refresh_pending)
        self.assertTrue(self.app.busy)
        self.assertEqual(self.app._next_refresh_at, 260.0)

    def test_disabled_auto_keeps_manual_refresh_available(self):
        self.app._auto_refresh_enabled = False
        self.app._next_refresh_at = None
        self.poll_at(10000.0)
        self.clients.assert_not_called()
        self.app.refresh()
        self.clients.assert_called_once()
        self.assertIsNone(self.app._next_refresh_at)

    def test_weekly_reset_clears_old_value_and_reads_immediately(self):
        self.app.quota = WeeklyQuota(50.0, 50.0, 200, "primary", 190.0)
        self.poll_at(10.0, wall=200.0)
        self.clients.assert_called_once()
        self.assertIsNone(self.app.quota)
        self.assertTrue(self.app.busy)

    def test_reset_without_auto_only_clears_old_value(self):
        self.app._auto_refresh_enabled = False
        self.app.quota = WeeklyQuota(50.0, 50.0, 200, "primary", 190.0)
        self.poll_at(10.0, wall=200.0)
        self.clients.assert_not_called()
        self.assertIsNone(self.app.quota)

    def test_close_cancels_request_and_stops_polling(self):
        self.app.client = client = MagicMock()
        self.app._after_id = "poll-id"
        self.app.shell = MagicMock()
        self.app.user = MagicMock()
        self.app.hwnd = 0
        self.app.module = 0
        self.app.icon = None
        self.app.close()
        self.poll_at(10000.0)
        client.cancel.assert_called_once()
        self.app.root.after_cancel.assert_called_once_with("poll-id")
        self.app.root.destroy.assert_called_once()
        self.app.root.after.assert_not_called()
        self.clients.assert_not_called()


if __name__ == "__main__":
    unittest.main()
