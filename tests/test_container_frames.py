"""Print por execução em container (3g): só o último quadro, validado e reduzido, enviado só se mudou."""

from __future__ import annotations

import os
import sys
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import container_frames as cf  # noqa: E402


def _png(path: Path, size=(1600, 900), color=(200, 30, 30)):
    Image.new("RGB", size, color).save(path, format="PNG")


class ReadFrameTests(unittest.TestCase):
    def test_big_frame_is_shrunk_to_a_small_jpeg(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            _png(out / "screen.png")
            data, digest = cf.read_frame(out)
        self.assertLessEqual(len(data), cf.TARGET_BYTES)
        self.assertEqual(Image.open(BytesIO(data)).format, "JPEG")
        self.assertLessEqual(Image.open(BytesIO(data)).width, cf.MAX_WIDTH)
        self.assertEqual(len(digest), 64)

    def test_no_frame_gives_none(self):
        with TemporaryDirectory() as tmp:
            self.assertIsNone(cf.read_frame(Path(tmp)))

    def test_non_image_content_is_refused(self):
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "screen.png").write_text("isto não é imagem", encoding="utf-8")
            self.assertIsNone(cf.read_frame(Path(tmp)))

    def test_too_many_pixels_is_refused_before_decoding(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            _png(out / "screen.png", size=(100, 100))
            with mock.patch.object(cf, "MAX_PIXELS", 50):
                self.assertIsNone(cf.read_frame(out))

    def test_oversized_file_is_refused(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            _png(out / "screen.png", size=(50, 50))
            with mock.patch.object(cf, "MAX_FILE_BYTES", 10):
                self.assertIsNone(cf.read_frame(out))

    @unittest.skipIf(os.name == "nt", "symlink exige privilégio no Windows")
    def test_symlink_is_never_followed(self):
        with TemporaryDirectory() as tmp:
            secret = Path(tmp) / "segredo.png"
            _png(secret, size=(10, 10))
            out = Path(tmp) / "out"
            out.mkdir()
            (out / "screen.png").symlink_to(secret)
            self.assertIsNone(cf.read_frame(out))

    def test_only_fixed_names_are_considered(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            _png(out / "outro.png", size=(10, 10))
            self.assertIsNone(cf.read_frame(out))


class FrameReporterTests(unittest.TestCase):
    def test_sends_only_when_the_frame_changed(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            api = mock.Mock()
            reporter = cf.FrameReporter(api, out)
            self.assertFalse(reporter.send_if_changed())  # sem quadro
            _png(out / "screen.png", size=(64, 64), color=(1, 2, 3))
            self.assertTrue(reporter.send_if_changed())
            self.assertFalse(reporter.send_if_changed())  # igual: não reenvia
            _png(out / "screen.png", size=(64, 64), color=(9, 9, 9))
            self.assertTrue(reporter.send_if_changed())
            self.assertEqual(api.send_screenshot.call_count, 2)
            self.assertEqual(api.send_screenshot.call_args.kwargs["content_type"], "image/jpeg")

    def test_send_failure_is_not_fatal_and_retries_next_time(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            _png(out / "screen.png", size=(32, 32))
            api = mock.Mock()
            api.send_screenshot.side_effect = [RuntimeError("rede"), {}]
            reporter = cf.FrameReporter(api, out)
            self.assertFalse(reporter.send_if_changed())
            self.assertTrue(reporter.send_if_changed())

    def test_stop_sends_the_final_frame(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            _png(out / "screen.png", size=(32, 32))
            api = mock.Mock()
            reporter = cf.FrameReporter(api, out, interval_seconds=60)
            reporter.start()
            reporter.stop(send_final=True)
            self.assertEqual(api.send_screenshot.call_count, 1)


if __name__ == "__main__":
    unittest.main()
