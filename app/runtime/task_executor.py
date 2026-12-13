from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
import queue

import psutil

from app.core.config_models import BotRegistryItem, BotsRegistry, RunnerData
from app.core.constants import (
    BLOCK_FOREGROUND_WHEN_SESSION_LOCKED,
    DEFAULT_INACTIVITY_TIMEOUT_SECONDS,
    BOTS_REGISTRY_FILE,
    EXECUTION_MODE_BACKGROUND,
    EXECUTION_MODE_FOREGROUND,
    RUNTIME_EVENT_TYPE_BOT_AUTO_UPDATE_FAILED,
    RUNTIME_EVENT_TYPE_BOT_INSTALL_FAILED,
    RUNTIME_EVENT_TYPE_FOREGROUND_SESSION,
    TMP_DIR,
)
from app.core.http_client import HttpClient
from app.core.json_store import load_model, save_model
from app.core.osplatform import kill_process_tree, robot_creationflags, venv_python
from app.core.paths import resolve_inside
from app.runtime import cleanup as process_cleanup
from app.runtime import (
    container_build,
    container_frames,
    container_guard,
    container_reporter,
    container_runtime,
    credential_pool,
    robot_guard,
    screen_check,
)
from app.runtime.bot_usage import REGISTRY_LOCK, bot_usage
from app.runtime.events import EventReporter
from app.runtime import maestro_events
from app.runtime.output_encoding import ROBOT_OUTPUT_ERRORS, decode_robot_line
from app.runtime.screenshot_reporter import acquire_screenshots, release_screenshots
from app.runtime.services import describe_session, is_input_desktop_available
from app.runtime.task_client import TaskApiClient
from app.sync.bot_sync import sync_bots
from app.sync.bot_installer import (
    git_pull_for_auto_update,
    install_or_update_bot,
    needs_install,
    register_install_failure,
    register_install_success,
)


LOG_LEVEL_INFO = "info"
LOG_LEVEL_WARNING = "warning"
LOG_LEVEL_ERROR = "error"

TASK_STATUS_RUNNING = "running"
TASK_STATUS_FINISHED = "finished"
TASK_STATUS_ERROR = "error"
TASK_STATUS_TIMEOUT = "timeout"
TASK_STATUS_CANCELED = "canceled"
TASK_STATUS_FORCED_STOP = "forced_stop"

ASYNC_LOG_QUEUE_MAX_SIZE = 2000
ASYNC_LOG_SHUTDOWN_TIMEOUT_SECONDS = 5
# Linhas por chamada de envio (o backend aceita até 500). Enquanto uma chamada está em andamento as novas linhas se
# acumulam na fila e a próxima chamada leva todas, então não há espera artificial.
ASYNC_LOG_BATCH_MAX_LINES = 100
STOP_STATUS_CHECK_INTERVAL_SECONDS = 5
# M4: carência entre o pedido de parada e o encerramento forçado, só para robô que usa Maestro (pode fechar a sessão do SAP).
GRACEFUL_STOP_SECONDS = 20
RESULT_JSON_MAX_BYTES = 1024 * 1024
MAX_CAPTURED_OUTPUT_LINES = 1000

# Robô avisa que a credencial não serviu: linha no stdout começando com o marcador,
# seguida de um JSON {"sistema","chave","motivo","mensagem"}. Código de saída 3
# significa o mesmo, mesmo sem a linha.
CREDENTIAL_ALERT_MARKER = "ORKAFLOW_ALERTA_CREDENCIAL"
CREDENTIAL_ALERT_EXIT_CODE = 3
CREDENTIAL_ALERT_MOTIVOS = {"senha_incorreta", "senha_expirada", "usuario_bloqueado"}
CREDENTIAL_ALERT_MOTIVO_DEFAULT = "invalida"
CREDENTIAL_ALERT_MESSAGE_MAX_LEN = 300

STDERR_ERROR_MARKERS = (
    "traceback",
    "exception",
    "error",
    "erro",
    "failed",
    "falha",
    "fatal",
    "critical",
)


@dataclass
class CredentialResolution:
    """
    O que o worker buscou de credencial para a task atual: qual foi (id e chaves) e os
    valores, só para mascarar nos logs do robô. Uma instância por task; nunca sai do processo.
    """

    credential_id: int | None = None
    keys: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    # Pool de credenciais: preenchido assim que o usuário é reservado, para a task SEMPRE conseguir liberá-lo no fim.
    pool_task_id: int | None = None

    def register(self, credential_id: int, keys: list[str], values: dict) -> None:
        self.credential_id = int(credential_id)
        self.keys = [str(key) for key in keys]
        self.secrets.extend(
            str(value)
            for value in values.values()
            if value is not None and len(str(value)) >= MIN_SECRET_LENGTH_TO_MASK
        )

    def as_dict(self) -> dict | None:
        """{"credential_id", "keys"} ou None quando a task não usou credencial."""
        if self.credential_id is None:
            return None
        return {"credential_id": self.credential_id, "keys": list(self.keys)}


class BotNotInRegistryError(RuntimeError):
    """O bot da task ainda não consta no registry local desta máquina."""


class TaskInactivityTimeout(subprocess.TimeoutExpired):
    """O robô ficou tempo demais sem emitir qualquer linha de saída."""


class TaskStopRequested(RuntimeError):
    def __init__(self, remote_status: str):
        super().__init__("Task interrompida por solicitacao remota.")
        self.remote_status = remote_status


def get_execution_mode(task_data: dict) -> str:
    execution_mode = str(
        task_data.get("execution_mode")
        or task_data.get("bot_execution_mode")
        or EXECUTION_MODE_BACKGROUND
    ).strip().lower()

    if execution_mode not in {EXECUTION_MODE_BACKGROUND, EXECUTION_MODE_FOREGROUND}:
        return EXECUTION_MODE_BACKGROUND

    return execution_mode


