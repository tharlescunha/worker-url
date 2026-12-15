"""Launcher em Python (alternativa ao iniciar_worker.bat) com repositórios git de verdade em pasta temporária."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.runtime import launcher


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin = root / "origin"
        self.origin.mkdir()
        _git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "a.txt").write_text("v1")
        _git(self.origin, "add", ".")
        _git(self.origin, "commit", "-q", "-m", "v1")

        self.base = root / "base"
        (self.base / "bots").mkdir(parents=True)
        _git(root, "clone", "-q", str(self.origin), str(self.base / "bots" / "worker-runtime"))
        self.paths = launcher.Paths(self.base)

    def _publish_v2(self):
        (self.origin / "a.txt").write_text("v2")
        _git(self.origin, "commit", "-q", "-am", "v2")

    def test_update_code_traz_a_versao_nova_e_descarta_alteracao_local(self):
        self._publish_v2()
        (self.paths.repo / "a.txt").write_text("alterado na maquina")
        (self.paths.repo / "lixo.txt").write_text("x")
        launcher.update_code(self.paths)
        self.assertEqual((self.paths.repo / "a.txt").read_text(), "v2")
        self.assertFalse((self.paths.repo / "lixo.txt").exists())
        self.assertIn("Código atualizado", self.paths.log_file.read_text(encoding="utf-8"))

    def test_fetch_falhando_mantem_a_versao_local(self):
        _git(self.paths.repo, "remote", "set-url", "origin", str(self.base / "nao-existe"))
        launcher.update_code(self.paths)
        self.assertEqual((self.paths.repo / "a.txt").read_text(), "v1")
        self.assertIn("Mantendo a versão local", self.paths.log_file.read_text(encoding="utf-8"))

    def test_requirements_so_instala_quando_muda(self):
        (self.paths.repo / "requirements.txt").write_text("x==1\n")
        ok = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(launcher.subprocess, "run", return_value=ok) as run:
            launcher.install_requirements(self.paths, sys.executable)
            launcher.install_requirements(self.paths, sys.executable)
        self.assertEqual(run.call_count, 1)  # a segunda vez o carimbo é igual
        (self.paths.repo / "requirements.txt").write_text("x==2\n")
        with mock.patch.object(launcher.subprocess, "run", return_value=ok) as run:
            launcher.install_requirements(self.paths, sys.executable)
        self.assertEqual(run.call_count, 1)

    def test_pip_falhando_nao_derruba_e_nao_grava_carimbo(self):
        (self.paths.repo / "requirements.txt").write_text("x==1\n")
        bad = subprocess.CompletedProcess([], 1, "", "erro")
        with mock.patch.object(launcher.subprocess, "run", return_value=bad):
            launcher.install_requirements(self.paths, sys.executable)
        self.assertFalse(self.paths.req_stamp.exists())

    def test_sem_repositorio_ou_sem_python_tenta_de_novo(self):
        self.assertIsNone(launcher.run_cycle(self.paths, str(self.base / "nao-tem-python.exe")))
        (self.paths.repo / ".git").rename(self.paths.repo / ".git_x")
        self.assertIsNone(launcher.run_cycle(self.paths, sys.executable))

    def test_loop_reinicia_ate_codigo_130(self):
        codes = iter([1, 0, 130])
        sleeps = []
        with mock.patch.object(launcher, "run_cycle", side_effect=lambda *_: next(codes)):
            result = launcher.main(self.base, sleep=sleeps.append)
        self.assertEqual(result, 130)
        self.assertEqual(sleeps, [launcher.RESTART_DELAY_SECONDS] * 2)

    def test_loop_espera_30s_quando_nao_consegue_comecar(self):
        codes = iter([None, 130])
        sleeps = []
        with mock.patch.object(launcher, "run_cycle", side_effect=lambda *_: next(codes)):
            launcher.main(self.base, sleep=sleeps.append)
        self.assertEqual(sleeps, [launcher.RETRY_DELAY_SECONDS])

    def test_ctrl_c_encerra_com_130(self):
        with mock.patch.object(launcher, "run_cycle", side_effect=KeyboardInterrupt):
            self.assertEqual(launcher.main(self.base, sleep=lambda s: None), 130)

    def test_log_gira_quando_passa_de_1mb(self):
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        self.paths.log_file.write_bytes(b"x" * (launcher.LOG_MAX_BYTES + 1))
        launcher.rotate_log(self.paths)
        self.assertFalse(self.paths.log_file.exists())
        self.assertTrue(self.paths.log_file.with_name("launcher.log.old").exists())


if __name__ == "__main__":
    unittest.main()


class FallbackDoAtalhoTests(unittest.TestCase):
    """Cadastro da máquina: se o .bat não puder existir (antivírus), o atalho usa o launcher em Python."""

    def setUp(self):
        from app.installer import runner_registration as rr

        self.rr = rr
        patcher = mock.patch.object(rr, "BAT_SURVIVAL_CHECK_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_falha_ao_gerar_o_bat_devolve_none(self):
        with mock.patch.object(self.rr, "create_worker_bat", side_effect=RuntimeError("x")):
            self.assertIsNone(self.rr._create_worker_bat_or_none())

    def test_bat_apagado_logo_depois_devolve_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            bat = Path(tmp) / "iniciar_worker.bat"
            bat.write_text("x")
            with mock.patch.object(self.rr, "create_worker_bat", return_value=str(bat)), \
                 mock.patch.object(self.rr, "get_worker_runtime_dir", return_value=Path(tmp)):
                bat.unlink()
                self.assertIsNone(self.rr._create_worker_bat_or_none())

    def test_bat_que_sobrevive_e_usado(self):
        with tempfile.TemporaryDirectory() as tmp:
            bat = Path(tmp) / "iniciar_worker.bat"
            bat.write_text("x")
            with mock.patch.object(self.rr, "create_worker_bat", return_value=str(bat)), \
                 mock.patch.object(self.rr, "get_worker_runtime_dir", return_value=Path(tmp)):
                self.assertEqual(self.rr._create_worker_bat_or_none(), str(bat))
