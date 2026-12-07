"""M1: Job Object derruba o robô e os netos órfãos; robôs órfãos de uma execução anterior são limpos na partida."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import robot_guard

LOGGER = logging.getLogger("test-robot-guard")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# O "robô": espera o sinal, abre um neto que dorme e morre (o neto fica órfão); o pai escreve o PID do neto.
PARENT_SCRIPT = r"""
import subprocess, sys, time, pathlib
go, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
while not go.exists():
    time.sleep(0.05)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
out.write_text(str(child.pid))
"""


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).is_running() and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_until(condition, seconds=10.0):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.1)
    return False


@unittest.skipUnless(sys.platform == "win32", "Job Object é do Windows")
class JobObjectTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.pids: list[int] = []
        self.addCleanup(self._kill_leftovers)

    def _kill_leftovers(self):
        for pid in self.pids:
            try:
                psutil.Process(pid).kill()
            except Exception:
                pass

    def _start_robot(self):
        go, out = self.tmp / "go", self.tmp / "grandchild.pid"
        process = subprocess.Popen([sys.executable, "-c", PARENT_SCRIPT, str(go), str(out)], creationflags=NO_WINDOW)
        self.pids.append(process.pid)
        return process, go, out

    def test_terminate_job_kills_the_orphaned_grandchild_that_taskkill_would_miss(self):
        process, go, out = self._start_robot()
        robot_guard.register_robot(process)
        go.touch()
        self.assertTrue(_wait_until(out.exists), "o robô não abriu o neto")
        grandchild = int(out.read_text())
        self.pids.append(grandchild)
        process.wait(timeout=10)  # o pai morreu: o neto está órfão
        self.assertTrue(_alive(grandchild))

        # taskkill /T pelo PID do pai não acha mais o neto (a árvore se perdeu)...
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False)
        self.assertTrue(_alive(grandchild))

        # ...mas o Job Object ainda acha.
        self.assertTrue(robot_guard.terminate_robot_job(process.pid))
        self.assertTrue(_wait_until(lambda: not _alive(grandchild)), "o neto órfão continuou vivo")
        robot_guard.release_robot(process.pid)

    def test_release_does_not_kill_anything(self):
        process, go, out = self._start_robot()
        robot_guard.register_robot(process)
        go.touch()
        self.assertTrue(_wait_until(out.exists))
        grandchild = int(out.read_text())
        self.pids.append(grandchild)
        robot_guard.release_robot(process.pid)  # task acabou normalmente: só solta o job
        self.assertTrue(_alive(grandchild))
        self.assertFalse(robot_guard.terminate_robot_job(process.pid))  # job já solto: nada a derrubar

    def test_unknown_pid_is_harmless(self):
        self.assertFalse(robot_guard.terminate_robot_job(99999999))
        robot_guard.release_robot(99999999)


class OrphanCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "robots.json"
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self._cleanup_procs)

    def _cleanup_procs(self):
        for p in self.procs:
            try:
                p.kill()
            except Exception:
                pass

    def _sleeper(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], creationflags=NO_WINDOW)
        self.procs.append(p)
        return p

    def test_kills_a_robot_that_is_still_alive_with_the_same_creation_time(self):
        p = self._sleeper()
        robot_guard._remember_pid(p.pid, self.path)
        killed = robot_guard.kill_orphan_robots(LOGGER, self.path)
        self.assertEqual(killed, [p.pid])
        self.assertTrue(_wait_until(lambda: p.poll() is not None))
        self.assertEqual(json.loads(self.path.read_text()), {})

    def test_leaves_alone_a_reused_pid_with_another_creation_time(self):
        p = self._sleeper()
        robot_guard._write_robots({str(p.pid): psutil.Process(p.pid).create_time() - 3600}, self.path)
        self.assertEqual(robot_guard.kill_orphan_robots(LOGGER, self.path), [])
        self.assertIsNone(p.poll())  # continua vivo

    def test_missing_corrupt_or_dead_entries_never_raise(self):
        self.assertEqual(robot_guard.kill_orphan_robots(LOGGER, self.path), [])  # sem arquivo
        self.path.write_text("{ isso não é json", encoding="utf-8")
        self.assertEqual(robot_guard.kill_orphan_robots(LOGGER, self.path), [])  # arquivo quebrado
        robot_guard._write_robots({"99999999": 1.0}, self.path)
        self.assertEqual(robot_guard.kill_orphan_robots(LOGGER, self.path), [])  # processo que não existe mais


if __name__ == "__main__":
    unittest.main()
