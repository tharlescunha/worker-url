"""Camada de plataforma: o ramo Windows é o comportamento antigo; o ramo Linux é o novo."""

from __future__ import annotations

import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import osplatform  # noqa: E402


class VenvPythonTests(unittest.TestCase):
    def test_windows_uses_scripts_python_exe(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", True):
            self.assertEqual(osplatform.venv_python("C:/venvs/x"), Path("C:/venvs/x") / "Scripts" / "python.exe")

    def test_linux_uses_bin_python(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", False):
            self.assertEqual(osplatform.venv_python("/venvs/x"), Path("/venvs/x") / "bin" / "python")

    def test_accepts_path_and_str(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", True):
            self.assertEqual(osplatform.venv_python(Path("a")), osplatform.venv_python("a"))


class CreationFlagsTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "CREATE_NEW_CONSOLE só existe no Windows")
    def test_windows_opens_a_new_console(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", True):
            self.assertEqual(osplatform.robot_creationflags(), subprocess.CREATE_NEW_CONSOLE)

    def test_linux_has_no_flags(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", False):
            self.assertEqual(osplatform.robot_creationflags(), 0)


class KillProcessTreeTests(unittest.TestCase):
    def test_windows_runs_exactly_the_old_taskkill_command(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", True), mock.patch.object(osplatform.subprocess, "run") as run:
            osplatform.kill_process_tree(4242)
        run.assert_called_once_with(
            ["taskkill", "/F", "/T", "/PID", "4242"],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )

    def test_linux_never_calls_taskkill(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", False), \
                mock.patch.object(osplatform.subprocess, "run") as run, \
                mock.patch.object(osplatform, "_kill_tree_with_psutil") as fallback:
            osplatform.kill_process_tree(4242)
        run.assert_not_called()
        fallback.assert_called_once_with(4242)

    def test_psutil_ramification_kills_parent_and_grandchild(self):
        child_code = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
        parent = subprocess.Popen([sys.executable, "-c", child_code], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        import psutil

        deadline = time.time() + 10
        while time.time() < deadline and not psutil.Process(parent.pid).children():
            time.sleep(0.1)
        grandchildren = psutil.Process(parent.pid).children(recursive=True)
        self.assertTrue(grandchildren, "o neto precisa existir antes de matar")

        osplatform._kill_tree_with_psutil(parent.pid)

        parent.wait(timeout=10)
        deadline = time.time() + 10
        while time.time() < deadline and any(p.is_running() for p in grandchildren):
            time.sleep(0.1)
        self.assertFalse(any(p.is_running() for p in grandchildren), "o neto deve morrer junto")

    def test_psutil_ramification_ignores_a_process_that_does_not_exist(self):
        osplatform._kill_tree_with_psutil(2_000_000_000)  # não levanta


if __name__ == "__main__":
    unittest.main()