def execute_task(
    client: HttpClient,
    runner: RunnerData,
    task_data: dict,
    logger,
    events: EventReporter | None = None,
) -> None:
    # O client é compartilhado e renova o token sozinho (hook on_unauthorized),
    # então tasks longas não ficam presas por token vencido.
    api = TaskApiClient(
        client=client,
        runner_uuid=runner.uuid,
        runner_token=runner.runner_token,
    )

    task_id = int(task_data["task_id"])
    execution_mode = get_execution_mode(task_data)

    process: subprocess.Popen | None = None
    task_file: Path | None = None
    result_file: Path | None = None
    stop_file: Path | None = None
    maestro_state: maestro_events.MaestroState | None = None
    telemetry_collector: ProcessTelemetryCollector | None = None
    screenshots_acquired = False
    bot_running = None
    container_spec: container_runtime.ContainerSpec | None = None
    container_run: container_runtime.RunDir | None = None
    container_name = ""
    frame_reporter: container_frames.FrameReporter | None = None
    out_guard: container_guard.OutDirGuard | None = None
    credential_resolution: CredentialResolution | None = None
    lease_keeper: credential_pool.LeaseKeeper | None = None

    execution_started_at = datetime.now(UTC)
    bot_name_for_cleanup = ""

    if execution_mode == EXECUTION_MODE_FOREGROUND:
        process_cleanup.mark_foreground_started(task_id)

    try:
        try:
            bot = _resolve_bot_for_task(task_data)
        except BotNotInRegistryError:
            # Máquina nova ou bot recém-vinculado: busca os dados dos bots agora (rápido,
            # sem instalar tudo) e tenta de novo. A instalação é só a do bot desta task.
            _send_worker_task_log(
                api,
                task_id,
                logger,
                "Bot ainda não está nesta máquina; sincronizando a lista de bots com o backend...",
            )
            sync_bots(client, runner, install=False)
            bot = _resolve_bot_for_task(task_data)

        _warn_if_foreground_session_unavailable(
            execution_mode=execution_mode,
            api=api,
            task_id=task_id,
            logger=logger,
            events=events,
        )

        _check_foreground_screen(
            execution_mode=execution_mode,
            api=api,
            task_id=task_id,
            logger=logger,
            events=events,
        )

        # Modo container (só Linux, ligado por configuração e com imagem cadastrada): o bot vem pronto na imagem.
        container_spec = container_runtime.spec_for_bot(bot)
        if container_spec is None and container_build.build_enabled():
            container_spec = _build_container_spec(bot, api, task_id, logger)
        if container_spec is None:
            bot = _ensure_bot_ready(
                bot,
                api=api,
                task_id=task_id,
                logger=logger,
                events=events,
            )

        # Marca o bot como "em uso": sync e auto-update não mexem nos arquivos
        # dele enquanto esta execução estiver rodando.
        bot_running = bot_usage.running(bot.bot_id)
        bot_running.__enter__()

        if container_spec is None:
            python_exe = venv_python(bot.venv_path)
            # O entrypoint vem do backend: só roda se ficar dentro da pasta do robô (nada de "..\..\x.py" nem caminho absoluto).
            try:
                entrypoint = resolve_inside(Path(bot.local_path), bot.entrypoint or "main.py", "Entrypoint do bot")
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc

            if not python_exe.exists():
                raise RuntimeError(f"Python da venv não encontrado: {python_exe}")

            if not entrypoint.exists():
                raise RuntimeError(f"Entrypoint do bot não encontrado: {entrypoint}")
        else:
            # Dentro da imagem o entrypoint é relativo à pasta de trabalho; nunca absoluto nem com "..".
            try:
                resolve_inside(Path("/app-check"), bot.entrypoint or "main.py", "Entrypoint do bot")
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc

        credential_resolution = CredentialResolution()
        prepared_task_data = _prepare_task_data_for_execution(
            task_data=task_data,
            api=api,
            logger=logger,
            resolution=credential_resolution,
        )

        if credential_resolution.pool_task_id is not None:
            lease_keeper = credential_pool.LeaseKeeper(api, task_id, logger)
            lease_keeper.start()

        if container_spec is not None:
            # Container: a pasta da execução nasce antes e o task.json (com a senha) é escrito direto nela. Em tmpfs
            # (RAM) quando o servidor tem; nunca passa pela pasta temporária do disco.
            secret_dir = container_runtime.secret_base()
            if secret_dir is None:
                logger.warning(
                    "Sem tmpfs para os segredos da task (%s): usando o disco do servidor, como antes", task_id
                )
            container_run = container_runtime.RunDir.create(task_id, secret_base_dir=secret_dir)
            task_file = _write_task_payload_file(
                task_data=prepared_task_data,
                execution_mode=execution_mode,
                directory=container_run.in_dir,
                file_name="task.json",
            )
        else:
            task_file = _write_task_payload_file(
                task_data=prepared_task_data,
                execution_mode=execution_mode,
            )
        result_file = _build_result_file_path(task_id)

        api.update_status(
            task_id=task_id,
            status=TASK_STATUS_RUNNING,
            final_message="Task iniciada pelo worker.",
        )

        if container_spec is None:
            acquire_screenshots(api, logger)
            screenshots_acquired = True

        # Primeiro sinal de vida da execução local: o watchdog do backend usa os logs do worker
        # para saber que a task saiu do "iniciada" e não ficou presa.
        _send_worker_task_log(api, task_id, logger, "Execução local iniciada nesta máquina.")

        timeout_seconds = int(
            task_data.get("timeout_seconds")
            or bot.timeout_default
            or 300
        )

        env = os.environ.copy()

        task_env, secret_masker, secret_count = _load_task_environment(api, task_id, logger)
        # Valores da credencial também somem dos logs do robô.
        secret_masker = secret_masker.with_extra(credential_resolution.secrets)
        env.update(task_env)
        if task_env:
            _send_worker_task_log(
                api,
                task_id,
                logger,
                f"Variáveis de ambiente entregues ao robô: {len(task_env)} ({secret_count} secretas).",
            )
            env["ORKAFLOW_ENV_NAMES"] = ",".join(sorted(task_env))

        env["ORKAFLOW_TASK_FILE"] = str(task_file)
        env["ORKAFLOW_RESULT_FILE"] = str(result_file)
        env["ORKAFLOW_TASK_ID"] = str(task_id)
        env["ORKAFLOW_AUTOMATION_ID"] = str(task_data.get("automation_id") or "")
        env["ORKAFLOW_RUNNER_ID"] = str(runner.id)
        env["ORKAFLOW_RUNNER_UUID"] = runner.uuid
        env["ORKAFLOW_EXECUTION_MODE"] = execution_mode
        env["ORKAFLOW_WORKER_ROLE"] = "local"
        # M4: arquivo-sinal de parada graciosa; o robô (Maestro) consulta com maestro.stop_requested.
        stop_file = _build_stop_file_path(task_id)
        _clear_stop_file(stop_file)
        env["ORKAFLOW_STOP_FILE"] = str(stop_file)
        # P6: itens da fila de entrada reservados para esta task (arquivo lido por maestro.queue). Sem fila, nada muda.
        queue_file = _prepare_queue_file(api, task_id, logger)
        if queue_file is not None:
            env["ORKAFLOW_QUEUE_FILE"] = str(queue_file)

        popen_env = env
        popen_cwd: str | None = str(Path(bot.local_path)) if container_spec is None else None

        if container_spec is not None:
            # Pasta da execução: in/ (somente leitura para o robô) e out/ (escrita), no mesmo caminho dentro e fora.
            if container_run is None:  # segurança: normalmente já foi criada junto com o task.json
                container_run = container_runtime.RunDir.create(task_id)
                task_file = container_run.adopt(task_file, "task.json")
            result_file = container_run.out_dir / "result.json"
            stop_file = container_run.in_dir / "stop"
            if queue_file is not None:
                queue_file = container_run.adopt(queue_file, "queue.json")
                env["ORKAFLOW_QUEUE_FILE"] = str(queue_file)
            env["ORKAFLOW_TASK_FILE"] = str(task_file)
            env["ORKAFLOW_RESULT_FILE"] = str(result_file)
            env["ORKAFLOW_STOP_FILE"] = str(stop_file)
            env["ORKAFLOW_OUT_DIR"] = str(container_run.out_dir)

        if container_spec is None:
            command = [str(python_exe), str(entrypoint)]
        else:
            command = [container_spec.python, bot.entrypoint or "main.py"]
        if getattr(bot, "reads_task_file_arg", True):
            # Robô antigo: caminho do JSON em sys.argv[1] (o arquivo e as variáveis ORKAFLOW_* existem sempre).
            command.append(str(task_file))

        if container_spec is not None:
            container_name = container_runtime.container_name(runner.uuid, task_id)
            passed = {k: v for k, v in env.items() if k.startswith("ORKAFLOW_") or k in task_env}
            command = container_runtime.build_run_command(
                spec=container_spec,
                name=container_name,
                run=container_run,
                runner_uuid=runner.uuid,
                task_id=task_id,
                env_names=list(passed),
                command=command,
            )
            popen_env = container_runtime.client_env(passed)

        logger.info(
            "Executando task | task_id=%s execution_mode=%s command=%s",
            task_id,
            execution_mode,
            command,
        )

        print(f"Executando task {task_id} | modo={execution_mode}")

        bot_name_for_cleanup = bot.name or str(bot.bot_id)

        if execution_mode == EXECUTION_MODE_FOREGROUND:
            for message in process_cleanup.cleanup_before_foreground(task_id=task_id, logger=logger):
                _send_worker_task_log(api, task_id, logger, message, level=LOG_LEVEL_WARNING)

        net_before = psutil.net_io_counters()

        process = subprocess.Popen(
            command,
            cwd=popen_cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            # surrogateescape guarda os bytes que não são UTF-8 (acentos do console do Windows em cp1252) e o
            # _reader_thread os recupera; com "replace" eles viravam "�". Ver app/runtime/output_encoding.py.
            errors=ROBOT_OUTPUT_ERRORS,
            env=popen_env,
            shell=False,
            bufsize=1,
            creationflags=robot_creationflags(),
        )

        # M1: o robô (e tudo que ele abrir) entra num Job Object e o PID vai para a lista de órfãos. Falha não afeta a task.
        robot_guard.register_robot(process)
        if container_name:
            container_runtime.register(process.pid, container_name)
            # Em container não há tela do host: o print é o último quadro que o robô grava em out/.
            frame_reporter = container_frames.FrameReporter(
                api, container_run.out_dir, logger, container_name=container_name
            )
            frame_reporter.start()

            def _out_exceeded(size: int, limit: int, _name=container_name, _task=task_id) -> None:
                _send_worker_task_log(
                    api, _task, logger,
                    f"A pasta de saída do container passou de {limit // (1024 * 1024)} MB "
                    f"({size // (1024 * 1024)} MB): container encerrado para proteger o disco do servidor.",
                    level=LOG_LEVEL_ERROR,
                )
                container_runtime.kill_container(_name)  # sem carência: o disco está enchendo agora
                container_runtime.remove_container(_name)

            out_guard = container_guard.OutDirGuard(
                container_run.out_dir, container_guard.out_limit_bytes(), _out_exceeded
            )
            out_guard.start()

        if container_name:
            # Container: mede o cgroup do container (o processo cliente do engine quase não consome nada).
            telemetry_collector = ContainerTelemetryCollector(
                process.pid, container_name, cidfile=container_run.cidfile if container_run else None
            )
            net_before = None  # rede da máquina não é a do container; fica sem o dado em vez de mentir
            _collector = telemetry_collector
            container_reporter.REGISTRY.add(
                container_name, task_id, getattr(container_spec, "image", None),
                sampler=lambda c=_collector: (
                    c.cpu_samples[-1] if c.cpu_samples else None,
                    c.process_memory_samples_mb[-1] if c.process_memory_samples_mb else None,
                ),
            )
        else:
            telemetry_collector = ProcessTelemetryCollector(process.pid)
        telemetry_collector.start()

        if process.stdout is None or process.stderr is None:
            raise RuntimeError("stdout/stderr do processo não foram inicializados.")

        credential_alert_lines: list[str] = []
        # Robô com a biblioteca maestro: o que ele contou (fim, etapa, prints). Vazio sem maestro.
        maestro_state = maestro_events.MaestroState()
        stdout_text, stderr_text = _consume_process_output_live(
            process=process,
            timeout_seconds=timeout_seconds,
            inactivity_timeout_seconds=_resolve_inactivity_timeout(task_data),
            masker=secret_masker,
            logger=logger,
            task_id=task_id,
            api=api,
            credential_alert_lines=credential_alert_lines,
            maestro_state=maestro_state,
            stop_file=stop_file,
        )

        telemetry = telemetry_collector.stop(
            execution_started_at=execution_started_at,
            execution_finished_at=datetime.now(UTC),
            exit_code=process.returncode,
            net_before=net_before,
            net_after=psutil.net_io_counters(),
            telemetry_status="finished" if process.returncode == 0 else "error",
            message=(
                "Task finalizada com sucesso."
                if process.returncode == 0
                else f"Bot finalizou com código de saída {process.returncode}."
            ),
            execution_mode=execution_mode,
        )

        try:
            _send_telemetry(api, task_id, telemetry, logger)
        except Exception:
            logger.exception("Falha ao enviar telemetria da task | task_id=%s", task_id)

        credential_alert = _build_credential_alert(
            exit_code=process.returncode,
            marker_line=credential_alert_lines[-1] if credential_alert_lines else None,
            credential=credential_resolution.as_dict(),
        )
        if credential_alert is not None:
            # A mensagem pode carregar a linha crua do robô: mascara antes de sair da máquina.
            credential_alert["mensagem"] = secret_masker.mask(credential_alert["mensagem"])
            # Antes do finish: o backend marca a credencial e avisa os responsáveis.
            # Falha aqui não pode travar o encerramento normal da task.
            _send_credential_alert_safely(api, task_id, credential_alert, logger)

        if process.returncode == 0:
            result_json = _read_task_result_json(
                result_file=result_file,
                api=api,
                task_id=task_id,
                logger=logger,
            )
            api.finish_task(
                task_id=task_id,
                status=TASK_STATUS_FINISHED,
                final_message=_maestro_final_message(maestro_state, "Task finalizada com sucesso."),
                items_processed=_maestro_items(maestro_state, "items_processed", 0),
                items_failed=_maestro_items(maestro_state, "items_failed", 0),
                result_json=result_json,
            )

            logger.info("Task finalizada com sucesso | task_id=%s", task_id)
            print(f"Task finalizada com sucesso | task_id={task_id}")
            return

        error_message = f"Bot finalizou com código de saída {process.returncode}."
        error_type = "bot_exit_code"
        is_retryable = False
        if maestro_state.end is not None and maestro_state.end.status == "error":
            # O robô explicou o erro pelo maestro: usa a explicação dele.
            error_message = maestro_state.end.message
            error_type = maestro_events.error_type_for(maestro_state.end, error_type)
            is_retryable = bool(maestro_state.end.retryable)
        if credential_alert is not None and process.returncode == CREDENTIAL_ALERT_EXIT_CODE:
            error_message = f"Credencial inválida: {credential_alert['mensagem']} Bot finalizou com código de saída {process.returncode}."
            error_type = "credential_invalid"
            is_retryable = False
        trace_text = _build_stacktrace(stderr_text, stdout_text, maestro_state)
        error_screenshot_base64 = _load_maestro_screenshot_base64(maestro_state, logger)

        try:
            api.send_error(
                task_id=task_id,
                error_type=error_type,
                message=error_message,
                stacktrace=trace_text,
                code=str(process.returncode),
                is_retryable=is_retryable,
                error_screenshot_base64=error_screenshot_base64,
            )
        except Exception as exc:
            logger.exception("Falha ao registrar task_error | task_id=%s", task_id)
            final_message = _compose_error_final_message(
                error_message,
                trace_text,
                f"Falha ao registrar task_error: {exc}",
            )
        else:
            final_message = _compose_error_final_message(error_message, trace_text)

        api.finish_task(
            task_id=task_id,
            status=TASK_STATUS_ERROR,
            final_message=final_message,
            items_processed=_maestro_items(maestro_state, "items_processed", 0),
            items_failed=_maestro_items(maestro_state, "items_failed", 1),
        )

        logger.error("Task finalizada com erro | task_id=%s returncode=%s", task_id, process.returncode)
        print(f"Task finalizada com erro | task_id={task_id} | exit_code={process.returncode}")

        _cleanup_after_failure(
            api=api,
            task_id=task_id,
            logger=logger,
            bot_name=bot_name_for_cleanup,
            output_text="\n".join(filter(None, [stderr_text, stdout_text])),
            is_foreground=execution_mode == EXECUTION_MODE_FOREGROUND,
        )

    except TaskStopRequested as exc:
        stop_message = "Task interrompida por solicitacao remota."

        telemetry = None
        if telemetry_collector is not None:
            try:
                telemetry = telemetry_collector.stop(
                    execution_started_at=execution_started_at,
                    execution_finished_at=datetime.now(UTC),
                    exit_code=None,
                    net_before=None,
                    net_after=psutil.net_io_counters(),
                    telemetry_status="canceled",
                    message=stop_message,
                    execution_mode=execution_mode,
                )
            except Exception:
                logger.exception("Falha ao coletar telemetria de parada | task_id=%s", task_id)

        if telemetry is not None:
            try:
                _send_telemetry(api, task_id, telemetry, logger)
            except Exception:
                logger.exception("Falha ao enviar telemetria de parada | task_id=%s", task_id)

        try:
            api.send_log(
                task_id=task_id,
                level=LOG_LEVEL_WARNING,
                message=stop_message,
                event_code="remote_stop",
            )
        except Exception:
            logger.exception("Falha ao registrar log de parada | task_id=%s", task_id)

        if exc.remote_status != TASK_STATUS_FORCED_STOP:
            try:
                api.finish_task(
                    task_id=task_id,
                    status=TASK_STATUS_CANCELED,
                    final_message=stop_message,
                    items_processed=0,
                    items_failed=1,
                )
            except Exception:
                logger.exception("Falha ao finalizar task cancelada | task_id=%s", task_id)

        logger.warning("Task interrompida por parada remota | task_id=%s", task_id)
        print(f"Task interrompida por parada remota | task_id={task_id}")

    except subprocess.TimeoutExpired as timeout_exc:
        if process and process.pid:
            _kill_process_tree(process.pid)

        is_inactivity = isinstance(timeout_exc, TaskInactivityTimeout)
        timeout_message = (
            (
                f"Task encerrada pelo worker: o robô ficou {int(timeout_exc.timeout)}s "
                "sem emitir nenhuma saída (possível travamento)."
            )
            if is_inactivity
            else "Task excedeu o timeout e foi encerrada pelo worker."
        )
        timeout_code = "INACTIVITY_TIMEOUT" if is_inactivity else "TIMEOUT"

        telemetry = None
        if telemetry_collector is not None:
            try:
                telemetry = telemetry_collector.stop(
                    execution_started_at=execution_started_at,
                    execution_finished_at=datetime.now(UTC),
                    exit_code=None,
                    net_before=None,
                    net_after=psutil.net_io_counters(),
                    telemetry_status="timeout",
                    message=timeout_message,
                    execution_mode=execution_mode,
                )
            except Exception:
                logger.exception("Falha ao coletar telemetria de timeout | task_id=%s", task_id)

        if telemetry is not None:
            try:
                _send_telemetry(api, task_id, telemetry, logger)
            except Exception:
                logger.exception("Falha ao enviar telemetria de timeout | task_id=%s", task_id)

        try:
            api.send_log(
                task_id=task_id,
                level=LOG_LEVEL_ERROR,
                message=timeout_message,
                error_type="timeout",
            )
        except Exception:
            logger.exception("Falha ao registrar log de timeout | task_id=%s", task_id)

        try:
            api.send_error(
                task_id=task_id,
                error_type="timeout",
                message=timeout_message,
                stacktrace="TimeoutExpired",
                code=timeout_code,
                is_retryable=False,
            )
            final_message = _compose_error_final_message(timeout_message, "TimeoutExpired")
        except Exception as exc:
            logger.exception("Falha ao registrar erro de timeout | task_id=%s", task_id)
            final_message = _compose_error_final_message(
                timeout_message,
                "TimeoutExpired",
                f"Falha ao registrar task_error: {exc}",
            )

        try:
            api.finish_task(
                task_id=task_id,
                status=TASK_STATUS_TIMEOUT,
                final_message=final_message,
                items_processed=0,
                items_failed=1,
            )
        except Exception:
            logger.exception("Falha ao finalizar task com timeout | task_id=%s", task_id)

        logger.error("Task finalizada por timeout | task_id=%s", task_id)
        print(f"Task finalizada por timeout | task_id={task_id}")

        _cleanup_after_failure(
            api=api,
            task_id=task_id,
            logger=logger,
            bot_name=bot_name_for_cleanup,
            output_text="",
            is_foreground=execution_mode == EXECUTION_MODE_FOREGROUND,
        )

    except Exception as exc:
        from app.core.log_masking import mask_url_credentials

        message = mask_url_credentials(f"Erro ao executar task: {exc}")
        stacktrace = mask_url_credentials(traceback.format_exc())

        telemetry = None
        if telemetry_collector is not None:
            try:
                telemetry = telemetry_collector.stop(
                    execution_started_at=execution_started_at,
                    execution_finished_at=datetime.now(UTC),
                    exit_code=process.returncode if process else None,
                    net_before=None,
                    net_after=psutil.net_io_counters(),
                    telemetry_status="execution_error",
                    message=message,
                    execution_mode=execution_mode,
                )
            except Exception:
                logger.exception("Falha ao coletar telemetria de erro | task_id=%s", task_id)

        if telemetry is not None:
            try:
                _send_telemetry(api, task_id, telemetry, logger)
            except Exception:
                logger.exception("Falha ao enviar telemetria de erro | task_id=%s", task_id)

        logger.exception("Erro ao executar task | task_id=%s", task_id)

        try:
            api.send_log(
                task_id=task_id,
                level=LOG_LEVEL_ERROR,
                message=message,
                error_type="execution_error",
            )
        except Exception:
            logger.exception("Falha ao registrar log de erro | task_id=%s", task_id)

        try:
            api.send_error(
                task_id=task_id,
                error_type="execution_error",
                message=message,
                stacktrace=stacktrace,
                code="EXECUTION_ERROR",
                is_retryable=False,
            )
            final_message = _compose_error_final_message(message, stacktrace)
        except Exception as api_exc:
            logger.exception("Falha ao registrar erro da task | task_id=%s", task_id)
            final_message = _compose_error_final_message(
                message,
                stacktrace,
                f"Falha ao registrar task_error: {api_exc}",
            )

        try:
            api.finish_task(
                task_id=task_id,
                status=TASK_STATUS_ERROR,
                final_message=final_message,
                items_processed=0,
                items_failed=1,
            )
        except Exception:
            logger.exception("Falha ao finalizar task com erro | task_id=%s", task_id)

        print(f"Task finalizada com erro | task_id={task_id}")

    finally:
        if container_name:
            # Matar o cliente do engine não mata o container: destrói pelo nome, em qualquer término.
            container_runtime.remove_container(container_name)
            container_reporter.REGISTRY.remove(container_name)

        if process is not None:
            container_runtime.unregister(process.pid)
            robot_guard.release_robot(process.pid)

        if execution_mode == EXECUTION_MODE_FOREGROUND:
            process_cleanup.mark_foreground_finished(task_id)

        if screenshots_acquired:
            try:
                release_screenshots(logger)
            except Exception:
                logger.exception("Falha ao finalizar ScreenshotReporter | task_id=%s", task_id)

        if bot_running is not None:
            try:
                bot_running.__exit__(None, None, None)
            except Exception:
                logger.exception("Falha ao liberar uso do bot | task_id=%s", task_id)

        if telemetry_collector is not None:
            telemetry_collector.ensure_stopped()

        if task_file and task_file.exists():
            try:
                task_file.unlink()
            except Exception:
                logger.warning("Não foi possível remover o arquivo temporário da task: %s", task_file)

        _clear_stop_file(stop_file)
        _clear_stop_file(_build_queue_file_path(task_id))
        if result_file and result_file.exists():
            try:
                result_file.unlink()
            except Exception:
                logger.warning("Não foi possível remover o arquivo temporário de resultado: %s", result_file)

        if out_guard is not None:
            out_guard.stop()
        if frame_reporter is not None:
            try:
                frame_reporter.stop(send_final=True)
            except Exception:
                logger.exception("Falha ao finalizar o envio de quadros | task_id=%s", task_id)

        if lease_keeper is not None:
            lease_keeper.stop()

        if container_run is not None:
            container_run.remove()

        # Usuário do pool: só volta a ficar livre na hora com o container comprovadamente destruído.
        if credential_resolution is not None and credential_resolution.pool_task_id is not None:
            gone = True if not container_name else container_runtime.container_gone(container_name)
            credential_pool.confirm_released(api, task_id, logger, container_gone=gone)

        _cleanup_maestro_screenshots(maestro_state, logger)


