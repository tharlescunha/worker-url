"""Pool de credenciais no worker: reserva com espera, renovação, confirmação do fim e entrega pelo caminho de sempre."""

from __future__ import annotations

import json
import logging
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import container_runtime, credential_pool  # noqa: E402
from app.runtime.task_client import TaskApiClient  # noqa: E402
from app.runtime.task_executor import CredentialResolution, _resolve_parameter_for_execution  # noqa: E402

LOG = logging.getLogger("test-pool")


class FakeApi:
    def __init__(self, found_after=0):
        self.found_after = found_after
        self.acquire_calls = []
        self.renews = 0
        self.confirmed = []
        self.resolve_calls = []

    def acquire_pool_credential(self, **kwargs):
        self.acquire_calls.append(kwargs)
        if len(self.acquire_calls) > self.found_after:
            return {"found": True, "credential_id": 7, "pool_id": 1}
        return {"found": False, "credential_id": None, "pool_id": 1}

    def renew_pool_lease(self, task_id):
        self.renews += 1
        return {"changed": 1}

    def confirm_pool_released(self, task_id):
        self.confirmed.append(task_id)
        return {"changed": 1}

    def resolve_credential(self, credential_id, keys=None, task_id=None):
        self.resolve_calls.append((credential_id, keys, task_id))
        return {"dados_acesso": {"usuario": "robo.01", "senha": "senha-de-teste-123"}}


class AcquireTests(unittest.TestCase):
    def test_by_system_name_and_by_numeric_id(self):
        api = FakeApi()
        self.assertEqual(credential_pool.acquire(api, 5, "SAP Fiori", LOG), 7)
        self.assertEqual(api.acquire_calls[-1], {"task_id": 5, "system": "SAP Fiori"})
        credential_pool.acquire(api, 5, 3, LOG)
        self.assertEqual(api.acquire_calls[-1], {"task_id": 5, "pool_id": 3})
        credential_pool.acquire(api, 5, "4", LOG)
        self.assertEqual(api.acquire_calls[-1], {"task_id": 5, "pool_id": 4})

    def test_waits_for_a_free_user_without_sleeping_for_real(self):
        api = FakeApi(found_after=2)
        sleeps = []
        result = credential_pool.acquire(api, 5, "SAP", LOG, wait=60, sleep=sleeps.append, clock=lambda: 0)
        self.assertEqual(result, 7)
        self.assertEqual(sleeps, [credential_pool.POLL_SECONDS] * 2)

    def test_gives_up_with_a_clear_message(self):
        api = FakeApi(found_after=10**6)
        ticks = iter(range(0, 10_000, 10))
        with self.assertRaises(credential_pool.PoolUnavailableError) as ctx:
            credential_pool.acquire(api, 5, "SAP", LOG, wait=30, sleep=lambda s: None, clock=lambda: next(ticks))
        self.assertIn("Nenhum usuário livre", str(ctx.exception))

    def test_empty_pool_name_is_refused(self):
        for bad in ("", None, True):
            with self.assertRaises(ValueError):
                credential_pool.acquire(FakeApi(), 5, bad, LOG)

    def test_wait_seconds_reads_the_environment_safely(self):
        with mock.patch.dict("os.environ", {"ORKAFLOW_POOL_WAIT_SECONDS": "45"}):
            self.assertEqual(credential_pool.wait_seconds(), 45)
        with mock.patch.dict("os.environ", {"ORKAFLOW_POOL_WAIT_SECONDS": "abc"}):
            self.assertEqual(credential_pool.wait_seconds(), credential_pool.DEFAULT_WAIT_SECONDS)


class LeaseKeeperAndConfirmTests(unittest.TestCase):
    def test_keeper_renews_and_survives_network_errors(self):
        api = FakeApi()
        calls = []

        def flaky(task_id):
            calls.append(task_id)
            if len(calls) == 1:
                raise RuntimeError("rede")
            api.renews += 1

        api.renew_pool_lease = flaky
        keeper = credential_pool.LeaseKeeper(api, 9, LOG, interval_seconds=0.02)
        keeper.start()
        deadline = threading.Event()
        deadline.wait(0.3)
        keeper.stop()
        self.assertGreaterEqual(len(calls), 2)
        self.assertGreaterEqual(api.renews, 1)

    def test_confirm_only_when_the_container_is_surely_gone(self):
        api = FakeApi()
        self.assertFalse(credential_pool.confirm_released(api, 3, LOG, container_gone=False))
        self.assertEqual(api.confirmed, [])
        self.assertTrue(credential_pool.confirm_released(api, 3, LOG, container_gone=True))
        self.assertEqual(api.confirmed, [3])

    def test_confirm_failure_never_raises(self):
        api = FakeApi()
        api.confirm_pool_released = mock.Mock(side_effect=RuntimeError("backend fora"))
        self.assertFalse(credential_pool.confirm_released(api, 3, LOG, container_gone=True))


