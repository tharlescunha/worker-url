"""Segredos da task em tmpfs: detecção do sistema de arquivos, in/ na RAM, limpeza e escrita direta do task.json."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.runtime import container_runtime as cr
from app.runtime.task_executor import _write_task_payload_file

MOUNTS = """\
overlay / overlay rw 0 0
tmpfs /dev/shm tmpfs rw,nosuid,nodev 0 0
/dev/sdb1 /data ext4 rw 0 0
tmpfs /run/user/1000 tmpfs rw 0 0
"""


class FilesystemTypeTests(unittest.TestCase):
    def test_most_specific_mount_wins(self):
        self.assertEqual(cr._filesystem_type(Path("/dev/shm/orkaflow-run"), MOUNTS), "tmpfs")
        self.assertEqual(cr._filesystem_type(Path("/run/user/1000/x"), MOUNTS), "tmpfs")
        self.assertEqual(cr._filesystem_type(Path("/data/run"), MOUNTS), "ext4")
        self.assertEqual(cr._filesystem_type(Path("/tmp/x"), MOUNTS), "overlay")

    def test_prefix_is_not_confused_with_sibling_dir(self):
        self.assertEqual(cr._filesystem_type(Path("/dev/shmx/a"), MOUNTS), "overlay")


@unittest.skipIf(cr.IS_WINDOWS, "tmpfs só existe em Linux")
class SecretBaseTests(unittest.TestCase):
    def test_disk_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {cr.SECRET_DIR_ENV: tmp}):
            self.assertIsNone(cr.secret_base(mounts_text="overlay / overlay rw 0 0\n"))

    def test_tmpfs_directory_is_accepted_and_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "run"
            with mock.patch.dict(os.environ, {cr.SECRET_DIR_ENV: str(target)}):
                found = cr.secret_base(mounts_text=f"tmpfs {Path(tmp).resolve()} tmpfs rw 0 0\n/ / ext4 rw 0 0\n")
            self.assertEqual(found, target)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)

    def test_unreadable_mounts_means_no_tmpfs(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {cr.SECRET_DIR_ENV: tmp}):
            with mock.patch.object(Path, "read_text", side_effect=OSError("sem /proc")):
                self.assertIsNone(cr.secret_base())


class WindowsTests(unittest.TestCase):
    def test_windows_never_uses_secret_base(self):
        with mock.patch.object(cr, "IS_WINDOWS", True):
            self.assertIsNone(cr.secret_base())


class RunDirSecretTests(unittest.TestCase):
    def test_in_dir_lives_in_secret_root_and_out_stays_on_disk(self):
        with tempfile.TemporaryDirectory() as disk, tempfile.TemporaryDirectory() as ram:
            run = cr.RunDir.create(5, base=Path(disk), secret_base_dir=Path(ram))
            self.assertTrue(str(run.in_dir).startswith(ram))
            self.assertTrue(str(run.out_dir).startswith(disk))
            self.assertTrue(run.in_dir.is_dir() and run.out_dir.is_dir())

    def test_remove_cleans_both_places(self):
        with tempfile.TemporaryDirectory() as disk, tempfile.TemporaryDirectory() as ram:
            run = cr.RunDir.create(5, base=Path(disk), secret_base_dir=Path(ram))
            (run.in_dir / "task.json").write_text("segredo", encoding="utf-8")
            run.remove()
            self.assertFalse(run.root.exists())
            self.assertFalse(run.secret_root.exists())

    def test_without_secret_dir_behaves_as_before(self):
        with tempfile.TemporaryDirectory() as disk:
            run = cr.RunDir.create(5, base=Path(disk))
            self.assertEqual(run.in_dir, run.root / "in")
            self.assertIsNone(run.secret_root)

    def test_recreate_wipes_leftover_secret(self):
        with tempfile.TemporaryDirectory() as disk, tempfile.TemporaryDirectory() as ram:
            first = cr.RunDir.create(5, base=Path(disk), secret_base_dir=Path(ram))
            (first.in_dir / "task.json").write_text("velho", encoding="utf-8")
            second = cr.RunDir.create(5, base=Path(disk), secret_base_dir=Path(ram))
            self.assertFalse((second.in_dir / "task.json").exists())

    def test_adopt_works_across_directories(self):
        with tempfile.TemporaryDirectory() as disk, tempfile.TemporaryDirectory() as ram:
            run = cr.RunDir.create(5, base=Path(disk), secret_base_dir=Path(ram))
            src = Path(disk) / "queue.json"
            src.write_text("[]", encoding="utf-8")
            target = run.adopt(src, "queue.json")
            self.assertTrue(target.exists())
            self.assertFalse(src.exists())


class PayloadFileTests(unittest.TestCase):
    def test_task_json_is_written_straight_into_the_given_directory(self):
        with tempfile.TemporaryDirectory() as ram, tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch("app.runtime.task_executor.TMP_DIR", Path(tmpdir)):
                path = _write_task_payload_file(
                    {"task_id": 9, "parameters": []}, "background", directory=Path(ram) / "in", file_name="task.json"
                )
                self.assertEqual(path, Path(ram) / "in" / "task.json")
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["task_id"], 9)
                self.assertEqual(list(Path(tmpdir).iterdir()), [])  # nada caiu na pasta temporária do disco
                self.assertEqual([p.name for p in (Path(ram) / "in").iterdir()], ["task.json"])

    def test_default_path_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch("app.runtime.task_executor.TMP_DIR", Path(tmpdir)):
                path = _write_task_payload_file({"task_id": 9, "parameters": []}, "background")
                self.assertEqual(path, Path(tmpdir) / "task_9.json")


if __name__ == "__main__":
    unittest.main()