class ProcessTelemetryCollector:
    def __init__(self, pid: int, interval_seconds: float = 1.0) -> None:
        self.pid = pid
        self.interval_seconds = interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self.cpu_samples: list[float] = []
        self.memory_machine_samples_mb: list[float] = []
        self.process_memory_samples_mb: list[float] = []

        self.disk_read_bytes_last: int | None = None
        self.disk_write_bytes_last: int | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"telemetry-{self.pid}",
        )
        self._thread.start()

    def stop(
        self,
        *,
        execution_started_at: datetime,
        execution_finished_at: datetime,
        exit_code: int | None,
        net_before,
        net_after,
        telemetry_status: str,
        message: str | None,
        execution_mode: str,
    ) -> dict:
        self._stop_event.set()

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

        duration_seconds = round((execution_finished_at - execution_started_at).total_seconds(), 3)

        disk_read_mb = None
        disk_write_mb = None

        if self.disk_read_bytes_last is not None:
            disk_read_mb = round(self.disk_read_bytes_last / (1024 * 1024), 3)

        if self.disk_write_bytes_last is not None:
            disk_write_mb = round(self.disk_write_bytes_last / (1024 * 1024), 3)

        net_sent_mb = None
        net_recv_mb = None

        if net_before is not None and net_after is not None:
            net_sent_mb = round(max(0, net_after.bytes_sent - net_before.bytes_sent) / (1024 * 1024), 3)
            net_recv_mb = round(max(0, net_after.bytes_recv - net_before.bytes_recv) / (1024 * 1024), 3)

        payload = {
            "cpu_samples": self.cpu_samples,
            "memory_machine_samples_mb": self.memory_machine_samples_mb,
            "process_memory_samples_mb": self.process_memory_samples_mb,
            "disk_read_mb": disk_read_mb,
            "disk_write_mb": disk_write_mb,
            "net_sent_mb": net_sent_mb,
            "net_recv_mb": net_recv_mb,
            "execution_mode": execution_mode,
        }

        return {
            "captured_at": execution_finished_at.isoformat(),
            "execution_started_at": execution_started_at.isoformat(),
            "execution_finished_at": execution_finished_at.isoformat(),
            "duration_seconds": duration_seconds,
            "cpu_percent_avg": _avg_or_none(self.cpu_samples),
            "cpu_percent_peak": _max_or_none(self.cpu_samples),
            "memory_used_mb_avg": _avg_or_none(self.memory_machine_samples_mb),
            "memory_used_mb_peak": _max_or_none(self.memory_machine_samples_mb),
            "process_memory_mb_peak": _max_or_none(self.process_memory_samples_mb),
            "disk_read_mb": disk_read_mb,
            "disk_write_mb": disk_write_mb,
            "net_sent_mb": net_sent_mb,
            "net_recv_mb": net_recv_mb,
            "exit_code": exit_code,
            "telemetry_status": telemetry_status,
            "message": message,
            "payload_json": json.dumps(payload, ensure_ascii=False),
        }

    def ensure_stopped(self) -> None:
        self._stop_event.set()

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1)

    def _run(self) -> None:
        try:
            proc = psutil.Process(self.pid)
            proc.cpu_percent(interval=None)

            while not self._stop_event.is_set():
                if not proc.is_running():
                    break

                try:
                    self.cpu_samples.append(round(psutil.cpu_percent(interval=None), 3))
                except Exception:
                    pass

                try:
                    memory_machine = psutil.virtual_memory()
                    self.memory_machine_samples_mb.append(round(memory_machine.used / (1024 * 1024), 3))
                except Exception:
                    pass

                try:
                    proc_memory = proc.memory_info().rss
                    self.process_memory_samples_mb.append(round(proc_memory / (1024 * 1024), 3))
                except Exception:
                    pass

                try:
                    io = proc.io_counters()
                    self.disk_read_bytes_last = getattr(io, "read_bytes", None)
                    self.disk_write_bytes_last = getattr(io, "write_bytes", None)
                except Exception:
                    pass

                time.sleep(self.interval_seconds)

        except Exception:
            return


