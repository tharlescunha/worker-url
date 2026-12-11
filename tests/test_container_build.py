"""Build da imagem por versão (3f): tag, contexto por git archive e recusas. Sem engine de container."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.exceptions import BotInstallError  # noqa: E402
from app.runtime import container_build as cb  # noqa: E402


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout.strip()


class TagTests(unittest.TestCase):
    def test_tag_changes_with_each_input(self):
        base = cb.image_tag("1", "a" * 40, "r1", "0.1", "sha256:" + "b" * 64)
        self.assertNotEqual(base, cb.image_tag("1", "c" * 40, "r1", "0.1", "sha256:" + "b" * 64))
        self.assertNotEqual(base, cb.image_tag("1", "a" * 40, "r2", "0.1", "sha256:" + "b" * 64))
        self.assertNotEqual(base, cb.image_tag("1", "a" * 40, "r1", "0.2", "sha256:" + "b" * 64))
        self.assertNotEqual(base, cb.image_tag("1", "a" * 40, "r1", "0.1", "sha256:" + "d" * 64))
        self.assertEqual(base, cb.image_tag("1", "a" * 40, "r1", "0.1", "sha256:" + "b" * 64))


class ContextTests(unittest.TestCase):
    def test_context_has_the_commit_files_without_git_and_the_containerfile(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            (repo / "main.py").write_text("print(1)", encoding="utf-8")
            (repo / "requirements.txt").write_text("requests\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "v1")
            commit = _git(repo, "rev-parse", "HEAD")
            (repo / "main.py").write_text("print(2)", encoding="utf-8")  # alteração local não entra
            ctx = cb.make_context(repo, commit, Path(tmp) / "ctx", "base:1", "requirements.txt")
            self.assertEqual((ctx / "bot" / "main.py").read_text(encoding="utf-8"), "print(1)")
            self.assertFalse((ctx / "bot" / ".git").exists())
            text = (ctx / "Containerfile").read_text(encoding="utf-8")
            self.assertIn("FROM base:1", text)
            self.assertIn('pip install --no-cache-dir -r "requirements.txt"', text)
            self.assertIn("COPY maestro /opt/orka-lib/maestro", text)

    def test_without_requirements_there_is_no_pip_step(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            (repo / "main.py").write_text("x", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "v1")
            ctx = cb.make_context(repo, _git(repo, "rev-parse", "HEAD"), Path(tmp) / "ctx", "base:1", None)
            self.assertNotIn("pip install", (ctx / "Containerfile").read_text(encoding="utf-8"))


class RefusalTests(unittest.TestCase):
    def test_auto_update_is_refused(self):
        with self.assertRaises(BotInstallError):
            cb.ensure_image(SimpleNamespace(bot_id="1", name="x", auto_update=True, expected_commit="a" * 40))

    def test_missing_commit_is_refused(self):
        with self.assertRaises(BotInstallError):
            cb.ensure_image(SimpleNamespace(bot_id="1", name="x", auto_update=False, expected_commit=None))

    def test_requirements_escaping_the_folder_is_refused(self):
        bot = SimpleNamespace(bot_id="1", name="x", auto_update=False, expected_commit="a" * 40,
                              requirements_file="../../etc/passwd")
        with self.assertRaises(ValueError):
            cb.ensure_image(bot)

    def test_build_is_off_unless_both_switches_are_on(self):
        with mock.patch.object(cb.container_runtime, "container_mode_enabled", return_value=True), \
             mock.patch.dict(cb.os.environ, {}, clear=True):
            self.assertFalse(cb.build_enabled())
        with mock.patch.object(cb.container_runtime, "container_mode_enabled", return_value=True), \
             mock.patch.dict(cb.os.environ, {cb.BUILD_ENV: "1"}, clear=True):
            self.assertTrue(cb.build_enabled())


if __name__ == "__main__":
    unittest.main()
