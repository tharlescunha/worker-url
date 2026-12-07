"""D4: espera longa opcional na busca de task (desligada por padrão; só ocioso; só no último modo)."""
import json
import tempfile
import unittest
from pathlib import Path

from app.runtime import long_poll
from app.runtime.main import fetch_next_task
from app.runtime.task_client import TaskApiClient


class FakeApi:
    def __init__(self, achar_em=None):
        self.chamadas = []
        self.achar_em = achar_em

    def next_task(self, mode, wait=0):
        self.chamadas.append((mode, wait))
        return {"found": mode == self.achar_em}


class LongPollWorkerTest(unittest.TestCase):
    def _arquivo(self, conteudo=None):
        pasta = Path(tempfile.mkdtemp())
        p = pasta / "cfg" / "long_poll.json"
        if conteudo is not None:
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps(conteudo), encoding="utf-8")
        return p

    def test_ausente_cria_desligado(self):
        p = self._arquivo()
        self.assertEqual(0, long_poll.wait_seconds(p))
        self.assertIs(False, json.loads(p.read_text(encoding="utf-8"))["enabled"])

    def test_ligado_usa_wait_com_teto(self):
        self.assertEqual(15, long_poll.wait_seconds(self._arquivo({"enabled": True})))
        self.assertEqual(7, long_poll.wait_seconds(self._arquivo({"enabled": True, "wait_seconds": 7})))
        self.assertEqual(long_poll.MAX_WAIT_SECONDS, long_poll.wait_seconds(self._arquivo({"enabled": True, "wait_seconds": 999})))

    def test_so_true_liga_e_erro_desliga(self):
        self.assertEqual(0, long_poll.wait_seconds(self._arquivo({"enabled": "true"})))
        self.assertEqual(0, long_poll.wait_seconds(self._arquivo({"enabled": False})))
        p = self._arquivo({})
        p.write_text("{quebrado", encoding="utf-8")
        self.assertEqual(0, long_poll.wait_seconds(p))

    def test_espera_so_no_ultimo_modo(self):
        api = FakeApi()
        fetch_next_task(api, ["foreground", "background"], 15)
        self.assertEqual([("foreground", 0), ("background", 15)], api.chamadas)

    def test_achou_no_primeiro_nao_chama_o_segundo(self):
        api = FakeApi(achar_em="foreground")
        self.assertTrue(fetch_next_task(api, ["foreground", "background"], 15)["found"])
        self.assertEqual([("foreground", 0)], api.chamadas)

    def test_sem_wait_nada_muda(self):
        api = FakeApi()
        fetch_next_task(api, ["background"])
        self.assertEqual([("background", 0)], api.chamadas)

    def test_payload_so_leva_wait_quando_pedido(self):
        enviados = []

        class C:
            def post(self, path, payload):
                enviados.append(payload)
                return {"found": False}

        api = TaskApiClient.__new__(TaskApiClient)
        api.client = C()
        api._auth_payload = lambda: {"uuid": "u", "token": "t"}
        api.next_task("background")
        api.next_task("background", 12)
        self.assertNotIn("wait_seconds", enviados[0])
        self.assertEqual(12, enviados[1]["wait_seconds"])


if __name__ == "__main__":
    unittest.main()