class ContainerTelemetryCollector(ProcessTelemetryCollector):
    """Mesmo formato de telemetria, medido no cgroup do container: CPU (100 = um núcleo), memória e pico."""

    def __init__(self, pid: int, container_name: str, interval_seconds: float = 1.0, cidfile: Path | None = None) -> None:
        super().__init__(pid, interval_seconds)
        self.container_name = container_name
        self.cidfile = cidfile

    def _run(self) -> None:
        try:
            cgroup = None
            while cgroup is None and not self._stop_event.is_set():
                if self.cidfile is not None:
                    cgroup = container_runtime.cgroup_dir_from_cid(self.cidfile)
                if cgroup is None and self.cidfile is None:
                    cgroup = container_runtime.cgroup_dir(self.container_name)
                if cgroup is None:
                    self._stop_event.wait(1.0)
            if cgroup is None:
                return

            previous = container_runtime.read_cgroup_sample(cgroup)
            previous_at = time.time()
            peak_bytes = 0

            while not self._stop_event.is_set():
                self._stop_event.wait(self.interval_seconds)
                sample = container_runtime.read_cgroup_sample(cgroup)
                now = time.time()
                if sample["memory_bytes"] is None and sample["cpu_usec"] is None:
                    break  # cgroup sumiu: o container terminou
                if sample["cpu_usec"] is not None and previous["cpu_usec"] is not None:
                    self.cpu_samples.append(
                        container_runtime.cpu_percent(previous["cpu_usec"], sample["cpu_usec"], now - previous_at)
                    )
                if sample["memory_bytes"] is not None:
                    self.process_memory_samples_mb.append(round(sample["memory_bytes"] / (1024 * 1024), 3))
                if sample["memory_peak_bytes"] is not None:
                    peak_bytes = max(peak_bytes, sample["memory_peak_bytes"])
                try:
                    self.memory_machine_samples_mb.append(round(psutil.virtual_memory().used / (1024 * 1024), 3))
                except Exception:  # noqa: BLE001
                    pass
                previous, previous_at = sample, now

            if peak_bytes:
                # O pico do kernel pode ser maior que qualquer amostra: entra como última amostra.
                self.process_memory_samples_mb.append(round(peak_bytes / (1024 * 1024), 3))
        except Exception:  # noqa: BLE001
            return


def _send_telemetry(api: TaskApiClient, task_id: int, telemetry: dict, logger) -> None:
    api.send_telemetry(
        task_id=task_id,
        captured_at=telemetry.get("captured_at"),
        execution_started_at=telemetry.get("execution_started_at"),
        execution_finished_at=telemetry.get("execution_finished_at"),
        duration_seconds=telemetry.get("duration_seconds"),
        cpu_percent_avg=telemetry.get("cpu_percent_avg"),
        cpu_percent_peak=telemetry.get("cpu_percent_peak"),
        memory_used_mb_avg=telemetry.get("memory_used_mb_avg"),
        memory_used_mb_peak=telemetry.get("memory_used_mb_peak"),
        process_memory_mb_peak=telemetry.get("process_memory_mb_peak"),
        disk_read_mb=telemetry.get("disk_read_mb"),
        disk_write_mb=telemetry.get("disk_write_mb"),
        net_sent_mb=telemetry.get("net_sent_mb"),
        net_recv_mb=telemetry.get("net_recv_mb"),
        exit_code=telemetry.get("exit_code"),
        telemetry_status=telemetry.get("telemetry_status"),
        message=telemetry.get("message"),
        payload_json=telemetry.get("payload_json"),
    )

    logger.info("Telemetria enviada com sucesso | task_id=%s", task_id)


def _send_worker_task_log(
    api: TaskApiClient,
    task_id: int,
    logger,
    message: str,
    level: str = LOG_LEVEL_INFO,
) -> None:
    if level == LOG_LEVEL_ERROR:
        logger.error("[WORKER][task_id=%s] %s", task_id, message)
    else:
        logger.info("[WORKER][task_id=%s] %s", task_id, message)

    try:
        api.send_log(
            task_id=task_id,
            level=level,
            message=f"[worker] {message}",
            event_code="worker_log",
        )
    except Exception:
        logger.warning("Falha ao enviar log do worker | task_id=%s", task_id)


def _resolve_bot_for_task(task_data: dict) -> BotRegistryItem:
    registry = load_model(BOTS_REGISTRY_FILE, BotsRegistry)

    if not registry:
        # Arquivo ainda não existe (máquina nova): a sincronização sob demanda o cria.
        raise BotNotInRegistryError("bots_registry.json não encontrado.")

    task_bot_id = task_data.get("bot_id")
    task_bot_version_id = task_data.get("bot_version_id")

    for bot in registry.bots:
        if task_bot_id is not None and str(bot.bot_id) == str(task_bot_id):
            if task_bot_version_id is None or bot.bot_version_id == task_bot_version_id:
                return bot

    if task_bot_version_id is not None:
        for bot in registry.bots:
            if bot.bot_version_id == task_bot_version_id:
                return bot

    raise BotNotInRegistryError(
        f"Bot não encontrado no registry local para task_id={task_data.get('task_id')} "
        f"bot_id={task_bot_id} bot_version_id={task_bot_version_id}"
    )


ENV_RESERVED_PREFIX = "ORKAFLOW_"
ENV_RESERVED_NAMES = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "USERPROFILE", "USERNAME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "COMPUTERNAME",
    "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
}
MIN_SECRET_LENGTH_TO_MASK = 4


class SecretMasker:
    """Troca valores de variáveis secretas por *** em qualquer texto (logs do robô)."""

    def __init__(self, secrets: list[str]) -> None:
        # mais longos primeiro, para um segredo que contém outro ser mascarado inteiro
        self._secrets = sorted(
            {s for s in secrets if s and len(s) >= MIN_SECRET_LENGTH_TO_MASK},
            key=len,
            reverse=True,
        )

    def mask(self, text: str) -> str:
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "***")
        return text

    @property
    def secrets(self) -> list[str]:
        return list(self._secrets)

    def with_extra(self, secrets: list[str]) -> "SecretMasker":
        """Novo mascarador com os segredos atuais mais estes (ex.: valores de credencial)."""
        return SecretMasker(self._secrets + list(secrets))


def _load_task_environment(api: TaskApiClient, task_id: int, logger) -> tuple[dict[str, str], SecretMasker, int]:
    """
    Busca as variáveis de ambiente da task no backend. Devolve (variáveis, mascarador de
    segredos, quantidade de secretas). Backend antigo sem o endpoint (404) = sem variáveis;
    qualquer outra falha derruba a task com mensagem clara (não roda o robô sem a config).
    """
    try:
        response = api.resolve_task_env(task_id)
    except Exception as exc:
        if "HTTP 404" in str(exc):
            logger.warning("Backend sem endpoint de variáveis de ambiente (404); seguindo sem elas.")
            return {}, SecretMasker([]), 0
        raise RuntimeError(f"Não foi possível obter as variáveis de ambiente da task: {exc}") from exc

    raw = response.get("variables") or {}
    secret_names = set(response.get("secret_names") or [])

    variables = {
        str(name): "" if value is None else str(value)
        for name, value in raw.items()
        if str(name).upper() not in ENV_RESERVED_NAMES
        and not str(name).upper().startswith(ENV_RESERVED_PREFIX)
    }
    masker = SecretMasker([variables[name] for name in variables if name in secret_names])
    return variables, masker, len([n for n in variables if n in secret_names])


def _warn_if_foreground_session_unavailable(
    *,
    execution_mode: str,
    api: TaskApiClient,
    task_id: int,
    logger,
    events: EventReporter | None,
) -> None:
    """
    Automação com foco (SAP GUI etc.) precisa de sessão Windows ativa e
    desbloqueada. Por padrão só avisa (log da task + evento); com
    BLOCK_FOREGROUND_WHEN_SESSION_LOCKED = True a task falha com mensagem clara.
    """
    if execution_mode != EXECUTION_MODE_FOREGROUND:
        return

    if is_input_desktop_available():
        return

    message = (
        "A sessão do Windows parece bloqueada ou desconectada; automações com foco "
        f"de tela podem falhar. ({describe_session()})"
    )

    _send_worker_task_log(api, task_id, logger, message, level=LOG_LEVEL_WARNING)

    if events is not None:
        events.report(
            RUNTIME_EVENT_TYPE_FOREGROUND_SESSION,
            message,
            reason="session_locked",
            task_id=task_id,
            execution_mode=execution_mode,
        )

    if BLOCK_FOREGROUND_WHEN_SESSION_LOCKED:
        raise RuntimeError(message)


