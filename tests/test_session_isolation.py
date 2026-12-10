"""M5: limpeza de processos limitada ao usuário da própria sessão, só com a chave ligada.

Nenhum teste aqui encerra processo de verdade: os processos são simulados.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import osplatform
from app.runtime import cleanup

ME = "AROEIRA\\rpa.um"


def _fake(name, username, children=()):
    proc = mock.Mock()
    proc.info = {"name": name, "username": username}
    proc.children.return_value = list(children)
    return proc


class FlagTests(unittest.TestCase):
    def test_first_read_creates_the_file_turned_off(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "session_isolation.json"
            self.assertFalse(cleanup.session_isolation_enabled(path))
            self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["enabled"])

    def test_only_true_turns_it_on_and_garbage_means_off(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "s.json"
            path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            self.assertTrue(cleanup.session_isolation_enabled(path))
            path.write_text(json.dumps({"enabled": "sim"}), encoding="utf-8")
            self.assertFalse(cleanup.session_isolation_enabled(path))
            path.write_text("{ quebrado", encoding="utf-8")
            self.assertFalse(cleanup.session_isolation_enabled(path))


class DispatchTests(unittest.TestCase):
    def test_flag_off_uses_the_old_taskkill(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", True), \
             mock.patch.object(cleanup, "session_isolation_enabled", return_value=False), \
             mock.patch.object(cleanup.subprocess, "run") as run, \
             mock.patch.object(cleanup, "kill_image_in_my_session") as mine:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(cleanup.kill_image("sap*"))
            run.assert_called_once()
            mine.assert_not_called()

    def test_flag_on_never_calls_taskkill(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", True), \
             mock.patch.object(cleanup, "session_isolation_enabled", return_value=True), \
             mock.patch.object(cleanup.subprocess, "run") as run, \
             mock.patch.object(cleanup, "kill_image_in_my_session", return_value=True) as mine:
            self.assertTrue(cleanup.kill_image("sap*"))
            mine.assert_called_once_with("sap*")
            run.assert_not_called()


class KillInMySessionTests(unittest.TestCase):
    def _run(self, processes, pattern="sap*"):
        me = mock.Mock()
        me.username.return_value = ME
        with mock.patch.object(psutil, "Process", return_value=me), \
             mock.patch.object(psutil, "process_iter", return_value=processes):
            return cleanup.kill_image_in_my_session(pattern)

    def test_kills_my_matching_process_and_its_children_only(self):
        child = mock.Mock()
        mine = _fake("saplogon.exe", ME, children=[child])
        other_user = _fake("saplogon.exe", "AROEIRA\\rpa.dois")
        other_name = _fake("excel.exe", ME)
        self.assertTrue(self._run([mine, other_user, other_name]))
        mine.kill.assert_called_once()
        child.kill.assert_called_once()
        other_user.kill.assert_not_called()
        other_name.kill.assert_not_called()

    def test_nothing_matching_returns_false(self):
        self.assertFalse(self._run([_fake("saplogon.exe", "AROEIRA\\rpa.dois"), _fake("notepad.exe", ME)]))

    def test_vanished_or_denied_processes_are_skipped_without_error(self):
        gone = _fake("sapgui.exe", ME)
        gone.kill.side_effect = psutil.NoSuchProcess(1)
        denied = _fake("saplogon.exe", ME)
        denied.children.side_effect = psutil.AccessDenied()
        self.assertFalse(self._run([gone, denied]))

    def test_pattern_is_case_insensitive_and_supports_wildcards(self):
        self.assertTrue(self._run([_fake("SAPLogon.EXE", ME)], pattern="SAP*"))


if __name__ == "__main__":
    unittest.main()
