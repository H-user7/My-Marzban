"""Run with: python -m unittest discover -s tests -p test_webhook_notifications.py -v

Load the real sender without app startup, database access, scheduler threads or HTTP calls.
"""

from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from requests.exceptions import Timeout


ROOT = Path(__file__).resolve().parents[1]


class BoundedQueue(deque):
    """Fail immediately if a run revisits requeued entries instead of hanging the test."""
    pops = 0
    allowed = 0

    def popleft(self):
        self.pops += 1
        if self.pops > self.allowed:
            raise AssertionError("Sender revisited deferred entries in the same run")
        return super().popleft()


class WebhookNotificationTests(unittest.TestCase):
    def setUp(self):
        self.queue = BoundedQueue()
        self.logger = Mock()
        self.scheduler = Mock()
        self.session = Mock()
        self.session.post.return_value = SimpleNamespace(status_code=200)
        self.clock = SimpleNamespace(now=datetime(2026, 1, 1))
        clock = self.clock

        class Clock:
            @staticmethod
            def utcnow():
                return clock.now

        modules = {
            "fastapi.encoders": SimpleNamespace(jsonable_encoder=vars),
            "app": SimpleNamespace(app=Mock(), logger=self.logger, scheduler=self.scheduler),
            "app.db": SimpleNamespace(GetDB=Mock()),
            "app.db.models": SimpleNamespace(NotificationReminder=Mock()),
            "app.utils.notification": SimpleNamespace(queue=self.queue),
            "config": SimpleNamespace(
                JOB_SEND_NOTIFICATIONS_INTERVAL=30,
                NUMBER_OF_RECURRENT_NOTIFICATIONS=3,
                RECURRENT_NOTIFICATIONS_TIMEOUT=180,
                WEBHOOK_ADDRESS=["https://receiver.invalid/webhook"],
                WEBHOOK_SECRET="test-only-secret",
            ),
        }
        with patch.dict(sys.modules, modules), patch("requests.Session", return_value=self.session):
            namespace = runpy.run_path(str(ROOT / "app/jobs/send_notifications.py"))
        self.sender = namespace["send_notifications"].__globals__
        self.sender["dt"] = Clock

    def notification(self, delay=0):
        return SimpleNamespace(tries=0, send_at=(self.clock.now + timedelta(seconds=delay)).timestamp())

    def run_sender(self):
        self.queue.pops = 0
        self.queue.allowed = len(self.queue)
        self.sender["send_notifications"]()

    def test_empty_or_deferred_queue_does_not_send_or_spin(self):
        self.run_sender()
        future = self.notification(delay=180)
        self.queue.append(future)
        self.run_sender()
        self.assertEqual(list(self.queue), [future])
        self.assertEqual(future.tries, 0)
        self.assertEqual(self.queue.pops, 1)
        self.session.post.assert_not_called()

    def test_due_notification_is_sent_past_a_deferred_one(self):
        future, due = self.notification(delay=180), self.notification()
        self.queue.extend([future, due])
        self.run_sender()
        self.assertEqual(list(self.queue), [future])
        self.assertEqual(self.queue.pops, 2)
        self.assertEqual(self.session.post.call_args.kwargs["json"], [vars(due)])

    def test_failed_delivery_has_three_total_attempts_and_waits_between_them(self):
        self.session.post.return_value.status_code = 503
        notice = self.notification()
        self.queue.append(notice)
        for attempt in range(1, 4):
            self.run_sender()
            self.assertEqual(self.session.post.call_count, attempt)
            self.assertEqual(notice.tries, attempt)
            if attempt < 3:
                self.assertEqual(notice.send_at, (self.clock.now + timedelta(seconds=180)).timestamp())
                self.run_sender()
                self.assertEqual(self.session.post.call_count, attempt)
                self.clock.now += timedelta(seconds=180)
        self.assertFalse(self.queue)
        self.run_sender()
        self.assertEqual(self.session.post.call_count, 3)
        self.logger.warning.assert_called_once()

    def test_attempt_setting_cannot_allow_more_than_three_or_disable_the_initial_attempt(self):
        for configured, expected in [(99, 3), (2, 2), (0, 1), (-1, 1)]:
            with self.subTest(configured=configured):
                self.sender["NUMBER_OF_RECURRENT_NOTIFICATIONS"] = configured
                self.session.post.reset_mock()
                self.session.post.return_value.status_code = 500
                self.queue.append(self.notification())
                for _ in range(expected + 1):
                    self.run_sender()
                    self.clock.now += timedelta(seconds=180)
                self.assertFalse(self.queue)
                self.assertEqual(self.session.post.call_count, expected)

    def test_request_keeps_payload_and_secret_but_has_timeouts_and_no_redirects(self):
        self.queue.append(self.notification())
        self.run_sender()
        self.session.post.assert_called_once_with(
            "https://receiver.invalid/webhook",
            json=[{"tries": 0, "send_at": self.clock.now.timestamp()}],
            headers={"x-webhook-secret": "test-only-secret"},
            timeout=(3, 10),
            allow_redirects=False,
        )
        self.assertFalse(self.queue)

    def test_timeout_is_retryable_and_stops_after_the_same_attempt_limit(self):
        self.session.post.side_effect = Timeout("receiver unavailable")
        self.queue.append(self.notification())
        for _ in range(4):
            self.run_sender()
            self.clock.now += timedelta(seconds=180)
        self.assertEqual(self.session.post.call_count, 3)
        self.assertFalse(self.queue)
        self.assertEqual(self.logger.error.call_count, 3)

    def test_redirect_response_is_not_treated_as_success(self):
        self.session.post.return_value.status_code = 302
        notice = self.notification()
        self.queue.append(notice)
        self.run_sender()
        self.assertEqual(list(self.queue), [notice])
        self.assertEqual(notice.tries, 1)

    def test_new_notifications_wait_until_the_next_run(self):
        first, second = self.notification(), self.notification()
        self.queue.append(first)

        def receive(*args, **kwargs):
            self.queue.append(second)
            return SimpleNamespace(status_code=200)

        self.session.post.side_effect = receive
        self.run_sender()
        self.assertEqual(list(self.queue), [second])
        self.assertEqual(self.session.post.call_count, 1)

    def test_existing_multi_receiver_success_behavior_is_preserved(self):
        self.sender["WEBHOOK_ADDRESS"] = ["https://first.invalid", "https://second.invalid"]
        self.session.post.side_effect = [SimpleNamespace(status_code=500), SimpleNamespace(status_code=204)]
        self.queue.append(self.notification())
        self.run_sender()
        self.assertFalse(self.queue)
        self.assertEqual(self.session.post.call_count, 2)

    def test_sender_job_cannot_overlap_itself(self):
        job = self.scheduler.add_job.call_args_list[0]
        self.assertIs(job.args[0], self.sender["send_notifications"])
        self.assertEqual(job.kwargs["max_instances"], 1)


if __name__ == "__main__":
    unittest.main()
