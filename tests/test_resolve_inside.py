"""O entrypoint e o requirements vêm do backend: só valem dentro da pasta do robô (dez/2026). Rodar com:

    venv\\Scripts\\python.exe -m unittest tests.test_resolve_inside -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.paths import resolve_inside  # noqa: E402


class ResolveInsideTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name) / "bot"
        (self.base / "src").mkdir(parents=True)
        (self.base / "main.py").write_text("print('ok')", encoding="utf-8")
        (self.base / "src" / "run.py").write_text("print('ok')", encoding="utf-8")
        self.outside = Path(self._tmp.name) / "fora.py"
        self.outside.write_text("print('fora')", encoding="utf-8")

    def test_normal_paths_resolve_inside_the_bot_folder(self):
        for name in ("main.py", "src/run.py", r"src\run.py", "./main.py", "src/../main.py"):
            with self.subTest(name=name):
                result = resolve_inside(self.base, name, "Entrypoint")
                self.assertTrue(result.exists())
                self.assertEqual(result.relative_to(self.base.resolve()).name in ("main.py", "run.py"), True)

    def test_missing_file_inside_the_folder_is_still_allowed(self):
        """A existência continua sendo conferida por quem chama (mensagem 'não encontrado' de sempre)."""
        result = resolve_inside(self.base, "nao_existe.py", "Entrypoint")
        self.assertFalse(result.exists())

    def test_paths_that_escape_the_folder_are_refused(self):
        for name in ("../fora.py", r"..\fora.py", "src/../../fora.py", str(self.outside), "..", "../bot2/main.py"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as ctx:
                    resolve_inside(self.base, name, "Entrypoint do bot")
                self.assertIn("fora da pasta do robô", str(ctx.exception))

    def test_a_sibling_folder_with_the_same_prefix_is_not_inside(self):
        sibling = Path(self._tmp.name) / "bot_extra"
        sibling.mkdir()
        with self.assertRaises(ValueError):
            resolve_inside(self.base, "../bot_extra/x.py", "Entrypoint")


if __name__ == "__main__":
    unittest.main()
