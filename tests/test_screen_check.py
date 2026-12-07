"""M3: resolução e escala da tela antes de task foreground. Padrão só informa; bloquear só com opção ligada."""

from __future__ import annotations

import json
import logging
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import screen_check as sc
from app.runtime import task_executor as te

LOGGER = logging.getLogger("test-screen")
INFO = sc.ScreenInfo(1920, 1080, 100)
EXPECT = {"expected_width": 1920, "expected_height": 1080, "expected_scale_percent": 100, "block": False}


class FindProblemsTests(unittest.TestCase):
    def test_nothing_configured_never_complains(self):
        self.assertEqual(sc.find_problems(dict(sc.DEFAULT_CONFIG), INFO), [])

    def test_matching_screen_is_fine(self):
        self.assertEqual(sc.find_problems(EXPECT, INFO), [])

    def test_resolution_and_scale_mismatch_are_reported_in_plain_text(self):
        problems = sc.find_problems(EXPECT, sc.ScreenInfo(1366, 768, 125))
        self.assertEqual(len(problems), 2)
        self.assertIn("1366x768", problems[0])
        self.assertIn("125%", problems[1])

    def test_unmeasurable_screen_or_scale_never_accuses(self):
        self.assertEqual(sc.find_problems(EXPECT, None), [])
        self.assertEqual(sc.find_problems(EXPECT, sc.ScreenInfo(1920, 1080, None)), [])


class ConfigTests(unittest.TestCase):
    def test_first_read_creates_the_file_with_nothing_required(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "screen_requirements.json"
            config = sc.load_config(path)
            self.assertTrue(path.exists())
            self.assertIsNone(config["expected_width"])
            self.assertFalse(config["block"])

    def test_garbage_values_fall_back_to_not_checking(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text(json.dumps({"expected_width": "abc", "expected_height": True, "block": "sim"}), encoding="utf-8")
            config = sc.load_config(path)
            self.assertIsNone(config["expected_width"])
            self.assertIsNone(config["expected_height"])
            self.assertFalse(config["block"])
            path.write_text("{ quebrado", encoding="utf-8")
            self.assertFalse(sc.load_config(path)["block"])


class ExecutorHookTests(unittest.TestCase):
    def setUp(self):
        self.api, self.events = mock.Mock(), mock.Mock()
        patcher = mock.patch.object(te, "_send_worker_task_log")
        self.log = patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, info, config, mode=te.EXECUTION_MODE_FOREGROUND):
        te._check_foreground_screen(
            execution_mode=mode, api=self.api, task_id=1, logger=LOGGER, events=self.events,
            info_reader=lambda: info, config=config,
        )

    def test_background_tasks_are_never_checked(self):
        self._run(sc.ScreenInfo(800, 600, 200), EXPECT, mode="background")
        self.log.assert_not_called()

    def test_ok_screen_just_informs(self):
        self._run(INFO, EXPECT)
        self.assertIn("1920x1080", self.log.call_args.args[3])
        self.events.report.assert_not_called()

    def test_mismatch_warns_and_reports_but_does_not_block_by_default(self):
        self._run(sc.ScreenInfo(1366, 768, 100), EXPECT)
        self.events.report.assert_called_once()
        self.assertEqual(self.events.report.call_args.kwargs["reason"], "screen_mismatch")

    def test_mismatch_with_block_fails_early(self):
        with self.assertRaises(RuntimeError) as ctx:
            self._run(sc.ScreenInfo(1366, 768, 100), {**EXPECT, "block": True})
        self.assertIn("1366x768", str(ctx.exception))

    def test_technical_failure_is_ignored(self):
        def boom():
            raise OSError("x")

        te._check_foreground_screen(
            execution_mode=te.EXECUTION_MODE_FOREGROUND, api=self.api, task_id=1, logger=LOGGER,
            events=self.events, info_reader=boom, config=EXPECT,
        )


class RealReadTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows")
    def test_real_read_never_raises(self):
        info = sc.read_screen_info()
        self.assertTrue(info is None or (info.width > 0 and info.height > 0))


if __name__ == "__main__":
    unittest.main()
