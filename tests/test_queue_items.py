"""P6: itens da fila de entrada reservados ao iniciar a task, entregues ao robô em arquivo; nada derruba a task."""

from __future__ import annotations

import json
import logging
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "maestro"))

from app.runtime import task_executor as te

LOGGER = logging.getLogger("test-queue")


class PrepareQueueFileTests(unittest.TestCase):
    def test_writes_ref_and_payload_and_logs(self):
        with TemporaryDirectory() as d, mock.patch.object(te, "TMP_DIR", Path(d)), \
             mock.patch.object(te, "_send_worker_task_log") as log:
            api = mock.Mock()
            api.claim_queue_items.return_value = {"items": [{"id": 1, "ref": "PED-1", "payload": {"a": 1}, "status": "processing"}]}
            path = te._prepare_queue_file(api, 7, LOGGER)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [{"ref": "PED-1", "payload": {"a": 1}}])
            log.assert_called_once()

    def test_empty_queue_returns_none_and_writes_nothing(self):
        with TemporaryDirectory() as d, mock.patch.object(te, "TMP_DIR", Path(d)):
            api = mock.Mock()
            api.claim_queue_items.return_value = {"items": []}
            self.assertIsNone(te._prepare_queue_file(api, 7, LOGGER))
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_backend_error_or_old_backend_means_no_queue(self):
        api = mock.Mock()
        api.claim_queue_items.side_effect = RuntimeError("404")
        self.assertIsNone(te._prepare_queue_file(api, 7, LOGGER))


class MaestroQueueTests(unittest.TestCase):
    def _maestro(self):
        from maestro import Maestro

        m = Maestro.__new__(Maestro)
        m.producao = True
        return m

    def test_reads_items_and_skips_garbage(self):
        with TemporaryDirectory() as d:
            f = Path(d) / "q.json"
            f.write_text(json.dumps([{"ref": "A", "payload": {"x": 1}}, {"payload": 1}, "lixo"]), encoding="utf-8")
            with mock.patch.dict(os.environ, {"ORKAFLOW_QUEUE_FILE": str(f)}):
                self.assertEqual(self._maestro().queue, [{"ref": "A", "payload": {"x": 1}}])

    def test_no_env_missing_or_broken_file_gives_empty_list(self):
        with TemporaryDirectory() as d:
            broken = Path(d) / "b.json"
            broken.write_text("{ quebrado", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ORKAFLOW_QUEUE_FILE", None)
                self.assertEqual(self._maestro().queue, [])
            for value in (str(Path(d) / "nao-existe.json"), str(broken)):
                with mock.patch.dict(os.environ, {"ORKAFLOW_QUEUE_FILE": value}):
                    self.assertEqual(self._maestro().queue, [])


if __name__ == "__main__":
    unittest.main()
