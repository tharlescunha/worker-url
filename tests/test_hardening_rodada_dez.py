"""Correcoes da revisao independente de 08/12/2026: gravacao simultanea do runner.json, troca de token com disco recusando,
segunda tentativa de reservar a fila."""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import BaseModel

from app.core import json_store
from app.runtime import task_executor, token_rotation


class Dummy(BaseModel):
    n: int = 0
    texto: str = ""


class JsonStoreTests(unittest.TestCase):
    def test_gravacoes_simultaneas_nao_se_atropelam_nem_deixam_tmp(self):
        with TemporaryDirectory() as d:
            alvo = Path(d) / "x.json"
            erros = []

            def gravar(i):
                try:
                    for k in range(40):
                        json_store.save_model(alvo, Dummy(n=i * 100 + k, texto="a" * 2000))
                except Exception as exc:  # noqa: BLE001
                    erros.append(exc)

            ts = [threading.Thread(target=gravar, args=(i,)) for i in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual([], erros)
            self.assertIsNotNone(json_store.load_model(alvo, Dummy))
            self.assertEqual([], [p.name for p in Path(d).iterdir() if p.name.endswith(".tmp")])

    def test_falha_ao_gravar_limpa_o_tmp(self):
        with TemporaryDirectory() as d:
            alvo = Path(d) / "x.json"
            with mock.patch("os.replace", side_effect=OSError("antivirus")):
                with self.assertRaises(OSError):
                    json_store.save_model(alvo, Dummy())
            self.assertEqual([], list(Path(d).iterdir()))


class PromoteTests(unittest.TestCase):
    def test_disco_recusando_deixa_a_memoria_como_estava(self):
        runner = mock.Mock(runner_token="atual", runner_token_next="proximo")
        with mock.patch.object(token_rotation, "save_model", side_effect=OSError("disco cheio")):
            with self.assertRaises(OSError):
                token_rotation._promote(runner, "proximo")
        self.assertEqual(("atual", "proximo"), (runner.runner_token, runner.runner_token_next))

    def test_sucesso_promove(self):
        runner = mock.Mock(runner_token="atual", runner_token_next="proximo")
        with mock.patch.object(token_rotation, "save_model"):
            token_rotation._promote(runner, "proximo")
        self.assertEqual(("proximo", None), (runner.runner_token, runner.runner_token_next))


class QueueClaimRetryTests(unittest.TestCase):
    def test_tenta_de_novo_uma_vez_e_segue_sem_fila_se_falhar_de_novo(self):
        api = mock.Mock()
        api.claim_queue_items.side_effect = [RuntimeError("timeout"), {"items": []}]
        self.assertIsNone(task_executor._prepare_queue_file(api, 7, mock.Mock()))
        self.assertEqual(2, api.claim_queue_items.call_count)
        api2 = mock.Mock()
        api2.claim_queue_items.side_effect = RuntimeError("fora")
        self.assertIsNone(task_executor._prepare_queue_file(api2, 7, mock.Mock()))
        self.assertEqual(2, api2.claim_queue_items.call_count)

    def test_segunda_tentativa_entrega_os_itens(self):
        api = mock.Mock()
        api.claim_queue_items.side_effect = [RuntimeError("timeout"), {"items": [{"ref": "A", "payload": {"v": 1}}]}]
        with TemporaryDirectory() as d, mock.patch.object(task_executor, "TMP_DIR", Path(d)), \
             mock.patch.object(task_executor, "_send_worker_task_log"):
            path = task_executor._prepare_queue_file(api, 9, mock.Mock())
            self.assertIsNotNone(path)
            self.assertIn('"A"', path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