class ContainerGoneTests(unittest.TestCase):
    def _run(self, returncode=None, raises=False):
        if raises:
            return mock.patch.object(container_runtime.subprocess, "run", side_effect=OSError("sem podman"))
        return mock.patch.object(
            container_runtime.subprocess, "run", return_value=mock.Mock(returncode=returncode)
        )

    def test_exists_exit_codes(self):
        with self._run(returncode=1):
            self.assertTrue(container_runtime.container_gone("c", engine_name="podman"))
        with self._run(returncode=0):
            self.assertFalse(container_runtime.container_gone("c", engine_name="podman"))
        with self._run(returncode=125):  # erro do engine: dúvida, não libera
            self.assertFalse(container_runtime.container_gone("c", engine_name="podman"))
        with self._run(raises=True):
            self.assertFalse(container_runtime.container_gone("c", engine_name="podman"))


class ClientTests(unittest.TestCase):
    def test_paths_and_payloads(self):
        http = mock.Mock()
        client = TaskApiClient(client=http, runner_uuid="u", runner_token="t")
        client.acquire_pool_credential(task_id=4, system="SAP")
        path, payload = http.post.call_args.args
        self.assertEqual(path, "/api/v1/worker/credential-pools/acquire")
        self.assertEqual(payload, {"uuid": "u", "token": "t", "task_id": 4, "system": "SAP"})
        client.renew_pool_lease(4)
        self.assertEqual(http.post.call_args.args[0], "/api/v1/worker/credential-pools/tasks/4/renew")
        client.confirm_pool_released(4)
        self.assertEqual(http.post.call_args.args[0], "/api/v1/worker/credential-pools/tasks/4/released")


class DeliveryTests(unittest.TestCase):
    def _param(self, **dados):
        return {
            "parameter_name": "parameters_json",
            "parameter_value": json.dumps({"dados_acesso": dados, "outro": 1}),
        }

    def test_pool_reserves_then_resolves_the_reserved_credential_the_usual_way(self):
        api, resolution = FakeApi(), CredentialResolution()
        out = _resolve_parameter_for_execution(
            self._param(credential_pool="SAP Fiori", itens={"usuario": "", "senha": ""}), api, LOG,
            task_id=11, resolution=resolution,
        )
        self.assertEqual(api.resolve_calls, [(7, ["usuario", "senha"], 11)])
        self.assertEqual(resolution.credential_id, 7)
        self.assertEqual(resolution.pool_task_id, 11)
        delivered = json.loads(out["parameter_value"])
        self.assertEqual(delivered["dados_acesso"], {"usuario": "robo.01", "senha": "senha-de-teste-123"})
        self.assertEqual(delivered["outro"], 1)
        self.assertIn("senha-de-teste-123", resolution.secrets)  # vai para a máscara dos logs

    def test_no_user_free_fails_the_task_but_still_marks_the_release(self):
        resolution = CredentialResolution()
        with mock.patch.object(credential_pool, "wait_seconds", return_value=0):
            with self.assertRaises(RuntimeError) as ctx:
                _resolve_parameter_for_execution(
                    self._param(credential_pool="SAP", itens={"senha": ""}), FakeApi(found_after=10**6), LOG,
                    task_id=11, resolution=resolution,
                )
        self.assertIn("pool de credenciais", str(ctx.exception))
        self.assertEqual(resolution.pool_task_id, 11)  # o fim da task ainda confirma/libera

    def test_without_pool_nothing_changes(self):
        api, resolution = FakeApi(), CredentialResolution()
        _resolve_parameter_for_execution(
            self._param(credential_id=3, itens={"senha": ""}), api, LOG, task_id=11, resolution=resolution
        )
        self.assertEqual(api.acquire_calls, [])
        self.assertIsNone(resolution.pool_task_id)
        self.assertEqual(api.resolve_calls[0][0], 3)

    def test_explicit_credential_id_wins_over_the_pool_key(self):
        api, resolution = FakeApi(), CredentialResolution()
        _resolve_parameter_for_execution(
            self._param(credential_id=3, credential_pool="SAP", itens={"senha": ""}), api, LOG,
            task_id=11, resolution=resolution,
        )
        self.assertEqual(api.acquire_calls, [])
        self.assertIsNone(resolution.pool_task_id)


if __name__ == "__main__":
    unittest.main()
