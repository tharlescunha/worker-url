"""M4: parada graciosa. O worker cria o arquivo-sinal e dá uma carência ao robô Maestro antes de matar."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "maestro"))

from app.runtime import task_executor as te

LOGGER = logging.getLogger("test-graceful")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

POLITE = r"""
import pathlib, sys, time
stop = pathlib.Path(sys.argv[1])
while not stop.exists():
    time.sleep(0.05)
sys.exit(0)
"""
DEAF = "import time; time.sleep(120)"


class GracefulStopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.stop = Path(self._tmp.name) / "task_1.stop"
        self.procs = []
        self.addCleanup(lambda: [p.kill() for p in self.procs if p.poll() is None])

    def _start(self, code, *args):
        p = subprocess.Popen([sys.executable, "-c", code, *args], creationflags=NO_WINDOW)
        self.procs.append(p)
        return p

    def test_robot_that_reads_the_signal_exits_by_itself(self):
        p = self._start(POLITE, str(self.stop))
        self.assertTrue(te._request_graceful_stop(p, self.stop, LOGGER, 1, 10))
        self.assertEqual(p.poll(), 0)

    def test_robot_that_ignores_the_signal_is_left_for_the_kill_after_the_grace_period(self):
        p = self._start(DEAF)
        started = time.time()
        self.assertFalse(te._request_graceful_stop(p, self.stop, LOGGER, 1, 1))
        self.assertGreaterEqual(time.time() - started, 0.9)
        self.assertIsNone(p.poll())

    def test_no_stop_file_does_nothing(self):
        p = self._start(DEAF)
        self.assertFalse(te._request_graceful_stop(p, None, LOGGER, 1, 5))

    def test_clear_stop_file_is_safe(self):
        te._clear_stop_file(None)
        self.stop.write_text("x")
        te._clear_stop_file(self.stop)
        self.assertFalse(self.stop.exists())
        te._clear_stop_file(self.stop)


class RemoteStopFlowTests(unittest.TestCase):
    def _api(self, status, stop=True):
        api = mock.Mock()
        api.check_task_status.return_value = {"status": status, "stop_requested": stop}
        return api

    def _run(self, status, graceful, stop_file):
        process = mock.Mock(pid=4242)
        with mock.patch.object(te, "_request_graceful_stop") as grace, mock.patch.object(te, "_kill_process_tree") as kill:
            with self.assertRaises(te.TaskStopRequested):
                te._raise_if_remote_stop_requested(
                    process=process, api=self._api(status), task_id=1, logger=LOGGER, stop_file=stop_file, graceful=graceful
                )
        return grace, kill

    def test_maestro_robot_gets_the_grace_period_then_is_killed(self):
        grace, kill = self._run("stop_requested", True, Path("x.stop"))
        grace.assert_called_once()
        kill.assert_called_once_with(4242)

    def test_old_robot_without_maestro_is_killed_at_once(self):
        grace, kill = self._run("stop_requested", False, Path("x.stop"))
        grace.assert_not_called()
        kill.assert_called_once()

    def test_forced_stop_never_waits(self):
        grace, kill = self._run("forced_stop", True, Path("x.stop"))
        grace.assert_not_called()
        kill.assert_called_once()


class MaestroSideTests(unittest.TestCase):
    def test_stop_requested_follows_the_signal_file(self):
        from maestro import Maestro

        with TemporaryDirectory() as d:
            stop = Path(d) / "s.stop"
            with mock.patch.dict(os.environ, {"ORKAFLOW_STOP_FILE": str(stop)}):
                m = Maestro()
                self.assertFalse(m.stop_requested)
                stop.write_text("stop")
                self.assertTrue(m.stop_requested)
                self.assertFalse(Maestro(producao=False).stop_requested)

    def test_without_the_variable_it_is_always_false(self):
        from maestro import Maestro

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ORKAFLOW_STOP_FILE", None)
            self.assertFalse(Maestro().stop_requested)


if __name__ == "__main__":
    unittest.main()
