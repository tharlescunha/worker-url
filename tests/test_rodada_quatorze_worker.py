"""Top 10 do revisor (worker): AU2 caixa de saída do fim de task, SG2 limpeza de arquivos de task, UX7 saúde da máquina."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.exceptions import ApiRequestError, AuthenticationError, ForbiddenError
from app.runtime import machine_health, outbox, robot_guard
from app.runtime.task_client import TaskApiClient

LOGGER = logging.getLogger("test-rodada-14")


class FakeHttp:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def post(self, path, payload):
        self.calls.append((path, payload))
        if self.error is not None:
            raise self.error
        return {"ok": True}


def _api(http):
    return TaskApiClient(client=http, runner_uuid="u", runner_token="t")


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "outbox"
        patcher = mock.patch.object(outbox, "OUTBOX_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch("app.runtime.task_client.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_falha_de_rede_guarda_o_fim_sem_token_e_nao_levanta(self):
        api = _api(FakeHttp(ApiRequestError("Erro POST http://x: timeout")))
        out = api.finish_task(7, "finished", "ok")
        self.assertTrue(out["queued"])
        saved = json.loads((self.dir / "finish_7.json").read_text(encoding="utf-8"))
        self.assertEqual("finished", saved["payload"]["status"])
        self.assertNotIn("token", saved["payload"])
        self.assertNotIn("uuid", saved["payload"])

    def test_http_5xx_tambem_guarda(self):
        api = _api(FakeHttp(ApiRequestError("HTTP 502: bad gateway")))
        self.assertTrue(api.finish_task(8, "finished")["queued"])

    def test_recusa_do_backend_nao_guarda(self):
        for error in (ApiRequestError("HTTP 409: ja finalizada"), ForbiddenError("HTTP 403: x"), AuthenticationError("nao autorizado")):
            api = _api(FakeHttp(error))
            with self.assertRaises(type(error)):
                api.finish_task(9, "finished")
        self.assertEqual(0, outbox.pending())

    def test_reenvia_no_batimento_e_apaga_quando_aceito(self):
        _api(FakeHttp(ApiRequestError("Erro POST: caiu"))).finish_task(10, "finished", "ok", items_processed=3)
        self.assertEqual(1, outbox.pending())
        sem_rede = _api(FakeHttp(ApiRequestError("Erro POST: ainda caido")))
        self.assertEqual(0, sem_rede.flush_outbox())
        self.assertEqual(1, outbox.pending())  # continua guardado
        http = FakeHttp()
        self.assertEqual(1, _api(http).flush_outbox())
        self.assertEqual(0, outbox.pending())
        path, body = http.calls[0]
        self.assertTrue(path.endswith("/10/finish"))
        self.assertEqual("t", body["token"])  # credencial entra só no envio
        self.assertEqual(3, body["items_processed"])

    def test_backend_que_recusa_o_reenvio_descarta(self):
        _api(FakeHttp(ApiRequestError("Erro POST: caiu"))).finish_task(11, "finished")
        _api(FakeHttp(ApiRequestError("HTTP 400: invalido"))).flush_outbox()
        self.assertEqual(0, outbox.pending())

    def test_muito_antigo_e_descartado_e_arquivo_ruim_nao_trava(self):
        self.dir.mkdir(parents=True)
        (self.dir / "finish_1.json").write_text(json.dumps({"task_id": 1, "queued_at": time.time() - 4 * 24 * 3600, "payload": {}}))
        (self.dir / "finish_2.json").write_text("{lixo")
        http = FakeHttp()
        self.assertEqual(0, _api(http).flush_outbox())
        self.assertEqual(0, outbox.pending())
        self.assertEqual([], http.calls)

    def test_desligar_pela_variavel_volta_ao_comportamento_antigo(self):
        with mock.patch.dict(os.environ, {"ORKAFLOW_FINISH_OUTBOX": "0"}):
            with self.assertRaises(ApiRequestError):
                _api(FakeHttp(ApiRequestError("Erro POST: caiu"))).finish_task(12, "finished")
        self.assertEqual(0, outbox.pending())


class StaleTaskFilesTests(unittest.TestCase):
    def test_apaga_so_o_antigo_de_task(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            old, new, other = folder / "task_5.json", folder / "task_6.json", folder / "outro.txt"
            for f in (old, new, other):
                f.write_text("x")
            past = time.time() - 3600
            os.utime(old, (past, past))
            os.utime(other, (past, past))
            self.assertEqual(1, robot_guard.cleanup_stale_task_files(LOGGER, directory=folder))
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            self.assertTrue(other.exists())

    def test_pasta_inexistente_nao_levanta(self):
        self.assertEqual(0, robot_guard.cleanup_stale_task_files(LOGGER, directory=Path("Z:/nao/existe")))


class MachineHealthTests(unittest.TestCase):
    def test_snapshot_tem_disco_inicio_e_chaves(self):
        snap = machine_health.snapshot()
        self.assertIn("worker_started_at", snap)
        self.assertGreater(snap.get("disk_total_gb", 0), 0)
        self.assertIn("caixa_de_saida", snap["optional_flags"])

    def test_heartbeat_envia_saude_so_com_valores(self):
        http = FakeHttp()
        _api(http).heartbeat(ip="1.1.1.1", health={"disk_free_gb": 10.0, "optional_flags": "", "worker_started_at": None})
        body = http.calls[0][1]
        self.assertEqual(10.0, body["disk_free_gb"])
        self.assertNotIn("worker_started_at", body)


if __name__ == "__main__":
    unittest.main()


class TransientRejectionTests(unittest.TestCase):
    def test_408_425_429_ficam_guardados_e_outros_4xx_nao(self):
        for text in ("HTTP 408: x", "HTTP 425: x", "HTTP 429: limite"):
            self.assertTrue(outbox.should_queue(ApiRequestError(text)), text)
        for text in ("HTTP 400: x", "HTTP 404: x", "HTTP 409: x", "HTTP 422: x"):
            self.assertFalse(outbox.should_queue(ApiRequestError(text)), text)


class FlushLimitTests(unittest.TestCase):
    def test_um_envio_por_chamada_e_para_na_primeira_falha(self):
        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            for n in (1, 2, 3):
                outbox.enqueue(n, {"status": "finished"}, d)
            sent = []
            self.assertEqual(1, outbox.flush(lambda t, p: sent.append(t), d))
            self.assertEqual(1, len(sent))
            self.assertEqual(2, outbox.pending(d))

            def fail(t, p):
                sent.append(t)
                raise ApiRequestError("Erro POST: caiu")

            sent.clear()
            self.assertEqual(0, outbox.flush(fail, d, max_sends=5))
            self.assertEqual(1, len(sent))  # não insiste nos outros depois da primeira falha
            self.assertEqual(2, outbox.pending(d))

    def test_401_mantem_o_arquivo(self):
        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            outbox.enqueue(5, {"status": "finished"}, d)

            def unauthorized(t, p):
                raise AuthenticationError("expirado")

            outbox.flush(unauthorized, d)
            self.assertEqual(1, outbox.pending(d))
