"""Modo container (fatias 3a/3b): montagem do comando, pasta da execução e a guarda que mantém o Windows intacto."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.runtime import container_runtime as cr  # noqa: E402


def _spec():
    return cr.ContainerSpec(image="localhost/bot:1")


class BuildRunCommandTests(unittest.TestCase):
    def _cmd(self, tmp, env_names=("ORKAFLOW_TASK_ID", "SENHA_X")):
        run = cr.RunDir.create(7, base=Path(tmp))
        cmd = cr.build_run_command(
            spec=_spec(), name="orka-abc-7", run=run, runner_uuid="uuid-1", task_id=7,
            env_names=list(env_names), command=["python", "main.py", "x.json"], engine_name="podman",
        )
        return cmd, run

    def test_hardening_flags_are_always_present(self):
        with TemporaryDirectory() as tmp:
            cmd, _ = self._cmd(tmp)
        for flag in ("--rm", "--init", "--userns=keep-id", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                     "--read-only", "--log-driver=none"):
            self.assertIn(flag, cmd)
        self.assertTrue(any(a.startswith("--memory=") for a in cmd))
        self.assertTrue(any(a.startswith("--pids-limit=") for a in cmd))

    def test_in_is_read_only_out_is_writable_and_paths_are_identical_inside(self):
        with TemporaryDirectory() as tmp:
            cmd, run = self._cmd(tmp)
        self.assertIn(f"{run.in_dir}:{run.in_dir}:ro", cmd)
        self.assertIn(f"{run.out_dir}:{run.out_dir}:rw", cmd)

    def test_env_values_never_appear_in_the_command(self):
        with TemporaryDirectory() as tmp:
            cmd, _ = self._cmd(tmp)
        self.assertIn("SENHA_X", cmd)
        self.assertFalse(any(a.startswith("SENHA_X=") for a in cmd))

    def test_image_comes_before_the_robot_command(self):
        with TemporaryDirectory() as tmp:
            cmd, _ = self._cmd(tmp)
        self.assertEqual(cmd[-4:], ["localhost/bot:1", "python", "main.py", "x.json"])

    def test_labels_identify_runner_and_task(self):
        with TemporaryDirectory() as tmp:
            cmd, _ = self._cmd(tmp)
        self.assertIn("orkaflow.runner=uuid-1", cmd)
        self.assertIn("orkaflow.task=7", cmd)


class RunDirTests(unittest.TestCase):
    def test_adopt_moves_the_file_into_in(self):
        with TemporaryDirectory() as tmp:
            run = cr.RunDir.create(1, base=Path(tmp))
            src = Path(tmp) / "task_1.json"
            src.write_text("{}", encoding="utf-8")
            target = run.adopt(src, "task.json")
            self.assertEqual(target, run.in_dir / "task.json")
            self.assertFalse(src.exists())
            self.assertTrue(target.exists())
            run.remove()
            self.assertFalse(run.root.exists())


class GuardTests(unittest.TestCase):
    def test_windows_never_uses_containers(self):
        with mock.patch.object(cr, "IS_WINDOWS", True), mock.patch.dict(os.environ, {cr.EXECUTOR_ENV: "container"}):
            self.assertFalse(cr.container_mode_enabled())
            self.assertIsNone(cr.spec_for_bot(SimpleNamespace(bot_id="1")))

    def test_off_by_default_even_on_linux(self):
        with mock.patch.object(cr, "IS_WINDOWS", False), mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(cr.container_mode_enabled())

    def test_bot_without_registered_image_keeps_the_normal_path(self):
        with TemporaryDirectory() as tmp, mock.patch.object(cr, "IS_WINDOWS", False), \
             mock.patch.dict(os.environ, {cr.EXECUTOR_ENV: "container"}):
            images = Path(tmp) / "container_images.json"
            images.write_text(json.dumps({"2": {"image": "x"}}), encoding="utf-8")
            self.assertIsNone(cr.spec_for_bot(SimpleNamespace(bot_id="1"), images))
            self.assertEqual(cr.spec_for_bot(SimpleNamespace(bot_id="2"), images).image, "x")

    def test_client_env_does_not_inherit_the_whole_environment(self):
        with mock.patch.dict(os.environ, {"PATH": "/bin", "AWS_SECRET": "x", "XDG_RUNTIME_DIR": "/run/user/1"}, clear=True):
            env = cr.client_env({"ORKAFLOW_TASK_ID": "7"})
        self.assertEqual(env, {"PATH": "/bin", "XDG_RUNTIME_DIR": "/run/user/1", "ORKAFLOW_TASK_ID": "7"})


class StopAndReconcileTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def fake_run(cmd, **kw):
            self.calls.append(cmd)
            out = "orka-abc-1\norka-abc-2\n" if cmd[1] == "ps" else ""
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        self.patch = mock.patch.object(cr.subprocess, "run", side_effect=fake_run)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_stop_for_pid_stops_then_removes_the_registered_container(self):
        cr.register(4242, "orka-abc-9")
        self.addCleanup(cr.unregister, 4242)
        self.assertTrue(cr.stop_for_pid(4242, grace_seconds=3))
        verbs = [c[1] for c in self.calls]
        self.assertEqual(verbs, ["stop", "rm"])
        self.assertIn("orka-abc-9", self.calls[0])

    def test_stop_for_pid_ignores_plain_processes(self):
        self.assertFalse(cr.stop_for_pid(999999))
        self.assertEqual(self.calls, [])

    def test_reconcile_destroys_only_labelled_orphans_and_clears_run_dirs(self):
        import logging

        with TemporaryDirectory() as tmp:
            stale = Path(tmp) / "run" / "task_5"
            stale.mkdir(parents=True)
            removed = cr.reconcile_on_startup("uuid-1", logging.getLogger("t"), base=Path(tmp))
            self.assertFalse(stale.exists())
        self.assertEqual(removed, ["orka-abc-1", "orka-abc-2"])
        ps = self.calls[0]
        self.assertIn("label=orkaflow.runner=uuid-1", ps)
        self.assertEqual([c[1] for c in self.calls].count("rm"), 2)


class CgroupTelemetryTests(unittest.TestCase):
    def test_reads_memory_peak_and_cpu_from_cgroup_files(self):
        with TemporaryDirectory() as tmp:
            cg = Path(tmp)
            (cg / "memory.current").write_text("3530752\n", encoding="utf-8")
            (cg / "memory.peak").write_text("3645440\n", encoding="utf-8")
            (cg / "cpu.stat").write_text("usage_usec 106427\nuser_usec 1\n", encoding="utf-8")
            sample = cr.read_cgroup_sample(cg)
        self.assertEqual(sample, {"memory_bytes": 3530752, "memory_peak_bytes": 3645440, "cpu_usec": 106427})

    def test_missing_files_give_none_not_errors(self):
        with TemporaryDirectory() as tmp:
            self.assertEqual(cr.read_cgroup_sample(Path(tmp)),
                             {"memory_bytes": None, "memory_peak_bytes": None, "cpu_usec": None})

    def test_cpu_percent_uses_one_core_as_hundred(self):
        self.assertEqual(cr.cpu_percent(0, 500_000, 1.0), 50.0)
        self.assertEqual(cr.cpu_percent(0, 2_000_000, 1.0), 200.0)
        self.assertEqual(cr.cpu_percent(5, 1, 1.0), 0.0)
        self.assertEqual(cr.cpu_percent(0, 10, 0), 0.0)

    def test_cgroup_dir_is_none_while_the_container_has_no_cgroup_yet(self):
        with mock.patch.object(cr.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="\n", stderr="")):
            self.assertIsNone(cr.cgroup_dir("orka-x-1"))

    def test_cgroup_is_found_by_container_id_without_calling_the_engine(self):
        with TemporaryDirectory() as tmp, mock.patch.object(cr.subprocess, "run") as run:
            root = Path(tmp)
            cid = "ab12" * 16
            scope = root / "user.slice" / "user-1000.slice" / "user@1000.service" / "user.slice" / f"libpod-{cid}.scope"
            scope.mkdir(parents=True)
            cidfile = root / "cid"
            cidfile.write_text(cid + "\n", encoding="utf-8")
            self.assertEqual(cr.cgroup_dir_from_cid(cidfile, root), scope)
            run.assert_not_called()

    def test_cidfile_missing_or_garbage_gives_none(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(cr.cgroup_dir_from_cid(root / "nao-existe", root))
            (root / "cid").write_text("../../etc", encoding="utf-8")
            self.assertIsNone(cr.cgroup_dir_from_cid(root / "cid", root))

    def test_run_command_asks_the_engine_for_a_cidfile(self):
        with TemporaryDirectory() as tmp:
            run = cr.RunDir.create(3, base=Path(tmp))
            cmd = cr.build_run_command(spec=_spec(), name="n", run=run, runner_uuid="u", task_id=3,
                                       env_names=[], command=["python", "x.py"], engine_name="podman")
        self.assertIn("--cidfile", cmd)
        self.assertEqual(cmd[cmd.index("--cidfile") + 1], str(run.cidfile))


if __name__ == "__main__":
    unittest.main()