def _check_foreground_screen(
    *,
    execution_mode: str,
    api: TaskApiClient,
    task_id: int,
    logger,
    events: EventReporter | None,
    info_reader=None,
    config: dict | None = None,
) -> None:
    """M3: registra a tela (resolução e escala) no log da task foreground; avisa se divergir do que a máquina declarou
    e só falha a task se `block` estiver ligado. Qualquer falha técnica aqui é ignorada."""
    if execution_mode != EXECUTION_MODE_FOREGROUND:
        return
    try:
        info = (info_reader or screen_check.read_screen_info)()
        if info is None:
            return
        config = config if config is not None else screen_check.load_config()
        problems = screen_check.find_problems(config, info)
        if not problems:
            _send_worker_task_log(api, task_id, logger, f"Tela da máquina: {info.describe()}.")
            return
        message = "A tela da máquina não bate com o esperado: " + "; ".join(problems) + ". Robôs por imagem podem falhar."
        _send_worker_task_log(api, task_id, logger, message, level=LOG_LEVEL_WARNING)
        if events is not None:
            events.report(
                RUNTIME_EVENT_TYPE_FOREGROUND_SESSION, message, reason="screen_mismatch", task_id=task_id,
                execution_mode=execution_mode,
            )
        blocking = bool(config.get("block"))
    except Exception:  # noqa: BLE001
        logger.exception("Falha ao checar a tela (ignorada) | task_id=%s", task_id)
        return
    if blocking:
        raise RuntimeError(message)


def _ensure_bot_ready(
    bot: BotRegistryItem,
    api: TaskApiClient,
    task_id: int,
    logger,
    events: EventReporter | None = None,
) -> BotRegistryItem:
    with REGISTRY_LOCK:
        registry = load_model(BOTS_REGISTRY_FILE, BotsRegistry)

    if not registry:
        raise RuntimeError("bots_registry.json não encontrado.")

    target: BotRegistryItem | None = None

    for item in registry.bots:
        if item.bot_id == bot.bot_id:
            target = item
            break

    if not target:
        raise RuntimeError(f"Bot {bot.bot_id} não encontrado no registry.")

    if not target.linked:
        raise RuntimeError(f"Bot {target.bot_id} está desvinculado do runner.")

    force_reinstall = False

    if target.auto_update and target.local_path:
        # Atualização automática: git pull forçado a cada execução, sem validar
        # versão. Se o bot já está rodando em outra task, adia (não troca os
        # arquivos debaixo de uma execução em andamento).
        exclusive = bot_usage.try_exclusive(target.bot_id)

        if exclusive is None:
            _send_worker_task_log(
                api,
                task_id,
                logger,
                "auto_update adiado: o bot já está em execução em outra task.",
            )
        else:
            try:
                with exclusive:
                    new_commit = git_pull_for_auto_update(
                        Path(target.local_path),
                        branch=target.branch,
                        progress_callback=lambda msg: _send_worker_task_log(api, task_id, logger, msg),
                        source_url=target.repository_url,
                    )

                if new_commit and new_commit != target.installed_commit:
                    _send_worker_task_log(
                        api,
                        task_id,
                        logger,
                        f"auto_update: novo commit {new_commit[:12]} — dependências serão revalidadas.",
                    )
                    force_reinstall = True

                    try:
                        api.register_auto_version(
                            bot_id=target.bot_id,
                            commit_hash=new_commit,
                            branch=target.branch,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Falha ao registrar auto_version no backend | bot_id=%s erro=%s",
                            target.bot_id,
                            exc,
                        )
            except Exception as exc:
                message = (
                    f"auto_update falhou ({exc}). Executando com a versão local "
                    f"do bot {target.name or target.bot_id}."
                )
                logger.warning("Falha no auto_update do bot %s: %s", target.bot_id, exc)
                _send_worker_task_log(api, task_id, logger, message, level=LOG_LEVEL_WARNING)

                if events is not None:
                    events.report(
                        RUNTIME_EVENT_TYPE_BOT_AUTO_UPDATE_FAILED,
                        message,
                        reason="git_pull_failed",
                        task_id=task_id,
                        bot_id=target.bot_id,
                    )

    if not (force_reinstall or needs_install(target)):
        return target

    _send_worker_task_log(
        api,
        task_id,
        logger,
        f"Bot {target.name or target.bot_id} precisa ser preparado antes da task.",
    )

    with bot_usage.exclusive(target.bot_id):
        # Outra task pode ter preparado o bot enquanto esta esperava a vez.
        with REGISTRY_LOCK:
            fresh = load_model(BOTS_REGISTRY_FILE, BotsRegistry)

        if fresh:
            for item in fresh.bots:
                if item.bot_id == target.bot_id:
                    target = item
                    break

        if force_reinstall or needs_install(target):
            try:
                result = install_or_update_bot(
                    target,
                    progress_callback=lambda message: _send_worker_task_log(
                        api,
                        task_id,
                        logger,
                        message,
                    ),
                )
            except Exception as exc:
                target.last_install_status = "error"
                target.last_install_message = str(exc)
                register_install_failure(target, datetime.now(UTC))
                _save_bot_in_registry(target)

                if events is not None:
                    events.report(
                        RUNTIME_EVENT_TYPE_BOT_INSTALL_FAILED,
                        f"Falha ao preparar bot {target.name or target.bot_id}: {exc}",
                        reason="install_failed",
                        task_id=task_id,
                        bot_id=target.bot_id,
                    )
                raise

            target.local_path = result.local_path
            target.venv_path = result.venv_path
            target.installed_version = target.expected_version
            target.installed_commit = result.installed_commit
            target.requirements_hash = result.requirements_hash
            target.last_install_status = "ok"
            target.last_install_message = result.message
            register_install_success(target)
            _save_bot_in_registry(target)

    return target


def _cleanup_after_failure(
    *,
    api: TaskApiClient,
    task_id: int,
    logger,
    bot_name: str,
    output_text: str,
    is_foreground: bool,
) -> None:
    """Encerra processos que sobraram (SAP etc.) depois de uma falha; nunca levanta exceção."""
    try:
        messages = process_cleanup.cleanup_after_failure(
            task_id=task_id,
            bot_name=bot_name,
            output_text=output_text,
            logger=logger,
            is_foreground=is_foreground,
        )
        for message in messages:
            _send_worker_task_log(api, task_id, logger, message, level=LOG_LEVEL_WARNING)
    except Exception:
        logger.exception("Falha na limpeza de processos após erro | task_id=%s", task_id)


def _save_bot_in_registry(bot: BotRegistryItem) -> None:
    """Atualiza só este bot no registry, sem perder alterações de outras threads."""
    with REGISTRY_LOCK:
        registry = load_model(BOTS_REGISTRY_FILE, BotsRegistry) or BotsRegistry(bots=[])

        for index, item in enumerate(registry.bots):
            if item.bot_id == bot.bot_id:
                registry.bots[index] = bot
                break
        else:
            registry.bots.append(bot)

        save_model(BOTS_REGISTRY_FILE, registry)


def _prepare_task_data_for_execution(
    task_data: dict,
    api: TaskApiClient,
    logger,
    resolution: CredentialResolution | None = None,
) -> dict:
    prepared = dict(task_data)
    original_parameters = task_data.get("parameters") or []

    prepared_parameters: list[dict] = []

    for param in original_parameters:
        prepared_parameters.append(
            _resolve_parameter_for_execution(
                param=param,
                api=api,
                logger=logger,
                task_id=_safe_int(task_data.get("task_id")),
                resolution=resolution,
            )
        )

    prepared["parameters"] = prepared_parameters
    prepared["execution_mode"] = get_execution_mode(task_data)

    return prepared


def _safe_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _resolve_parameter_for_execution(
    param: dict,
    api: TaskApiClient,
    logger,
    task_id: int | None = None,
    resolution: CredentialResolution | None = None,
) -> dict:
    if not isinstance(param, dict):
        return param

    if param.get("parameter_name") != "parameters_json":
        return param

    raw_value = param.get("parameter_value")

    if not raw_value or not isinstance(raw_value, str):
        return param

    try:
        parsed_value = json.loads(raw_value)
    except Exception:
        return param

    if not isinstance(parsed_value, dict):
        return param

    dados_acesso = parsed_value.get("dados_acesso")

    if not isinstance(dados_acesso, dict):
        return param

    credential_id = dados_acesso.get("credential_id")
    itens = dados_acesso.get("itens")
    pool = dados_acesso.get("credential_pool")

    if pool and not credential_id and isinstance(itens, dict) and itens and task_id is not None:
        # Pool de credenciais: o worker reserva um usuário livre e segue o caminho de sempre com o id reservado.
        if resolution is not None:
            resolution.pool_task_id = task_id  # antes de pedir: se algo falhar no meio, o fim ainda libera
        try:
            credential_id = credential_pool.acquire(api, task_id, pool, logger)
        except Exception as exc:
            logger.exception("Falha ao reservar usuário no pool de credenciais | pool=%s erro=%s", pool, exc)
            raise RuntimeError(f"Não foi possível reservar um usuário no pool de credenciais ({pool}): {exc}") from exc

    if not credential_id or not isinstance(itens, dict) or not itens:
        return param

    requested_keys = [str(key) for key in itens.keys()]

    try:
        response = api.resolve_credential(
            credential_id=int(credential_id),
            keys=requested_keys,
            task_id=task_id,
        )
    except Exception as exc:
        logger.exception(
            "Falha ao resolver dados_acesso da credencial | credential_id=%s erro=%s",
            credential_id,
            exc,
        )
        # Não roda o bot sem credencial: a task falha com erro claro.
        raise RuntimeError(
            f"Não foi possível obter a credencial {credential_id} no backend: {exc}"
        ) from exc

    resolved_dados_acesso = response.get("dados_acesso")

    if not isinstance(resolved_dados_acesso, dict):
        raise RuntimeError(
            f"O backend devolveu uma resposta inválida para a credencial {credential_id}."
        )

    final_dados_acesso: dict[str, str | None] = {}

    for key_name, original_value in itens.items():
        final_dados_acesso[key_name] = resolved_dados_acesso.get(key_name, original_value)

    if resolution is not None:
        resolution.register(int(credential_id), requested_keys, resolved_dados_acesso)

    parsed_value["dados_acesso"] = final_dados_acesso

    updated_param = dict(param)
    updated_param["parameter_value"] = json.dumps(
        parsed_value,
        ensure_ascii=False,
    )

    return updated_param


def _parse_credential_alert_line(line: str | None) -> dict | None:
    """
    Lê a linha "ORKAFLOW_ALERTA_CREDENCIAL {json}" do robô. Devolve {sistema, chave, motivo,
    mensagem} sempre que a linha começa com o marcador (JSON ruim ou ausente = campos
    vazios, motivo "invalida"); None se não é uma linha de alerta.
    """
    if not line:
        return None

    stripped = line.strip()
    if not stripped.startswith(CREDENTIAL_ALERT_MARKER):
        return None

    payload: dict = {}
    raw_json = stripped[len(CREDENTIAL_ALERT_MARKER):].strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            payload = parsed

    def _text(name: str) -> str | None:
        value = payload.get(name)
        if value is None:
            return None
        value = str(value).strip()
        return value or None

    motivo = _text("motivo")
    if motivo not in CREDENTIAL_ALERT_MOTIVOS:
        motivo = CREDENTIAL_ALERT_MOTIVO_DEFAULT

    mensagem = _text("mensagem") or _shorten_text(stripped, CREDENTIAL_ALERT_MESSAGE_MAX_LEN)

    return {
        "sistema": _text("sistema"),
        "chave": _text("chave"),
        "motivo": motivo,
        "mensagem": _shorten_text(mensagem, CREDENTIAL_ALERT_MESSAGE_MAX_LEN),
    }


