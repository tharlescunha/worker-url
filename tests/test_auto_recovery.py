"""M2: recuperação automática de tela congelada. Desligada por padrão; reinício do Windows só com opção ligada."""

from __future__ import annotations

import json
import logging
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import auto_recovery as ar

LOGGER = logging.getLogger("test-auto-recovery")
ON = {"enabled": True, "restart_windows": True, "frozen_minutes": 30, "cooldown_hours": 6, "max_restarts_per_day": 1}
HOUR = 3600


class _Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        self.t = ar.FrozenScreenTracker(clock=self.clock)

    def test_counts_how_long_the_digest_stays_the_same_and_restarts_when_it_changes(self):
        self.assertIsNone(self.t.frozen_seconds())
        self.t.observe("a")
        self.clock.now += 60
        self.t.observe("a")
        self.assertEqual(self.t.frozen_seconds(), 60)
        self.clock.now += 60
        self.t.observe("b")
        self.assertEqual(self.t.frozen_seconds(), 0)

    def test_no_recent_sample_means_no_claim(self):
        self.t.observe("a")
        self.clock.now += ar.SAMPLE_MAX_AGE_SECONDS + 1
        self.assertIsNone(self.t.frozen_seconds())

    def test_a_gap_between_tasks_restarts_the_count_even_with_the_same_picture(self):
        self.t.observe("a")
        self.clock.now += 5 * HOUR  # sem tasks (sem prints) por horas
        self.t.observe("a")
        self.assertEqual(self.t.frozen_seconds(), 0)  # não herda 5 horas de "tela parada"


class DecideTests(unittest.TestCase):
    def test_off_by_default_never_acts(self):
        self.assertEqual(ar.decide(dict(ar.DEFAULT_CONFIG), 10 * HOUR, []), "none")
        self.assertEqual(ar.decide({**ON, "enabled": False}, 10 * HOUR, []), "none")
        self.assertEqual(ar.decide({**ON, "restart_windows": False}, 10 * HOUR, []), "none")

    def test_acts_only_after_the_frozen_threshold(self):
        self.assertEqual(ar.decide(ON, None, []), "none")
        self.assertEqual(ar.decide(ON, 29 * 60, []), "none")
        self.assertEqual(ar.decide(ON, 30 * 60, []), "restart_windows")

    def test_cooldown_and_daily_limit(self):
        now = 10_000_000.0
        self.assertEqual(ar.decide(ON, HOUR, [now - 2 * HOUR], now), "none")  # dentro do intervalo de 6 h
        self.assertEqual(ar.decide({**ON, "cooldown_hours": 1, "max_restarts_per_day": 1}, HOUR, [now - 2 * HOUR], now), "none")  # já reiniciou hoje
        self.assertEqual(ar.decide({**ON, "max_restarts_per_day": 2, "cooldown_hours": 1}, HOUR, [now - 2 * HOUR], now), "restart_windows")
        self.assertEqual(ar.decide(ON, HOUR, [now - 30 * HOUR], now), "restart_windows")  # o anterior foi há mais de um dia
        self.assertEqual(ar.decide({**ON, "max_restarts_per_day": 0}, HOUR, [], now), "none")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "auto_recovery.json"

    def test_first_read_creates_the_file_turned_off(self):
        config = ar.load_config(self.path)
        self.assertFalse(config["enabled"])
        self.assertTrue(self.path.exists())
        self.assertFalse(json.loads(self.path.read_text(encoding="utf-8"))["enabled"])

    def test_values_are_clamped_and_only_true_turns_things_on(self):
        self.path.write_text(json.dumps({"enabled": "sim", "restart_windows": 1, "frozen_minutes": 2, "cooldown_hours": 0}), encoding="utf-8")
        config = ar.load_config(self.path)
        self.assertFalse(config["enabled"])  # "sim" não é true
        self.assertFalse(config["restart_windows"])
        self.assertEqual(config["frozen_minutes"], ar.MIN_FROZEN_MINUTES)  # nunca antes de 15 min
        self.assertEqual(config["cooldown_hours"], 1)

    def test_broken_file_falls_back_to_off(self):
        self.path.write_text("{ quebrado", encoding="utf-8")
        self.assertFalse(ar.load_config(self.path)["enabled"])


class CheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        state = Path(self._tmp.name) / "state.json"
        patcher = mock.patch.object(ar, "STATE_FILE", state)
        patcher.start()
        self.addCleanup(patcher.stop)
        # os helpers usam o caminho padrão capturado na definição: troca também os padrões
        for name in ("_read_state", "_write_state"):
            original = getattr(ar, name)
            wrapper = (lambda orig: (lambda *a, **k: orig(*a, **{**k, "path": state}) if "path" not in k else orig(*a, **k)))(original)
            p = mock.patch.object(ar, name, wrapper)
            p.start()
            self.addCleanup(p.stop)
        self.clock = _Clock()
        self.tracker = ar.FrozenScreenTracker(clock=self.clock)
        self.events = mock.Mock()
        self.shutdown = mock.Mock(return_value=True)

    def _freeze(self, minutes):
        # um print por minuto, como o worker faz durante a task
        self.tracker.observe("igual")
        for _ in range(minutes):
            self.clock.now += 60
            self.tracker.observe("igual")

    def test_disabled_does_nothing_and_never_calls_shutdown(self):
        self._freeze(120)
        result = ar.check(self.events, LOGGER, config=dict(ar.DEFAULT_CONFIG), tracker_obj=self.tracker, run_shutdown=self.shutdown)
        self.assertEqual(result, "none")
        self.shutdown.assert_not_called()

    def test_frozen_machine_with_option_on_warns_then_restarts_once(self):
        self._freeze(45)
        result = ar.check(self.events, LOGGER, config=ON, tracker_obj=self.tracker, run_shutdown=self.shutdown)
        self.assertEqual(result, "restart_windows")
        self.shutdown.assert_called_once()
        self.events.report.assert_called_once()
        self.assertEqual(self.events.report.call_args.args[0], "auto_restart")
        # na volta seguinte (antes de reiniciar de fato) não repete: cooldown
        again = ar.check(self.events, LOGGER, config=ON, tracker_obj=self.tracker, run_shutdown=self.shutdown)
        self.assertEqual(again, "none")
        self.shutdown.assert_called_once()

    def test_not_frozen_long_enough_does_nothing(self):
        self._freeze(10)
        self.assertEqual(ar.check(self.events, LOGGER, config=ON, tracker_obj=self.tracker, run_shutdown=self.shutdown), "none")
        self.shutdown.assert_not_called()

    def test_failure_never_raises(self):
        self._freeze(60)
        self.shutdown.side_effect = RuntimeError("x")
        self.assertEqual(ar.check(self.events, LOGGER, config=ON, tracker_obj=self.tracker, run_shutdown=self.shutdown), "none")


if __name__ == "__main__":
    unittest.main()
