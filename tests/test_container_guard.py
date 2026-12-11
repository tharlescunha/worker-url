"""Limite de tamanho de out/: medição, limite configurável e ação única ao passar dele."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from app.runtime import container_guard as cg


class LimitTests(unittest.TestCase):
    def test_default_and_custom_and_invalid(self):
        self.assertEqual(cg.out_limit_bytes({}), 2048 * 1024 * 1024)
        self.assertEqual(cg.out_limit_bytes({cg.OUT_MAX_MB_ENV: "100"}), 100 * 1024 * 1024)
        self.assertEqual(cg.out_limit_bytes({cg.OUT_MAX_MB_ENV: "0"}), 0)  # 0 desliga, de propósito
        self.assertEqual(cg.out_limit_bytes({cg.OUT_MAX_MB_ENV: "lixo"}), 2048 * 1024 * 1024)  # nunca desliga por engano
        self.assertEqual(cg.out_limit_bytes({cg.OUT_MAX_MB_ENV: "-5"}), 0)


class SizeTests(unittest.TestCase):
    def test_sums_nested_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").write_bytes(b"x" * 100)
            (root / "sub").mkdir()
            (root / "sub" / "b").write_bytes(b"x" * 50)
            self.assertEqual(cg.dir_size_bytes(root), 150)

    def test_missing_dir_is_zero(self):
        self.assertEqual(cg.dir_size_bytes(Path("/nao/existe/mesmo")), 0)

    @unittest.skipIf(os.name == "nt", "symlink exige privilégio no Windows")
    def test_symlinks_are_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            (Path(other) / "grande").write_bytes(b"x" * 1000)
            os.symlink(other, Path(tmp) / "link")
            self.assertEqual(cg.dir_size_bytes(Path(tmp)), 0)


class GuardTests(unittest.TestCase):
    def test_under_limit_does_nothing(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a").write_bytes(b"x" * 10)
            guard = cg.OutDirGuard(Path(tmp), 100, lambda s, l: calls.append((s, l)))
            self.assertFalse(guard.check_once())
        self.assertEqual(calls, [])

    def test_over_limit_acts_exactly_once(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a").write_bytes(b"x" * 500)
            guard = cg.OutDirGuard(Path(tmp), 100, lambda s, l: calls.append((s, l)))
            self.assertTrue(guard.check_once())
            self.assertTrue(guard.check_once())
        self.assertEqual(calls, [(500, 100)])

    def test_failing_action_does_not_break_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a").write_bytes(b"x" * 500)

            def boom(*_):
                raise RuntimeError("x")

            self.assertTrue(cg.OutDirGuard(Path(tmp), 100, boom).check_once())

    def test_zero_limit_never_starts_or_acts(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a").write_bytes(b"x" * 500)
            guard = cg.OutDirGuard(Path(tmp), 0, lambda *_: self.fail("não deveria agir"))
            guard.start()
            self.assertIsNone(guard._thread)
            self.assertFalse(guard.check_once())

    def test_thread_catches_growth_while_running(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            guard = cg.OutDirGuard(Path(tmp), 100, lambda s, l: calls.append(s), interval_seconds=0.05)
            guard.start()
            (Path(tmp) / "enche").write_bytes(b"x" * 400)
            deadline = time.time() + 3
            while not calls and time.time() < deadline:
                time.sleep(0.05)
            guard.stop()
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