def _build_credential_alert(
    *,
    exit_code: int | None,
    marker_line: str | None,
    credential: dict | None,
) -> dict | None:
    """
    Alerta de credencial a enviar ao backend, ou None quando o robô não sinalizou nada
    (nem linha com marcador, nem código de saída 3). credential é o que foi resolvido
    para a task ({"credential_id", "keys"}) ou None.
    """
    parsed = _parse_credential_alert_line(marker_line)

    if parsed is None and exit_code != CREDENTIAL_ALERT_EXIT_CODE:
        return None

    if parsed is None:
        parsed = {
            "sistema": None,
            "chave": None,
            "motivo": CREDENTIAL_ALERT_MOTIVO_DEFAULT,
            "mensagem": f"Bot encerrou com código de saída {CREDENTIAL_ALERT_EXIT_CODE}.",
        }

    credential_id = credential.get("credential_id") if isinstance(credential, dict) else None

    return {
        "credential_id": credential_id,
        "chave": parsed["chave"],
        "motivo": parsed["motivo"],
        "mensagem": parsed["mensagem"],
        "sistema": parsed["sistema"],
    }


def _send_credential_alert_safely(api: TaskApiClient, task_id: int, alert: dict, logger) -> None:
    """Envia o alerta; qualquer falha vira só um warning, o fluxo da task segue."""
    try:
        api.send_credential_alert(
            task_id,
            credential_id=alert.get("credential_id"),
            chave=alert.get("chave"),
            motivo=alert.get("motivo") or CREDENTIAL_ALERT_MOTIVO_DEFAULT,
            mensagem=alert.get("mensagem") or "",
            sistema=alert.get("sistema"),
        )
        logger.warning(
            "Alerta de credencial enviado | task_id=%s credential_id=%s chave=%s motivo=%s",
            task_id,
            alert.get("credential_id"),
            alert.get("chave"),
            alert.get("motivo"),
        )
    except Exception as exc:
        logger.warning(
            "Falha ao enviar alerta de credencial | task_id=%s credential_id=%s erro=%s",
            task_id,
            alert.get("credential_id"),
            exc,
        )


def _build_result_file_path(task_id: int) -> Path:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    return TMP_DIR / f"task_{task_id}_result.json"


def _build_stop_file_path(task_id: int) -> Path:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    return TMP_DIR / f"task_{task_id}.stop"


def _build_queue_file_path(task_id: int) -> Path:
    return TMP_DIR / f"task_{task_id}_queue.json"


def _prepare_queue_file(api, task_id: int, logger) -> Path | None:
    """Reserva os itens da fila de entrada e grava em arquivo para o robô. Nunca levanta: sem fila ou com erro, None."""
    try:
        try:
            response = api.claim_queue_items(task_id)
        except Exception as first:  # noqa: BLE001
            # O backend pode ter reservado e a resposta se perdido: a reserva e idempotente, entao repete uma vez.
            logger.warning("Reserva da fila falhou na task %s, tentando de novo: %s", task_id, first)
            response = api.claim_queue_items(task_id)
        items = (response or {}).get("items") or []
        if not items:
            return None
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        path = _build_queue_file_path(task_id)
        slim = [{"ref": i.get("ref"), "payload": i.get("payload")} for i in items]
        path.write_text(json.dumps(slim, ensure_ascii=False), encoding="utf-8")
        _send_worker_task_log(api, task_id, logger, f"Fila de entrada: {len(slim)} item(ns) reservado(s) para esta execução.")
        return path
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fila de entrada indisponível para a task %s (segue sem fila): %s", task_id, exc)
        return None


def _clear_stop_file(stop_file: Path | None) -> None:
    try:
        if stop_file is not None and stop_file.exists():
            stop_file.unlink()
    except OSError:
        pass


def _request_graceful_stop(process: subprocess.Popen, stop_file: Path | None, logger, task_id: int, seconds: float) -> bool:
    """Cria o arquivo-sinal e espera o robô sair sozinho por até `seconds`. True se ele saiu. Nunca levanta."""
    if stop_file is None:
        return False
    try:
        stop_file.write_text("stop", encoding="utf-8")
        logger.warning("Parada graciosa pedida ao robô | task_id=%s carencia=%ss", task_id, seconds)
        deadline = time.time() + seconds
        while time.time() < deadline:
            if process.poll() is not None:
                return True
            time.sleep(0.25)
    except Exception:  # noqa: BLE001
        logger.exception("Falha na parada graciosa | task_id=%s", task_id)
    return process.poll() is not None


def _read_task_result_json(
    *,
    result_file: Path | None,
    api: TaskApiClient,
    task_id: int,
    logger,
) -> str | None:
    if result_file is None or not result_file.exists():
        return None

    try:
        file_size = result_file.stat().st_size
    except Exception as exc:
        _warn_result_json_ignored(
            api=api,
            task_id=task_id,
            logger=logger,
            message=f"Nao foi possivel ler o arquivo de resultado: {exc}",
        )
        return None

    if file_size <= 0:
        return None

    if file_size > RESULT_JSON_MAX_BYTES:
        _warn_result_json_ignored(
            api=api,
            task_id=task_id,
            logger=logger,
            message=(
                "Arquivo de resultado ignorado: tamanho acima do limite de "
                f"{RESULT_JSON_MAX_BYTES} bytes."
            ),
        )
        return None

    try:
        raw_result = result_file.read_text(encoding="utf-8").strip()
    except Exception as exc:
        _warn_result_json_ignored(
            api=api,
            task_id=task_id,
            logger=logger,
            message=f"Nao foi possivel abrir o arquivo de resultado: {exc}",
        )
        return None

    if not raw_result:
        return None

    try:
        parsed_result = json.loads(raw_result)
    except json.JSONDecodeError as exc:
        _warn_result_json_ignored(
            api=api,
            task_id=task_id,
            logger=logger,
            message=f"JSON de resultado invalido; workflow dinamico ignorado: {exc}",
        )
        return None

    if not isinstance(parsed_result, dict):
        _warn_result_json_ignored(
            api=api,
            task_id=task_id,
            logger=logger,
            message="JSON de resultado precisa ser um objeto; workflow dinamico ignorado.",
        )
        return None

    return json.dumps(parsed_result, ensure_ascii=False, separators=(",", ":"))


def _warn_result_json_ignored(
    *,
    api: TaskApiClient,
    task_id: int,
    logger,
    message: str,
) -> None:
    logger.warning("%s | task_id=%s", message, task_id)
    try:
        api.send_log(
            task_id=task_id,
            level=LOG_LEVEL_WARNING,
            message=message,
            event_code="result_json_ignored",
        )
    except Exception:
        logger.exception("Falha ao registrar aviso de result_json | task_id=%s", task_id)


def _write_task_payload_file(
    task_data: dict, execution_mode: str, directory: Path | None = None, file_name: str | None = None
) -> Path:
    target_dir = directory or TMP_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    task_id = task_data.get("task_id") or task_data.get("id")

    if not task_id:
        raise RuntimeError(f"task_id não encontrado no payload da task: {task_data}")

    task_file = target_dir / (file_name or f"task_{task_id}.json")
    temp_file = target_dir / f"{task_file.name}.tmp"
    raw_parameters = task_data.get("parameters") or []
    parameters = raw_parameters if isinstance(raw_parameters, list) else []
    parameters = _sort_parameters_for_bot(parameters)
    parameters_map = _build_parameters_map(parameters)
    credentials_json = _extract_json_parameter(parameters_map, "parameters_json")
    runtime_parameters = _extract_json_parameter(parameters_map, "runtime_parameters_json")

    payload = {
        "task_id": task_id,
        "automation_id": task_data.get("automation_id"),
        "bot_id": task_data.get("bot_id"),
        "bot_version_id": task_data.get("bot_version_id"),
        "priority": task_data.get("priority"),
        "status": task_data.get("status"),
        "correlation_id": task_data.get("correlation_id"),
        "queue_name": task_data.get("queue_name"),
        "requested_start_at": task_data.get("requested_start_at"),
        "timeout_seconds": task_data.get("timeout_seconds"),
        "inactivity_timeout_seconds": task_data.get("inactivity_timeout_seconds"),
        "execution_mode": execution_mode,
        "parameters": parameters,
        "parameters_map": parameters_map,
        "parameters_json": credentials_json,
        "credentials_json": credentials_json,
        "runtime_parameters": runtime_parameters,
        "runtime_parameters_json": runtime_parameters,
        "raw_task": task_data,
    }

    content = json.dumps(payload, indent=4, ensure_ascii=False)

    if not content.strip():
        raise RuntimeError("Payload temporário ficou vazio antes de salvar.")

    temp_file.write_text(content, encoding="utf-8")

    if not temp_file.exists() or temp_file.stat().st_size <= 0:
        raise RuntimeError(f"Arquivo temporário foi criado vazio: {temp_file}")

    os.replace(temp_file, task_file)

    if not task_file.exists() or task_file.stat().st_size <= 0:
        raise RuntimeError(f"Arquivo final da task ficou vazio: {task_file}")

    return task_file


def _sort_parameters_for_bot(parameters: list[dict]) -> list[dict]:
    """Garante que parameters_json (dados_acesso) vem antes dos demais parâmetros."""
    priority = {"parameters_json": 0}
    return sorted(parameters, key=lambda p: priority.get(p.get("parameter_name", ""), 1))


def _build_parameters_map(parameters: list[dict]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}

    for param in parameters:
        if not isinstance(param, dict):
            continue

        name = param.get("parameter_name")
        if not name:
            continue

        value = param.get("parameter_value")
        result[str(name)] = value if value is None else str(value)

    return result


def _extract_json_parameter(parameters_map: dict[str, str | None], parameter_name: str):
    raw_value = parameters_map.get(parameter_name)

    if not raw_value:
        return None

    try:
        return json.loads(raw_value)
    except Exception:
        return None


def _send_output_logs(
    api: TaskApiClient,
    task_id: int,
    stdout_text: str | None,
    stderr_text: str | None,
) -> None:
    sequence = 1

    for line in _normalize_lines(stdout_text):
        api.send_log(
            task_id=task_id,
            level=LOG_LEVEL_INFO,
            message=line,
            sequence_number=sequence,
        )
        sequence += 1

    for line in _normalize_lines(stderr_text):
        level, error_type = _classify_stderr_log(line)
        api.send_log(
            task_id=task_id,
            level=level,
            message=line,
            error_type=error_type,
            sequence_number=sequence,
        )
        sequence += 1


def _log_process_output_locally(
    logger,
    task_id: int,
    stdout_text: str | None,
    stderr_text: str | None,
) -> None:
    for line in _normalize_lines(stdout_text):
        logger.info("[BOT][task_id=%s] %s", task_id, line)

    for line in _normalize_lines(stderr_text):
        logger.error("[BOT][task_id=%s] %s", task_id, line)


