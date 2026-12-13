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


class DeclarationTests(unittest.TestCase):
    PLAYWRIGHT = "mcr.microsoft.com/playwright/python:v1.57.0-noble"

    def _repo_with(self, tmp, content):
        repo = Path(tmp) / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        (repo / "main.py").write_text("x", encoding="utf-8")
        if content is not None:
            (repo / cb.DECLARATION_FILE).write_text(content, encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "v1")
        return repo, _git(repo, "rev-parse", "HEAD")

    def test_robot_without_the_file_uses_the_server_default(self):
        with TemporaryDirectory() as tmp:
            repo, commit = self._repo_with(tmp, None)
            self.assertEqual(cb.read_declaration(repo, commit), {})

    def test_valid_declaration_is_read_from_the_commit(self):
        with TemporaryDirectory() as tmp:
            body = '{"base_image": "%s", "python": "python3", "memory": "3g", "cpus": 2}' % self.PLAYWRIGHT
            repo, commit = self._repo_with(tmp, body)
            (repo / cb.DECLARATION_FILE).write_text("{}", encoding="utf-8")  # alteração local não vale
            self.assertEqual(
                cb.read_declaration(repo, commit),
                {"base_image": self.PLAYWRIGHT, "python": "python3", "memory": "3g", "cpus": "2"},
            )

    def test_declaration_accepts_the_bom_a_windows_editor_adds(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            (repo / cb.DECLARATION_FILE).write_bytes(b"\xef\xbb\xbf" + b'{"python": "python3"}')
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "v1")
            self.assertEqual(cb.read_declaration(repo, _git(repo, "rev-parse", "HEAD")), {"python": "python3"})

    def test_origin_outside_the_allowed_list_is_refused(self):
        with mock.patch.dict(cb.os.environ, {}, clear=True):
            with self.assertRaises(BotInstallError):
                cb.validate_declaration({"base_image": "docker.io/someone/miner:latest"})
            with self.assertRaises(BotInstallError):
                cb.validate_declaration({"base_image": "mcr.microsoft.com/playwright/python:v1; rm -rf /"})

    def test_server_can_allow_another_origin(self):
        with mock.patch.dict(cb.os.environ, {cb.ALLOWED_BASES_ENV: "registry.interno/"}, clear=True):
            self.assertEqual(
                cb.validate_declaration({"base_image": "registry.interno/base:1"}), {"base_image": "registry.interno/base:1"}
            )

    def test_unknown_field_and_out_of_range_values_are_refused(self):
        for bad in ({"imagem": "x"}, {"memory": "64g"}, {"memory": "1"}, {"cpus": 8}, {"cpus": "x"}, {"python": "py; ls"}, []):
            with self.subTest(bad=bad), self.assertRaises(BotInstallError):
                cb.validate_declaration(bad)

    def test_broken_json_is_refused_with_a_clear_message(self):
        with TemporaryDirectory() as tmp:
            repo, commit = self._repo_with(tmp, "{nao e json")
            with self.assertRaisesRegex(BotInstallError, "JSON"):
                cb.read_declaration(repo, commit)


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
