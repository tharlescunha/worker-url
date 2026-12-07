"""S10: troca do token da máquina pedida pelo painel.

O heartbeat traz `rotate_token=true`. Com o worker ocioso e sob o supervisor, ele:
1. gera o token novo e o grava em `runner.json` como `runner_token_next` (etapa guardada em disco);
2. envia o novo ao backend autenticado com o atual (o backend guarda o antigo como "ainda válido");
3. promove o novo a `runner_token`, limpa `runner_token_next` e sai (código 0): o supervisor reabre já com o token novo.

Se o worker cair no meio, na partida seguinte `finish_pending_on_startup` repete o passo 2 (idempotente no backend) e
promove. Qualquer falha deixa o token atual como está e tenta de novo mais tarde; nunca deixa a máquina sem autenticar.
Worker sem supervisor ignora o pedido (não teria quem o reabrisse com o token novo).
"""
from __future__ import annotations

import logging
import secrets
import threading
import time

from app.core.constants import RUNNER_FILE
from app.core.json_store import save_model
from app.runtime import self_update

logger = logging.getLogger(__name__)

ROTATE_PATH = "/api/v1/worker/heartbeat/rotate-token"
RETRY_AFTER_FAILURE_SECONDS = 600

_lock = threading.Lock()
_requested = False
_next_attempt = 0.0
_warned_unsupervised = False


def on_heartbeat_response(response: dict | None) -> None:
    global _requested
    try:
        _requested = bool((response or {}).get("rotate_token"))
    except Exception:  # noqa: BLE001
        pass


def requested() -> bool:
    return _requested


def _post(client, uuid: str, token: str, new_token: str) -> dict:
    return client.post(ROTATE_PATH, {"uuid": uuid, "token": token, "new_token": new_token})


def _promote(runner, new_token: str) -> None:
    previous_token, previous_next = runner.runner_token, runner.runner_token_next
    runner.runner_token = new_token
    runner.runner_token_next = None
    try:
        save_model(RUNNER_FILE, runner)
    except Exception:
        # Disco recusou: a memoria volta ao estado guardado (token atual + proximo), coerente com o arquivo.
        runner.runner_token, runner.runner_token_next = previous_token, previous_next
        raise


def _reconcile(client, runner, log=logger) -> bool:
    """Falha no meio da troca: se o servidor já passou a aceitar o token novo, sai para reabrir com ele. Nunca levanta."""
    try:
        pending = getattr(runner, "runner_token_next", None)
        if not pending:
            return False
        _post(client, runner.uuid, pending, pending)  # só passa se o servidor já trocou (idempotente)
        try:
            _promote(runner, pending)
        except Exception:  # noqa: BLE001
            pass  # disco recusou: o token novo segue guardado como `next` e a partida seguinte conclui
        log.warning("Troca de token confirmada no servidor após falha na resposta. Saindo para reabrir com o token novo.")
        return True
    except Exception:  # noqa: BLE001
        return False


def rotate_if_idle(client, runner, active_tasks: int, log=logger) -> bool:
    """True se o token foi trocado e o worker deve sair agora para reabrir com o novo. Nunca levanta."""
    global _next_attempt, _warned_unsupervised
    try:
        if not _requested or active_tasks:
            return False
        if not self_update.under_supervisor():
            if not _warned_unsupervised:
                log.warning("Troca de token pedida pelo painel ignorada: o worker não está sob o supervisor.")
                _warned_unsupervised = True
            return False
        with _lock:
            if time.monotonic() < _next_attempt:
                return False
            new_token = runner.runner_token_next or secrets.token_urlsafe(48)
            runner.runner_token_next = new_token
            save_model(RUNNER_FILE, runner)  # etapa guardada: se cair daqui em diante, a partida seguinte conclui
            _post(client, runner.uuid, runner.runner_token, new_token)
            _promote(runner, new_token)
        log.warning("Token da máquina trocado a pedido do painel. Saindo para reabrir com o token novo.")
        return True
    except Exception as exc:  # noqa: BLE001
        _next_attempt = time.monotonic() + RETRY_AFTER_FAILURE_SECONDS
        log.warning("Não foi possível trocar o token da máquina agora (nova tentativa em %s min): %s", RETRY_AFTER_FAILURE_SECONDS // 60, exc)
        # A resposta pode ter se perdido com o servidor já trocado (o token antigo vale só 15 min): confirma com o token novo.
        if _reconcile(client, runner, log):
            return True
        return False


def finish_pending_on_startup(client, runner, log=logger) -> None:
    """Conclui uma troca interrompida (token novo guardado em disco). Nunca levanta."""
    pending = getattr(runner, "runner_token_next", None)
    if not pending:
        return
    try:
        _post(client, runner.uuid, runner.runner_token, pending)  # idempotente: confirma a troca já feita ou a faz
        _promote(runner, pending)
        log.warning("Troca de token interrompida concluída na partida.")
        return
    except Exception as first:  # noqa: BLE001
        log.warning("Troca de token pendente: tentativa com o token atual falhou: %s", first)
    try:
        _post(client, runner.uuid, pending, pending)  # se o backend já trocou e o atual não vale mais, o novo vale
        _promote(runner, pending)
        log.warning("Troca de token interrompida concluída na partida (com o token novo).")
    except Exception as second:  # noqa: BLE001
        log.warning("Troca de token pendente segue guardada; o token atual continua em uso: %s", second)
