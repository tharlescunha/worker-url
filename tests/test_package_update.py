"""Atualização do worker pelo pacote do Regente: troca segura da pasta, marcador de commit e queda para o Git."""
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import requests

from app.runtime import launcher, package_update as pu

COMMIT = "a" * 40
OUTRO = "b" * 40


def make_zip(commit=COMMIT, files=None, marker=True, commits=7):
    files = files if files is not None else {
        "app/runtime/supervisor.py": "print('novo')\n",
        "app/novo.py": "x = 1\n",
        "requirements.txt": "requests\n",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
        if marker:
            zf.writestr(pu.PACKAGE_MARKER, json.dumps({"commit": commit, "commits": commits}))
    return buf.getvalue()


class FakeResponse:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code = status
        self._body = body
        self.content = content

    def json(self):
        if self._body is None:
            raise ValueError("sem json")
        return self._body


class FakeHttp:
    def __init__(self, data=None, commit=COMMIT, info_status=200, download_status=200, sha=None, boom=None):
        self.data = data if data is not None else make_zip(commit)
        self.commit = commit
        self.info_status = info_status
        self.download_status = download_status
        self.sha = sha or hashlib.sha256(self.data).hexdigest()
        self.boom = boom
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append(url.rsplit("/", 1)[-1])
        if self.boom:
            raise self.boom
        if url.endswith("/info"):
            if self.info_status != 200:
                return FakeResponse(self.info_status)
            return FakeResponse(200, {"commit": self.commit, "sha256": self.sha, "size_bytes": len(self.data)})
        return FakeResponse(self.download_status, content=self.data)


class PackageUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "bots" / "worker-runtime"
        (self.repo / "app").mkdir(parents=True)
        (self.repo / ".git").mkdir()
        (self.repo / ".git" / "HEAD").write_text("ref: refs/heads/main")
        (self.repo / "app" / "velho.py").write_text("velho")
        (self.repo / "arquivo_antigo.txt").write_text("sai")
        self.runtime = root / "runtime"

    def run_update(self, http, log=None):
        return pu.update(self.repo, self.runtime, "https://regente", "uuid", "token", http=http, log=log or (lambda m: None))

    # ---------------------------------------------------------------- caminho feliz
    def test_atualiza_troca_arquivos_preserva_git_e_grava_marcador(self):
        self.assertEqual(self.run_update(FakeHttp()), "atualizado")
        self.assertTrue((self.repo / "app" / "novo.py").exists())
        self.assertFalse((self.repo / "app" / "velho.py").exists())
        self.assertFalse((self.repo / "arquivo_antigo.txt").exists())
        self.assertEqual((self.repo / ".git" / "HEAD").read_text(), "ref: refs/heads/main")
        self.assertEqual(pu.read_marker(self.runtime), {"commit": COMMIT, "commits": 7})
        # pastas auxiliares não ficam para trás
        self.assertFalse((self.repo.parent / "worker-runtime.novo").exists())
        self.assertFalse((self.repo.parent / "worker-runtime.antigo").exists())

    def test_commit_igual_ao_do_marcador_nao_baixa(self):
        self.run_update(FakeHttp())
        http = FakeHttp()
        self.assertEqual(self.run_update(http), "igual")
        self.assertEqual(http.calls, ["info"])

    def test_commit_novo_baixa_de_novo(self):
        self.run_update(FakeHttp())
        self.assertEqual(self.run_update(FakeHttp(commit=OUTRO, data=make_zip(OUTRO, commits=8))), "atualizado")
        self.assertEqual(pu.read_marker(self.runtime)["commit"], OUTRO)

    # ---------------------------------------------------------------- recusas: pasta antiga fica intacta
    def assert_intacta(self):
        self.assertTrue((self.repo / "app" / "velho.py").exists())
        self.assertTrue((self.repo / "arquivo_antigo.txt").exists())
        self.assertIsNone(pu.read_marker(self.runtime))

    def test_hash_errado(self):
        with self.assertRaises(pu.PackageError):
            self.run_update(FakeHttp(sha="0" * 64))
        self.assert_intacta()

    def test_zip_corrompido(self):
        dados = b"isto nao e um zip"
        with self.assertRaises(pu.PackageError):
            self.run_update(FakeHttp(data=dados))
        self.assert_intacta()

    def test_nome_com_caminho_perigoso(self):
        for nome in ("../fora.py", "/abs.py", "C:/x.py", ".git/config"):
            data = make_zip(files={"app/runtime/supervisor.py": "x", "requirements.txt": "r", nome: "mau"})
            with self.subTest(nome=nome), self.assertRaises(pu.PackageError):
                self.run_update(FakeHttp(data=data))
            self.assert_intacta()

    def test_pacote_sem_supervisor_ou_sem_marcador(self):
        for data in (make_zip(files={"requirements.txt": "r"}), make_zip(marker=False)):
            with self.assertRaises(pu.PackageError):
                self.run_update(FakeHttp(data=data))
            self.assert_intacta()

    def test_commit_do_pacote_diferente_do_info(self):
        with self.assertRaises(pu.PackageError):
            self.run_update(FakeHttp(commit=OUTRO, data=make_zip(COMMIT)))
        self.assert_intacta()

    def test_pacote_grande_demais(self):
        with mock.patch.object(pu, "MAX_PACKAGE_BYTES", 10), self.assertRaises(pu.PackageError):
            self.run_update(FakeHttp())
        self.assert_intacta()

    def test_chave_desligada_e_erros_do_regente(self):
        for http in (FakeHttp(info_status=404), FakeHttp(info_status=503), FakeHttp(download_status=500),
                     FakeHttp(boom=requests.ConnectionError("fora"))):
            with self.assertRaises(pu.PackageError):
                self.run_update(http)
            self.assert_intacta()

    def test_falha_no_meio_da_troca_devolve_a_versao_antiga(self):
        real = pu.os.replace
        chamadas = {"n": 0}

        def quebra(src, dst):
            chamadas["n"] += 1
            # falha ao mover o primeiro arquivo novo para dentro da pasta (depois de guardar os antigos)
            if "worker-runtime.novo" in str(src):
                raise PermissionError("arquivo preso")
            return real(src, dst)

        with mock.patch.object(pu.os, "replace", quebra), self.assertRaises(pu.PackageError):
            self.run_update(FakeHttp())
        self.assert_intacta()
        self.assertEqual((self.repo / ".git" / "HEAD").read_text(), "ref: refs/heads/main")

    def test_bat_bloqueado_por_antivirus_nao_impede_a_troca(self):
        (self.repo / "iniciar_worker.bat").write_text("velho")
        real = pu.os.replace

        def bloqueia_bat(src, dst):
            if str(src).endswith(".bat") or str(dst).endswith(".bat"):
                raise PermissionError("EDR")
            return real(src, dst)

        data = make_zip(files={"app/runtime/supervisor.py": "x", "requirements.txt": "r", "iniciar_worker.bat": "novo"})
        mensagens = []
        with mock.patch.object(pu.os, "replace", bloqueia_bat):
            self.assertEqual(pu.update(self.repo, self.runtime, "https://r", "u", "t", http=FakeHttp(data=data), log=mensagens.append), "atualizado")
        self.assertTrue((self.repo / "app" / "novo.py").exists() or (self.repo / "app" / "runtime" / "supervisor.py").exists())
        self.assertFalse((self.repo / "arquivo_antigo.txt").exists())
        self.assertEqual((self.repo / "iniciar_worker.bat").read_text(), "velho")  # ficou como estava
        self.assertTrue(any("iniciar_worker.bat" in m for m in mensagens))
        self.assertEqual(pu.read_marker(self.runtime)["commit"], COMMIT)

    # ---------------------------------------------------------------- marcador
    def test_marcador_invalido_e_ignorado(self):
        self.runtime.mkdir(parents=True)
        (self.runtime / "package_commit.json").write_text("{quebrado")
        self.assertIsNone(pu.read_marker(self.runtime))
        (self.runtime / "package_commit.json").write_text(json.dumps({"commit": "ab"}))
        self.assertIsNone(pu.read_marker(self.runtime))


class ExitCodeTests(unittest.TestCase):
    def test_codigos_de_saida(self):
        self.assertEqual(pu.EXIT_UPDATED, launcher.EXIT_PACKAGE_UPDATED)
        for resultado, esperado in (("atualizado", pu.EXIT_UPDATED), ("igual", pu.EXIT_OK)):
            with self.subTest(resultado=resultado), \
                 mock.patch.object(pu, "update", return_value=resultado), \
                 mock.patch("app.core.json_store.load_model", return_value=mock.Mock(base_url="u", uuid="i", runner_token="t")):
                self.assertEqual(pu.main(), esperado)

    def test_falha_devolve_usar_git(self):
        with mock.patch.object(pu, "update", side_effect=pu.PackageError("x")), \
             mock.patch("app.core.json_store.load_model", return_value=mock.Mock(base_url="u", uuid="i", runner_token="t")):
            self.assertEqual(pu.main(), pu.EXIT_USE_GIT)


class SelfUpdateMarkerTests(unittest.TestCase):
    def setUp(self):
        from app.runtime import self_update

        self.su = self_update
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, self_update, "_commit_cache", None)
        self.addCleanup(setattr, self_update, "_version_cache", None)
        self_update._commit_cache = None
        self_update._version_cache = None

    def test_commit_e_versao_vem_do_marcador(self):
        runtime = Path(self.tmp.name)
        pu.write_marker(runtime, COMMIT, 73)
        with mock.patch.object(self.su, "RUNTIME_DIR", runtime):
            self.assertEqual(self.su.current_commit(), "aaaaaaa")
            self.assertEqual(self.su.display_version(), "0.3.73")

    def test_sem_marcador_usa_o_git_como_antes(self):
        with mock.patch.object(self.su, "RUNTIME_DIR", Path(self.tmp.name) / "vazio"):
            self.assertNotEqual(self.su.current_commit(), "aaaaaaa")


class LauncherPackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "bots" / "worker-runtime").mkdir(parents=True)
        self.paths = launcher.Paths(self.base)

    def test_pacote_ok_nao_usa_git(self):
        with mock.patch.object(launcher.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="ok", stderr="")), \
             mock.patch.object(launcher, "update_code") as git:
            python = __file__  # só precisa existir
            with mock.patch.object(launcher.subprocess, "call", return_value=130):
                self.assertEqual(launcher.run_cycle(self.paths, python), 130)
            git.assert_not_called()

    def test_troca_pelo_pacote_espera_antes_de_abrir_o_worker(self):
        esperas = []
        with mock.patch.object(launcher.subprocess, "run", return_value=mock.Mock(returncode=launcher.EXIT_PACKAGE_UPDATED, stdout="", stderr="")), \
             mock.patch.dict(launcher.os.environ, {}, clear=False):
            launcher.os.environ.pop(launcher.POST_SWAP_WAIT_ENV, None)
            self.assertTrue(launcher.update_by_package(self.paths, __file__, esperas.append))
        self.assertEqual(esperas, [launcher.POST_SWAP_WAIT_SECONDS])

    def test_codigo_ja_em_dia_nao_espera(self):
        esperas = []
        with mock.patch.object(launcher.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
            self.assertTrue(launcher.update_by_package(self.paths, __file__, esperas.append))
        self.assertEqual(esperas, [])

    def test_espera_configuravel_e_zero_desliga(self):
        for valor, esperado in (("5", [5]), ("0", []), ("abc", [launcher.POST_SWAP_WAIT_SECONDS])):
            esperas = []
            with self.subTest(valor=valor), \
                 mock.patch.object(launcher.subprocess, "run", return_value=mock.Mock(returncode=launcher.EXIT_PACKAGE_UPDATED, stdout="", stderr="")), \
                 mock.patch.dict(launcher.os.environ, {launcher.POST_SWAP_WAIT_ENV: valor}):
                launcher.update_by_package(self.paths, __file__, esperas.append)
            self.assertEqual(esperas, esperado)

    def test_pacote_falhou_cai_no_git(self):
        (self.paths.repo / ".git").mkdir()
        with mock.patch.object(launcher.subprocess, "run", return_value=mock.Mock(returncode=2, stdout="", stderr="")), \
             mock.patch.object(launcher, "update_code") as git, \
             mock.patch.object(launcher, "install_requirements"), \
             mock.patch.object(launcher.subprocess, "call", return_value=130):
            launcher.run_cycle(self.paths, __file__)
            git.assert_called_once()

    def test_sem_pacote_e_sem_git_espera_e_tenta_de_novo(self):
        with mock.patch.object(launcher.subprocess, "run", return_value=mock.Mock(returncode=2, stdout="", stderr="")):
            self.assertIsNone(launcher.run_cycle(self.paths, __file__))

    def test_variavel_desliga_o_pacote(self):
        with mock.patch.dict(launcher.os.environ, {launcher.PACKAGE_DISABLE_ENV: "0"}), \
             mock.patch.object(launcher.subprocess, "run") as run:
            self.assertFalse(launcher.update_by_package(self.paths, __file__))
            run.assert_not_called()

    def test_git_bem_sucedido_apaga_o_marcador_velho(self):
        self.paths.runtime.mkdir(parents=True)
        self.paths.package_marker.write_text("{}")
        with mock.patch.object(launcher, "_git_logged", return_value=True), \
             mock.patch.object(launcher, "_git", return_value=mock.Mock(stdout="abc1234")):
            launcher.update_code(self.paths)
        self.assertFalse(self.paths.package_marker.exists())


if __name__ == "__main__":
    unittest.main()
