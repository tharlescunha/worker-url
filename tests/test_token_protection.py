"""S3: runner_token protegido por DPAPI só com a chave ligada; leitura entende os dois formatos; falha = texto."""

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
from app.core.json_store import load_model, save_model


def _runner(token="segredo-123"):
    return RunnerData(
        id=1, uuid="u", name="n", label="l", host_name="h", ip="1.1.1.1", os_name="Windows",
        os_version="10", cpu_arch="AMD64", memory_total=1, runner_token=token,
    )


class FlagTests(unittest.TestCase):
    def test_created_off_and_only_true_turns_on(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "p.json"
            self.assertFalse(tp.protection_enabled(path))
            self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["enabled"])
            path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            self.assertTrue(tp.protection_enabled(path))
            path.write_text(json.dumps({"enabled": "sim"}), encoding="utf-8")
            self.assertFalse(tp.protection_enabled(path))
            path.write_text("{ quebrado", encoding="utf-8")
            self.assertFalse(tp.protection_enabled(path))


class RoundTripTests(unittest.TestCase):
    def _save_load(self, enabled):
        with TemporaryDirectory() as d:
            f = Path(d) / "runner.json"
            with mock.patch.object(tp, "protection_enabled", return_value=enabled):
                save_model(f, _runner())
            raw = json.loads(f.read_text(encoding="utf-8"))["runner_token"]
            return raw, load_model(f, RunnerData).runner_token

    def test_flag_off_keeps_plain_text_exactly_as_before(self):
        raw, loaded = self._save_load(False)
        self.assertEqual((raw, loaded), ("segredo-123", "segredo-123"))

    @unittest.skipUnless(sys.platform == "win32", "DPAPI só existe no Windows")
    def test_flag_on_writes_protected_and_reads_back_the_real_token(self):
        raw, loaded = self._save_load(True)  # DPAPI real, só em memória
        self.assertTrue(raw.startswith("dpapi:"))
        self.assertNotIn("segredo-123", raw)
        self.assertEqual(loaded, "segredo-123")

    def test_turning_the_flag_off_rewrites_plain_text(self):
        with TemporaryDirectory() as d:
            f = Path(d) / "runner.json"
            with mock.patch.object(tp, "protection_enabled", return_value=True):
                save_model(f, _runner())
            runner = load_model(f, RunnerData)
            with mock.patch.object(tp, "protection_enabled", return_value=False):
                save_model(f, runner)
            self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["runner_token"], "segredo-123")

    def test_protection_failure_falls_back_to_plain_text(self):
        with mock.patch("app.core.security.protect_text", side_effect=RuntimeError("sem dpapi")):
            self.assertEqual(tp.encode_token("abc", True), "abc")

    def test_unreadable_protected_token_gives_a_clear_error(self):
        with TemporaryDirectory() as d:
            f = Path(d) / "runner.json"
            with mock.patch.object(tp, "protection_enabled", return_value=False):
                save_model(f, _runner())
            data = json.loads(f.read_text(encoding="utf-8"))
            data["runner_token"] = "dpapi:bGl4bw=="
            f.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(Exception) as ctx:
                load_model(f, RunnerData)
            self.assertIn("token protegido", str(ctx.exception))

    def test_other_models_are_untouched(self):
        from app.core.config_models import AuthData

        with TemporaryDirectory() as d:
            f = Path(d) / "auth.json"
            with mock.patch.object(tp, "protection_enabled", return_value=True):
                save_model(f, AuthData(base_url="x", login="a", encrypted_access_token="tok"))
            self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["encrypted_access_token"], "tok")


if __name__ == "__main__":
    unittest.main()