def _normalize_lines(text: str | None) -> list[str]:
    if not text:
        return []

    lines: list[str] = []

    for raw in text.splitlines():
        line = raw.strip()
        if line:
            lines.append(_shorten_text(line, 4000))

    return lines


def _build_stacktrace(
    stderr_text: str | None,
    stdout_text: str | None,
    maestro_state: maestro_events.MaestroState | None = None,
) -> str | None:
    """Texto que vai como stacktrace do task_error.

    Robô com maestro: o traceback que ele mesmo mandou (exceção não tratada) ou, se não houve,
    o stderr/stdout sem as linhas ``MAESTRO {...}`` do protocolo (ninguém precisa ler JSON).
    Erro de negócio explicado pelo robô (fail) fica só com a mensagem, sem stacktrace.
    """
    if maestro_state is not None and maestro_state.used:
        if maestro_state.last_traceback:
            return _shorten_text(maestro_state.last_traceback, 12000)
        stderr_text = maestro_events.strip_protocol_lines(stderr_text)
        stdout_text = maestro_events.strip_protocol_lines(stdout_text)
        end = maestro_state.end
        if end is not None and end.status == "error" and end.category == "business" and not stderr_text:
            return None

    if stderr_text and stderr_text.strip():
        return _shorten_text(stderr_text, 12000)

    if stdout_text and stdout_text.strip():
        return _shorten_text(stdout_text, 12000)

    return None


def _compose_error_final_message(
    message: str,
    stacktrace: str | None,
    extra: str | None = None,
) -> str:
    parts = [message]

    if extra:
        parts.append(extra)

    if stacktrace:
        parts.append("TRACEBACK:")
        parts.append(_shorten_text(stacktrace, 2500))

    return _shorten_text("\n".join(parts), 3500)


def _shorten_text(text: str | None, max_len: int) -> str:
    if text is None:
        return ""

    if len(text) <= max_len:
        return text

    return text[:max_len]


def _classify_stderr_log(line: str) -> tuple[str, str | None]:
    text = (line or "").strip().lower()
    if any(marker in text for marker in STDERR_ERROR_MARKERS):
        return LOG_LEVEL_ERROR, "stderr"

    return LOG_LEVEL_WARNING, None


def _raise_if_remote_stop_requested(
    *,
    process: subprocess.Popen,
    api: TaskApiClient,
    task_id: int,
    logger,
    stop_file: Path | None = None,
    graceful: bool = False,
) -> None:
    try:
        status_payload = api.check_task_status(task_id)
    except Exception as exc:
        logger.warning(
            "Falha ao consultar status remoto da task | task_id=%s erro=%s",
            task_id,
            exc,
        )
        return

    _apply_remote_status(
        status_payload,
        process=process,
        task_id=task_id,
        logger=logger,
        stop_file=stop_file,
        graceful=graceful,
    )


def _apply_remote_status(
    status_payload: dict,
    *,
    process: subprocess.Popen,
    task_id: int,
    logger,
    stop_file: Path | None = None,
    graceful: bool = False,
) -> None:
    remote_status = str(status_payload.get("status") or "").strip().lower()
    stop_requested = bool(status_payload.get("stop_requested"))

    if not stop_requested and remote_status not in {
        TASK_STATUS_CANCELED,
        TASK_STATUS_FORCED_STOP,
    }:
        return

    logger.warning(
        "Parada remota detectada; encerrando processo local | task_id=%s status=%s",
        task_id,
        remote_status or "stop_requested",
    )
    # M4: pedido do painel (não o "parar à força") dá uma carência ao robô Maestro para fechar sessões; depois mata como sempre.
    if graceful and remote_status != TASK_STATUS_FORCED_STOP:
        _request_graceful_stop(process, stop_file, logger, task_id, GRACEFUL_STOP_SECONDS)
    _kill_process_tree(process.pid)
    raise TaskStopRequested(remote_status or "stop_requested")


class _StopStatusPoller:
    """Consulta o status remoto numa thread própria: a leitura do stdout do robô nunca espera a rede.

    Com a API lenta (ex.: worker falando com o backend da Azure, ~7 s por chamada) a consulta síncrona no laço
    de leitura atrasava cada linha do robô e a task estourava o timeout mesmo com o robô já terminado.
    """

    def __init__(self, api: TaskApiClient, task_id: int, logger) -> None:
        self.api = api
        self.task_id = task_id
        self.logger = logger
        self._lock = threading.Lock()
        self._result: dict | None = None
        self._thread: threading.Thread | None = None

    def kick(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name=f"stop-poll-{self.task_id}", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            payload = self.api.check_task_status(self.task_id)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                "Falha ao consultar status remoto da task | task_id=%s erro=%s",
                self.task_id,
                exc,
            )
            return
        with self._lock:
            self._result = payload

    def take(self) -> dict | None:
        with self._lock:
            result, self._result = self._result, None
        return result


def _build_container_spec(bot, api, task_id: int, logger) -> container_runtime.ContainerSpec:
    """Imagem da versão do bot (construída uma vez por commit). Falha vira erro da task, com o motivo."""
    try:
        tag, declared = container_build.ensure_image_with_declaration(
            bot, progress=lambda message: _send_worker_task_log(api, task_id, logger, message)
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Não foi possível preparar a imagem do bot: {exc}") from exc
    extra = {key: declared[key] for key in ("python", "memory", "cpus") if key in declared}
    return container_runtime.ContainerSpec(image=tag, **extra)


def _graceful_before_kill(process: subprocess.Popen, stop_file: Path | None, logger, task_id: int) -> None:
    """Em container, timeout e inatividade também dão a carência antes de matar (prende menos sessão em sistemas
    com login). Fora do container nada muda: continua matando direto."""
    if container_runtime.is_container(process.pid):
        _request_graceful_stop(process, stop_file, logger, task_id, GRACEFUL_STOP_SECONDS)


def _kill_process_tree(pid: int) -> None:
    # Container: SIGTERM ao container, carência e SIGKILL (o cliente do engine morrer não encerra o container).
    container_runtime.stop_for_pid(pid)
    # Primeiro o Job Object (pega até os processos órfãos do robô); o taskkill /T de sempre continua como reforço.
    try:
        robot_guard.terminate_robot_job(pid)
    except Exception:  # noqa: BLE001
        pass
    kill_process_tree(pid)


def _avg_or_none(values: list[float]) -> float | None:
    if not values:
        return None

    return round(sum(values) / len(values), 3)


def _max_or_none(values: list[float]) -> float | None:
    if not values:
        return None

    return round(max(values), 3)

def _reader_thread(pipe, output_queue: queue.Queue, stream_name: str) -> None:
    try:
        for line in iter(pipe.readline, ""):
            if line:
                output_queue.put((stream_name, decode_robot_line(line).rstrip()))
    finally:
        try:
            pipe.close()
        except Exception:
            pass


class AsyncTaskLogSender:
    def __init__(self, api: TaskApiClient, task_id: int, logger) -> None:
        self.api = api
        self.task_id = task_id
        self.logger = logger
        self.queue: queue.Queue = queue.Queue(maxsize=ASYNC_LOG_QUEUE_MAX_SIZE)
        self.stop_event = threading.Event()
        self.dropped_count = 0
        self.failed_count = 0
        # Backend antigo (sem a rota de lote) responde 404/405: passa a mandar uma linha por chamada, como antes.
        self.batch_supported = True
        self.thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"log-sender-{task_id}",
        )

    def start(self) -> None:
        self.thread.start()

    def enqueue(
        self,
        *,
        level: str,
        message: str,
        error_type: str | None,
        sequence_number: int,
    ) -> None:
        try:
            self.queue.put_nowait(
                {
                    "level": level,
                    "message": message,
                    "error_type": error_type,
                    "sequence_number": sequence_number,
                    "logged_at": datetime.now(UTC).isoformat(),
                }
            )
        except queue.Full:
            self.dropped_count += 1

    def close(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=ASYNC_LOG_SHUTDOWN_TIMEOUT_SECONDS)

        if self.thread.is_alive():
            self.logger.warning(
                "Envio assincrono de logs ainda em andamento | task_id=%s pendentes=%s",
                self.task_id,
                self.queue.qsize(),
            )

        if self.dropped_count:
            self.logger.warning(
                "Logs descartados por fila cheia | task_id=%s total=%s",
                self.task_id,
                self.dropped_count,
            )

        if self.failed_count:
            self.logger.warning(
                "Falhas no envio assincrono de logs | task_id=%s total=%s",
                self.task_id,
                self.failed_count,
            )

    def _run(self) -> None:
        while not self.stop_event.is_set() or not self.queue.empty():
            try:
                first = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue

            batch = [first]
            while len(batch) < ASYNC_LOG_BATCH_MAX_LINES:
                try:
                    batch.append(self.queue.get_nowait())
                except queue.Empty:
                    break

            try:
                self._send(batch)
            except Exception:
                self.failed_count += len(batch)
            finally:
                for _ in batch:
                    self.queue.task_done()

    def _send(self, batch: list[dict]) -> None:
        """Manda o lote numa chamada; se o backend não conhece a rota, manda linha por linha (como antes)."""
        if self.batch_supported and not hasattr(self.api, "send_logs_batch"):
            self.batch_supported = False
        if self.batch_supported:
            last_error: Exception | None = None
            for attempt in range(3):
                try:
                    self.api.send_logs_batch(self.task_id, batch)
                    return
                except Exception as exc:  # noqa: BLE001
                    text = str(exc)
                    if "HTTP 404" in text or "HTTP 405" in text:
                        self.batch_supported = False
                        self.logger.info(
                            "Backend sem envio de logs em lote; usando uma linha por chamada | task_id=%s", self.task_id
                        )
                        last_error = None
                        break
                    if "HTTP 422" in text:
                        # Algum campo do lote não passou na validação; reenvia linha por linha para não perder nada.
                        last_error = None
                        break
                    last_error = exc  # falha de rede ou do servidor: tenta o mesmo lote de novo
                    if attempt < 2:
                        time.sleep(1.0 + attempt)
            if last_error is not None:
                raise last_error

        for item in batch:
            try:
                self.api.send_log(
                    task_id=self.task_id,
                    level=item["level"],
                    message=item["message"],
                    error_type=item["error_type"],
                    sequence_number=item["sequence_number"],
                )
            except Exception:
                self.failed_count += 1

def _resolve_inactivity_timeout(task_data: dict) -> int:
    """Limite de silêncio da task; sem valor (ou <= 0) usa o padrão do orquestrador."""
    try:
        value = int(task_data.get("inactivity_timeout_seconds") or 0)
    except (TypeError, ValueError):
        value = 0

    return value if value > 0 else DEFAULT_INACTIVITY_TIMEOUT_SECONDS


