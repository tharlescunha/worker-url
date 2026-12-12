import logging
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import task_executor as te  # noqa: E402


class SlowApi:
    def __init__(self, delay: float, payload: dict) -> None:
        self.delay = delay
        self.payload = payload
        self.calls = 0

    def check_task_status(self, task_id):
        self.calls += 1
        time.sleep(self.delay)
        return self.payload


class StopStatusPollerTests(unittest.TestCase):
    def test_kick_does_not_wait_for_slow_api(self):
        api = SlowApi(0.6, {"status": "running", "stop_requested": True})
        poller = te._StopStatusPoller(api, 1, logging.getLogger("t"))
        started = time.time()
        poller.kick()
        self.assertLess(time.time() - started, 0.3)
        self.assertIsNone(poller.take())
        time.sleep(0.9)
        self.assertEqual(poller.take(), {"status": "running", "stop_requested": True})
        self.assertIsNone(poller.take())

    def test_does_not_stack_calls_while_one_is_running(self):
        api = SlowApi(0.4, {"status": "running"})
        poller = te._StopStatusPoller(api, 1, logging.getLogger("t"))
        for _ in range(5):
            poller.kick()
        time.sleep(0.7)
        self.assertEqual(api.calls, 1)

    def test_api_failure_is_logged_and_ignored(self):
        api = mock.Mock()
        api.check_task_status.side_effect = RuntimeError("rede")
        log = mock.Mock()
        poller = te._StopStatusPoller(api, 1, log)
        poller.kick()
        time.sleep(0.2)
        self.assertIsNone(poller.take())
        log.warning.assert_called()


if __name__ == "__main__":
    unittest.main()
