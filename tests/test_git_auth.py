"""S9: token do Git fora do .git/config só com a chave ligada; cada comando de rede leva o cabeçalho; sem chave nada muda."""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sync import bot_installer as bi
from app.sync import git_auth as ga

URL = "https://usuario:tok%40en123@dev.azure.com/org/proj/_git/repo"


class FlagTests(unittest.TestCase):
    def test_created_off_and_only_true_turns_on(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "g.json"
            self.assertFalse(ga.header_auth_enabled(path))
            self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["enabled"])
            path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            self.assertTrue(ga.header_auth_enabled(path))
            path.write_text("{ quebrado", encoding="utf-8")
            self.assertFalse(ga.header_auth_enabled(path))


class UrlTests(unittest.TestCase):
    def test_off_changes_nothing(self):
        self.assertEqual(ga.stored_url(URL, enabled=False), URL)
        self.assertEqual(ga.auth_args(URL, enabled=False), [])

    def test_on_strips_the_token_and_builds_a_host_scoped_header(self):
        self.assertEqual(ga.stored_url(URL, enabled=True), "https://dev.azure.com/org/proj/_git/repo")
        args = ga.auth_args(URL, enabled=True)
        self.assertEqual(args[0], "-c")
        key, _, value = args[1].partition("=")
        self.assertEqual(key, "http.https://dev.azure.com/.extraheader")
        encoded = value.removeprefix("Authorization: Basic ")
        self.assertEqual(base64.b64decode(encoded).decode(), "usuario:tok@en123")  # %40 decodificado

    def test_urls_without_password_or_other_schemes_are_left_alone(self):
        for url in ("https://org@dev.azure.com/org/p/_git/r", "https://dev.azure.com/org/p/_git/r", "git@host:org/repo.git", "", None):
            with self.subTest(url=url):
                self.assertEqual(ga.stored_url(url or "", enabled=True), url or "")
                self.assertEqual(ga.auth_args(url, enabled=True), [])

    def test_port_is_kept(self):
        self.assertEqual(ga.stored_url("http://u:t@host:8080/x/y.git", enabled=True), "http://host:8080/x/y.git")


class InstallerCommandsTests(unittest.TestCase):
    def _run(self, enabled, existing_repo):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with TemporaryDirectory() as d, \
             mock.patch.object(bi.subprocess, "run", side_effect=fake_run), \
             mock.patch("app.sync.git_auth.header_auth_enabled", return_value=enabled):
            bot_dir = Path(d) / "bot"
            if existing_repo:
                (bot_dir / ".git").mkdir(parents=True)
            bi._prepare_repository(bot_dir, URL, bot_label="x")
            bi._sync_submodules(bot_dir.parent, auth_url=URL)  # sem .gitmodules: não roda nada
        return calls

    def test_off_clone_uses_the_original_url_and_no_extra_args(self):
        (clone,) = self._run(False, existing_repo=False)
        self.assertEqual(clone[:5], ["git", "clone", "--recursive", "--", URL])

    def test_on_clone_uses_clean_url_and_header(self):
        (clone,) = self._run(True, existing_repo=False)
        self.assertEqual(clone[0:2], ["git", "-c"])
        self.assertTrue(clone[2].startswith("http.https://dev.azure.com/.extraheader=Authorization: Basic "))
        self.assertIn("https://dev.azure.com/org/proj/_git/repo", clone)
        self.assertNotIn("tok", " ".join(c for c in clone if not c.startswith("http.")))  # token só dentro do cabeçalho

    def test_on_existing_repo_removes_the_token_from_remote_and_fetches_with_header(self):
        set_url, fetch = self._run(True, existing_repo=True)
        self.assertEqual(set_url, ["git", "remote", "set-url", "origin", "--", "https://dev.azure.com/org/proj/_git/repo"])
        self.assertEqual(fetch[0:2], ["git", "-c"])
        self.assertEqual(fetch[3:], ["fetch", "--all", "--tags", "--prune"])

    def test_off_existing_repo_keeps_url_with_token_like_before(self):
        set_url, fetch = self._run(False, existing_repo=True)
        self.assertEqual(set_url, ["git", "remote", "set-url", "origin", "--", URL])
        self.assertEqual(fetch, ["git", "fetch", "--all", "--tags", "--prune"])

    def test_auto_update_fetch_receives_the_header_when_on(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            return mock.Mock(returncode=0, stdout="abc123\n", stderr="")

        with TemporaryDirectory() as d, \
             mock.patch.object(bi.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(bi.shutil, "which", return_value="git"), \
             mock.patch("app.sync.git_auth.header_auth_enabled", return_value=True):
            (Path(d) / ".git").mkdir()
            bi.git_pull_for_auto_update(Path(d), branch="main", source_url=URL)
        self.assertEqual(calls[0][0:2], ["git", "-c"])
        self.assertIn("fetch", calls[0])
        self.assertEqual(calls[1][:2], ["git", "checkout"])  # comandos locais não levam o cabeçalho


class SafetyTests(unittest.TestCase):
    def test_unsafe_urls_are_refused(self):
        for bad in ("--upload-pack=calc", "-c core.x=y", "ext::sh -c id", "fd::3", "https://a/b c", "", "  "):
            self.assertIsNotNone(ga.unsafe_url_reason(bad), bad)
        for good in (URL, "https://dev.azure.com/org/proj/_git/repo", "git@github.com:org/repo.git", "ssh://git@h/r.git"):
            self.assertIsNone(ga.unsafe_url_reason(good), good)

    def test_installer_refuses_option_url_without_running_git(self):
        with TemporaryDirectory() as d, mock.patch.object(bi.subprocess, "run") as run:
            with self.assertRaises(bi.BotInstallError):
                bi._prepare_repository(Path(d) / "bot", "--upload-pack=calc", bot_label="x")
            run.assert_not_called()

    def test_clone_and_set_url_use_double_dash(self):
        seen = []

        def fake_run(command, **kw):
            seen.append(command)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with TemporaryDirectory() as d, mock.patch.object(bi.subprocess, "run", side_effect=fake_run),              mock.patch.object(bi.shutil, "which", return_value="git"):
            bi._prepare_repository(Path(d) / "novo", "https://dev.azure.com/o/p/_git/r", bot_label="x")
        self.assertEqual("--", seen[0][seen[0].index("clone") + 2])

    def test_basic_header_never_reaches_logs_or_errors(self):
        header = "Authorization: Basic " + base64.b64encode(b"usuario:segredo123").decode()
        from app.core.log_masking import mask_url_credentials

        self.assertNotIn("dXN1YXJpbzpzZWdyZWRvMTIz", mask_url_credentials(f"git -c http.x.extraheader={header} fetch"))

    def test_timeout_error_has_no_command_in_traceback(self):
        import subprocess

        header = "Authorization: Basic " + base64.b64encode(b"u:tokensecreto").decode()
        boom = subprocess.TimeoutExpired(["git", "-c", header, "fetch"], 5)
        with mock.patch.object(bi.subprocess, "run", side_effect=boom):
            with self.assertRaises(bi.BotInstallError) as ctx:
                bi._run_command(["git", "fetch"], cwd=None, error_prefix="falha", auth_url=URL)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)
        self.assertNotIn("dG9rZW5zZWNyZXRv", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
