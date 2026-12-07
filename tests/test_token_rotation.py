"""S10: troca do token da máquina no worker (etapa guardada em disco, idempotente, nunca deixa a máquina sem token)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import token_protection as tp
from app.core.config_models import RunnerData
from app.core.json_store import load_model
from app.runtime import token_rotation as tr


def _runner(token="atual-123", nxt=None):
    return RunnerData(
        id=1, uuid="u", name="n", label="l", host_name="h", ip="1.1.1.1", os_name="Windows",
        os_version="10", cpu_arch="AMD64", memory_total=1, runner_token=token, runner_token_next=nxt,
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.file = Path(self.tmp.name) / "runner.json"
        self.patches = [
            mock.patch.object(tr, "RUNNER_FILE", self.file),
            mock.patch.object(tp, "protection_enabled", return_value=False),
            mock.patch.object(tr.self_update, "under_supervisor", return_value=True),
        ]
        for p in self.patches:
            p.start()
        tr._requested = False
        tr._next_attempt = 0.0
        self.client = mock.Mock()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _disk(self):
        return json.loads(self.file.read_text(encoding="utf-8"))


class RotateTests(Base):
    def test_nothing_happens_without_request_or_with_active_tasks(self):
        runner = _runner()
        self.assertFalse(tr.rotate_if_idle(self.client, runner, 0))
        tr.on_heartbeat_response({"rotate_token": True})
        self.assertFalse(tr.rotate_if_idle(self.client, runner, 1))
        self.client.post.assert_not_called()

    def test_success_stages_sends_with_current_token_then_promotes_and_asks_to_exit(self):
        runner = _runner()
        tr.on_heartbeat_response({"rotate_token": True})
        self.assertTrue(tr.rotate_if_idle(self.client, runner, 0))
        path, body = self.client.post.call_args[0]
        self.assertEqual(path, tr.ROTATE_PATH)
        self.assertEqual((body["uuid"], body["token"]), ("u", "atual-123"))
        self.assertGreaterEqual(len(body["new_token"]), 32)
        disk = self._disk()
        self.assertEqual(disk["runner_token"], body["new_token"])
        self.assertIsNone(disk["runner_token_next"])

    def test_failure_keeps_the_current_token_staged_in_disk_and_backs_off(self):
        runner = _runner()
        tr.on_heartbeat_response({"rotate_token": True})
        self.client.post.side_effect = RuntimeError("sem rede")
        self.assertFalse(tr.rotate_if_idle(self.client, runner, 0))
        self.assertEqual(runner.runner_token, "atual-123")
        self.assertIsNotNone(self._disk()["runner_token_next"])  # etapa guardada para concluir na partida
        self.client.post.reset_mock()
        self.assertFalse(tr.rotate_if_idle(self.client, runner, 0))  # espera antes de tentar de novo
        self.client.post.assert_not_called()

    def test_resposta_perdida_com_servidor_ja_trocado_e_confirmada_na_hora(self):
        runner = _runner()
        tr.on_heartbeat_response({"rotate_token": True})
        self.client.post.side_effect = [RuntimeError("resposta perdida"), {"ok": True, "already_rotated": True}]
        self.assertTrue(tr.rotate_if_idle(self.client, runner, 0))  # confirmou com o token novo: sai para reabrir
        novo = runner.runner_token
        self.assertNotEqual(novo, "atual-123")
        self.assertEqual(self._disk()["runner_token"], novo)
        segunda = self.client.post.call_args_list[1][0][1]
        self.assertEqual((segunda["token"], segunda["new_token"]), (novo, novo))

    def test_unsupervised_worker_ignores_the_request(self):
        tr.on_heartbeat_response({"rotate_token": True})
        with mock.patch.object(tr.self_update, "under_supervisor", return_value=False):
            self.assertFalse(tr.rotate_if_idle(self.client, _runner(), 0))
        self.client.post.assert_not_called()


class StartupRecoveryTests(Base):
    def test_no_pending_does_nothing(self):
        tr.finish_pending_on_startup(self.client, _runner())
        self.client.post.assert_not_called()

    def test_pending_is_confirmed_with_current_token_and_promoted(self):
        runner = _runner(nxt="novo-456")
        tr.finish_pending_on_startup(self.client, runner)
        self.assertEqual(self.client.post.call_args[0][1]["token"], "atual-123")
        self.assertEqual((runner.runner_token, runner.runner_token_next), ("novo-456", None))
        self.assertEqual(load_model(self.file, RunnerData).runner_token, "novo-456")

    def test_if_current_no_longer_works_the_new_one_is_tried(self):
        runner = _runner(nxt="novo-456")
        self.client.post.side_effect = [RuntimeError("401"), {"ok": True}]
        tr.finish_pending_on_startup(self.client, runner)
        self.assertEqual(self.client.post.call_args[0][1]["token"], "novo-456")
        self.assertEqual(runner.runner_token, "novo-456")

    def test_if_both_fail_the_current_token_stays_in_use(self):
        runner = _runner(nxt="novo-456")
        self.client.post.side_effect = RuntimeError("sem rede")
        tr.finish_pending_on_startup(self.client, runner)
        self.assertEqual((runner.runner_token, runner.runner_token_next), ("atual-123", "novo-456"))


if __name__ == "__main__":
    unittest.main()
