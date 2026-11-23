"""Acentos na saída do robô (nov/2026). Rodar com:

    venv\\Scripts\\python.exe -m unittest tests.test_output_encoding -v

O robô Python escreve o `logging` no console do Windows com 1 byte por acento (cp1252); o worker lia como UTF-8 com
errors="replace" e cada acento virava "�" na tela de logs. Agora a leitura guarda os bytes inválidos (surrogateescape) e
`decode_robot_line` lê a linha como cp1252 quando não é UTF-8 válido. Linhas UTF-8 (como as do Maestro) não mudam.
"""
from __future__ import annotations

import io
import queue
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import output_encoding as oe  # noqa: E402
from app.runtime import task_executor as te  # noqa: E402

TEXTO = "2026-11-23 17:03:18 | INFO     | get_sales_force.bot | ===== Início RPA_INSUMOS | modo: PRODUÇÃO ====="


def _pipe(data: bytes):
    """Como o Popen do worker abre o pipe do robô."""
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="surrogateescape", newline=None)


class DecodificacaoTests(unittest.TestCase):
    def test_linha_utf8_nao_muda(self):
        self.assertEqual(oe.decode_robot_line("Etapa 1 de 3: Baixando relatório do Salesforce"), "Etapa 1 de 3: Baixando relatório do Salesforce")

    def test_linha_ascii_nao_muda(self):
        self.assertEqual(oe.decode_robot_line("INFO | tudo certo"), "INFO | tudo certo")

    def test_linha_em_cp1252_volta_com_os_acentos(self):
        lida = _pipe((TEXTO + "\n").encode("cp1252")).readline()
        self.assertEqual(oe.decode_robot_line(lida.rstrip()), TEXTO)

    def test_utf8_e_cp1252_na_mesma_saida_cada_linha_pelo_seu_jeito(self):
        dados = "Relatório lido: 47 linhas\n".encode("utf-8") + "Gravação concluída\n".encode("cp1252") + b"sem acento\n"
        pipe = _pipe(dados)
        saida = [oe.decode_robot_line(pipe.readline().rstrip()) for _ in range(3)]
        self.assertEqual(saida, ["Relatório lido: 47 linhas", "Gravação concluída", "sem acento"])

    def test_nunca_sobra_caractere_escondido_que_quebre_o_envio(self):
        for bruto in (b"\xff\xfe\x81 abc \xed", b"\x80\x81\x8d\x8f\x90\x9d", "ação".encode("cp1252") + b"\xc3"):
            linha = oe.decode_robot_line(_pipe(bruto + b"\n").readline().rstrip())
            linha.encode("utf-8")  # não pode levantar UnicodeEncodeError (o envio faz JSON em UTF-8)

    def test_qualquer_coisa_estranha_devolve_texto_sem_levantar(self):
        self.assertEqual(oe.decode_robot_line(""), "")


class LeitorDoWorkerTests(unittest.TestCase):
    def _le_de_um_processo(self, codigo: str) -> list[str]:
        processo = subprocess.Popen(
            [sys.executable, "-c", codigo],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors=te.ROBOT_OUTPUT_ERRORS,  # o mesmo que o worker usa no Popen do robô
            bufsize=1,
        )
        fila: queue.Queue = queue.Queue()
        te._reader_thread(processo.stdout, fila, "stdout")
        processo.wait(timeout=20)
        processo.stderr.close()
        itens = []
        while not fila.empty():
            itens.append(fila.get_nowait())
        return [linha for _nome, linha in itens]

    def test_processo_real_escrevendo_em_cp1252_chega_com_acentos(self):
        codigo = f"import sys; sys.stdout.buffer.write({(TEXTO + chr(10)).encode('cp1252')!r}); sys.stdout.flush()"
        self.assertEqual(self._le_de_um_processo(codigo), [TEXTO])

    def test_processo_real_escrevendo_em_utf8_continua_igual(self):
        codigo = f"import sys; sys.stdout.buffer.write({(TEXTO + chr(10)).encode('utf-8')!r}); sys.stdout.flush()"
        self.assertEqual(self._le_de_um_processo(codigo), [TEXTO])

    def test_o_leitor_continua_entregando_todas_as_linhas_em_ordem(self):
        codigo = (
            "import sys\n"
            "for i in range(5):\n"
            "    sys.stdout.buffer.write(('linha %d: Ação\\n' % i).encode('cp1252'))\n"
            "sys.stdout.flush()\n"
        )
        self.assertEqual(self._le_de_um_processo(codigo), [f"linha {i}: Ação" for i in range(5)])


if __name__ == "__main__":
    unittest.main()
