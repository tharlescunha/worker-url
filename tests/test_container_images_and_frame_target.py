"""Quadro por container e imagens prontas (aba Containers do painel)."""

from __future__ import annotations

import json
import logging
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import container_frames as cf  # noqa: E402
from app.runtime import container_images as ci  # noqa: E402
from app.runtime.container_reporter import ContainerReporter  # noqa: E402


def _engine(outputs: dict):
    """Falso container_build._engine_run: responde pelo primeiro argumento do engine."""

    calls = []

    def run(args, timeout=120, check=False):
        calls.append(list(args))
        code, out = outputs.get(args[0], (0, ""))
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    run.calls = calls
    return run


IMAGES_JSON = json.dumps(
    [
        {"Names": ["localhost/orka-bot-73:aaa"], "Size": 120 * 1024 * 1024, "Created": 1765500000,
         "Labels": {"orkaflow.bot": "73", "orkaflow.commit": "9944209ce7f7abcdef"}},
        {"Names": ["localhost/orka-bot-5:bbb"], "Size": 50 * 1024 * 1024, "Created": 1765400000,
         "Labels": {"orkaflow.bot": "5"}},
        {"Names": [], "Size": 1, "Created": 1, "Labels": {"orkaflow.bot": "9"}},  # sem tag: ignorada
    ]
)


class FrameTargetTests(unittest.TestCase):
    def _reporter(self, name):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        Image.new("RGB", (400, 300), (10, 200, 30)).save(Path(tmp.name) / "screen.png", format="PNG")
        api = mock.Mock()
        return api, cf.FrameReporter(api, Path(tmp.name), logging.getLogger("t"), container_name=name)

    def test_frame_goes_to_the_container_not_to_the_machine(self):
        api, reporter = self._reporter("orka-1-10")
        self.assertTrue(reporter.send_if_changed())
        api.send_container_frame.assert_called_once()
        self.assertEqual(api.send_container_frame.call_args.kwargs["name"], "orka-1-10")
        api.send_screenshot.assert_not_called()

    def test_without_a_name_it_keeps_the_old_machine_screenshot(self):
        api, reporter = self._reporter(None)
        self.assertTrue(reporter.send_if_changed())
        api.send_screenshot.assert_called_once()
        api.send_container_frame.assert_not_called()

    def test_unchanged_frame_is_not_sent_twice(self):
        api, reporter = self._reporter("c")
        reporter.send_if_changed()
        self.assertFalse(reporter.send_if_changed())
        self.assertEqual(api.send_container_frame.call_count, 1)


class ListImagesTests(unittest.TestCase):
    def test_lists_robot_images_with_size_bot_commit_and_in_use(self):
        fake = _engine({"images": (0, IMAGES_JSON), "ps": (0, "localhost/orka-bot-73:aaa\n")})
        with mock.patch.object(ci.container_build, "_engine_run", fake):
            items = {i["tag"]: i for i in ci.list_images()}
        self.assertEqual(set(items), {"localhost/orka-bot-73:aaa", "localhost/orka-bot-5:bbb"})
        a = items["localhost/orka-bot-73:aaa"]
        self.assertEqual((a["bot_id"], a["size_mb"], a["in_use"]), (73, 120.0, True))
        self.assertEqual(a["commit_hash"], "9944209ce7f7abcdef")
        self.assertFalse(items["localhost/orka-bot-5:bbb"]["in_use"])

    def test_engine_failure_or_garbage_gives_empty_list(self):
        with mock.patch.object(ci.container_build, "_engine_run", _engine({"images": (1, "")})):
            self.assertEqual(ci.list_images(), [])
        with mock.patch.object(ci.container_build, "_engine_run", _engine({"images": (0, "nao e json")})):
            self.assertEqual(ci.list_images(), [])

    def test_last_use_is_remembered_in_memory(self):
        ci.note_used("localhost/orka-bot-5:bbb")
        fake = _engine({"images": (0, IMAGES_JSON), "ps": (0, "")})
        with mock.patch.object(ci.container_build, "_engine_run", fake):
            items = {i["tag"]: i for i in ci.list_images()}
        self.assertIn("last_used_at", items["localhost/orka-bot-5:bbb"])
        self.assertNotIn("last_used_at", items["localhost/orka-bot-73:aaa"])


class RemoveRequestedTests(unittest.TestCase):
    def test_removes_only_known_images_not_in_use(self):
        fake = _engine({"rmi": (0, "")})
        known = [{"tag": "free:1", "in_use": False}, {"tag": "busy:1", "in_use": True}]
        with mock.patch.object(ci.container_build, "_engine_run", fake):
            removed = ci.remove_requested(["free:1", "busy:1", "docker.io/library/python:3.12-slim"], known=known)
        self.assertEqual(removed, ["free:1"])
        self.assertEqual([c for c in fake.calls if c[0] == "rmi"], [["rmi", "free:1"]])


class ReporterImagesTests(unittest.TestCase):
    def _reporter(self, api):
        return ContainerReporter(api, logging.getLogger("t"))

    def test_reports_images_and_removes_what_the_panel_asked(self):
        api = mock.Mock()
        api.report_container_images.return_value = {"updated": 1, "remove": ["free:1"]}
        images = [{"tag": "free:1", "in_use": False}]
        with mock.patch.object(ci, "list_images", return_value=images), \
                mock.patch.object(ci, "remove_requested", return_value=["free:1"]) as removed:
            self.assertTrue(self._reporter(api).report_images_once())
        removed.assert_called_once_with(["free:1"], known=images)
        self.assertEqual(api.report_container_images.call_count, 2)  # informa, apaga, informa de novo

    def test_server_without_robot_images_says_nothing(self):
        api = mock.Mock()
        with mock.patch.object(ci, "list_images", return_value=[]):
            self.assertTrue(self._reporter(api).report_images_once())
        api.report_container_images.assert_not_called()

    def test_network_failure_never_raises(self):
        api = mock.Mock()
        api.report_container_images.side_effect = RuntimeError("rede")
        with mock.patch.object(ci, "list_images", return_value=[{"tag": "a:1"}]):
            self.assertFalse(self._reporter(api).report_images_once())


if __name__ == "__main__":
    unittest.main()
