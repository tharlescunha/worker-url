"""Caracterização de execute_task (fase 1a do plano de containers).

Estes testes NÃO definem o comportamento desejado: eles congelam o que o worker faz hoje no Windows, de ponta a
ponta (preparo, Popen real de um robô de verdade, leitura de saída, envio ao backend, limpeza). A refatoração que
vem depois (camada de plataforma, interface Executor, DockerExecutor) só pode alterar o ramo Windows se estes
testes continuarem verdes sem edição.

O que é de verdade: o subprocesso do robô, a leitura de stdout/stderr, o protocolo Maestro, a coleta de
telemetria, os arquivos temporários e o encerramento por timeout/inatividade/parada remota.
O que é substituído: a API do backend (grava a ordem das chamadas), o registro de bots, o preparo do bot
(git/venv), o capturador de tela e o Job Object.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "maestro"))

from app.core import osplatform  # noqa: E402
from app.core.config_models import BotRegistryItem  # noqa: E402
from app.runtime import task_executor as te  # noqa: E402

# Final do caminho do python da venv no sistema atual: "Scripts\python.exe" no Windows, "bin/python" no Linux.
VENV_PYTHON_SUFFIX = os.path.join(*osplatform.venv_python("x").parts[1:])

LOGGER = logging.getLogger("test-exec-characterization")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
REAL_POPEN = subprocess.Popen
LOG_CALLS = {"send_log", "send_logs_batch"}
# Chamadas que dependem de thread/tempo (progresso, anexos, itens) ficam fora da sequência exata.
# A consulta de status remoto roda no primeiro ciclo de leitura e depois a cada 5 s: o número de chamadas depende do tempo.
ASYNC_CALLS = LOG_CALLS | {"send_progress", "send_attachment", "send_items", "check_task_status"}


class RecordingApi:
    """API falsa: grava (nome, args, kwargs) de toda chamada e responde o mínimo para o fluxo andar."""

    def __init__(self, status_responses=None, env_vars=None, secret_names=None, queue_items=None):
        self.calls: list[tuple[str, tuple, dict]] = []
        self._lock = threading.Lock()
        self._status_responses = list(status_responses or [])
        self.env_vars = env_vars or {}
        self.secret_names = secret_names or []
        self.queue_items = queue_items or []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            with self._lock:
                self.calls.append((name, args, kwargs))
                if name == "check_task_status":
                    return self._status_responses.pop(0) if self._status_responses else {}
            if name == "resolve_task_env":
                return {"variables": self.env_vars, "secret_names": self.secret_names}
            if name == "claim_queue_items":
                return {"items": self.queue_items}
            return {}

        return call

    def names(self, drop=ASYNC_CALLS):
        return [name for name, _, _ in self.calls if name not in drop]

    def of(self, name):
        return [(args, kwargs) for n, args, kwargs in self.calls if n == name]

    def log_text(self):
        return "\n".join(str((args, kwargs)) for n, args, kwargs in self.calls if n in LOG_CALLS)


POPEN_SEEN: list[dict] = []  # argumentos do Popen do robô, como o worker os montou (antes de qualquer troca)


def _popen_with_current_python(command, **kwargs):
    """Troca só o python da venv (que não existe de verdade) pelo interpretador atual; o resto é o Popen real."""
    if command and str(command[0]).endswith(VENV_PYTHON_SUFFIX):
        POPEN_SEEN.append({"command": list(command), **kwargs})
        command = [sys.executable, *command[1:]]
        kwargs["creationflags"] = NO_WINDOW  # sem janela de console piscando durante os testes
    return REAL_POPEN(command, **kwargs)


class ExecuteTaskCase(unittest.TestCase):
    TASK_ID = 501

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.tmp_dir = root / "tmp"
        self.bot_dir = root / "bot"
        self.venv_dir = root / "venv"
        self.tmp_dir.mkdir()
        self.bot_dir.mkdir()
        venv_python = osplatform.venv_python(self.venv_dir)
        venv_python.parent.mkdir(parents=True)
        venv_python.write_bytes(b"")
        self.bot = BotRegistryItem(
            bot_id="1",
            name="bot-teste",
            local_path=str(self.bot_dir),
            venv_path=str(self.venv_dir),
            entrypoint="main.py",
            timeout_default=30,
        )
        self.shots = {"acquired": 0, "released": 0}
        self.cleanup_calls: list[dict] = []
        POPEN_SEEN.clear()

        patches = [
            mock.patch.object(te, "TMP_DIR", self.tmp_dir),
            mock.patch.object(te, "TaskApiClient", side_effect=lambda **kw: self.api),
            mock.patch.object(te, "_resolve_bot_for_task", side_effect=lambda task_data: self.bot),
            mock.patch.object(te, "_ensure_bot_ready", side_effect=lambda bot, **kw: bot),
            mock.patch.object(te, "acquire_screenshots", side_effect=lambda *a, **k: self._count("acquired")),
            mock.patch.object(te, "release_screenshots", side_effect=lambda *a, **k: self._count("released")),
            mock.patch.object(te.robot_guard, "register_robot"),
            mock.patch.object(te.robot_guard, "release_robot"),
            mock.patch.object(te, "_cleanup_after_failure", side_effect=lambda **kw: self.cleanup_calls.append(kw)),
            mock.patch.object(te.subprocess, "Popen", side_effect=_popen_with_current_python),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.api = RecordingApi()
        self.runner = mock.Mock(uuid="runner-uuid", runner_token="runner-token", id=3)

    def _count(self, key):
        self.shots[key] += 1

    def write_robot(self, source: str, name: str = "main.py") -> None:
        (self.bot_dir / name).write_text(source, encoding="utf-8")

    def run_task(self, **task_data) -> None:
        data = {"task_id": self.TASK_ID, "bot_id": 1, "automation_id": 9, "execution_mode": "background"}
        data.update(task_data)
        te.execute_task(client=mock.Mock(), runner=self.runner, task_data=data, logger=LOGGER)

    def finish(self):
        calls = self.api.of("finish_task")
        self.assertEqual(len(calls), 1, "a task deve ser finalizada exatamente uma vez")
        return calls[0][1]

    def assert_temp_files_removed(self):
        left = sorted(p.name for p in self.tmp_dir.iterdir())
        self.assertEqual(left, [], "os arquivos temporários da task devem ser removidos")


class SuccessTests(ExecuteTaskCase):
    def test_success_sends_running_telemetry_and_finish_in_order_and_cleans_up(self):
        self.write_robot(
            "import json, os, sys\n"
            "print('ola do robo', flush=True)\n"
            "print('argv1_existe=%s' % os.path.exists(sys.argv[1]), flush=True)\n"
            "print('task_id=' + os.environ['ORKAFLOW_TASK_ID'], flush=True)\n"
            "print('auto=' + os.environ['ORKAFLOW_AUTOMATION_ID'] + ' modo=' + os.environ['ORKAFLOW_EXECUTION_MODE'], flush=True)\n"
            "print('role=' + os.environ['ORKAFLOW_WORKER_ROLE'], flush=True)\n"
            "json.dump({'ok': 1}, open(os.environ['ORKAFLOW_RESULT_FILE'], 'w'))\n"
        )
        self.run_task()

        self.assertEqual(
            self.api.names(),
            ["update_status", "resolve_task_env", "claim_queue_items", "send_telemetry", "finish_task"],
        )
        (status_args, status_kwargs), = self.api.of("update_status")
        self.assertEqual(status_kwargs["status"], "running")
        finish = self.finish()
        self.assertEqual(finish["status"], "finished")
        self.assertEqual(finish["final_message"], "Task finalizada com sucesso.")
        self.assertEqual(json.loads(finish["result_json"]), {"ok": 1})
        self.assertEqual((finish["items_processed"], finish["items_failed"]), (0, 0))
        self.assertEqual(self.api.of("send_error"), [])

        logs = self.api.log_text()
        for expected in ("ola do robo", "argv1_existe=True", "task_id=501", "auto=9 modo=background", "role=local"):
            self.assertIn(expected, logs)
        self.assertIn("Execução local iniciada nesta máquina.", logs)
        self.assertEqual(self.shots, {"acquired": 1, "released": 1})
        self.assertEqual(self.cleanup_calls, [], "sucesso não dispara a limpeza pós-falha")
        self.assert_temp_files_removed()

    @unittest.skipUnless(sys.platform == "win32", "comportamento do Windows")
    def test_robot_is_started_the_windows_way(self):
        """Congela os argumentos do Popen do robô no Windows: console próprio, python da venv e cwd na pasta do bot."""
        self.write_robot("print('x')\n")
        self.run_task()
        (seen,) = POPEN_SEEN
        self.assertEqual(seen["creationflags"], subprocess.CREATE_NEW_CONSOLE)
        self.assertEqual(seen["command"][0], str(self.venv_dir / "Scripts" / "python.exe"))
        self.assertEqual(Path(seen["command"][1]).resolve(), (self.bot_dir / "main.py").resolve())
        self.assertEqual(Path(seen["command"][2]).name, f"task_{self.TASK_ID}.json")
        self.assertEqual(seen["cwd"], str(self.bot_dir))
        self.assertIs(seen["shell"], False)
        self.assertEqual((seen["encoding"], seen["bufsize"]), ("utf-8", 1))

    def test_without_result_file_result_json_is_none(self):
        self.write_robot("print('sem resultado')\n")
        self.run_task()
        self.assertIsNone(self.finish()["result_json"])

    def test_old_robot_receives_task_file_path_and_new_robot_does_not(self):
        self.write_robot("import sys\nprint('nargs=%d' % (len(sys.argv) - 1))\n")
        self.bot.reads_task_file_arg = False
        self.run_task()
        self.assertIn("nargs=0", self.api.log_text())

    def test_task_variables_reach_the_robot_and_secrets_are_masked_in_logs(self):
        self.api = RecordingApi(
            env_vars={"USUARIO": "ana", "SENHA_APP": "segredo-12345", "PATH": "ignorada"},
            secret_names=["SENHA_APP"],
        )
        self.write_robot(
            "import os\n"
            "print('usuario=' + os.environ['USUARIO'])\n"
            "print('senha=' + os.environ['SENHA_APP'])\n"
            "print('nomes=' + os.environ['ORKAFLOW_ENV_NAMES'])\n"
        )
        self.run_task()
        logs = self.api.log_text()
        self.assertIn("usuario=ana", logs)
        self.assertIn("senha=***", logs)
        self.assertNotIn("segredo-12345", logs, "valor secreto nunca vai para o log")
        self.assertIn("nomes=SENHA_APP,USUARIO", logs, "PATH é reservado e não é entregue")
        self.assertIn("Variáveis de ambiente entregues ao robô: 2 (1 secretas).", logs)

    def test_queue_items_are_written_for_the_robot_and_removed_after(self):
        self.api = RecordingApi(queue_items=[{"ref": "A1", "payload": {"x": 1}, "status": "processing"}])
        self.write_robot(
            "import json, os\n"
            "items = json.load(open(os.environ['ORKAFLOW_QUEUE_FILE'], encoding='utf-8'))\n"
            "print('fila=' + json.dumps(items))\n"
        )
        self.run_task()
        self.assertIn('fila=[{"ref": "A1", "payload": {"x": 1}}]', self.api.log_text())
        self.assertIn("Fila de entrada: 1 item(ns) reservado(s) para esta execução.", self.api.log_text())
        self.assert_temp_files_removed()


class FailureTests(ExecuteTaskCase):
    def test_nonzero_exit_sends_error_then_finish_error_and_runs_post_failure_cleanup(self):
        self.write_robot(
            "import sys\n"
            "print('trabalhando')\n"
            "print('Traceback (most recent call last):', file=sys.stderr)\n"
            "print('ValueError: quebrou', file=sys.stderr)\n"
            "sys.exit(1)\n"
        )
        self.run_task()

        self.assertEqual(
            self.api.names(),
            ["update_status", "resolve_task_env", "claim_queue_items", "send_telemetry", "send_error", "finish_task"],
        )
        (_, error), = self.api.of("send_error")
        self.assertEqual(error["error_type"], "bot_exit_code")
        self.assertEqual(error["code"], "1")
        self.assertFalse(error["is_retryable"])
        self.assertEqual(error["message"], "Bot finalizou com código de saída 1.")
        self.assertIn("ValueError: quebrou", error["stacktrace"])
        finish = self.finish()
        self.assertEqual(finish["status"], "error")
        self.assertIn("Bot finalizou com código de saída 1.", finish["final_message"])
        self.assertEqual((finish["items_processed"], finish["items_failed"]), (0, 1))
        self.assertEqual(len(self.cleanup_calls), 1)
        self.assertFalse(self.cleanup_calls[0]["is_foreground"])
        self.assertIn("ValueError: quebrou", self.cleanup_calls[0]["output_text"])
        self.assert_temp_files_removed()

    def test_exit_code_3_is_a_credential_alert_sent_before_finish(self):
        self.write_robot("import sys\nsys.exit(3)\n")
        self.run_task()

        self.assertEqual(
            self.api.names(),
            [
                "update_status", "resolve_task_env", "claim_queue_items", "send_telemetry",
                "send_credential_alert", "send_error", "finish_task",
            ],
        )
        (_, alert), = self.api.of("send_credential_alert")
        self.assertEqual(alert["motivo"], "invalida")
        (_, error), = self.api.of("send_error")
        self.assertEqual(error["error_type"], "credential_invalid")
        self.assertFalse(error["is_retryable"])
        self.assertEqual(self.finish()["status"], "error")

    def test_credential_alert_marker_line_carries_the_reason(self):
        marker = json.dumps({"sistema": "SAP", "chave": "senha", "motivo": "senha_expirada", "mensagem": "expirou"})
        self.write_robot(f"import sys\nprint('ORKAFLOW_ALERTA_CREDENCIAL {marker}')\nsys.exit(3)\n")
        self.run_task()
        (_, alert), = self.api.of("send_credential_alert")
        self.assertEqual((alert["motivo"], alert["sistema"], alert["chave"]), ("senha_expirada", "SAP", "senha"))
        self.assertEqual(alert["mensagem"], "expirou")

    def test_missing_entrypoint_is_an_execution_error_without_starting_the_robot(self):
        self.bot.entrypoint = "nao_existe.py"
        self.run_task()

        self.assertEqual(self.api.names(), ["send_error", "finish_task"])
        (_, error), = self.api.of("send_error")
        self.assertEqual((error["error_type"], error["code"]), ("execution_error", "EXECUTION_ERROR"))
        self.assertIn("Entrypoint do bot não encontrado", error["message"])
        self.assertEqual(self.finish()["status"], "error")
        self.assertIn("execution_error", self.api.log_text())
        self.assertEqual(self.shots, {"acquired": 0, "released": 0})

    def test_entrypoint_outside_the_bot_folder_is_refused(self):
        self.bot.entrypoint = "..\\fora.py"
        self.run_task()
        (_, error), = self.api.of("send_error")
        self.assertEqual(error["code"], "EXECUTION_ERROR")
        self.assertEqual(self.finish()["status"], "error")


class TimeoutTests(ExecuteTaskCase):
    def test_total_timeout_kills_the_robot_and_finishes_with_timeout(self):
        self.write_robot("import time\nprint('comecou', flush=True)\ntime.sleep(60)\n")
        started = time.time()
        self.run_task(timeout_seconds=2, inactivity_timeout_seconds=600)
        self.assertLess(time.time() - started, 30, "o robô precisa ter sido morto")

        self.assertEqual(
            self.api.names(),
            ["update_status", "resolve_task_env", "claim_queue_items", "send_telemetry", "send_error", "finish_task"],
        )
        (_, error), = self.api.of("send_error")
        self.assertEqual((error["error_type"], error["code"], error["stacktrace"]), ("timeout", "TIMEOUT", "TimeoutExpired"))
        self.assertEqual(error["message"], "Task excedeu o timeout e foi encerrada pelo worker.")
        finish = self.finish()
        self.assertEqual(finish["status"], "timeout")
        self.assertEqual((finish["items_processed"], finish["items_failed"]), (0, 1))
        self.assertEqual(len(self.cleanup_calls), 1)
        self.assert_temp_files_removed()

    def test_inactivity_timeout_is_a_timeout_with_its_own_code_and_message(self):
        self.write_robot("import time\ntime.sleep(60)\n")
        self.run_task(timeout_seconds=600, inactivity_timeout_seconds=2)
        (_, error), = self.api.of("send_error")
        self.assertEqual((error["error_type"], error["code"]), ("timeout", "INACTIVITY_TIMEOUT"))
        self.assertIn("sem emitir nenhuma saída", error["message"])
        self.assertEqual(self.finish()["status"], "timeout")


class RemoteStopTests(ExecuteTaskCase):
    def test_remote_stop_kills_a_robot_without_maestro_at_once_and_cancels(self):
        self.api = RecordingApi(status_responses=[{"status": "stop_requested", "stop_requested": True}])
        self.write_robot("import time\ntime.sleep(60)\n")
        started = time.time()
        self.run_task()
        self.assertLess(time.time() - started, 15)

        self.assertEqual(
            self.api.names(),
            ["update_status", "resolve_task_env", "claim_queue_items", "send_telemetry", "finish_task"],
        )
        finish = self.finish()
        self.assertEqual(finish["status"], "canceled")
        self.assertEqual(finish["final_message"], "Task interrompida por solicitacao remota.")
        self.assertEqual((finish["items_processed"], finish["items_failed"]), (0, 1))
        self.assertEqual(self.api.of("send_error"), [], "parada remota não é erro")
        self.assertIn("remote_stop", self.api.log_text())
        self.assert_temp_files_removed()

    def test_forced_stop_does_not_finish_the_task_from_the_worker(self):
        self.api = RecordingApi(status_responses=[{"status": "forced_stop"}])
        self.write_robot("import time\ntime.sleep(60)\n")
        self.run_task()
        self.assertEqual(self.api.of("finish_task"), [], "o backend já finalizou; o worker só mata o processo")
        self.assertEqual(self.api.of("send_error"), [])
        self.assert_temp_files_removed()

    def test_maestro_robot_gets_a_grace_period_to_leave_by_itself(self):
        # Primeira consulta de status sem pedido de parada (o robô ainda imprime o hello), depois o pedido.
        self.api = RecordingApi(status_responses=[{}, {"status": "stop_requested", "stop_requested": True}])
        self.write_robot(
            "import json, os, pathlib, time\n"
            "print('MAESTRO ' + json.dumps({'type': 'hello', 'version': '9'}), flush=True)\n"
            "stop = pathlib.Path(os.environ['ORKAFLOW_STOP_FILE'])\n"
            "while not stop.exists():\n"
            "    time.sleep(0.05)\n"
            "print('saindo com gentileza', flush=True)\n"
        )
        with mock.patch.object(te, "STOP_STATUS_CHECK_INTERVAL_SECONDS", 0.5):
            started = time.time()
            self.run_task()
        self.assertLess(time.time() - started, 15, "o robô saiu sozinho, sem esperar a carência inteira")
        self.assertEqual(self.finish()["status"], "canceled")
        self.assert_temp_files_removed()


class MaestroTests(ExecuteTaskCase):
    def _png(self) -> Path:
        from PIL import Image

        path = Path(self._tmp.name) / "erro.png"
        Image.new("RGB", (40, 20), (200, 30, 30)).save(path)
        return path

    def test_maestro_success_uses_the_message_and_counters_of_the_robot(self):
        self.write_robot(
            "import json\n"
            "def ev(**e): print('MAESTRO ' + json.dumps(e), flush=True)\n"
            "ev(type='hello', version='9')\n"
            "ev(type='step', current=1, total=2, text='lendo')\n"
            "ev(type='item', ref='A1', status='success', message='ok')\n"
            "ev(type='item', ref='A2', status='business_error', message='regra')\n"
            "ev(type='end', status='success', message='Processei 2', items_processed=2, items_failed=1)\n"
        )
        self.run_task()
        finish = self.finish()
        self.assertEqual(finish["status"], "finished")
        self.assertEqual(finish["final_message"], "Processei 2")
        self.assertEqual((finish["items_processed"], finish["items_failed"]), (2, 1))
        deadline = time.time() + 5
        while time.time() < deadline and not (self.api.of("send_items") and self.api.of("send_progress")):
            time.sleep(0.05)
        (items_args, _), = self.api.of("send_items")
        self.assertEqual([i["ref"] for i in items_args[1]], ["A1", "A2"])
        (_, progress), = self.api.of("send_progress")
        self.assertEqual((progress["current"], progress["total"], progress["text"]), (1, 2, "lendo"))

    def test_maestro_error_explains_the_failure_and_sends_the_last_screenshot(self):
        shot = self._png()
        self.write_robot(
            "import json, sys\n"
            "def ev(**e): print('MAESTRO ' + json.dumps(e), flush=True)\n"
            "ev(type='hello', version='9')\n"
            f"ev(type='screenshot', path={json.dumps(str(shot))}, description='tela do erro')\n"
            "ev(type='end', status='error', message='falhou X', retryable=True, category='business')\n"
            "sys.exit(1)\n"
        )
        self.run_task()
        (_, error), = self.api.of("send_error")
        self.assertEqual(error["message"], "falhou X")
        self.assertTrue(error["is_retryable"])
        decoded = base64.b64decode(error["error_screenshot_base64"])
        self.assertTrue(decoded.startswith(b"\xff\xd8"), "o print vai ao backend como JPEG")
        self.assertEqual(self.finish()["status"], "error")
        self.assertFalse(shot.exists(), "o print do robô é apagado no fim da execução")

    def test_maestro_attachment_is_read_and_uploaded(self):
        report = Path(self._tmp.name) / "relatorio.csv"
        report.write_bytes(b"a;b\n1;2\n")
        self.write_robot(
            "import json\n"
            f"print('MAESTRO ' + json.dumps({{'type': 'attach', 'path': {json.dumps(str(report))}, "
            "'name': 'relatorio.csv', 'size': 8, 'description': 'csv'}), flush=True)\n"
        )
        self.run_task()
        deadline = time.time() + 5
        while time.time() < deadline and not self.api.of("send_attachment"):
            time.sleep(0.05)
        (args, kwargs), = self.api.of("send_attachment")
        self.assertEqual(args[0], self.TASK_ID)
        self.assertEqual((kwargs["filename"], kwargs["description"]), ("relatorio.csv", "csv"))
        self.assertEqual(base64.b64decode(kwargs["content_base64"]), b"a;b\n1;2\n")


class StreamTests(ExecuteTaskCase):
    def test_stderr_lines_are_classified_and_non_utf8_bytes_are_recovered(self):
        self.write_robot(
            "import sys\n"
            "sys.stdout.buffer.write('a\\xe7\\xe3o com acento\\n'.encode('cp1252')); sys.stdout.flush()\n"
            "print('aviso qualquer', file=sys.stderr)\n"
            "print('Exception: deu ruim', file=sys.stderr)\n"
        )
        self.run_task()
        logs = self.api.log_text()
        self.assertIn("ação com acento", logs)
        self.assertIn("aviso qualquer", logs)
        self.assertIn("Exception: deu ruim", logs)
        self.assertEqual(self.finish()["status"], "finished")


if __name__ == "__main__":
    unittest.main()
