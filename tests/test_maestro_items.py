"""P1: maestro.item -> worker junta os itens e envia em lotes; nada derruba a task."""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "maestro"))

from app.runtime import maestro_events as me
from app.runtime import task_executor as te

LOGGER = logging.getLogger("test-items")


def _line(ref, status="success", message=None):
    return "MAESTRO " + json.dumps({"type": "item", "ref": ref, "status": status, "message": message})


class WorkerSideTests(unittest.TestCase):
    def test_item_lines_are_collected_and_not_logged(self):
        state = me.MaestroState()
        handled = me.handle_line(state, _line("PED-1", "business_error", "Cliente bloqueado"))
        self.assertEqual(handled, ("info", "", False))
        self.assertEqual(state.items, [{"ref": "PED-1", "status": "business_error", "message": "Cliente bloqueado"}])
        self.assertTrue(state.used)

    def test_unknown_status_and_empty_ref(self):
        state = me.MaestroState()
        me.handle_line(state, _line("X", "ok??"))
        me.handle_line(state, _line("", "success"))
        self.assertEqual([i["status"] for i in state.items], ["system_error"])

    def test_cap_per_task(self):
        state = me.MaestroState()
        for i in range(me.MAX_ITEMS_PER_TASK + 3):
            me.handle_line(state, _line(str(i)))
        self.assertEqual(len(state.items), me.MAX_ITEMS_PER_TASK)
        self.assertEqual(state.items_dropped, 3)


class SendingTests(unittest.TestCase):
    def _state(self, n):
        state = me.MaestroState()
        for i in range(n):
            me.handle_line(state, _line(str(i)))
        return state

    def test_sends_full_batches_during_the_run_and_the_rest_at_the_end(self):
        api, state = mock.Mock(), self._state(250)
        te._send_maestro_items_if_new(state, api, 1, LOGGER)
        self.assertEqual([len(c.args[1]) for c in api.send_items.call_args_list], [100, 100])
        te._send_maestro_items_if_new(state, api, 1, LOGGER, force=True)
        self.assertEqual(api.send_items.call_args_list[-1].args[1][0]["ref"], "200")
        self.assertEqual(state.items_sent, 250)

    def test_few_items_wait_for_the_end(self):
        api, state = mock.Mock(), self._state(5)
        te._send_maestro_items_if_new(state, api, 1, LOGGER)
        api.send_items.assert_not_called()
        te._send_maestro_items_if_new(state, api, 1, LOGGER, force=True)
        api.send_items.assert_called_once()

    def test_failure_never_raises_keeps_items_and_backs_off(self):
        api, state = mock.Mock(), self._state(120)
        api.send_items.side_effect = RuntimeError("404")
        te._send_maestro_items_if_new(state, api, 1, LOGGER)
        self.assertEqual(state.items_sent, 0)
        te._send_maestro_items_if_new(state, api, 1, LOGGER)  # dentro do recuo: nem tenta
        self.assertEqual(api.send_items.call_count, 1)
        api.send_items.side_effect = None
        te._send_maestro_items_if_new(state, api, 1, LOGGER, force=True)  # no fim tenta de novo
        self.assertEqual(state.items_sent, 120)

    def test_no_state_or_no_items_is_a_noop(self):
        api = mock.Mock()
        te._send_maestro_items_if_new(None, api, 1, LOGGER, force=True)
        te._send_maestro_items_if_new(me.MaestroState(), api, 1, LOGGER, force=True)
        api.send_items.assert_not_called()


class MaestroLibTests(unittest.TestCase):
    def test_item_emits_the_event_and_clamps_status(self):
        from maestro import Maestro

        with mock.patch.dict(os.environ, {}, clear=False):
            m = Maestro()
            m._hello_sent = True
            buf = io.StringIO()
            with redirect_stdout(buf):
                m.item("PED-9", "business_error", "Sem estoque")
                m.item("PED-10", "qualquer")
            lines = [l for l in buf.getvalue().splitlines() if l.startswith("MAESTRO ")]
            events = [json.loads(l[len("MAESTRO "):]) for l in lines if '"item"' in l]
            self.assertEqual([(e["ref"], e["status"]) for e in events], [("PED-9", "business_error"), ("PED-10", "system_error")])


if __name__ == "__main__":
    unittest.main()
