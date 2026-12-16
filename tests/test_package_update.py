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
    def test_atualiza_grava_novos_preserva_git_e_grava_marcador_com_lista(self):
        self.assertEqual(self.run_update(FakeHttp()), "atualizado")
        self.assertTrue((self.repo / "app" / "novo.py").exists())
        self.assertEqual((self.repo / ".git" / "HEAD").read_text(), "ref: refs/heads/main")
        marcador = pu.read_marker(self.runtime)
        self.assertEqual((marcador["commit"], marcador["commits"]), (COMMIT, 7))
        self.assertIn("app/novo.py", marcador["files"])
        # primeira vez, sem lista anterior: nada é apagado
        self.assertTrue((self.repo / "app" / "velho.py").exists())
        self.assertTrue((self.repo / "arquivo_antigo.txt").exists())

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
        (self.repo / "requirements.txt").write_text("versao antiga")
        real = pu.os.replace
        trocas = {"n": 0}

        def quebra_na_segunda(src, dst):
            trocas["n"] += 1
            if trocas["n"] == 2:
                raise PermissionError("arquivo preso")
            return real(src, dst)

        data = make_zip(files={"app/runtime/supervisor.py": "x", "requirements.txt": "nova", "app/b.py": "b"})
        with mock.patch.object(pu.os, "replace", quebra_na_segunda), self.assertRaises(pu.PackageError):
            self.run_update(FakeHttp(data=data))
        self.assertEqual((self.repo / "requirements.txt").read_text(), "versao antiga")  # o já gravado voltou
        self.assertFalse((self.repo / "app" / "runtime" / "supervisor.py").exists())
        self.assertFalse((self.repo / "app" / "b.py").exists())
        self.assert_intacta()
        self.assertEqual((self.repo / ".git" / "HEAD").read_text(), "ref: refs/heads/main")

    def test_bat_bloqueado_por_antivirus_nao_impede_a_troca(self):
        (self.repo / "iniciar_worker.bat").write_text("velho")
        real = pu.os.replace

        def bloqueia_bat(src, dst):
            if str(dst).endswith(".bat"):
                raise PermissionError("EDR")
            return real(src, dst)

        data = make_zip(files={"app/runtime/supervisor.py": "x", "requirements.txt": "r", "iniciar_worker.bat": "novo"})
        mensagens = []
        with mock.patch.object(pu.os, "replace", bloqueia_bat):
            self.assertEqual(pu.update(self.repo, self.runtime, "https://r", "u", "t", http=FakeHttp(data=data), log=mensagens.append), "atualizado")
        self.assertTrue((self.repo / "app" / "runtime" / "supervisor.py").exists())
        self.assertEqual((self.repo / "iniciar_worker.bat").read_text(), "velho")  # ficou como estava
        self.assertTrue(any("iniciar_worker.bat" in m for m in mensagens))
        self.assertEqual(pu.read_marker(self.runtime)["commit"], COMMIT)

    # ---------------------------------------------------------------- troca por diferença
    def test_bat_que_nao_existe_nunca_e_criado(self):
        resultado = self.apply({"app/runtime/supervisor.py": "s", "requirements.txt": "r", "iniciar_worker.bat": "x", "tools/a.cmd": "y"})
        self.assertFalse((self.repo / "iniciar_worker.bat").exists())
        self.assertFalse((self.repo / "tools").exists())
        self.assertEqual(sorted(resultado.not_created), ["iniciar_worker.bat", "tools/a.cmd"])

    def test_bat_que_existe_e_diferente_e_atualizado(self):
        (self.repo / "configurar.bat").write_text("velho")
        resultado = self.apply({"app/runtime/supervisor.py": "s", "requirements.txt": "r", "configurar.bat": "novo"})
        self.assertEqual((self.repo / "configurar.bat").read_text(), "novo")
        self.assertEqual(resultado.not_created, [])

    def apply(self, files, previous=None):
        zf = zipfile.ZipFile(io.BytesIO(make_zip(files=files)))
        return pu.apply_package(self.repo, zf, previous, sleep=lambda s: None)

    def test_arquivo_igual_nao_e_regravado(self):
        (self.repo / "app" / "igual.py").write_text("x = 1\n")
        (self.repo / "app" / "muda.py").write_text("antigo\n")
        gravacoes = []
        real = pu._write_replacing
        with mock.patch.object(pu, "_write_replacing", lambda d, b: (gravacoes.append(d.name), real(d, b))[1]):
            resultado = self.apply({"app/runtime/supervisor.py": "s", "requirements.txt": "r", "app/igual.py": "x = 1\n", "app/muda.py": "novo\n"})
        self.assertNotIn("igual.py", gravacoes)
        self.assertIn("muda.py", gravacoes)
        self.assertEqual((self.repo / "app" / "muda.py").read_text(), "novo\n")
        self.assertEqual(resultado.same, 1)
        self.assertEqual(resultado.changed, 4)  # supervisor, requirements, muda, marcador

    def test_igual_so_no_fim_de_linha_nao_e_regravado(self):
        (self.repo / "app" / "crlf.py").write_bytes(b"a = 1\r\nb = 2\r\n")  # checkout do Git no Windows
        resultado = self.apply({"app/runtime/supervisor.py": "s", "requirements.txt": "r", "app/crlf.py": "a = 1\nb = 2\n"})
        self.assertEqual(resultado.same, 1)
        self.assertEqual((self.repo / "app" / "crlf.py").read_bytes(), b"a = 1\r\nb = 2\r\n")

    def test_binario_so_vale_byte_a_byte(self):
        (self.repo / "dado.bin").write_bytes(b"\x00a\r\nb")
        zf_files = {"app/runtime/supervisor.py": "s", "requirements.txt": "r"}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for n, c in zf_files.items():
                zf.writestr(n, c)
            zf.writestr("dado.bin", b"\x00a\nb")
            zf.writestr(pu.PACKAGE_MARKER, json.dumps({"commit": COMMIT, "commits": 1}))
        resultado = pu.apply_package(self.repo, zipfile.ZipFile(io.BytesIO(buf.getvalue())), None, sleep=lambda s: None)
        self.assertEqual((self.repo / "dado.bin").read_bytes(), b"\x00a\nb")
        self.assertEqual(resultado.same, 0)

    def test_arquivo_que_saiu_do_pacote_e_apagado_so_se_estava_na_lista(self):
        (self.repo / "app" / "saiu.py").write_text("x")
        (self.repo / "meu_arquivo_local.txt").write_text("x")
        resultado = self.apply({"app/runtime/supervisor.py": "s", "requirements.txt": "r"}, previous=["app/saiu.py", "app/ja_nao_existe.py"])
        self.assertFalse((self.repo / "app" / "saiu.py").exists())
        self.assertTrue((self.repo / "meu_arquivo_local.txt").exists())
        self.assertEqual(resultado.removed, 1)

    def test_sem_lista_anterior_nao_apaga_nada(self):
        resultado = self.apply({"app/runtime/supervisor.py": "s", "requirements.txt": "r"}, previous=None)
        self.assertTrue((self.repo / "app" / "velho.py").exists())
        self.assertEqual(resultado.removed, 0)

    def test_segunda_atualizacao_apaga_o_que_a_primeira_trouxe_e_saiu(self):
        self.run_update(FakeHttp())  # traz app/novo.py
        self.assertTrue((self.repo / "app" / "novo.py").exists())
        data = make_zip(OUTRO, files={"app/runtime/supervisor.py": "s2", "requirements.txt": "requests\n"}, commits=8)
        self.run_update(FakeHttp(commit=OUTRO, data=data))
        self.assertFalse((self.repo / "app" / "novo.py").exists())
        self.assertTrue((self.repo / "app" / "velho.py").exists())  # nunca foi do pacote

    def test_falha_ao_apagar_arquivo_velho_nao_desfaz_a_troca(self):
        (self.repo / "app" / "saiu.py").write_text("x")
        real = Path.unlink

        def unlink(self_, *a, **k):
            if self_.name == "saiu.py":
                raise PermissionError("preso")
            return real(self_, *a, **k)

        with mock.patch.object(Path, "unlink", unlink):
            resultado = self.apply({"app/runtime/supervisor.py": "s", "requirements.txt": "r"}, previous=["app/saiu.py"])
        self.assertTrue((self.repo / "app" / "runtime" / "supervisor.py").exists())
        self.assertIn("app/saiu.py", resultado.skipped)

    def test_pausa_so_quando_ha_muitos_arquivos(self):
        pausas = []
        files = {"app/runtime/supervisor.py": "s", "requirements.txt": "r"}
        files.update({f"app/m{i}.py": str(i) for i in range(pu.PAUSE_AFTER_FILES + 2)})
        zf = zipfile.ZipFile(io.BytesIO(make_zip(files=files)))
        pu.apply_package(self.repo, zf, None, sleep=pausas.append)
        self.assertGreater(len(pausas), 0)
        pausas.clear()
        zf = zipfile.ZipFile(io.BytesIO(make_zip(files={"app/runtime/supervisor.py": "s9", "requirements.txt": "r"})))
        pu.apply_package(self.repo, zf, None, sleep=pausas.append)
        self.assertEqual(pausas, [])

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
