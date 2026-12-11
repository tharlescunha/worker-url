"""Guardas de plataforma (fase 1b): o que muda fora do Windows sem mexer no Windows."""

from __future__ import annotations

import os
import stat
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import osplatform, paths  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from app.core.json_store import save_model  # noqa: E402
from app.runtime import cleanup  # noqa: E402


class ResolveInsideOnLinuxTests(unittest.TestCase):
    """Fora do Windows a barra invertida do cadastro do robô continua sendo separador de pasta."""

    def test_backslash_paths_resolve_inside_the_folder(self):
        with TemporaryDirectory() as tmp, mock.patch.object(paths, "IS_WINDOWS", False):
            resolved = paths.resolve_inside(Path(tmp), "src\\run.py")
            self.assertEqual(resolved, (Path(tmp).resolve() / "src" / "run.py"))

    def test_backslash_escape_is_still_refused(self):
        with TemporaryDirectory() as tmp, mock.patch.object(paths, "IS_WINDOWS", False):
            with self.assertRaises(ValueError):
                paths.resolve_inside(Path(tmp), "..\\fora.py")

    def test_windows_path_handling_is_untouched(self):
        with TemporaryDirectory() as tmp, mock.patch.object(paths, "IS_WINDOWS", True):
            self.assertEqual(paths.resolve_inside(Path(tmp), "main.py"), Path(tmp).resolve() / "main.py")


class CleanupOutsideWindowsTests(unittest.TestCase):
    def test_kill_image_does_nothing_and_never_runs_taskkill(self):
        with mock.patch.object(osplatform, "IS_WINDOWS", False), mock.patch.object(cleanup.subprocess, "run") as run:
            self.assertFalse(cleanup.kill_image("sap*"))
        run.assert_not_called()


class NoDisplayTests(unittest.TestCase):
    def test_linux_without_display_never_starts_the_screenshot_thread(self):
        from app.runtime import screenshot_reporter as sr

        with mock.patch.object(sr.os, "name", "posix"), mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(sr, "ScreenshotReporter") as reporter:
            sr.acquire_screenshots(mock.Mock())
        reporter.assert_not_called()

    def test_linux_with_display_keeps_capturing(self):
        from app.runtime import screenshot_reporter as sr

        with mock.patch.object(sr.os, "name", "posix"), mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
            self.assertTrue(sr.has_display())


class TokenWithoutDpapiTests(unittest.TestCase):
    def test_round_trip_without_windows_api(self):
        from types import SimpleNamespace

        from app.core import security

        with mock.patch.object(security, "ctypes", SimpleNamespace()):
            stored = security.protect_text("segredo-123")
            self.assertTrue(stored.startswith("plain:"))
            self.assertNotIn("segredo-123", stored)
            self.assertEqual(security.unprotect_text(stored), "segredo-123")


class JsonStorePermissionTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "permissão POSIX")
    def test_token_files_are_saved_for_the_owner_only(self):
        class Secret(BaseModel):
            valor: str

        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "auth.json"
            save_model(target, Secret(valor="x"))
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