def _consume_process_output_live(
    *,
    process: subprocess.Popen,
    timeout_seconds: int,
    inactivity_timeout_seconds: int = DEFAULT_INACTIVITY_TIMEOUT_SECONDS,
    masker: SecretMasker | None = None,
    logger,
    task_id: int,
    api: TaskApiClient,
    credential_alert_lines: list[str] | None = None,
    maestro_state: maestro_events.MaestroState | None = None,
    stop_file: Path | None = None,
) -> tuple[str, str]:
    """
    credential_alert_lines, quando informado, recebe a linha de stdout que começa com
    CREDENTIAL_ALERT_MARKER (a última vista). Ela é guardada antes da máscara só para
    ser interpretada; nunca vai para log sem mascarar.

    maestro_state, quando informado, recebe o que o robô contou pelas linhas MAESTRO
    (já mascaradas). Linha que não parsear segue como texto comum.
    """
    output_queue: queue.Queue = queue.Queue()
    stop_poller = _StopStatusPoller(api, task_id, logger)

    stdout_thread = threading.Thread(
        target=_reader_thread,
        args=(process.stdout, output_queue, "stdout"),
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_reader_thread,
        args=(process.stderr, output_queue, "stderr"),
        daemon=True,
    )

    stdout_thread.start()
    stderr_thread.start()

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    start_time = time.time()
    last_output_at = start_time
    last_status_check_at = 0.0
    sequence = 1
    log_sender = AsyncTaskLogSender(api=api, task_id=task_id, logger=logger)
    log_sender.start()

    try:
        while True:
            if process.poll() is not None and output_queue.empty():
                break

            if time.time() - start_time > timeout_seconds:
                _graceful_before_kill(process, stop_file, logger, task_id)
                _kill_process_tree(process.pid)
                raise subprocess.TimeoutExpired(process.args, timeout_seconds)

            if time.time() - last_output_at > inactivity_timeout_seconds:
                _graceful_before_kill(process, stop_file, logger, task_id)
                _kill_process_tree(process.pid)
                raise TaskInactivityTimeout(process.args, inactivity_timeout_seconds)

            if time.time() - last_status_check_at >= STOP_STATUS_CHECK_INTERVAL_SECONDS:
                last_status_check_at = time.time()
                stop_poller.kick()

            remote_payload = stop_poller.take()
            if remote_payload is not None:
                _apply_remote_status(
                    remote_payload,
                    process=process,
                    task_id=task_id,
                    logger=logger,
                    stop_file=stop_file,
                    graceful=bool(maestro_state is not None and maestro_state.used),
                )

            try:
                stream_name, line = output_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            last_output_at = time.time()
            line = _shorten_text(line, 4000)
            _note_credential_alert_line(credential_alert_lines, stream_name, line)
            if masker is not None:
                line = masker.mask(line)

            log_message = line
            send_to_task_log = True
            if stream_name == "stdout":
                _append_capped(stdout_lines, line, MAX_CAPTURED_OUTPUT_LINES)
                logger.info("[BOT][task_id=%s] %s", task_id, line)
                level = LOG_LEVEL_INFO
                error_type = None
                handled = maestro_events.handle_line(maestro_state, line)
                if handled is not None:
                    level, log_message, send_to_task_log = handled
                    _send_maestro_progress_if_changed(maestro_state, api, task_id, logger)
                    _send_maestro_attachments_if_new(maestro_state, api, task_id, logger)
                    _send_maestro_items_if_new(maestro_state, api, task_id, logger)
            else:
                _append_capped(stderr_lines, line, MAX_CAPTURED_OUTPUT_LINES)
                level, error_type = _classify_stderr_log(line)
                if level == LOG_LEVEL_ERROR:
                    logger.error("[BOT][task_id=%s] %s", task_id, line)
                else:
                    logger.warning("[BOT][task_id=%s] %s", task_id, line)

            if send_to_task_log:
                log_sender.enqueue(
                    level=level,
                    message=log_message,
                    error_type=error_type,
                    sequence_number=sequence,
                )

            sequence += 1

        while True:
            try:
                stream_name, line = output_queue.get_nowait()
            except queue.Empty:
                break

            line = _shorten_text(line, 4000)
            _note_credential_alert_line(credential_alert_lines, stream_name, line)
            if masker is not None:
                line = masker.mask(line)

            log_message = line
            send_to_task_log = True
            if stream_name == "stdout":
                _append_capped(stdout_lines, line, MAX_CAPTURED_OUTPUT_LINES)
                level = LOG_LEVEL_INFO
                error_type = None
                handled = maestro_events.handle_line(maestro_state, line)
                if handled is not None:
                    level, log_message, send_to_task_log = handled
            else:
                _append_capped(stderr_lines, line, MAX_CAPTURED_OUTPUT_LINES)
                level, error_type = _classify_stderr_log(line)

            if send_to_task_log:
                log_sender.enqueue(
                    level=level,
                    message=log_message,
                    error_type=error_type,
                    sequence_number=sequence,
                )
            sequence += 1
    finally:
        _send_maestro_items_if_new(maestro_state, api, task_id, logger, force=True)
        log_sender.close()
        stdout_thread.join(timeout=1)
        stderr_thread.join(timeout=1)

    return "\n".join(stdout_lines), "\n".join(stderr_lines)


MAESTRO_SCREENSHOT_MAX_BYTES = 2 * 1024 * 1024
MAESTRO_SCREENSHOT_MAX_WIDTH = 1600


def _send_maestro_progress_if_changed(
    state: maestro_events.MaestroState | None, api: TaskApiClient, task_id: int, logger
) -> None:
    """Envia a etapa ao backend quando ela muda, numa thread própria: a leitura do stdout nunca espera a rede."""
    if state is None or state.last_step is None:
        return
    step = state.last_step
    key = (step.current, step.total, step.text)
    if getattr(state, "_sent_step", None) == key:
        return
    state._sent_step = key  # type: ignore[attr-defined]
    send = getattr(api, "send_progress", None)
    if send is None:
        return

    def _run() -> None:
        try:
            send(task_id, current=step.current, total=step.total, text=step.text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Progresso da task %s não enviado (%s): segue sem ele.", task_id, exc)

    threading.Thread(target=_run, name=f"maestro-progress-{task_id}", daemon=True).start()


def _send_maestro_attachments_if_new(
    state: maestro_events.MaestroState | None, api: TaskApiClient, task_id: int, logger
) -> None:
    """Lê o arquivo na hora (o robô pode apagá-lo depois) e envia ao backend numa thread própria."""
    if state is None or state.attachments_sent >= len(state.attachments):
        return
    send = getattr(api, "send_attachment", None)
    pending = state.attachments[state.attachments_sent :]
    state.attachments_sent = len(state.attachments)
    if send is None:
        return
    for item in pending:
        path = Path(str(item.get("path") or ""))
        try:
            if not path.is_file():
                logger.warning("Anexo do maestro não encontrado: %s", path)
                continue
            if path.stat().st_size > maestro_events.ATTACHMENT_MAX_BYTES:
                logger.warning("Anexo do maestro acima do limite: %s", path)
                continue
            data = path.read_bytes()
        except Exception:  # noqa: BLE001
            logger.warning("Não foi possível ler o anexo do maestro: %s", path)
            continue
        import base64
        import mimetypes

        content_b64 = base64.b64encode(data).decode("ascii")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        name = str(item.get("name") or path.name)
        description = item.get("description")

        def _run(name=name, content_type=content_type, description=description, content_b64=content_b64) -> None:
            try:
                send(task_id, filename=name, content_type=content_type, description=description, content_base64=content_b64)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Anexo %s da task %s não enviado (%s).", name, task_id, exc)

        threading.Thread(target=_run, name=f"maestro-attach-{task_id}", daemon=True).start()


ITEMS_BATCH_SIZE = 100


def _send_maestro_items_if_new(
    state: maestro_events.MaestroState | None, api: TaskApiClient, task_id: int, logger, force: bool = False
) -> None:
    """P1: manda os itens do maestro.item ao backend em lotes de 100 (e o resto no fim). Nunca levanta; se o envio
    falhar (ou o backend ainda não tiver a rota) os itens não são perdidos da fila: tenta no lote seguinte e some em silêncio."""
    if state is None or not state.items:
        return
    send = getattr(api, "send_items", None)
    if send is None:
        return
    if not force and time.time() < state.items_retry_after:
        return
    try:
        while len(state.items) - state.items_sent >= (1 if force else ITEMS_BATCH_SIZE):
            batch = state.items[state.items_sent : state.items_sent + ITEMS_BATCH_SIZE]
            send(task_id, batch)
            state.items_sent += len(batch)
    except Exception as exc:  # noqa: BLE001
        state.items_retry_after = time.time() + 30  # não martela um backend sem a rota ou fora do ar
        logger.warning("Itens da task %s não enviados agora (%s).", task_id, exc)


def _maestro_items(state: maestro_events.MaestroState | None, field_name: str, default: int) -> int:
    """Contadores informados pelo robô em success()/fail(); sem maestro, o valor de sempre."""
    if state is None or state.end is None:
        return default
    value = getattr(state.end, field_name, None)
    return default if value is None else int(value)


def _maestro_final_message(state: maestro_events.MaestroState | None, default: str) -> str:
    if state is None or state.end is None or state.end.status != "success":
        return default
    return _shorten_text(state.end.message or default, 3500)


def _load_maestro_screenshot_base64(state: maestro_events.MaestroState | None, logger) -> str | None:
    """Último print que o robô tirou pelo maestro, em JPEG base64 (ou None). Nunca levanta."""
    if state is None or not state.screenshots:
        return None
    path = Path(str(state.screenshots[-1].get("path") or ""))
    try:
        if not path.exists() or path.stat().st_size <= 0:
            return None
        from io import BytesIO

        from PIL import Image

        with Image.open(path) as img:
            img = img.convert("RGB")
            if img.width > MAESTRO_SCREENSHOT_MAX_WIDTH:
                ratio = MAESTRO_SCREENSHOT_MAX_WIDTH / float(img.width)
                img = img.resize((MAESTRO_SCREENSHOT_MAX_WIDTH, max(1, int(img.height * ratio))))
            buffer = BytesIO()
            img.save(buffer, format="JPEG", quality=70, optimize=True)
        data = buffer.getvalue()
        if len(data) > MAESTRO_SCREENSHOT_MAX_BYTES:
            logger.warning("Print do maestro ignorado: %s bytes acima do limite.", len(data))
            return None
        import base64

        return base64.b64encode(data).decode("ascii")
    except Exception:  # noqa: BLE001
        logger.warning("Não foi possível preparar o print do maestro: %s", path)
        return None


def _cleanup_maestro_screenshots(state: maestro_events.MaestroState | None, logger) -> None:
    if state is None:
        return
    for item in state.screenshots:
        path = Path(str(item.get("path") or ""))
        try:
            if path.exists():
                path.unlink()
        except Exception:  # noqa: BLE001
            logger.warning("Não foi possível remover o print do maestro: %s", path)


def _note_credential_alert_line(sink: list[str] | None, stream_name: str, line: str) -> None:
    """Guarda a linha de alerta de credencial (só a última interessa)."""
    if sink is None or stream_name != "stdout":
        return
    if line.lstrip().startswith(CREDENTIAL_ALERT_MARKER):
        sink[:] = [line]


def _append_capped(lines: list[str], line: str, max_lines: int) -> None:
    lines.append(line)
    if len(lines) > max_lines:
        del lines[: len(lines) - max_lines]
