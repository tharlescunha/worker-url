from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Callable

from app.core.constants import LOGS_DIR, RUNTIME_EVENT_PATH
from app.core.exceptions import ForbiddenError
from app.runtime import outbox
from app.core.http_client import HttpClient


NEXT_TASK_PATH = "/api/v1/worker/tasks/next"
CLAIM_TASK_PATH = "/api/v1/worker/tasks/{task_id}/claim"
STATUS_TASK_PATH = "/api/v1/worker/tasks/{task_id}/status"
FINISH_TASK_PATH = "/api/v1/worker/tasks/{task_id}/finish"
LOG_TASK_PATH = "/api/v1/worker/tasks/{task_id}/logs"
LOG_BATCH_TASK_PATH = "/api/v1/worker/tasks/{task_id}/logs/batch"
ERROR_TASK_PATH = "/api/v1/worker/tasks/{task_id}/errors"
CREDENTIAL_ALERT_TASK_PATH = "/api/v1/worker/tasks/{task_id}/credential-alert"
TELEMETRY_TASK_PATH = "/api/v1/worker/tasks/{task_id}/telemetry"
PROGRESS_TASK_PATH = "/api/v1/worker/tasks/{task_id}/progress"
ATTACHMENT_TASK_PATH = "/api/v1/worker/tasks/{task_id}/attachments"
ITEMS_TASK_PATH = "/api/v1/worker/tasks/{task_id}/items"
QUEUE_CLAIM_PATH = "/api/v1/worker/tasks/{task_id}/queue/claim"
HEARTBEAT_PATH = "/api/v1/worker/heartbeat/"
RESOLVE_CREDENTIAL_PATH = "/api/v1/worker/credentials/{credential_id}/resolve"
POOL_ACQUIRE_PATH = "/api/v1/worker/credential-pools/acquire"
POOL_RENEW_PATH = "/api/v1/worker/credential-pools/tasks/{task_id}/renew"
CONTAINERS_REPORT_PATH = "/api/v1/worker/containers/report"
CONTAINERS_FRAME_PATH = "/api/v1/worker/containers/frame"
CONTAINERS_IMAGES_PATH = "/api/v1/worker/containers/images"
POOL_RELEASED_PATH = "/api/v1/worker/credential-pools/tasks/{task_id}/released"
TASK_ENV_PATH = "/api/v1/worker/tasks/{task_id}/env"
SCREENSHOT_PATH = "/api/v1/worker/screenshot/"
AUTO_VERSION_PATH = "/api/v1/worker/bot-versions/auto"

LIST_ACTIVE_TASKS_PATH = "/api/v1/worker/tasks/active"
RELEASE_STARTUP_LOCKS_PATH = "/api/v1/worker/tasks/release-startup-locks"

CRITICAL_REQUEST_ATTEMPTS = 3
CRITICAL_REQUEST_INITIAL_DELAY_SECONDS = 1.0
CRITICAL_REQUEST_BACKOFF_FACTOR = 2.0
CRITICAL_FAILURE_LOG_FILE = LOGS_DIR / "critical_api_failures.jsonl"


