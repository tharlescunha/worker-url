"""Logs da task em lote (dez/2026). Rodar com:

    venv\\Scripts\\python.exe -m unittest tests.test_task_log_batch -v

Antes cada linha era uma chamada ao backend (cerca de 2 s) e a task ficava "rodando" até as linhas acabarem. Agora o que
está na fila vai junto numa chamada só; backend antigo (404/405) volta ao envio por linha, e 422 reenvia por linha.
"""
from __future__ import annotations

import logging
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.exceptions import ApiRequestError  # noqa: E402
from app.runtime import task_executor as te  # noqa: E402


class FakeApi:
    def __init__(self, batch_error: Exception | None = None, line_error: Exception | None = None, delay: float = 0.0):
        self.batch_error = batch_error
        self.line_error = line_error
        self.delay = delay
        self.batches: list[list[dict]] = []
        self.lines: list[dict] = []

    def send_logs_batch(self, task_id, lines):
        if self.delay:
            time.sleep(self.delay)
        if self.batch_error:
            raise self.batch_error
        self.batches.append(list(lines))
        return {"received": len(lines)}

    def send_log(self, **kwargs):
        if self.line_error:
            raise self.line_error
        self.lines.append(kwargs)
        return {}


def make_sender(api) -> te.AsyncTaskLogSender:
    logger = logging.getLogger("test-task-log-batch")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    return te.AsyncTaskLogSender(api=api, task_id=1, logger=logger)


def fill(sender, count, start=0):
    for i in range(start, start + count):
        sender.enqueue(level="info", message=f"linha {i}", error_type=None, sequence_number=i)


class TaskLogBatchTests(unittest.TestCase):
    def test_lines_waiting_in_the_queue_go_in_one_call(self):
        api = FakeApi()
        sender = make_sender(api)
        fill(sender, 30)
        sender.start()
        sender.close()
        sent = [line for batch in api.batches for line in batch]
        self.assertEqual([line["sequence_number"] for line in sent], list(range(30)))
        self.assertEqual(len(api.batches), 1)
        self.assertEqual(api.lines, [])
        self.assertEqual(sender.failed_count, 0)

    def test_a_big_burst_is_split_in_batches_of_the_limit_in_order(self):
        api = FakeApi()
        sender = make_sender(api)
        fill(sender, 250)
        sender.start()
        sender.close()
        self.assertEqual([len(b) for b in api.batches], [100, 100, 50])
        sent = [line["sequence_number"] for batch in api.batches for line in batch]
        self.assertEqual(sent, list(range(250)))

    def test_each_line_carries_the_time_the_robot_wrote_it(self):
        api = FakeApi()
        sender = make_sender(api)
        fill(sender, 2)
        sender.start()
        sender.close()
        for line in api.batches[0]:
            self.assertIn("logged_at", line)
            self.assertTrue(line["logged_at"].endswith("+00:00"))

    def test_old_backend_404_falls_back_to_one_line_per_call_and_stays_there(self):
        api = FakeApi(batch_error=ApiRequestError("HTTP 404: Not Found"))
        sender = make_sender(api)
        fill(sender, 5)
        sender.start()
        sender.close()
        self.assertEqual([line["sequence_number"] for line in api.lines], [0, 1, 2, 3, 4])
        self.assertFalse(sender.batch_supported)
        self.assertEqual(sender.failed_count, 0)

        # Linhas que chegam depois já vão direto por linha, sem tentar o lote de novo.
        sender2 = make_sender(api)
        sender2.batch_supported = False
        fill(sender2, 2, start=10)
        sender2.start()
        sender2.close()
        self.assertEqual([line["sequence_number"] for line in api.lines][-2:], [10, 11])

    def test_422_resends_line_by_line_but_keeps_using_batches(self):
        api = FakeApi(batch_error=ApiRequestError("HTTP 422: campo inválido"))
        sender = make_sender(api)
        fill(sender, 3)
        sender.start()
        sender.close()
        self.assertEqual(len(api.lines), 3)
        self.assertTrue(sender.batch_supported)

    def test_other_errors_count_as_failed_without_stopping_the_sender(self):
        api = FakeApi(batch_error=ApiRequestError("HTTP 500: erro"))
        sender = make_sender(api)
        fill(sender, 4)
        sender.start()
        sender.close()
        self.assertEqual(sender.failed_count, 4)
        self.assertEqual(api.lines, [])

        api.batch_error = None
        fill(sender2 := make_sender(api), 2)
        sender2.start()
        sender2.close()
        self.assertEqual(sum(len(b) for b in api.batches), 2)

    def test_lines_that_arrive_while_a_call_is_in_flight_go_together_in_the_next(self):
        """É o ganho principal: com o envio lento, 40 linhas custam poucas chamadas, não 40."""
        api = FakeApi(delay=0.15)
        sender = make_sender(api)
        sender.start()
        for i in range(40):
            sender.enqueue(level="info", message=f"l{i}", error_type=None, sequence_number=i)
            time.sleep(0.01)
        sender.close()
        sent = [line["sequence_number"] for batch in api.batches for line in batch]
        self.assertEqual(sent, list(range(40)))
        self.assertLess(len(api.batches), 10)


if __name__ == "__main__":
    unittest.main()
