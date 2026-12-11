"""maestro.frame(): o robô em container grava o quadro atual em out/ para o painel mostrar como a tela da task."""
from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "maestro"))
sys.path.insert(0, str(ROOT))

from app.runtime import container_frames as cf  # noqa: E402
from maestro import Maestro  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 64


def _maestro():
    return Maestro(producao=False, stream=io.StringIO())


class FrameTests(unittest.TestCase):
    def test_writes_png_bytes_to_out_dir(self):
        with TemporaryDirectory() as out, mock.patch.dict(os.environ, {"ORKAFLOW_OUT_DIR": out}):
            self.assertTrue(_maestro().frame(PNG))
            self.assertEqual((Path(out) / "screen.png").read_bytes(), PNG)
            self.assertEqual([p.name for p in Path(out).iterdir()], ["screen.png"])  # sem sobra de .tmp

    def test_accepts_a_path_and_detects_jpeg_and_webp(self):
        with TemporaryDirectory() as out, TemporaryDirectory() as src, mock.patch.dict(os.environ, {"ORKAFLOW_OUT_DIR": out}):
            image = Path(src) / "x.bin"
            image.write_bytes(JPG)
            self.assertTrue(_maestro().frame(image))
            self.assertTrue((Path(out) / "screen.jpg").exists())
            self.assertTrue(_maestro().frame(WEBP))
            self.assertTrue((Path(out) / "screen.webp").exists())
            self.assertFalse((Path(out) / "screen.jpg").exists())  # não deixa quadro velho de outro formato

    def test_does_nothing_outside_container(self):
        env = {k: v for k, v in os.environ.items() if k != "ORKAFLOW_OUT_DIR"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(_maestro().frame(PNG))

    def test_refuses_garbage_empty_and_oversized(self):
        with TemporaryDirectory() as out, mock.patch.dict(os.environ, {"ORKAFLOW_OUT_DIR": out}):
            m = _maestro()
            self.assertFalse(m.frame(b"isto nao e imagem"))
            self.assertFalse(m.frame(b""))
            self.assertFalse(m.frame(PNG + b"\x00" * (8 * 1024 * 1024)))
            self.assertFalse(m.frame("/caminho/que/nao/existe.png"))
            self.assertEqual(list(Path(out).iterdir()), [])

    def test_worker_picks_up_what_the_robot_wrote(self):
        with TemporaryDirectory() as out, mock.patch.dict(os.environ, {"ORKAFLOW_OUT_DIR": out}):
            _maestro().frame(PNG)
            names = [p.name for p in Path(out).iterdir()]
            self.assertTrue(all(n in cf.FRAME_NAMES for n in names))

    def test_screenshot_path_goes_to_out_dir_in_container(self):
        with TemporaryDirectory() as out, mock.patch.dict(os.environ, {"ORKAFLOW_OUT_DIR": out}):
            self.assertEqual(_maestro()._screenshot_path(1).parent, Path(out))


if __name__ == "__main__":
    unittest.main()