@dataclass
class TaskApiClient:
    client: HttpClient
    runner_uuid: str
    runner_token: str

    def _auth_payload(self) -> dict:
        return {
            "uuid": self.runner_uuid,
            "token": self.runner_token,
        }

    def _with_retry(
        self,
        operation: Callable[[], dict],
        *,
        operation_name: str,
        task_id: int | None = None,
        attempts: int = CRITICAL_REQUEST_ATTEMPTS,
    ) -> dict:
        delay = CRITICAL_REQUEST_INITIAL_DELAY_SECONDS
        last_exc: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                return operation()
            except Exception as exc:
                last_exc = exc
                # 403 é recusa explícita do backend: repetir não adianta.
                if attempt >= attempts or isinstance(exc, ForbiddenError):
                    break

                time.sleep(delay)
                delay *= CRITICAL_REQUEST_BACKOFF_FACTOR

        if last_exc is not None:
            self._record_critical_failure(
                operation_name=operation_name,
                task_id=task_id,
                error=last_exc,
                attempts=attempts,
            )
            raise last_exc

        raise RuntimeError("Operacao HTTP critica falhou sem excecao registrada.")

    def _record_critical_failure(
        self,
        *,
        operation_name: str,
        task_id: int | None,
        error: Exception,
        attempts: int,
    ) -> None:
        try:
            CRITICAL_FAILURE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "created_at": datetime.now(UTC).isoformat(),
                "operation": operation_name,
                "task_id": task_id,
                "runner_uuid": self.runner_uuid,
                "attempts": attempts,
                "error_type": type(error).__name__,
                "error": str(error),
            }
            with CRITICAL_FAILURE_LOG_FILE.open("a", encoding="utf-8") as file:
                file.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception:
            return

    def next_task(self, execution_mode: str | None = None, wait_seconds: int = 0) -> dict:
        payload = self._auth_payload()

        if execution_mode:
            payload["execution_mode"] = execution_mode
        if wait_seconds > 0:
            payload["wait_seconds"] = wait_seconds

        return self.client.post(NEXT_TASK_PATH, payload)

    def claim_task(self, task_id: int) -> dict:
        return self._with_retry(
            lambda: self.client.post(
                CLAIM_TASK_PATH.format(task_id=task_id),
                self._auth_payload(),
            ),
            operation_name="claim_task",
            task_id=task_id,
        )

    def check_task_status(self, task_id: int) -> dict:
        return self.client.post(
            STATUS_TASK_PATH.format(task_id=task_id),
            self._auth_payload(),
        )

    def list_active_tasks(self) -> dict:
        return self.client.post(
            LIST_ACTIVE_TASKS_PATH,
            self._auth_payload(),
        )

    def release_startup_locks(self) -> dict:
        return self.client.post(
            RELEASE_STARTUP_LOCKS_PATH,
            self._auth_payload(),
        )

    def update_status(
        self,
        task_id: int,
        status: str,
        items_processed: int | None = None,
        items_failed: int | None = None,
        final_message: str | None = None,
        result_json: str | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["status"] = status

        if items_processed is not None:
            payload["items_processed"] = items_processed

        if items_failed is not None:
            payload["items_failed"] = items_failed

        if final_message is not None:
            payload["final_message"] = final_message

        if result_json is not None:
            payload["result_json"] = result_json

        return self._with_retry(
            lambda: self.client.patch(
                STATUS_TASK_PATH.format(task_id=task_id),
                payload,
            ),
            operation_name="update_status",
            task_id=task_id,
        )

    def finish_task(
        self,
        task_id: int,
        status: str,
        final_message: str | None = None,
        items_processed: int = 0,
        items_failed: int = 0,
        result_json: str | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["status"] = status
        payload["final_message"] = final_message
        payload["items_processed"] = items_processed
        payload["items_failed"] = items_failed

        if result_json is not None:
            payload["result_json"] = result_json

        try:
            return self._with_retry(
                lambda: self.client.post(
                    FINISH_TASK_PATH.format(task_id=task_id),
                    payload,
                ),
                operation_name="finish_task",
                task_id=task_id,
            )
        except Exception as exc:
            # AU2: o robô já terminou; falha de rede não pode virar erro da task. Guarda e reenvia nos próximos batimentos.
            if outbox.enabled() and outbox.should_queue(exc) and outbox.enqueue(task_id, payload):
                return {"ok": True, "queued": True}
            raise

    def flush_outbox(self) -> int:
        """Reenvia os fins de task guardados (chamado pelo batimento)."""

        def _send(task_id: int, saved: dict) -> None:
            body = self._auth_payload()
            body.update(saved)
            self.client.post(FINISH_TASK_PATH.format(task_id=task_id), body)

        return outbox.flush(_send)

    def send_log(
        self,
        task_id: int,
        level: str,
        message: str,
        reference: str | None = None,
        error_type: str | None = None,
        sequence_number: int | None = None,
        event_code: str | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["level"] = level
        payload["message"] = message
        payload["source"] = "worker"

        if reference is not None:
            payload["reference"] = reference

        if error_type is not None:
            payload["error_type"] = error_type

        if sequence_number is not None:
            payload["sequence_number"] = sequence_number

        if event_code is not None:
            payload["event_code"] = event_code

        return self.client.post(
            LOG_TASK_PATH.format(task_id=task_id),
            payload,
        )

    def send_logs_batch(self, task_id: int, lines: list[dict]) -> dict:
        """Várias linhas numa chamada só. Backend antigo responde 404/405: quem chama volta a mandar uma por uma."""
        payload = self._auth_payload()
        payload["lines"] = lines
        return self.client.post(
            LOG_BATCH_TASK_PATH.format(task_id=task_id),
            payload,
        )

    def send_error(
        self,
        task_id: int,
        error_type: str,
        message: str,
        stacktrace: str | None = None,
        code: str | None = None,
        is_retryable: bool = False,
        error_screenshot_base64: str | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["error_type"] = error_type
        payload["message"] = message
        payload["stacktrace"] = stacktrace
        payload["source"] = "worker"
        payload["is_retryable"] = is_retryable

        if code is not None:
            payload["code"] = code
        if error_screenshot_base64:
            payload["error_screenshot_base64"] = error_screenshot_base64

        return self._with_retry(
            lambda: self.client.post(
                ERROR_TASK_PATH.format(task_id=task_id),
                payload,
            ),
            operation_name="send_error",
            task_id=task_id,
        )

    def send_progress(self, task_id: int, *, current: int, total: int | None, text: str | None) -> dict:
        """Etapa atual do robô (maestro.step). Sem retentativa: é só informativo."""
        payload = self._auth_payload()
        payload["current"] = int(current)
        payload["total"] = None if total is None else int(total)
        payload["text"] = text
        return self.client.post(PROGRESS_TASK_PATH.format(task_id=task_id), payload)

    def send_items(self, task_id: int, items: list[dict]) -> dict:
        """Lote de itens do robô (maestro.item). Sem retentativa aqui: o executor tenta de novo no próximo lote."""
        payload = self._auth_payload()
        payload["items"] = items
        return self.client.post(ITEMS_TASK_PATH.format(task_id=task_id), payload)

    def claim_queue_items(self, task_id: int, limit: int = 200) -> dict:
        """Reserva itens da fila de entrada da automação (P6). Backend antigo (404) ou erro: quem chama segue sem fila."""
        payload = self._auth_payload()
        payload["limit"] = int(limit)
        return self.client.post(QUEUE_CLAIM_PATH.format(task_id=task_id), payload)

    def send_attachment(
        self, task_id: int, *, filename: str, content_type: str, description: str | None, content_base64: str
    ) -> dict:
        """Arquivo anexado pelo robô (maestro.attach). Com retentativa: o arquivo já foi lido."""
        payload = self._auth_payload()
        payload["filename"] = filename
        payload["content_type"] = content_type
        payload["description"] = description
        payload["content_base64"] = content_base64
        return self._with_retry(
            lambda: self.client.post(ATTACHMENT_TASK_PATH.format(task_id=task_id), payload),
            operation_name="send_attachment",
            task_id=task_id,
        )

    def send_credential_alert(
        self,
        task_id: int,
        *,
        credential_id: int | None,
        chave: str | None,
        motivo: str,
        mensagem: str,
        sistema: str | None = None,
    ) -> dict:
        """
        Avisa o backend que o robô não conseguiu usar a credencial (senha incorreta,
        expirada, usuário bloqueado...). credential_id pode ir vazio: o backend tenta
        descobrir pela task.
        """
        payload = self._auth_payload()
        payload["credential_id"] = credential_id
        payload["chave"] = chave
        payload["motivo"] = motivo
        payload["mensagem"] = mensagem
        payload["sistema"] = sistema

        return self._with_retry(
            lambda: self.client.post(
                CREDENTIAL_ALERT_TASK_PATH.format(task_id=task_id),
                payload,
            ),
            operation_name="send_credential_alert",
            task_id=task_id,
        )

    def send_telemetry(
        self,
        task_id: int,
        *,
        captured_at: str,
        execution_started_at: str | None = None,
        execution_finished_at: str | None = None,
        duration_seconds: float | None = None,
        cpu_percent_avg: float | None = None,
        cpu_percent_peak: float | None = None,
        memory_used_mb_avg: float | None = None,
        memory_used_mb_peak: float | None = None,
        process_memory_mb_peak: float | None = None,
        disk_read_mb: float | None = None,
        disk_write_mb: float | None = None,
        net_sent_mb: float | None = None,
        net_recv_mb: float | None = None,
        exit_code: int | None = None,
        telemetry_status: str | None = None,
        message: str | None = None,
        payload_json: str | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["captured_at"] = captured_at
        payload["execution_started_at"] = execution_started_at
        payload["execution_finished_at"] = execution_finished_at
        payload["duration_seconds"] = duration_seconds
        payload["cpu_percent_avg"] = cpu_percent_avg
        payload["cpu_percent_peak"] = cpu_percent_peak
        payload["memory_used_mb_avg"] = memory_used_mb_avg
        payload["memory_used_mb_peak"] = memory_used_mb_peak
        payload["process_memory_mb_peak"] = process_memory_mb_peak
        payload["disk_read_mb"] = disk_read_mb
        payload["disk_write_mb"] = disk_write_mb
        payload["net_sent_mb"] = net_sent_mb
        payload["net_recv_mb"] = net_recv_mb
        payload["exit_code"] = exit_code
        payload["telemetry_status"] = telemetry_status
        payload["message"] = message
        payload["payload_json"] = payload_json

        return self._with_retry(
            lambda: self.client.post(
                TELEMETRY_TASK_PATH.format(task_id=task_id),
                payload,
            ),
            operation_name="send_telemetry",
            task_id=task_id,
        )

    def send_screenshot(
        self,
        *,
        image_base64: str,
        content_type: str = "image/png",
    ) -> dict:
        if not image_base64:
            raise ValueError("image_base64 vazio. Screenshot não enviado.")

        payload = self._auth_payload()
        payload["image_base64"] = image_base64
        payload["content_type"] = content_type

        return self.client.post(
            SCREENSHOT_PATH,
            payload,
        )

    def heartbeat(
        self,
        ip: str | None = None,
        running_tasks: int = 0,
        os_user: str | None = None,
        worker_commit: str | None = None,
        worker_version: str | None = None,
        update_ack: str | None = None,
        health: dict | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["ip"] = ip
        if health:
            payload.update({k: v for k, v in health.items() if v is not None})
        payload["running_tasks"] = running_tasks
        if os_user:
            payload["os_user"] = os_user
        # Versão do código em execução e confirmação do último pedido de atualização atendido.
        if worker_commit:
            payload["worker_commit"] = worker_commit
        if worker_version:
            payload["worker_version"] = worker_version
        if update_ack:
            payload["update_ack"] = update_ack

        return self.client.post(HEARTBEAT_PATH, payload)

    def resolve_task_env(self, task_id: int) -> dict:
        """Variáveis de ambiente finais da task: {variables: {...}, secret_names: [...]}."""
        return self._with_retry(
            lambda: self.client.post(
                TASK_ENV_PATH.format(task_id=task_id),
                self._auth_payload(),
            ),
            operation_name="resolve_task_env",
            task_id=task_id,
        )

    def resolve_credential(
        self,
        credential_id: int,
        keys: list[str] | None = None,
        task_id: int | None = None,
    ) -> dict:
        """
        Valores de uma credencial. task_id vai junto para o backend conferir que a
        credencial pertence ao repositório da automação daquela task.
        """
        payload = self._auth_payload()
        payload["keys"] = keys or []

        if task_id is not None:
            payload["task_id"] = int(task_id)

        return self.client.post(
            RESOLVE_CREDENTIAL_PATH.format(credential_id=credential_id),
            payload,
        )

    def acquire_pool_credential(
        self,
        *,
        task_id: int,
        pool_id: int | None = None,
        system: str | None = None,
    ) -> dict:
        """Pede uma credencial livre do pool. `found=false` = nenhum usuário livre agora."""
        payload = self._auth_payload()
        payload["task_id"] = int(task_id)
        if pool_id is not None:
            payload["pool_id"] = int(pool_id)
        if system:
            payload["system"] = system
        return self.client.post(POOL_ACQUIRE_PATH, payload)

    def renew_pool_lease(self, task_id: int) -> dict:
        return self.client.post(POOL_RENEW_PATH.format(task_id=task_id), self._auth_payload())

    def confirm_pool_released(self, task_id: int) -> dict:
        """O container da task foi destruído: o usuário pode voltar a ficar livre."""
        return self.client.post(POOL_RELEASED_PATH.format(task_id=task_id), self._auth_payload())

    def report_containers(self, containers: list[dict], replace: bool = False) -> dict:
        """Informa os containers vivos (e os destruídos desde o último aviso). Só metadado."""
        payload = self._auth_payload()
        payload["containers"] = containers
        payload["replace"] = replace
        return self.client.post(CONTAINERS_REPORT_PATH, payload)

    def send_container_frame(self, *, name: str, image_base64: str, content_type: str = "image/jpeg") -> dict:
        """Último quadro (tela) do robô de um container. Fica no container, não na máquina."""
        if not image_base64:
            raise ValueError("image_base64 vazio. Quadro não enviado.")
        payload = self._auth_payload()
        payload["name"] = name
        payload["image_base64"] = image_base64
        payload["content_type"] = content_type
        return self.client.post(CONTAINERS_FRAME_PATH, payload)

    def report_container_images(self, images: list[dict]) -> dict:
        """Lista COMPLETA das imagens de robô deste servidor. A resposta traz `remove`: tags que o painel pediu para apagar."""
        payload = self._auth_payload()
        payload["images"] = images
        return self.client.post(CONTAINERS_IMAGES_PATH, payload)

    def send_runtime_event(
        self,
        *,
        event_type: str,
        task_id: int | None = None,
        automation_id: int | None = None,
        bot_id: int | str | None = None,
        execution_mode: str | None = None,
        reason: str | None = None,
        message: str | None = None,
        extra_payload: dict | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["event_type"] = event_type
        payload["task_id"] = task_id
        payload["automation_id"] = automation_id
        payload["bot_id"] = bot_id
        payload["execution_mode"] = execution_mode
        payload["reason"] = reason
        payload["message"] = message

        if extra_payload:
            payload.update(extra_payload)

        return self.client.post(RUNTIME_EVENT_PATH, payload)

    def register_auto_version(
        self,
        *,
        bot_id: int | str,
        commit_hash: str,
        branch: str | None = None,
    ) -> dict:
        payload = self._auth_payload()
        payload["bot_id"] = int(bot_id)
        payload["commit_hash"] = commit_hash
        payload["branch"] = branch

        return self.client.post(AUTO_VERSION_PATH, payload)
